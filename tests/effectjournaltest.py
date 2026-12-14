"""The request journal shows the guards and the external calls of a request: a
certificate is saved, the Redis write succeeds and the publish fails (the
smart-card flow of the NSS pilot, with synthetic data).

The Redis cases need ``HINOKI_TEST_REDIS_URL``; the guard cases do not.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Awaitable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

import pytest

from hinoki import Access, Caller, Hinoki, Schema, db, errors, http, journal
from hinoki.auth import HeaderAuth
from hinoki.cache import Cache, CacheModule, RedisCache, current_cache
from hinoki.db import Database, DatabaseModule
from hinoki.journal import Journal
from hinoki.orm import current_database
from hinoki.settings import AppSettings
from hinoki.testing import ASGIClient

REDIS_URL = os.environ.get("HINOKI_TEST_REDIS_URL")
needs_redis = pytest.mark.skipif(
    REDIS_URL is None, reason="HINOKI_TEST_REDIS_URL is not set"
)
HOST = "api.example.test"
TTL = 120
SESSION = "0123456789abcdef0123456789abcdef"
USER = "user-0123456789"
TOKEN = "synthetic-agent-token"


class AgentKey(HeaderAuth[str]):
    header = "x-agent-key"

    def resolve(self, value: str) -> Caller[str] | None:
        return Caller(USER, "agent") if value == TOKEN else None


class Certificate(Schema):
    session: str
    pem: str


class StorageUnavailable(errors.APIError):
    status = 503
    code = "storage_unavailable"
    message = "Session storage is unavailable."


@db.atomic
async def save_row(session: str, pem: str) -> None:
    await current_database().aexecute(
        "INSERT INTO certificates (session, pem) VALUES (?, ?)", session, pem
    )


@http.post("/certificates", status=201, access=Access(AgentKey()))
async def store_certificate(
    data: Certificate, principal: Caller[str]
) -> dict[str, bool]:
    await save_row(data.session, data.pem)  # committed before any Redis call
    cache = current_cache()
    key = f"certs:{principal.id}:{data.session}"
    try:
        await cache.aset_bytes(key, data.pem.encode(), ttl=TTL)
        await cache.apublish(f"notify:{principal.id}:{data.session}", b"{}")
    except errors.APIError as exc:
        raise StorageUnavailable from exc
    return {"stored": True}


class DropsPublish(RedisCache):
    """A real connection whose publish fails as a lost connection does."""

    async def _run[T](
        self, operation: Awaitable[T], op: str, target: str = "", **detail: int
    ) -> T:
        if op != "publish":
            return await super()._run(operation, op, target, **detail)

        async def lost() -> T:
            raise RuntimeError("io: connection reset by peer")

        return await super()._run(lost(), op, target, **detail)


def make_app(url: str, redis: Cache) -> Hinoki:
    return Hinoki(
        settings=AppSettings(allowed_hosts=(HOST,)),
        include=[store_certificate],
        modules=[DatabaseModule(url, max_size=1), CacheModule(redis)],
    )


@pytest.fixture
async def url(tmp_path: Path) -> str:
    target = f"sqlite://{tmp_path / 'certs.sqlite3'}"
    opened = await Database.connect(target, max_size=1)
    await opened.aexecute("CREATE TABLE certificates (session text, pem text)")
    opened.close()
    return target


async def subscribe(channel: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    assert REDIS_URL is not None
    parsed = urlparse(REDIS_URL)
    reader, writer = await asyncio.open_connection(parsed.hostname, parsed.port)
    writer.write(f"SUBSCRIBE {channel}\r\n".encode())
    await writer.drain()
    await reader.readuntil(b"\r\n:1\r\n")  # the subscription is confirmed
    return reader, writer


def sent(
    client: ASGIClient, *, key: str | None = TOKEN, host: str = HOST
) -> Awaitable[Any]:
    headers = {"host": host}
    if key is not None:
        headers["x-agent-key"] = key
    body = {"session": SESSION, "pem": "synthetic-certificate"}
    return client.post("/certificates", json=body, headers=headers)


def guards(entry: journal.Entry) -> list[tuple[str, str]]:
    return [
        (e["stage"], e["outcome"] + (f" {e['detail']}" if "detail" in e else ""))
        for e in entry.events
        if e["kind"] == "guard"
    ]


@pytest.fixture
async def redis() -> AsyncIterator[RedisCache]:
    assert REDIS_URL is not None
    backend = DropsPublish(REDIS_URL)
    try:
        yield backend
    finally:
        await backend.aclose()


@needs_redis
async def test_a_failed_publish_after_the_commit_is_traced(
    url: str, redis: RedisCache
) -> None:
    namespaced = redis.namespace(f"fx_{uuid4().hex[:8]}")
    log = Journal()
    async with ASGIClient(make_app(url, namespaced), journal=log) as client:
        reply = await sent(client)
    entry = log.entries[0]

    assert reply.status == 503
    assert entry.error is not None and entry.error["code"] == "storage_unavailable"
    kinds = [e["kind"] for e in entry.events]
    assert kinds.index("tx") < kinds.index("effect")  # committed first
    assert entry.transaction() == "committed"
    effects = [e for e in entry.events if e["kind"] == "effect"]
    assert [(e["op"], e["ok"]) for e in effects] == [("set", True), ("publish", False)]
    assert effects[0]["bytes"] == len(b"synthetic-certificate")
    assert effects[0]["ttl_ms"] == TTL * 1000
    assert effects[1]["error"] == "CacheUnavailable"
    assert effects[1]["cause"] == "io"
    assert entry.to_dict()["failed_effects"] == 1

    dump = json.dumps(entry.to_dict())
    assert SESSION not in dump
    assert "0123456789" not in dump
    assert TOKEN not in dump


@needs_redis
async def test_the_database_row_and_the_redis_value_survive_the_failure(
    url: str, redis: RedisCache
) -> None:
    namespaced = redis.namespace(f"fx_{uuid4().hex[:8]}")
    async with ASGIClient(make_app(url, namespaced)) as client:
        reply = await sent(client)
        assert reply.status == 503
        key = f"certs:{USER}:{SESSION}"
        assert await namespaced.aget_bytes(key) == b"synthetic-certificate"
        ttl = await namespaced.attl(key)
        assert ttl is not None and 0 < ttl <= TTL

    check = await Database.connect(url, max_size=1)
    rows = await check.afetch("SELECT session, pem FROM certificates")
    check.close()
    assert [tuple(row.values()) for row in rows] == [(SESSION, "synthetic-certificate")]


@needs_redis
async def test_no_notification_is_delivered_when_the_publish_fails(
    url: str, redis: RedisCache
) -> None:
    namespace = f"fx_{uuid4().hex[:8]}"
    channel = f"{namespace}:notify:{USER}:{SESSION}"
    reader, writer = await subscribe(channel)
    try:
        async with ASGIClient(make_app(url, redis.namespace(namespace))) as client:
            assert (await sent(client)).status == 503
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(reader.read(1), timeout=0.3)
    finally:
        writer.close()


async def test_the_guards_are_listed_in_the_order_they_ran(url: str) -> None:
    log = Journal()
    app = make_app(url, RedisCache("redis://127.0.0.1:1"))
    async with ASGIClient(app, journal=log) as client:
        wrong_host = await sent(client, host="evil.example")
        no_key = await sent(client, key=None)
        bad_key = await sent(client, key="wrong")
        invalid = await client.post(
            "/certificates",
            json={"session": 1},
            headers={"host": HOST, "x-agent-key": TOKEN},
        )
    statuses = [wrong_host.status, no_key.status, bad_key.status, invalid.status]
    assert statuses == [400, 401, 401, 422]
    by_request = [guards(entry) for entry in log.entries]

    assert by_request[0] == [("policy", "refused 400 disallowed_host")]
    assert by_request[1] == [("authentication", "refused 401 unauthorized")]
    assert by_request[2] == [("authentication", "refused 401 unauthorized")]
    assert by_request[3] == [
        ("authentication", "passed"),
        ("negotiation", "passed"),
        ("binding", "refused 422 validation_error"),
    ]
