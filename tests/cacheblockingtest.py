"""The blocking twins of ``Cache``, ``HashRecord`` and ``ValueRecord``, called
from a worker thread as a sync handler calls them, on every backend."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from hinoki import Schema, context
from hinoki.cache import (
    Cache,
    CacheDecodeError,
    CacheRecordNotFound,
    CacheUnavailable,
    DatabaseCache,
    HashRecord,
    MemoryCache,
    RedisCache,
    ValueRecord,
    current_cache,
    use_cache,
)
from hinoki.db import Database
from hinoki.schema import Secret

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


class Ticket(HashRecord):
    namespace = "ticket"
    ttl = timedelta(seconds=60)

    owner: str
    uses: int = 0


class Profile(Schema):
    name: str


class Credentials(Schema):
    password: Secret


class Account(Schema):
    credentials: list[Credentials]


async def in_thread[T](call: Callable[[], T]) -> T:
    """Run ``call`` as a sync handler would: on a worker thread whose context
    points at this loop."""
    token = context.event_loop.set(asyncio.get_running_loop())
    try:
        return await asyncio.to_thread(call)
    finally:
        context.event_loop.reset(token)


@pytest.fixture(params=BACKENDS)
async def cache(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Cache]:
    if request.param == "memory":
        yield MemoryCache()
        return
    if request.param == "database":
        database = await Database.connect(f"sqlite://{tmp_path}/blocking.sqlite3")
        await database.execute(
            "CREATE TABLE hinoki_cache (cache_key varchar(256) PRIMARY KEY, "
            "value_hex text NOT NULL, expires_at text NOT NULL)"
        )
        try:
            yield DatabaseCache(database)
        finally:
            database.close()
        return
    assert REDIS_URL is not None
    backend = RedisCache(REDIS_URL)
    try:
        yield backend.namespace(f"blk_{uuid4().hex[:8]}")
    finally:
        await backend.aclose()


def exercise_values(cache: Cache) -> None:
    assert cache.ping() is True
    cache.set("one", {"n": 1}, ttl=60)
    assert cache.get("one") == {"n": 1}
    assert cache.exists("one") is True
    left = cache.ttl("one")
    assert left is not None and 0 < left <= 60
    assert cache.expire("one", 120) is True
    extended = cache.ttl("one")
    assert extended is not None and extended > 60
    assert cache.pop("one") == {"n": 1}
    assert cache.pop("one") is None
    assert cache.exists("one") is False
    assert cache.expire("one", 10) is False
    cache.set_bytes("raw", b"\x00\x01", ttl=60)
    assert cache.get_bytes("raw") == b"\x00\x01"
    assert cache.pop_bytes("raw") == b"\x00\x01"
    assert cache.delete("raw") is False


def exercise_conditions_and_hashes(cache: Cache) -> None:
    assert cache.set_bytes_when("c", b"1", ttl=60, xx=True) is False
    assert cache.set_bytes_when("c", b"1", ttl=60, nx=True) is True
    assert cache.set_bytes_when("c", b"2", ttl=60, nx=True) is False
    assert cache.set_bytes_when("c", b"2", ttl=60, xx=True) is True
    assert cache.get_bytes("c") == b"2"
    assert cache.update_hash("h", {"a": "1"}) is False
    cache.set_hash("h", {"a": "1", "b": "2"}, ttl=60)
    assert cache.update_hash("h", {"b": "3"}) is True
    assert cache.get_hash("h") == {"a": "1", "b": "3"}
    assert cache.scan("h") == ["h"]
    assert cache.pop_hash("h") == {"a": "1", "b": "3"}
    assert cache.get_hash("h") is None


@pytest.mark.parametrize("scenario", [exercise_values, exercise_conditions_and_hashes])
async def test_blocking_cache_calls(
    cache: Cache, scenario: Callable[[Cache], None]
) -> None:
    await in_thread(lambda: scenario(cache.namespace("plain")))


def exercise_hash_record() -> None:
    key = Ticket(owner="ada").create()
    assert Ticket.exists(key) is True
    assert Ticket.read(key).owner == "ada"
    assert Ticket.update(key, uses=2) is True
    found = Ticket.get(key)
    assert found is not None and found.uses == 2
    assert Ticket.reset_ttl(key, 120) is True
    left = Ticket.remaining_seconds(key)
    assert left is not None and left > 60
    assert Ticket.scan(key) == [key]
    consumed = Ticket.consume(key)
    assert consumed is not None and consumed.owner == "ada"
    assert Ticket.consume(key) is None
    assert Ticket.update(key, uses=3) is False
    assert Ticket.delete(key) is False
    with pytest.raises(CacheRecordNotFound):
        Ticket.read(key)


def exercise_value_record() -> None:
    names: ValueRecord[str] = ValueRecord("names", ttl=60)
    assert names.set("k", "ada", nx=True) is True
    assert names.set("k", "bob", nx=True) is False
    assert names.get("k") == "ada"
    assert names.exists("k") is True
    left = names.ttl("k")
    assert left is not None and 0 < left <= 60
    assert names.consume("k") == "ada"
    assert names.delete("k") is False
    # ValueRecord[Profile] does not type-check yet: T is limited to str or Schema.
    profiles: ValueRecord[Schema] = ValueRecord("profiles", ttl=60, schema=Profile)
    profiles.set("p", Profile(name="ada"))
    assert profiles.get("p") == Profile(name="ada")
    assert profiles.delete("p") is True


@pytest.mark.parametrize("scenario", [exercise_hash_record, exercise_value_record])
async def test_blocking_record_calls(
    cache: Cache, scenario: Callable[[], None]
) -> None:
    with use_cache(cache):
        await in_thread(scenario)


def test_there_is_no_current_cache_outside_a_request_or_use_cache() -> None:
    with pytest.raises(CacheUnavailable):
        current_cache()


@pytest.mark.parametrize(
    ("namespace", "schema", "error"),
    [("", None, ValueError), ("n", int, TypeError)],
)
def test_a_value_record_refuses_a_bad_declaration(
    namespace: str, schema: type | None, error: type[Exception]
) -> None:
    with pytest.raises(error):
        ValueRecord(namespace, ttl=60, schema=schema)


async def test_a_value_record_refuses_the_wrong_type_and_bad_stored_bytes() -> None:
    cache = MemoryCache()
    names: ValueRecord[str] = ValueRecord("names", ttl=60)
    profiles: ValueRecord[Schema] = ValueRecord("profiles", ttl=60, schema=Profile)
    with pytest.raises(TypeError, match="stores str"):
        await names.aset("k", Profile(name="ada"), cache=cache)
    with pytest.raises(TypeError, match="expected a Profile"):
        await profiles.aset("k", "ada", cache=cache)
    await cache.namespace("names").aset_bytes("k", b"\xff", ttl=60)
    with pytest.raises(CacheDecodeError, match="not UTF-8"):
        await names.aget("k", cache=cache)
    await cache.namespace("profiles").aset_bytes("k", b'{"name": 1}', ttl=60)
    with pytest.raises(CacheDecodeError, match="invalid"):
        await profiles.aget("k", cache=cache)


async def test_a_stored_value_that_is_not_a_hash_is_refused() -> None:
    cache = MemoryCache()
    await cache.aset("k", [1], ttl=60)
    with pytest.raises(CacheDecodeError, match="not a hash"):
        await cache.aget_hash("k")


async def test_a_secret_nested_in_a_list_cannot_be_cached() -> None:
    account = Account(credentials=[Credentials(password=Secret("x"))])
    with pytest.raises(ValueError, match=r"Credentials\.password is a Secret"):
        await MemoryCache().set_schema("k", account, ttl=60)
