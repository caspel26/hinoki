"""Whole HTML pages built from blocks: ``ui.Page`` and ``ui.PageRenderer``.

    pages = ui.PageRenderer(theme="paper", site="Support")

    @http.get("/support/users/{user_id}", renderers=[pages])
    async def user_card(user_id: UUID) -> ui.Page:
        return ui.Page(ui.Section("User", ui.Details({...})), title="User")

    app = Hinoki(include=[pages, user_card])

The renderer is included in the application: under ``{assets}`` it serves its
theme stylesheet, ``{assets}/{theme}.css``, built when each worker starts
(never at import), and the files of a directory theme's ``assets/``,
``{assets}/assets/{theme}/{file}``. Every page is sent with a strict
``Content-Security-Policy`` and ``Cache-Control: no-store``; the page holds
no inline script or style, so the policy blocks nothing it needs.
"""

from __future__ import annotations

import datetime
import hashlib
import os
import re
import threading
import types
from collections.abc import Iterator, Sequence
from datetime import tzinfo
from pathlib import Path
from typing import Any

from hinoki.api import API
from hinoki.errors import RegistrationError
from hinoki.http.request import Request
from hinoki.http.response import HTML, Response
from hinoki.http.static import class_name
from hinoki.renderers import Renderer
from hinoki.routing import ASSET_ATTR, THEME_ASSETS_ATTR, Options, RouteDeclaration
from hinoki.ui.blocks import Block, Details, Section, Table
from hinoki.ui.components import Component
from hinoki.ui.fragments import LOGO_PATH, Fragments
from hinoki.ui.parts import Link
from hinoki.ui.render import RENDERERS, Context, render_blocks
from hinoki.ui.templates import ASSETS, Raw, Templates, TemplatesDirectory, escape
from hinoki.ui.theme_sources import (
    ThemeChoice,
    ThemeRequest,
    asset_answer,
    choose,
    shown,
)
from hinoki.ui.themes import THEMES, Theme
from hinoki.ui.uses import Use

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; frame-ancestors 'none'; form-action 'self'; "
    "base-uri 'none'; object-src 'none'"
)
PAGE_HEADERS: tuple[tuple[str, str], ...] = (
    ("content-security-policy", CONTENT_SECURITY_POLICY),
    ("cache-control", "no-store"),
)
PUBLIC_REASON = "the stylesheet of ui pages, the same for everyone"
IMMUTABLE = "public, max-age=31536000, immutable"
LANG = re.compile(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*")
ASSETS_PATH = re.compile(r"(?:/[A-Za-z0-9._~-]+)+")


def same_origin_paths(option: str, paths: Sequence[str]) -> tuple[str, ...]:
    """Paths on this origin only: ``/x``, never ``//host``, a scheme or a quote."""
    if isinstance(paths, str):
        raise TypeError(f"{option} takes a list of paths, not one string")
    found = tuple(paths)
    for path in found:
        if not isinstance(path, str) or not LOGO_PATH.fullmatch(path):
            raise ValueError(
                f"{option}: {path!r} is not a same-origin path such as "
                "'/static/app.css' (the page's CSP only allows its own origin)"
            )
    return found


def cells_of(block: object) -> Iterator[object]:
    """The values a table or a record holds, where a block cannot go."""
    if isinstance(block, Table):
        for row in block.rows:
            yield from row
    elif isinstance(block, Details):
        yield from block.fields.values()


CELL_BLOCKS: tuple[type, ...] = (Component, Link, Use)  # blocks a cell may hold


def read_only(value: object) -> bool:
    """Whether a ui page may hold ``value`` as a block: a ``hinoki.ui`` block
    or a component, never a form or an action button."""
    return type(value) in RENDERERS or isinstance(value, Component)


def check_blocks(blocks: Sequence[object], where: str) -> None:
    """Only the read-only blocks of ``hinoki.ui`` and components, in sections
    or not; forms and action buttons belong to admin pages."""
    for block in blocks:
        if not read_only(block):
            kind = "an admin block" if isinstance(block, Block) else "not a block"
            raise TypeError(
                f"{where} cannot hold {type(block).__name__}: it is {kind}; "
                "ui pages are read-only"
            )
        if isinstance(block, Section):
            check_blocks(block.blocks, where)
        for value in cells_of(block):
            if isinstance(value, Block) and not isinstance(value, CELL_BLOCKS):
                raise TypeError(
                    f"{where} cannot hold {type(value).__name__} in a cell: "
                    "ui pages are read-only"
                )


class Page(Block):
    """A whole HTML page: ``title`` (the ``<title>`` and the ``<h1>``), an
    optional ``subtitle``, and blocks. ``stylesheets`` and ``scripts`` are
    same-origin paths added after the renderer's own; a script is loaded with
    ``defer``. Forms and action buttons are refused (``TypeError``): a ui page
    is read-only."""

    __slots__ = ("blocks", "scripts", "stylesheets", "subtitle", "title")

    def __init__(
        self,
        *blocks: Block,
        title: str,
        subtitle: str = "",
        stylesheets: Sequence[str] = (),
        scripts: Sequence[str] = (),
    ) -> None:
        if not isinstance(title, str) or not title.strip():
            raise ValueError("a ui.Page needs a title")
        check_blocks(blocks, "a ui.Page")
        self.blocks = blocks
        self.title = title
        self.subtitle = subtitle
        self.stylesheets = same_origin_paths("stylesheets", stylesheets)
        self.scripts = same_origin_paths("scripts", scripts)


class Prepared:
    """What a renderer reads once per process: templates and its stylesheet."""

    __slots__ = ("stylesheet", "templates", "token")

    def __init__(
        self,
        choice: ThemeChoice,
        directories: Sequence[TemplatesDirectory],
        owner: str,
        theme_base: Path | None = None,
    ) -> None:
        self.templates = Templates(
            None, choice, directories=directories, owner=owner, theme_base=theme_base
        )
        theme = self.templates.theme
        self.templates.prepare()
        css = [
            (ASSETS / name).read_text(encoding="utf-8")
            for name in ("base.css", "ui.css")
            if theme.base_styles
        ]
        css.append(theme.tokens_css())
        self.stylesheet = "\n".join(css).encode()
        self.token = hashlib.sha256(self.stylesheet).hexdigest()[:10]


class PageRenderer(Renderer):
    """Renders a ``ui.Page`` as a complete HTML document with a theme.

    Include it in the application (``include=[pages, ...]``): it serves its
    stylesheet at ``{assets}/{theme}.css`` under the mount around it, and a
    directory theme's assets at ``{assets}/assets/{theme}/{file}``. A route
    that renders with a renderer the application does not include stops
    startup. ``site`` is added to every ``<title>``; ``stylesheets`` and
    ``scripts`` are same-origin paths on every page. Each renderer owns its
    ``assets`` path: two renderers need two ``assets`` paths.

    ``theme`` is a built-in name, a ``ui.Theme``, the name of an installed
    theme or the path of a theme directory; a name or path is read when the
    renderer starts, a relative path against the directory of ``hinoki.toml``.
    Without one, the renderer uses ``[ui] theme`` from ``hinoki.toml``, else
    ``studio``.

    ``respond(page, status=404)`` answers another status with the same
    headers; annotate the route ``-> ui.Page | http.HTML``.

    ``templates`` is a directory of template-only components,
    ``components/<Name>.html``, read when the renderer starts: a component
    there wins over one of the same name in the app's templates directory
    (``[ui] templates`` in ``hinoki.toml``) and over a built-in one. A relative
    path is resolved against the current directory when the renderer starts.
    """

    media_type = "text/html; charset=utf-8"
    consumes_objects = True

    def __init__(
        self,
        *,
        assets: str = "/_ui",
        theme: str | os.PathLike[str] | Theme | None = None,
        site: str = "",
        stylesheets: Sequence[str] = (),
        scripts: Sequence[str] = (),
        lang: str = "en",
        templates: str | os.PathLike[str] | None = None,
    ) -> None:
        if templates is not None and not isinstance(templates, str | os.PathLike):
            raise TypeError(
                "templates must be a path to a directory (a str or a Path), "
                f"not {type(templates).__name__}"
            )
        if not isinstance(assets, str) or not ASSETS_PATH.fullmatch(assets):
            raise ValueError(
                f"assets must be a literal path such as '/_ui', got {assets!r}"
            )
        if not isinstance(lang, str) or not LANG.fullmatch(lang):
            raise ValueError(f"lang must be a language tag such as 'en', got {lang!r}")
        self.assets = assets
        self._theme_given = theme is not None
        self.choice: ThemeChoice = (
            choose(theme, "ui.PageRenderer(theme=...)")
            if theme is not None
            else THEMES["studio"]
        )
        self.theme_base: Path | None = None
        self.site = site
        self.stylesheets = same_origin_paths("stylesheets", stylesheets)
        self.scripts = same_origin_paths("scripts", scripts)
        self.lang = lang
        self.templates_directory = Path(templates) if templates is not None else None
        self._templates_shown = os.fspath(templates) if templates is not None else ""
        self._app_templates: TemplatesDirectory | None = None
        self.mount: str | None = None
        self.timezone: tzinfo = datetime.UTC
        self._bound_timezone: tzinfo | None = None
        self._prepared: Prepared | None = None
        self._api: type[API] | None = None
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"ui.PageRenderer(theme={shown(self.choice)!r}, assets={self.assets!r})"

    @property
    def theme(self) -> Theme:
        """The theme, once read; a name or path is read when the renderer starts."""
        if self._prepared is not None:
            return self._prepared.templates.theme
        if isinstance(self.choice, ThemeRequest):
            raise RuntimeError(f"{self!r} reads its theme when the application starts")
        return self.choice

    def bind_theme(self, choice: ThemeChoice | None, base: Path | None) -> None:
        """Called by ``Hinoki.prepare()``: ``[ui] theme`` when the renderer was
        given none, and the directory a relative theme path is read from."""
        if choice is not None and not self._theme_given:
            self.choice = choice
        self.theme_base = base

    @property
    def stylesheet_path(self) -> str:
        """Where the theme stylesheet is served, under the mount around it."""
        return f"{self.mount or ''}{self.assets}/{self.theme.name}.css"

    def bind_mount(self, mount: str) -> None:
        """Called by ``Hinoki.include`` with the prefix of the ``Mount`` around it."""
        if "{" in mount:
            raise RegistrationError(
                f"{self!r} cannot sit under a path parameter ({mount})"
            )
        if self.mount is not None and self.mount != mount:
            raise RegistrationError(
                f"{self!r} is already included under {self.mount or '/'}; "
                "use one renderer per mount"
            )
        self.mount = mount

    def bind_timezone(self, timezone: tzinfo) -> None:
        """Use the including app's timezone; refuse apps with different ones."""
        bound = self._bound_timezone
        if bound is not None and str(bound) != str(timezone):
            raise RegistrationError(
                f"{self!r} cannot be shared by apps with different timezones"
            )
        self._bound_timezone = timezone
        self.timezone = timezone

    def bind_app_templates(self, directory: Path | TemplatesDirectory) -> None:
        """Read the app's templates directory too, below this renderer's own:
        ``Hinoki.prepare()`` passes ``[ui] templates`` before preparing it."""
        if not isinstance(directory, TemplatesDirectory):
            directory = TemplatesDirectory(Path(directory))
        self._app_templates = directory

    def directories(self) -> list[TemplatesDirectory]:
        """The template directories above the built-ins, top first; a relative
        ``templates=`` is resolved against the current directory now."""
        found = []
        given = self.templates_directory
        if given is not None:
            path, against = given.expanduser(), ""
            if not path.is_absolute():
                base = Path.cwd()
                path, against = (
                    base / path,
                    f"resolved against {base}, the current directory",
                )
            found.append(
                TemplatesDirectory(
                    path,
                    "override",
                    f"PageRenderer(templates={self._templates_shown!r})",
                    against,
                )
            )
        if self._app_templates is not None:
            found.append(self._app_templates)
        return found

    def prepare(self) -> None:
        """Read the templates and build the stylesheet, once per process."""
        with self._lock:
            if self._prepared is None:
                self._prepared = Prepared(
                    self.choice, self.directories(), repr(self), self.theme_base
                )

    @property
    def prepared(self) -> Prepared:
        if self._prepared is None:
            raise RuntimeError(
                f"{self!r} has not started: include it in the application, "
                "which reads its templates when it starts"
            )
        return self._prepared

    def api(self) -> type[API]:
        """The hidden ``API`` class serving the theme stylesheet."""
        if self._api is None:
            renderer = self
            options = Options(
                access=None,
                access_explicit=True,
                public_reason=PUBLIC_REASON,
                atomic=False,
                head=True,
            )

            async def serve(_api: API, request: Request, path: str) -> Response:
                """The theme stylesheet (``immutable`` only for the current
                ``v``) or one of the theme's assets."""
                return await renderer.answer(request, path)

            setattr(serve, ASSET_ATTR, True)  # never an MCP tool
            setattr(serve, THEME_ASSETS_ATTR, True)  # its tail names a theme asset
            namespace: dict[str, Any] = {
                "hide_from_docs": True,
                "serve": RouteDeclaration("GET", "/{*path}", options)(serve),
            }
            self._api = types.new_class(
                class_name(self.assets).replace("Static", "PageRenderer", 1),
                (API,),
                {"path": self.assets},
                lambda ns: ns.update(namespace),
            )
            self._api.__module__ = __name__
        return self._api

    async def answer(self, request: Request, path: str) -> Response:
        if path == f"{self.theme.name}.css":
            return self.stylesheet_response(request.GET.get("v"))
        file = path.removeprefix("assets/") if path.startswith("assets/") else ""
        return await asset_answer(self.theme, request, file)

    def stylesheet_response(self, version: str | None) -> Response:
        prepared = self.prepared
        cache = IMMUTABLE if version == prepared.token else "no-cache"
        return Response(
            200,
            prepared.stylesheet,
            [("cache-control", cache)],
            "text/css; charset=utf-8",
        )

    def can_render(self, value: object) -> bool:
        return isinstance(value, Page)

    def render(self, value: object, request: Request) -> bytes:  # noqa: ARG002
        if not isinstance(value, Page):
            raise TypeError(
                f"ui.PageRenderer renders a ui.Page, not {type(value).__name__}"
            )
        return self.document(value).encode()

    def response_headers(self, value: object) -> Sequence[tuple[str, str]]:  # noqa: ARG002
        return PAGE_HEADERS

    def respond(self, page: Page, *, status: int = 200) -> HTML:
        """The page as an ``http.HTML`` answer with ``status`` and the same
        headers as a rendered page."""
        if not isinstance(page, Page):
            raise TypeError(f"respond() takes a ui.Page, not {type(page).__name__}")
        return HTML(self.document(page), status, PAGE_HEADERS)

    def document(self, page: Page) -> str:
        """The complete HTML document of ``page``."""
        prepared = self.prepared
        templates = prepared.templates
        ctx = Context(
            templates=templates,
            fragments=Fragments(templates, self.timezone),
            owner=f"ui page {page.title!r}",
            label=page.title,
        )
        header = templates.render(
            "pageheader", title=page.title, subtitle=page.subtitle, actions=Raw("")
        )
        links = "".join(
            f'<link rel="stylesheet" href="{escape(path)}">\n'
            for path in (*self.stylesheets, *page.stylesheets)
        )
        scripts = "".join(
            f'<script src="{escape(path)}" defer></script>\n'
            for path in (*self.scripts, *page.scripts)
        )
        document = templates.render(
            "document",
            lang=self.lang,
            theme=self.theme.name,
            title=page.title,
            site=self.site,
            stylesheet=f"{self.stylesheet_path}?v={prepared.token}",
            links=Raw(links),
            scripts=Raw(scripts),
            sprite=templates.sprite,
            header=header,
            content=render_blocks(ctx, page.blocks),
        )
        return str(document)


__all__ = ["Page", "PageRenderer"]
