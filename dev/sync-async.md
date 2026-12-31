# Sync and async code

Each worker runs one event loop. `async def` is the native style; a plain `def` handler or hook is fully supported and runs on a bounded thread pool, with the request's context and blocking ORM twins that never block the loop.

Two actions added to the `invoices` group of [function endpoints](https://hinoki.caspel.dev/dev/function-endpoints.md), answering with a one-field `Schema`:

<!-- doctest: skip reason="fragment: invoices is defined outside this block" -->
```python
# notes/apps/billing/api.py  (in the invoices group's module)
from hinoki import Schema


class UnpaidCount(Schema):
    count: int


@invoices.get("/unpaid/count")
async def count_unpaid() -> UnpaidCount:  # async: await the a... method
    return UnpaidCount(count=await Invoice.filter(paid=False).acount())


@invoices.get("/unpaid/count-sync")
def count_unpaid_sync() -> UnpaidCount:  # sync: the twin without the "a"
    return UnpaidCount(count=Invoice.filter(paid=False).count())
```

The group carries the access policy and `atomic=True` for both.

A name with the `a` prefix awaits the database (`aget`, `acreate`, `acount`); the same name without it is the blocking twin. A queryset is lazy until evaluated: `await queryset` is the async form of `queryset.list()`.

## Choose a style

* Prefer `async def`. Use `def` for code that is naturally blocking: a library without async support, or CPU work measured to be short.
* Never call blocking code from an `async def`. From a `def`, use the sync twin instead of calling an `a...` coroutine.
* CPU-heavy work belongs in a separate process, not in either pool.
* A sync ORM call made on the event loop raises, naming the `a...` method to use.

## What runs where

| Surface | Async | Sync | Notes |
| --- | --- | --- | --- |
| Action handlers | `async def` | `def` | Sync runs on the executor |
| CRUD hooks (`get_queryset`, `written_queryset`, `to_schema`, `store`, `change`, `remove`) | `async def` | `def` | Same executor as handlers |
| Auth providers (`authenticate`, `resolve`, `resolve_token`, JWT `resolve_claims`) | `async def` | `def` | Sync hooks run on the executor |
| Model writes and lookups | `acreate`, `aget`, `aget_or_none`, `aget_as`, `aget_or_none_as`, `aupdate`, `aupdate_where`, `adelete`, `asave`, `aupdate_from`, `abulk_create`, `abulk_update`, `abulk_delete` | The same names without `a` | Sync calls work in a sync handler, hook or command served by Hinoki and in [`app.blocking()`](https://hinoki.caspel.dev/dev/sync-async.md#scripts-and-other-synchronous-code); both take `returning=False` ([queries](https://hinoki.caspel.dev/dev/queries-writes.md#writes-that-do-not-read-the-row-back)) |
| Model lifecycle hooks (`before_save`, `before_create`, `after_create`, `after_save`) | `async def` | `def` | Sync runs on [hook threads](https://hinoki.caspel.dev/dev/model-hooks.md#where-hooks-run), where blocking calls join the write's transaction |
| QuerySet reads | `await qs`, `afirst`, `aget`, `aget_as`, `aget_or_none_as`, `acount`, `aexists`, `aproject`, `apaginate`, `apaginate_as` | `list`, `first`, `get`, `get_as`, `get_or_none_as`, `count`, `exists`, `project`, `paginate`, `paginate_as` | |
| QuerySet writes | `aupdate`, `adelete` | `update`, `delete` | |
| Relations | `select_related`, `prefetch_related` | same | Never lazy in either style |
| Raw SQL (`Database.afetch`, `afetch_one`, `aexecute`) | async | via `run_sync(...)` | Async-only escape hatch with no blocking twin |
| Transactions | `atomic=True` | same | The runtime owns it |
| Atomic blocks | `async with db.atomic():`, `@db.atomic` on `async def` | `with db.atomic():`, `@db.atomic` on `def` | Sync forms raise `RuntimeError` on the loop ([transactions](https://hinoki.caspel.dev/dev/transactions.md#atomic-blocks-and-functions-in-application-code)) |
| `Schema`, `Request`, `Response`, parsers, renderers | plain code | same | No I/O |
| Cache (`Cache`, `MemoryCache`, `DatabaseCache`) | `aget`, `aset`, `adelete`, `aget_bytes`, `aset_bytes`, `aget_schema`, `aset_schema`, `aget_or_set` | `get`, `set`, `delete`, `get_bytes`, `set_bytes` (or `run_sync(...)` for the async-only methods) | `aget_schema`, `aset_schema`, and `aget_or_set` have no blocking twin; the database backend's sync calls work where sync model calls do |
| File storage (`MemoryFileStorage`, `LocalFileStorage`, `S3FileStorage`) | `asave`, `aread`, `aexists`, `adelete` | `save`, `read`, `exists`, `delete` | `open_response` (and `S3FileStorage.astream`) are async only; `LocalFileStorage` sync calls run in the caller's thread; `S3FileStorage` sync calls work in `def` handlers, `app.blocking()` and `with S3FileStorage(...) as storage:` |
| Rate limit (`RateLimit`) | `adecide`, `acheck` | `decide`, `check` | A custom `RateLimitPolicy.check` may be `def` or `async def` |
| Password hashing | `await hasher.ahash/averify` | `hash`, `verify` | Async calls use their own bounded pool |
| Error handlers (`app.error_handler`) | `async def` | `def` | Run on the loop: no blocking calls |
| Module lifespans | async context manager | none | Resources belong to the worker's loop |
| Startup and shutdown hooks | `async def hook(ctx)` | `def hook(ctx)` | `Hinoki(on_startup=..., on_shutdown=...)`; sync runs on the executor |
| Admin hooks (`stats`, `check`, `save`, `remove`) | `async def` | none | The admin runs on the loop |
| Tests | `ASGIClient` | `SyncClient` | Same behaviour |

## Calling async-only methods from sync code

Raw SQL (`Database.afetch`, `afetch_one`, `aexecute`) and typed cache helpers (`Cache.aget_schema`, `aset_schema`, `aget_or_set`) are async-only and have no blocking twin. From a sync handler, hook, command or `with app.blocking():`, hand the coroutine to `run_sync(...)`:

<!-- doctest: skip reason="fragment: Summary is defined outside this block" -->
```python
from hinoki.blocking import run_sync
from hinoki.cache import Cache
from hinoki.db import Database


def load_summary(database: Database, cache: Cache) -> Summary | None:
    cached = run_sync(cache.aget_schema("summary", Summary))
    if cached is not None:
        return cached
    row = run_sync(database.afetch_one("SELECT count(*) AS count FROM invoices"))
    ...
```

`run_sync` runs the coroutine on the worker's event loop, preserves the caller's context, raises in the calling thread what the coroutine raised (a `SystemExit` included: it does not end the event loop), and raises `RuntimeError` if called on the event loop or outside a Hinoki sync context.

## Scripts and other synchronous code

A script has no Hinoki loop. `app.blocking()` opens the application's modules on
a private loop for the calling thread, and the blocking model, transaction,
cache, mail and HTTP client calls work inside it:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
from notes.main import create_app
from notes.apps.notes.models import Note

app = create_app()

with app.blocking():
    Note.create(title="from a script", body="")
    print(Note.all().count())
```

Leaving the block closes the modules. The application's `on_startup` and
`on_shutdown` hooks do not run, as in a management command, and migrations are
never applied. It raises `RuntimeError` on a running event loop (await the `a...`
methods there), inside another `app.blocking()` and on a thread Hinoki already
serves. The block belongs to its thread: another thread opens its own. A module
that fails to start raises `StartupError`; one that fails to close raises
`ShutdownError`, or adds a note to the error that is already propagating. An
interrupt (Ctrl-C) during a call cancels the call before the modules close.

## Size the pool

`execution.sync_workers` (default `8`) threads serve sync handlers and hooks; `execution.sync_queue` (default `64`) requests may wait for one. A full queue answers `503 overloaded` with `Retry-After`. Plain `def` `after_commit` event handlers use [further threads of the same size](https://hinoki.caspel.dev/dev/events.md#threads-of-def-handlers), opened on first use. See [settings](https://hinoki.caspel.dev/dev/settings.md).

## Errors and edge cases

* **Sync hooks share the pool with sync handlers**, except inside a transaction ([there they have one thread per database connection](https://hinoki.caspel.dev/dev/crud.md#the-row-a-hook-is-handed)). A flood of bad credentials or slow hooks can fill the queue and turn legitimate sync work into `503`. Keep sync hooks short, reject malformed credentials before touching the database, and prefer async hooks.
* **A sync auth hook runs before the action's transaction opens**, so it is never part of it.
* **Sync model calls need a Hinoki sync context**: a sync handler, hook or command, or `app.blocking()`. `SyncClient` does not give the test body one: use the async API (an async fixture) there.
* **Async only:** module lifespans, admin hooks, background tasks (`ctx.tasks.start_soon` takes coroutines), raw `Database` SQL (`afetch`, `afetch_one`, `aexecute`), and `Cache.aget_schema`/`aset_schema`/`aget_or_set` (call the last two from sync code with `run_sync(...)`). A sync error handler runs on the loop and must not call the ORM; its failure is treated as unhandled.
* **`SyncClient`** works only inside its `with` block and raises a timeout error after `timeout` seconds (default 60).

The test suite exercises sync and async handlers, sync authentication hooks, ORM calls through both clients, mixed traffic and cancellation against a disposable database.

## See also

* [Request lifecycle](https://hinoki.caspel.dev/dev/request-lifecycle.md)
* [Transactions](https://hinoki.caspel.dev/dev/transactions.md)
* [Settings](https://hinoki.caspel.dev/dev/settings.md)
