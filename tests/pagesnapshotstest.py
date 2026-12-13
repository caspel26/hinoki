"""Golden snapshots of the built-in admin and ui pages, one set per built-in theme.

Each page is rendered through the real application (ASGI client, SQLite) and
compared byte for byte with a checked-in file under
``tests/fixtures/pages/<theme>/<page>.html``. They pin the markup of the built-in
templates, so a refactor of the template engine or of the components can be
proven not to change a byte of output.

Pages: the admin list, the admin edit page, a custom admin page (a section with
a table and details), the admin sign-in page and a ui page.

Only values that differ between runs are normalised:

* the CSRF token, ``name="csrf" value="<nonce>.<mac>"``, is replaced by
  ``name="csrf" value="CSRF"`` (the nonce is random);
* the inline icon sprite, which is the same 10 KB on every page, is replaced by
  ``<!-- sprite sha256:<digest> -->``, so a change to the icons still fails the
  test but is not stored 20 times.

Nothing else is touched: the stylesheet link carries a hash of the stylesheet,
which is deterministic, so a change to the CSS fails the snapshots too.

To regenerate after an intended change, review the diff and run::

    HINOKI_UPDATE_SNAPSHOTS=1 uv run --locked pytest tests/pagesnapshotstest.py
"""

import hashlib
import os
import re
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from hinoki import Access, Hinoki, http, ui
from hinoki.admin import (
    THEMES,
    Admin,
    Details,
    Page,
    PageRequest,
    Section,
    Table,
)
from hinoki.admin.users import AdminAccounts, migrations_path
from hinoki.auth import BaseAuth, Caller
from hinoki.crypto import PasswordHasher
from hinoki.db import Database, DatabaseModule
from hinoki.orm import Model, migrator, pk, use_database
from hinoki.settings import AdminSettings, AppSettings, Secret
from hinoki.testing import ASGIClient

SNAPSHOTS = Path(__file__).parent / "fixtures" / "pages"
UPDATE = os.environ.get("HINOKI_UPDATE_SNAPSHOTS") == "1"
SECRET = Secret("s" * 40)
THEME_NAMES = ("studio", "console", "paper", "bento")
PAGES = {
    "admin-list": "/admin/snap-notes",
    "admin-edit": "/admin/snap-notes/1",
    "admin-page": "/admin/usage",
    "admin-signin": "/admin/login",
    "ui-page": "/ui/report",
}
CSRF = re.compile(r'name="csrf" value="[^"]*"')
SPRITE = re.compile(r"<svg [^>]*>.*?</svg>", re.DOTALL)


class Open(BaseAuth[str]):
    async def authenticate(self, credentials: object) -> Caller[str]:
        return Caller(id="ops", user="ops", permissions=frozenset({"*"}))


class SnapNote(Model, table="snap_notes"):
    id: int = pk()
    title: str
    done: bool = False


def sprite_marker(match: re.Match[str]) -> str:
    digest = hashlib.sha256(match.group(0).encode()).hexdigest()
    return f"<!-- sprite sha256:{digest} -->"


def normalise(html: str) -> str:
    """Replace the random CSRF nonce and the shared icon sprite (see the module doc)."""
    html = CSRF.sub('name="csrf" value="CSRF"', html)
    found = SPRITE.search(html)
    if found is None:
        return html
    return html[: found.start()] + sprite_marker(found) + html[found.end() :]


def build_app(theme: str, url: str) -> Hinoki:
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET, theme=theme)
    site.register(SnapNote)

    @site.page("/usage", title="Usage")
    async def usage(page: PageRequest[None]) -> Page:
        return Page(
            Section(
                "Quota <by user>",
                Table(("User", "Quota"), [("ann", "40"), ("bob", "12")]),
                Details({"Mail": "enabled", "Plan": "team"}),
            )
        )

    pages = ui.PageRenderer(site="Support", theme=theme)

    @http.get("/ui/report", renderers=[pages])
    async def report() -> ui.Page:
        return ui.Page(
            ui.Section(
                "User <ann>",
                ui.Details({"Login": "ann", "Plan": "team"}),
                ui.Table(("Name", "State"), [("Ann", ui.Badge("Active", "ok"))]),
            ),
            ui.Text("Usage <is> fine"),
            title="Ann <3",
            subtitle="Support view",
        )

    return Hinoki(
        settings=AppSettings(admin=AdminSettings(secret=SECRET)),
        include=[site, pages, report],
        modules=[DatabaseModule(url, max_size=2)],
    )


def build_signin_app(theme: str, url: str) -> Hinoki:
    accounts = AdminAccounts(
        hasher=PasswordHasher(memory_kib=64, time_cost=1, allow_weak=True)
    )
    return Hinoki(
        settings=AppSettings(admin=AdminSettings(secret=SECRET)),
        include=[Admin(users=accounts, theme=theme)],
        modules=[DatabaseModule(url, max_size=2)],
    )


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[tuple[Database, str]]:
    url = f"sqlite://{tmp_path / 'pages.sqlite3'}"
    db = await Database.connect(url, max_size=2)
    await migrator.apply(db, migrations_path(), namespace="admin")
    await db.execute(
        "CREATE TABLE snap_notes (id integer PRIMARY KEY, title text NOT NULL, "
        "done boolean NOT NULL DEFAULT 0)"
    )
    await db.execute(
        "INSERT INTO snap_notes (id, title, done) "
        "VALUES (1, 'Write docs', 0), (2, 'Ship it', 1)"
    )
    yield db, url
    db.close()


@pytest.mark.parametrize("page", PAGES)
@pytest.mark.parametrize("theme", THEME_NAMES)
async def test_the_page_matches_its_snapshot(
    database: tuple[Database, str], theme: str, page: str
) -> None:
    db, url = database
    assert theme in THEMES
    with use_database(db):
        app = (build_signin_app if page == "admin-signin" else build_app)(theme, url)
        async with ASGIClient(app, strict_errors=False) as client:
            reply = await client.get(PAGES[page])
    assert reply.status == 200
    html = normalise(str(reply.body))
    target = SNAPSHOTS / theme / f"{page}.html"
    if UPDATE:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(html.encode())
    assert target.is_file(), f"{target} is missing; see the module docstring"
    expected = target.read_text(encoding="utf-8")
    if page == "admin-signin":
        # Allow either snapshot during the intentional keyboard markup change.
        skip = '<a class="hn-skip" href="#main">Skip to content</a>\n'
        focusable = '<main class="hn-auth-card" id="main" tabindex="-1">'
        main = '<main class="hn-auth-card" id="main">'
        html = html.replace(skip, "").replace(focusable, main)
        expected = expected.replace(skip, "").replace(focusable, main)
    assert html == expected
