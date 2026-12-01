"""Native memory and shared database cache behavior."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from hinoki import Hinoki, Schema, http
from hinoki.cache import (
    Cache,
    CacheDecodeError,
    CacheModule,
    CacheUnavailable,
    CacheValueTooLarge,
    DatabaseCache,
    InvalidCacheKey,
    MemoryCache,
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
    await cache.set_schema("summary", Summary(total=7), ttl=30)
    assert await cache.get_schema("summary", Summary) == Summary(total=7)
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

    assert await cache.get_or_set("lazy", make_value, ttl=30) == {"count": 1}
    assert await cache.get_or_set("lazy", make_value, ttl=30) == {"count": 1}
    await cache.aset("short", "expires", ttl=0.001)
    await asyncio.sleep(0.01)
    assert await cache.aget("short") is None


async def test_schema_version_mismatch_is_a_cache_miss() -> None:
    class Old(Schema):
        title: str

    class New(Schema):
        total: int

    cache = MemoryCache(max_entries=4, max_bytes=1024)
    await cache.set_schema("record", Old(title="old"), ttl=30)
    assert await cache.get_schema("record", New) is None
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
        await database.execute(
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
        await database.execute(
            "CREATE TABLE hinoki_cache (cache_key varchar(256) PRIMARY KEY, "
            "value_hex text NOT NULL, expires_at varchar(64) NOT NULL)"
        )
        await database.execute(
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
        await database.execute(
            "CREATE TABLE hinoki_cache (cache_key varchar(256) PRIMARY KEY, "
            "value_hex text NOT NULL, expires_at text NOT NULL)"
        )
        cache = DatabaseCache(database)
        await database.execute(
            "INSERT INTO hinoki_cache VALUES (?, ?, ?)",
            "race",
            b"stale".hex(),
            "2000-01-01T00:00:00+00:00",
        )
        original_fetch_one = database.fetch_one

        async def read_then_refresh(sql: str, *params: Param) -> Row | None:
            row = await original_fetch_one(sql, *params)
            if sql.startswith("SELECT value_hex"):
                await cache.aset_bytes("race", b"fresh", ttl=30)
            return row

        monkeypatch.setattr(database, "fetch_one", read_then_refresh)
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
    await cache.set_schema("order", order, ttl=30)
    assert await cache.aget("order") == {
        "lines": [{"quantity": 2}],
        "first": {"quantity": 3},
    }
    assert await cache.get_schema("order", Order) == order


async def test_schemas_with_secrets_are_not_cached() -> None:
    cache = MemoryCache(max_entries=4, max_bytes=4096)
    login = Login(user="ada", password=Secret("hunter2"))
    with pytest.raises(ValueError, match=r"Login\.password is a Secret"):
        await cache.set_schema("login", login, ttl=30)
    with pytest.raises(ValueError, match=r"Login\.password is a Secret"):
        await cache.set_schema("wrapped", Wrapped(), ttl=30)
    assert await cache.aget("login") is None
    assert await cache.aget("wrapped") is None


async def test_a_namespace_follows_its_database_cache_binding(
    tmp_path: object,
) -> None:
    database = await Database.connect(f"sqlite://{tmp_path}/cache-view.sqlite3")
    try:
        await database.execute(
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
        with pytest.raises(CacheUnavailable):
            await users.aget("value")
    finally:
        database.close()
