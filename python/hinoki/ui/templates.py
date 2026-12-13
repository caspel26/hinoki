"""The built-in components of the admin and ui pages, and the theme's assets.

Every built-in component is a page template, ``assets/components/<Name>.html``,
whose names and kinds are published in ``hinoki.ui.contexts`` (contract 1). They
are compiled together into one ``core.PageTemplate`` when the templates are
prepared: when the application starts (``Hinoki.prepare()``), or on first use.
Nothing is read when a ``Templates`` is created, apart from an override
directory.

Above the built-ins, a renderer may read directories of template-only
components, ``components/<Name>.html`` in the page syntax (``TemplatesDirectory``):
a ``ui.PageRenderer``'s own ``templates=`` directory (profile ``override``),
then the app's templates directory (``[ui] templates`` in ``hinoki.toml``,
profile ``component``). A directory theme's ``components/`` (profile
``theme``, with the components of the directory themes it extends under it)
sit between the two. They are read and composed with the built-ins in
``prepare()``; a call site that names an unknown component or parameter stops
it. ``PREPARED`` holds every prepared ``Templates`` of the process, which
``ui.use`` checks its names against.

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

import dataclasses
import datetime
import difflib
import functools
import logging
import re
import threading
import weakref
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from hinoki import core
from hinoki.ui.contexts import LEGACY, SHAPES, Shape, legacy_placeholders
from hinoki.ui.theme_sources import ThemeChoice, ThemeRequest, choose, load
from hinoki.ui.themes import Theme

ASSETS = Path(__file__).parent / "assets"
log = logging.getLogger("hinoki.ui")

BUILT_IN = "built-in"
"""The label of the level of the built-in components."""

MAX_SOURCE_BYTES = 256 * 1024  # the engine refuses more; a larger file is not read
MAX_DIRECTORY_FILES = 10_000  # the most component files one directory may hold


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


class Placed(str):
    """HTML Hinoki rendered from blocks for a ``ui.use`` call: the only value a
    template-only component places as html. A ``Raw`` or any other ``str``
    given to ``ui.use`` is text, escaped where it is placed."""

    __slots__ = ()


@dataclasses.dataclass(frozen=True, slots=True)
class TemplatesDirectory:
    """A directory of template-only components, ``components/<Name>.html``.

    ``kind`` is the profile its files are checked with (``"override"`` for a
    renderer's own directory, ``"component"`` for the app's); ``origin`` says
    where it was given and ``against`` how a relative path was resolved, for
    messages. Nothing is read until the templates are prepared."""

    path: Path
    kind: str = "component"
    origin: str = "app templates"
    against: str = ""

    @property
    def label(self) -> str:
        return "templates directory" if self.kind == "override" else "app templates"


def shown(path: Path) -> str:
    """``path`` as messages show it: relative to the current directory when
    it is inside it."""
    try:
        return path.relative_to(Path.cwd()).as_posix()
    except ValueError:
        return str(path)


def component_files(directory: TemplatesDirectory) -> Iterator[Path]:
    """Every ``.html`` file a templates directory holds where a component
    could be meant: at its top and anywhere under ``components/``."""
    root = directory.path
    if not root.is_dir():
        where = f" ({directory.against})" if directory.against else ""
        raise TemplateError(
            f"{directory.origin}: the directory {root} does not exist{where}"
        )
    yield from sorted(root.glob("*.html"))
    folder = root / "components"
    if folder.is_symlink():
        raise TemplateError(
            f"{shown(folder)}: a symbolic link is refused in a templates directory"
        )
    yield from sorted(folder.rglob("*.html"))


def component_file(root: Path, path: Path, owner: str) -> tuple[str, str, str]:
    """``(name, file, source)`` of the component file ``path`` under ``root``,
    or ``TemplateError`` for a link, an old admin file name, a name outside
    the grammar, a file too large or not UTF-8."""
    where = shown(path)
    if path.is_symlink():
        raise TemplateError(f"{where}: a symbolic link is refused in a {owner}")
    relative = path.relative_to(root).as_posix()
    stem = relative.removeprefix("components/").removesuffix(".html")
    if relative.startswith("components/") and stem in LEGACY:
        raise TemplateError(
            f"{where}: an old admin file name is read only by Admin(templates=...); "
            f"name it components/{LEGACY[stem]}.html"
        )
    try:
        name = core.component_file_name(relative)
    except ValueError as exc:
        raise TemplateError(f"{shown(root)}/{exc}") from None
    if path.stat().st_size > MAX_SOURCE_BYTES:
        raise TemplateError(f"{where}: a template is at most {MAX_SOURCE_BYTES} bytes")
    try:
        return name, where, path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise TemplateError(f"{where}: not valid UTF-8") from None


def directory_source(directory: TemplatesDirectory, path: Path) -> tuple[str, str, str]:
    """``(name, file, source)`` of one file of a templates directory, which
    adds components and replaces no built-in one."""
    name, where, source = component_file(directory.path, path, "templates directory")
    if name in SHAPES:
        raise TemplateError(
            f"{where}: {name} is a built-in component; a templates directory adds "
            "components and does not replace a built-in one"
        )
    return name, where, source


def theme_level(
    root: Path, name: str
) -> tuple[str, str, list[tuple[str, str, str]]] | None:
    """The level of the components of the directory theme at ``root``: every
    ``.html`` file under ``components/``, no link anywhere."""
    folder = root / "components"
    if folder.is_symlink():
        raise TemplateError(f"{shown(folder)}: a symbolic link is refused in a theme")
    if not folder.exists():
        return None
    files: list[tuple[str, str, str]] = []
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            raise TemplateError(f"{shown(path)}: a symbolic link is refused in a theme")
        if path.suffix != ".html" or path.is_dir():
            continue
        if len(files) >= MAX_DIRECTORY_FILES:
            raise TemplateError(
                f"{shown(folder)}: a theme holds at most {MAX_DIRECTORY_FILES} "
                "components"
            )
        files.append(contract_padded(*component_file(root, path, "theme")))
    return f"theme {name}", "theme", files


SECTION = re.compile(r"\{%-?\s*section\s+([A-Za-z_]\w*)")


def contract_padded(name: str, file: str, source: str) -> tuple[str, str, str]:
    """A theme's built-in component takes every value of its contract, as its
    callers give them, while it reads any subset: each contract name it does
    not fill as a section is read by an empty ``if`` after the source."""
    shape = SHAPES.get(name)
    if shape is None:
        return name, file, source
    filled = set(SECTION.findall(source))
    padding = "".join(
        f"{{% if {each} %}}{{% endif %}}" for each in shape.names if each not in filled
    )
    return name, file, source + padding


TEMPLATE_TAG = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.DOTALL)


def name_offset(source: str, name: str) -> int | None:
    """Where a template tag of ``source`` first reads the value ``name``."""
    word = re.compile(rf"(?<![\w.]){re.escape(name)}(?![\w])")
    for tag in TEMPLATE_TAG.finditer(source):
        found = word.search(tag.group())
        if found is not None:
            return tag.start() + found.start()
    return None


def contract_problem(file: str, source: str, shape: Shape, extra: str) -> PageProblem:
    """The problem of a theme's component reading ``extra``, which its
    contract does not give, placed where its source first reads it."""
    close = difflib.get_close_matches(extra, shape.names, n=1)
    hint = (
        f"; did you mean {close[0]!r}?"
        if close
        else f"; its values are {', '.join(shape.names)}"
    )
    message = f"{extra!r} is not a value of {shape.name} (contract 1){hint}"
    offset = name_offset(source, extra)
    if offset is None:
        return file, "theme-contract", None, None, message
    before = source[:offset]
    line = before.count("\n") + 1
    return file, "theme-contract", line, offset - before.rfind("\n"), message


def check_theme_contract(
    page: core.PageTemplate,
    levels: list[tuple[str, str, list[tuple[str, str, str]]]],
) -> None:
    """A theme's built-in component reads only the names of its contract;
    every component reading another name is listed."""
    problems: list[PageProblem] = []
    for _, kind, files in levels:
        for name, file, source in files if kind == "theme" else ():
            shape = SHAPES.get(name)
            if shape is None:
                continue
            read = {each for each, _ in page.parameters(name)}
            problems += [
                contract_problem(file, source, shape, extra)
                for extra in sorted(read - set(shape.names))
            ]
    if problems:
        file, _, line, column, message = problems[0]
        where = f"{file}:{line}:{column}" if line else file
        raise TemplateError(f"{where}: {message}", problems=problems)


def levels_of(
    theme: Theme, directories: Sequence[TemplatesDirectory]
) -> list[tuple[str, str, list[tuple[str, str, str]]]]:
    """The levels above the built-ins, top first: a renderer's own directory,
    the theme's chain (child first), then the app's templates."""
    levels = [directory_level(each) for each in directories if each.kind == "override"]
    for each in theme.chain:
        level = theme_level(each.root, each.name)
        if level is not None:
            levels.append(level)
    levels += [directory_level(each) for each in directories if each.kind != "override"]
    return levels


def directory_level(
    directory: TemplatesDirectory,
) -> tuple[str, str, list[tuple[str, str, str]]]:
    """The level of ``core.PageTemplate`` a templates directory gives."""
    files: list[tuple[str, str, str]] = []
    for path in component_files(directory):
        if len(files) >= MAX_DIRECTORY_FILES:
            raise TemplateError(
                f"{shown(directory.path)}: a templates directory holds at most "
                f"{MAX_DIRECTORY_FILES} components"
            )
        files.append(directory_source(directory, path))
    return directory.label, directory.kind, files


def escape(value: object) -> Raw:
    """HTML-escape any value (attributes included) into a ``Raw`` string."""
    return Raw(core.html_escape(str(value)))


def placeholders(source: str) -> set[tuple[str, bool]]:
    """Every ``(name, is_raw)`` placeholder in a component's source."""
    return set(core.template_placeholders(source))


class Prepared:
    """What the built-in components read from disk, once: the compiled
    components, the icon sprite, the stylesheet and the admin script."""

    __slots__ = ("names", "page", "params", "script", "sources", "sprite", "stylesheet")

    def __init__(
        self,
        theme: Theme,
        directory: Path | None,
        directories: Sequence[TemplatesDirectory] = (),
    ) -> None:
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
        self.page, self.params = compose_levels(levels_of(theme, directories), files)
        self.names = frozenset(self.params)
        self.sprite = Raw(read(ASSETS / "icons.svg"))
        parts = [read(ASSETS / "base.css")] if theme.base_styles else []
        parts.append(theme.tokens_css())
        if directory is not None and (directory / "admin.css").is_file():
            parts.append(read(directory / "admin.css"))
        # Structure, then the theme's tokens, then the application's admin.css,
        # so an application can override anything last.
        self.stylesheet = "\n".join(parts).encode()
        self.script = (ASSETS / "admin.js").read_bytes()


def compose_levels(
    levels: list[tuple[str, str, list[tuple[str, str, str]]]],
    builtins: list[tuple[str, str, str]],
) -> tuple[core.PageTemplate, dict[str, dict[str, bool]]]:
    from hinoki.ui.components import (  # noqa: PLC0415 - components imports Templates
        check_page_fields,
        file_class_specs,
    )

    names = {name for _, _, files in levels for name, _, _ in files}
    overrides = {
        name
        for _, kind, files in levels
        if kind in {"override", "theme"}
        for name, _, _ in files
    }
    specs = file_class_specs(names, overrides)
    blocks = {
        name: [field.name for field in fields if field.slot]
        for name, fields in specs.items()
    }
    page = core.PageTemplate([*levels, (BUILT_IN, "override", builtins)], blocks=blocks)
    check_theme_contract(page, levels)
    params = {
        name: dict(page.parameters(name))
        for name in names.union(name for name, _, _ in builtins)
    }
    for name, fields in specs.items():
        check_page_fields(params[name], fields)
    return page, params


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def component_source(folder: Path, shape: Shape) -> str:
    """The source of a built-in component; an inline one without the final
    newline its file ends with."""
    source = read(folder / f"{shape.name}.html")
    return source.removesuffix("\n") if shape.inline else source


def contract_value(legacy: str, shape: Shape, name: str, value: object) -> object:
    """One value of a built-in component: text as ``str()`` shows it, html
    only as a ``Raw`` value, data as given."""
    if name in shape.text:
        return value if type(value) is str else str(value)
    if name in shape.blocks and not isinstance(value, Raw):
        raise TemplateError(f"{legacy}: {name!r} is raw but not a Raw value")
    return value


def contract_values(
    legacy: str, shape: Shape, values: Mapping[str, object]
) -> dict[str, object]:
    """The values of a built-in component from the legacy values of ``legacy``:
    a text value as ``str()`` shows it, an html value as given (``Raw``), and a
    flag from the markup the legacy value held. A name given only for a
    theme's version may be left out."""
    given: dict[str, object] = {}
    try:
        for name in (*shape.text, *shape.blocks, *shape.data):
            if name in values or name not in shape.theme_only:
                given[name] = contract_value(legacy, shape, name, values[name])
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
        self,
        directory: str | Path | None = None,
        theme: str | ThemeChoice = "studio",
        *,
        directories: Sequence[TemplatesDirectory] = (),
        owner: str = "admin",
        theme_base: Path | None = None,
    ) -> None:
        self.directory = Path(directory) if directory else None
        self.directories = tuple(directories)  # above the built-ins, top first
        self.owner = owner
        self.choice = theme if isinstance(theme, ThemeRequest) else choose(theme, owner)
        self.theme_base = theme_base  # where a relative theme path is read from
        self._theme = self.choice if isinstance(self.choice, Theme) else None
        self._theme_lock = threading.Lock()
        self.check_overrides()
        self.overrides = self.read_overrides()
        self._legacy = {
            name: core.AdminTemplate(src) for name, src in self.overrides.items()
        }
        self._prepared: Prepared | None = None
        self._lock = threading.Lock()

    @property
    def theme(self) -> Theme:
        """The theme, read from its directory the first time it is needed."""
        theme = self._theme
        if theme is None:
            with self._theme_lock:
                if self._theme is None:
                    self._theme = load(self.choice, self.theme_base)
                theme = self._theme
        return theme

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
                    self._prepared = Prepared(
                        self.theme, self.directory, self.directories
                    )
                    warn_differences(self)
                    PREPARED.add(self)
                prepared = self._prepared
        return prepared

    def parameters(self, name: str) -> dict[str, bool] | None:
        """The parameters of the component ``name`` here, as ``{name:
        required}``, or ``None`` when no component has that name."""
        return self.prepare().params.get(name)

    def use(
        self, name: str, values: dict[str, object], timezone: datetime.tzinfo
    ) -> Raw:
        """Render the component ``name`` for ``ui.use``: only ``Placed``
        values are html; datetimes are shown in ``timezone``."""
        page = (self._prepared or self.prepare()).page
        return self.placed(page.render(name, values, Placed, timezone))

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
        shape = SHAPES[name]
        given = contract_values(component, shape, values)
        prepared = self._prepared or self.prepare()
        read = prepared.params.get(name, {})
        for unread in (n for n in shape.theme_only if n in given and n not in read):
            del given[unread]
        return self.placed(prepared.page.render(name, given, Raw, datetime.UTC))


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


PREPARED: weakref.WeakSet[Templates] = weakref.WeakSet()
"""Every ``Templates`` prepared in this process and still alive."""


def suggestion(word: str, names: Iterable[str]) -> str:
    close = difflib.get_close_matches(word, sorted(names), n=1)
    return f"; did you mean {close[0]}?" if close else ""


def required_names(templates: Templates, name: str) -> frozenset[str] | None:
    found = templates.parameters(name)
    if found is None:
        return None
    return frozenset(param for param, required in found.items() if required)


def warn_differences(templates: Templates) -> None:
    """Warn when a component this ``templates`` shares with another prepared
    one needs other parameters there: a ``ui.use`` call must suit both."""
    prepared = templates.prepare()  # already prepared: no lock is taken
    for other in list(PREPARED):
        for name in sorted(prepared.names & other.prepare().names):
            mine = required_names(templates, name) or frozenset()
            theirs = required_names(other, name) or frozenset()
            for extra in sorted(mine ^ theirs):
                needs, peer = (
                    (templates, other) if extra in mine else (other, templates)
                )
                log.warning(
                    "%s needs %s in %s but not in %s; ui.use calls must pass it",
                    name,
                    extra,
                    describe(needs),
                    describe(peer),
                )


def describe(templates: Templates) -> str:
    return f"{templates.owner} (theme {templates.theme.name})"


def check_use(name: str, given: Iterable[str]) -> None:
    """Refuse a ``ui.use`` call that no prepared renderer could place: an
    unknown component, or a parameter no renderer's component takes. Without
    a prepared renderer the call is checked when it is rendered."""
    known = list(PREPARED)
    if not known:
        return
    params: set[str] = set()
    found = False
    for templates in known:
        taken = templates.parameters(name)
        if taken is not None:
            found = True
            params.update(taken)
    if not found:
        names = set().union(*(each.prepare().names for each in known))
        raise TypeError(
            f"ui.use({name!r}): no component named {name} in any configured "
            f"renderer{suggestion(name, names)}"
        )
    for key in given:
        if key not in params:
            raise TypeError(
                f"ui.use({name!r}, {key}=...): {name} has no parameter {key} in "
                f"any configured theme{suggestion(key, params)}"
            )
