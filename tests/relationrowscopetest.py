"""Tests for forward relation-path RowScope and owned_by (1 and 2 hops)."""

from __future__ import annotations

import dataclasses
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, cast
from uuid import UUID, uuid4

import pytest

from hinoki import (
    API,
    UNSET,
    Access,
    Caller,
    Field,
    Hinoki,
    Schema,
    Unset,
    crud,
    http,
)
from hinoki.auth import BearerAuth
from hinoki.db import Database, DatabaseModule
from hinoki.errors import FieldError, Forbidden, RegistrationError
from hinoki.filters import Eq, FilterSet, Search
from hinoki.orm import (
    ManyToMany,
    Model,
    OnDelete,
    field,
    foreign_key,
    many_to_many,
    soft_delete,
    use_database,
    uuid_pk,
)
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.pagination import CursorPagination, PageNumberPagination
from hinoki.resources import RowScope, from_user, owned_by
from hinoki.testing import ASGIClient

POSTGRES_URL = os.environ.get("HINOKI_TEST_DATABASE_URL")
BACKENDS = [
    pytest.param("sqlite", id="sqlite"),
    pytest.param(
        "postgres",
        id="postgres",
        marks=pytest.mark.skipif(
            POSTGRES_URL is None,
            reason="HINOKI_TEST_DATABASE_URL is not set",
        ),
    ),
]


class RelUser(Model, table="rrs_users"):
    id: int = field(primary_key=True)
    sub: str
    tenant: str


@soft_delete()
class RelWorkspace(Model, table="rrs_workspaces"):
    id: UUID = uuid_pk()
    user_id: int
    owner_sub: str
    tenant: str
    name: str
    deleted_at: datetime | None = None


@soft_delete()
class RelRemote(Model, table="rrs_remotes"):
    id: UUID = uuid_pk()
    workspace_id: UUID = foreign_key(
        RelWorkspace, on_delete=OnDelete.CASCADE, related_name="remotes"
    )
    user_id: int
    owner_sub: str
    tenant: str
    name: str
    deleted_at: datetime | None = None


class RelCard(Model, table="rrs_cards"):
    id: UUID = uuid_pk()
    remote_id: UUID | None = foreign_key(
        RelRemote, on_delete=OnDelete.SET_NULL, related_name="cards", default=None
    )
    title: str


class RelProfile(Model, table="rrs_profiles"):
    id: UUID = uuid_pk()
    user_id: int = foreign_key(
        RelUser, on_delete=OnDelete.CASCADE, unique=True, related_name="profile"
    )
    bio: str


class RelSetting(Model, table="rrs_settings"):
    id: UUID = uuid_pk()
    profile_id: UUID = foreign_key(
        RelProfile, on_delete=OnDelete.CASCADE, unique=True, related_name="setting"
    )
    theme: str


class RelBoard(Model, table="rrs_boards"):
    id: UUID = uuid_pk()
    user_id: int
    name: str
    cards: ClassVar[ManyToMany[RelCard]] = many_to_many(
        RelCard, ids_name="card_ids", max_items=5
    )


class RelExtra(Model, table="rrs_extras"):
    id: UUID = uuid_pk()
    card_id: UUID = foreign_key(RelCard, on_delete=OnDelete.CASCADE)
    meta: dict[str, Any] = field(default_factory=dict)


MODELS: list[type[Model]] = [
    RelUser,
    RelWorkspace,
    RelRemote,
    RelCard,
    RelProfile,
    RelSetting,
    RelBoard,
    *RelBoard.__bridges__,
    RelExtra,
]


class CardOut(Schema):
    id: UUID
    remote_id: UUID | None
    title: str


class CardIn(Schema):
    remote_id: UUID | None = None
    title: str


class CardPatch(Schema):
    remote_id: UUID | Unset | None = UNSET
    title: str | Unset = UNSET


class CardFilters(FilterSet):
    remote_id: Eq[UUID]
    search = Search("title")
    ordering = ("id", "title")


class SettingOut(Schema):
    id: UUID
    profile_id: UUID
    theme: str


class SettingIn(Schema):
    profile_id: UUID
    theme: str


class SettingPatch(Schema):
    profile_id: UUID | Unset = UNSET
    theme: str | Unset = UNSET


CardIds = Annotated[set[UUID], Field(max_length=5)]


class BoardOut(Schema):
    id: UUID
    name: str
    card_ids: set[UUID]


class BoardIn(Schema):
    name: str
    card_ids: CardIds = Field(default_factory=set)


class BoardPatch(Schema):
    name: str | Unset = UNSET
    card_ids: CardIds | Unset = UNSET


class CountOut(Schema):
    count: int


@dataclasses.dataclass(frozen=True, slots=True)
class FakeUser:
    id: int
    sub: str
    tenant: str


USERS: dict[str, FakeUser] = {
    "alice": FakeUser(id=1, sub="alice", tenant="t-a"),
    "bob": FakeUser(id=2, sub="bob", tenant="t-b"),
}


class FakeAuth(BearerAuth[FakeUser | None]):
    async def resolve_token(self, token: str) -> Caller[FakeUser | None] | None:
        if token == "noclaim":  # noqa: S105 - synthetic test bearer header
            return Caller(id="noclaim", user=None, claims={})
        user = USERS.get(token)
        if user is None:
            return None
        return Caller(id=user.sub, user=user, claims={"tenant": user.tenant})


ACCESS = Access(auth=FakeAuth())
ALICE = {"authorization": "Bearer alice"}
BOB = {"authorization": "Bearer bob"}
NOCLAIM = {"authorization": "Bearer noclaim"}


@asynccontextmanager
async def _open_db(backend: str, tmp_path: Path) -> AsyncIterator[tuple[Database, str]]:
    if backend == "sqlite":
        url = f"sqlite://{tmp_path / 'rrs.db'}"
    else:
        assert POSTGRES_URL is not None
        url = POSTGRES_URL
    db = await Database.connect(url, max_size=2, wait=5)
    try:
        if backend == "postgres":
            for model in reversed(MODELS):
                await db.aexecute(f"DROP TABLE IF EXISTS {model.__table__} CASCADE")
        for model in MODELS:
            await db.aexecute(
                create_table_sql(model.__table__, table_state(model), db.dialect)
            )
        yield db, url
    finally:
        if backend == "postgres":
            for model in reversed(MODELS):
                await db.aexecute(f"DROP TABLE IF EXISTS {model.__table__} CASCADE")
        db.close()


@dataclasses.dataclass(frozen=True, slots=True)
class Seeded:
    u_alice: RelUser
    u_bob: RelUser
    ws_alice: RelWorkspace
    ws_bob: RelWorkspace
    ws_alice_deleted: RelWorkspace
    rem_alice_1: RelRemote
    rem_alice_2: RelRemote
    rem_bob: RelRemote
    rem_alice_deleted: RelRemote
    rem_under_deleted_ws: RelRemote
    card_alice_1: RelCard
    card_alice_2: RelCard
    card_bob: RelCard
    card_under_deleted_rem: RelCard
    card_under_deleted_ws: RelCard


async def _seed(db: Database) -> Seeded:
    now = datetime.now(UTC)
    with use_database(db):
        u_alice = await RelUser.acreate(id=1, sub="alice", tenant="t-a")
        u_bob = await RelUser.acreate(id=2, sub="bob", tenant="t-b")
        USERS["alice"] = FakeUser(id=u_alice.id, sub="alice", tenant="t-a")
        USERS["bob"] = FakeUser(id=u_bob.id, sub="bob", tenant="t-b")

        ws_alice = await RelWorkspace.acreate(
            user_id=u_alice.id, owner_sub="alice", tenant="t-a", name="ws-a"
        )
        ws_bob = await RelWorkspace.acreate(
            user_id=u_bob.id, owner_sub="bob", tenant="t-b", name="ws-b"
        )
        ws_alice_deleted = await RelWorkspace.acreate(
            user_id=u_alice.id,
            owner_sub="alice",
            tenant="t-a",
            name="ws-a-del",
            deleted_at=now,
        )

        rem_alice_1 = await RelRemote.acreate(
            workspace_id=ws_alice.id,
            user_id=u_alice.id,
            owner_sub="alice",
            tenant="t-a",
            name="rem-a1",
        )
        rem_alice_2 = await RelRemote.acreate(
            workspace_id=ws_alice.id,
            user_id=u_alice.id,
            owner_sub="alice",
            tenant="t-a",
            name="rem-a2",
        )
        rem_bob = await RelRemote.acreate(
            workspace_id=ws_bob.id,
            user_id=u_bob.id,
            owner_sub="bob",
            tenant="t-b",
            name="rem-b",
        )
        rem_alice_deleted = await RelRemote.acreate(
            workspace_id=ws_alice.id,
            user_id=u_alice.id,
            owner_sub="alice",
            tenant="t-a",
            name="rem-a-del",
            deleted_at=now,
        )
        rem_under_deleted_ws = await RelRemote.acreate(
            workspace_id=ws_alice_deleted.id,
            user_id=u_alice.id,
            owner_sub="alice",
            tenant="t-a",
            name="rem-del-ws",
        )

        card_alice_1 = await RelCard.acreate(remote_id=rem_alice_1.id, title="a-one")
        card_alice_2 = await RelCard.acreate(remote_id=rem_alice_2.id, title="a-two")
        card_bob = await RelCard.acreate(remote_id=rem_bob.id, title="b-one")
        card_under_deleted_rem = await RelCard.acreate(
            remote_id=rem_alice_deleted.id, title="a-del-rem"
        )
        card_under_deleted_ws = await RelCard.acreate(
            remote_id=rem_under_deleted_ws.id, title="a-del-ws"
        )

    return Seeded(
        u_alice=u_alice,
        u_bob=u_bob,
        ws_alice=ws_alice,
        ws_bob=ws_bob,
        ws_alice_deleted=ws_alice_deleted,
        rem_alice_1=rem_alice_1,
        rem_alice_2=rem_alice_2,
        rem_bob=rem_bob,
        rem_alice_deleted=rem_alice_deleted,
        rem_under_deleted_ws=rem_under_deleted_ws,
        card_alice_1=card_alice_1,
        card_alice_2=card_alice_2,
        card_bob=card_bob,
        card_under_deleted_rem=card_under_deleted_rem,
        card_under_deleted_ws=card_under_deleted_ws,
    )


def _card_app(
    db_url: str,
    scope: RowScope[RelCard, Any],
    *,
    pagination: Any = None,
) -> Hinoki:
    kwargs: dict[str, Any] = {
        "path": "/api/cards",
        "read": CardOut,
        "create": CardIn,
        "update": CardPatch,
        "delete": True,
        "access": ACCESS,
        "scope": scope,
        "filters": CardFilters,
    }
    if pagination is not None:
        kwargs["pagination"] = pagination
    resource = crud(RelCard, **kwargs)
    return Hinoki(include=[resource.api()], modules=[DatabaseModule(db_url)])


# --- Registration validation tests ---


def test_registration_rejects_invalid_paths_and_hops() -> None:
    with pytest.raises(RegistrationError, match="invalid RowScope column path"):
        owned_by(RelCard, "", key=from_user("id"))
    with pytest.raises(RegistrationError, match="invalid RowScope column path"):
        owned_by(RelCard, "remote__user_id__", key=from_user("id"))
    with pytest.raises(RegistrationError, match="invalid RowScope column path"):
        owned_by(RelCard, "__user_id", key=from_user("id"))
    with pytest.raises(RegistrationError, match="exceeds the maximum of 2"):
        owned_by(RelExtra, "card__remote__workspace__user_id", key=from_user("id"))
    with pytest.raises(RegistrationError, match="has no relation 'missing'"):
        owned_by(RelCard, "missing__user_id", key=from_user("id"))
    with pytest.raises(RegistrationError, match="cannot cross reverse relation"):
        owned_by(RelWorkspace, "remotes__user_id", key=from_user("id"))
    with pytest.raises(RegistrationError, match="cannot cross reverse relation"):
        owned_by(RelUser, "profile__bio")
    with pytest.raises(RegistrationError, match="cannot cross many-to-many relation"):
        owned_by(RelBoard, "cards__title")
    with pytest.raises(RegistrationError, match="has no column 'nope'"):
        owned_by(RelCard, "remote__nope", key=from_user("id"))
    with pytest.raises(RegistrationError, match="text, integer, uuid, or boolean"):
        owned_by(RelExtra, "meta", key=from_user("id"))
    with pytest.raises(RegistrationError, match=r"Caller\.id is text"):
        owned_by(RelCard, "remote__user_id")
    with pytest.raises(RegistrationError, match="requires a text column"):
        RowScope.by_caller(RelCard, "remote__user_id")
    with pytest.raises(RegistrationError, match="claim= or key=, not both"):
        owned_by(RelCard, "remote__tenant", claim="tenant", key=from_user("tenant"))


def test_registration_checks_crud_and_apply_contracts() -> None:
    wrong_scope = owned_by(RelRemote, "workspace__user_id", key=from_user("id"))
    with pytest.raises(RegistrationError, match="belongs to RelRemote, not RelCard"):
        crud(
            RelCard,
            path="/api/cards",
            read=CardOut,
            access=ACCESS,
            scope=wrong_scope,
        ).api()

    good_scope = owned_by(RelCard, "remote__user_id", key=from_user("id"))
    with pytest.raises(RegistrationError, match="needs an access policy"):
        crud(RelCard, path="/api/cards", read=CardOut, scope=good_scope).api()

    with pytest.raises(RegistrationError, match="expected a RelCard QuerySet"):
        good_scope.apply(cast(Any, RelRemote.all()), None)

    # Target PK is allowed on a relation path (unlike direct-column PK).
    pk_scope = owned_by(RelSetting, "profile__user__id", key=from_user("id"))
    crud(
        RelSetting,
        path="/api/settings",
        read=SettingOut,
        access=ACCESS,
        scope=pk_scope,
    ).api()


# --- 1-hop FK end-to-end tests ---


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_one_hop_fk_reads_filters_ordering_and_pagination(
    backend: str, tmp_path: Path
) -> None:
    async with _open_db(backend, tmp_path) as (db, db_url):
        data = await _seed(db)
        scope = owned_by(RelCard, "remote__user_id", key=from_user("id"))

        app = _card_app(db_url, scope, pagination=PageNumberPagination(page_size=10))
        async with ASGIClient(app) as client:
            res = await client.get("/api/cards", headers=ALICE)
            assert res.status == 200
            ids = {item["id"] for item in res.body["items"]}
            # Soft-deleted remote's card is excluded; Bob's card is excluded.
            assert ids == {
                str(data.card_alice_1.id),
                str(data.card_alice_2.id),
                str(data.card_under_deleted_ws.id),
            }

            # Direct retrieve of Bob's card or soft-deleted remote's card -> 404.
            assert (
                await client.get(f"/api/cards/{data.card_bob.id}", headers=ALICE)
            ).status == 404
            assert (
                await client.get(
                    f"/api/cards/{data.card_under_deleted_rem.id}", headers=ALICE
                )
            ).status == 404
            assert (
                await client.get(f"/api/cards/{data.card_alice_1.id}", headers=ALICE)
            ).status == 200

            # Filter and ordering cannot bypass scope.
            by_bob_remote = await client.get(
                "/api/cards",
                query=f"remote_id={data.rem_bob.id}&ordering=-id",
                headers=ALICE,
            )
            assert by_bob_remote.status == 200
            assert by_bob_remote.body["items"] == []

            # Missing user -> 403.
            assert (await client.get("/api/cards", headers=NOCLAIM)).status == 403

        # Cursor pagination respects relation-path scope.
        cursor_app = _card_app(
            db_url,
            scope,
            pagination=CursorPagination(
                page_size=1,
                secret="test-cursor-secret-value-32-bytes!",  # noqa: S106
            ),
        )
        async with ASGIClient(cursor_app) as client:
            p1 = await client.get("/api/cards", headers=ALICE)
            assert p1.status == 200
            body1 = p1.body
            assert len(body1["items"]) == 1
            assert body1["items"][0]["id"] != str(data.card_bob.id)
            nxt = body1["next"]
            assert nxt is not None
            p2 = await client.get("/api/cards", query=f"cursor={nxt}", headers=ALICE)
            assert p2.status == 200
            assert p2.body["items"][0]["id"] != str(data.card_bob.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_one_hop_fk_create_update_delete(backend: str, tmp_path: Path) -> None:
    async with _open_db(backend, tmp_path) as (db, db_url):
        data = await _seed(db)
        scope = owned_by(RelCard, "remote__user_id", key=from_user("id"))
        app = _card_app(db_url, scope)

        async with ASGIClient(app) as client:
            # Create under own remote -> 201.
            created = await client.post(
                "/api/cards",
                headers=ALICE,
                json={"remote_id": str(data.rem_alice_1.id), "title": "new-a"},
            )
            assert created.status == 201
            new_id = created.body["id"]

            # Create under Bob's, missing, null, or soft-deleted remote
            # all fail identically with 422 unknown_reference on remote_id.
            for bad_remote in (
                str(data.rem_bob.id),
                str(uuid4()),
                None,
                str(data.rem_alice_deleted.id),
            ):
                bad = await client.post(
                    "/api/cards",
                    headers=ALICE,
                    json={"remote_id": bad_remote, "title": "bad"},
                )
                assert bad.status == 422
                detail = bad.body["details"][0]
                assert detail["path"] == "remote_id"
                assert detail["code"] == "unknown_reference"

            # Update own card title -> 200.
            upd = await client.patch(
                f"/api/cards/{new_id}", headers=ALICE, json={"title": "renamed"}
            )
            assert upd.status == 200
            assert upd.body["title"] == "renamed"

            # Move own card to another own remote -> 200.
            moved = await client.patch(
                f"/api/cards/{new_id}",
                headers=ALICE,
                json={"remote_id": str(data.rem_alice_2.id)},
            )
            assert moved.status == 200
            assert moved.body["remote_id"] == str(data.rem_alice_2.id)

            # Move own card to Bob's remote -> 422 unknown_reference, row unchanged.
            bad_move = await client.patch(
                f"/api/cards/{new_id}",
                headers=ALICE,
                json={"remote_id": str(data.rem_bob.id)},
            )
            assert bad_move.status == 422
            assert bad_move.body["details"][0]["code"] == "unknown_reference"

            # Update Bob's card -> 404, Bob's card untouched.
            cross_upd = await client.patch(
                f"/api/cards/{data.card_bob.id}",
                headers=ALICE,
                json={"title": "hacked"},
            )
            assert cross_upd.status == 404

            # Delete Bob's card -> 404, Bob's card untouched.
            cross_del = await client.delete(
                f"/api/cards/{data.card_bob.id}", headers=ALICE
            )
            assert cross_del.status == 404

            # Delete own card -> 204.
            own_del = await client.delete(f"/api/cards/{new_id}", headers=ALICE)
            assert own_del.status == 204

        with use_database(db):
            bob_card = await RelCard.filter(id=data.card_bob.id).aget()
            assert bob_card.title == "b-one"


@pytest.mark.asyncio
async def test_custom_hooks_cannot_escape_relation_scope(tmp_path: Path) -> None:
    async with _open_db("sqlite", tmp_path) as (db, db_url):
        data = await _seed(db)
        scope = owned_by(RelCard, "remote__user_id", key=from_user("id"))

        @crud(
            RelCard,
            path="/api/cards",
            read=CardOut,
            create=CardIn,
            update=CardPatch,
            delete=True,
            access=ACCESS,
            scope=scope,
        )
        class BadHooks(API):
            async def store(self, values: dict[str, Any], caller: Any) -> RelCard:
                return await RelCard.acreate(
                    remote_id=data.rem_bob.id, title=values["title"]
                )

            async def change(
                self, item: RelCard, scoped: Any, values: dict[str, Any], caller: Any
            ) -> RelCard:
                await scoped.aupdate({"remote_id": data.rem_bob.id})
                return await RelCard.filter(id=item.id).aget()

        app = Hinoki(include=[BadHooks], modules=[DatabaseModule(db_url)])
        async with ASGIClient(app) as client:
            before_count = 0
            with use_database(db):
                before_count = await RelCard.all().acount()

            # store creating out-of-scope row fails and rolls back.
            res = await client.post(
                "/api/cards",
                headers=ALICE,
                json={"remote_id": str(data.rem_alice_1.id), "title": "escape"},
            )
            assert res.status == 500

            with use_database(db):
                assert await RelCard.all().acount() == before_count

            # change moving row out of scope fails with 404 and rolls back.
            res2 = await client.patch(
                f"/api/cards/{data.card_alice_1.id}",
                headers=ALICE,
                json={"title": "escape"},
            )
            assert res2.status == 404

            with use_database(db):
                still = await RelCard.filter(id=data.card_alice_1.id).aget()
                assert still.remote_id == data.rem_alice_1.id


# --- 2-hop FK, claim=, caller forms, and soft-deleted hops ---


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_two_hop_fk_all_paths_and_soft_delete(
    backend: str, tmp_path: Path
) -> None:
    async with _open_db(backend, tmp_path) as (db, db_url):
        data = await _seed(db)
        scope = owned_by(RelCard, "remote__workspace__user_id", key=from_user("id"))
        app = _card_app(db_url, scope)

        async with ASGIClient(app) as client:
            res = await client.get("/api/cards", headers=ALICE)
            assert res.status == 200
            # Both soft-deleted remote AND soft-deleted workspace are excluded.
            assert {item["id"] for item in res.body["items"]} == {
                str(data.card_alice_1.id),
                str(data.card_alice_2.id),
            }

            assert (
                await client.get(
                    f"/api/cards/{data.card_under_deleted_ws.id}", headers=ALICE
                )
            ).status == 404
            assert (
                await client.get(f"/api/cards/{data.card_bob.id}", headers=ALICE)
            ).status == 404

            # Create under valid 2-hop remote succeeds; soft-deleted workspace fails.
            ok = await client.post(
                "/api/cards",
                headers=ALICE,
                json={"remote_id": str(data.rem_alice_1.id), "title": "two-hop-ok"},
            )
            assert ok.status == 201
            cid = ok.body["id"]

            for bad_remote in (
                str(data.rem_bob.id),
                str(data.rem_under_deleted_ws.id),
            ):
                bad = await client.post(
                    "/api/cards",
                    headers=ALICE,
                    json={"remote_id": bad_remote, "title": "two-hop-bad"},
                )
                assert bad.status == 422
                assert bad.body["details"][0]["code"] == "unknown_reference"

            # Update & delete own 2-hop card work; Bob's returns 404.
            assert (
                await client.patch(
                    f"/api/cards/{cid}", headers=ALICE, json={"title": "two-hop-upd"}
                )
            ).status == 200
            assert (
                await client.patch(
                    f"/api/cards/{data.card_bob.id}",
                    headers=ALICE,
                    json={"title": "nope"},
                )
            ).status == 404
            assert (
                await client.delete(f"/api/cards/{data.card_bob.id}", headers=ALICE)
            ).status == 404
            assert (
                await client.delete(f"/api/cards/{cid}", headers=ALICE)
            ).status == 204


@pytest.mark.asyncio
async def test_claim_and_caller_forms_one_and_two_hops(tmp_path: Path) -> None:
    async with _open_db("sqlite", tmp_path) as (db, db_url):
        data = await _seed(db)
        scopes: list[RowScope[RelCard, Any]] = [
            owned_by(RelCard, "remote__tenant", claim="tenant"),
            owned_by(RelCard, "remote__workspace__tenant", claim="tenant"),
            owned_by(RelCard, "remote__owner_sub"),
            owned_by(RelCard, "remote__workspace__owner_sub"),
        ]
        for scope in scopes:
            app = _card_app(db_url, scope)
            async with ASGIClient(app) as client:
                res = await client.get("/api/cards", headers=BOB)
                assert res.status == 200
                assert [item["id"] for item in res.body["items"]] == [
                    str(data.card_bob.id)
                ]

                assert (
                    await client.get(f"/api/cards/{data.card_alice_1.id}", headers=BOB)
                ).status == 404

                bad = await client.post(
                    "/api/cards",
                    headers=BOB,
                    json={"remote_id": str(data.rem_alice_1.id), "title": "x"},
                )
                assert bad.status == 422

                if scope._source == "claim":
                    assert (
                        await client.get("/api/cards", headers=NOCLAIM)
                    ).status == 403


# --- One-to-one forward relation tests ---


@pytest.mark.asyncio
async def test_one_to_one_forward_scope(tmp_path: Path) -> None:
    async with _open_db("sqlite", tmp_path) as (db, db_url):
        data = await _seed(db)
        with use_database(db):
            p_alice = await RelProfile.acreate(user_id=data.u_alice.id, bio="a")
            p_bob = await RelProfile.acreate(user_id=data.u_bob.id, bio="b")
            s_alice = await RelSetting.acreate(profile_id=p_alice.id, theme="light")
            s_bob = await RelSetting.acreate(profile_id=p_bob.id, theme="dark")

        for path in ("profile__user_id", "profile__user__id"):
            scope = owned_by(RelSetting, path, key=from_user("id"))
            resource = crud(
                RelSetting,
                path="/api/settings",
                read=SettingOut,
                create=SettingIn,
                update=SettingPatch,
                delete=True,
                access=ACCESS,
                scope=scope,
            )
            app = Hinoki(include=[resource.api()], modules=[DatabaseModule(db_url)])
            async with ASGIClient(app) as client:
                res = await client.get("/api/settings", headers=ALICE)
                assert res.status == 200
                assert [item["id"] for item in res.body["items"]] == [str(s_alice.id)]
                assert (
                    await client.get(f"/api/settings/{s_bob.id}", headers=ALICE)
                ).status == 404
                bad = await client.post(
                    "/api/settings",
                    headers=ALICE,
                    json={"profile_id": str(p_bob.id), "theme": "x"},
                )
                assert bad.status == 422


# --- links= and manual for_caller tests ---


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_links_with_relation_path_scope(backend: str, tmp_path: Path) -> None:
    async with _open_db(backend, tmp_path) as (db, db_url):
        data = await _seed(db)
        board_scope = owned_by(RelBoard, "user_id", key=from_user("id"))
        card_scope = owned_by(
            RelCard, "remote__workspace__user_id", key=from_user("id")
        )

        resource = crud(
            RelBoard,
            path="/api/boards",
            read=BoardOut,
            create=BoardIn,
            update=BoardPatch,
            delete=True,
            access=ACCESS,
            scope=board_scope,
            links={"cards": card_scope},
        )
        app = Hinoki(include=[resource.api()], modules=[DatabaseModule(db_url)])
        async with ASGIClient(app) as client:
            ok = await client.post(
                "/api/boards",
                headers=ALICE,
                json={"name": "b1", "card_ids": [str(data.card_alice_1.id)]},
            )
            assert ok.status == 201
            assert ok.body["card_ids"] == [str(data.card_alice_1.id)]

            # Linking Bob's card is rejected with 422 unknown_reference.
            bad = await client.post(
                "/api/boards",
                headers=ALICE,
                json={"name": "b2", "card_ids": [str(data.card_bob.id)]},
            )
            assert bad.status == 422
            assert bad.body["details"][0]["code"] == "unknown_reference"

            # Linking a card under a soft-deleted workspace is also rejected.
            bad_del = await client.post(
                "/api/boards",
                headers=ALICE,
                json={"name": "b3", "card_ids": [str(data.card_under_deleted_ws.id)]},
            )
            assert bad_del.status == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_for_caller_manual_actions_and_bulk_writes(
    backend: str, tmp_path: Path
) -> None:
    async with _open_db(backend, tmp_path) as (db, db_url):
        data = await _seed(db)
        scope_1 = owned_by(RelCard, "remote__user_id", key=from_user("id"))
        scope_2 = owned_by(RelCard, "remote__workspace__user_id", key=from_user("id"))

        class BulkAPI(API):
            @http.post("/api/bulk-rename", access=ACCESS)
            async def bulk_rename(self, caller: Caller[FakeUser]) -> CountOut:
                updated = await scope_2.for_caller(caller).aupdate({"title": "bulk"})
                return CountOut(count=len(updated))

            @http.delete("/api/bulk-clear", access=ACCESS)
            async def bulk_clear(self, caller: Caller[FakeUser]) -> CountOut:
                deleted = (
                    await scope_1.for_caller(caller)
                    .filter(id=data.card_bob.id)
                    .adelete()
                )
                return CountOut(count=deleted)

        app = Hinoki(include=[BulkAPI], modules=[DatabaseModule(db_url)])

        async with ASGIClient(app) as client:
            res = await client.post("/api/bulk-rename", headers=ALICE)
            assert res.status == 200
            assert res.body["count"] == 2

            res_del = await client.delete("/api/bulk-clear", headers=ALICE)
            assert res_del.status == 200
            assert res_del.body["count"] == 0

        with use_database(db):
            bob_card = await RelCard.filter(id=data.card_bob.id).aget()
            assert bob_card.title == "b-one"
            a1 = await RelCard.filter(id=data.card_alice_1.id).aget()
            assert a1.title == "bulk"

            # Direct for_caller with missing caller raises Forbidden.
            with pytest.raises(Forbidden):
                scope_2.for_caller(None)

            # User-written relation filters remain forbidden on bulk writes even
            # when combined with a relation-path RowScope.
            alice_caller: Caller[FakeUser] = Caller(id="alice", user=USERS["alice"])
            board_scope = owned_by(RelBoard, "user_id", key=from_user("id"))
            with pytest.raises(FieldError, match="cannot filter across a relation"):
                await (
                    board_scope.for_caller(alice_caller)
                    .filter(cards__title="bulk")
                    .adelete()
                )
            with pytest.raises(FieldError, match="cannot filter across a relation"):
                await (
                    board_scope.for_caller(alice_caller)
                    .filter(cards__title="bulk")
                    .aupdate({"name": "nope"})
                )
            with pytest.raises(FieldError, match="cannot filter across a relation"):
                await (
                    scope_1.for_caller(alice_caller)
                    .filter(remote__tenant="t-a")
                    .ahard_delete()
                )
