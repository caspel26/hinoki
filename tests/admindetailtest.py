"""Detail pages declared as classes: who sees a row, and what registration refuses."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar
from uuid import UUID, uuid4

import pytest

from hinoki import Access, Caller, Hinoki
from hinoki.admin import (
    ActionRequest,
    Admin,
    Block,
    DetailPage,
    Details,
    ModelAdmin,
    Page,
    PageRequest,
    Redirect,
    Section,
    Text,
)
from hinoki.admin.users import migrations_path
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.fields import Secret
from hinoki.orm import Model, QuerySet, field, migrator, use_database
from hinoki.schema import JsonValue
from hinoki.settings import AdminSettings, AppSettings
from hinoki.testing import ASGIClient
from tests.adminpagestest import (
    SECRET,
    ClosedDocs,
    Doc,
    DocAdmin,
    Open,
    Ticket,
    body,
    fetch,
    root,
    without_token,
)
from tests.adminusersuitest import PASSWORD, accounts, sign_in

hook_calls: list[str] = []


class DocPage(DetailPage[Doc]):
    title = "Document"

    def narrow(self, rows: QuerySet[Doc], /) -> QuerySet[Doc]:
        return rows.select_related("ticket").exclude(title="narrowed-out")

    def fields(self, doc: Doc, /) -> Mapping[str, object]:
        hook_calls.append(doc.title)
        return {"Title": doc.title, "Ticket": doc.ticket and doc.ticket.title}

    def subtitle(self, doc: Doc, /) -> str:
        return f"About {doc.title}"

    async def blocks(self, page: PageRequest[None], doc: Doc, /) -> Sequence[Block]:
        return (Section("Actions", page.button("Touch", touch, key=doc.id)),)


async def touch(action: ActionRequest[None], key: UUID) -> Redirect:
    return Redirect(to=action.admin_url("docs"))


def build_site() -> Admin:
    site = Admin(users=accounts())
    site.register(Ticket, slug="tickets")
    site.register(Doc, DocAdmin, slug="docs")
    site.register(Doc, ClosedDocs, slug="closed-docs")
    site.action("/touch/{key}", permission="docs:change")(touch)

    @site.detail(Doc, slug="docs")
    class Served(DocPage):
        pass

    @site.detail(Doc, slug="closed-docs")
    class Closed(DocPage):
        pass

    class Unloaded(DetailPage[Ticket]):
        def fields(self, ticket: Ticket, /) -> Mapping[str, object]:
            return {"Title": ticket.title}

        async def render(self, page: PageRequest[None], ticket: Ticket, /) -> Page:
            return Page(Text(f"Custom layout of {ticket.title}"))

    site.detail(Ticket)(Unloaded)
    return site


@pytest.fixture
async def detail(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> AsyncIterator[tuple[ASGIClient, dict[str, UUID]]]:
    caplog.set_level(logging.ERROR)
    hook_calls.clear()
    url = f"sqlite://{tmp_path / 'detail.sqlite3'}"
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
        include=[build_site()],
        modules=[DatabaseModule(url, max_size=2)],
    )
    try:
        with use_database(database):
            await Ticket.acreate(id=1, title="First")
            made = {
                "open": await Doc.acreate(tenant="ours", title="open", ticket_id=1),
                "secret": await Doc.acreate(tenant="ours", title="secret", secret=True),
                "theirs": await Doc.acreate(tenant="theirs", title="theirs"),
                "deleted": await Doc.acreate(tenant="ours", title="deleted"),
                "narrowed": await Doc.acreate(tenant="ours", title="narrowed-out"),
            }
            await made["deleted"].asoft_delete()
            async with ASGIClient(app) as client:
                yield client, {name: each.id for name, each in made.items()}
    finally:
        database.close()


async def staff(client: ASGIClient, *grants: tuple[str, str]) -> dict[str, str]:
    service = accounts()
    user = await service.create_user("staff", PASSWORD)
    await service.set_grants(user, set(grants))
    return await sign_in(client, "staff")


async def test_the_page_shows_the_row_with_its_blocks_and_button(
    detail: tuple[ASGIClient, dict[str, UUID]],
) -> None:
    client, ids = detail
    headers = await staff(client, ("docs", "view"))

    reply = await fetch(client, headers, f"docs-detail/{ids['open']}")

    page = body(reply)
    assert reply.status == 200
    assert "Document" in page and "About open" in page
    assert page.index("<dt>Title</dt>") < page.index("<dt>Ticket</dt>")
    assert "First" in page  # the relation narrow() loaded
    assert f'action="/admin/touch/{ids["open"]}"' in page


@pytest.mark.parametrize(
    "key",
    ["secret", "theirs", "deleted", "narrowed", "missing", "not-a-uuid", "%00"],
)
async def test_every_row_the_caller_may_not_see_is_the_same_404(
    detail: tuple[ASGIClient, dict[str, UUID]], key: str
) -> None:
    client, ids = detail
    headers = await root(client)
    path = str(ids[key]) if key in ids else key
    missing = await fetch(client, headers, f"docs-detail/{uuid4()}")

    reply = await fetch(
        client, headers, f"docs-detail/{path if key != 'missing' else uuid4()}"
    )

    assert reply.status == 404
    assert without_token(reply) == without_token(missing)
    assert hook_calls == []


async def test_without_the_view_grant_the_hooks_never_run(
    detail: tuple[ASGIClient, dict[str, UUID]],
) -> None:
    client, ids = detail
    headers = await staff(client, ("tickets", "view"))

    reply = await fetch(client, headers, f"docs-detail/{ids['open']}")

    assert reply.status == 404
    assert hook_calls == []


async def test_a_model_that_refuses_view_hides_the_page_even_with_the_grant(
    detail: tuple[ASGIClient, dict[str, UUID]],
) -> None:
    client, ids = detail
    headers = await staff(client, ("closed-docs", "view"))

    reply = await fetch(client, headers, f"closed-docs-detail/{ids['open']}")

    assert reply.status == 404
    assert hook_calls == []


async def test_a_post_never_reaches_the_hooks(
    detail: tuple[ASGIClient, dict[str, UUID]],
) -> None:
    client, ids = detail
    headers = await root(client)

    reply = await client.post(f"/admin/docs-detail/{ids['open']}", headers=headers)

    assert reply.status in {404, 405}
    assert hook_calls == []


async def test_render_can_be_overridden_and_the_page_has_no_sidebar_entry(
    detail: tuple[ASGIClient, dict[str, UUID]],
) -> None:
    client, _ = detail
    headers = await root(client)

    reply = await fetch(client, headers, "tickets-detail/1")

    assert reply.status == 200
    assert "Custom layout of First" in body(reply)
    assert 'href="/admin/docs-detail"' not in body(reply)


class Refusing(ModelAdmin[Ticket]):
    def can(
        self, principal: Caller[Any], action: str, row: Ticket | None = None
    ) -> bool:
        return False


@pytest.mark.parametrize(("admin_class", "status"), [(None, 200), (Refusing, 404)])
async def test_with_an_access_policy_the_models_can_decides(
    tmp_path: Path, admin_class: type[ModelAdmin[Ticket]] | None, status: int
) -> None:
    # No "tickets:view" permission: with your own access, can() alone decides.
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    if admin_class is None:
        site.register(Ticket, slug="tickets")
    else:
        site.register(Ticket, admin_class, slug="tickets")

    @site.detail(Ticket)
    class TicketPage(DetailPage[Ticket]):
        def fields(self, ticket: Ticket, /) -> Mapping[str, object]:
            return {"Title": ticket.title}

    url = f"sqlite://{tmp_path / 'access.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await database.aexecute(
        "CREATE TABLE pg_tickets (id integer PRIMARY KEY, title text NOT NULL)"
    )
    app = Hinoki(include=[site], modules=[DatabaseModule(url, max_size=2)])
    try:
        with use_database(database):
            await Ticket.acreate(id=1, title="First")
            async with ASGIClient(app) as client:
                reply = await client.get("/admin/tickets-detail/1")
    finally:
        database.close()

    assert reply.status == status


class Box(Model, table="dt_boxes"):
    id: int = field(primary_key=True)
    tier: JsonValue | None = None


class GoldBoxes(ModelAdmin[Box]):
    def queryset(self, principal: Caller[Any]) -> QuerySet[Box]:
        return Box.filter(tier={"plan": "gold"})


async def test_a_scope_that_filters_a_json_column_serves_its_detail_page(
    tmp_path: Path,
) -> None:
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    site.register(Box, GoldBoxes, slug="boxes")

    @site.detail(Box)
    class BoxPage(DetailPage[Box]):
        def fields(self, box: Box, /) -> Mapping[str, object]:
            return {"Id": box.id}

    url = f"sqlite://{tmp_path / 'json.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await database.aexecute("CREATE TABLE dt_boxes (id integer PRIMARY KEY, tier text)")
    app = Hinoki(include=[site], modules=[DatabaseModule(url, max_size=2)])
    try:
        with use_database(database):
            await Box.acreate(id=1, tier={"plan": "gold"})
            await Box.acreate(id=2, tier={"plan": "free"})
            async with ASGIClient(app) as client:
                inside = await client.get("/admin/boxes-detail/1")
                outside = await client.get("/admin/boxes-detail/2")
    finally:
        database.close()

    assert (inside.status, outside.status) == (200, 404)


class Plain(DetailPage[Doc]):
    def fields(self, doc: Doc, /) -> Mapping[str, object]:
        return {"Title": doc.title}


def registered() -> Admin:
    site = Admin(users=accounts())
    site.register(Doc, DocAdmin, slug="docs")
    return site


def test_the_title_root_and_inheritance() -> None:
    class Base[M: Doc](DetailPage[M]):
        def fields(self, doc: M, /) -> Mapping[str, object]:
            return {"Title": doc.title}

    class Child(Base[Doc]):
        pass

    site = registered()
    site.register(Doc, DocAdmin, slug="drafts")

    site.detail(Doc, slug="docs")(Child)

    class Draft(Child):  # a decorated class may be extended and decorated again
        title = "Draft"

    site.detail(Doc, slug="drafts")(Draft)

    assert (Child.root, Draft.root) == ("docs-detail", "drafts-detail")
    assert site.pages["docs-detail/{key}"].title == "Doc"
    assert site.pages["drafts-detail/{key}"].title == "Draft"


class Two[Other: Model, M: Model](DetailPage[M]):
    def fields(self, row: M, /) -> Mapping[str, object]:
        return {}


def test_a_generic_base_binds_the_model_to_the_right_type_parameter() -> None:
    class Right(Two[Ticket, Doc]):
        pass

    class Wrong(Two[Doc, Ticket]):
        pass

    registered().detail(Doc)(Right)
    with pytest.raises(RegistrationError, match="is a DetailPage\\[Ticket\\], not Doc"):
        registered().detail(Doc)(Wrong)  # type: ignore[arg-type]


class NoFields(DetailPage[Doc]):
    pass


class WrongModel(DetailPage[Ticket]):
    def fields(self, ticket: Ticket, /) -> Mapping[str, object]:
        return {}


class AsyncFields(DetailPage[Doc]):
    async def fields(self, doc: Doc, /) -> Mapping[str, object]:  # type: ignore[override]
        return {}


class SyncBlocks(Plain):
    def blocks(self, page: PageRequest[None], doc: Doc, /) -> Sequence[Block]:  # type: ignore[override]
        return (Details({}),)


class NeedsArguments(Plain):
    def __init__(self, label: str) -> None:
        self.label: ClassVar[str] = label  # type: ignore[misc]


@pytest.mark.parametrize(
    ("cls", "message"),
    [
        (object, "decorates a DetailPage class"),
        (NoFields, "NoFields must define fields"),
        (WrongModel, "is a DetailPage\\[Ticket\\], not Doc"),
        (AsyncFields, "AsyncFields.fields must not be async"),
        (SyncBlocks, "SyncBlocks.blocks must be async"),
        (NeedsArguments, "creatable with no arguments"),
    ],
)
def test_a_class_that_cannot_serve_is_refused(cls: Any, message: str) -> None:
    with pytest.raises(RegistrationError, match=message):
        registered().detail(Doc)(cls)


@pytest.mark.parametrize(
    ("model", "slug", "message"),
    [
        (Ticket, None, "Ticket is not registered"),
        (Doc, "nope", "under the slug 'nope'"),
    ],
)
def test_the_model_must_be_registered_first(
    model: Any, slug: str | None, message: str
) -> None:
    with pytest.raises(RegistrationError, match=message):
        registered().detail(model, slug=slug)(Plain)


def test_a_model_registered_twice_needs_a_slug() -> None:
    site = registered()
    site.register(Doc, DocAdmin, slug="drafts")

    with pytest.raises(RegistrationError, match="pass slug="):
        site.detail(Doc)(Plain)


def test_one_class_serves_one_page_and_one_registration_one_class() -> None:
    class Once(Plain):
        pass

    class Second(Plain):
        pass

    site = registered()
    site.register(Doc, DocAdmin, slug="drafts")
    site.detail(Doc, slug="docs")(Once)

    with pytest.raises(RegistrationError, match="already a detail page"):
        site.detail(Doc, slug="drafts")(Once)
    with pytest.raises(RegistrationError, match="duplicate slug"):
        site.detail(Doc, slug="docs")(Second)
    with pytest.raises(RegistrationError, match="duplicate slug"):
        site.register(Ticket, slug="docs-detail")
