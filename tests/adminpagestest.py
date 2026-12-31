"""Custom admin pages: access, grants, CSRF, forms, notices, escaping, registration."""

import contextlib
import datetime
import enum
import logging
import os
import re
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, ClassVar
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID, uuid4

import pytest

from hinoki import Field, Hinoki, Schema
from hinoki.admin import (
    ActionButton,
    ActionRequest,
    Admin,
    Avatar,
    Badge,
    Block,
    Details,
    Form,
    FormError,
    Link,
    ModelAdmin,
    Notice,
    Page,
    PageRequest,
    Redirect,
    Refusal,
    Section,
    Stat,
    Stats,
    Table,
    Text,
)
from hinoki.admin.pages import View, render_form
from hinoki.admin.site import allows, check_narrowed, row_permission
from hinoki.admin.templates import Raw, Templates
from hinoki.admin.users import AdminUser, migrations_path
from hinoki.auth import BaseAuth, Caller
from hinoki.db import Database, DatabaseModule, Deadlock
from hinoki.errors import NotFound, RegistrationError
from hinoki.fields import Secret
from hinoki.orm import (
    Model,
    OnDelete,
    Q,
    QuerySet,
    SoftDeleteModel,
    current_database,
    field,
    foreign_key,
    migrator,
    use_database,
)
from hinoki.orm.relations import Related
from hinoki.settings import AdminSettings, AppSettings
from hinoki.testing import ASGIClient, Response
from tests.adminusersuitest import (
    FORM,
    OTHER,
    PASSWORD,
    accounts,
    post,
    sign_in,
    token_of,
)

SECRET = "s" * 40
EXPIRED = "The form expired or is invalid. Reload and try again."


class Plan(enum.Enum):
    FREE = "free"
    PRO = "pro"


class PageNote(Model, table="pg_notes"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    title: str


class Lookup(Schema):
    email: Annotated[str, Field(max_length=20)]
    pin: Secret | None = None
    plan: Plan = Plan.FREE
    qty: int = 1
    agree: bool = False
    news: bool = True


class Resend(Schema):
    email: Annotated[str, Field(max_length=40)]


calls: list[str] = []
logged: list[str] = []


def results(
    columns: Sequence[str], rows: Sequence[Sequence[object]], *, empty: str
) -> Section:
    return Section("Matches <i>", Table(columns, rows, empty=empty))


def actions(buttons: Sequence[ActionButton], note: str) -> tuple[Block, ...]:
    if not buttons:
        return ()
    return (Section("Actions", *buttons), Text(note))


def summary(note: str, rows: Sequence[Sequence[object]]) -> tuple[Block, ...]:
    return (Text(note), Table(("Title <th>",), rows))


def card() -> Section:
    return Section("Inner", Text("x"))


def with_form() -> tuple[Block, ...]:
    return (Form(),)


def build_site() -> Admin:
    """An admin with form pages, one behind a model grant, and GET-only pages."""
    site = Admin(users=accounts())
    site.register(PageNote)
    add_lookup_pages(site)
    add_read_pages(site)
    add_broken_pages(site)
    add_write_pages(site)
    add_component_pages(site)
    return site


def add_lookup_pages(site: Admin) -> None:
    @site.page(
        "/user-lookup",
        title="User lookup",
        nav_group="Support <b>",
        icon="search",
        form=Lookup,
    )
    async def user_lookup(page: PageRequest[Lookup]) -> Page:
        calls.append("lookup")
        if page.data is not None:
            await PageNote.acreate(title=page.data.email)
            if page.data.email == "boom@x":
                raise FormError({"email": "No customer has that address.", "x": "Odd"})
            if page.data.email == "refuse@x":
                raise Refusal("The directory is closed.")
        rows = [[page.data.email, Badge("active", "ok")]] if page.data else []
        return Page(
            Form(submit="Look up", initial={"plan": Plan.PRO}),
            Section("Result <i>", Table(("Email", "State"), rows, empty="Nothing.")),
            Text("<script>alert(1)</script>"),
            subtitle="Find a <customer>.",
        )

    @site.page(
        "/resend-invite",
        title="Resend invite",
        nav_group="Support <b>",
        form=Resend,
        permission="pg-notes:change",
        notices={"sent": "Invitation <b>sent</b>."},
    )
    async def resend_invite(page: PageRequest[Resend]) -> Page | Redirect:
        calls.append("resend")
        if page.data is not None:
            return Redirect(notice="sent" if page.data.email != "bad" else "nope")
        return Page(Text("Sends the sign-up email again."), Form(submit="Resend"))


def add_read_pages(site: Admin) -> None:
    @site.page("/sales", title="Sales", nav_group="Reports", icon="chart-line")
    async def sales(page: PageRequest[None]) -> Page:
        return Page(
            Stats(Stat("Orders today", 7, icon="package")),
            Table(
                ("Order", "Link", "Raw", "Who", ""),
                [
                    [
                        "<b>1</b>",
                        Link("x <y>", "javascript:alert(1)"),
                        "<u>raw</u>",
                        Avatar("Ada"),
                        Link("Open", "/admin/pg-notes"),
                    ]
                ],
            ),
            Notice("Heads <up>", kind="error"),
        )

    @site.page("/plain", title="Plain")
    async def plain(page: PageRequest[None]) -> Page:
        return Page(Text("Plain page."))


def add_broken_pages(site: Admin) -> None:
    @site.page("/no-savepoint", title="No savepoint", form=Resend, atomic=False)
    async def no_savepoint(page: PageRequest[Resend]) -> Page:
        return Page(Table(("Link",), [[Link("Again", page.url(a="1", b="x"))]]))

    @site.page("/wrong-dict", title="Wrong dict")
    async def wrong_dict(page: PageRequest[None]) -> Any:
        return {"a": 1}

    @site.page("/wrong-form", title="Wrong form")
    async def wrong_form(page: PageRequest[None]) -> Page:
        return Page(Form())

    @site.page("/two-forms", title="Two forms", form=Resend)
    async def two_forms(page: PageRequest[Resend]) -> Page:
        return Page(Form(), Section("S", Form()))

    @site.page("/bad-block", title="Bad block")
    async def bad_block(page: PageRequest[None]) -> Page:
        return Page("plain text")  # type: ignore[arg-type]

    @site.page("/raises", title="Raises")
    async def raises(page: PageRequest[None]) -> Page:
        raise FormError({"": "nope"})


def add_write_pages(site: Admin) -> None:
    @site.page("/write-then-break", title="Write then break", form=Resend)
    async def write_then_break(page: PageRequest[Resend]) -> Any:
        if page.data is None:
            return Page(Form())
        await PageNote.acreate(title=page.data.email)
        broken: dict[str, Any] = {
            "redirect": Redirect(notice="undeclared"),
            "dict": {"a": 1},
            "forms": Page(Form(), Section("S", Form())),
            "block": Page("plain text"),  # type: ignore[arg-type]
        }
        return broken[page.data.email]

    @site.page("/db-fail", title="DB fail", form=Resend)
    async def db_fail(page: PageRequest[Resend]) -> Page:
        if page.data is not None:
            await PageNote.acreate(title=page.data.email)
            await current_database().aexecute("INSERT INTO no_such_table VALUES (1)")
        return Page(Form())

    @site.page("/twins", title="Twins")
    async def twins(page: PageRequest[None]) -> Page:
        return Page(Section("Same", Text("one")), Section("Same", Text("two")))


def add_component_pages(site: Admin) -> None:
    @site.page("/composed", title="Composed")
    async def composed(page: PageRequest[None]) -> Page:
        publish = ActionButton("Publish <b>", page.admin_url("composed", "publish"))
        return Page(
            results(("Name <th>",), [["<script>cell</script>"]], empty="unused"),
            results(("Name",), [], empty="<script>empty</script>"),
            *actions([publish], "<b>note</b>"),
            *actions([], "never shown"),
        )

    @site.page("/record", title="Record")
    async def record(page: PageRequest[None]) -> Page:
        fields: dict[str, object] = {
            "Title": "A title",
            "State": Badge("live", "ok"),
            "Author": Avatar("Ada"),
            "Open": Link("Notes", "/admin/pg-notes"),
            "Run": ActionButton("Publish", page.admin_url("record", "publish")),
            "When": datetime.datetime(2026, 3, 4, 5, 6, tzinfo=datetime.UTC),
        }
        return Page(Details(fields))

    @site.page("/record-hostile", title="Hostile record")
    async def record_hostile(page: PageRequest[None]) -> Page:
        return Page(
            Details(
                {
                    "<script>label</script>": "<script>value</script>",
                    "Raw": Raw("<script>raw</script>"),
                }
            )
        )

    @site.page("/record-empty", title="Empty record")
    async def record_empty(page: PageRequest[None]) -> Page:
        return Page(Details({}, empty="No <values>."))

    @site.page("/record-in-section", title="Record in section")
    async def record_in_section(page: PageRequest[None]) -> Page:
        return Page(Section("Card", Details({"In": 1})), Details({"Out": 2}))

    @site.page("/composed-in-section", title="Composed in section")
    async def composed_in_section(page: PageRequest[None]) -> Page:
        return Page(
            Section(
                "Card <i>",
                Text("x"),
                *summary("<script>note</script>", [["<u>row</u>"]]),
            )
        )

    @site.page("/component-nesting", title="Component nesting")
    async def component_nesting(page: PageRequest[None]) -> Page:
        return Page(Section("Outer", card()))

    @site.page("/component-two-forms", title="Component two forms", form=Resend)
    async def component_two_forms(page: PageRequest[Resend]) -> Page:
        return Page(*with_form(), *with_form())


@pytest.fixture(autouse=True)
def reset_calls() -> None:
    calls.clear()


OWN_TABLES = (
    "pg_notes, hinoki_admin_sessions, hinoki_admin_grants, hinoki_admin_users, "
    "hinoki_admin_login_windows, hinoki_admin_rate_limits, hinoki_admin_mfa, "
    "hinoki_admin_recovery_codes, hinoki_admin_pending_sessions"
)


async def drop_postgres_tables(database: Database) -> None:
    """Leave the disposable test database as it was found."""
    await database.aexecute(f"DROP TABLE IF EXISTS {OWN_TABLES} CASCADE")
    await database.aexecute("DELETE FROM hinoki_migrations WHERE name LIKE 'admin:%'")


@contextlib.asynccontextmanager
async def open_world(url: str) -> AsyncIterator[tuple[ASGIClient, Database]]:
    database = await Database.connect(url, max_size=2)
    postgres = url.startswith("postgres")
    if postgres:
        await migrator.apply(database, migrations_path(), namespace="admin")
        await drop_postgres_tables(database)
    await migrator.apply(database, migrations_path(), namespace="admin")
    key = "uuid" if postgres else "text"
    await database.aexecute(
        f"CREATE TABLE pg_notes (id {key} PRIMARY KEY, title text NOT NULL)"
    )
    app = Hinoki(
        settings=AppSettings(admin=AdminSettings(secret=Secret(SECRET))),
        include=[build_site()],
        modules=[DatabaseModule(url, max_size=2)],
    )
    try:
        with use_database(database):
            async with ASGIClient(app) as client:
                yield client, database
    finally:
        if postgres:
            await drop_postgres_tables(database)
        database.close()


@pytest.fixture
async def world(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> AsyncIterator[tuple[ASGIClient, Database]]:
    caplog.set_level(logging.ERROR)
    async with open_world(f"sqlite://{tmp_path / 'pages.sqlite3'}") as opened:
        yield opened


@pytest.fixture
async def postgres_world(
    caplog: pytest.LogCaptureFixture,
) -> AsyncIterator[tuple[ASGIClient, Database]]:
    caplog.set_level(logging.ERROR)
    url = os.environ.get("HINOKI_TEST_DATABASE_URL", "")
    if not url.startswith("postgres"):
        pytest.skip("HINOKI_TEST_DATABASE_URL is not a PostgreSQL database")
    async with open_world(url) as opened:
        yield opened


async def staff(client: ASGIClient, *grants: tuple[str, str]) -> dict[str, str]:
    """Sign in as a user who holds exactly ``grants``."""
    service = accounts()
    user = await service.create_user("staff", PASSWORD)
    await service.set_grants(user, set(grants))
    return await sign_in(client, "staff")


async def root(client: ASGIClient) -> dict[str, str]:
    await accounts().create_user("root", PASSWORD, superuser=True)
    return await sign_in(client, "root")


async def submit(
    client: ASGIClient,
    headers: dict[str, str],
    path: str,
    *pairs: tuple[str, str],
) -> Response:
    return await post(client, path, headers, path, *pairs)


def body(reply: Response) -> str:
    return str(reply.body)


async def count_notes() -> int:
    return await PageNote.all().acount()


async def test_a_page_is_served_with_the_shell_and_the_security_headers(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    reply = await client.get("/admin/user-lookup", headers=headers)

    assert reply.status == 200  # not the model route, which would say "No such model."
    text = body(reply)
    assert "<h1>User lookup</h1>" in text
    assert "Find a &lt;customer&gt;." in text
    assert 'aria-current="page"' in text
    assert reply.headers["content-security-policy"].startswith("default-src 'self'")
    assert reply.headers["cache-control"] == "no-store"
    assert 'name="csrf"' in text


async def test_an_anonymous_visitor_is_sent_to_the_sign_in_page(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    for path in ("/admin/user-lookup", "/admin/sales"):
        reply = await client.get(path)
        assert (reply.status, reply.headers["location"]) == (303, "/admin/login")
    posted = await client.post("/admin/user-lookup", body=b"", headers=FORM)
    assert posted.status == 303
    assert calls == []


async def test_a_page_needs_its_own_grant_and_is_hidden_from_the_menu_without_it(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await staff(client, ("pg-notes", "view"))

    denied_get = await client.get("/admin/user-lookup", headers=headers)
    unknown = await client.get("/admin/no-such-slug", headers=headers)
    assert denied_get.status == unknown.status == 404
    assert "No such model." in body(denied_get)  # the same words as an unknown slug
    assert "No such page" not in body(denied_get)
    csrf = token_of(await client.get("/admin/pg-notes", headers=headers))
    denied = await client.post(
        "/admin/user-lookup",
        body=urlencode({"csrf": csrf, "email": "a@x"}).encode(),
        headers={**FORM, "cookie": f"{headers['cookie']}; hinoki_csrf={csrf}"},
    )
    assert denied.status == 404  # before the CSRF check: nothing is revealed
    assert calls == []
    home = body(await client.get("/admin", headers=headers))
    assert "/admin/user-lookup" not in home
    assert "Support" not in home

    service = accounts()
    user = await AdminUser.aget(username="staff")
    await service.set_grants(user, {("pg-notes", "view"), ("user-lookup", "view")})
    opened = await client.get("/admin/user-lookup", headers=headers)
    assert opened.status == 200
    assert "/admin/user-lookup" in body(await client.get("/admin", headers=headers))
    assert (await client.get("/admin/sales", headers=headers)).status == 404


async def test_a_superuser_opens_every_page(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)
    for path in ("user-lookup", "resend-invite", "sales", "plain"):
        assert (await client.get(f"/admin/{path}", headers=headers)).status == 200


async def test_a_page_can_reuse_a_model_grant(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    viewer = await staff(client, ("pg-notes", "view"))
    assert (await client.get("/admin/resend-invite", headers=viewer)).status == 404

    user = await AdminUser.aget(username="staff")
    await accounts().set_grants(user, {("pg-notes", "change")})
    assert (await client.get("/admin/resend-invite", headers=viewer)).status == 200


async def test_the_menu_lists_pages_after_the_models_under_escaped_group_headings(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    text = body(await client.get("/admin/plain", headers=headers))

    nav = text[text.index('aria-label="Models"') : text.index('aria-label="More"')]
    assert nav.index("/admin/pg-notes") < nav.index("/admin/plain")  # ungrouped first
    assert nav.index("/admin/plain") < nav.index("Support &lt;b&gt;")
    assert nav.index("Support &lt;b&gt;") < nav.index("/admin/user-lookup")
    assert nav.index("/admin/resend-invite") < nav.index("Reports")
    assert nav.index("Reports") < nav.index("/admin/sales")
    assert "<b>" not in nav
    assert nav.count('class="hn-nav-group"') == 2
    assert 'href="/admin/plain" aria-current="page"' in nav


@pytest.mark.parametrize("variant", ["missing", "other-cookie", "other-user"])
async def test_a_post_without_a_valid_csrf_token_never_reaches_the_handler(
    world: tuple[ASGIClient, Database], variant: str
) -> None:
    client, _ = world
    headers = await root(client)
    csrf = token_of(await client.get("/admin/user-lookup", headers=headers))
    other = token_of(await client.get("/admin/login"))  # signed for the sign-in
    calls.clear()
    sent = {"missing": "", "other-cookie": csrf, "other-user": other}[variant]
    cookie = {"missing": csrf, "other-cookie": other, "other-user": other}[variant]
    pairs = {"email": "a@x"} | ({"csrf": sent} if sent else {})

    reply = await client.post(
        "/admin/user-lookup",
        body=urlencode(pairs).encode(),
        headers={**FORM, "cookie": f"{headers['cookie']}; hinoki_csrf={cookie}"},
    )

    assert reply.status == 403
    assert EXPIRED in body(reply)
    assert calls == []
    assert await count_notes() == 0


async def test_a_cross_site_post_is_refused(world: tuple[ASGIClient, Database]) -> None:
    client, _ = world
    headers = await root(client)
    csrf = token_of(await client.get("/admin/user-lookup", headers=headers))
    calls.clear()

    reply = await client.post(
        "/admin/user-lookup",
        body=urlencode({"csrf": csrf, "email": "a@x"}).encode(),
        headers={
            **FORM,
            "cookie": f"{headers['cookie']}; hinoki_csrf={csrf}",
            "sec-fetch-site": "cross-site",
        },
    )

    assert reply.status == 403
    assert calls == []


async def test_a_page_without_a_form_has_no_post_route(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)
    csrf = token_of(await client.get("/admin/sales", headers=headers))

    reply = await client.post(
        "/admin/sales",
        body=urlencode({"csrf": csrf}).encode(),
        headers={**FORM, "cookie": f"{headers['cookie']}; hinoki_csrf={csrf}"},
    )

    assert reply.status == 405


async def test_a_valid_post_validates_the_schema_and_shows_the_result(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    reply = await submit(
        client,
        headers,
        "/admin/user-lookup",
        ("email", "ada@x"),
        ("plan", "pro"),
        ("qty", "3"),
        ("agree", "on"),
        ("unknown", "ignored"),  # an extra key never reaches the schema
    )

    assert reply.status == 200
    text = body(reply)
    assert "ada@x" in text and "active" in text
    assert await count_notes() == 1
    assert 'value="ada@x"' in text  # the submitted value is shown again
    assert '<option value="pro" selected>PRO</option>' in text


async def test_a_get_shows_the_initial_values_and_an_enum_as_a_select(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    text = body(await client.get("/admin/user-lookup", headers=headers))

    assert '<option value="pro" selected>PRO</option>' in text
    assert '<option value="free">FREE</option>' in text
    assert 'type="password"' in text
    assert 'maxlength="20"' in text


async def test_invalid_input_is_answered_422_with_the_errors_on_the_form(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    reply = await submit(
        client,
        headers,
        "/admin/user-lookup",
        ("email", "x" * 30),
        ("pin", "hunter2-secret"),
        ("qty", "many"),
    )

    assert reply.status == 422
    text = body(reply)
    assert 'id="e-email"' in text and "at most 20" in text
    assert 'aria-invalid="true"' in text
    assert 'role="alert"' in text and "Check the highlighted fields." in text
    assert 'value="' + "x" * 30 + '"' in text  # the submitted text is shown again
    assert "hunter2-secret" not in text  # a secret never is
    assert await count_notes() == 0
    assert calls == ["lookup", "lookup"]  # the token page, then one render call


async def test_a_missing_required_field_is_reported_on_that_field(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    reply = await submit(client, headers, "/admin/user-lookup", ("qty", "2"))

    assert reply.status == 422
    assert 'id="e-email"' in body(reply)


async def test_a_form_error_rolls_back_the_handlers_writes(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    reply = await submit(client, headers, "/admin/user-lookup", ("email", "boom@x"))

    assert reply.status == 422
    text = body(reply)
    assert "No customer has that address." in text
    assert "Odd" in text  # a message for an unknown field moves to the form level
    assert await count_notes() == 0


async def test_a_refusal_rolls_back_and_answers_409_with_its_message(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    reply = await submit(client, headers, "/admin/user-lookup", ("email", "refuse@x"))

    assert reply.status == 409
    assert "The directory is closed." in body(reply)
    assert await count_notes() == 0


async def test_a_redirect_carries_a_declared_notice_back_to_the_same_page(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    reply = await submit(client, headers, "/admin/resend-invite", ("email", "a@x"))

    assert reply.status == 303
    target = urlsplit(reply.headers["location"])
    assert target.path == "/admin/resend-invite"
    assert parse_qs(target.query) == {"done": ["page:resend-invite:sent"]}
    shown = body(await client.get(target.path, query=target.query, headers=headers))
    assert "Invitation &lt;b&gt;sent&lt;/b&gt;." in shown
    assert 'role="status"' in shown


@pytest.mark.parametrize(
    "done",
    ["page:resend-invite:bogus", "page:user-lookup:sent", "page:ghost:sent", "page:x"],
)
async def test_a_notice_that_the_page_did_not_declare_shows_nothing(
    world: tuple[ASGIClient, Database], done: str
) -> None:
    client, _ = world
    headers = await root(client)

    reply = await client.get(
        "/admin/resend-invite", query=f"done={done}", headers=headers
    )

    assert reply.status == 200
    assert "hn-tone-ok" not in body(reply)


async def test_a_notice_is_not_shown_to_someone_who_may_not_open_the_page(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await staff(client, ("pg-notes", "view"))

    reply = await client.get(
        "/admin", query="done=page:resend-invite:sent", headers=headers
    )

    assert "hn-tone-ok" not in body(reply)


async def test_a_redirect_to_an_undeclared_notice_is_a_server_error(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    reply = await submit(client, headers, "/admin/resend-invite", ("email", "bad"))

    assert reply.status == 500


async def test_everything_a_handler_supplies_is_escaped(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    text = body(await client.get("/admin/sales", headers=headers))
    lookup = body(await client.get("/admin/user-lookup", headers=headers))

    assert "&lt;b&gt;1&lt;/b&gt;" in text  # a cell
    assert "&lt;u&gt;raw&lt;/u&gt;" in text  # text is not trusted markup
    assert "Heads &lt;up&gt;" in text
    assert "javascript:" not in text.replace("x &lt;y&gt;", "")  # shown as text only
    assert "x &lt;y&gt;" in text
    assert 'href="/admin/pg-notes"' in text
    assert "<script>alert" not in lookup
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in lookup
    assert "Result &lt;i&gt;" in lookup  # a section title
    assert "<b>" not in text.split("<main")[1]


async def test_a_table_is_accessible_and_empty_states_say_so(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    sales = body(await client.get("/admin/sales", headers=headers))
    lookup = body(await client.get("/admin/user-lookup", headers=headers))

    assert '<th scope="col">Order</th>' in sales
    assert 'class="hn-datatable"' in sales
    assert '<caption class="hn-visually-hidden">Sales</caption>' in sales
    assert 'role="region" aria-label="Sales"' in sales
    assert '<p class="hn-empty">Nothing.</p>' in lookup
    assert 'class="hn-stat' in sales


async def test_blocks_from_components_render_in_order_and_are_escaped(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    reply = await client.get("/admin/composed", headers=headers)

    assert reply.status == 200
    main = body(reply).split("<main")[1]
    assert "<script" not in main.split("</main>")[0]
    assert "<b>" not in main
    assert "Matches &lt;i&gt;" in main
    assert "Name &lt;th&gt;" in main
    assert "&lt;script&gt;cell&lt;/script&gt;" in main
    assert "&lt;script&gt;empty&lt;/script&gt;" in main
    assert 'action="/admin/composed/publish"' in main
    assert 'name="csrf"' in main
    assert main.index("Matches &lt;i&gt;") < main.index("Publish &lt;b&gt;")
    assert main.index("Publish &lt;b&gt;") < main.index("&lt;b&gt;note&lt;/b&gt;")
    assert "never shown" not in main
    assert main.count(">Actions<") == 1


async def test_a_components_blocks_compose_inside_a_section(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    reply = await client.get("/admin/composed-in-section", headers=headers)

    assert reply.status == 200
    text = body(reply)
    assert len(set(re.findall(r'id="(hn-section-[^"]*)"', text))) == 1
    assert '<caption class="hn-visually-hidden">Card &lt;i&gt;</caption>' in text
    assert "&lt;script&gt;note&lt;/script&gt;" in text
    assert "&lt;u&gt;row&lt;/u&gt;" in text
    assert "<script>note" not in text


def main_of(reply: Response) -> str:
    return body(reply).split("<main")[1].split("</main>")[0]


async def test_details_lists_labels_and_values_in_order(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    main = main_of(await client.get("/admin/record", headers=headers))

    assert '<dl class="hn-details">' in main
    assert re.findall(r"<dt>(.*?)</dt>", main) == [
        "Title",
        "State",
        "Author",
        "Open",
        "Run",
        "When",
    ]
    assert main.count("<dd>") == 6
    assert "<dt>Title</dt><dd>A title</dd>" in main
    assert "hn-badge" in main
    assert "hn-avatar" in main
    assert '<a class="hn-rowlink" href="/admin/pg-notes">Notes</a>' in main
    assert 'action="/admin/record/publish"' in main
    assert 'name="csrf"' in main
    assert "2026-03-04" in main
    assert "+00:00" not in main


async def test_details_escapes_labels_and_values(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    main = main_of(await client.get("/admin/record-hostile", headers=headers))

    assert "<script" not in main
    assert "<dt>&lt;script&gt;label&lt;/script&gt;</dt>" in main
    assert "<dd>&lt;script&gt;value&lt;/script&gt;</dd>" in main
    assert "<dd>&lt;script&gt;raw&lt;/script&gt;</dd>" in main


async def test_details_without_fields_shows_its_empty_message(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    main = main_of(await client.get("/admin/record-empty", headers=headers))

    assert '<p class="hn-empty">No &lt;values&gt;.</p>' in main
    assert "<dl" not in main


async def test_details_composes_in_a_section_and_at_page_level(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    main = main_of(await client.get("/admin/record-in-section", headers=headers))

    assert main.count('<dl class="hn-details">') == 2
    assert main.index("<dt>In</dt>") < main.index("<dt>Out</dt>")
    assert main.index("Card") < main.index("<dt>In</dt>")


def test_details_snapshot_is_not_changed_by_the_callers_dict() -> None:
    fields: dict[str, object] = {"A": 1}
    details = Details(fields)

    fields["B"] = 2

    assert dict(details.fields) == {"A": 1}
    with pytest.raises(TypeError):
        details.fields["C"] = 3  # type: ignore[index]
    with pytest.raises(TypeError, match="label must be text, not int"):
        Details({1: "x"})  # type: ignore[dict-item]


@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("wrong-dict", ""),
        ("wrong-form", ""),
        ("two-forms", ""),
        ("bad-block", ""),
        ("component-nesting", "cannot contain a Section"),
        ("component-two-forms", "at most one Form"),
    ],
)
async def test_a_handler_that_breaks_the_return_contract_is_a_logged_server_error(
    world: tuple[ASGIClient, Database],
    caplog: pytest.LogCaptureFixture,
    path: str,
    message: str,
) -> None:
    client, _ = world
    headers = await root(client)

    reply = await client.get(f"/admin/{path}", headers=headers)

    assert reply.status == 500
    assert "TypeError" in caplog.text
    assert message in caplog.text


async def test_a_page_may_opt_out_of_the_savepoint_and_builds_its_own_urls(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    reply = await submit(client, headers, "/admin/no-savepoint", ("email", "a@x"))

    assert reply.status == 200
    assert 'href="/admin/no-savepoint?a=1&amp;b=x"' in body(reply)
    assert PageRequest(None, None, path="/p").url() == "/p"  # type: ignore[arg-type]
    assert PageRequest(None, None, path="/p").url(a="", b="x y") == "/p?b=x+y"  # type: ignore[arg-type]


async def test_a_form_error_raised_outside_a_submission_is_a_logged_server_error(
    world: tuple[ASGIClient, Database],
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, _ = world
    headers = await root(client)

    reply = await client.get("/admin/raises", headers=headers)

    assert reply.status == 500
    assert "raised FormError while rendering" in caplog.text


async def test_a_handler_that_writes_then_breaks_the_return_contract_writes_nothing(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    for email in ("redirect", "dict", "forms", "block"):
        path = "/admin/write-then-break"
        reply = await submit(client, headers, path, ("email", email))
        assert reply.status == 500, email
    assert await count_notes() == 0


async def test_a_database_error_in_a_handler_is_answered_409_and_rolled_back(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    reply = await submit(client, headers, "/admin/db-fail", ("email", "a@x"))

    assert reply.status == 409
    assert "The database rejected these values." in body(reply)
    assert await count_notes() == 0


async def test_a_checkbox_that_defaults_to_true_is_checked_on_a_get(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    text = body(await client.get("/admin/user-lookup", headers=headers))

    assert re.search(r'<input type="checkbox"[^>]*name="news"[^>]*checked', text) or (
        re.search(r'<input type="checkbox"[^>]*checked[^>]*name="news"', text)
    )
    assert not re.search(r'name="agree"[^>]*checked|checked[^>]*name="agree"', text)


async def test_sections_with_the_same_title_get_distinct_ids(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    text = body(await client.get("/admin/twins", headers=headers))

    ids = re.findall(r'id="(hn-section-[^"]+)"', text)
    assert len(ids) == 2 and len(set(ids)) == 2


async def test_the_users_editor_offers_each_page_grant_and_stores_it(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    headers = await root(client)

    form = body(await client.get("/admin/users/add", headers=headers))
    assert 'value="user-lookup:view"' in form and "User lookup: open" in form
    assert 'value="resend-invite:view"' not in form  # it reuses a model grant

    created = await post(
        client,
        "/admin/users/add",
        headers,
        "/admin/users/add",
        ("username", "bob"),
        ("password", OTHER),
        ("is_active", "on"),
        ("grants", "user-lookup:view"),
    )
    assert created.status == 303
    bob = await AdminUser.aget(username="bob")
    assert await accounts().grants(bob.id) == {("user-lookup", "view")}
    member = await sign_in(client, "bob", OTHER)
    assert (await client.get("/admin/user-lookup", headers=member)).status == 200


class Open(BaseAuth[str]):
    def __init__(self, *permissions: str) -> None:
        self.permissions = frozenset(permissions)

    async def authenticate(self, credentials: object) -> Caller[str]:
        return Caller(id="ops", user="ops", permissions=self.permissions)


async def test_with_your_own_access_a_page_needs_a_permission_only_if_it_names_one(
    tmp_path: Path,
) -> None:
    from hinoki import Access  # noqa: PLC0415 - only this test builds an Access

    def build(*held: str) -> Admin:
        site = Admin(access=Access(auth=Open(*held), permissions=[]), secret=SECRET)

        @site.page("/open", title="Open")
        async def opened(page: PageRequest[None]) -> Page:
            return Page(Text("hello"))

        @site.page("/gated", title="Gated", permission="support")
        async def gated(page: PageRequest[None]) -> Page:
            return Page(Text("secret"))

        return site

    for held, gated in (((), 404), (("support",), 200), (("*",), 200)):
        app = Hinoki(
            include=[build(*held)],
            modules=[DatabaseModule(f"sqlite://{tmp_path / 'access.sqlite3'}")],
        )
        async with ASGIClient(app) as client:
            assert (await client.get("/admin/open")).status == 200
            reply = await client.get("/admin/gated")
            assert reply.status == gated
            assert ("/admin/gated" in body(await client.get("/admin/open"))) == (
                gated == 200
            )


def test_routes_list_a_get_for_each_page_and_a_post_only_for_a_form() -> None:
    app = Hinoki(
        settings=AppSettings(admin=AdminSettings(secret=Secret(SECRET))),
        include=[build_site()],
    )

    found = {(route.method, route.path) for route in app.routes}

    assert ("GET", "/admin/user-lookup") in found
    assert ("POST", "/admin/user-lookup") in found
    assert ("GET", "/admin/sales") in found
    assert ("POST", "/admin/sales") not in found


async def test_on_postgres_a_valid_post_writes_and_a_refusal_rolls_back(
    postgres_world: tuple[ASGIClient, Database],
) -> None:
    client, _ = postgres_world
    headers = await root(client)

    saved = await submit(client, headers, "/admin/user-lookup", ("email", "ada@x"))
    refused = await submit(client, headers, "/admin/user-lookup", ("email", "boom@x"))
    closed = await submit(client, headers, "/admin/user-lookup", ("email", "refuse@x"))

    assert (saved.status, refused.status, closed.status) == (200, 422, 409)
    assert await count_notes() == 1  # only the accepted post survives
    denied = await staff(client, ("pg-notes", "view"))
    assert (await client.get("/admin/user-lookup", headers=denied)).status == 404


# -- registration ----------------------------------------------------------------


async def handler(page: PageRequest[None]) -> Page:
    return Page()


def sync_handler(page: PageRequest[None]) -> Page:
    return Page()


class WithDate(Schema):
    when: "datetime.datetime"


class Plain(Schema):
    name: str


class Csrfy(Schema):
    csrf: str


@pytest.mark.parametrize(
    ("path", "options", "message"),
    [
        ("/a/{}", {}, "invalid parameter"),
        ("search", {}, "one segment"),
        ("/search", {}, "one segment"),
        ("/Up", {}, "one segment"),
        ("/dup", {}, "duplicate"),
        ("/pg-notes", {}, "duplicate"),
        ("/x" + "y" * 80, {}, "longer than 80"),
        ("/ok", {"title": ""}, "needs a title"),
        ("/ok", {"nav_group": ""}, "nav_group"),
        ("/ok", {"permission": ""}, "permission"),
        ("/ok", {"atomic": "yes"}, "atomic"),
        ("/ok", {"form": dict}, "Schema class"),
        ("/ok", {"form": WithDate}, "do not support"),
        ("/ok", {"form": Csrfy}, "csrf"),
        ("/ok", {"notices": {"Bad Key": "x"}}, "notice"),
        ("/ok", {"notices": {"fine": ""}}, "notice"),
    ],
)
def test_a_bad_page_declaration_is_refused_when_it_is_declared(
    path: str, options: dict[str, Any], message: str
) -> None:
    site = Admin(users=accounts())
    site.register(PageNote)
    site.page("/dup", title="Dup")(handler)

    with pytest.raises(RegistrationError, match=message):
        site.page(path, **{"title": "T", **options})(handler)


def test_a_sync_handler_is_refused() -> None:
    with pytest.raises(RegistrationError, match="async callable"):
        Admin(users=accounts()).page("/ok", title="T")(sync_handler)  # type: ignore[type-var]


def test_a_page_declared_after_the_admin_is_included_is_refused() -> None:
    site = Admin(users=accounts())
    site.api()

    with pytest.raises(RegistrationError, match="after the admin was included"):
        site.page("/late", title="Late")(handler)


def test_a_model_registered_with_a_pages_slug_is_refused() -> None:
    site = Admin(users=accounts())
    site.page("/pg-notes", title="Notes page")(handler)

    with pytest.raises(RegistrationError, match="duplicate slug"):
        site.register(PageNote)


@pytest.mark.parametrize("permission", ["ghost:view", "pg-notes:approve", "other:view"])
def test_a_permission_no_grant_can_hold_is_refused_when_the_admin_is_built(
    permission: str,
) -> None:
    site = Admin(users=accounts())
    site.register(PageNote)
    site.page("/other", title="Other", permission="pg-notes:view")(handler)
    site.page("/needs", title="Needs", permission=permission)(handler)

    with pytest.raises(RegistrationError, match="which no grant can hold"):
        site.api()


def test_block_values_check_themselves() -> None:
    with pytest.raises(ValueError, match="Notice kind"):
        Notice("x", kind="loud")
    with pytest.raises(ValueError, match="2 cells for 1 columns"):
        Table(("A",), [["1", "2"]])
    with pytest.raises(TypeError, match="Section cannot contain"):
        Section("a", Section("b"))


# -- rows read through the registered ModelAdmin -----------------------------


class Ticket(Model, table="pg_tickets"):
    id: int = field(primary_key=True)
    title: str


class Doc(SoftDeleteModel, table="pg_docs"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    tenant: str
    title: str
    secret: bool = False
    locked: bool = False
    ticket_id: int | None = foreign_key(
        Ticket, on_delete=OnDelete.SET_NULL, related_name="docs", default=None
    )
    ticket: ClassVar[Related[Ticket | None]]


class DocAdmin(ModelAdmin[Doc]):
    def queryset(self, principal: Caller[Any]) -> QuerySet[Doc]:
        return Doc.filter(tenant="ours")

    def can(self, principal: Caller[Any], action: str, row: Doc | None = None) -> bool:
        if row is None:
            return True
        if action == "view":
            return not row.secret
        return not (action == "change" and row.locked)


class TheirDocs(ModelAdmin[Doc]):
    def queryset(self, principal: Caller[Any]) -> QuerySet[Doc]:
        return Doc.filter(tenant="theirs")


class ClosedDocs(DocAdmin):
    """Refuses the model, yet would allow every single row."""

    def can(self, principal: Caller[Any], action: str, row: Doc | None = None) -> bool:
        return row is not None


def drop_the_scope(query: QuerySet[Doc]) -> QuerySet[Doc]:
    query.filters = ()
    return query


def rewrite_the_tenant(query: QuerySet[Doc]) -> QuerySet[Doc]:
    for column, _, values in query.filters:
        if column == "tenant":
            values[:] = ["theirs"]
    return query


NARROWS: dict[str, Callable[[QuerySet[Doc]], Any]] = {
    "emptied-in-place": drop_the_scope,
    "rewritten-in-place": rewrite_the_tenant,
    "title": lambda q: q.filter(title__contains="open").order_by("title").limit(5),
    "q": lambda q: q.filter(Q(title="open") | Q(title="theirs")),
    "exclude": lambda q: q.exclude(title="locked"),
    "exclude-q": lambda q: q.exclude(Q(title="locked")),
    "related": lambda q: q.select_related("ticket"),
    "across": lambda q: q.filter(ticket__title="First"),
    "all": lambda _: Doc.all(),
    "tenant": lambda _: Doc.filter(tenant="theirs"),
    "deleted": lambda _: Doc.with_deleted(),
    "rebuilt": lambda _: Doc.filter(tenant="ours"),
    "stripped": lambda q: q.derive(filters=()),
    "other-model": lambda _: Ticket.all(),
    "list": lambda _: [],
}


def add_scoped_pages(site: Admin) -> None:
    @site.page("/doc/{key}", title="Doc", permission="tickets:view")
    async def doc(page: PageRequest[None], key: str) -> Page:
        found = await page.row(
            Doc,
            key,
            page.request.GET.get("action", "view"),
            slug=page.request.GET.get("slug", "docs"),
            narrow=NARROWS.get(page.request.GET.get("narrow", "")),
        )
        return Page(Details({"Title": found.title}))

    @site.page("/doc-list", title="Doc list", permission="tickets:view")
    async def doc_list(page: PageRequest[None]) -> Page:
        found = await page.rows(
            Doc,
            NARROWS.get(page.request.GET.get("narrow", "")),
            action=page.request.GET.get("action", "view"),
            slug=page.request.GET.get("slug", "docs"),
        )
        return Page(Table(("Title",), [[each.title] for each in found]))

    @site.page("/ticket/{key}", title="Ticket", permission="tickets:view")
    async def ticket(page: PageRequest[None], key: str) -> Page:
        found = await page.row(Ticket, key)
        return Page(Details({"Title": found.title}))

    @site.page("/unregistered", title="Unregistered", permission="tickets:view")
    async def unregistered(page: PageRequest[None]) -> Page:
        await page.rows(PageNote)
        return Page()

    @site.page("/ambiguous", title="Ambiguous", permission="tickets:view")
    async def ambiguous(page: PageRequest[None]) -> Page:
        await page.row(Doc, uuid4())
        return Page()


def build_scoped_site() -> Admin:
    site = Admin(users=accounts())
    site.register(Ticket, slug="tickets")
    site.register(Doc, DocAdmin, slug="docs")
    site.register(Doc, TheirDocs, slug="their-docs")
    site.register(Doc, ClosedDocs, slug="closed-docs")
    add_scoped_pages(site)
    return site


@pytest.fixture
async def scoped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> AsyncIterator[tuple[ASGIClient, dict[str, UUID]]]:
    caplog.set_level(logging.ERROR)
    url = f"sqlite://{tmp_path / 'scoped.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await migrator.apply(database, migrations_path(), namespace="admin")
    await database.aexecute(
        "CREATE TABLE pg_tickets (id integer PRIMARY KEY, title text NOT NULL)"
    )
    await database.aexecute(
        "CREATE TABLE pg_docs (id text PRIMARY KEY, tenant text NOT NULL, "
        "title text NOT NULL, secret integer NOT NULL, locked integer NOT NULL, "
        "ticket_id integer, deleted_at text)"
    )
    app = Hinoki(
        settings=AppSettings(admin=AdminSettings(secret=Secret(SECRET))),
        include=[build_scoped_site()],
        modules=[DatabaseModule(url, max_size=2)],
    )
    try:
        with use_database(database):
            await Ticket.acreate(id=1, title="First")
            made = {
                "open": await Doc.acreate(tenant="ours", title="open", ticket_id=1),
                "locked": await Doc.acreate(tenant="ours", title="locked", locked=True),
                "secret": await Doc.acreate(tenant="ours", title="secret", secret=True),
                "theirs": await Doc.acreate(tenant="theirs", title="theirs"),
                "deleted": await Doc.acreate(tenant="ours", title="deleted"),
            }
            await made["deleted"].asoft_delete()
            ids = {name: each.id for name, each in made.items()}
            async with ASGIClient(app) as client:
                yield client, ids
    finally:
        database.close()


async def fetch(client: ASGIClient, headers: dict[str, str], target: str) -> Response:
    path, _, query = target.partition("?")
    return await client.get(f"/admin/{path}", query=query, headers=headers)


def listed(reply: Response) -> set[str]:
    assert reply.status == 200, body(reply)
    return set(re.findall(r"<td>(.*?)</td>", main_of(reply)))


def without_token(reply: Response) -> str:
    return re.sub(r'name="csrf" value="[^"]*"', "", body(reply))


async def viewer(client: ASGIClient, *slugs: str) -> dict[str, str]:
    return await staff(client, *((slug, "view") for slug in slugs))


@pytest.mark.parametrize(
    "path", ["open", "locked", "open?action=change", "open?action=delete"]
)
async def test_row_returns_a_row_the_caller_may_view(
    scoped: tuple[ASGIClient, dict[str, UUID]], path: str
) -> None:
    client, ids = scoped
    headers = await root(client)
    name, _, query = path.partition("?")

    reply = await fetch(client, headers, f"doc/{ids[name]}?{query}")

    assert reply.status == 200
    assert f"<dd>{name}</dd>" in main_of(reply)


@pytest.mark.parametrize(
    "path",
    ["theirs", "deleted", "secret", "locked?action=change", "secret?action=change"],
)
async def test_row_answers_the_same_404_for_missing_hidden_deleted_and_refused_rows(
    scoped: tuple[ASGIClient, dict[str, UUID]], path: str
) -> None:
    client, ids = scoped
    headers = await root(client)
    name, _, query = path.partition("?")

    missing = await fetch(client, headers, f"doc/{uuid4()}")
    refused = await fetch(client, headers, f"doc/{ids[name]}?{query}")

    assert missing.status == 404
    assert refused.status == 404
    assert "Not found." in body(refused)
    assert f"<dd>{name}</dd>" not in body(refused)
    assert without_token(refused) == without_token(missing)


async def test_row_refuses_a_caller_without_the_model_grant_even_when_can_allows(
    scoped: tuple[ASGIClient, dict[str, UUID]],
) -> None:
    client, ids = scoped
    headers = await viewer(client, "tickets")  # opens the page, may not view docs

    reply = await fetch(client, headers, f"doc/{ids['open']}")
    rows = await fetch(client, headers, "doc-list")

    assert (reply.status, rows.status) == (404, 404)
    assert "<dd>open</dd>" not in body(reply)
    assert "<td>open</td>" not in body(rows)


async def test_row_with_change_needs_the_change_grant(
    scoped: tuple[ASGIClient, dict[str, UUID]],
) -> None:
    client, ids = scoped
    headers = await viewer(client, "tickets", "docs")

    viewed = await fetch(client, headers, f"doc/{ids['open']}")
    changed = await fetch(client, headers, f"doc/{ids['open']}?action=change")
    listing = await fetch(client, headers, "doc-list?action=change")

    assert (viewed.status, changed.status) == (200, 404)
    assert listed(listing) == set()


@pytest.mark.parametrize("path", ["doc/{open}?", "doc-list?"])
async def test_row_refuses_when_the_model_level_view_is_refused(
    scoped: tuple[ASGIClient, dict[str, UUID]], path: str
) -> None:
    client, ids = scoped
    headers = await root(client)

    reply = await fetch(client, headers, f"{path.format(**ids)}&slug=closed-docs")

    assert reply.status == 404
    assert "Not found." in body(reply)


@pytest.mark.parametrize(
    "path",
    [
        "doc/not-a-uuid",
        "doc/%00",
        "ticket/abc",
        "ticket/%00",
        "ticket/99999999999999999999999",
        "ticket/2",
    ],
)
async def test_row_with_a_malformed_key_is_404_not_500(
    scoped: tuple[ASGIClient, dict[str, UUID]], path: str
) -> None:
    client, _ = scoped
    headers = await root(client)

    reply = await fetch(client, headers, f"{path}")

    assert reply.status == 404


async def test_row_finds_the_only_registration_of_a_model_without_a_slug(
    scoped: tuple[ASGIClient, dict[str, UUID]],
) -> None:
    client, _ = scoped
    headers = await root(client)

    reply = await fetch(client, headers, "ticket/1")

    assert reply.status == 200
    assert "<dd>First</dd>" in main_of(reply)


async def test_rows_applies_scope_and_drops_rows_the_caller_may_not_view(
    scoped: tuple[ASGIClient, dict[str, UUID]],
) -> None:
    client, _ = scoped
    headers = await root(client)

    every = await fetch(client, headers, "doc-list")
    changeable = await fetch(client, headers, "doc-list?action=change")

    assert listed(every) == {"open", "locked"}
    assert listed(changeable) == {"open"}


@pytest.mark.parametrize(
    ("narrow", "found"),
    [
        ("title", {"open"}),
        ("q", {"open"}),
        ("exclude", {"open"}),
        ("exclude-q", {"open"}),
        ("related", {"open", "locked"}),
        ("across", {"open"}),
    ],
)
async def test_rows_with_q_objects_and_select_related_is_accepted(
    scoped: tuple[ASGIClient, dict[str, UUID]], narrow: str, found: set[str]
) -> None:
    client, _ = scoped
    headers = await root(client)

    reply = await fetch(client, headers, f"doc-list?narrow={narrow}")

    assert listed(reply) == found


@pytest.mark.parametrize(
    "narrow",
    [
        "all",
        "tenant",
        "deleted",
        "rebuilt",
        "stripped",
        "other-model",
        "list",
        "emptied-in-place",
        "rewritten-in-place",
    ],
)
async def test_rows_refuses_a_narrow_that_widens_the_scope(
    scoped: tuple[ASGIClient, dict[str, UUID]],
    caplog: pytest.LogCaptureFixture,
    narrow: str,
) -> None:
    client, _ = scoped
    headers = await root(client)

    reply = await fetch(client, headers, f"doc-list?narrow={narrow}")

    assert reply.status == 500
    assert "<td>" not in body(reply)
    assert "TypeError" in caplog.text
    assert "narrow must return the query it was given" in caplog.text


@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("unregistered", "PageNote is not registered in this admin"),
        (
            "ambiguous",
            "Doc is registered as 'docs', 'their-docs', 'closed-docs': pass slug=",
        ),
        ("doc-list?slug=tickets", "Doc is not registered in this admin under the slug"),
        ("doc-list?slug=nope", "under the slug 'nope'"),
    ],
)
async def test_an_unregistered_or_ambiguous_model_is_a_logged_server_error(
    scoped: tuple[ASGIClient, dict[str, UUID]],
    caplog: pytest.LogCaptureFixture,
    path: str,
    message: str,
) -> None:
    client, _ = scoped
    headers = await root(client)

    reply = await fetch(client, headers, f"{path}")

    assert reply.status == 500
    assert "LookupError" in caplog.text
    assert message in caplog.text


async def test_slug_picks_one_of_two_registrations_and_its_scope(
    scoped: tuple[ASGIClient, dict[str, UUID]],
) -> None:
    client, ids = scoped
    headers = await root(client)

    theirs = await fetch(client, headers, "doc-list?slug=their-docs")
    ours = await fetch(client, headers, f"doc/{ids['theirs']}")
    found = await fetch(client, headers, f"doc/{ids['theirs']}?slug=their-docs")

    assert listed(theirs) == {"theirs"}
    assert (ours.status, found.status) == (404, 200)


async def test_a_request_without_a_site_finds_nothing() -> None:
    page: PageRequest[None] = PageRequest(None, None)  # type: ignore[arg-type]
    action: ActionRequest[None] = ActionRequest(None, None)  # type: ignore[arg-type]

    with pytest.raises(NotFound):
        await page.row(Doc, uuid4())
    with pytest.raises(NotFound):
        await page.rows(Doc)
    with pytest.raises(NotFound):
        await action.row(Doc, uuid4())
    with pytest.raises(RuntimeError, match="needs a request served by the admin"):
        page.button("x", handler)  # type: ignore[arg-type]


class Verdicts(ModelAdmin[Doc]):
    """``can`` answers from ``refused`` and records what it was asked."""

    def __init__(self, *refused: str) -> None:
        super().__init__()
        self.refused = refused
        self.asked: list[str] = []

    def can(self, principal: Caller[Any], action: str, row: Doc | None = None) -> bool:
        self.asked.append(action)
        return action not in self.refused


@pytest.mark.parametrize(
    ("deleted", "refused", "action", "allowed"),
    [
        (False, (), "view", True),
        (False, (), "change", True),
        (True, (), "view", False),
        (True, (), "change", False),
        (False, ("view",), "view", False),
        (False, ("view",), "change", False),
        (False, ("change",), "change", False),
        (False, ("change",), "view", True),
        (False, ("delete",), "delete", False),
    ],
)
def test_a_row_is_allowed_only_when_live_viewable_and_open_to_the_action(
    deleted: bool, refused: tuple[str, ...], action: str, allowed: bool
) -> None:
    row = Doc(
        tenant="ours",
        title="x",
        deleted_at=datetime.datetime.now(datetime.UTC) if deleted else None,
    )

    assert allows(Verdicts(*refused), None, row, action) is allowed  # type: ignore[arg-type]


def test_no_row_is_never_allowed_and_view_is_asked_once() -> None:
    entry = Verdicts()

    assert allows(entry, None, None, "view") is False  # type: ignore[arg-type]
    assert entry.asked == []
    allows(entry, None, Doc(tenant="ours", title="x"), "view")  # type: ignore[arg-type]
    assert entry.asked == ["view"]


def test_a_narrowed_query_keeps_the_subfilters_of_its_scope() -> None:
    plain = Doc.filter(tenant="ours")
    linked = plain.with_subfilters((object(),))  # type: ignore[arg-type]

    check_narrowed(linked, linked.filter(title="x"))
    check_narrowed(plain, linked)
    check_narrowed(linked, linked.with_subfilters((object(),)))  # type: ignore[arg-type]
    for widened in (
        plain,
        plain.with_subfilters((object(),)),  # type: ignore[arg-type]
    ):
        with pytest.raises(TypeError, match="narrow must return"):
            check_narrowed(linked, widened)


@pytest.mark.parametrize(
    ("action", "refused", "needed"),
    [
        ("view", "change", "view"),
        # An edit page asks change only about the row, so the model is not asked.
        ("change", "change", "change"),
        ("publish", "delete", "publish"),
        ("publish", "publish", None),
        ("restore", "change", None),
        ("restore", "restore", "change"),
        ("hard-delete", "delete", None),
        ("hard-delete", "hard-delete", "delete"),
        ("view", "view", None),
    ],
)
def test_a_row_action_makes_the_model_checks_of_the_list(
    action: str, refused: str, needed: str | None
) -> None:
    class Entry:
        def can(self, principal: object, asked: str, row: object = None) -> bool:
            return asked != refused

    entry: Any = Entry()
    caller: Any = None
    if needed is None:
        with pytest.raises(NotFound):
            row_permission(entry, caller, action)
    else:
        assert row_permission(entry, caller, action) == needed


@pytest.mark.parametrize(
    ("narrow", "status"),
    [
        ("related", 200),
        ("title", 200),
        ("exclude", 200),
        ("tenant", 500),
        ("emptied-in-place", 500),
    ],
)
async def test_row_takes_a_narrow_that_only_adds_to_the_scope(
    scoped: tuple[ASGIClient, dict[str, UUID]], narrow: str, status: int
) -> None:
    client, ids = scoped
    headers = await root(client)

    reply = await fetch(client, headers, f"doc/{ids['open']}?narrow={narrow}")

    assert reply.status == status


async def test_a_row_that_narrow_filters_out_is_404(
    scoped: tuple[ASGIClient, dict[str, UUID]],
) -> None:
    client, ids = scoped
    headers = await root(client)

    reply = await fetch(client, headers, f"doc/{ids['locked']}?narrow=exclude")

    assert reply.status == 404


def test_form_cancel_accepts_safe_admin_path_and_refuses_outside_urls() -> None:
    class DummyForm(Schema):
        title: str

    admin = Admin(users=accounts())

    @admin.page("/edit-item", title="Edit item", form=DummyForm)
    async def edit_item(page: PageRequest[DummyForm]) -> Page:
        return Page(Form())

    spec = admin.pages["edit-item"]
    site = SimpleNamespace(
        admin=SimpleNamespace(
            base="/admin", templates=Templates(), timezone=datetime.UTC
        ),
        token="csrf-placeholder",  # noqa: S106 - test fixture value
        parts=SimpleNamespace(notice=lambda tone, msg: f"[{tone}:{msg}]"),
        url=lambda *parts: "/admin/" + "/".join(parts),
    )
    view = View(
        site=site,  # type: ignore[arg-type]
        spec=spec,
        values=None,
        errors={},
        path="/admin/edit-item",
    )

    default_html = str(render_form(view, Form()))
    assert 'href="/admin/edit-item"' in default_html

    safe_html = str(render_form(view, Form(cancel="/admin/notes")))
    assert 'href="/admin/notes"' in safe_html

    for bad in ("https://evil.example/phish", "//evil.example/phish", "/outside"):
        with pytest.raises(ValueError, match="must stay inside the admin"):
            render_form(view, Form(cancel=bad))


async def test_a_deadlock_in_a_form_page_is_not_shown_as_a_refusal(
    world: tuple[ASGIClient, Database], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def lose(*_args: Any) -> Any:
        raise Deadlock("deadlock")

    client, _ = world
    headers = await root(client)
    monkeypatch.setattr("hinoki.admin.pages.write_call", lose)

    reply = await submit(client, headers, "/admin/db-fail", ("email", "a@x"))

    assert reply.status == 500, reply.status
