"""Soft delete in a CRUD resource: the model hides and marks the rows, the
generated delete soft-deletes inside the owner scope, and a restore is a
handwritten action that reuses the same ``OwnedMixin`` scope. It shows what a
built-in would share: nothing for hiding or deleting (the model does it), and a
restore that needs the resource's own item and response types."""

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Self
from uuid import UUID

import pytest

from hinoki import Hinoki, Schema, crud
from hinoki.auth import Caller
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
from hinoki.orm.queryset import QuerySet
from hinoki.resources import CrudAccess, OwnedMixin, SoftDeleteMixin, from_user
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


POSTGRES = os.environ.get("HINOKI_TEST_DATABASE_URL", "")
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


@crud(
    Note,
    path="/owned",
    read=NoteOut,
    delete=True,
    owner="user_id",
    omit=("list", "retrieve"),
    access=access,
)
class OwnerColumnNotes(SoftDeleteMixin): ...


@crud(Note, path="/visible", read=NoteOut, delete=True, access=access)
class VisibleNotes(SoftDeleteMixin):
    def get_queryset(self, principal: Caller[Any] | None) -> QuerySet[Note]:
        assert principal is not None
        return Note.filter(user_id=principal.user.id)


@crud(Note, path="/live", read=NoteOut, delete=True, access=access)
class StatesLiveRows(SoftDeleteMixin):
    async def get_queryset(self, principal: Caller[Any] | None) -> QuerySet[Note]:
        assert principal is not None
        return Note.filter(user_id=principal.user.id, deleted_at__isnull=True)


@pytest.mark.parametrize("path", ["/owned", "/visible", "/live"])
async def test_restore_stays_inside_the_rows_the_caller_may_change(
    tmp_path: Path, path: str
) -> None:
    url = f"sqlite://{tmp_path / 'other.sqlite3'}"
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
        app = Hinoki(
            include=[OwnerColumnNotes, VisibleNotes, StatesLiveRows],
            modules=[DatabaseModule(url)],
        )
        async with ASGIClient(app) as c:
            with use_database(database):
                target = f"{path}/{MINE}"
                assert (await c.delete(target, headers=ALICE)).status == 204
                assert (await c.post(f"{target}/restore", headers=BOB)).status == 404
                assert await Note.only_deleted().acount() == 1
                assert (await c.post(f"{target}/restore", headers=ALICE)).status == 200
    finally:
        database.close()


def test_restore_without_an_update_access_is_refused() -> None:
    with pytest.raises(RegistrationError, match="restore needs an update access"):

        @crud(
            Note,
            path="/open-restore",
            read=NoteOut,
            delete=True,
            access=CrudAccess(list=access, retrieve=access, delete=access),
        )
        class Bad(SoftDeleteMixin): ...


def test_restore_may_be_public_on_purpose() -> None:
    @crud(Note, path="/public-restore", read=NoteOut, public_writes=True)
    class Open(SoftDeleteMixin): ...

    assert "restore" in [route.handler.__name__ for route in Open.routes()]


class Draft(SoftDeleteModel, table="sd_drafts"):
    id: UUID = uuid_pk()
    title: str

    @classmethod
    def all(cls) -> QuerySet[Self]:
        return super().all().filter(title__not_in=["archived"])


class DraftOut(Schema):
    id: UUID
    title: str


@crud(Draft, path="/drafts", read=DraftOut, delete=True, public_writes=True)
class Drafts(SoftDeleteMixin): ...


@crud(Draft, path="/kept", read=DraftOut, delete=True, public_writes=True)
class StatesNoneRows(SoftDeleteMixin):
    def get_queryset(self, principal: Caller[Any] | None) -> QuerySet[Draft]:
        return Draft.with_deleted().filter(deleted_at=None)


async def test_restore_keeps_what_an_all_override_hides(tmp_path: Path) -> None:
    url = f"sqlite://{tmp_path / 'drafts.sqlite3'}"
    database = await Database.connect(url, max_size=1, wait=1)
    try:
        await database.aexecute(
            create_table_sql(Draft.__table__, table_state(Draft), "sqlite")
        )
        app = Hinoki(include=[Drafts, StatesNoneRows], modules=[DatabaseModule(url)])
        async with ASGIClient(app) as c:
            with use_database(database):
                hidden = await Draft.acreate(title="archived")
                shown = await Draft.acreate(title="open")
                await Draft.with_deleted().filter(id=hidden.id).adelete()
                await Draft.with_deleted().filter(id=shown.id).adelete()
                assert (await c.post(f"/drafts/{hidden.id}/restore")).status == 404
                assert (await c.post(f"/drafts/{shown.id}/restore")).status == 200
                await Draft.with_deleted().filter(id=shown.id).adelete()
                assert (await c.post(f"/kept/{shown.id}/restore")).status == 200
    finally:
        database.close()


@pytest.mark.skipif(not POSTGRES, reason="HINOKI_TEST_DATABASE_URL is not set")
async def test_restore_sees_a_row_that_leaves_the_scope_while_it_waits() -> None:
    database = await Database.connect(POSTGRES, max_size=2, wait=5)
    other = await Database.connect(POSTGRES, max_size=1, wait=5)
    try:
        await database.aexecute(f"DROP TABLE IF EXISTS {Draft.__table__}")
        await database.aexecute(
            create_table_sql(Draft.__table__, table_state(Draft), "postgres")
        )
        app = Hinoki(include=[Drafts], modules=[DatabaseModule(POSTGRES)])
        async with ASGIClient(app) as c:
            with use_database(database):
                row = await Draft.acreate(title="open")
                await Draft.with_deleted().filter(id=row.id).adelete()
            async with other.atomic():
                with use_database(other):
                    await (
                        Draft.with_deleted()
                        .filter(id=row.id)
                        .aupdate({"title": "archived"})
                    )
                pending = asyncio.ensure_future(c.post(f"/drafts/{row.id}/restore"))
                done, _ = await asyncio.wait({pending}, timeout=0.5)
                assert not done
            assert (await pending).status == 404
    finally:
        await database.aexecute(f"DROP TABLE IF EXISTS {Draft.__table__}")
        database.close()
        other.close()
