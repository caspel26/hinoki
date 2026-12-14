"""``crud(fields=...)``: ``?fields=`` answers only names of the public schema,
for the list (offset and page-number) and the detail, inside the owner scope."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from hinoki import Hinoki, Schema, crud
from hinoki.db import Database, DatabaseModule
from hinoki.errors import Forbidden, RegistrationError
from hinoki.fields import UNSET, Unset
from hinoki.orm import Model, field, use_database, uuid_pk
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.pagination import ItemsPage, LimitOffsetPagination, PageNumberPagination
from hinoki.renderers import JSONRenderer
from hinoki.resources import OwnedMixin, from_user
from hinoki.testing import ASGIClient
from tests.crudinputerrorstest import ALICE, BOB, Account, access


class Doc(Model, table="fields_docs"):
    id: UUID = uuid_pk()
    user_id: str
    title: str
    secret: str = ""
    created_at: datetime = field(default=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))


class DocOut(Schema):
    id: UUID
    title: str


class RichDocOut(Schema):
    id: UUID
    title: str
    created_at: datetime
    summary: str | Unset = UNSET
    audit_note: str | Unset = UNSET


class UserOwned(OwnedMixin):
    owner_column = "user_id"
    owner_key = from_user("id")


@crud(Doc, path="/docs", read=DocOut, access=access, fields=True)
class Docs(UserOwned): ...


@crud(Doc, path="/plain", read=DocOut, access=access)
class Plain(UserOwned): ...


resolve_calls: list[frozenset[str]] = []


@crud(
    Doc,
    path="/items-offset",
    read=RichDocOut,
    access=access,
    pagination=LimitOffsetPagination(envelope=ItemsPage),
    fields=True,
)
class OffsetItemsDocs(UserOwned, renderers=[JSONRenderer(datetime_utc="Z")]):
    async def resolve_fields(
        self, item: Doc, fields: frozenset[str], principal: Any
    ) -> dict[str, Any]:
        resolve_calls.append(fields)
        if "audit_note" in fields and principal.user.id != "acc-alice":
            raise Forbidden("audit_note requires alice")
        extra: dict[str, Any] = {"unrequested": "leak"}
        if "summary" in fields:
            extra["summary"] = f"sum:{item.title}"
        if "audit_note" in fields:
            extra["audit_note"] = "ok"
        return extra


@crud(
    Doc,
    path="/items-page",
    read=DocOut,
    access=access,
    pagination=PageNumberPagination(envelope=ItemsPage),
    fields=True,
)
class PagedItemsDocs(UserOwned):
    def resolve_fields(
        self, item: Doc, fields: frozenset[str], principal: Any
    ) -> dict[str, Any]:
        return {"title": f"custom:{item.title}"} if "title" in fields else {}


MINE = UUID(int=1)


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[ASGIClient]:
    url = f"sqlite://{tmp_path / 'fields.sqlite3'}"
    database = await Database.connect(url, max_size=1, wait=1)
    try:
        for model in (Account, Doc):
            await database.aexecute(
                create_table_sql(model.__table__, table_state(model), "sqlite")
            )
        with use_database(database):
            await Account.acreate(id="acc-alice", subject="sub-alice")
            await Account.acreate(id="acc-bob", subject="sub-bob")
            await Doc.acreate(id=MINE, user_id="acc-alice", title="a", secret="hidden")  # noqa: S106
            await Doc.acreate(
                id=UUID(int=2),
                user_id="acc-bob",
                title="b",
                secret="hidden-b",  # noqa: S106
            )
        async with ASGIClient(
            Hinoki(
                include=[Docs, Plain, OffsetItemsDocs, PagedItemsDocs],
                modules=[DatabaseModule(url)],
            )
        ) as c:
            with use_database(database):
                yield c
    finally:
        database.close()


async def test_list_and_detail_answer_only_the_named_fields(client: ASGIClient) -> None:
    listed = await client.get("/docs", query="fields=title", headers=ALICE)
    assert listed.body["items"] == [{"title": "a"}]
    assert listed.body["total"] == 1
    one = await client.get(f"/docs/{MINE}", query="fields=id,title", headers=ALICE)
    assert one.body == {"id": str(MINE), "title": "a"}


async def test_without_fields_the_shape_is_unchanged(client: ASGIClient) -> None:
    listed = await client.get("/docs", headers=ALICE)
    assert listed.body["items"] == [{"id": str(MINE), "title": "a"}]
    assert (await client.get("/plain", headers=ALICE)).body == listed.body


@pytest.mark.parametrize("name", ["secret", "user_id", "nope"])
async def test_a_name_outside_the_public_schema_is_a_422(
    client: ASGIClient, name: str
) -> None:
    for path in ("/docs", f"/docs/{MINE}"):
        response = await client.get(path, query=f"fields={name}", headers=ALICE)
        assert response.status == 422
        assert name.encode() not in response.raw


def test_the_allowlist_must_be_in_the_public_schema() -> None:
    with pytest.raises(RegistrationError, match="not in the public schema"):

        @crud(Doc, path="/x", read=DocOut, access=access, fields=("secret",))
        class Bad(OwnedMixin): ...


def named(path: dict[str, Any]) -> set[str]:
    return {item["name"] for item in path["get"]["parameters"]}


def test_openapi_declares_fields_only_where_enabled() -> None:
    doc = Hinoki(include=[Docs, Plain, OffsetItemsDocs, PagedItemsDocs]).openapi()
    paths = doc["paths"]
    assert "fields" in named(paths["/docs"])
    assert "fields" in named(paths["/docs/{item_id}"])
    assert "fields" not in named(paths["/plain"])
    assert "fields" in named(paths["/items-offset"])
    assert "fields" in named(paths["/items-page"])

    offset_ref = paths["/items-offset"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["$ref"]
    offset_schema = doc["components"]["schemas"][offset_ref.rsplit("/", 1)[-1]]
    assert set(offset_schema["properties"]) == {"items", "count"}


async def test_fields_compose_with_items_page_resolve_fields_and_utc_z(
    client: ASGIClient,
) -> None:
    resolve_calls.clear()

    # Without ?fields=, resolve_fields does not run and ItemsPage envelope applies.
    plain = await client.get("/items-offset", headers=ALICE)
    assert plain.status == 200
    assert plain.body == {
        "items": [
            {
                "id": str(MINE),
                "title": "a",
                "created_at": "2026-01-02T03:04:05Z",
            }
        ],
        "count": 1,
    }
    assert resolve_calls == []

    # With ?fields=title,created_at,summary: UTC Z formatting + lazy summary, no leak.
    sparse = await client.get(
        "/items-offset", query="fields=title,created_at,summary", headers=ALICE
    )
    assert sparse.status == 200
    assert sparse.body == {
        "items": [
            {
                "title": "a",
                "created_at": "2026-01-02T03:04:05Z",
                "summary": "sum:a",
            }
        ],
        "count": 1,
    }
    assert resolve_calls == [frozenset({"title", "created_at", "summary"})]

    # Protected field in resolve_fields forbids unauthorized caller, allows alice.
    denied = await client.get(
        f"/items-offset/{UUID(int=2)}", query="fields=id,audit_note", headers=BOB
    )
    assert denied.status == 403
    allowed = await client.get(
        f"/items-offset/{MINE}", query="fields=id,audit_note", headers=ALICE
    )
    assert allowed.status == 200
    assert allowed.body == {"id": str(MINE), "audit_note": "ok"}

    # Unknown field is still 422 with ItemsPage.
    assert (
        await client.get("/items-offset", query="fields=secret", headers=ALICE)
    ).status == 422

    # PageNumberPagination(envelope=ItemsPage) + sync resolve_fields.
    paged = await client.get("/items-page", query="fields=title", headers=ALICE)
    assert paged.status == 200
    assert paged.body == {"items": [{"title": "custom:a"}], "count": 1}


def test_opaque_callable_envelope_still_refused_with_fields() -> None:
    with pytest.raises(RegistrationError, match="custom pagination envelope"):

        @crud(
            Doc,
            path="/bad-env",
            read=DocOut,
            access=access,
            pagination=PageNumberPagination(envelope=lambda page: {"rows": page.items}),
            fields=True,
        )
        class BadEnv(UserOwned): ...
