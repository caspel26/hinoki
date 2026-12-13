"""``disposable_postgres`` gives each test its own empty, migrated database."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hinoki.db import Database
from hinoki.testing import PostgresUnavailable, disposable_postgres

URL = os.environ.get("HINOKI_TEST_DATABASE_URL", "")
needs_postgres = pytest.mark.skipif(
    not URL.startswith(("postgres://", "postgresql://")),
    reason="HINOKI_TEST_DATABASE_URL is not a PostgreSQL database",
)


async def test_a_missing_or_foreign_url_is_reported() -> None:
    with pytest.raises(PostgresUnavailable):
        async with disposable_postgres("sqlite:///tmp/x.sqlite3"):
            pass


@needs_postgres
async def test_each_block_gets_a_fresh_database_that_is_dropped_after() -> None:
    async with disposable_postgres() as first:
        database = await Database.connect(first, max_size=1)
        await database.aexecute("CREATE TABLE seen (id integer)")
        await database.aexecute("INSERT INTO seen VALUES (1)")
        database.close()
        async with disposable_postgres() as second:
            other = await Database.connect(second, max_size=1)
            tables = await other.afetch(
                "SELECT 1 FROM information_schema.tables WHERE table_name = 'seen'"
            )
            other.close()
            assert second != first and tables == []
    server = await Database.connect(URL, max_size=1)
    name = first.rsplit("/", 1)[1]
    left = await server.afetch("SELECT 1 FROM pg_database WHERE datname = $1", name)
    server.close()
    assert left == []


@needs_postgres
async def test_migrations_are_applied_to_the_fresh_database() -> None:
    migrations = (
        Path(__file__).parents[1] / "examples/notes/notes/apps/notes/migrations"
    )
    async with disposable_postgres(migrations=migrations) as url:
        database = await Database.connect(url, max_size=1)
        tables = await database.afetch(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'"
        )
        database.close()
    assert tables
