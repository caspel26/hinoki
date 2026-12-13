"""``aupdate_bytes`` is an atomic read-modify-write on every cache backend, and
``apublish`` sends a message on a Redis channel."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import pytest

from hinoki import Hinoki, core
from hinoki.cache import (
    Cache,
    CacheConflict,
    CacheValueTooLarge,
    DatabaseCache,
    MemoryCache,
    RedisCache,
)
from hinoki.db import Database

REDIS_URL = os.environ.get("HINOKI_TEST_REDIS_URL")
needs_redis = pytest.mark.skipif(
    REDIS_URL is None, reason="HINOKI_TEST_REDIS_URL is not set"
)
BACKENDS = [
    "memory",
    "sqlite",
    pytest.param("redis", marks=needs_redis),
]
TABLE = (
    "CREATE TABLE hinoki_cache (cache_key varchar(256) PRIMARY KEY, "
    "value_hex text NOT NULL, expires_at varchar(64) NOT NULL)"
)


@pytest.fixture(params=BACKENDS)
async def cache(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Cache]:
    kind = request.param
    if kind == "memory":
        yield MemoryCache()
        return
    if kind == "redis":
        assert REDIS_URL is not None
        redis = RedisCache(REDIS_URL)
        try:
            yield redis.namespace(f"upd_{uuid4().hex[:8]}")
        finally:
            await redis.aclose()
        return
    database = await Database.connect(f"sqlite://{tmp_path}/c.sqlite3")
    await database.aexecute(TABLE)
    try:
        yield DatabaseCache(database)
    finally:
        database.close()


def add_one(old: bytes | None) -> bytes:
    return str(int(old or 0) + 1).encode()


async def test_a_missing_key_is_created_and_then_updated(cache: Cache) -> None:
    assert await cache.aupdate_bytes("n", add_one, ttl=60) == b"1"
    assert await cache.aupdate_bytes("n", add_one, ttl=60) == b"2"
    assert await cache.aget_bytes("n") == b"2"
    remaining = await cache.attl("n")
    assert remaining is not None and 0 < remaining <= 60


async def test_concurrent_updates_lose_nothing(cache: Cache) -> None:
    await asyncio.gather(
        *(cache.aupdate_bytes("n", add_one, ttl=60, attempts=100) for _ in range(20))
    )
    assert await cache.aget_bytes("n") == b"20"


@pytest.mark.parametrize("start", [None, b"0"])
async def test_a_write_between_read_and_replace_is_never_overwritten(
    start: bytes | None,
) -> None:
    class Contended(MemoryCache):
        """Another writer gets in after every read."""

        writes = 0

        async def aget_bytes(
            self, key: str, *, max_value_bytes: int | None = None
        ) -> bytes | None:
            seen = await super().aget_bytes(key, max_value_bytes=max_value_bytes)
            self.writes += 1
            self.set_bytes(key, str(1000 + self.writes).encode(), ttl=60)
            return seen

    cache = Contended()
    if start is not None:
        cache.set_bytes("n", start, ttl=60)
    with pytest.raises(CacheConflict):
        await cache.aupdate_bytes("n", add_one, ttl=60, attempts=3)
    assert cache.get_bytes("n") == b"1003"


async def test_an_error_in_the_function_leaves_the_value(cache: Cache) -> None:
    await cache.aset_bytes("n", b"7", ttl=60)

    def refuse(old: bytes | None) -> bytes:
        raise LookupError("no")

    with pytest.raises(LookupError):
        await cache.aupdate_bytes("n", refuse, ttl=60)
    assert await cache.aget_bytes("n") == b"7"


async def test_the_new_value_is_bounded() -> None:
    cache = MemoryCache(max_value_bytes=4)
    with pytest.raises(CacheValueTooLarge):
        await cache.aupdate_bytes("n", lambda _: b"12345", ttl=60)


@pytest.mark.parametrize("made", [5, "5", None])
async def test_the_function_must_return_bytes(made: object) -> None:
    cache = MemoryCache()
    with pytest.raises(TypeError, match="must return bytes"):
        await cache.aupdate_bytes("n", lambda _: made, ttl=60)  # type: ignore[arg-type,return-value]
    assert await cache.aget_bytes("n") is None


@pytest.mark.parametrize("attempts", [0, 101, True])
async def test_attempts_are_bounded(attempts: int) -> None:
    with pytest.raises(ValueError, match="attempts"):
        await MemoryCache().aupdate_bytes("n", add_one, ttl=60, attempts=attempts)


def test_the_sync_twin() -> None:
    with Hinoki().blocking():
        assert MemoryCache().update_bytes("n", add_one, ttl=60) == b"1"


async def test_publish_needs_redis() -> None:
    with pytest.raises(NotImplementedError, match="RedisCache"):
        await MemoryCache().apublish("events", b"x")


@needs_redis
async def test_publish_reaches_a_subscriber_on_the_exact_channel() -> None:
    assert REDIS_URL is not None
    host, port, _, _, _, _ = core.parse_redis_url(REDIS_URL)
    channel = f"events:{uuid4().hex}"
    reader, writer = await asyncio.open_connection(host, port)
    redis = RedisCache(REDIS_URL)
    try:
        writer.write(core.encode_resp_command(["SUBSCRIBE", channel]))
        await asyncio.wait_for(reader.readuntil(b":1\r\n"), 5)
        # A namespace prefixes keys, not channels.
        assert await redis.namespace("app").apublish(channel, b"hello") == 1
        message = await asyncio.wait_for(reader.readuntil(b"hello\r\n"), 5)
        assert channel.encode() in message
        assert await redis.apublish(f"{channel}:nobody", "text") == 0
    finally:
        writer.close()
        await redis.aclose()


@needs_redis
async def test_publish_refuses_an_empty_channel_and_a_large_message() -> None:
    assert REDIS_URL is not None
    redis = RedisCache(REDIS_URL, max_value_bytes=4)
    try:
        with pytest.raises(ValueError, match="channel"):
            await redis.apublish("", b"x")
        with pytest.raises(CacheValueTooLarge):
            await redis.apublish("c", b"12345")
    finally:
        await redis.aclose()
