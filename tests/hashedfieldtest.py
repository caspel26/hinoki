"""``field(hash_of=...)`` lookup columns and ``areencrypt``."""

import base64
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, ClassVar
from uuid import UUID

import pytest

from hinoki import Access, Hinoki, Public, crud, http
from hinoki.admin import Admin, ModelAdmin
from hinoki.admin.formpages import form_fields
from hinoki.crypto import KeyRing, KeyRingError, hmac_sign
from hinoki.db import Database, DatabaseModule, UniqueViolation, unique
from hinoki.errors import (
    FieldError,
    ModelError,
    RegistrationError,
)
from hinoki.fields import UNSET, Field, Secret, Unset
from hinoki.orm import Model, SoftDeleteModel, TimestampedModel, field, use_database
from hinoki.orm import reencrypt as reencrypt_module
from hinoki.orm.migrations import column_state
from hinoki.resources import RowScope
from hinoki.schema import Schema
from hinoki.settings import DatabaseSettings
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET, Open

TABLE = "hash_account"


def key(kid: str, byte: int) -> Secret:
    material = base64.urlsafe_b64encode(bytes([byte]) * 32).decode().rstrip("=")
    return Secret(f"{kid}:{material}")


DATA_1 = KeyRing.parse(key("d1", 1))
DATA_2 = KeyRing.parse((key("d2", 2), key("d1", 1)))
HASH_1 = KeyRing.parse(key("h1", 3))
HASH_2 = KeyRing.parse((key("h2", 4), key("h1", 3)))


class Account(TimestampedModel, SoftDeleteModel, table=TABLE):
    id: int = field(primary_key=True)
    name: str
    email: str = field(encrypted=True, constraints=Field(strip=True, lower=True))
    nick: str | None = field(encrypted=True, default=None)
    email_hash: str | None = field(hash_of="email", unique=True)
    nick_hash: str | None = field(hash_of="nick", index=True, context="nick")


URLS = {
    "sqlite": "",
    "postgres": os.environ.get("HINOKI_TEST_DATABASE_URL", ""),
    "mysql": os.environ.get("HINOKI_TEST_MYSQL_URL", ""),
    "mariadb": os.environ.get("HINOKI_TEST_MARIADB_URL", ""),
}


@pytest.fixture(params=list(URLS))
async def db(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Database]:
    dialect = request.param
    url = URLS[dialect] or (
        f"sqlite://{tmp_path}/hash.db" if dialect == "sqlite" else ""
    )
    if not url:
        pytest.skip("missing database URL")
    database = await Database.connect(url, keyring=DATA_1, hash_keyring=HASH_1)
    mysql = dialect in ("mysql", "mariadb")
    text = "LONGTEXT" if mysql else "TEXT"
    stamp = {"postgres": "TIMESTAMPTZ", "sqlite": "TEXT"}.get(dialect, "DATETIME(6)")
    try:
        await database.aexecute(f"DROP TABLE IF EXISTS {TABLE}")
        await database.aexecute(
            f"CREATE TABLE {TABLE} (id BIGINT PRIMARY KEY, name TEXT NOT NULL, "
            f"email {text} NOT NULL, nick {text}, "
            "email_hash VARCHAR(64) UNIQUE, nick_hash VARCHAR(64), "
            f"created_at {stamp} NOT NULL, updated_at {stamp} NOT NULL, "
            f"deleted_at {stamp})"
        )
        with use_database(database):
            yield database
        await database.aexecute(f"DROP TABLE {TABLE}")
    finally:
        database.close()


async def raw(database: Database, pk: int = 1) -> dict[str, Any]:
    rows = await database.afetch("SELECT * FROM hash_account")
    (row,) = [found for found in rows if found["id"] == pk]
    return row


def expected(value: str, ring: KeyRing = HASH_1, context: str = "") -> str:
    return ring.keyed_hashes(value, context or f"{TABLE}.email_hash")[0]


async def find(value: str) -> list[int]:
    hashes = Account.hashes("email_hash", value)
    return [row.id for row in await Account.filter(email_hash__in=hashes)]


def test_keyed_hashes_are_one_hmac_per_key_bound_to_the_context() -> None:
    first, second = HASH_2.keyed_hashes("v", "t.c")

    assert first == hmac_sign(bytes([4]) * 32, "3:t.cv")
    assert second == hmac_sign(bytes([3]) * 32, "3:t.cv")
    assert HASH_1.keyed_hashes("cv", "t.") != HASH_1.keyed_hashes("v", "t.c")


async def test_insert_hashes_the_normalized_source(db: Database) -> None:
    row = await Account.acreate(id=1, name="a", email=" Ann@Example.test ")

    assert row.email_hash == expected("ann@example.test")
    assert row.nick_hash is None
    assert (await raw(db))["email_hash"] == row.email_hash
    assert await find("ANN@example.test  ") == [1]
    assert await find("bob@example.test") == []


async def test_a_supplied_hash_is_replaced_on_insert(db: Database) -> None:
    await Account.acreate(id=1, name="a", email="a@x.test", email_hash="forged")
    await Account.abulk_create(
        [{"id": 2, "name": "b", "email": "b@x.test", "nick_hash": "forged"}]
    )

    assert (await raw(db, 1))["email_hash"] == expected("a@x.test")
    assert (await raw(db, 2))["nick_hash"] is None


async def test_updates_of_the_source_move_the_hash(db: Database) -> None:
    row = await Account.acreate(id=1, name="a", email="a@x.test", nick="ace")
    assert row.nick_hash == expected("ace", context="nick")

    row.email = "saved@x.test"
    await row.asave()
    assert row.email_hash == expected("saved@x.test")

    row.email = "bulk@x.test"
    await Account.abulk_update([row])
    assert (await raw(db))["email_hash"] == expected("bulk@x.test")

    await Account.filter(id=1).aupdate({"email": "query@x.test", "nick": None})
    stored = await raw(db)
    assert stored["email_hash"] == expected("query@x.test")
    assert stored["nick_hash"] is None

    await Account.aupdate_where({"id": 1}, {"email": "where@x.test"})
    assert (await raw(db))["email_hash"] == expected("where@x.test")


async def test_a_hash_cannot_be_written_alone(db: Database) -> None:
    row = await Account.acreate(id=1, name="a", email="a@x.test")

    with pytest.raises(FieldError, match="write that instead"):
        await Account.filter(id=1).aupdate({"email_hash": "forged"})
    row.email_hash = "forged"
    with pytest.raises(FieldError, match="write that instead"):
        await row.asave()
    assert (await raw(db))["email_hash"] == expected("a@x.test")


async def test_upsert_keeps_the_hash_with_its_source(db: Database) -> None:
    await Account.acreate(id=1, name="a", email="a@x.test")

    await Account.aupsert(
        id=1,
        name="a",
        email="one@x.test",
        conflict_target="id",
        update_fields=["email"],
    )
    assert (await raw(db))["email_hash"] == expected("one@x.test")

    await Account.aupsert(id=1, name="a", email="two@x.test", conflict_target="id")
    assert (await raw(db))["email_hash"] == expected("two@x.test")

    await Account.abulk_upsert(
        [{"id": 1, "name": "a", "email": "three@x.test"}],
        conflict_target="id",
        update_fields=["email"],
    )
    assert (await raw(db))["email_hash"] == expected("three@x.test")

    with pytest.raises(FieldError, match="update that instead"):
        await Account.aupsert(
            id=1,
            name="a",
            email="four@x.test",
            conflict_target="id",
            update_fields=["email_hash"],
        )


async def test_a_unique_hash_refuses_a_second_row(db: Database) -> None:
    await Account.acreate(id=1, name="a", email="a@x.test")

    with pytest.raises(UniqueViolation):
        await Account.acreate(id=2, name="b", email="A@x.test")


async def test_lookup_finds_rows_under_an_older_hash_key(db: Database) -> None:
    await Account.acreate(id=1, name="a", email="a@x.test")
    db.hash_keyring = HASH_2
    await Account.acreate(id=2, name="b", email="b@x.test")

    assert await find("a@x.test") == [1]
    assert await find("b@x.test") == [2]
    assert len(Account.hashes("email_hash", "a@x.test")) == 2


async def test_without_hash_keys_nothing_is_written_or_looked_up(
    db: Database,
) -> None:
    db.hash_keyring = None

    with pytest.raises(RuntimeError, match="hash_keys"):
        await Account.acreate(id=1, name="a", email="a@x.test")
    with pytest.raises(RuntimeError, match="hash_keys"):
        Account.hashes("email_hash", "a@x.test")
    assert await db.afetch("SELECT id FROM hash_account") == []


async def test_lookups_take_hash_columns_and_text(db: Database) -> None:
    with pytest.raises(FieldError, match="not a hash_of column"):
        Account.hashes("name", "a")
    with pytest.raises(FieldError, match="text only"):
        Account.hashes("email_hash", 3)  # type: ignore[arg-type]


async def test_reencrypt_moves_old_keys_and_backfills_hashes(db: Database) -> None:
    for pk in (1, 2, 3):
        await Account.acreate(id=pk, name="a", email=f"{pk}@x.test", nick="ace")
    await Account.filter(id=2).adelete()
    await db.aexecute("UPDATE hash_account SET email_hash = NULL WHERE id = 3")
    before = [await raw(db, pk) for pk in (1, 2, 3)]
    assert await Account.areencrypt() == 1  # the missing hash
    db.keyring, db.hash_keyring = DATA_2, HASH_2

    assert await Account.areencrypt(batch_size=2) == 3
    assert await Account.areencrypt() == 0

    for old in before:
        row = await raw(db, old["id"])
        assert row["email"].startswith("v1.d2.")
        assert row["nick"].startswith("v1.d2.")
        assert row["email_hash"] == expected(f"{old['id']}@x.test", HASH_2)
        assert row["nick_hash"] == expected("ace", HASH_2, "nick")
        for untouched in ("name", "created_at", "updated_at", "deleted_at"):
            assert row[untouched] == old[untouched]
    loaded = await Account.aget(id=1)
    assert (loaded.email, loaded.nick) == ("1@x.test", "ace")


async def test_reencrypt_does_not_replace_a_concurrent_write(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await Account.acreate(id=1, name="a", email="old@x.test")
    db.keyring = DATA_2
    move = reencrypt_module._move

    async def write_first(database: Database, model: type[Model], value: Any) -> int:
        await Account.filter(id=1).aupdate({"email": "new@x.test", "nick": "n"})
        return await move(database, model, value)

    monkeypatch.setattr(reencrypt_module, "_move", write_first)

    assert await Account.areencrypt() == 0
    assert (await Account.aget(id=1)).email == "new@x.test"


async def test_reencrypt_names_the_row_and_never_the_value(db: Database) -> None:
    await Account.acreate(id=1, name="a", email="a@x.test")
    await db.aexecute("UPDATE hash_account SET email = 'plain@x.test'")

    with pytest.raises(KeyRingError, match=r"Account\.email.*row 1") as caught:
        await Account.areencrypt()
    assert "plain@x.test" not in str(caught.value)
    assert (await raw(db))["email"] == "plain@x.test"


async def test_reencrypt_refuses_what_it_cannot_do(db: Database) -> None:
    class Plain(Model, table="hash_plain"):
        id: int = field(primary_key=True)

    with pytest.raises(ModelError, match="no encrypted columns"):
        await Plain.areencrypt()
    with pytest.raises(ValueError, match="batch_size"):
        await Account.areencrypt(batch_size=0)


async def test_the_sync_form_refuses_the_event_loop(db: Database) -> None:
    await Account.acreate(id=1, name="a", email="a@x.test")
    db.keyring = DATA_2

    with pytest.raises(RuntimeError):
        Account.reencrypt()


class Token(Model, table="hash_token"):
    id: UUID = field(primary_key=True)
    value: str = field(encrypted=True)


async def test_reencrypt_pages_by_a_uuid_key(db: Database) -> None:
    uuid = {"postgres": "UUID", "sqlite": "TEXT"}.get(db.dialect, "BINARY(16)")
    await db.aexecute("DROP TABLE IF EXISTS hash_token")
    await db.aexecute(
        f"CREATE TABLE hash_token (id {uuid} PRIMARY KEY, value TEXT NOT NULL)"
    )
    for number in range(5):
        await Token.acreate(id=UUID(int=number + 1), value=str(number))
    db.keyring = DATA_2

    async with db.atomic():
        assert await Token.areencrypt(batch_size=2) == 5

    assert sorted([row.value for row in await Token.all()]) == list("01234")
    await db.aexecute("DROP TABLE hash_token")


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"primary_key": True}, "cannot be a primary key"),
        ({"encrypted": True}, "cannot be a primary key, encrypted"),
        ({"max_length": 64}, "cannot be a primary key"),
        ({"long_text": True}, "cannot be a primary key"),
        ({"default": "x"}, "cannot be a primary key"),
        ({"default_factory": str}, "cannot be a primary key"),
    ],
)
def test_field_refuses_what_a_hash_column_cannot_be(
    options: dict[str, Any], message: str
) -> None:
    with pytest.raises(RegistrationError, match=message):
        field(hash_of="email", **options)


def test_field_needs_a_source_name() -> None:
    with pytest.raises(RegistrationError, match="names an encrypted column"):
        field(hash_of="")


@pytest.mark.parametrize("hint", [str, int | None])
def test_a_hash_column_is_optional_text(hint: Any) -> None:
    namespace = {
        "__annotations__": {"id": int, "secret": str, "secret_hash": hint},
        "id": field(primary_key=True),
        "secret": field(encrypted=True),
        "secret_hash": field(hash_of="secret"),
    }
    with pytest.raises(RegistrationError, match=r"str \| None"):
        type("Bad", (Model,), namespace, table="hash_bad")


@pytest.mark.parametrize("source", ["name", "absent", "secret_hash"])
def test_a_hash_follows_an_encrypted_column(source: str) -> None:
    with pytest.raises(RegistrationError, match="must name an encrypted"):

        class Bad(Model, table="hash_bad"):
            id: int = field(primary_key=True)
            name: str
            secret: str = field(encrypted=True)
            secret_hash: str | None = field(hash_of=source)


def test_class_header_unique_accepts_a_hash_column() -> None:
    @unique("email_hash", "id")
    class Kept(Model, table="hash_kept"):
        id: int = field(primary_key=True)
        email: str = field(encrypted=True)
        email_hash: str | None = field(hash_of="email")

    assert Kept.__unique__


def test_migrations_give_a_hash_column_a_bounded_width() -> None:
    meta = Account.__dataclass_fields__["email_hash"].metadata
    ((_, found),) = meta.items()

    state = column_state(Account, "email_hash", str | None, found)

    assert state["type"] == "varchar(64)"


def test_admin_shows_a_hash_readonly_and_does_not_search_it() -> None:
    class AccountAdmin(ModelAdmin[Account]):
        pass

    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    site.register(Account, AccountAdmin, slug="accounts")

    entry = site.models["accounts"]
    assert {"email_hash", "nick_hash"} <= set(entry.readonly)
    assert entry.search == ("name",)


def test_a_write_schema_cannot_accept_a_hash() -> None:
    class AccountIn(Schema):
        name: str
        email: str
        email_hash: str | None = None

    class AccountOut(Schema):
        id: int

    accounts = crud(
        Account,
        path="/accounts",
        read=AccountOut,
        create=AccountIn,
        access=Public("hash field tests"),
        public_writes=True,
    )

    with pytest.raises(RegistrationError, match="server assigns"):
        Hinoki(include=[accounts])


def test_settings_give_the_module_its_hash_keys() -> None:
    group = DatabaseSettings(url=Secret("sqlite://x.db"), hash_keys=key("h1", 3))
    group.validate()

    class Settings:
        database = group

    module = DatabaseModule.from_settings(Settings())

    assert module.hash_keyring is not None and module.hash_keyring.active == "h1"
    assert module.keyring is None
    with pytest.raises(ValueError, match="key"):
        DatabaseSettings(url=group.url, hash_keys=Secret("bad")).validate()


async def test_insert_without_reading_back_keeps_the_written_hash(
    db: Database,
) -> None:
    row = await Account.acreate(
        id=1, name="a", email="a@x.test", email_hash="forged", returning=False
    )

    assert row.email_hash == expected("a@x.test")
    assert (await raw(db))["email_hash"] == row.email_hash


async def test_backfill_hashes_as_a_lookup_would(db: Database) -> None:
    await Account.acreate(id=1, name="a", email="a@x.test")
    sealed = DATA_1.seal("Ann@X.test", f"{TABLE}.email")
    await db.aexecute(f"UPDATE hash_account SET email = '{sealed}'")  # noqa: S608

    assert await Account.areencrypt() == 1
    assert await find("Ann@X.test") == [1]


async def test_reencrypt_names_the_row_that_repeats_a_unique_hash(
    db: Database,
) -> None:
    await Account.acreate(id=1, name="a", email="a@x.test")
    db.hash_keyring = HASH_2
    await Account.acreate(id=2, name="b", email="a@x.test")

    with pytest.raises(ModelError, match="row 1 has the same value") as caught:
        await Account.areencrypt()
    assert "a@x.test" not in str(caught.value)

    await Account.filter(id=2).ahard_delete()
    assert await Account.areencrypt() == 1


def test_a_lookup_refuses_text_it_cannot_encode() -> None:
    with pytest.raises(FieldError, match="text only"):
        Account.hashes("email_hash", "\ud800")


async def test_generated_crud_patches_a_hashed_source(tmp_path: Path) -> None:
    class Change(Schema):
        email: str | Unset = UNSET
        name: str | Unset = UNSET

    class Out(Schema):
        id: int
        email: str

    accounts = crud(
        Account,
        path="/accounts",
        read=Out,
        update=Change,
        access=Public("hash field tests"),
        public_writes=True,
    )
    url = f"sqlite://{tmp_path}/crud.db"
    database = await Database.connect(url, keyring=DATA_1, hash_keyring=HASH_1)
    app = Hinoki(
        include=[accounts],
        modules=[DatabaseModule(url, keyring=DATA_1, hash_keyring=HASH_1)],
    )
    try:
        await database.aexecute(
            "CREATE TABLE hash_account (id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
            "email TEXT NOT NULL, nick TEXT, email_hash TEXT, nick_hash TEXT, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT)"
        )
        with use_database(database):
            await Account.acreate(id=1, name="a", email="a@x.test")
        async with ASGIClient(app) as client:
            answer = await client.patch("/accounts/1", json={"email": "new@x.test"})
        assert answer.status == 200, answer.body
        assert (await raw(database))["email_hash"] == expected("new@x.test")
    finally:
        database.close()


def forged_value(_principal: Any) -> str:
    return "x"


@pytest.mark.parametrize("option", ["assign", "owner", "row_scope"])
def test_crud_cannot_set_or_scope_by_a_hash(option: str) -> None:
    class Out(Schema):
        id: int

    value: Any = {
        "assign": {"email_hash": forged_value},
        "owner": "email_hash",
        "row_scope": None,
    }[option]
    if option == "row_scope":
        with pytest.raises(RegistrationError, match="hash column"):
            RowScope.by_caller(Account, "email_hash")
        return
    accounts = crud(
        Account,
        path="/accounts",
        read=Out,
        access=Access(auth=Open(), permissions=[]),
        **{option: value},
    )

    with pytest.raises(RegistrationError, match="hash"):
        Hinoki(include=[accounts])


def test_the_admin_cannot_assign_a_hash() -> None:
    class AccountAdmin(ModelAdmin[Account]):
        assign: ClassVar[dict[str, Any]] = {"email_hash": forged_value}

    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    with pytest.raises(RegistrationError, match="hash columns"):
        site.register(Account, AccountAdmin, slug="accounts")


@pytest.mark.parametrize(
    "method",
    [
        "load_hashes",
        "read_encrypted_columns",
        "read_hashed_columns",
        "refuse_encrypted_options",
    ],
)
def test_a_model_cannot_replace_what_seals_its_columns(method: str) -> None:
    namespace = {
        "__annotations__": {"id": int},
        "id": field(primary_key=True),
        method: forged_value,
    }

    with pytest.raises(RegistrationError, match=method):
        type("Bad", (Model,), namespace, table="hash_bad")


async def test_the_sync_form_moves_rows_from_a_sync_handler(tmp_path: Path) -> None:
    @http.post("/rotate", access=Public("hash field tests"))
    def rotate() -> dict[str, int]:
        return {"moved": Account.reencrypt()}

    url = f"sqlite://{tmp_path}/sync.db"
    database = await Database.connect(url, keyring=DATA_1, hash_keyring=HASH_1)
    app = Hinoki(
        include=[rotate],
        modules=[DatabaseModule(url, keyring=DATA_2, hash_keyring=HASH_2)],
    )
    try:
        await database.aexecute(
            "CREATE TABLE hash_account (id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
            "email TEXT NOT NULL, nick TEXT, email_hash TEXT, nick_hash TEXT, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT)"
        )
        with use_database(database):
            await Account.acreate(id=1, name="a", email="a@x.test")
        async with ASGIClient(app) as client:
            answer = await client.post("/rotate")
        assert answer.status == 200, answer.body
        assert (await raw(database))["email_hash"] == expected("a@x.test", HASH_2)
    finally:
        database.close()


def test_an_inline_shows_a_hash_read_only() -> None:
    class AccountAdmin(ModelAdmin[Account]):
        pass

    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    site.register(Account, AccountAdmin, slug="accounts")

    for creating in (True, False):
        found = {
            f.name: f for f in form_fields(site.models["accounts"], creating=creating)
        }
        assert found["email_hash"].shown_only and found["nick_hash"].shown_only
