"""``ui.Page`` and ``ui.PageRenderer``: the document, its headers, the theme
stylesheet route, statuses, startup refusals and the read-only rule."""

from __future__ import annotations

import datetime
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from hinoki import Hinoki, Mount, admin, http, ui
from hinoki.ai.mcpapp import expose_as_mcp
from hinoki.errors import Conflict, RegistrationError
from hinoki.runtime.kiso import KisoWorker
from hinoki.settings import AppSettings
from hinoki.testing import ASGIClient
from hinoki.ui.page import CONTENT_SECURITY_POLICY
from hinoki.ui.templates import Raw
from tests.kisoservertest import fetch

WHEN = datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.UTC)


def page_app(
    renderer: ui.PageRenderer, *, settings: AppSettings | None = None
) -> Hinoki:
    @http.get("/card", renderers=[renderer])
    async def card() -> ui.Page:
        return ui.Page(
            ui.Section(
                "User",
                ui.Details({"Login": Raw("<b>ann</b>"), "Since": WHEN}),
                ui.Table(("Name", "State"), [("Ann", ui.Badge("Active", "ok"))]),
            ),
            ui.Text("Usage <is> fine"),
            title="Ann <3",
            subtitle="Support view",
            stylesheets=["/static/card.css"],
            scripts=["/static/card.js"],
        )

    @http.get("/gone", renderers=[renderer])
    async def gone() -> ui.Page | http.HTML:
        return renderer.respond(
            ui.Page(ui.Text("No such user."), title="Gone"), status=404
        )

    @http.get("/made", renderers=[renderer], status=201)
    async def made() -> ui.Page:
        return ui.Page(title="Made")

    @http.get("/broken", renderers=[renderer])
    async def broken() -> ui.Page:
        raise Conflict("taken")

    return Hinoki(settings=settings, include=[renderer, card, gone, made, broken])


def renderer(**options: object) -> ui.PageRenderer:
    return ui.PageRenderer(site="Support", **options)  # type: ignore[arg-type]


async def test_a_page_is_a_whole_document_with_escaped_values() -> None:
    pages = renderer(theme="paper", stylesheets=["/static/app.css"])
    async with ASGIClient(page_app(pages)) as client:
        found = await client.get("/card")
    body = found.body
    token = pages.prepared.token
    assert found.status == 200
    assert found.headers["content-type"] == "text/html; charset=utf-8"
    assert body.startswith('<!doctype html>\n<html lang="en" data-theme="paper">')
    assert "<title>Ann &lt;3 · Support</title>" in body
    assert f'<link rel="stylesheet" href="/_ui/paper.css?v={token}">' in body
    # The renderer's stylesheets come before the page's own; scripts defer.
    assert body.index('href="/static/app.css"') < body.index('href="/static/card.css"')
    assert '<script src="/static/card.js" defer></script>' in body
    assert 'id="i-' in body  # the icon sprite is inline
    assert '<a class="hn-skip" href="#main">' in body
    assert '<main id="main" class="hn-main hn-ui" tabindex="-1">' in body
    assert "<h1>Ann &lt;3</h1><p>Support view</p>" in body
    assert "&lt;b&gt;ann&lt;/b&gt;" in body  # Raw is escaped in a cell
    assert "<b>ann</b>" not in body
    assert "2026-01-01 12:00" in body
    assert "Usage &lt;is&gt; fine" in body
    assert 'class="hn-badge' in body
    assert "<script>" not in body and " style=" not in body


async def test_a_page_carries_its_policy_and_no_store() -> None:
    async with ASGIClient(page_app(renderer())) as client:
        found = await client.get("/card")
    assert found.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert found.headers["cache-control"] == "no-store"
    assert found.headers["x-content-type-options"] == "nosniff"


async def test_respond_and_the_route_status_keep_the_headers() -> None:
    async with ASGIClient(page_app(renderer()), strict_errors=False) as client:
        gone = await client.get("/gone")
        made = await client.get("/made")
        broken = await client.get("/broken")
    assert gone.status == 404
    assert "No such user." in gone.body
    assert made.status == 201
    for answer in (gone, made):
        assert answer.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
        assert answer.headers["cache-control"] == "no-store"
    # An error keeps the application's JSON contract.
    assert broken.status == 409
    assert broken.headers["content-type"] == "application/json"
    assert "content-security-policy" not in broken.headers


async def test_the_theme_stylesheet_route() -> None:
    pages = renderer(theme="console")
    app = page_app(pages)
    async with ASGIClient(app) as client:
        token = pages.prepared.token
        current = await client.get("/_ui/console.css", query=f"v={token}")
        stale = await client.get("/_ui/console.css", query="v=old")
        plain = await client.get("/_ui/console.css")
        head = await client.request("HEAD", "/_ui/console.css")
    assert current.status == 200
    assert current.headers["content-type"] == "text/css; charset=utf-8"
    assert current.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert stale.headers["cache-control"] == "no-cache"
    assert plain.headers["cache-control"] == "no-cache"
    assert head.status == 200
    assert head.raw == b""
    css = current.body
    assert ':root[data-theme="console"]' in css  # the theme's tokens
    assert ".hn-ui {" in css  # ui.css after base.css
    assert css.index(".hn-main {") < css.index(".hn-ui {")
    assert re.fullmatch(r"[0-9a-f]{10}", token)
    assert "/_ui/console.css" not in app.openapi()["paths"]
    assert "/card" in app.openapi()["paths"]


async def test_a_mounted_renderer_links_its_mounted_stylesheet() -> None:
    pages = renderer()

    @http.get("/p", renderers=[pages])
    async def page() -> ui.Page:
        return ui.Page(title="P")

    app = Hinoki(include=[Mount("/support", pages, page)])
    async with ASGIClient(app) as client:
        found = await client.get("/support/p")
        css = await client.get("/support/_ui/studio.css")
    assert f'href="/support/_ui/studio.css?v={pages.prepared.token}"' in found.body
    assert css.status == 200


async def test_a_renderer_the_app_does_not_include_stops_startup() -> None:
    pages = renderer()

    @http.get("/p", renderers=[pages])
    async def page() -> ui.Page:
        return ui.Page(title="P")

    app = Hinoki(include=[page])
    with pytest.raises(RegistrationError, match="does not include; add it"):
        async with ASGIClient(app):
            pass


def test_two_renderers_at_one_stylesheet_path_are_refused_by_name() -> None:
    with pytest.raises(RegistrationError) as refused:
        Hinoki(include=[ui.PageRenderer(), ui.PageRenderer()])
    message = str(refused.value)
    assert "two ui.PageRenderer serve /_ui/studio.css" in message
    assert "assets=" in message
    assert "crud(" not in message


def test_the_renderer_reads_nothing_before_startup() -> None:
    pages = renderer()
    with pytest.raises(RuntimeError, match="has not started"):
        pages.respond(ui.Page(title="P"))
    Hinoki(include=[pages])
    with pytest.raises(RuntimeError, match="has not started"):
        _ = pages.prepared


def test_an_included_renderer_is_not_an_admin() -> None:
    assert not Hinoki(include=[renderer()]).has_admin


async def test_the_page_shows_times_in_the_app_timezone() -> None:
    settings = AppSettings(timezone="Europe/Rome")
    async with ASGIClient(page_app(renderer(), settings=settings)) as client:
        found = await client.get("/card")
    assert "2026-01-01 13:00" in found.body


def test_a_renderer_shared_by_apps_with_different_timezones_is_refused() -> None:
    pages = renderer()
    Hinoki(settings=AppSettings(timezone="Europe/Rome"), include=[pages])
    with pytest.raises(RegistrationError, match="different timezones"):
        Hinoki(settings=AppSettings(timezone="Asia/Tokyo"), include=[pages])


@pytest.mark.parametrize(
    "blocks",
    [
        (admin.Form(),),
        (admin.Section("Actions", admin.ActionButton("Go", "/admin/go")),),
        (ui.Table(("Do",), [(admin.ActionButton("Go", "/admin/go"),)]),),
        (ui.Details({"Do": admin.ActionButton("Go", "/admin/go")}),),
        (ui.Page(title="Inner"),),
        ("plain text",),
    ],
)
def test_a_page_refuses_what_is_not_a_read_only_block(
    blocks: tuple[object, ...],
) -> None:
    with pytest.raises(TypeError, match="ui pages are read-only"):
        ui.Page(*blocks, title="P")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "path",
    [
        "//evil.example/x.css",
        "https://cdn.example/x.css",
        "javascript:x",
        '/a"b',
        "x.css",
    ],
)
def test_only_same_origin_paths_are_linked(path: str) -> None:
    with pytest.raises(ValueError, match="same-origin path"):
        ui.PageRenderer(stylesheets=[path])
    with pytest.raises(ValueError, match="same-origin path"):
        ui.Page(title="P", scripts=[path])


def test_renderer_options_are_checked() -> None:
    with pytest.raises(TypeError, match="list of paths"):
        ui.PageRenderer(scripts="/x.js")
    with pytest.raises(ValueError, match="assets"):
        ui.PageRenderer(assets="/_ui/")
    with pytest.raises(ValueError, match="language tag"):
        ui.PageRenderer(lang='en" onload="x')
    with pytest.raises(ValueError, match="needs a title"):
        ui.Page(title=" ")


def test_the_renderer_renders_only_pages() -> None:
    pages = renderer()
    with pytest.raises(TypeError, match=r"renders a ui\.Page, not str"):
        pages.render("<p>x</p>", None)  # type: ignore[arg-type]


def test_the_admin_and_ui_share_their_blocks() -> None:
    for name in ("Section", "Text", "Notice", "Table", "Details", "Stats", "Chart"):
        assert getattr(admin, name) is getattr(ui, name)
    for name in ("Badge", "Avatar", "Stat", "Link", "Tone", "Theme", "THEMES"):
        assert getattr(admin, name) is getattr(ui, name)
    assert issubclass(admin.ActionButton, ui.Block)


@asynccontextmanager
async def serving(app: Hinoki) -> AsyncIterator[int]:
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        yield port
    finally:
        await worker.stop()


@pytest.mark.runtime
async def test_a_page_and_its_stylesheet_on_a_real_server() -> None:
    pages = renderer()
    async with serving(page_app(pages)) as port:
        found = await fetch(port, "GET", "/card")
        head = await fetch(port, "HEAD", "/card")
        gone = await fetch(port, "GET", "/gone")
        css = await fetch(port, "GET", f"/_ui/studio.css?v={pages.prepared.token}")
    for answer in (found, head, gone):
        names = [name.lower() for name, _ in answer.headers]
        assert names.count("content-security-policy") == 1
        assert names.count("cache-control") == 1
        headers = {name.lower(): value for name, value in answer.headers}
        assert headers["content-security-policy"] == CONTENT_SECURITY_POLICY
        assert headers["cache-control"] == "no-store"
    assert found.status == 200
    assert b"<h1>Ann &lt;3</h1>" in found.body
    assert head.status == 200
    assert head.body == b""
    assert gone.status == 404
    css_headers = {name.lower(): value for name, value in css.headers}
    assert css_headers["cache-control"] == "public, max-age=31536000, immutable"


def test_a_ui_route_is_html_in_the_openapi_document() -> None:
    document = page_app(renderer()).openapi()
    card = document["paths"]["/card"]["get"]["responses"]["200"]["content"]
    assert card == {"text/html; charset=utf-8": {"schema": {}}}
    assert "schemas" not in document.get("components", {})
    gone = document["paths"]["/gone"]["get"]["responses"]["200"]["content"]
    assert list(gone) == ["text/html"]  # an http.HTML arm describes itself


def test_mcp_selection_skips_the_stylesheet_route() -> None:
    app = page_app(renderer())
    tools = expose_as_mcp(app, tools=["*"], access=None, public=True)
    app.include(*tools)
    assert "/_ui/studio.css" not in app.openapi()["paths"]
