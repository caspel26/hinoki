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
LEASE_EXPIRED_ERROR = "lease expired after max attempts"
MAX_ERROR_BACKOFF = 5.0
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


def _payload_of(job_cls: type[Job[Any]], stored: str) -> Any:
    """The validated payload. ``validate_json`` returns ``None`` when the
    ordinary path must decide: invalid input, or a schema with hooks or checks."""
    raw = stored.encode("utf-8")
    payload = job_cls.payload_type.validate_json(raw)
    if payload is None:
        payload = job_cls.payload_type.validate(core.decode_json(raw))
    return payload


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

    async def ack(
        self, job_id: str, worker_id: str, *, attempt: int | None = None
    ) -> None: ...

    async def fail(
        self,
        job_id: str,
        worker_id: str,
        error: str,
        *,
        next_available_at: int | None,
        dead: bool,
        attempt: int | None = None,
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

    def _matches_owner(
        self, row: JobRecord | None, worker_id: str, attempt: int | None
    ) -> bool:
        return (
            row is not None
            and row.status == "running"
            and row.worker_id == worker_id
            and (attempt is None or row.attempt == attempt)
        )

    async def ack(
        self, job_id: str, worker_id: str, *, attempt: int | None = None
    ) -> None:
        now = int(time.time())
        with self._lock:
            row = self._rows.get(job_id)
            if not self._matches_owner(row, worker_id, attempt) or row is None:
                return
            self._rows[job_id] = replace(
                row, status="done", locked_until=None, updated_at=now
            )
            if self._max_completed is not None:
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
        attempt: int | None = None,
    ) -> None:
        now = int(time.time())
        with self._lock:
            row = self._rows.get(job_id)
            if not self._matches_owner(row, worker_id, attempt) or row is None:
                return
            self._rows[job_id] = replace(
                row,
                status="dead" if dead else "pending",
                available_at=next_available_at
                if next_available_at is not None
                else row.available_at,
                locked_until=None,
                worker_id=None,
                idempotency_key=None if dead else row.idempotency_key,
                last_error=error[:MAX_ERROR_CHARS],
                updated_at=now,
            )

    async def renew(
        self,
        job_id: str,
        worker_id: str,
        lease_seconds: int,
        *,
        attempt: int | None = None,
    ) -> bool:
        now = int(time.time())
        with self._lock:
            row = self._rows.get(job_id)
            if not self._matches_owner(row, worker_id, attempt) or row is None:
                return False
            self._rows[job_id] = replace(
                row, locked_until=now + lease_seconds, updated_at=now
            )
            return True

    async def reclaim_stale(self, now: int) -> int:
        reclaimed = 0
        with self._lock:
            for job_id, row in list(self._rows.items()):
                if (
                    row.status == "running"
                    and row.locked_until is not None
                    and row.locked_until < now
                ):
                    exhausted = row.attempt >= row.max_attempts
                    self._rows[job_id] = replace(
                        row,
                        status="dead" if exhausted else "pending",
                        locked_until=None,
                        worker_id=None,
                        idempotency_key=None if exhausted else row.idempotency_key,
                        last_error=(
                            LEASE_EXPIRED_ERROR if exhausted else row.last_error
                        ),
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
            return await self._enqueue_idempotent(
                database, record, record.idempotency_key
            )
        cols = _JOB_COLUMNS
        holders = ", ".join(_holders(database.dialect, len(cols)))
        sql = f"INSERT INTO {self.table} ({', '.join(cols)}) VALUES ({holders})"  # noqa: S608
        await database.aexecute(sql, *(_record_params(record)))
        return record

    async def _enqueue_idempotent(
        self, database: Database, record: JobRecord, key: str
    ) -> JobRecord:
        for _ in range(3):
            if await self._insert_idempotent(database, record):
                return record
            existing = await self._fetch_by_key(database, record.job_name, key)
            if existing is not None:
                return existing
        raise JobError("idempotency key contended concurrently; retry enqueue")

    async def _insert_idempotent(self, database: Database, record: JobRecord) -> bool:
        cols = ", ".join(_JOB_COLUMNS)
        holders = ", ".join(_holders(database.dialect, len(_JOB_COLUMNS)))
        if database.dialect in ("mysql", "mariadb"):
            sql = (
                f"INSERT INTO {self.table} ({cols}) VALUES ({holders}) "  # noqa: S608
                "ON DUPLICATE KEY UPDATE id = id"
            )
            await database.aexecute(sql, *(_record_params(record)))
            # Always resolve the winning row by key regardless of CLIENT_FOUND_ROWS.
            return False
        sql = (
            f"INSERT INTO {self.table} ({cols}) VALUES ({holders}) "  # noqa: S608
            "ON CONFLICT (job_name, idempotency_key) DO NOTHING"
        )
        inserted = await database.aexecute(sql, *(_record_params(record)))
        return inserted > 0

    async def _fetch_by_key(
        self, database: Database, job_name: str, idempotency_key: str
    ) -> JobRecord | None:
        p1, p2 = _holders(database.dialect, 2)
        # On MySQL a plain read inside a transaction keeps its old snapshot and
        # would not see the row another request just committed.
        lock = " FOR UPDATE" if database.dialect in ("mysql", "mariadb") else ""
        existing = await database.afetch_one(
            f"SELECT * FROM {self.table} "  # noqa: S608
            f"WHERE job_name = {p1} AND idempotency_key = {p2}{lock}",
            job_name,
            idempotency_key,
        )
        return _row_to_record(existing) if existing is not None else None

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

    async def ack(
        self, job_id: str, worker_id: str, *, attempt: int | None = None
    ) -> None:
        database = self._db()
        now = int(time.time())
        params: list[Any] = [now, job_id, worker_id]
        if attempt is not None:
            p1, p2, p3, p4 = _holders(database.dialect, 4)
            attempt_clause = f" AND attempt = {p4}"
            params.append(attempt)
        else:
            p1, p2, p3 = _holders(database.dialect, 3)
            attempt_clause = ""
        await database.aexecute(
            f"UPDATE {self.table} "  # noqa: S608
            f"SET status = 'done', locked_until = NULL, updated_at = {p1} "
            f"WHERE id = {p2} AND worker_id = {p3} AND status = 'running'"
            f"{attempt_clause}",
            *params,
        )

    async def fail(
        self,
        job_id: str,
        worker_id: str,
        error: str,
        *,
        next_available_at: int | None,
        dead: bool,
        attempt: int | None = None,
    ) -> None:
        database = self._db()
        now = int(time.time())
        status = "dead" if dead else "pending"
        count = (
            5
            + (1 if next_available_at is not None else 0)
            + (1 if attempt is not None else 0)
        )
        holders = iter(_holders(database.dialect, count))
        p_status = next(holders)
        params: list[Any] = [status]
        if next_available_at is not None:
            avail_expr = next(holders)
            params.append(next_available_at)
        else:
            avail_expr = "available_at"
        p_err, p_now, p_id, p_worker = (
            next(holders),
            next(holders),
            next(holders),
            next(holders),
        )
        params.extend([error[:MAX_ERROR_CHARS], now, job_id, worker_id])
        attempt_clause = ""
        if attempt is not None:
            attempt_clause = f" AND attempt = {next(holders)}"
            params.append(attempt)
        key_clear = "idempotency_key = NULL, " if dead else ""
        await database.aexecute(
            f"UPDATE {self.table} "  # noqa: S608
            f"SET status = {p_status}, available_at = {avail_expr}, "
            f"locked_until = NULL, worker_id = NULL, {key_clear}"
            f"last_error = {p_err}, updated_at = {p_now} "
            f"WHERE id = {p_id} AND worker_id = {p_worker} AND status = 'running'"
            f"{attempt_clause}",
            *params,
        )

    async def renew(
        self,
        job_id: str,
        worker_id: str,
        lease_seconds: int,
        *,
        attempt: int | None = None,
    ) -> bool:
        database = self._db()
        now = int(time.time())
        params: list[Any] = [now + lease_seconds, now, job_id, worker_id]
        if attempt is not None:
            p1, p2, p3, p4, p5 = _holders(database.dialect, 5)
            attempt_clause = f" AND attempt = {p5}"
            params.append(attempt)
        else:
            p1, p2, p3, p4 = _holders(database.dialect, 4)
            attempt_clause = ""
        updated = await database.aexecute(
            f"UPDATE {self.table} "  # noqa: S608
            f"SET locked_until = {p1}, updated_at = {p2} "
            f"WHERE id = {p3} AND worker_id = {p4} AND status = 'running'"
            f"{attempt_clause}",
            *params,
        )
        if updated:
            return True
        # MySQL counts changed rows: a second renewal within one second writes
        # the same values and reports none, although the lease is still held.
        return await self._still_owns(database, job_id, worker_id, attempt)

    async def _still_owns(
        self, database: Database, job_id: str, worker_id: str, attempt: int | None
    ) -> bool:
        if database.dialect not in ("mysql", "mariadb"):
            return False
        row = await database.afetch_one(
            f"SELECT attempt FROM {self.table} "  # noqa: S608
            "WHERE id = ? AND worker_id = ? AND status = 'running' FOR UPDATE",
            job_id,
            worker_id,
        )
        return row is not None and attempt in (None, row["attempt"])

    async def reclaim_stale(self, now: int) -> int:
        database = self._db()
        p1, p2, p3 = _holders(database.dialect, 3)
        return await database.aexecute(
            f"UPDATE {self.table} "  # noqa: S608
            "SET status = CASE WHEN attempt >= max_attempts "
            "THEN 'dead' ELSE 'pending' END, "
            "locked_until = NULL, worker_id = NULL, "
            f"last_error = CASE WHEN attempt >= max_attempts "
            f"THEN {p1} ELSE last_error END, "
            "idempotency_key = CASE WHEN attempt >= max_attempts "
            "THEN NULL ELSE idempotency_key END, "
            f"updated_at = {p2} "
            "WHERE status = 'running' AND locked_until IS NOT NULL "
            f"AND locked_until < {p3}",
            LEASE_EXPIRED_ERROR,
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
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be >= 1")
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
        claim_failures = 0
        try:
            while not stop.is_set():
                last_reclaim = await self._maybe_reclaim(last_reclaim)
                await sem.acquire()
                if stop.is_set():
                    sem.release()
                    break
                record, failed = await self._try_claim()
                if record is None:
                    sem.release()
                    claim_failures = claim_failures + 1 if failed else 0
                    delay = self._idle_delay(claim_failures)
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=delay)
                    continue
                claim_failures = 0
                task = asyncio.create_task(self._run_released(record, sem))
                in_flight.add(task)
                task.add_done_callback(in_flight.discard)
        finally:
            await _drain_tasks(in_flight, self.shutdown_timeout)

    def _idle_delay(self, claim_failures: int) -> float:
        if claim_failures == 0:
            return self.poll_interval
        scaled: float = self.poll_interval * (2 ** min(claim_failures, 6))
        return min(MAX_ERROR_BACKOFF, scaled)

    async def _maybe_reclaim(self, last_reclaim: float) -> float:
        now_mono = time.monotonic()
        if now_mono - last_reclaim < RECLAIM_INTERVAL:
            return last_reclaim
        try:
            await self.backend.reclaim_stale(int(time.time()))
        except Exception:
            log.warning("reclaim_stale failed; will retry", exc_info=True)
        return now_mono

    async def _try_claim(self) -> tuple[JobRecord | None, bool]:
        try:
            record = await self.backend.claim(
                self.queues, self.worker_id, self.lease_seconds
            )
        except Exception:
            log.warning("job claim failed; backing off", exc_info=True)
            return None, True
        return record, False

    async def _run_released(self, record: JobRecord, sem: asyncio.Semaphore) -> None:
        try:
            await self._execute(record)
        except Exception:
            log.warning("unhandled error finalizing job %s", record.id, exc_info=True)
        finally:
            sem.release()

    def _start_heartbeat(self, record: JobRecord) -> asyncio.Task[None] | None:
        renew_fn = getattr(self.backend, "renew", None)
        if not callable(renew_fn):
            return None
        interval = max(0.1, min(self.lease_seconds / 3.0, 30.0))
        return asyncio.create_task(self._heartbeat(record, renew_fn, interval))

    async def _heartbeat(
        self,
        record: JobRecord,
        renew_fn: Callable[..., Any],
        interval: float,
    ) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                kept = await renew_fn(
                    record.id,
                    self.worker_id,
                    self.lease_seconds,
                    attempt=record.attempt,
                )
            except Exception:
                log.warning("lease renewal failed for job %s", record.id, exc_info=True)
                continue
            if not kept:
                log.warning(
                    "lost lease for job %s attempt %d", record.id, record.attempt
                )
                return

    @staticmethod
    async def _stop_heartbeat(task: asyncio.Task[None] | None) -> None:
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _execute(self, record: JobRecord) -> None:
        job_cls = self.registry.get(record.job_name)
        if job_cls is None:
            await self.backend.fail(
                record.id,
                self.worker_id,
                f"unregistered job {record.job_name!r}",
                next_available_at=None,
                dead=True,
                attempt=record.attempt,
            )
            return
        parent = (
            TraceContext.from_headers(record.traceparent)
            if record.traceparent
            else TraceContext.from_headers()
        )
        heartbeat = self._start_heartbeat(record)
        try:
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
                    payload = _payload_of(job_cls, record.payload_json)
                    await self._run_handler_bounded(job_cls, payload, ctx)
                except Exception as exc:
                    await self._handle_failure(job_cls, record, exc)
                    return
                await self.backend.ack(
                    record.id, self.worker_id, attempt=record.attempt
                )
        finally:
            await self._stop_heartbeat(heartbeat)

    async def _run_handler_bounded(
        self, job_cls: type[Job[Any]], payload: Any, ctx: JobContext
    ) -> None:
        instance = job_cls()
        if type(instance).arun is not Job.arun:
            await asyncio.wait_for(instance.arun(payload, ctx), timeout=job_cls.timeout)
            return
        await self._invoke_sync_handler(instance, payload, ctx, job_cls.timeout)

    async def _invoke_sync_handler(
        self,
        instance: Job[Any],
        payload: Any,
        ctx: JobContext,
        timeout: float,
    ) -> None:
        if self._executor._pool is None:
            self._executor.start()
        timed_out = threading.Event()

        def _guarded() -> None:
            if timed_out.is_set():
                return
            instance.run(payload, ctx)

        run_task = asyncio.create_task(self._executor.run(_guarded))
        done, _ = await asyncio.wait((run_task,), timeout=timeout)
        if run_task in done:
            run_task.result()
            return
        timed_out.set()
        log.warning(
            "sync job %s timed out after %.2fs; waiting for thread to return",
            ctx.job_id,
            timeout,
        )
        try:
            await run_task
        except asyncio.CancelledError:
            run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run_task
            raise
        except Exception:
            log.debug("timed-out sync job %s raised after timeout", ctx.job_id)
        raise TimeoutError(f"job timed out after {timeout}s")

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
            attempt=record.attempt,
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
