"""A request that only reads its session extends the idle expiry and writes
nothing else, so it cannot undo what a concurrent request stored."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

import hinoki
from hinoki.db import Database
from hinoki.redis import Redis
from hinoki.sessions import (
    DatabaseSessionStore,
    MemorySessionStore,
    RedisSessionStore,
    Session,
    SessionRecord,
    SessionSettings,
    SessionStore,
    SessionUnavailable,
)
from hinoki.utils import utc_now

SETTINGS = SessionSettings(csrf_secret=b"t" * 32)
MIGRATION = Path(hinoki.__file__).parent / "session_migrations" / "0001-initial.sql"
URLS = {
    "postgres": os.environ.get("HINOKI_TEST_DATABASE_URL"),
    "mysql": os.environ.get("HINOKI_TEST_MYSQL_URL"),
    "mariadb": os.environ.get("HINOKI_TEST_MARIADB_URL"),
    "redis": os.environ.get("HINOKI_TEST_REDIS_URL"),
}


class PlainStore(SessionStore):
    """An application's store written before ``touch`` existed."""

    def __init__(self) -> None:
        self.records: dict[str, SessionRecord] = {}

    async def load(self, token_hash: str) -> SessionRecord | None:
        return self.records.get(token_hash)

    async def save(self, token_hash: str, record: SessionRecord) -> None:
        self.records[token_hash] = record

    async def delete(self, token_hash: str) -> None:
        self.records.pop(token_hash, None)

    async def delete_by_subject(self, subject: str) -> int:
        found = [k for k, v in self.records.items() if v.subject == subject]
        for key in found:
            del self.records[key]
        return len(found)


async def _database_store(url: str) -> AsyncIterator[SessionStore]:
    database = await Database.connect(url)
    await database.aexecute("DROP TABLE IF EXISTS hinoki_sessions")
    lines = MIGRATION.read_text().splitlines()
    script = "\n".join(line for line in lines if not line.startswith("--"))
    for statement in filter(str.strip, script.split(";")):
        await database.aexecute(statement)
    try:
        yield DatabaseSessionStore(database)
    finally:
        await database.aexecute("DROP TABLE hinoki_sessions")
        database.close()


async def _redis_store(url: str) -> AsyncIterator[SessionStore]:
    redis = Redis(url)
    try:
        yield RedisSessionStore(redis, prefix=f"touch-{uuid4().hex}")
    finally:
        await redis.aclose()


STORES = [
    "memory",
    "plain",
    "sqlite",
    *(
        pytest.param(
            name,
            marks=pytest.mark.skipif(url is None, reason=f"no {name} test server URL"),
        )
        for name, url in URLS.items()
    ),
]


@pytest.fixture(params=STORES)
async def store(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[SessionStore]:
    if request.param == "memory":
        yield MemorySessionStore()
    elif request.param == "plain":
        yield PlainStore()
    elif request.param == "redis":
        async for found in _redis_store(URLS["redis"] or ""):
            yield found
    else:
        url = URLS.get(request.param) or f"sqlite://{tmp_path}/sessions.sqlite3"
        async for found in _database_store(url):
            yield found


async def _signed_in(store: SessionStore, now: datetime) -> str:
    session = Session(store, SETTINGS, now=now)
    session.subject = "ana"
    session["role"] = "admin"
    await session.commit(now)
    assert session.token is not None
    return session.token


async def test_a_read_only_request_keeps_a_concurrent_change(
    store: SessionStore,
) -> None:
    start = utc_now()
    token = await _signed_in(store, start)
    later = start + timedelta(seconds=61)
    reading = await Session.from_cookie(store, token, SETTINGS, now=later)
    writing = await Session.from_cookie(store, token, SETTINGS, now=later)
    writing["role"] = "guest"
    await writing.commit(later)

    last = later + timedelta(seconds=5)
    assert reading.touched and not reading.modified
    cookie = await reading.commit(last)
    assert cookie is not None and token in cookie[1]

    found = await Session.from_cookie(store, token, SETTINGS, now=last)
    assert dict(found.data) == {"role": "guest"}
    assert found.subject == "ana"
    assert found.last_seen_at == last
    assert found.idle_expires_at == last + SETTINGS.idle_timeout
    assert found.expires_at == start + SETTINGS.absolute_timeout


async def test_a_read_only_request_cannot_bring_back_a_revoked_session(
    store: SessionStore,
) -> None:
    start = utc_now()
    token = await _signed_in(store, start)
    later = start + timedelta(seconds=61)
    reading = await Session.from_cookie(store, token, SETTINGS, now=later)
    assert await store.delete_by_subject("ana") == 1
    with pytest.raises(SessionUnavailable):
        await reading.commit(later)
    assert (await Session.from_cookie(store, token, SETTINGS, now=later)).is_new


@pytest.mark.parametrize("revoke_first", [False, True])
async def test_a_handler_that_rotates_keeps_its_session_and_ends_the_others(
    store: SessionStore, revoke_first: bool
) -> None:
    now = utc_now()
    token, other = await _signed_in(store, now), await _signed_in(store, now)
    session = await Session.from_cookie(store, token, SETTINGS, now=now)
    if revoke_first:
        await store.delete_by_subject("ana")
        await session.rotate()
    else:
        await session.rotate()
        await store.delete_by_subject("ana")
    await session.commit(now)
    kept = await Session.from_cookie(store, session.token, SETTINGS, now=now)
    assert kept.subject == "ana"
    for ended in (token, other):
        assert (await Session.from_cookie(store, ended, SETTINGS, now=now)).is_new


@pytest.mark.skipif(URLS["redis"] is None, reason="no redis test server URL")
async def test_a_touch_keeps_the_subject_index_as_long_as_the_session() -> None:
    async for store in _redis_store(URLS["redis"] or ""):
        assert isinstance(store, RedisSessionStore)
        now = utc_now()
        soon = now + timedelta(seconds=30)
        record = SessionRecord({}, now, now + timedelta(days=2), soon, now, "ana")
        await store.save("a" * 64, record)
        native = store.redis.cache._native
        index = store._subject_key("ana")
        assert (await native.ttl(index) or 99) <= 30
        await store.touch("a" * 64, now + timedelta(days=1), now)
        for key in (index, store._session_key("a" * 64)):
            assert (await native.ttl(key) or 0) > 80_000
        loaded = await store.load("a" * 64)
        assert loaded == replace(record, idle_expires_at=now + timedelta(days=1))
