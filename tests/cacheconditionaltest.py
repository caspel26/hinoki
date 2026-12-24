"""Conditional writes of the shared caches are one atomic step: of many callers
racing for a key exactly one wins, on every supported database and on Redis."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from hinoki.cache import (
    Cache,
    DatabaseCache,
    MemoryCache,
    RedisCache,
    migrations_path,
)
from hinoki.db import Database
from hinoki.idempotency import CacheIdempotency
from hinoki.utils import utc_now

URLS = {
    "postgres": os.environ.get("HINOKI_TEST_DATABASE_URL"),
    "mysql": os.environ.get("HINOKI_TEST_MYSQL_URL"),
    "mariadb": os.environ.get("HINOKI_TEST_MARIADB_URL"),
}
REDIS_URL = os.environ.get("HINOKI_TEST_REDIS_URL")
CALLERS = 8
ROUNDS = 15


def _needs(value: str | None, name: str) -> pytest.MarkDecorator:
    return pytest.mark.skipif(value is None, reason=f"no {name} test server URL")


DATABASES = [
    "sqlite",
    *(pytest.param(name, marks=_needs(url, name)) for name, url in URLS.items()),
]


@pytest.fixture(params=DATABASES)
async def shared(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[DatabaseCache]:
    url = URLS.get(request.param) or f"sqlite://{tmp_path}/cache.sqlite3"
    database = await Database.connect(url)
    await database.aexecute("DROP TABLE IF EXISTS hinoki_cache")
    lines = (migrations_path() / "0001-initial.sql").read_text().splitlines()
    script = "\n".join(line for line in lines if not line.startswith("--"))
    for statement in filter(str.strip, script.split(";")):
        await database.aexecute(statement)
    try:
        yield DatabaseCache(database)
    finally:
        await database.aexecute("DROP TABLE hinoki_cache")
        database.close()


async def _expired(cache: DatabaseCache, key: str) -> None:
    await cache.aset_bytes(key, b"old", ttl=60)
    await cache.database.aexecute(
        cache._sql("UPDATE hinoki_cache SET expires_at = ? WHERE cache_key = ?"),
        (utc_now() - timedelta(seconds=5)).isoformat(),
        key,
    )


@pytest.mark.parametrize("seeded", [False, True], ids=["absent", "expired"])
async def test_one_of_many_nx_callers_wins(shared: DatabaseCache, seeded: bool) -> None:
    for number in range(ROUNDS):
        key = f"lock-{number}"
        if seeded:
            await _expired(shared, key)
        won = await asyncio.gather(
            *(
                shared.aset_bytes_when(key, b"%d" % caller, ttl=60, nx=True)
                for caller in range(CALLERS)
            )
        )
        assert sum(won) == 1
        assert await shared.aget_bytes(key) == b"%d" % won.index(True)


async def test_xx_never_brings_back_a_missing_or_expired_key(
    shared: DatabaseCache,
) -> None:
    assert await shared.aset_bytes_when("gone", b"1", ttl=60, xx=True) is False
    await _expired(shared, "late")
    assert await shared.aset_bytes_when("late", b"1", ttl=60, xx=True) is False
    assert await shared.aget_bytes("late") is None
    for number in range(ROUNDS):
        key = f"k-{number}"
        await shared.aset_bytes(key, b"1", ttl=60)
        replaced, removed = await asyncio.gather(
            shared.aset_bytes_when(key, b"2", ttl=60, xx=True), shared.adelete(key)
        )
        assert removed is True
        assert await shared.aget_bytes(key) is None, replaced


async def test_a_lost_nx_leaves_the_callers_transaction_usable(
    shared: DatabaseCache,
) -> None:
    await shared.aset_bytes("n", b"1", ttl=60)
    async with shared.database.atomic():
        assert await shared.aset_bytes_when("n", b"2", ttl=60, nx=True) is False
        await shared.aset_bytes("after", b"3", ttl=60)
    assert await shared.aget_bytes("n") == b"1"
    assert await shared.aget_bytes("after") == b"3"


async def _one_claim_per_key(cache: Cache) -> None:
    store = CacheIdempotency(cache=cache, prefix=f"idemp-{uuid4().hex}:")
    for number in range(ROUNDS):
        key = f"k{number}"
        claims = await asyncio.gather(
            *(store.claim(key, "hash", 60, 30) for _ in range(CALLERS))
        )
        outcomes = sorted(outcome for outcome, _ in claims)
        assert outcomes == ["claimed"] + ["in_flight"] * (CALLERS - 1)
        assert await store.claim(key, "other", 60, 30) == ("mismatch", None)
        await store.complete(key, "hash", 201, (("a", "b"),), b"body", 60)
        outcome, record = await store.claim(key, "hash", 60, 30)
        assert outcome == "replay"
        assert record is not None and record.body == b"body"


async def test_one_idempotency_claim_wins_in_a_database_cache(
    shared: DatabaseCache,
) -> None:
    await _one_claim_per_key(shared)


async def test_one_idempotency_claim_wins_in_a_memory_cache() -> None:
    await _one_claim_per_key(MemoryCache())
    await _one_claim_per_key(MemoryCache().namespace("tenant"))


@_needs(REDIS_URL, "redis")
async def test_one_idempotency_claim_wins_in_redis() -> None:
    assert REDIS_URL is not None
    cache = RedisCache(REDIS_URL)
    try:
        await _one_claim_per_key(cache)
    finally:
        await cache.aclose()


class Vanishing(MemoryCache):
    """Every lost claim finds the winner's record already gone."""

    async def aset_bytes_when(self, *_args: object, **_options: object) -> bool:
        return False


async def test_a_claim_whose_holder_keeps_vanishing_is_in_flight() -> None:
    store = CacheIdempotency(cache=Vanishing())
    assert await store.claim("k", "hash", 60, 30) == ("in_flight", None)
