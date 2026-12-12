"""The built-in components of the admin and ui pages, and the theme's assets.

Every built-in component is a page template, ``assets/components/<Name>.html``,
whose names and kinds are published in ``hinoki.ui.contexts`` (contract 1). They
are compiled together into one ``core.PageTemplate`` when the templates are
prepared: when the application starts (``Hinoki.prepare()``), or on first use.
Nothing is read when a ``Templates`` is created, apart from an override
directory.

An application's override directory (``Admin(templates=...)``) keeps the
legacy reader: ``components/<name>.html`` named after a legacy file name
(``navitem``, ``form``, ...) in the legacy syntax, ``{{ name }}`` placeholders
(html-escaped) and ``{{{ name }}}`` placeholders (raw, only for ``Raw``
values), with no logic. An override is checked when the ``Templates`` is
created: its name, its placeholders against the component's context, and the
``csrf`` value of a form. A placeholder without a value is an error, never
silently empty.

``render`` takes the legacy file name and the legacy values; a text value is
shown as ``str()`` shows it and escaped, an html value must be ``Raw``.
"""

from __future__ import annotations

import datetime
import functools
import logging
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from hinoki import core
from hinoki.ui.contexts import LEGACY, SHAPES, Shape, legacy_placeholders
from hinoki.ui.themes import Theme, resolve

ASSETS = Path(__file__).parent / "assets"
log = logging.getLogger("hinoki.ui")

BUILT_IN = "built-in"
"""The label of the level of the built-in components."""


@functools.cache
def component_names() -> tuple[str, ...]:
    """The legacy file names an override directory may hold: the admin's
    components (a ui page's ``document`` is not overridden)."""
    return tuple(sorted(name for name in LEGACY if name != "document"))


type PageProblem = tuple[str, str, int | None, int | None, str]
"""One problem of a page template: the template's path, the problem's id, its
line and column (``None`` when it has no position) and the message."""


class TemplateError(Exception):
    """A template cannot be compiled or rendered with the values given.

    ``problems`` lists every problem a page template has, as ``(template, code,
    line, column, message)``; ``truncated`` says that more were found than are
    listed. The message is the first problem."""

    def __init__(
        self,
        *args: object,
        problems: Sequence[PageProblem] = (),
        truncated: bool = False,
    ) -> None:
        super().__init__(*args)
        self.problems = tuple(problems)
        self.truncated = truncated


class Raw(str):
    """HTML produced by a component; the only kind of value ``{{{ }}}`` accepts."""

    __slots__ = ()


def escape(value: object) -> Raw:
    """HTML-escape any value (attributes included) into a ``Raw`` string."""
    return Raw(core.html_escape(str(value)))


def placeholders(source: str) -> set[tuple[str, bool]]:
    """Every ``(name, is_raw)`` placeholder in a component's source."""
    return set(core.template_placeholders(source))


class Prepared:
    """What the built-in components read from disk, once: the compiled
    components, the icon sprite, the stylesheet and the admin script."""

    __slots__ = ("page", "script", "sources", "sprite", "stylesheet")

    def __init__(self, theme: Theme, directory: Path | None) -> None:
        folder = ASSETS / "components"
        sources = {
            name: component_source(folder, shape) for name, shape in SHAPES.items()
        }
        self.sources = {
            SHAPES[name].legacy: src
            for name, src in sources.items()
            if SHAPES[name].legacy
        }
        files = [
            (name, f"{BUILT_IN} components/{name}.html", source)
            for name, source in sources.items()
        ]
        self.page = core.PageTemplate([(BUILT_IN, "builtin", files)])
        self.sprite = Raw(read(ASSETS / "icons.svg"))
        parts = [read(ASSETS / "base.css"), theme.tokens_css()]
        if directory is not None and (directory / "admin.css").is_file():
            parts.append(read(directory / "admin.css"))
        # Structure, then the theme's tokens, then the application's admin.css,
        # so an application can override anything last.
        self.stylesheet = "\n".join(parts).encode()
        self.script = (ASSETS / "admin.js").read_bytes()


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def component_source(folder: Path, shape: Shape) -> str:
    """The source of a built-in component; an inline one without the final
    newline its file ends with."""
    source = read(folder / f"{shape.name}.html")
    return source.removesuffix("\n") if shape.inline else source


def contract_values(
    legacy: str, shape: Shape, values: Mapping[str, object]
) -> dict[str, object]:
    """The values of a built-in component from the legacy values of ``legacy``:
    a text value as ``str()`` shows it, an html value as given (``Raw``), and a
    flag from the markup the legacy value held."""
    given: dict[str, object] = {}
    try:
        for name in shape.text:
            value = values[name]
            given[name] = value if type(value) is str else str(value)
        for name in shape.blocks:
            value = values[name]
            if not isinstance(value, Raw):
                raise TemplateError(f"{legacy}: {name!r} is raw but not a Raw value")
            given[name] = value
        for flag in shape.flags:
            given[flag.name] = bool(values[flag.legacy])
    except KeyError as exc:
        raise TemplateError(f"{legacy}: no value for {exc.args[0]!r}") from None
    return given


class Templates:
    """The components, stylesheet, script and icons of one admin or ui renderer.

    Creating it reads only the override directory; the built-in components and
    the assets are read by ``prepare()``, once."""

    def __init__(
        self, directory: str | Path | None = None, theme: str | Theme = "studio"
    ) -> None:
        self.directory = Path(directory) if directory else None
        self.theme = resolve(theme)
        self.check_overrides()
        self.overrides = self.read_overrides()
        self._legacy = {
            name: core.AdminTemplate(src) for name, src in self.overrides.items()
        }
        self._prepared: Prepared | None = None
        self._lock = threading.Lock()

    def check_overrides(self) -> None:
        """Refuse a bad override now, not on the first request: a file that names
        no component, a placeholder the component is never given, or a form that
        lost its ``csrf`` token (which would make every post fail)."""
        for path in self.override_files():
            if path.stem not in component_names():
                raise TemplateError(
                    f"{path.name}: no admin component has this name; "
                    f"the components are {', '.join(component_names())}"
                )
            builtin = legacy_placeholders(path.stem)
            custom = placeholders(read(path))
            for name, is_raw in sorted(custom - builtin):
                marks = "{{{ %s }}}" if is_raw else "{{ %s }}"
                raise TemplateError(
                    f"{path.stem}: {marks % name} is never given a value there"
                )
            if ("csrf", False) in builtin and not any(n == "csrf" for n, _ in custom):
                raise TemplateError(f"{path.stem}: the override drops the csrf token")

    def override_files(self) -> list[Path]:
        if self.directory is None:
            return []
        return sorted((self.directory / "components").glob("*.html"))

    def read_overrides(self) -> dict[str, str]:
        """The legacy override of each component that has one, by file name."""
        return {path.stem: read(path) for path in self.override_files()}

    def prepare(self) -> Prepared:
        """Read and compile the built-in components and assets, once."""
        prepared = self._prepared
        if prepared is None:
            with self._lock:
                if self._prepared is None:
                    self._prepared = Prepared(self.theme, self.directory)
                prepared = self._prepared
        return prepared

    @property
    def sources(self) -> dict[str, str]:
        """The source of every component by legacy file name: its override, or
        the built-in component (in the page syntax)."""
        return {**self.prepare().sources, **self.overrides}

    @property
    def sprite(self) -> Raw:
        return self.prepare().sprite

    def stylesheet(self) -> bytes:
        """The complete stylesheet for this theme and its overrides."""
        return self.prepare().stylesheet

    def script(self) -> bytes:
        return self.prepare().script

    def component(self, name: str, /, **values: object) -> Raw:
        """Render the built-in component ``name`` with ``values`` as they are:
        ``Raw`` values are html, the others text or data."""
        page = (self._prepared or self.prepare()).page
        return self.placed(page.render(name, values, Raw, datetime.UTC))

    def placed(self, rendered: tuple[str, list[str]]) -> Raw:
        html, replaced = rendered
        for where in replaced:
            log.warning("%s: an unsafe URL was replaced by about:invalid", where)
        return Raw(html)

    def render(self, component: str, /, **values: Any) -> Raw:
        """Render the component of legacy file name ``component``: its override
        when the application gives one, else the built-in component."""
        legacy = self._legacy.get(component)
        if legacy is not None:
            return render_legacy(component, legacy, values)
        name = LEGACY.get(component)
        if name is None:
            raise TemplateError(f"unknown component {component!r}")
        given = contract_values(component, SHAPES[name], values)
        page = (self._prepared or self.prepare()).page
        return self.placed(page.render(name, given, Raw, datetime.UTC))


def render_legacy(
    component: str, compiled: core.AdminTemplate, values: dict[str, Any]
) -> Raw:
    try:
        return Raw(compiled.render(values, Raw))
    except KeyError as exc:
        key = exc.args[0]
        raise TemplateError(f"{component}: no value for {key!r}") from None
    except TypeError as exc:
        key = exc.args[0]
        raise TemplateError(
            f"{component}: {key!r} is raw but not a Raw value"
        ) from None
