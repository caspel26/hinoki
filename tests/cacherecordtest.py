"""Typed ``HashRecord`` and ``ValueRecord`` across Memory, Database, and Redis."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from hinoki import Hinoki, Schema, http
from hinoki.cache import (
    Cache,
    CacheDecodeError,
    CacheModule,
    CacheRecordNotFound,
    DatabaseCache,
    HashRecord,
    MemoryCache,
    RedisCache,
    ValueRecord,
    use_cache,
)
from hinoki.db import Database
from hinoki.fields import Secret
from hinoki.testing import ASGIClient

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


class Otp(HashRecord):
    namespace = "otp"
    ttl = timedelta(seconds=60)

    user_id: UUID
    attempts: int = 0
    verified: bool = False
    meta: dict[str, int] | None = None
    code: str = "000000"


class SessionPayload(Schema):
    user_id: str
    role: str


@pytest.fixture(params=BACKENDS)
async def cache(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Cache]:
    kind = request.param
    if kind == "memory":
        yield MemoryCache()
        return
    if kind == "database":
        database = await Database.connect(f"sqlite://{tmp_path}/records.sqlite3")
        await database.aexecute(
            "CREATE TABLE hinoki_cache (cache_key varchar(256) PRIMARY KEY, "
            "value_hex text NOT NULL, expires_at text NOT NULL)"
        )
        try:
            yield DatabaseCache(database)
        finally:
            database.close()
        return
    assert REDIS_URL is not None
    redis = RedisCache(REDIS_URL).namespace(f"rec_{uuid4().hex[:8]}")
    try:
        yield redis
    finally:
        await redis._backend.aclose()  # type: ignore[attr-defined]


async def test_hash_record_lifecycle_and_partial_update(cache: Cache) -> None:
    uid = uuid4()
    with use_cache(cache):
        key = await Otp(
            user_id=uid, attempts=1, verified=False, meta={"a": 2}, code="secret-otp"
        ).acreate()
        assert await Otp.aexists(key) is True
        loaded = await Otp.aread(key)
        assert (loaded.user_id, loaded.attempts, loaded.verified) == (uid, 1, False)
        assert loaded.meta == {"a": 2}

        assert await Otp.aupdate(key, attempts=2, verified=True) is True
        updated = await Otp.aget(key)
        assert updated is not None
        assert (updated.attempts, updated.verified, updated.code) == (
            2,
            True,
            "secret-otp",
        )

        assert await Otp.areset_ttl(key, 120) is True
        remaining = await Otp.aremaining_seconds(key)
        assert remaining is not None and 60 < remaining <= 120

        assert await Otp.adelete(key) is True
        assert await Otp.adelete(key) is False
        assert await Otp.aexists(key) is False
        assert await Otp.aget(key) is None
        with pytest.raises(CacheRecordNotFound):
            await Otp.aread(key)


async def test_hash_record_rejects_unknown_update_fields(cache: Cache) -> None:
    with use_cache(cache):
        key = await Otp(user_id=uuid4()).acreate("k1")
        with pytest.raises(ValueError, match="unknown fields"):
            await Otp.aupdate(key, nope=1)


async def test_hash_record_consume_is_atomic_across_20_consumers(
    cache: Cache,
) -> None:
    with use_cache(cache):
        key = await Otp(user_id=uuid4(), code="999999").acreate()
        results = await asyncio.gather(*(Otp.aconsume(key) for _ in range(20)))
        winners = [r for r in results if r is not None]
        assert len(winners) == 1
        assert winners[0].code == "999999"
        assert await Otp.aexists(key) is False


async def test_hash_record_scan_is_bounded(cache: Cache) -> None:
    with use_cache(cache):
        for i in range(5):
            await Otp(user_id=uuid4()).acreate(f"p:{i}")
        await Otp(user_id=uuid4()).acreate("other:1")
        found = await Otp.ascan("p:", limit=3)
        assert len(found) == 3
        assert all(item.startswith("p:") for item in found)


async def test_value_record_str_and_schema_with_nx_xx(cache: Cache) -> None:
    flags = ValueRecord[str]("flags", ttl=30)
    sessions = ValueRecord[SessionPayload]("sessions", ttl=30, schema=SessionPayload)

    with use_cache(cache):
        assert await flags.aset("k1", "v1", nx=True) is True
        assert await flags.aset("k1", "v2", nx=True) is False
        assert await flags.aset("missing", "v2", xx=True) is False
        assert await flags.aset("k1", "v2", xx=True) is True
        assert await flags.aget("k1") == "v2"
        assert await flags.attl("k1") is not None
        assert await flags.aconsume("k1") == "v2"
        assert await flags.aexists("k1") is False

        payload = SessionPayload(user_id="u1", role="admin")
        assert await sessions.aset("s1", payload) is True
        assert await sessions.aget("s1") == payload
        assert await sessions.aconsume("s1") == payload
        assert await sessions.adelete("s1") is False


async def test_decode_error_never_leaks_field_values(cache: Cache) -> None:
    with use_cache(cache):
        await cache.namespace("otp").aset_hash(
            "bad", {"user_id": "not-a-uuid", "code": "TOPSECRET"}, ttl=30
        )
        with pytest.raises(CacheDecodeError) as exc_info:
            await Otp.aget("bad")
        assert "TOPSECRET" not in str(exc_info.value)
        assert "not-a-uuid" not in str(exc_info.value)


async def test_sync_record_twins_work_inside_sync_handler() -> None:
    mem = MemoryCache()
    tokens = ValueRecord[str]("tokens", ttl=30)

    @http.post("/sync-record")
    def sync_handler() -> dict[str, Any]:
        key = Otp(user_id=uuid4(), code="1234").create()
        Otp.update(key, attempts=3)
        loaded = Otp.read(key)
        consumed = Otp.consume(key)
        tokens.set("t1", "ok")
        val = tokens.consume("t1")
        return {
            "attempts": loaded.attempts,
            "consumed": consumed is not None,
            "val": val,
        }

    app = Hinoki(include=[sync_handler], modules=[CacheModule(mem)])
    async with ASGIClient(app) as client:
        reply = await client.post("/sync-record")
    assert reply.status == 200
    assert reply.body == {"attempts": 3, "consumed": True, "val": "ok"}


async def test_hash_update_validates_without_exposing_values(cache: Cache) -> None:
    key = await Otp(user_id=uuid4()).acreate("validated", cache=cache)
    with pytest.raises(ValueError, match="invalid hash record update") as error:
        await Otp.aupdate(key, cache=cache, attempts="private-value")
    assert "private-value" not in str(error.value)
    assert (await Otp.aread(key, cache=cache)).attempts == 0


async def test_scan_prefix_is_case_sensitive_before_limit(cache: Cache) -> None:
    await Otp(user_id=uuid4()).acreate("A-first", cache=cache)
    await Otp(user_id=uuid4()).acreate("a-second", cache=cache)
    found = await Otp.ascan("a-", limit=1, cache=cache)
    assert len(found) == 1
    assert found[0].endswith("a-second")


async def test_large_hash_update_and_consume(cache: Cache) -> None:
    fields = {f"field-{i}": "x" for i in range(5000)}
    await cache.aset_hash("large", fields, ttl=60)
    assert await cache.aupdate_hash("large", fields)
    assert await cache.apop_hash("large") == fields


class Credentials(HashRecord):
    namespace = "credentials"
    ttl = timedelta(seconds=60)

    token: Secret


async def test_a_hash_record_refuses_secret_fields() -> None:
    record = Credentials(token=Secret("value"))
    with use_cache(MemoryCache()), pytest.raises(ValueError, match="Secret"):
        await record.acreate()
