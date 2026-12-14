"""``crud(input_errors=...)``: the generated update judges the semantic body
constraints after the access policy and the row lookup, so the answers keep the
order 422 (structure), 403 (no user), 404 (foreign row), 400 (semantic).

Two small resources show how one phase is customised. ``HookArchives`` states the
owner with ``scope=`` and applies the domain rule in the ``change`` hook.
``MixinArchives`` gets the same owner-scoped query from a mixin. Both call the
same service."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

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
    core,
    crud,
)
from hinoki.cli.actioninfo import (
    describe_action_detail,
    find_action,
    render_action_text,
)
from hinoki.crypto import ClaimsJWTAuth, JWTKey
from hinoki.db import Database, DatabaseModule
from hinoki.errors import APIError, InputErrors, RegistrationError, ValidationType
from hinoki.orm import Model, QuerySet, field, use_database, uuid_pk
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.resources import (
    CrudErrors,
    OwnedMixin,
    from_user,
    lookup_user,
    owned_by,
)
from hinoki.runtime.kiso import KisoWorker
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch

SECRET = b"i" * 32
STRUCTURAL_MAX = 10_000
SEMANTIC_MAX = 255
ALICE_ROW = UUID(int=1)
BOB_ROW = UUID(int=2)
MISSING = UUID(int=99)


class Account(Model, table="ie_accounts"):
    id: str = field(primary_key=True, max_length=32)
    subject: str = field(unique=True, max_length=64)


class Archive(Model, table="ie_archives"):
    id: UUID = uuid_pk()
    user_id: str
    username: str
    password: str


class ArchiveOut(Schema):
    id: UUID
    username: str


class ArchivePatch(Schema):
    username: Annotated[str, Field(min_length=1, max_length=STRUCTURAL_MAX)] | Unset = (
        UNSET
    )
    password: Annotated[str, Field(min_length=1, max_length=STRUCTURAL_MAX)] | Unset = (
        UNSET
    )


class Tokens(ClaimsJWTAuth):
    keys = (JWTKey(None, "HS256", SECRET),)


class BadPayload(APIError):
    status = 400
    code = "022_001"
    message = "Invalid payload."


def bearer(subject: str) -> dict[str, str]:
    claims = {"sub": subject, "exp": 4_000_000_000}
    token = core.jwt_encode(core.encode_json(claims), (None, "HS256", SECRET, False))
    return {"authorization": f"Bearer {token}"}


ALICE, BOB, NOBODY = bearer("sub-alice"), bearer("sub-bob"), bearer("sub-nobody")
access = Access(
    Tokens(), user=lookup_user(Account, "subject"), user_timing="after_binding"
)
deferred = InputErrors(defer=(ValidationType.MIN_LENGTH,), deferred=BadPayload)


def seal(plain: str) -> str:
    return f"sealed:{plain[::-1]}"


async def apply_domain_rule(values: dict[str, Any]) -> dict[str, Any]:
    """The service: a semantic limit and the password encryption."""
    for name in ("username", "password"):
        value = values.get(name)
        if isinstance(value, str) and len(value) > SEMANTIC_MAX:
            raise BadPayload()
    if "password" in values:
        values["password"] = seal(values["password"])
    return values


@crud(
    Archive,
    path="/hook",
    read=ArchiveOut,
    update=ArchivePatch,
    access=access,
    scope=owned_by(Archive, "user_id", key=from_user("id")),
    input_errors=deferred,
)
class HookArchives(API):
    async def change(
        self,
        item: Any,
        scoped: QuerySet[Archive],
        values: dict[str, Any],
        principal: Any,
    ) -> Any:
        return await super().change(  # type: ignore[misc]
            item, scoped, await apply_domain_rule(values), principal
        )


class OwnedByCaller(API):
    """A mixin that only builds the owner-scoped query."""

    def get_queryset(self, principal: Caller[Any]) -> QuerySet[Archive]:
        return Archive.filter(user_id=principal.user.id)


@crud(
    Archive,
    path="/mixin",
    read=ArchiveOut,
    update=ArchivePatch,
    access=access,
    input_errors=deferred,
)
class MixinArchives(OwnedByCaller):
    async def change(
        self,
        item: Any,
        scoped: QuerySet[Archive],
        values: dict[str, Any],
        principal: Any,
    ) -> Any:
        return await super().change(  # type: ignore[misc]
            item, scoped, await apply_domain_rule(values), principal
        )


class UserOwned(OwnedMixin):
    """The project's convention: a row belongs to the user in ``user_id``."""

    owner_column = "user_id"
    owner_key = from_user("id")


@crud(
    Archive,
    path="/owned",
    read=ArchiveOut,
    update=ArchivePatch,
    access=access,
    input_errors=deferred,
)
class OwnedArchives(UserOwned):
    async def change(
        self,
        item: Any,
        scoped: QuerySet[Archive],
        values: dict[str, Any],
        principal: Any,
    ) -> Any:
        return await super().change(  # type: ignore[misc]
            item, scoped, await apply_domain_rule(values), principal
        )


@pytest.fixture
async def kiso_port(tmp_path: Path) -> AsyncIterator[int]:
    url = f"sqlite://{tmp_path / 'ie-kiso.sqlite3'}"
    database = await Database.connect(url, max_size=1, wait=1)
    worker: KisoWorker | None = None
    try:
        for model in (Account, Archive):
            await database.aexecute(
                create_table_sql(model.__table__, table_state(model), "sqlite")
            )
        with use_database(database):
            await Account.acreate(id="acc-alice", subject="sub-alice")
            await Account.acreate(id="acc-bob", subject="sub-bob")
            await Archive.acreate(
                id=ALICE_ROW, user_id="acc-alice", username="a", password="x"
            )
        app = Hinoki(include=[HookArchives], modules=[DatabaseModule(url)])
        worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=True)
        yield await worker.start()
    finally:
        if worker is not None:
            await worker.stop()
        database.close()


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[ASGIClient]:
    # the pool the app uses is its own; assertions read through this one
    url = f"sqlite://{tmp_path / 'ie.sqlite3'}"
    database = await Database.connect(url, max_size=1, wait=1)
    try:
        for model in (Account, Archive):
            await database.aexecute(
                create_table_sql(model.__table__, table_state(model), "sqlite")
            )
        with use_database(database):
            await Account.acreate(id="acc-alice", subject="sub-alice")
            await Account.acreate(id="acc-bob", subject="sub-bob")
            await Archive.acreate(
                id=ALICE_ROW, user_id="acc-alice", username="a", password="x"
            )
            await Archive.acreate(
                id=BOB_ROW, user_id="acc-bob", username="b", password="y"
            )
        app = Hinoki(
            include=[HookArchives, MixinArchives, OwnedArchives],
            modules=[DatabaseModule(url)],
        )
        async with ASGIClient(app) as client:
            with use_database(database):
                yield client
    finally:
        database.close()


CASES = [
    # token, row, body, status
    (NOBODY, ALICE_ROW, {"username": 5}, 422),
    (BOB, ALICE_ROW, {"username": "x" * (STRUCTURAL_MAX + 1)}, 422),
    (NOBODY, ALICE_ROW, {"username": ""}, 403),
    (BOB, ALICE_ROW, {"username": ""}, 404),
    (BOB, MISSING, {"username": ""}, 404),
    (ALICE, ALICE_ROW, {"username": ""}, 400),
    (BOB, ALICE_ROW, {"username": "x" * (SEMANTIC_MAX + 1)}, 404),
    (ALICE, ALICE_ROW, {"username": "x" * (SEMANTIC_MAX + 1)}, 400),
    (ALICE, ALICE_ROW, {"username": "ok"}, 200),
]


@pytest.mark.parametrize("prefix", ["/hook", "/mixin", "/owned"])
@pytest.mark.parametrize(("who", "row", "body", "status"), CASES)
async def test_the_nss_precedence_holds_for_both_customisations(
    client: ASGIClient,
    prefix: str,
    who: dict[str, str],
    row: UUID,
    body: dict[str, Any],
    status: int,
) -> None:
    reply = await client.patch(f"{prefix}/{row}", json=body, headers=who)
    assert reply.status == status


@pytest.mark.parametrize(("who", "row", "body", "status"), CASES)
async def test_the_nss_precedence_holds_on_kiso(
    kiso_port: int,
    who: dict[str, str],
    row: UUID,
    body: dict[str, Any],
    status: int,
) -> None:
    raw = json.dumps(body).encode()
    extra = "".join(f"{k}: {v}\r\n" for k, v in who.items())
    extra += f"content-type: application/json\r\ncontent-length: {len(raw)}\r\n"
    got = await fetch(kiso_port, "PATCH", f"/hook/{row}", extra=extra, body=raw)
    assert got.status == status


async def test_update_method_and_item_name_keep_an_existing_wire_contract() -> None:
    plain = crud(
        Archive,
        path="/put",
        read=ArchiveOut,
        update=ArchivePatch,
        access=access,
        item_name="archive_id",
        update_method="PUT",
    )
    app = Hinoki(include=[plain])
    assert find_action(app, "PUT:/put/{archive_id}") is not None
    assert find_action(app, "PATCH:/put/{archive_id}") is None
    with pytest.raises(RegistrationError, match="update_method"):
        crud(Archive, path="/bad", read=ArchiveOut, update_method="POST")  # type: ignore[arg-type]


@pytest.mark.parametrize("prefix", ["/hook", "/mixin", "/owned"])
async def test_the_domain_rule_seals_the_password_and_scopes_the_write(
    client: ASGIClient, prefix: str
) -> None:
    reply = await client.patch(
        f"{prefix}/{ALICE_ROW}", json={"password": "secret"}, headers=ALICE
    )
    assert reply.status == 200
    assert (await Archive.aget(id=ALICE_ROW)).password == seal("secret")
    assert (await Archive.aget(id=BOB_ROW)).password == "y"


async def test_input_errors_and_a_validation_mapping_are_refused_together() -> None:
    with pytest.raises(RegistrationError, match="both answer invalid input"):
        crud(
            Archive,
            path="/both",
            read=ArchiveOut,
            update=ArchivePatch,
            errors=CrudErrors(validation=BadPayload),
            input_errors=deferred,
        )
    with pytest.raises(RegistrationError, match="needs a generated update"):
        crud(
            Archive,
            path="/none",
            read=ArchiveOut,
            create=ArchivePatch,
            input_errors=deferred,
        )


def detail_of(app: Hinoki, selector: str) -> dict[str, Any]:
    route = find_action(app, selector)
    assert route is not None
    return describe_action_detail(app, route)


def test_doctor_names_the_class_that_supplied_each_phase() -> None:
    app = Hinoki(include=[HookArchives, MixinArchives, OwnedArchives])
    mixin = detail_of(app, "PATCH:/mixin/{item_id}")["crud"]["providers"]
    assert mixin["query"]["get_queryset"].endswith(".OwnedByCaller")
    assert mixin["hooks"]["change"].endswith(".MixinArchives")
    assert mixin["hooks"]["store"] == "default"
    assert mixin["declared_by"].endswith(".MixinArchives")
    hook = detail_of(app, "PATCH:/hook/{item_id}")["crud"]
    assert hook["providers"]["query"]["get_queryset"] == "default"
    assert hook["providers"]["query"]["row_scope"]["column"] == "user_id"
    text = render_action_text(detail_of(app, "PATCH:/mixin/{item_id}"))
    assert "get_queryset from tests.crudinputerrorstest.OwnedByCaller" in text
    assert "deferred_types:   min_length" in text


def test_an_ordinary_resource_reports_only_defaults() -> None:
    plain = crud(Archive, path="/plain", read=ArchiveOut)
    info = detail_of(Hinoki(include=[plain]), "GET:/plain")["crud"]["providers"]
    assert set(info["hooks"].values()) == {"default"}
    assert info["query"]["get_queryset"] == "default"


def test_two_bases_declaring_one_hook_are_a_conflict_unless_overridden() -> None:
    class ByUser(API):
        def get_queryset(self, principal: Caller[Any]) -> QuerySet[Archive]:
            return Archive.filter(user_id=principal.user.id)

    class ByName(API):
        def get_queryset(self, principal: Caller[Any]) -> QuerySet[Archive]:
            return Archive.filter(username="a")

    declaration = crud(Archive, path="/c", read=ArchiveOut, access=access)
    with pytest.raises(RegistrationError, match="hook 'get_queryset' is declared by"):

        @declaration
        class Both(ByUser, ByName):
            pass

    @crud(Archive, path="/explicit", read=ArchiveOut, access=access)
    class Explicit(ByUser, ByName):
        def get_queryset(self, principal: Caller[Any]) -> QuerySet[Archive]:
            return ByUser.get_queryset(self, principal)

    @crud(Archive, path="/chain", read=ArchiveOut, access=access)
    class Chain(ByUser):
        pass


def test_doctor_names_the_class_that_supplied_the_owner_scope() -> None:
    app = Hinoki(include=[HookArchives, OwnedArchives])
    owned = detail_of(app, "PATCH:/owned/{item_id}")["crud"]["providers"]["query"]
    assert owned["row_scope"]["column"] == "user_id"
    assert owned["row_scope_from"]["owner_column"].endswith(".UserOwned")
    assert owned["row_scope_from"]["owner_key"].endswith(".UserOwned")
    text = render_action_text(detail_of(app, "PATCH:/owned/{item_id}"))
    assert "owner_column from tests.crudinputerrorstest.UserOwned" in text
    declared = detail_of(app, "PATCH:/hook/{item_id}")["crud"]["providers"]["query"]
    assert declared["row_scope_from"] == "crud(scope=...)"


def test_the_mixin_scope_is_refused_next_to_crud_scope_or_a_rival() -> None:
    class Other(OwnedMixin):
        owner_column = "username"
        owner_key = from_user("id")

    with pytest.raises(RegistrationError, match="both set the row scope"):

        @crud(
            Archive,
            path="/twice",
            read=ArchiveOut,
            access=access,
            scope=owned_by(Archive, "user_id", key=from_user("id")),
        )
        class Twice(UserOwned):
            pass

    with pytest.raises(RegistrationError, match="owner attribute 'owner_column'"):

        @crud(Archive, path="/rivals", read=ArchiveOut, access=access)
        class Rivals(UserOwned, Other):
            pass

    @crud(Archive, path="/chosen", read=ArchiveOut, access=access)
    class Chosen(UserOwned, Other):
        owner_column = "user_id"
        owner_key = from_user("id")

    with pytest.raises(RegistrationError, match="needs owner_column"):

        @crud(Archive, path="/bare", read=ArchiveOut, access=access)
        class Bare(OwnedMixin):
            pass

    assert Chosen.owner_scope(Archive) is not None
