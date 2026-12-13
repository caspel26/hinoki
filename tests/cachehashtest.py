"""Atomic pop, hashes, TTL reads and health probes on every cache backend."""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from hinoki.cache import (
    Cache,
    CacheDecodeError,
    CacheModule,
    DatabaseCache,
    MemoryCache,
    RedisCache,
)
from hinoki.db import Database, DatabaseModule

REDIS_URL = os.environ.get("HINOKI_TEST_REDIS_URL")
BACKENDS = [
    "memory",
    "database",
    pytest.param(
        "redis",
        marks=pytest.mark.skipif(
            REDIS_URL is None, reason="HINOKI_TEST_REDIS_URL is not set"
        ),
    ),
]


@pytest.fixture(params=BACKENDS)
async def cache(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Cache]:
    if request.param == "memory":
        yield MemoryCache(max_entries=64, max_bytes=64 * 1024)
    elif request.param == "database":
        database = await Database.connect(f"sqlite://{tmp_path}/cache.sqlite3")
        await database.aexecute(
            "CREATE TABLE hinoki_cache (cache_key varchar(256) PRIMARY KEY, "
            "value_hex text NOT NULL, expires_at text NOT NULL)"
        )
        try:
            yield DatabaseCache(database)
        finally:
            database.close()
    else:
        assert REDIS_URL is not None
        redis = RedisCache(REDIS_URL, timeout=2)
        try:
            yield redis.namespace("hinokitest")
        finally:
            await redis.aclose()


async def test_pop_returns_the_value_once(cache: Cache) -> None:
    await cache.aset("login", {"nonce": "n"}, ttl=30)
    assert await cache.apop("login") == {"nonce": "n"}
    assert await cache.apop("login") is None
    assert await cache.aget("login") is None
    await cache.aset_bytes("raw", b"\x00\x01", ttl=30)
    assert await cache.apop_bytes("raw") == b"\x00\x01"
    assert await cache.apop_bytes("raw") is None


async def test_pop_json_rejects_malformed_values(cache: Cache) -> None:
    await cache.aset_bytes("bad", b"{not json", ttl=30)
    with pytest.raises(CacheDecodeError):
        await cache.apop("bad")


async def test_hash_round_trip_and_replace(cache: Cache) -> None:
    await cache.aset_hash("bff", {"nonce": "n", "idp": "7"}, ttl=30)
    assert await cache.aget_hash("bff") == {"nonce": "n", "idp": "7"}
    assert await cache.aget_hash("bff") == {"nonce": "n", "idp": "7"}
    await cache.aset_hash("bff", {"other": "x"}, ttl=30)
    assert await cache.aget_hash("bff") == {"other": "x"}
    assert await cache.aget_hash("missing") is None


async def test_pop_hash_is_atomic_under_concurrency(cache: Cache) -> None:
    await cache.aset_hash("state", {"nonce": "n"}, ttl=30)
    results = await asyncio.gather(*(cache.apop_hash("state") for _ in range(20)))
    winners = [r for r in results if r is not None]
    assert winners == [{"nonce": "n"}]
    assert await cache.apop_hash("state") is None


async def test_hash_validation(cache: Cache) -> None:
    with pytest.raises(ValueError, match="at least one field"):
        await cache.aset_hash("empty", {}, ttl=30)
    with pytest.raises(TypeError, match="str"):
        await cache.aset_hash("typed", {"n": 1}, ttl=30)  # type: ignore[dict-item]
    with pytest.raises(ValueError, match="ttl"):
        await cache.aset_hash("ttl", {"a": "b"}, ttl=0)


async def test_ttl_reports_remaining_seconds(cache: Cache) -> None:
    assert await cache.attl("nothing") is None
    await cache.aset("timed", 1, ttl=30)
    remaining = await cache.attl("timed")
    assert remaining is not None
    assert 25 < remaining <= 30
    await cache.aset_hash("timed-hash", {"a": "b"}, ttl=30)
    hash_remaining = await cache.attl("timed-hash")
    assert hash_remaining is not None
    assert 25 < hash_remaining <= 30
    await cache.adelete("timed")
    assert await cache.attl("timed") is None


async def test_ping_is_true_for_a_healthy_backend(cache: Cache) -> None:
    assert await cache.aping() is True


async def test_namespaced_views_prefix_the_new_operations(cache: Cache) -> None:
    login = cache.namespace("bff_login")
    await login.aset_hash("abc", {"nonce": "n"}, ttl=30)
    assert await login.attl("abc") is not None
    assert await cache.attl("abc") is None
    assert await cache.apop_hash("abc") is None
    assert await login.apop_hash("abc") == {"nonce": "n"}
    assert await login.aping() is True


async def test_sync_twins_need_a_hinoki_sync_context(cache: Cache) -> None:
    # The sync twins exist on every backend; outside a Hinoki sync handler the
    # database and Redis backends refuse, the memory backend answers directly.
    if isinstance(cache, MemoryCache):
        cache.set_hash("h", {"a": "b"}, ttl=30)
        assert cache.get_hash("h") == {"a": "b"}
        assert cache.ttl("h") is not None
        assert cache.pop_hash("h") == {"a": "b"}
        assert cache.ping() is True
    else:
        for method in (cache.ping, lambda: cache.pop_bytes("k")):
            with pytest.raises(RuntimeError):
                method()


async def test_memory_ttl_is_none_after_eviction() -> None:
    cache = MemoryCache(max_entries=2, max_bytes=4096)
    for name in ("a", "b", "c", "d"):
        await cache.aset(name, 1, ttl=30)
    gone = [n for n in "abcd" if await cache.aget(n) is None]
    assert gone
    for name in gone:
        assert await cache.attl(name) is None


async def test_database_cache_ping_is_false_when_the_database_fails(
    tmp_path: Path,
) -> None:
    database = await Database.connect(f"sqlite://{tmp_path}/gone.sqlite3")
    cache = DatabaseCache(database)
    database.close()
    assert await cache.aping() is False


def test_memory_pop_bytes_sync_does_not_race_with_concurrent_set() -> None:
    cache = MemoryCache(max_entries=100, max_bytes=4096)
    cache.set_bytes("k", b"v1", ttl=30)

    real_native = cache._native
    entered_delete = threading.Event()
    set_done = threading.Event()

    class RacyNative:
        def get(self, key: str) -> bytes | None:
            return real_native.get(key)

        def set(self, key: str, value: bytes, ttl: float) -> None:
            real_native.set(key, value, ttl)

        def delete(self, key: str) -> bool:
            entered_delete.set()
            set_done.wait(timeout=0.5)
            return real_native.delete(key)

    cache._native = RacyNative()  # type: ignore[assignment]

    def writer() -> None:
        entered_delete.wait(timeout=0.5)
        cache.set_bytes("k", b"v2", ttl=30)
        set_done.set()

    thread = threading.Thread(target=writer)
    thread.start()
    popped = cache.pop_bytes("k")
    thread.join()
    assert popped == b"v1"
    assert cache.get_bytes("k") == b"v2"


async def test_cache_module_unwraps_namespaced_database_and_redis_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_cache = DatabaseCache()
    db_module = CacheModule(db_cache.namespace("app"))
    assert db_module.requires == (DatabaseModule,)

    closed: list[str] = []
    redis_cache = RedisCache("redis://127.0.0.1:1")

    async def fake_aclose() -> None:
        closed.append("closed")

    monkeypatch.setattr(redis_cache, "aclose", fake_aclose)
    redis_module = CacheModule(redis_cache.namespace("app"))

    class FakeCtx:
        def __init__(self) -> None:
            self.provided: dict[object, object] = {}

        def get(self, kind: object) -> Any:
            return f"db:{kind}"

        def provide(self, kind: object, value: object) -> None:
            self.provided[kind] = value

    ctx = FakeCtx()
    async with db_module.lifespan(ctx):  # type: ignore[arg-type]
        assert db_cache._database is not None
        assert Cache in ctx.provided
    assert db_cache._database is None

    async with redis_module.lifespan(ctx):
        assert Cache in ctx.provided
    assert closed == ["closed"]
