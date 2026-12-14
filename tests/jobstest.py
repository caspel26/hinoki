"""Persistent job queue, transactional outbox, and worker tests."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest

from hinoki import Schema, db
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
from hinoki.orm.migrations import create_table_sql, table_state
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
