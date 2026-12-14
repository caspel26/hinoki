"""``crud(fields=...)``: ``?fields=`` answers only names of the public schema,
for the list (offset and page-number) and the detail, inside the owner scope."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from hinoki import Hinoki, Schema, crud
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.orm import Model, use_database, uuid_pk
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.resources import OwnedMixin, from_user
from hinoki.testing import ASGIClient
from tests.crudinputerrorstest import ALICE, Account, access


class Doc(Model, table="fields_docs"):
    id: UUID = uuid_pk()
    user_id: str
    title: str
    secret: str = ""


class DocOut(Schema):
    id: UUID
    title: str


class UserOwned(OwnedMixin):
    owner_column = "user_id"
    owner_key = from_user("id")


@crud(Doc, path="/docs", read=DocOut, access=access, fields=True)
class Docs(UserOwned): ...


@crud(Doc, path="/plain", read=DocOut, access=access)
class Plain(UserOwned): ...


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
            await Doc.acreate(id=MINE, user_id="acc-alice", title="a", secret="hidden")  # noqa: S106
        async with ASGIClient(
            Hinoki(include=[Docs, Plain], modules=[DatabaseModule(url)])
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
    paths = Hinoki(include=[Docs, Plain]).openapi()["paths"]
    assert "fields" in named(paths["/docs"])
    assert "fields" in named(paths["/docs/{item_id}"])
    assert "fields" not in named(paths["/plain"])
