"""``DatabaseSessionStore`` on PostgreSQL, whose placeholders are numbered: every
operation used to fail with ``SessionUnavailable``."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest

import hinoki
from hinoki.db import Database
from hinoki.sessions import DatabaseSessionStore, SessionRecord, SessionUnavailable
from hinoki.utils import utc_now

URL = os.environ.get("HINOKI_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    URL is None, reason="HINOKI_TEST_DATABASE_URL is not set"
)
MIGRATION = Path(hinoki.__file__).parent / "session_migrations" / "0001-initial.sql"


@pytest.fixture
async def store() -> AsyncIterator[DatabaseSessionStore]:
    assert URL is not None
    database = await Database.connect(URL)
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


def record(subject: str, lifetime: int = 60) -> SessionRecord:
    now = utc_now()
    later = now + timedelta(seconds=lifetime)
    return SessionRecord({"n": 1}, now, later, later, now, subject)


async def test_a_session_is_saved_updated_read_and_revoked(
    store: DatabaseSessionStore,
) -> None:
    saved = record("ada")
    await store.save("a" * 64, saved)
    await store.save("a" * 64, saved)  # the upsert
    assert await store.load("a" * 64) == saved
    await store.delete("a" * 64)
    assert await store.load("a" * 64) is None
    with pytest.raises(SessionUnavailable):
        await store.save("a" * 64, saved)


async def test_sessions_are_revoked_by_subject_and_purged(
    store: DatabaseSessionStore,
) -> None:
    await store.save("b" * 64, record("bob"))
    await store.save("c" * 64, record("bob"))
    assert await store.delete_by_subject("bob") == 2
    # a revoked row is kept for an hour past its expiry
    assert await store.purge_expired(utc_now() + timedelta(minutes=30)) == 0
    assert await store.purge_expired(utc_now() + timedelta(hours=2)) == 2
