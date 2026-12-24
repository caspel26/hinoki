"""Tests for ``Database.after_commit(..., on_error=...)`` error handling."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest

from hinoki.db import Database


async def _sqlite_db(tmp_path: Path, name: str = "test.sqlite3") -> Database:
    database = await Database.connect(f"sqlite://{tmp_path / name}", max_size=1)
    await database.aexecute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
    return database


async def test_after_commit_default_logs_and_runs_remaining_callbacks(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    database = await _sqlite_db(tmp_path)
    ran: list[str] = []

    def fail() -> None:
        raise RuntimeError("boom")

    try:
        with caplog.at_level(logging.ERROR, logger="hinoki.db"):
            async with database.atomic():
                await database.aexecute("INSERT INTO items (id, name) VALUES (1, 'a')")
                database.after_commit(fail)
                database.after_commit(lambda: ran.append("second"))

        assert ran == ["second"]
        rows = await database.afetch("SELECT name FROM items")
        assert rows == [{"name": "a"}]
        assert "an after_commit callback failed" in caplog.text
    finally:
        database.close()


async def test_after_commit_sync_on_error_receives_exception(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    database = await _sqlite_db(tmp_path)
    seen: list[BaseException] = []
    ran: list[str] = []

    def fail() -> None:
        raise ValueError("cache down")

    try:
        with caplog.at_level(logging.ERROR, logger="hinoki.db"):
            async with database.atomic():
                await database.aexecute("INSERT INTO items (id, name) VALUES (1, 'a')")
                database.after_commit(fail, on_error=seen.append)
                database.after_commit(lambda: ran.append("after"))

        assert len(seen) == 1
        assert isinstance(seen[0], ValueError)
        assert str(seen[0]) == "cache down"
        assert ran == ["after"]
        assert await database.afetch("SELECT name FROM items") == [{"name": "a"}]
        assert "an after_commit callback failed" in caplog.text
    finally:
        database.close()


async def test_after_commit_async_on_error_is_awaited(tmp_path: Path) -> None:
    database = await _sqlite_db(tmp_path)
    seen: list[str] = []

    async def fail_async() -> None:
        raise RuntimeError("publish failed")

    async def handle(exc: BaseException) -> None:
        seen.append(f"handled:{exc}")

    try:
        async with database.atomic():
            await database.aexecute("INSERT INTO items (id, name) VALUES (1, 'a')")
            database.after_commit(fail_async, on_error=handle)

        assert seen == ["handled:publish failed"]
        assert await database.afetch("SELECT name FROM items") == [{"name": "a"}]
    finally:
        database.close()


async def test_after_commit_failing_on_error_is_logged_and_isolated(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    database = await _sqlite_db(tmp_path)
    ran: list[str] = []

    def fail() -> None:
        raise RuntimeError("primary failure")

    async def broken_handler(_exc: BaseException) -> None:
        raise OSError("metrics sink down")

    try:
        with caplog.at_level(logging.ERROR, logger="hinoki.db"):
            async with database.atomic():
                await database.aexecute("INSERT INTO items (id, name) VALUES (1, 'a')")
                database.after_commit(fail, on_error=broken_handler)
                database.after_commit(lambda: ran.append("still-runs"))

        assert ran == ["still-runs"]
        assert await database.afetch("SELECT name FROM items") == [{"name": "a"}]
        assert "an after_commit callback failed" in caplog.text
        assert "an after_commit on_error handler failed" in caplog.text
    finally:
        database.close()


async def test_after_commit_on_error_dropped_on_savepoint_rollback(
    tmp_path: Path,
) -> None:
    database = await _sqlite_db(tmp_path)
    called: list[str] = []

    def fail() -> None:
        called.append("callback")
        raise RuntimeError("should not run")

    try:
        async with database.atomic():
            await database.aexecute("INSERT INTO items (id, name) VALUES (1, 'outer')")
            try:
                async with database.atomic():
                    database.after_commit(
                        fail, on_error=lambda _exc: called.append("on_error")
                    )
                    raise RuntimeError("rollback savepoint")
            except RuntimeError:
                pass

        assert called == []
        assert await database.afetch("SELECT name FROM items") == [{"name": "outer"}]
    finally:
        database.close()


async def test_after_commit_that_exits_is_logged_and_the_rest_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The write is committed: the caller must not be told that it failed."""
    database = await _sqlite_db(tmp_path)
    ran: list[str] = []

    def leave(_error: object = None) -> None:
        raise SystemExit(3)

    try:
        with caplog.at_level(logging.ERROR, logger="hinoki.db"):
            async with database.atomic():
                await database.aexecute("INSERT INTO items (id, name) VALUES (1, 'a')")
                database.after_commit(leave, on_error=leave)
                database.after_commit(lambda: ran.append("second"))

        assert ran == ["second"]
        assert "an after_commit callback failed" in caplog.text
        assert "an after_commit on_error handler failed" in caplog.text
    finally:
        database.close()


async def test_after_commit_that_cancels_itself_is_logged_and_the_rest_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    database = await _sqlite_db(tmp_path)
    ran: list[str] = []

    async def await_a_cancelled_child(_error: object = None) -> None:
        child = asyncio.ensure_future(asyncio.sleep(30))
        await asyncio.sleep(0)
        child.cancel()
        await child

    try:
        with caplog.at_level(logging.ERROR, logger="hinoki.db"):
            async with database.atomic():
                await database.aexecute("INSERT INTO items (id, name) VALUES (1, 'a')")
                database.after_commit(
                    await_a_cancelled_child, on_error=await_a_cancelled_child
                )
                database.after_commit(lambda: ran.append("second"))

        assert ran == ["second"]
        assert "an after_commit callback failed" in caplog.text
        assert "an after_commit on_error handler failed" in caplog.text
    finally:
        database.close()


async def test_a_cancelled_caller_stops_the_after_commit_callbacks(
    tmp_path: Path,
) -> None:
    database = await _sqlite_db(tmp_path)
    ran: list[str] = []
    waiting = asyncio.Event()

    async def wait() -> None:
        waiting.set()
        await asyncio.sleep(30)

    async def write() -> None:
        async with database.atomic():
            await database.aexecute("INSERT INTO items (id, name) VALUES (1, 'a')")
            database.after_commit(wait)
            database.after_commit(lambda: ran.append("second"))

    try:
        task = asyncio.ensure_future(write())
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ran == []
        assert await database.afetch("SELECT name FROM items") == [{"name": "a"}]
    finally:
        database.close()
