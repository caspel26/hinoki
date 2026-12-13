"""``DatabaseCache`` on PostgreSQL, whose placeholders are numbered: every
operation used to fail with ``CacheUnavailable``."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest

from hinoki.cache import DatabaseCache
from hinoki.db import Database
from hinoki.utils import utc_now

URL = os.environ.get("HINOKI_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    URL is None, reason="HINOKI_TEST_DATABASE_URL is not set"
)


@pytest.fixture
async def cache() -> AsyncIterator[DatabaseCache]:
    assert URL is not None
    database = await Database.connect(URL)
    await database.aexecute("DROP TABLE IF EXISTS hinoki_cache")
    await database.aexecute(
        "CREATE TABLE hinoki_cache (cache_key varchar(256) PRIMARY KEY, "
        "value_hex text NOT NULL, expires_at varchar(64) NOT NULL)"
    )
    try:
        yield DatabaseCache(database)
    finally:
        await database.aexecute("DROP TABLE hinoki_cache")
        database.close()


async def test_values_are_set_read_popped_and_deleted(cache: DatabaseCache) -> None:
    await cache.aset_bytes("a", b"1", ttl=60)
    await cache.aset_bytes("a", b"2", ttl=60)  # the upsert
    assert await cache.aget_bytes("a") == b"2"
    assert await cache.aexists("a") is True
    assert await cache.apop_bytes("a") == b"2"
    assert await cache.apop_bytes("a") is None
    await cache.aset_bytes("a", b"3", ttl=60)
    assert await cache.adelete("a") is True
    assert await cache.adelete("a") is False


async def test_ttl_expiry_and_purge(cache: DatabaseCache) -> None:
    await cache.aset_bytes("a", b"1", ttl=60)
    assert await cache.aexpire("a", 120) is True
    remaining = await cache.attl("a")
    assert remaining is not None and 60 < remaining <= 120
    assert await cache.purge_expired(utc_now() + timedelta(hours=1)) == 1
    assert await cache.aget_bytes("a") is None


async def test_conditional_writes_and_hashes(cache: DatabaseCache) -> None:
    assert await cache.aset_bytes_when("a", b"1", ttl=60, nx=True) is True
    assert await cache.aset_bytes_when("a", b"2", ttl=60, nx=True) is False
    assert await cache.aset_bytes_when("a", b"3", ttl=60, xx=True) is True
    await cache.aset_hash("h", {"a": "1"}, ttl=60)
    assert await cache.aupdate_hash("h", {"b": "2"}) is True
    assert await cache.aget_hash("h") == {"a": "1", "b": "2"}


async def test_scan_lists_a_prefix(cache: DatabaseCache) -> None:
    for key in ("p:1", "p:2", "q:1"):
        await cache.aset_bytes(key, b"x", ttl=60)
    assert await cache.ascan("p:", limit=10) == ["p:1", "p:2"]


async def test_concurrent_updates_lose_nothing(cache: DatabaseCache) -> None:
    def add_one(old: bytes | None) -> bytes:
        return str(int(old or 0) + 1).encode()

    await asyncio.gather(
        *(cache.aupdate_bytes("n", add_one, ttl=60, attempts=100) for _ in range(20))
    )
    assert await cache.aget_bytes("n") == b"20"


async def test_a_lost_insert_leaves_the_callers_transaction_usable(
    cache: DatabaseCache,
) -> None:
    await cache.aset_bytes("n", b"1", ttl=60)
    async with cache.database.atomic():
        assert await cache._areplace_bytes("n", None, b"2", ttl=60) is False
        assert await cache.aget_bytes("n") == b"1"
