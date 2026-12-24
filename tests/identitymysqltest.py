"""Case-sensitive outbox and session identity on MySQL and MariaDB."""

import os
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import pytest

from hinoki.db import Database
from hinoki.mailqueue import EmailQueue
from hinoki.orm.migrations import dialect_file, migration_files, statements
from hinoki.sessions import migrations_path
from tests.mailqueuetest import MIGRATION, hello


@pytest.fixture(params=["HINOKI_TEST_MYSQL_URL", "HINOKI_TEST_MARIADB_URL"])
async def stores(
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple[Database, str, str, str]]:
    url = os.getenv(request.param)
    if not url:
        pytest.skip(f"{request.param} is not set")
    db = await Database.connect(url)
    outbox, sessions = "out_" + uuid4().hex[:12], "sess_" + uuid4().hex
    try:
        await install(db, MIGRATION.parent, "hinoki_email_outbox", outbox)
        await install(db, migrations_path(), "hinoki_sessions", sessions)
        yield db, url, outbox, sessions
    finally:
        await db.aexecute(f"DROP TABLE IF EXISTS {outbox}, {sessions}")
        db.close()


async def install(db: Database, directory: Path, original: str, table: str) -> None:
    for path in migration_files(directory):
        sql = dialect_file(path, db.dialect).read_text(encoding="utf-8")
        for statement in statements(sql):
            await db.aexecute(statement.replace(original, table))


async def test_queue_key_case(stores: tuple[Database, str, str, str]) -> None:
    db, _, table, _ = stores
    queue = EmailQueue(table=table, database=db)
    first = await queue.aenqueue(hello(), idempotency_key="invite:aB")
    second = await queue.aenqueue(hello(), idempotency_key="invite:ab")
    assert first.id != second.id


async def test_subject_revocation_case(stores: tuple[Database, str, str, str]) -> None:
    db, _, _, table = stores
    for subject in ("aB", "ab"):
        await db.aexecute(
            f"INSERT INTO {table} VALUES (?, '', '', '', '', '', ?, 0)",  # noqa: S608
            uuid4().hex[:12],
            subject,
        )
    assert (
        await db.aexecute(f"UPDATE {table} SET revoked = 1 WHERE subject = ?", "ab")  # noqa: S608
        == 1
    )


async def test_queue_rereads_winning_insert(
    stores: tuple[Database, str, str, str],
) -> None:
    db, url, table, _ = stores
    other = await Database.connect(url)
    try:
        async with db.atomic():
            await db.afetch_one(f"SELECT COUNT(*) AS n FROM {table}")  # noqa: S608
            won = await EmailQueue(database=other, table=table).aenqueue(
                hello(), idempotency_key="race"
            )
            lost = await EmailQueue(database=db, table=table).aenqueue(
                hello(), idempotency_key="race"
            )
            assert won.id == lost.id
    finally:
        other.close()
