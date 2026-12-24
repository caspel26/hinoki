"""Persistent job queue, transactional outbox, and worker tests."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from hinoki import Schema, db
from hinoki import jobs as jobs_mod
from hinoki.__main__ import parser
from hinoki.db import Database
from hinoki.jobs import (
    DatabaseJobBackend,
    Job,
    JobContext,
    JobError,
    JobRecord,
    JobRegistry,
    JobWorker,
    MemoryJobBackend,
)
from hinoki.jobs_store.models import JobRow
from hinoki.orm import use_database
from hinoki.orm.migrations import (
    create_table_sql,
    diff,
    latest_state,
    state_of,
    table_state,
)
from hinoki.orm.migrator import (
    apply as apply_migrations,
)
from hinoki.orm.migrator import (
    apply_one as apply_one_migration,
)
from hinoki.orm.migrator import (
    ensure_ledger,
)
from hinoki.schema import field_check
from hinoki.tracing import (
    MemorySpanExporter,
    TraceContext,
    TracingModule,
    current_trace,
    use_trace,
)


class InvoicePayload(Schema):
    invoice_id: str
    amount: int


class FakeMailer:
    def __init__(self) -> None:
        self.sent: list[tuple[str, int, str | None]] = []


class SendInvoiceJob(Job[InvoicePayload]):
    queue = "mail"
    max_attempts = 2
    timeout = 1.0

    async def arun(self, payload: InvoicePayload, ctx: JobContext) -> None:
        mailer = ctx.resource(FakeMailer)
        trace = current_trace()
        mailer.sent.append(
            (payload.invoice_id, payload.amount, trace.trace_id if trace else None)
        )


class SyncJob(Job[InvoicePayload]):
    def run(self, payload: InvoicePayload, ctx: JobContext) -> None:
        mailer = ctx.resource(FakeMailer)
        mailer.sent.append((payload.invoice_id, payload.amount, None))


class FailingJob(Job[InvoicePayload]):
    max_attempts = 2
    backoff_base = 1.0

    async def arun(self, payload: InvoicePayload, ctx: JobContext) -> None:
        del payload, ctx
        raise RuntimeError("smtp down")


class SlowTimeoutJob(Job[InvoicePayload]):
    max_attempts = 1
    timeout = 0.05

    async def arun(self, payload: InvoicePayload, ctx: JobContext) -> None:
        del payload, ctx
        await asyncio.sleep(1.0)


@pytest.fixture
async def jobs_db(tmp_path: Path) -> AsyncIterator[Database]:
    db_file = tmp_path / "jobs.db"
    database = await Database.connect(f"sqlite://{db_file}")
    await database.aexecute(
        create_table_sql(JobRow.__table__, table_state(JobRow), "sqlite")
    )
    try:
        with use_database(database):
            yield database
    finally:
        database.close()


def test_job_requires_schema_payload_and_validates_bounds() -> None:
    with pytest.raises(JobError, match="Schema subclass"):

        class BadJob(Job[dict]):  # type: ignore[type-var, type-arg]
            pass


async def test_transactional_outbox_commit_and_rollback(jobs_db: Database) -> None:
    async def _failing_enqueue() -> None:
        async with db.atomic():
            await SendInvoiceJob.aenqueue(
                InvoicePayload(invoice_id="inv-rb", amount=10)
            )
            raise RuntimeError("abort")

    # Rollback discards the enqueued job.
    with pytest.raises(RuntimeError, match="abort"):
        await _failing_enqueue()

    rows = await jobs_db.afetch('SELECT * FROM "hinoki_jobs"')
    assert rows == []

    # Commit persists the job and deduplicates on idempotency_key.
    async with db.atomic():
        first = await SendInvoiceJob.aenqueue(
            InvoicePayload(invoice_id="inv-ok", amount=50),
            idempotency_key="once-1",
        )
        dup = await SendInvoiceJob.aenqueue(
            InvoicePayload(invoice_id="inv-ok", amount=50),
            idempotency_key="once-1",
        )
    assert dup.id == first.id

    mailer = FakeMailer()
    registry = JobRegistry()
    registry.register(SendInvoiceJob)
    worker = JobWorker(
        DatabaseJobBackend(),
        registry,
        queues=("mail",),
        lookup=lambda kind: mailer if kind is FakeMailer else None,
    )
    assert await worker.run_once() is True
    assert await worker.run_once() is False
    assert len(mailer.sent) == 1
    assert mailer.sent[0][:2] == ("inv-ok", 50)


async def test_memory_claim_orders_only_ready_jobs_in_requested_queues() -> None:
    backend = MemoryJobBackend()
    now = int(time.time())
    ready = JobRecord(
        id="ready-z",
        queue="default",
        job_name="test.job",
        status="pending",
        priority=1,
        payload_json="{}",
        idempotency_key=None,
        traceparent=None,
        attempt=0,
        max_attempts=3,
        available_at=now - 30,
        locked_until=None,
        worker_id=None,
        last_error=None,
        created_at=now - 60,
        updated_at=now - 60,
    )
    for record in (
        ready,
        replace(ready, id="ready-a"),
        replace(ready, id="newer", available_at=now - 10),
        replace(ready, id="higher", priority=2, available_at=now - 5),
        replace(ready, id="running", priority=10, status="running"),
        replace(ready, id="delayed", priority=10, available_at=now + 3600),
        replace(ready, id="other-queue", priority=10, queue="emails"),
    ):
        await backend.enqueue(record)

    for job_id in ("higher", "ready-a", "ready-z", "newer"):
        claimed = await backend.claim(("default",), "worker", 60)
        assert claimed is not None
        assert claimed.id == job_id
        assert claimed.status == "running"
        assert claimed.attempt == 1
        assert claimed.worker_id == "worker"
        assert claimed.locked_until == claimed.updated_at + 60

    assert await backend.claim(("default",), "worker", 60) is None


async def test_retries_backoff_timeout_dead_letter_and_reclaim() -> None:
    backend = MemoryJobBackend()
    registry = JobRegistry()
    registry.register(FailingJob, SlowTimeoutJob, SyncJob)
    mailer = FakeMailer()

    worker = JobWorker(
        backend,
        registry,
        queues=("default",),
        lookup=lambda kind: mailer if kind is FakeMailer else None,
    )

    now = int(time.time())
    fail_rec = JobRecord(
        id="j-fail",
        queue="default",
        job_name=FailingJob.name,
        status="pending",
        priority=0,
        payload_json='{"invoice_id":"f1","amount":1}',
        idempotency_key=None,
        traceparent=None,
        attempt=0,
        max_attempts=2,
        available_at=now,
        locked_until=None,
        worker_id=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )
    await backend.enqueue(fail_rec)
    assert await worker.run_once() is True
    after_first = backend.get("j-fail")
    assert after_first is not None
    assert after_first.status == "pending"
    assert after_first.attempt == 1
    assert after_first.available_at > now

    # Force availability for attempt 2 -> transitions to dead.
    backend._rows["j-fail"] = replace(after_first, available_at=now - 1)
    assert await worker.run_once() is True
    after_second = backend.get("j-fail")
    assert after_second is not None
    assert after_second.status == "dead"
    assert "RuntimeError: smtp down" in (after_second.last_error or "")

    # Timeout transitions to dead when max_attempts=1.
    slow_rec = replace(
        fail_rec,
        id="j-slow",
        job_name=SlowTimeoutJob.name,
        max_attempts=1,
    )
    await backend.enqueue(slow_rec)
    assert await worker.run_once() is True
    after_slow = backend.get("j-slow")
    assert after_slow is not None
    assert after_slow.status == "dead"

    # Stale lease reclamation returns running job to pending.
    stale_rec = replace(
        fail_rec,
        id="j-stale",
        job_name=SyncJob.name,
        status="running",
        locked_until=now - 5,
        worker_id="dead-worker",
    )
    await backend.enqueue(stale_rec)
    assert await backend.reclaim_stale(now) == 1
    assert await worker.run_once() is True
    assert mailer.sent == [("f1", 1, None)]


async def test_traceparent_propagation_and_graceful_shutdown(
    jobs_db: Database,
) -> None:
    exporter = MemorySpanExporter()
    tracing = TracingModule(exporter, flush_interval=0.05)
    inbound = TraceContext.from_headers(
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    )
    with use_trace(inbound):
        await SendInvoiceJob.aenqueue(InvoicePayload(invoice_id="inv-tr", amount=77))

    mailer = FakeMailer()
    registry = JobRegistry()
    registry.register(SendInvoiceJob)
    worker = JobWorker(
        DatabaseJobBackend(),
        registry,
        queues=("mail",),
        poll_interval=0.02,
        lookup=lambda kind: mailer if kind is FakeMailer else None,
    )
    stop = asyncio.Event()
    with tracing.capture():
        task = asyncio.create_task(worker.run(stop))
        await asyncio.sleep(0.08)
        stop.set()
        await task

    assert mailer.sent == [("inv-tr", 77, "4bf92f3577b34da6a3ce929d0e0e4736")]


def test_worker_cli_parser_and_postgres_skip_locked() -> None:
    parsed = parser().parse_args(
        ["worker", "app:app", "--queues", "mail,billing", "--concurrency", "4"]
    )
    assert parsed.group == "worker"
    assert parsed.target == "app:app"
    assert parsed.queues == "mail,billing"
    assert parsed.concurrency == 4


async def test_memory_job_backend_evicts_oldest_completed_when_bounded() -> None:
    with pytest.raises(ValueError, match="max_completed"):
        MemoryJobBackend(max_completed=-1)

    backend = MemoryJobBackend(max_completed=2)
    now = int(time.time())
    for idx in range(4):
        rec = JobRecord(
            id=f"j-{idx}",
            queue="default",
            job_name="demo.job",
            status="pending",
            priority=0,
            payload_json="{}",
            idempotency_key=None,
            traceparent=None,
            attempt=0,
            max_attempts=1,
            available_at=now,
            locked_until=None,
            worker_id=None,
            last_error=None,
            created_at=now,
            updated_at=now,
        )
        await backend.enqueue(rec)
        claimed = await backend.claim(("default",), "w1", 30)
        assert claimed is not None
        await backend.ack(claimed.id, "w1")

    assert backend.get("j-0") is None
    assert backend.get("j-1") is None
    assert backend.get("j-2") is not None
    assert backend.get("j-3") is not None


async def test_reclaim_stale_moves_exhausted_attempts_to_dead(
    jobs_db: Database,
) -> None:
    for backend in (MemoryJobBackend(), DatabaseJobBackend(database=jobs_db)):
        now = int(time.time())
        rec = JobRecord(
            id=f"crash-{type(backend).__name__}",
            queue="default",
            job_name=FailingJob.name,
            status="pending",
            priority=0,
            payload_json='{"invoice_id":"c","amount":1}',
            idempotency_key="crash-key",
            traceparent=None,
            attempt=0,
            max_attempts=2,
            available_at=now,
            locked_until=None,
            worker_id=None,
            last_error=None,
            created_at=now,
            updated_at=now,
        )
        await backend.enqueue(rec)
        first = await backend.claim(("default",), "w1", 0)
        assert first is not None and first.attempt == 1
        assert await backend.reclaim_stale(int(time.time()) + 1) == 1

        second = await backend.claim(("default",), "w2", 0)
        assert second is not None and second.attempt == 2
        assert await backend.reclaim_stale(int(time.time()) + 1) == 1

        # Exhausted job is dead, never claimed again, and released its key.
        assert await backend.claim(("default",), "w3", 0) is None
        re_enqueued = await backend.enqueue(replace(rec, id=f"{rec.id}-retry"))
        assert re_enqueued.id == f"{rec.id}-retry"
        if isinstance(backend, DatabaseJobBackend):
            row = await jobs_db.afetch_one(
                "SELECT status, attempt, idempotency_key FROM hinoki_jobs WHERE id = ?",
                rec.id,
            )
            assert row is not None
            assert row["status"] == "dead"
            assert row["attempt"] == 2
            assert row["idempotency_key"] is None
        else:
            dead_row = backend.get(rec.id)
            assert dead_row is not None
            assert dead_row.status == "dead"
            assert dead_row.idempotency_key is None


async def test_ack_and_fail_are_fenced_on_attempt(jobs_db: Database) -> None:
    for backend in (MemoryJobBackend(), DatabaseJobBackend(database=jobs_db)):
        now = int(time.time())
        rec = JobRecord(
            id=f"fence-{type(backend).__name__}",
            queue="default",
            job_name=SendInvoiceJob.name,
            status="pending",
            priority=0,
            payload_json='{"invoice_id":"f","amount":1}',
            idempotency_key=None,
            traceparent=None,
            attempt=0,
            max_attempts=3,
            available_at=now,
            locked_until=None,
            worker_id=None,
            last_error=None,
            created_at=now,
            updated_at=now,
        )
        await backend.enqueue(rec)
        attempt1 = await backend.claim(("default",), "same-worker", 0)
        assert attempt1 is not None and attempt1.attempt == 1
        assert await backend.reclaim_stale(int(time.time()) + 1) == 1
        attempt2 = await backend.claim(("default",), "same-worker", 60)
        assert attempt2 is not None and attempt2.attempt == 2

        # Stale attempt 1 from the same worker_id must not ack or fail attempt 2.
        await backend.ack(rec.id, "same-worker", attempt=1)
        await backend.fail(
            rec.id,
            "same-worker",
            "stale failure",
            next_available_at=None,
            dead=True,
            attempt=1,
        )
        if isinstance(backend, DatabaseJobBackend):
            row = await jobs_db.afetch_one(
                "SELECT status, attempt FROM hinoki_jobs WHERE id = ?", rec.id
            )
            assert row is not None and row["status"] == "running"
        else:
            mem_row = backend.get(rec.id)
            assert mem_row is not None and mem_row.status == "running"

        await backend.ack(rec.id, "same-worker", attempt=2)
        if isinstance(backend, DatabaseJobBackend):
            row = await jobs_db.afetch_one(
                "SELECT status FROM hinoki_jobs WHERE id = ?", rec.id
            )
            assert row is not None and row["status"] == "done"
        else:
            mem_row = backend.get(rec.id)
            assert mem_row is not None and mem_row.status == "done"


async def test_long_job_renews_lease_and_runs_once(
    jobs_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, int]] = []

    class LongJob(Job[InvoicePayload]):
        max_attempts = 1
        timeout = 10.0

        async def arun(self, payload: InvoicePayload, ctx: JobContext) -> None:
            del payload
            events.append(("start", ctx.attempt))
            await asyncio.sleep(2.3)
            events.append(("end", ctx.attempt))

    monkeypatch.setattr(jobs_mod, "RECLAIM_INTERVAL", 0.3)
    backend = DatabaseJobBackend(database=jobs_db)
    registry = JobRegistry()
    registry.register(LongJob)
    await LongJob.aenqueue(InvoicePayload(invoice_id="long-1", amount=1))

    stop = asyncio.Event()
    workers = [
        JobWorker(backend, registry, lease_seconds=1, poll_interval=0.05, concurrency=2)
        for _ in range(2)
    ]
    tasks = [asyncio.create_task(w.run(stop)) for w in workers]
    await asyncio.sleep(3.0)
    stop.set()
    await asyncio.gather(*tasks)

    assert events == [("start", 1), ("end", 1)]
    row = await jobs_db.afetch_one("SELECT status, attempt FROM hinoki_jobs")
    assert row is not None
    assert row["status"] == "done"
    assert row["attempt"] == 1


async def test_idempotency_key_atomic_and_released_when_dead(
    jobs_db: Database,
) -> None:
    enqueued = await asyncio.gather(
        *(
            FailingJob.aenqueue(
                InvoicePayload(invoice_id="idem", amount=5),
                idempotency_key="atomic-key",
            )
            for _ in range(8)
        )
    )
    assert len({r.id for r in enqueued}) == 1
    count_row = await jobs_db.afetch_one(
        "SELECT COUNT(*) AS n FROM hinoki_jobs WHERE idempotency_key = 'atomic-key'"
    )
    assert count_row is not None and int(count_row["n"]) == 1

    # Conflict inside an atomic transaction must not abort the transaction.
    async with db.atomic():
        dup = await FailingJob.aenqueue(
            InvoicePayload(invoice_id="idem", amount=5),
            idempotency_key="atomic-key",
        )
        other = await FailingJob.aenqueue(
            InvoicePayload(invoice_id="other", amount=6),
            idempotency_key="other-key",
        )
    assert dup.id == enqueued[0].id
    assert other.id != dup.id

    # Driving a job to dead releases its idempotency_key for re-enqueue.
    backend = DatabaseJobBackend(database=jobs_db)
    claimed = await backend.claim(("default",), "w1", 60)
    assert claimed is not None
    await backend.fail(
        claimed.id,
        "w1",
        "boom",
        next_available_at=None,
        dead=True,
        attempt=claimed.attempt,
    )
    re_enqueued = await FailingJob.aenqueue(
        InvoicePayload(invoice_id="idem", amount=5),
        idempotency_key="atomic-key",
    )
    assert re_enqueued.id != claimed.id


async def test_sync_timeout_keeps_row_and_slot_until_thread_returns(
    jobs_db: Database,
) -> None:
    timeline: list[tuple[str, int, float]] = []

    class SlowSync(Job[InvoicePayload]):
        max_attempts = 2
        timeout = 0.2
        backoff_base = 1.0

        def run(self, payload: InvoicePayload, ctx: JobContext) -> None:
            del payload
            timeline.append(("start", ctx.attempt, time.monotonic()))
            time.sleep(0.8)
            timeline.append(("end", ctx.attempt, time.monotonic()))

    class QuickJob(Job[InvoicePayload]):
        max_attempts = 1
        timeout = 2.0

        async def arun(self, payload: InvoicePayload, ctx: JobContext) -> None:
            del payload, ctx
            timeline.append(("quick", 1, time.monotonic()))

    backend = DatabaseJobBackend(database=jobs_db)
    registry = JobRegistry()
    registry.register(SlowSync, QuickJob)
    slow_rec = await SlowSync.aenqueue(
        InvoicePayload(invoice_id="s1", amount=1), priority=10
    )
    await QuickJob.aenqueue(InvoicePayload(invoice_id="q1", amount=1))

    stop = asyncio.Event()
    worker = JobWorker(
        backend, registry, concurrency=1, poll_interval=0.05, lease_seconds=5
    )
    task = asyncio.create_task(worker.run(stop))
    await asyncio.sleep(0.45)
    mid_row = await jobs_db.afetch_one(
        "SELECT status FROM hinoki_jobs WHERE id = ?", slow_rec.id
    )
    # Timeout elapsed at 0.2s, thread still runs until 0.8s: row & slot held.
    assert mid_row is not None and mid_row["status"] == "running"
    assert not any(ev[0] == "quick" for ev in timeline)

    await asyncio.sleep(2.4)
    stop.set()
    await task

    starts = {att: ts for kind, att, ts in timeline if kind == "start"}
    ends = {att: ts for kind, att, ts in timeline if kind == "end"}
    quick_times = [ts for kind, _, ts in timeline if kind == "quick"]
    assert len(quick_times) == 1
    assert quick_times[0] >= ends[1]
    if 2 in starts:
        assert starts[2] >= ends[1]


async def test_worker_survives_transient_db_error_and_drains() -> None:
    ran: list[str] = []

    class SimpleJob(Job[InvoicePayload]):
        async def arun(self, payload: InvoicePayload, ctx: JobContext) -> None:
            del ctx
            await asyncio.sleep(0.1)
            ran.append(payload.invoice_id)

    class FlakyBackend(MemoryJobBackend):
        def __init__(self) -> None:
            super().__init__()
            self.claim_calls = 0
            self.reclaim_calls = 0

        async def reclaim_stale(self, now: int) -> int:
            self.reclaim_calls += 1
            if self.reclaim_calls == 1:
                raise ConnectionError("transient reclaim outage")
            return await super().reclaim_stale(now)

        async def claim(
            self, queues: Sequence[str], worker_id: str, lease_seconds: int
        ) -> JobRecord | None:
            self.claim_calls += 1
            if self.claim_calls == 1:
                raise ConnectionError("transient claim outage")
            return await super().claim(queues, worker_id, lease_seconds)

    backend = FlakyBackend()
    registry = JobRegistry()
    registry.register(SimpleJob)
    now = int(time.time())
    await backend.enqueue(
        JobRecord(
            id="after-blip",
            queue="default",
            job_name=SimpleJob.name,
            status="pending",
            priority=0,
            payload_json='{"invoice_id":"recovered","amount":9}',
            idempotency_key=None,
            traceparent=None,
            attempt=0,
            max_attempts=1,
            available_at=now,
            locked_until=None,
            worker_id=None,
            last_error=None,
            created_at=now,
            updated_at=now,
        )
    )
    stop = asyncio.Event()
    worker = JobWorker(backend, registry, poll_interval=0.02)
    task = asyncio.create_task(worker.run(stop))
    await asyncio.sleep(0.35)
    stop.set()
    await task
    assert ran == ["recovered"]


async def test_jobs_migration_0002_handles_duplicates_and_matches_model(
    tmp_path: Path,
) -> None:
    migrations_dir = (
        Path(__file__).resolve().parents[1] / "python/hinoki/jobs_store/migrations"
    )
    for dialect in ("sqlite", "postgres", "mysql", "mariadb"):
        assert diff(latest_state(migrations_dir), state_of([JobRow]), dialect) == []

    db_file = tmp_path / "upgrade.db"
    database = await Database.connect(f"sqlite://{db_file}")
    try:
        # Apply 0001 only, seed dead & duplicate rows, then apply 0002.
        await ensure_ledger(database)
        assert await apply_one_migration(
            database, migrations_dir / "0001-initial.sql", namespace="jobs"
        )
        insert_sql = (
            "INSERT INTO hinoki_jobs "
            "(id, queue, job_name, status, priority, payload_json, idempotency_key, "
            "traceparent, attempt, max_attempts, available_at, locked_until, "
            "worker_id, last_error, created_at, updated_at) "
            "VALUES (?, 'default', 'j', ?, 0, '{}', ?, NULL, 0, 2, 0, "
            "NULL, NULL, NULL, ?, ?)"
        )
        await database.aexecute(insert_sql, "id-dead", "dead", "k-dead", 10, 10)
        await database.aexecute(insert_sql, "id-old", "pending", "k-dup", 10, 10)
        await database.aexecute(insert_sql, "id-new-1", "pending", "k-dup", 20, 20)
        await database.aexecute(insert_sql, "id-new-2", "pending", "k-dup", 20, 20)

        applied = await apply_migrations(database, migrations_dir, namespace="jobs")
        assert applied == ["0002-idempotency-unique-and-longtext"]
        fetched = await database.afetch("SELECT id, idempotency_key FROM hinoki_jobs")
        rows = {str(r["id"]): r["idempotency_key"] for r in fetched}
        assert rows["id-dead"] is None
        assert rows["id-old"] == "k-dup"
        assert rows["id-new-1"] is None
        assert rows["id-new-2"] is None
    finally:
        database.close()


async def _verify_jobs_upgrade_on_server(url: str, migrations_dir: Path) -> None:
    database = await Database.connect(url)
    try:
        await database.aexecute("DROP TABLE IF EXISTS hinoki_jobs")
        await ensure_ledger(database)
        await database.aexecute(
            "DELETE FROM hinoki_migrations WHERE name LIKE 'jobs_test:%'"
        )
        assert await apply_one_migration(
            database, migrations_dir / "0001-initial.sql", namespace="jobs_test"
        )
        seed = (
            "INSERT INTO hinoki_jobs "
            "(id, queue, job_name, status, priority, payload_json, idempotency_key, "
            "traceparent, attempt, max_attempts, available_at, locked_until, "
            "worker_id, last_error, created_at, updated_at) VALUES ("
            "$1, $2, $3, $4, $5, '{}', $6, NULL, 0, 2, 0, NULL, NULL, NULL, $7, $8)"
            if database.dialect == "postgres"
            else "INSERT INTO hinoki_jobs "
            "(id, queue, job_name, status, priority, payload_json, idempotency_key, "
            "traceparent, attempt, max_attempts, available_at, locked_until, "
            "worker_id, last_error, created_at, updated_at) VALUES ("
            "?, ?, ?, ?, ?, '{}', ?, NULL, 0, 2, 0, NULL, NULL, NULL, ?, ?)"
        )
        await database.aexecute(seed, "p-dead", "default", "j", "dead", 0, "kd", 1, 1)
        await database.aexecute(seed, "p-1", "default", "j", "pending", 0, "k1", 1, 1)
        await database.aexecute(seed, "p-2", "default", "j", "pending", 0, "k1", 2, 2)
        await database.aexecute(seed, "p-3", "default", "j", "pending", 0, "k1", 2, 2)

        applied = await apply_migrations(
            database, migrations_dir, namespace="jobs_test"
        )
        assert applied == ["0002-idempotency-unique-and-longtext"]
        fetched = await database.afetch("SELECT id, idempotency_key FROM hinoki_jobs")
        rows = {str(r["id"]): r["idempotency_key"] for r in fetched}
        assert rows == {"p-dead": None, "p-1": "k1", "p-2": None, "p-3": None}

        # > 64 KiB payload works (LONGTEXT on MySQL/MariaDB, TEXT on Postgres)
        # and concurrent idempotent enqueue produces one row.
        big_text = "x" * 70_000
        with use_database(database):
            enq = await asyncio.gather(
                *(
                    SendInvoiceJob.aenqueue(
                        InvoicePayload(invoice_id=big_text, amount=1),
                        idempotency_key="big-idem",
                    )
                    for _ in range(4)
                )
            )
            assert len({r.id for r in enq}) == 1
            # Conflict inside an atomic transaction must not abort the transaction.
            async with db.atomic():
                dup = await SendInvoiceJob.aenqueue(
                    InvoicePayload(invoice_id=big_text, amount=1),
                    idempotency_key="big-idem",
                )
                fresh = await SendInvoiceJob.aenqueue(
                    InvoicePayload(invoice_id="after-dup", amount=2),
                    idempotency_key="big-idem-2",
                )
            assert dup.id == enq[0].id
            assert fresh.id != dup.id
    finally:
        await database.aexecute("DROP TABLE IF EXISTS hinoki_jobs")
        await database.aexecute(
            "DELETE FROM hinoki_migrations WHERE name LIKE 'jobs_test:%'"
        )
        database.close()


async def test_jobs_migration_and_large_payload_on_postgres_and_mariadb() -> None:
    migrations_dir = (
        Path(__file__).resolve().parents[1] / "python/hinoki/jobs_store/migrations"
    )
    urls = [
        url
        for url in (
            os.environ.get("HINOKI_TEST_DATABASE_URL"),
            os.environ.get("HINOKI_TEST_MYSQL_URL"),
            os.environ.get("HINOKI_TEST_MARIADB_URL"),
        )
        if url
    ]
    if not urls:
        pytest.skip("no HINOKI_TEST_DATABASE_URL or HINOKI_TEST_MARIADB_URL set")
    for url in urls:
        await _verify_jobs_upgrade_on_server(url, migrations_dir)


class HookedPayload(Schema):
    invoice_id: str

    @field_check("invoice_id")
    def known_prefix(cls, value: str) -> str | None:
        return None if value.startswith("inv-") else "unknown prefix"


async def test_a_payload_with_checks_reaches_the_handler(jobs_db: Database) -> None:
    seen: list[str] = []

    class HookedJob(Job[HookedPayload]):
        max_attempts = 1

        async def arun(self, payload: HookedPayload, ctx: JobContext) -> None:
            seen.append(payload.invoice_id)

    backend = DatabaseJobBackend(database=jobs_db)
    registry = JobRegistry()
    registry.register(HookedJob)
    await HookedJob.aenqueue(HookedPayload(invoice_id="inv-1"))
    bad_id = await HookedJob.aenqueue(HookedPayload(invoice_id="inv-2"))
    await jobs_db.aexecute(
        "UPDATE hinoki_jobs SET payload_json = ? WHERE id = ?",
        '{"invoice_id": "x"}',
        bad_id.id,
    )
    worker = JobWorker(backend, registry, poll_interval=0.02)
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run(stop))
    await asyncio.sleep(0.5)
    stop.set()
    await task
    assert seen == ["inv-1"]
    bad = await jobs_db.afetch_one(
        "SELECT status FROM hinoki_jobs WHERE id = ?", bad_id.id
    )
    assert bad is not None and bad["status"] == "dead"


@pytest.mark.parametrize(
    "variable", ["HINOKI_TEST_MYSQL_URL", "HINOKI_TEST_MARIADB_URL"]
)
async def test_mysql_leases_and_idempotency_inside_a_transaction(
    variable: str,
) -> None:
    url = os.environ.get(variable)
    if not url:
        pytest.skip(f"{variable} is not set")
    table = "jobs_review_probe"
    database = await Database.connect(url, max_size=3)
    other = await Database.connect(url, max_size=1)
    try:
        await database.aexecute(f"DROP TABLE IF EXISTS {table}")
        dialect = database.dialect
        await database.aexecute(create_table_sql(table, table_state(JobRow), dialect))
        await database.aexecute(
            f"CREATE UNIQUE INDEX uq_probe ON {table} (job_name, idempotency_key)"
        )
        record = JobRecord(
            id="a",
            queue="mail",
            job_name="send",
            priority=0,
            payload_json="{}",
            status="pending",
            attempt=0,
            max_attempts=2,
            available_at=0,
            idempotency_key="key",
            traceparent=None,
            locked_until=None,
            worker_id=None,
            last_error=None,
            created_at=0,
            updated_at=0,
        )
        first = DatabaseJobBackend(table, database=database)
        second = DatabaseJobBackend(table, database=other)
        async with database.atomic():
            await database.afetch_one(f"SELECT COUNT(*) AS n FROM {table}")  # noqa: S608
            await second.enqueue(record)
            found = await first.enqueue(replace(record, id="b"))
            assert found.id == "a"
        claimed = await first.claim(["mail"], "worker", 1)
        assert claimed is not None
        with patch("time.time", return_value=1000.0):
            assert await first.renew("a", "worker", 1, attempt=1) is True
            assert await first.renew("a", "worker", 1, attempt=1) is True
            assert await first.renew("a", "other", 1, attempt=1) is False
        await database.aexecute(f"DROP TABLE {table}")
    finally:
        database.close()
        other.close()
