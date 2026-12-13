"""Native memory and shared database cache behavior."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from hinoki import Hinoki, Schema, http
from hinoki.cache import (
    MAX_DATABASE_VALUE_BYTES,
    MAX_MYSQL_VALUE_BYTES,
    Cache,
    CacheCommandError,
    CacheDecodeError,
    CacheError,
    CacheModule,
    CacheUnavailable,
    CacheValueTooLarge,
    DatabaseCache,
    InvalidCacheKey,
    MemoryCache,
    current_cache,
)
from hinoki.db import Database
from hinoki.runtime.servercore import native_handler_eligible
from hinoki.schema import Secret, computed_field
from hinoki.testing import ASGIClient

if TYPE_CHECKING:
    from hinoki.core import Param, Row


class Summary(Schema):
    total: int


@http.get("/cache/async")
async def async_cached(cache: Cache) -> dict[str, object]:
    value = await cache.aget("value")
    return {"value": value}


@http.get("/cache/sync")
def sync_cached(cache: Cache) -> dict[str, object]:
    return {"value": cache.get("value")}


async def test_memory_cache_typed_bytes_schema_and_namespaces() -> None:
    cache = MemoryCache(max_entries=4, max_bytes=1024)
    await cache.aset("value", {"count": 3}, ttl=timedelta(seconds=30))
    assert await cache.aget("value") == {"count": 3}
    namespaced = cache.namespace("users")
    await namespaced.aset("value", "separate", ttl=30)
    assert await namespaced.aget("value") == "separate"
    assert await cache.aget("value") == {"count": 3}
    await cache.aset_schema("summary", Summary(total=7), ttl=30)
    assert await cache.aget_schema("summary", Summary) == Summary(total=7)
    await cache.aset_bytes("raw", b"", ttl=30)
    assert await cache.aget_bytes("raw") == b""
    assert await cache.adelete("raw")
    assert not await cache.adelete("raw")


async def test_cache_validates_limits_ttl_keys_and_decode() -> None:
    cache = MemoryCache(max_entries=2, max_bytes=16, max_value_bytes=8)
    with pytest.raises(CacheValueTooLarge):
        await cache.aset_bytes("large", b"123456789", ttl=2)
    with pytest.raises(InvalidCacheKey):
        await cache.aset("", "x", ttl=2)
    with pytest.raises(ValueError, match="ttl"):
        await cache.aset("bad-ttl", "x", ttl=float("nan"))
    with pytest.raises(TypeError, match="None is reserved"):
        await cache.aset("none", None, ttl=2)
    await cache.aset_bytes("corrupt", b"not-json", ttl=2)
    with pytest.raises(CacheDecodeError):
        await cache.aget("corrupt")


async def test_memory_cache_ttl_and_get_or_set() -> None:
    cache = MemoryCache(max_entries=2, max_bytes=64)
    calls = 0

    async def make_value() -> dict[str, int]:
        nonlocal calls
        calls += 1
        return {"count": calls}

    assert await cache.aget_or_set("lazy", make_value, ttl=30) == {"count": 1}
    assert await cache.aget_or_set("lazy", make_value, ttl=30) == {"count": 1}
    await cache.aset("short", "expires", ttl=0.001)
    await asyncio.sleep(0.01)
    assert await cache.aget("short") is None


async def test_schema_version_mismatch_is_a_cache_miss() -> None:
    class Old(Schema):
        title: str

    class New(Schema):
        total: int

    cache = MemoryCache(max_entries=4, max_bytes=1024)
    await cache.aset_schema("record", Old(title="old"), ttl=30)
    assert await cache.aget_schema("record", New) is None
    assert await cache.aget("record") is None


async def test_memory_cache_injected_into_async_and_sync_handlers() -> None:
    cache = MemoryCache(max_entries=4, max_bytes=1024)
    await cache.aset("value", "hit", ttl=30)
    app = Hinoki(include=[async_cached, sync_cached], modules=[CacheModule(cache)])
    async with ASGIClient(app) as client:
        assert (await client.get("/cache/async")).body == {"value": "hit"}
        assert (await client.get("/cache/sync")).body == {"value": "hit"}
    assert native_handler_eligible(app.bindings[0])


async def test_database_cache_is_shared_and_expires(tmp_path: object) -> None:
    database = await Database.connect(f"sqlite://{tmp_path}/cache.sqlite3")
    try:
        await database.aexecute(
            "CREATE TABLE hinoki_cache (cache_key varchar(256) PRIMARY KEY, "
            "value_hex text NOT NULL, expires_at text NOT NULL)"
        )
        cache = DatabaseCache(database)
        await cache.aset("value", {"shared": True}, ttl=20)
        peer = DatabaseCache(database)
        assert await peer.aget("value") == {"shared": True}
        assert await cache.adelete("value")
        assert await peer.aget("value") is None
        await cache.aset("expired", "old", ttl=0.001)
        await asyncio.sleep(0.01)
        assert await cache.aget("expired") is None
        assert await cache.purge_expired() == 0
    finally:
        database.close()


async def test_database_cache_rejects_corrupt_expiry(tmp_path: object) -> None:
    database = await Database.connect(f"sqlite://{tmp_path}/cache-corrupt.sqlite3")
    try:
        await database.aexecute(
            "CREATE TABLE hinoki_cache (cache_key varchar(256) PRIMARY KEY, "
            "value_hex text NOT NULL, expires_at varchar(64) NOT NULL)"
        )
        await database.aexecute(
            "INSERT INTO hinoki_cache VALUES (?, ?, ?)", "broken", b"ok".hex(), "bad"
        )
        with pytest.raises(CacheDecodeError, match="expiry"):
            await DatabaseCache(database).aget_bytes("broken")
    finally:
        database.close()


async def test_expired_read_does_not_delete_concurrent_refresh(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = await Database.connect(f"sqlite://{tmp_path}/cache-race.sqlite3")
    try:
        await database.aexecute(
            "CREATE TABLE hinoki_cache (cache_key varchar(256) PRIMARY KEY, "
            "value_hex text NOT NULL, expires_at text NOT NULL)"
        )
        cache = DatabaseCache(database)
        await database.aexecute(
            "INSERT INTO hinoki_cache VALUES (?, ?, ?)",
            "race",
            b"stale".hex(),
            "2000-01-01T00:00:00+00:00",
        )
        original_fetch_one = database.afetch_one

        async def read_then_refresh(sql: str, *params: Param) -> Row | None:
            row = await original_fetch_one(sql, *params)
            if sql.startswith("SELECT value_hex"):
                await cache.aset_bytes("race", b"fresh", ttl=30)
            return row

        monkeypatch.setattr(database, "afetch_one", read_then_refresh)
        assert await cache.aget_bytes("race") is None
        monkeypatch.undo()
        assert await cache.aget_bytes("race") == b"fresh"
    finally:
        database.close()


class Line(Schema):
    quantity: int

    @computed_field
    def doubled(self) -> int:
        return self.quantity * 2


class Order(Schema):
    lines: list[Line]
    first: Line

    @computed_field
    def count(self) -> int:
        return len(self.lines)


class Login(Schema):
    user: str
    password: Secret


class Wrapped(Schema):
    login: Login | None = None


async def test_cached_schemas_round_trip_without_computed_values() -> None:
    cache = MemoryCache(max_entries=4, max_bytes=4096)
    order = Order(lines=[Line(quantity=2)], first=Line(quantity=3))
    await cache.aset_schema("order", order, ttl=30)
    assert await cache.aget("order") == {
        "lines": [{"quantity": 2}],
        "first": {"quantity": 3},
    }
    assert await cache.aget_schema("order", Order) == order


async def test_schemas_with_secrets_are_not_cached() -> None:
    cache = MemoryCache(max_entries=4, max_bytes=4096)
    login = Login(user="ada", password=Secret("hunter2"))
    with pytest.raises(ValueError, match=r"Login\.password is a Secret"):
        await cache.aset_schema("login", login, ttl=30)
    with pytest.raises(ValueError, match=r"Login\.password is a Secret"):
        await cache.aset_schema("wrapped", Wrapped(), ttl=30)
    assert await cache.aget("login") is None
    assert await cache.aget("wrapped") is None


async def test_a_namespace_follows_its_database_cache_binding(
    tmp_path: object,
) -> None:
    database = await Database.connect(f"sqlite://{tmp_path}/cache-view.sqlite3")
    try:
        await database.aexecute(
            "CREATE TABLE hinoki_cache (cache_key varchar(256) PRIMARY KEY, "
            "value_hex text NOT NULL, expires_at text NOT NULL)"
        )
        cache = DatabaseCache()
        users = cache.namespace("users")
        cache.bind(database)
        await users.aset("value", "scoped", ttl=30)
        assert await cache.aget("users:value") == "scoped"
        assert await users.namespace("admins").adelete("value") is False
        assert await users.purge_expired() == 0  # type: ignore[attr-defined]
        cache.unbind()
        with pytest.raises(CacheUnavailable) as exc_info:
            await users.aget("value")
        assert exc_info.value.cause == "unconfigured"
    finally:
        database.close()


def test_typed_cache_error_causes_and_command_kind_validation() -> None:
    with pytest.raises(CacheUnavailable) as exc_info:
        current_cache()
    assert exc_info.value.cause == "unconfigured"
    assert exc_info.value.details is None

    err = CacheCommandError(kind="WRONGTYPE")
    assert err.status == 500
    assert err.code == "cache_command_error"
    assert err.kind == "WRONGTYPE"
    assert err.details is None
    assert isinstance(err, CacheError)
    assert not isinstance(err, CacheUnavailable)

    for bad in ("lowercase", "1BAD", "", "A" * 33, "BAD-KIND"):
        assert CacheCommandError(kind=bad).kind == "ERR"


async def test_database_cache_unavailable_causes(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = await Database.connect(f"sqlite://{tmp_path}/cache-causes.sqlite3")
    try:
        cache = DatabaseCache(database)
        with pytest.raises(CacheUnavailable) as exc_backend:
            await cache.aget_bytes("missing-table")
        assert exc_backend.value.cause == "backend"

        await database.aexecute(
            "CREATE TABLE hinoki_cache (cache_key varchar(256) PRIMARY KEY, "
            "value_hex text NOT NULL, expires_at varchar(64) NOT NULL)"
        )
        await cache.aset_bytes("k", b"v", ttl=30)

        async def zero_delete(sql: str, *params: Param) -> int:
            return 0

        monkeypatch.setattr(database, "aexecute", zero_delete)
        with pytest.raises(CacheUnavailable) as exc_cont:
            await cache.apop_bytes("k")
        assert exc_cont.value.cause == "contention"
    finally:
        database.close()


@pytest.mark.parametrize("backend_kind", ["memory", "database"])
async def test_scoped_max_value_bytes_memory_and_database(
    backend_kind: str, tmp_path: object
) -> None:
    oversize = b"a" * (1024 * 1024 + 1)
    two_mib = b"b" * (2 * 1024 * 1024)
    limit = 2 * 1024 * 1024
    database: Database | None = None
    if backend_kind == "memory":
        cache: Cache = MemoryCache(max_entries=16, max_bytes=8 * 1024 * 1024)
        ceiling = 8 * 1024 * 1024
    else:
        database = await Database.connect(f"sqlite://{tmp_path}/cache-rr03.sqlite3")
        await database.aexecute(
            "CREATE TABLE hinoki_cache (cache_key varchar(256) PRIMARY KEY, "
            "value_hex text NOT NULL, expires_at varchar(64) NOT NULL)"
        )
        cache = DatabaseCache(database)
        ceiling = 16 * 1024 * 1024

    try:
        with pytest.raises(CacheValueTooLarge) as exc_413:
            await cache.aset_bytes("k", oversize, ttl=30)
        assert exc_413.value.status == 413

        await cache.aset_bytes("k", two_mib, ttl=30, max_value_bytes=limit)
        assert await cache.aget_bytes("k", max_value_bytes=limit) == two_mib
        with pytest.raises(CacheValueTooLarge):
            await cache.aget_bytes("k")

        big = cache.namespace("big", max_value_bytes=limit)
        await big.aset_bytes("item", two_mib, ttl=30)
        assert await big.aget_bytes("item") == two_mib
        with pytest.raises(CacheValueTooLarge):
            await cache.aset_bytes("big:other", two_mib, ttl=30)
        with pytest.raises(CacheValueTooLarge):
            await cache.aget_bytes("big:item")
        with pytest.raises(CacheValueTooLarge):
            await cache.namespace("big", max_value_bytes=512).aget_bytes("item")

        nested = big.namespace("nested")
        await nested.aset_bytes("n", two_mib, ttl=30)
        assert await nested.aget_bytes("n") == two_mib
        assert (
            await nested.aupdate_bytes(
                "n", lambda old: b"c" * limit if old == two_mib else b"bad", ttl=30
            )
            == b"c" * limit
        )

        smaller = big.namespace("small", max_value_bytes=64)
        with pytest.raises(CacheValueTooLarge):
            await smaller.aset_bytes("s", b"x" * 65, ttl=30)

        for bad in (0, -1, True, ceiling + 1):
            with pytest.raises(ValueError, match="max_value_bytes"):
                cache.namespace("bad", max_value_bytes=bad)
            with pytest.raises(ValueError, match="max_value_bytes"):
                await cache.aset_bytes("k", b"x", ttl=30, max_value_bytes=bad)
    finally:
        if database is not None:
            database.close()


@pytest.mark.parametrize("dialect", ["mysql", "mariadb"])
async def test_database_cache_mysql_mariadb_ceiling(dialect: str) -> None:
    assert MAX_MYSQL_VALUE_BYTES == 65_535 // 2

    class _FakeDb:
        def __init__(self, name: str) -> None:
            self.dialect = name

    fake = _FakeDb(dialect)
    cache = DatabaseCache(fake)  # type: ignore[arg-type]
    assert cache.max_value_bytes == MAX_MYSQL_VALUE_BYTES

    with pytest.raises(ValueError, match="max_value_bytes"):
        DatabaseCache(fake, max_value_bytes=MAX_MYSQL_VALUE_BYTES + 1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_value_bytes"):
        cache.namespace("big", max_value_bytes=MAX_MYSQL_VALUE_BYTES + 1)
    with pytest.raises(ValueError, match="max_value_bytes"):
        await cache.aset_bytes(
            "k", b"a", ttl=10, max_value_bytes=MAX_MYSQL_VALUE_BYTES + 1
        )

    unbound_explicit = DatabaseCache(max_value_bytes=MAX_MYSQL_VALUE_BYTES + 1)
    with pytest.raises(ValueError, match="max_value_bytes"):
        unbound_explicit.bind(fake)  # type: ignore[arg-type]

    unbound_default = DatabaseCache()
    ns = unbound_default.namespace("wide", max_value_bytes=MAX_MYSQL_VALUE_BYTES + 1)
    unbound_default.bind(fake)  # type: ignore[arg-type]
    assert unbound_default.max_value_bytes == MAX_MYSQL_VALUE_BYTES
    with pytest.raises(ValueError, match="max_value_bytes"):
        await ns.aset_bytes("k", b"a", ttl=10)

    pg = DatabaseCache(_FakeDb("postgres"))  # type: ignore[arg-type]
    assert pg.namespace("big", max_value_bytes=MAX_DATABASE_VALUE_BYTES) is not None
    with pytest.raises(ValueError, match="max_value_bytes"):
        pg.namespace("too_big", max_value_bytes=MAX_DATABASE_VALUE_BYTES + 1)
