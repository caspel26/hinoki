---
status: implemented
related:
  - transactions.md
  - modules.md
  - tracing.md
---

# Persistent jobs and transactional outbox

`hinoki.jobs` provides `Schema`-typed background jobs backed by a persistent
database table (`hinoki_jobs`) with transactional outbox guarantees, bounded
retries, per-job timeouts, dead-letter state and a `hinoki worker` CLI runner.

## Defining and enqueuing a job

Subclass `Job[PayloadSchema]` and implement either `async def arun(...)` or
sync `def run(...)` (which runs on the worker's bounded thread pool):

<!-- doctest: skip reason="needs the hinoki_jobs table migrated" -->
```python
from hinoki import Schema, db
from hinoki.jobs import Job, JobContext, JobsModule


class InvoicePayload(Schema):
    invoice_id: str


class SendInvoiceEmail(Job[InvoicePayload]):
    queue = "mail"
    max_attempts = 5
    timeout = 30.0

    async def arun(self, payload: InvoicePayload, ctx: JobContext) -> None: ...


# Inside an atomic block, the job is committed or rolled back with your writes:
async with db.atomic():
    await SendInvoiceEmail.aenqueue(
        InvoicePayload(invoice_id="inv_1"),
        idempotency_key="invoice:inv_1",
    )
```

## Database table and `SKIP LOCKED`

Register `hinoki.jobs_store.models` and `hinoki.jobs_store.migrations` as an
explicit app and apply its migrations; importing `hinoki.jobs` never mutates a
database. Migration `0002-idempotency-unique-and-longtext` enforces atomic
idempotency with a unique index on `(job_name, idempotency_key)` (clearing
idempotency keys on existing `dead` and duplicate rows during upgrade) and uses
`LONGTEXT` for `payload_json` on MySQL and MariaDB so payloads over 64 KiB are
stored without truncation.

`DatabaseJobBackend` claims pending jobs with `FOR UPDATE SKIP LOCKED` on
PostgreSQL, MySQL and MariaDB (and a transactional claim on SQLite), supports
delayed `available_at` scheduling, exponential backoff retries, stale-lease
reclamation and a `"dead"` dead-letter state after `max_attempts`:

- **Atomic idempotency**: `enqueue` deduplicates atomically per
  `(job_name, idempotency_key)` without aborting an enclosing transaction.
  Moving a job to `"dead"` (via `fail` or `reclaim_stale`) clears its
  `idempotency_key` so a replacement job may be enqueued with the same key.
- **Lease renewal and fencing**: while a job runs, `JobWorker` periodically
  renews its lease via `renew` so long-running jobs are not reclaimed by other
  workers. `ack`, `fail` and `renew` are fenced on
  `(job_id, worker_id, status='running', attempt)`, preventing a stale attempt
  from overwriting a newer one.
- **Stale lease reclamation**: `reclaim_stale` returns expired jobs to
  `"pending"` while `attempt < max_attempts`, and transitions exhausted jobs
  (`attempt >= max_attempts`) directly to `"dead"` so crashing jobs do not retry
  indefinitely.
- **Sync job timeouts**: because Python threads cannot be killed mid-execution,
  a timed-out sync job (`def run(...)`) fails with `TimeoutError`, but keeps its
  row `"running"` (with its lease renewed) and retains its concurrency slot
  until the thread returns, so retries never overlap a still-running attempt.

## Testing with an in-memory queue

Pass `backend=MemoryJobBackend()` to `JobsModule` for tests that do not need a
database, or `MemoryJobBackend(max_completed=N)` to evict the oldest completed
records once more than `N` are retained in memory. When several requested queues have ready jobs, the backend claims the
highest-priority job first. It breaks ties by earliest availability, then by job
ID.

<!-- doctest: skip reason="fragment: SendInvoiceEmail is defined outside this block" -->
```python
from hinoki.jobs import JobsModule, MemoryJobBackend

jobs = JobsModule(backend=MemoryJobBackend(), jobs=(SendInvoiceEmail,))
```

## Running `hinoki worker`

Attach `JobsModule(jobs=(SendInvoiceEmail,))` to your `Hinoki` application and
run the worker sharing the same `Module` lifespan:

```sh
hinoki worker --queues default,mail --concurrency 8
```

The worker restores the W3C `traceparent` captured at enqueue time, enforces
each job's `timeout`, survives transient database/backend errors on reclaim or
claim with bounded backoff, and always drains in-flight jobs gracefully on
`SIGTERM`/`SIGINT`. An explicit application exit such as `SystemExit(2)` during startup gives `hinoki worker` the same exit status.
