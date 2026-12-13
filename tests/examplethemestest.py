"""The example themes of ``examples/themes``: ``ledger`` (extends studio) and
``blank`` (extends nothing), as written in the templating design's worked
examples. Each passes ``hinoki check --theme`` and renders an admin list and
a ui page with the elements every document keeps: the skip link, one
``id="main"``, the scripts and the csrf value in every post form."""

import re
import weakref
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from hinoki import Access, Hinoki, http, ui
from hinoki.__main__ import main
from hinoki.admin import Admin
from hinoki.auth import BaseAuth, Caller
from hinoki.db import Database, DatabaseModule
from hinoki.orm import Model, pk, use_database
from hinoki.settings import AdminSettings, AppSettings, Secret
from hinoki.testing import ASGIClient
from hinoki.ui import components as ui_components
from hinoki.ui import templates as ui_templates

THEMES = Path(__file__).parents[1] / "examples" / "themes"
LEDGER = THEMES / "ledger"
BLANK = THEMES / "blank"
SECRET = Secret("s" * 40)
FORM = re.compile(r"<form\b([^>]*)>(.*?)</form>", re.DOTALL)
STYLESHEET = re.compile(r'<link rel="stylesheet" href="([^"]+)">')


class Open(BaseAuth[str]):
    async def authenticate(self, credentials: object) -> Caller[str]:
        return Caller(id="ops", user="ops", permissions=frozenset({"*"}))


class ExampleNote(Model, table="example_theme_notes"):
    id: int = pk()
    title: str


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ui_templates, "PREPARED", weakref.WeakSet())
    # As in `hinoki check --theme`: no application is imported, so a
    # ui.Component another test module defines is not a source here.
    found = ui_components.subclasses
    monkeypatch.setattr(
        ui_components,
        "subclasses",
        lambda root: (c for c in found(root) if c.__module__.startswith("hinoki.")),
    )


def build_app(theme: Path, url: str) -> Hinoki:
    site = Admin(
        access=Access(auth=Open(), permissions=[]),
        secret=SECRET,
        theme=theme,
        site="Ledger books",
        show_count=True,
    )
    site.register(ExampleNote)
    pages = ui.PageRenderer(site="Support", theme=theme, scripts=("/static/app.js",))

    @http.get("/ui/report", renderers=[pages])
    async def report() -> ui.Page:
        return ui.Page(ui.Section("Totals", ui.Text("All good")), title="Report")

    return Hinoki(
        settings=AppSettings(admin=AdminSettings(secret=SECRET)),
        include=[site, pages, report],
        modules=[DatabaseModule(url, max_size=2)],
    )


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[tuple[Database, str]]:
    url = f"sqlite://{tmp_path / 'themes.sqlite3'}"
    db = await Database.connect(url, max_size=2)
    await db.aexecute(
        "CREATE TABLE example_theme_notes (id integer PRIMARY KEY, title text NOT NULL)"
    )
    await db.aexecute(
        "INSERT INTO example_theme_notes (id, title) VALUES (1, 'Audit'), (2, 'Close')"
    )
    yield db, url
    db.close()


async def fetch(
    database: tuple[Database, str], theme: Path, *paths: str
) -> list[tuple[int, str]]:
    db, url = database
    with use_database(db):
        async with ASGIClient(build_app(theme, url), strict_errors=False) as client:
            pages = []
            for path in paths:
                reply = await client.get(path)
                pages.append((reply.status, str(reply.body)))
            for found in [STYLESHEET.search(html) for _, html in pages]:
                assert found is not None
                where, _, query = found.group(1).partition("?")
                reply = await client.get(where, query=query)
                pages.append((reply.status, str(reply.body)))
    return pages


def assert_document(html: str, script: str) -> None:
    assert html.count('<a class="hn-skip" href="#main">Skip to content</a>') == 1
    assert html.count('id="main"') == 1
    assert script in html
    for attributes, body in FORM.findall(html):
        if 'method="post"' in attributes:
            assert '<input type="hidden" name="csrf" value="' in body, attributes


@pytest.mark.parametrize("theme", [LEDGER, BLANK], ids=["ledger", "blank"])
def test_the_example_theme_passes_hinoki_check(
    theme: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)  # no hinoki.toml: --theme needs no project
    assert main(["check", "--theme", str(theme)]) == 0


def test_the_example_themes_load() -> None:
    ledger = ui.Theme.load(LEDGER)
    blank = ui.Theme.load(BLANK)
    assert (ledger.name, ledger.label, ledger.edit, ledger.list_style) == (
        "ledger",
        "Ledger",
        "page",
        "rows",
    )
    assert ledger.light["accent"] == "#0f5132"
    assert ledger.dark["accent"] == "#6fd3a6"
    assert (blank.name, blank.label) == ("blank", "Blank")
    assert blank.light == {}
    assert blank.dark == {}


async def test_ledger_renders_its_header_navigation_and_footer(
    database: tuple[Database, str],
) -> None:
    pages = await fetch(database, LEDGER, "/admin/example-theme-notes", "/ui/report")
    (status, admin), (ui_status, report), (_, admin_css), (_, ui_css) = pages
    assert (status, ui_status) == (200, 200)
    assert_document(admin, '<script src="/admin/static/admin.js?v=')
    assert_document(report, '<script src="/static/app.js" defer></script>')
    assert '<header class="lg-header">' in admin
    assert "hn-sidebar" not in admin
    assert (
        '<a class="lg-pill" href="/admin/example-theme-notes" aria-current="page">'
        'Example notes<span class="lg-count">2</span></a>'
    ) in admin
    assert '<a class="lg-pill" href="/admin">Overview</a>' in admin
    assert '<footer class="lg-footer">Ledger books</footer></body>' in admin
    assert '<footer class="lg-footer">Support</footer></body>' in report
    assert "<title>Report · Support</title>" in report
    for css in (admin_css, ui_css):
        assert ".lg-header" in css
        assert "--hn-accent:#0f5132" in css
        assert re.search(r'url\("[^"]*assets/ledger/inter\.woff2\?v=[^"]+"\)', css)


async def test_blank_renders_without_base_css_and_hides_the_bulk_bar(
    database: tuple[Database, str],
) -> None:
    pages = await fetch(database, BLANK, "/admin/example-theme-notes", "/ui/report")
    (status, admin), (ui_status, report), (_, admin_css), (_, ui_css) = pages
    assert (status, ui_status) == (200, 200)
    assert_document(admin, '<script src="/admin/static/admin.js?v=')
    assert_document(report, '<script src="/static/app.js" defer></script>')
    assert '<div class="hn-bulkbar" data-hn-bulkbar hidden>' in admin
    assert '<aside class="hn-sidebar"' in admin
    for css in (admin_css, ui_css):
        assert ".hn-visually-hidden { position: absolute;" in css
        assert "--hn-" not in css  # no tokens, and no base.css or ui.css reading them
        assert ".hn-bulkbar" not in css
