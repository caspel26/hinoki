"""A directory theme's assets are served next to the stylesheet that names
them, through a static manifest built when the theme is loaded, with
content-hashed addresses; nothing outside the theme's ``assets/`` is served."""

from __future__ import annotations

import io
import re
from pathlib import Path

import pytest

from hinoki import Access, Hinoki, http, ui
from hinoki.admin import Admin
from hinoki.auth import BaseAuth
from hinoki.db import DatabaseModule
from hinoki.settings import AppSettings
from hinoki.testing import ASGIClient, Response
from hinoki.ui import theme_directory
from hinoki.wsgi import WSGIAdapter

FONT = b"wOF2 font bytes"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
SVG_POLICY = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox"


class Nobody(BaseAuth[str]):
    async def authenticate(self, credentials: object) -> None:
        return None


def write_theme(
    root: Path, name: str = "ledger", *, extends: str = "studio", css: str = ""
) -> Path:
    (root / "assets" / "icons").mkdir(parents=True, exist_ok=True)
    (root / "theme.toml").write_text(
        f'[theme]\nname = "{name}"\nlabel = "{name.title()}"\ncontract = 1\n'
        f'extends = "{extends}"\ncss = ["theme.css"]\n',
        encoding="utf-8",
    )
    (root / "theme.css").write_text(
        css
        or (
            '@font-face { font-family: Inter; src: url("assets/inter.woff2") '
            'format("woff2") }\n.lg-mark { background: url(assets/icons/mark.svg) }'
        ),
        encoding="utf-8",
    )
    (root / "assets" / "inter.woff2").write_bytes(FONT)
    (root / "assets" / "icons" / "mark.svg").write_bytes(SVG)
    return root


def versioned(css: str, path: str) -> str:
    found = re.search(rf'url\("({re.escape(path)}\?v=[^"]+)"\)', css)
    assert found is not None, css
    return found.group(1)


def admin_app(
    theme: ui.Theme | None, database: Path, hosts: tuple[str, ...] = ("*",)
) -> tuple[Admin, Hinoki]:
    site = Admin(access=Access(auth=Nobody()), secret="s" * 40, theme=theme)
    app = Hinoki(
        settings=AppSettings(allowed_hosts=hosts),
        include=[site.api()],
        modules=[DatabaseModule(f"sqlite://{database / 'admin.sqlite3'}")],
    )
    return site, app


async def fetch(client: ASGIClient, address: str) -> Response:
    path, _, query = address.partition("?")
    return await client.get(path, query=query)


def test_asset_references_carry_the_theme_and_a_content_token(tmp_path: Path) -> None:
    theme = ui.Theme.load(write_theme(tmp_path / "ledger"))
    css = theme.tokens_css()
    font = versioned(css, "assets/ledger/inter.woff2")
    versioned(css, "assets/ledger/icons/mark.svg")
    assert 'url("assets/inter.woff2")' not in css
    assert font.rsplit("?v=", 1)[1]


async def test_the_admin_serves_the_theme_assets(tmp_path: Path) -> None:
    theme = ui.Theme.load(write_theme(tmp_path / "ledger"))
    _, app = admin_app(theme, tmp_path)
    async with ASGIClient(app) as client:
        css = (await client.get("/admin/static/admin.css")).body
        font = versioned(css, "assets/ledger/inter.woff2")
        found = await fetch(client, f"/admin/static/{font}")
        stale = await fetch(client, "/admin/static/assets/ledger/inter.woff2?v=old")
        svg = await client.get("/admin/static/assets/ledger/icons/mark.svg")
    assert found.status == 200
    assert found.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert stale.status == 200
    assert stale.headers["cache-control"] != "public, max-age=31536000, immutable"
    assert svg.headers["content-type"] == "image/svg+xml"
    assert svg.headers["content-security-policy"] == SVG_POLICY


@pytest.mark.parametrize(
    "path",
    [
        "assets/ledger/theme.toml",
        "assets/ledger/../theme.css",
        "assets/ledger/%2e%2e/theme.toml",
        "assets/other/inter.woff2",
        "assets/ledger",
        "assets/ledger/",
        "assets/inter.woff2",
    ],
)
async def test_nothing_outside_the_theme_assets_is_served(
    tmp_path: Path, path: str
) -> None:
    theme = ui.Theme.load(write_theme(tmp_path / "ledger"))
    _, app = admin_app(theme, tmp_path)
    async with ASGIClient(app) as client:
        found = await client.get(f"/admin/static/{path}")
    assert found.status == 404


async def test_a_file_added_after_loading_is_not_served(tmp_path: Path) -> None:
    root = write_theme(tmp_path / "ledger")
    theme = ui.Theme.load(root)
    (root / "assets" / "later.png").write_bytes(b"png")
    _, app = admin_app(theme, tmp_path)
    async with ASGIClient(app) as client:
        found = await client.get("/admin/static/assets/ledger/later.png")
    assert found.status == 404


def test_the_served_files_must_match_the_checked_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = write_theme(tmp_path / "ledger", css=".x { color: red }")
    checked = theme_directory.asset_names

    def fewer(directory: Path) -> tuple[str, ...]:
        return checked(directory)[:1]

    monkeypatch.setattr(theme_directory, "asset_names", fewer)
    with pytest.raises(ValueError, match="changed while"):
        ui.Theme.load(root)


async def test_a_built_in_theme_serves_no_assets(tmp_path: Path) -> None:
    _, app = admin_app(None, tmp_path)
    async with ASGIClient(app) as client:
        found = await client.get("/admin/static/assets/studio/x.png")
    assert found.status == 404


async def test_a_page_renderer_serves_the_theme_assets(tmp_path: Path) -> None:
    theme = ui.Theme.load(write_theme(tmp_path / "ledger"))
    pages = ui.PageRenderer(theme=theme)

    @http.get("/p", renderers=[pages])
    async def page() -> ui.Page:
        return ui.Page(title="P")

    async with ASGIClient(Hinoki(include=[pages, page])) as client:
        body = (await client.get("/p")).body
        css = (await fetch(client, f"/_ui/ledger.css?v={pages.prepared.token}")).body
        font = versioned(css, "assets/ledger/inter.woff2")
        found = await fetch(client, f"/_ui/{font}")
        missing = await client.get("/_ui/studio.css")
    assert 'href="/_ui/ledger.css?v=' in body
    assert found.status == 200
    assert found.raw == FONT
    assert missing.status == 404


async def test_a_parent_theme_serves_its_own_assets(tmp_path: Path) -> None:
    write_theme(tmp_path / "base", "base")
    child = write_theme(
        tmp_path / "child",
        "child",
        extends="../base",
        css='.c { background: url("assets/inter.woff2") }',
    )
    theme = ui.Theme.load(child)
    css = theme.tokens_css()
    parent = versioned(css, "assets/base/inter.woff2")
    own = versioned(css, "assets/child/inter.woff2")
    _, app = admin_app(theme, tmp_path)
    async with ASGIClient(app) as client:
        assert (await fetch(client, f"/admin/static/{parent}")).status == 200
        assert (await fetch(client, f"/admin/static/{own}")).status == 200


@pytest.mark.parametrize(
    "reference",
    [
        'url("fonts/inter.woff2")',
        'url("./assets/inter.woff2")',
        'url("assets/../theme.toml")',
        'url("../theme.toml")',
    ],
)
def test_a_relative_reference_must_name_a_theme_asset(
    tmp_path: Path, reference: str
) -> None:
    root = write_theme(tmp_path / "ledger", css=f".x {{ background: {reference} }}")
    with pytest.raises(ValueError, match=r"theme.css"):
        ui.Theme.load(root)


def test_a_token_value_can_name_an_asset(tmp_path: Path) -> None:
    root = write_theme(tmp_path / "ledger", css=".x { color: red }")
    manifest = root / "theme.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8")
        + '[tokens]\nmark = "url(assets/icons/mark.svg)"\n',
        encoding="utf-8",
    )
    theme = ui.Theme.load(root)
    assert theme.fixed["mark"].startswith('url("assets/ledger/icons/mark.svg?v=')


def wsgi_get(app: Hinoki, path: str) -> tuple[str, bytes]:
    adapter = WSGIAdapter(app)
    seen: list[str] = []
    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": path,
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "80",
        "HTTP_HOST": "localhost",
        "wsgi.url_scheme": "http",
        "wsgi.input": io.BytesIO(b""),
    }
    try:
        body = b"".join(adapter(environ, lambda status, _h: seen.append(status)))
    finally:
        adapter.close()
    return seen[0], body


def test_the_wsgi_adapter_serves_the_admin_theme_assets(tmp_path: Path) -> None:
    theme = ui.Theme.load(write_theme(tmp_path / "ledger"))
    _, app = admin_app(theme, tmp_path, ("localhost",))
    status, body = wsgi_get(app, "/admin/static/assets/ledger/inter.woff2")
    assert status.startswith("200")
    assert body == FONT


def test_the_wsgi_adapter_serves_a_renderer_theme_asset(tmp_path: Path) -> None:
    theme = ui.Theme.load(write_theme(tmp_path / "ledger"))
    app = Hinoki(include=[ui.PageRenderer(theme=theme)])
    status, body = wsgi_get(app, "/_ui/assets/ledger/icons/mark.svg")
    assert status.startswith("200")
    assert body == SVG


@pytest.mark.parametrize(
    ("limit", "message"),
    [("ASSET_FILE_BYTES", "exceeds 8 bytes"), ("ASSET_TOTAL_BYTES", "in total")],
)
def test_theme_assets_are_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, message: str
) -> None:
    bound = 8 if limit == "ASSET_FILE_BYTES" else 50
    monkeypatch.setattr(theme_directory, limit, bound)
    with pytest.raises(ValueError, match=message):
        ui.Theme.load(write_theme(tmp_path / "ledger", css=".x { color: red }"))
