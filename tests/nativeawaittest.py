"""Native awaitables resolve on the loop thread, whatever the loop does."""

import asyncio
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from hinoki.db import Database, DatabaseError, UniqueViolation


async def open_db(
    tmp_path: Path,
    name: str = "native.sqlite3",
    *,
    max_size: int = 4,
    wait: float = 5,
) -> Database:
    db = await Database.connect(
        f"sqlite://{tmp_path / name}", max_size=max_size, wait=wait
    )
    await db.aexecute("create table t (id integer primary key, v text unique)")
    return db


async def test_many_concurrent_calls_all_resolve(tmp_path: Path) -> None:
    # SQLite serializes writes; queue the burst on one connection instead of
    # making several connections contend for the single writer lock.
    db = await open_db(tmp_path, max_size=1, wait=30)
    await asyncio.gather(
        *(db.aexecute("insert into t (v) values (?)", str(n)) for n in range(500))
    )
    rows = await asyncio.gather(
        *(db.afetch("select v from t where v = ?", str(n)) for n in range(500))
    )
    assert [r[0]["v"] for r in rows] == [str(n) for n in range(500)]
    db.close()


async def test_error_keeps_class_and_details(tmp_path: Path) -> None:
    db = await open_db(tmp_path)
    await db.aexecute("insert into t (v) values (?)", "a")
    with pytest.raises(UniqueViolation) as raised:
        await db.aexecute("insert into t (v) values (?)", "a")
    assert isinstance(raised.value, DatabaseError)
    db.close()


async def test_cancelled_call_leaves_the_pool_usable(tmp_path: Path) -> None:
    db = await open_db(tmp_path)
    for _ in range(50):
        task = asyncio.ensure_future(db.afetch("select 1 as x"))
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert (await db.afetch("select 2 as x"))[0]["x"] == 2
    db.close()


async def fail_in_transaction(db: Database) -> None:
    async with db.atomic():
        await db.aexecute("insert into t (v) values (?)", "gone")
        raise RuntimeError


async def test_transaction_commit_and_rollback(tmp_path: Path) -> None:
    db = await open_db(tmp_path)
    async with db.atomic():
        await db.aexecute("insert into t (v) values (?)", "kept")
    with pytest.raises(RuntimeError):
        await fail_in_transaction(db)
    assert [r["v"] for r in await db.afetch("select v from t")] == ["kept"]
    db.close()


def test_many_sequential_loops(tmp_path: Path) -> None:
    async def one(n: int) -> int:
        db = await open_db(tmp_path, f"loop{n}.sqlite3")
        try:
            return int((await db.afetch("select 7 as x"))[0]["x"])
        finally:
            db.close()

    assert [asyncio.run(one(n)) for n in range(30)] == [7] * 30


def test_two_loops_in_two_threads(tmp_path: Path) -> None:
    results: dict[int, int] = {}

    async def one(n: int) -> None:
        db = await open_db(tmp_path, f"thread{n}.sqlite3")
        rows = await asyncio.gather(
            *(db.afetch("select ? as x", n) for _ in range(200))
        )
        results[n] = sum(r[0]["x"] for r in rows)
        db.close()

    threads = [threading.Thread(target=asyncio.run, args=(one(n),)) for n in (1, 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == {1: 200, 2: 400}


def test_loop_closed_with_calls_pending(tmp_path: Path) -> None:
    pending: list[asyncio.Future[object]] = []

    async def start() -> Database:
        db = await open_db(tmp_path, "pending.sqlite3")
        pending.extend(
            asyncio.ensure_future(db.afetch("select 1 as x")) for _ in range(20)
        )
        return db

    loop = asyncio.new_event_loop()
    db = loop.run_until_complete(start())
    loop.close()
    db.close()

    async def again() -> int:
        fresh = await open_db(tmp_path, "after.sqlite3")
        return int((await fresh.afetch("select 3 as x"))[0]["x"])

    assert asyncio.run(again()) == 3


def test_loop_without_add_reader_uses_the_fallback(tmp_path: Path) -> None:
    class NoReader(asyncio.SelectorEventLoop):
        def add_reader(self, *args: object) -> None:
            raise NotImplementedError

    async def run() -> int:
        db = await open_db(tmp_path, "fallback.sqlite3")
        rows = await asyncio.gather(*(db.afetch("select 5 as x") for _ in range(50)))
        db.close()
        return sum(r[0]["x"] for r in rows)

    loop = NoReader()
    try:
        assert loop.run_until_complete(run()) == 250
    finally:
        loop.close()


SLOW = (
    "with recursive c(n) as (select 1 union all select n + 1 from c where n < 3000000) "
    "select count(*) as n from c"
)


def test_suspended_loop_keeps_its_pending_call(tmp_path: Path) -> None:
    first, second = asyncio.new_event_loop(), asyncio.new_event_loop()
    try:
        db = first.run_until_complete(open_db(tmp_path, "suspended.sqlite3"))
        slow = first.create_task(db.afetch(SLOW))
        first.run_until_complete(asyncio.sleep(0))
        assert second.run_until_complete(db.afetch("select 1 as x"))[0]["x"] == 1
        done = first.run_until_complete(asyncio.wait_for(slow, 20))
        assert done[0]["n"] == 3000000
        db.close()
    finally:
        first.close()
        second.close()


def test_cancel_on_one_loop_leaves_the_other_loop_alone(tmp_path: Path) -> None:
    first, second = asyncio.new_event_loop(), asyncio.new_event_loop()
    try:
        db = first.run_until_complete(open_db(tmp_path, "cancel.sqlite3"))
        old = first.create_task(db.afetch(SLOW))
        first.run_until_complete(asyncio.sleep(0))
        other = second.create_task(db.afetch(SLOW))
        second.run_until_complete(asyncio.sleep(0))
        old.cancel()
        first.run_until_complete(asyncio.gather(old, return_exceptions=True))
        rows = second.run_until_complete(asyncio.wait_for(other, 20))
        assert rows[0]["n"] == 3000000
        db.close()
    finally:
        first.close()
        second.close()


def test_late_result_after_the_loop_is_gone_does_not_kill_the_process(
    tmp_path: Path,
) -> None:
    script = f"""
import asyncio, signal, threading
from hinoki.db import Database
signal.signal(signal.SIGPIPE, signal.SIG_DFL)
async def work():
    db = await Database.connect("sqlite://{tmp_path / "sigpipe.sqlite3"}", max_size=2)
    asyncio.ensure_future(db.afetch({SLOW!r}))
    await asyncio.sleep(0)
thread = threading.Thread(target=asyncio.run, args=(work(),))
thread.start()
thread.join()
import time; time.sleep(1)
print("alive")
"""
    done = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "alive" in done.stdout
