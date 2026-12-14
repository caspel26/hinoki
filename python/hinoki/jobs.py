"""Persistent job queue with transactional outbox and bounded worker."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import signal
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import (
    Any,
    ClassVar,
    Protocol,
    TypeVar,
    get_args,
    get_origin,
)
from uuid import uuid4

from hinoki import core
from hinoki.blocking import run_sync
from hinoki.db import Database
from hinoki.modules import Module, ModuleContext
from hinoki.orm.context import current_database
from hinoki.runtime.executor import SyncExecutor
from hinoki.schema import Schema, encode
from hinoki.tracing import TraceContext, current_trace, start_span, use_trace

__all__ = [
    "DatabaseJobBackend",
    "Job",
    "JobBackend",
    "JobContext",
    "JobError",
    "JobRecord",
    "JobRegistry",
    "JobWorker",
    "JobsModule",
    "MemoryJobBackend",
]

log = logging.getLogger("hinoki.jobs")

R = TypeVar("R")

MAX_ERROR_CHARS = 2000
DEFAULT_LEASE_SECONDS = 300
RECLAIM_INTERVAL = 10.0
_JOB_BACKEND_VAR: ContextVar[JobBackend | None] = ContextVar(
    "hinoki_job_backend", default=None
)


class JobError(Exception):
    """Raised on invalid job definitions, registration, or dispatch."""


@dataclass(frozen=True, slots=True)
class JobRecord:
    """One persistent job row."""

    id: str
    queue: str
    job_name: str
    status: str
    priority: int
    payload_json: str
    idempotency_key: str | None
    traceparent: str | None
    attempt: int
    max_attempts: int
    available_at: int
    locked_until: int | None
    worker_id: str | None
    last_error: str | None
    created_at: int
    updated_at: int


@dataclass(frozen=True, slots=True)
class JobContext:
    """Execution context handed to ``Job.arun`` or ``Job.run``."""

    job_id: str
    queue: str
    attempt: int
    max_attempts: int
    trace: TraceContext | None
    lookup: Callable[[type[Any]], Any]

    def resource(self, kind: type[R]) -> R:
        """Return a worker-owned resource registered by an application Module."""
        found: R = self.lookup(kind)
        return found


class JobBackend(Protocol):
    """Storage protocol for persistent job queues (database today, Redis-ready)."""

    async def enqueue(self, record: JobRecord) -> JobRecord: ...

    async def claim(
        self, queues: Sequence[str], worker_id: str, lease_seconds: int
    ) -> JobRecord | None: ...

    async def ack(self, job_id: str, worker_id: str) -> None: ...

    async def fail(
        self,
        job_id: str,
        worker_id: str,
        error: str,
        *,
        next_available_at: int | None,
        dead: bool,
    ) -> None: ...

    async def reclaim_stale(self, now: int) -> int: ...


def _extract_payload_type(cls: type[Any]) -> type[Schema]:
    for base in getattr(cls, "__orig_bases__", ()):
        if get_origin(base) is Job:
            args = get_args(base)
            if (
                len(args) == 1
                and isinstance(args[0], type)
                and issubclass(args[0], Schema)
            ):
                return args[0]
    raise JobError(
        f"{cls.__name__} must inherit from Job[PayloadSchema] with a Schema subclass"
    )


class Job[P: Schema]:
    """Base class for Schema-typed background jobs."""

    queue: ClassVar[str] = "default"
    max_attempts: ClassVar[int] = 5
    timeout: ClassVar[float] = 60.0
    backoff_base: ClassVar[float] = 2.0
    backoff_max: ClassVar[float] = 300.0
    payload_type: ClassVar[type[Schema]]
    name: ClassVar[str]

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        cls.payload_type = _extract_payload_type(cls)
        if "name" not in cls.__dict__:
            cls.name = f"{cls.__module__}.{cls.__qualname__}"
        if cls.max_attempts < 1:
            raise JobError(f"{cls.__name__}: max_attempts must be >= 1")
        if cls.timeout <= 0:
            raise JobError(f"{cls.__name__}: timeout must be positive")

    async def arun(self, payload: P, ctx: JobContext) -> None:
        """Async job handler; override either ``arun`` or sync ``run``."""
        del payload, ctx
        raise NotImplementedError(f"{type(self).__name__} must implement arun or run")

    def run(self, payload: P, ctx: JobContext) -> None:
        """Sync job handler executed on the worker's bounded thread pool."""
        del payload, ctx
        raise NotImplementedError(f"{type(self).__name__} must implement arun or run")

    @classmethod
    async def aenqueue(
        cls,
        payload: P,
        *,
        idempotency_key: str | None = None,
        delay: timedelta | float | None = None,
        queue: str | None = None,
        priority: int = 0,
    ) -> JobRecord:
        """Validate ``payload`` and enqueue the job (joining any active transaction)."""
        if not isinstance(payload, cls.payload_type):
            raise TypeError(
                f"{cls.__name__} expected {cls.payload_type.__name__}, "
                f"got {type(payload).__name__}"
            )
        delay_s = (
            delay.total_seconds() if isinstance(delay, timedelta) else (delay or 0.0)
        )
        if delay_s < 0:
            raise ValueError("delay must be non-negative")
        now = int(time.time())
        trace = current_trace()
        record = JobRecord(
            id=str(uuid4()),
            queue=queue or cls.queue,
            job_name=cls.name,
            status="pending",
            priority=priority,
            payload_json=core.encode_json(encode(payload)).decode("utf-8"),
            idempotency_key=idempotency_key,
            traceparent=trace.traceparent if trace is not None else None,
            attempt=0,
            max_attempts=cls.max_attempts,
            available_at=now + int(delay_s),
            locked_until=None,
            worker_id=None,
            last_error=None,
            created_at=now,
            updated_at=now,
        )
        backend = _JOB_BACKEND_VAR.get() or DatabaseJobBackend()
        return await backend.enqueue(record)

    @classmethod
    def enqueue(
        cls,
        payload: P,
        *,
        idempotency_key: str | None = None,
        delay: timedelta | float | None = None,
        queue: str | None = None,
        priority: int = 0,
    ) -> JobRecord:
        """Sync twin of ``aenqueue``."""
        return run_sync(
            cls.aenqueue(
                payload,
                idempotency_key=idempotency_key,
                delay=delay,
                queue=queue,
                priority=priority,
            )
        )


class JobRegistry:
    """Registry mapping job names to ``Job`` classes."""

    def __init__(self) -> None:
        self._jobs: dict[str, type[Job[Any]]] = {}

    def register(self, *job_classes: type[Job[Any]]) -> None:
        for job_cls in job_classes:
            if not (isinstance(job_cls, type) and issubclass(job_cls, Job)):
                raise JobError(f"{job_cls!r} is not a Job subclass")
            existing = self._jobs.get(job_cls.name)
            if existing is not None and existing is not job_cls:
                raise JobError(f"duplicate job name {job_cls.name!r}")
            self._jobs[job_cls.name] = job_cls

    def get(self, name: str) -> type[Job[Any]] | None:
        return self._jobs.get(name)

    def names(self) -> tuple[str, ...]:
        return tuple(self._jobs)


class MemoryJobBackend:
    """In-memory job backend for fast unit tests.

    Pass ``max_completed`` to bound how many completed (``done``) job records
    are retained in memory; when exceeded, the oldest completed records are
    evicted.
    """

    def __init__(self, *, max_completed: int | None = None) -> None:
        if max_completed is not None and (
            isinstance(max_completed, bool) or max_completed < 0
        ):
            raise ValueError("max_completed must be >= 0")
        self._lock = threading.Lock()
        self._rows: dict[str, JobRecord] = {}
        self._max_completed = max_completed
        self._completed_order: deque[str] = deque()

    async def enqueue(self, record: JobRecord) -> JobRecord:
        with self._lock:
            if record.idempotency_key is not None:
                for existing in self._rows.values():
                    if (
                        existing.job_name == record.job_name
                        and existing.idempotency_key == record.idempotency_key
                        and existing.status in ("pending", "running", "done")
                    ):
                        return existing
            self._rows[record.id] = record
            return record

    async def claim(
        self, queues: Sequence[str], worker_id: str, lease_seconds: int
    ) -> JobRecord | None:
        now = int(time.time())
        allowed = set(queues)
        with self._lock:
            candidates = [
                r
                for r in self._rows.values()
                if r.queue in allowed
                and r.status == "pending"
                and r.available_at <= now
            ]
            if not candidates:
                return None
            chosen = candidates[0]
            if len(candidates) > 1:
                chosen = min(
                    candidates, key=lambda r: (-r.priority, r.available_at, r.id)
                )
            claimed = replace(
                chosen,
                status="running",
                attempt=chosen.attempt + 1,
                locked_until=now + lease_seconds,
                worker_id=worker_id,
                updated_at=now,
            )
            self._rows[chosen.id] = claimed
            return claimed

    async def ack(self, job_id: str, worker_id: str) -> None:
        now = int(time.time())
        with self._lock:
            row = self._rows.get(job_id)
            if row is not None and row.worker_id == worker_id:
                already_done = row.status == "done"
                self._rows[job_id] = replace(
                    row, status="done", locked_until=None, updated_at=now
                )
                if self._max_completed is not None and not already_done:
                    self._completed_order.append(job_id)
                    while len(self._completed_order) > self._max_completed:
                        oldest = self._completed_order.popleft()
                        old_row = self._rows.get(oldest)
                        if old_row is not None and old_row.status == "done":
                            self._rows.pop(oldest, None)

    async def fail(
        self,
        job_id: str,
        worker_id: str,
        error: str,
        *,
        next_available_at: int | None,
        dead: bool,
    ) -> None:
        now = int(time.time())
        with self._lock:
            row = self._rows.get(job_id)
            if row is None or row.worker_id != worker_id:
                return
            self._rows[job_id] = replace(
                row,
                status="dead" if dead else "pending",
                available_at=next_available_at
                if next_available_at is not None
                else row.available_at,
                locked_until=None,
                worker_id=None,
                last_error=error[:MAX_ERROR_CHARS],
                updated_at=now,
            )

    async def reclaim_stale(self, now: int) -> int:
        reclaimed = 0
        with self._lock:
            for job_id, row in list(self._rows.items()):
                if (
                    row.status == "running"
                    and row.locked_until is not None
                    and row.locked_until <= now
                ):
                    self._rows[job_id] = replace(
                        row,
                        status="pending",
                        locked_until=None,
                        worker_id=None,
                        updated_at=now,
                    )
                    reclaimed += 1
        return reclaimed

    def get(self, job_id: str) -> JobRecord | None:
        with self._lock:
            return self._rows.get(job_id)


class DatabaseJobBackend:
    """Database-backed job queue with transactional outbox and ``SKIP LOCKED``."""

    def __init__(
        self,
        table: str = "hinoki_jobs",
        database: Database | None = None,
    ) -> None:
        self.table = table
        self._database = database

    def _db(self) -> Database:
        return self._database if self._database is not None else current_database()

    async def enqueue(self, record: JobRecord) -> JobRecord:
        database = self._db()
        if record.idempotency_key is not None:
            p1, p2 = _holders(database.dialect, 2)
            existing = await database.afetch_one(
                f"SELECT * FROM {self.table} "  # noqa: S608
                f"WHERE job_name = {p1} AND idempotency_key = {p2} "
                "AND status IN ('pending', 'running', 'done')",
                record.job_name,
                record.idempotency_key,
            )
            if existing is not None:
                return _row_to_record(existing)
        cols = _JOB_COLUMNS
        holders = ", ".join(_holders(database.dialect, len(cols)))
        sql = f"INSERT INTO {self.table} ({', '.join(cols)}) VALUES ({holders})"  # noqa: S608
        await database.aexecute(sql, *(_record_params(record)))
        return record

    async def claim(
        self, queues: Sequence[str], worker_id: str, lease_seconds: int
    ) -> JobRecord | None:
        if not queues:
            return None
        database = self._db()
        now = int(time.time())
        async with database.atomic():
            row = await self._select_candidate(database, queues, now)
            if row is None:
                return None
            job_id = str(row["id"])
            p1, p2, p3, p4 = _holders(database.dialect, 4)
            updated = await database.aexecute(
                f"UPDATE {self.table} "  # noqa: S608
                f"SET status = 'running', attempt = attempt + 1, "
                f"locked_until = {p1}, worker_id = {p2}, updated_at = {p3} "
                f"WHERE id = {p4} AND status = 'pending'",
                now + lease_seconds,
                worker_id,
                now,
                job_id,
            )
            if updated == 0:
                return None
            rec = _row_to_record(row)
            return replace(
                rec,
                status="running",
                attempt=rec.attempt + 1,
                locked_until=now + lease_seconds,
                worker_id=worker_id,
                updated_at=now,
            )

    async def _select_candidate(
        self, database: Database, queues: Sequence[str], now: int
    ) -> dict[str, Any] | None:
        dialect = database.dialect
        q_list = list(queues)
        holders = _holders(dialect, len(q_list) + 1)
        in_clause = ", ".join(holders[:-1])
        now_holder = holders[-1]
        tail = "" if dialect == "sqlite" else " FOR UPDATE SKIP LOCKED"
        sql = (
            f"SELECT * FROM {self.table} "  # noqa: S608
            f"WHERE queue IN ({in_clause}) AND status = 'pending' "
            f"AND available_at <= {now_holder} "
            "ORDER BY priority DESC, available_at ASC, id ASC "
            f"LIMIT 1{tail}"
        )
        return await database.afetch_one(sql, *q_list, now)

    async def ack(self, job_id: str, worker_id: str) -> None:
        database = self._db()
        now = int(time.time())
        p1, p2, p3 = _holders(database.dialect, 3)
        await database.aexecute(
            f"UPDATE {self.table} "  # noqa: S608
            f"SET status = 'done', locked_until = NULL, updated_at = {p1} "
            f"WHERE id = {p2} AND worker_id = {p3}",
            now,
            job_id,
            worker_id,
        )

    async def fail(
        self,
        job_id: str,
        worker_id: str,
        error: str,
        *,
        next_available_at: int | None,
        dead: bool,
    ) -> None:
        database = self._db()
        now = int(time.time())
        status = "dead" if dead else "pending"
        p1, p2, p3, p4, p5, p6 = _holders(database.dialect, 6)
        avail_expr = p2 if next_available_at is not None else "available_at"
        params: list[Any] = [status]
        if next_available_at is not None:
            params.append(next_available_at)
        else:
            p3, p4, p5, p6 = p2, p3, p4, p5
        params.extend([error[:MAX_ERROR_CHARS], now, job_id, worker_id])
        await database.aexecute(
            f"UPDATE {self.table} "  # noqa: S608
            f"SET status = {p1}, available_at = {avail_expr}, "
            f"locked_until = NULL, worker_id = NULL, "
            f"last_error = {p3}, updated_at = {p4} "
            f"WHERE id = {p5} AND worker_id = {p6}",
            *params,
        )

    async def reclaim_stale(self, now: int) -> int:
        database = self._db()
        p1, p2 = _holders(database.dialect, 2)
        return await database.aexecute(
            f"UPDATE {self.table} "  # noqa: S608
            "SET status = 'pending', locked_until = NULL, "
            f"worker_id = NULL, updated_at = {p1} "
            "WHERE status = 'running' AND locked_until IS NOT NULL "
            f"AND locked_until <= {p2}",
            now,
            now,
        )


class JobsModule(Module):
    """Provides ``JobBackend`` and ``JobRegistry`` in the worker lifespan."""

    name = "jobs"

    def __init__(
        self,
        *,
        backend: JobBackend | None = None,
        jobs: Sequence[type[Job[Any]]] = (),
    ) -> None:
        self.backend = backend
        self.registry = JobRegistry()
        self.registry.register(*jobs)

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        backend = self.backend if self.backend is not None else DatabaseJobBackend()
        ctx.provide(JobBackend, backend)  # type: ignore[type-abstract]
        ctx.provide(JobRegistry, self.registry)
        ctx.provide(JobsModule, self)
        yield


class JobWorker:
    """Bounded async job worker with retries, timeouts, dead-letter, and stop."""

    def __init__(  # noqa: PLR0913
        self,
        backend: JobBackend,
        registry: JobRegistry,
        *,
        queues: Sequence[str] = ("default",),
        concurrency: int = 8,
        poll_interval: float = 0.25,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        shutdown_timeout: float = 15.0,
        lookup: Callable[[type[Any]], Any] | None = None,
        executor: SyncExecutor | None = None,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        self.backend = backend
        self.registry = registry
        self.queues = tuple(queues)
        self.concurrency = concurrency
        self.poll_interval = poll_interval
        self.lease_seconds = lease_seconds
        self.shutdown_timeout = shutdown_timeout
        self.worker_id = f"worker-{secrets.token_hex(6)}"
        self._lookup = lookup or _missing_resource
        self._owns_executor = executor is None
        self._executor = executor or SyncExecutor(workers=concurrency)

    async def run_once(self) -> bool:
        """Claim and execute at most one ready job. Returns ``True`` if one ran."""
        record = await self.backend.claim(
            self.queues, self.worker_id, self.lease_seconds
        )
        if record is None:
            return False
        await self._execute(record)
        return True

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Poll and run jobs until ``stop_event`` is set or a signal arrives."""
        if self._owns_executor and self._executor._pool is None:
            self._executor.start()
        try:
            await self._run_loop(stop_event)
        finally:
            if self._owns_executor:
                self._executor.close()

    async def _run_loop(self, stop_event: asyncio.Event | None) -> None:
        stop = stop_event or _signal_stop_event()
        sem = asyncio.Semaphore(self.concurrency)
        in_flight: set[asyncio.Task[None]] = set()
        last_reclaim = 0.0
        while not stop.is_set():
            now_mono = time.monotonic()
            if now_mono - last_reclaim >= RECLAIM_INTERVAL:
                await self.backend.reclaim_stale(int(time.time()))
                last_reclaim = now_mono
            await sem.acquire()
            if stop.is_set():
                sem.release()
                break
            record = await self.backend.claim(
                self.queues, self.worker_id, self.lease_seconds
            )
            if record is None:
                sem.release()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=self.poll_interval)
                continue
            task = asyncio.create_task(self._run_released(record, sem))
            in_flight.add(task)
            task.add_done_callback(in_flight.discard)
        await _drain_tasks(in_flight, self.shutdown_timeout)

    async def _run_released(self, record: JobRecord, sem: asyncio.Semaphore) -> None:
        try:
            await self._execute(record)
        finally:
            sem.release()

    async def _execute(self, record: JobRecord) -> None:
        job_cls = self.registry.get(record.job_name)
        if job_cls is None:
            await self.backend.fail(
                record.id,
                self.worker_id,
                f"unregistered job {record.job_name!r}",
                next_available_at=None,
                dead=True,
            )
            return
        parent = (
            TraceContext.from_headers(record.traceparent)
            if record.traceparent
            else TraceContext.from_headers()
        )
        with (
            use_trace(parent),
            start_span(
                job_cls.name,
                kind="job",
                attributes={"job.id": record.id, "job.queue": record.queue},
            ) as span_ctx,
        ):
            ctx = JobContext(
                job_id=record.id,
                queue=record.queue,
                attempt=record.attempt,
                max_attempts=record.max_attempts,
                trace=span_ctx,
                lookup=self._lookup,
            )
            try:
                payload = job_cls.payload_type.validate_json(
                    record.payload_json.encode("utf-8")
                )
                await asyncio.wait_for(
                    self._invoke_handler(job_cls, payload, ctx),
                    timeout=job_cls.timeout,
                )
            except Exception as exc:
                await self._handle_failure(job_cls, record, exc)
                return
            await self.backend.ack(record.id, self.worker_id)

    async def _invoke_handler(
        self, job_cls: type[Job[Any]], payload: Any, ctx: JobContext
    ) -> None:
        instance = job_cls()
        if type(instance).arun is not Job.arun:
            await instance.arun(payload, ctx)
            return
        if self._executor._pool is None:
            self._executor.start()
        await self._executor.run(lambda: instance.run(payload, ctx))

    async def _handle_failure(
        self, job_cls: type[Job[Any]], record: JobRecord, exc: Exception
    ) -> None:
        dead = record.attempt >= record.max_attempts
        next_at = None if dead else _next_retry_at(job_cls, record.attempt)
        await self.backend.fail(
            record.id,
            self.worker_id,
            f"{type(exc).__name__}: {exc}",
            next_available_at=next_at,
            dead=dead,
        )


def _next_retry_at(job_cls: type[Job[Any]], attempt: int) -> int:
    raw = job_cls.backoff_base ** max(0, attempt - 1)
    capped = min(job_cls.backoff_max, raw)
    jitter = 0.5 + (secrets.randbelow(1000) / 1000.0)
    return int(time.time()) + max(1, int(capped * jitter))


async def _drain_tasks(tasks: set[asyncio.Task[None]], timeout: float) -> None:
    if not tasks:
        return
    _, pending = await asyncio.wait(tasks, timeout=timeout)
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def _signal_stop_event() -> asyncio.Event:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    return stop


def _missing_resource(kind: type[Any]) -> Any:
    raise LookupError(f"no resource registered for {kind.__name__}")


_JOB_COLUMNS = (
    "id",
    "queue",
    "job_name",
    "status",
    "priority",
    "payload_json",
    "idempotency_key",
    "traceparent",
    "attempt",
    "max_attempts",
    "available_at",
    "locked_until",
    "worker_id",
    "last_error",
    "created_at",
    "updated_at",
)


def _record_params(r: JobRecord) -> tuple[Any, ...]:
    return (
        r.id,
        r.queue,
        r.job_name,
        r.status,
        r.priority,
        r.payload_json,
        r.idempotency_key,
        r.traceparent,
        r.attempt,
        r.max_attempts,
        r.available_at,
        r.locked_until,
        r.worker_id,
        r.last_error,
        r.created_at,
        r.updated_at,
    )


def _row_to_record(row: dict[str, Any]) -> JobRecord:
    return JobRecord(
        id=str(row["id"]),
        queue=str(row["queue"]),
        job_name=str(row["job_name"]),
        status=str(row["status"]),
        priority=int(row["priority"]),
        payload_json=str(row["payload_json"]),
        idempotency_key=(
            str(row["idempotency_key"]) if row["idempotency_key"] is not None else None
        ),
        traceparent=str(row["traceparent"]) if row["traceparent"] is not None else None,
        attempt=int(row["attempt"]),
        max_attempts=int(row["max_attempts"]),
        available_at=int(row["available_at"]),
        locked_until=(
            int(row["locked_until"]) if row["locked_until"] is not None else None
        ),
        worker_id=str(row["worker_id"]) if row["worker_id"] is not None else None,
        last_error=str(row["last_error"]) if row["last_error"] is not None else None,
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
    )


def _holders(dialect: str, count: int) -> tuple[str, ...]:
    if dialect == "postgres":
        return tuple(f"${i}" for i in range(1, count + 1))
    if dialect == "sqlite":
        return tuple(f"?{i}" for i in range(1, count + 1))
    return tuple("?" for _ in range(count))
