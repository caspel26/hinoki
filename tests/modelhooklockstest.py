"""Hooked writes that contend on a row lock never starve each other of threads."""

from __future__ import annotations

import asyncio
import os

import pytest

from hinoki.db import Database
from hinoki.orm import Model, field, use_database
from hinoki.orm.migrations import create_table_sql, table_state

POSTGRES = os.environ.get("HINOKI_TEST_DATABASE_URL")


class LockCounter(Model, table="hook_lock_counter"):
    id: int = field(primary_key=True)
    total: int = 0


class LockEntry(Model, table="hook_lock_entry"):
    id: int = field(primary_key=True)

    def before_save(self) -> None:
        LockCounter.update_where({"id": 1}, {"total": 1})  # locks the row

    def after_save(self) -> None:
        LockCounter.get(id=1)


@pytest.mark.skipif(POSTGRES is None, reason="HINOKI_TEST_DATABASE_URL is not set")
@pytest.mark.parametrize("writes", [14, 24])  # below and above the pool
async def test_writers_contending_on_a_row_finish(writes: int) -> None:
    assert POSTGRES is not None
    database = await Database.connect(POSTGRES, max_size=16, wait=30)
    try:
        for model in (LockCounter, LockEntry):
            await database.aexecute(f"DROP TABLE IF EXISTS {model.__table__}")
            await database.aexecute(
                create_table_sql(model.__table__, table_state(model), "postgres")
            )
        with use_database(database):
            await LockCounter(id=1).asave()
            async with asyncio.timeout(20):
                await asyncio.gather(
                    *(LockEntry(id=number).asave() for number in range(writes))
                )
            assert await LockEntry.all().acount() == writes
    finally:
        database.close()
