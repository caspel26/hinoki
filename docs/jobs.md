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
explicit app and apply its migration; importing `hinoki.jobs` never mutates a
database.

`DatabaseJobBackend` claims pending jobs with `FOR UPDATE SKIP LOCKED` on
PostgreSQL, MySQL and MariaDB (and a transactional claim on SQLite), supports
delayed `available_at` scheduling, exponential backoff retries, stale-lease
reclamation and a `"dead"` dead-letter state after `max_attempts`.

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
each job's `timeout`, and drains in-flight jobs gracefully on `SIGTERM`/`SIGINT`.
