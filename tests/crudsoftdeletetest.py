"""Soft delete in a CRUD resource: the model hides and marks the rows, the
generated delete soft-deletes inside the owner scope, and a restore is a
handwritten action that reuses the same ``OwnedMixin`` scope. It shows what a
built-in would share: nothing for hiding or deleting (the model does it), and a
restore that needs the resource's own item and response types."""

from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID

import pytest

from hinoki import Hinoki, Schema, crud
from hinoki.cli.actioninfo import (
    describe_action_detail,
    find_action,
    render_action_text,
)
from hinoki.core import UniqueViolation
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.orm import SoftDeleteModel, field, use_database, uuid_pk
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.resources import OwnedMixin, SoftDeleteMixin, from_user
from hinoki.testing import ASGIClient
from tests.crudinputerrorstest import ALICE, BOB, Account, access


class Note(SoftDeleteModel, table="sd_notes"):
    id: UUID = uuid_pk()
    user_id: str
    title: str = field(unique=True)


class NoteOut(Schema):
    id: UUID
    title: str


class AccountOut(Schema):
    id: str


class UserOwned(OwnedMixin):
    owner_column = "user_id"
    owner_key = from_user("id")


@crud(Note, path="/notes", read=NoteOut, delete=True, access=access)
class Notes(UserOwned, SoftDeleteMixin): ...


MINE = UUID(int=1)
THEIRS = UUID(int=2)


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[ASGIClient]:
    url = f"sqlite://{tmp_path / 'sd.sqlite3'}"
    database = await Database.connect(url, max_size=1, wait=1)
    try:
        for model in (Account, Note):
            await database.aexecute(
                create_table_sql(model.__table__, table_state(model), "sqlite")
            )
        with use_database(database):
            await Account.acreate(id="acc-alice", subject="sub-alice")
            await Account.acreate(id="acc-bob", subject="sub-bob")
            await Note.acreate(id=MINE, user_id="acc-alice", title="a")
            await Note.acreate(id=THEIRS, user_id="acc-bob", title="b")
        async with ASGIClient(
            Hinoki(include=[Notes], modules=[DatabaseModule(url)])
        ) as c:
            with use_database(database):
                yield c
    finally:
        database.close()


async def test_delete_hides_the_row_and_restore_brings_it_back(
    client: ASGIClient,
) -> None:
    assert (await client.delete(f"/notes/{MINE}", headers=ALICE)).status == 204
    assert (await client.get(f"/notes/{MINE}", headers=ALICE)).status == 404
    assert await Note.only_deleted().acount() == 1
    assert (await client.post(f"/notes/{MINE}/restore", headers=ALICE)).status == 200
    assert (await client.get(f"/notes/{MINE}", headers=ALICE)).status == 200


async def test_another_owner_can_neither_delete_nor_restore(client: ASGIClient) -> None:
    assert (await client.delete(f"/notes/{MINE}", headers=BOB)).status == 404
    await client.delete(f"/notes/{MINE}", headers=ALICE)
    assert (await client.post(f"/notes/{MINE}/restore", headers=BOB)).status == 404
    assert await Note.only_deleted().acount() == 1


def test_restore_is_in_the_openapi_document() -> None:
    paths = Hinoki(include=[Notes]).openapi()["paths"]
    assert "post" in paths["/notes/{item_id}/restore"]


def test_a_model_without_soft_delete_is_refused() -> None:
    with pytest.raises(RegistrationError, match="soft-delete model"):

        @crud(Account, path="/accounts", read=AccountOut, access=access)
        class Bad(SoftDeleteMixin): ...


async def test_restoring_a_live_row_is_a_404_and_a_deleted_value_stays_reserved(
    client: ASGIClient,
) -> None:
    assert (await client.post(f"/notes/{MINE}/restore", headers=ALICE)).status == 404
    await client.delete(f"/notes/{MINE}", headers=ALICE)
    with pytest.raises(UniqueViolation):
        await Note.acreate(id=UUID(int=3), user_id="acc-alice", title="a")


def test_doctor_shows_where_restore_comes_from() -> None:
    app = Hinoki(include=[Notes])
    route = find_action(app, "POST:/notes/{item_id}/restore")
    assert route is not None
    detail = describe_action_detail(app, route)
    providers = detail["crud"]["providers"]
    assert providers["restore_from"].endswith(".SoftDeleteMixin")
    assert providers["query"]["row_scope_from"]["owner_column"].endswith(".UserOwned")
    assert "restore:" in render_action_text(detail)
