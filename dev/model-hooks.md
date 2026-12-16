# Lifecycle hooks

A model can react to its own writes with `before_save`, `before_create`,
`after_create` and `after_save`. Each is an ordinary method, `def` or
`async def`, taking only `self`. A model without hooks pays nothing.

<!-- doctest: skip reason="fragment: Model is defined outside this block" -->
```python
# notes/apps/billing/models.py (continued)
import logging

log = logging.getLogger(__name__)


class Invoice(Model):
    ...  # fields as in Define models

    def before_save(self) -> None:
        if self.was_changed("reference"):
            self.reference = self.reference.strip().upper()

    async def after_create(self) -> None:
        self.after_commit(lambda: log.info("invoice %s created", self.id))
```

## Order

| Write | Hooks |
| --- | --- |
| insert (`acreate`, `insert`, `asave` of a new instance) | `before_save`, `before_create`, write, `after_create`, `after_save` |
| update (`asave` of a loaded instance, `aupdate_from`) | `before_save`, write, `after_save` |

`before_*` hooks may change the values about to be written. `after_*` hooks see
the stored row (generated keys, `@db.timestamps()`). An update
with no changed column after `before_save` writes nothing and skips
`after_save`. To extend an inherited hook, call `super()`.

## Instance state

| Member | Meaning |
| --- | --- |
| `is_new` | `True` until the row is written or loaded; still `True` inside the hooks of an insert |
| `is_dirty` | `True` for a new instance or when a column differs from the stored row |
| `changes` | `{column: Change(old, new)}`; a new instance lists every column with `old=UNSET` |
| `was_changed("reference")` | whether one column differs; an unknown name raises `FieldError` |

Stored values are refreshed after the `after_*` hooks, so `changes` still shows
this write's changes while they run.

## Transactions and `after_commit`

With any hook defined, the write runs in a transaction (a savepoint inside an
open one): an exception in a hook rolls the write back and reaches the caller.
A hook may open its own `db.atomic()`, which is a savepoint of the write's
transaction. A hooked write made by a hook is a savepoint too, so a hook that
catches its error keeps none of its rows. The exception is a write inside a sync
handler's transaction (`with db.atomic():`, or an `atomic=True` route): it joins
that transaction, as the handler's other writes do, so catching an application
error there keeps the rows it had written (a database error still fails the whole
transaction at commit).
`after_*` hooks run before the commit. Work that must happen only after it goes
through `self.after_commit(callback)`, a sync or async callable without
arguments. Callbacks run in order after the outermost commit; a rollback drops
them; an exception in one is logged and does not undo the commit. See
[transactions](https://hinoki.caspel.dev/dev/transactions.md#after-commit-callbacks).

## Limits

* Hooks belong to instances: `QuerySet.aupdate`, `adelete`, `Model.aupdate`,
  `aupdate_where` and raw SQL do not run them.
* Events complete hooks for code that is not the model: `Created`, `Updated`
  and `Deleted` [model events](https://hinoki.caspel.dev/dev/events.md#model-events) fire from the same
  writes (and from `adelete`), with handlers registered per application
  instead of overridden on the class. `after_commit` on a model and on the
  database (`current_database().after_commit`) keep working unchanged.
* A `def` hook runs on a hook thread, not on the event loop, so it may use the
  blocking model, transaction, cache and client calls; they join the write's
  transaction. It sees no running loop (`asyncio.get_running_loop()` raises),
  and a context variable it sets is not visible after it returns. Each hook costs
  a hand-off to a thread; an `async def` hook has none. See
  [where hooks run](https://hinoki.caspel.dev/dev/model-hooks.md#where-hooks-run).
* `is_new`, `is_dirty`, `changes`, `was_changed`, `after_commit` and the four
  hook names are reserved field names.
* From a helper task of a transaction (the sync model methods of a sync handler
  inside `with db.atomic():` or an `atomic=True` route), a hooked write joins
  that transaction; let its error reach the end of the scope so that the whole
  transaction rolls back.
* A `def` callback of `self.after_commit` runs on the event loop even when a
  `def` hook registered it: it cannot make blocking calls. Register an
  `async def` callback for I/O.
* A hook assigned to the class after creation is used from the next write.
* Generated CRUD and the admin's create and edit forms save through the same
  methods, so hooks run there too; deletes run none
  ([CRUD](https://hinoki.caspel.dev/dev/crud.md#model-hooks-and-kiso)).

## Where hooks run

<!-- doctest: skip reason="fragment: Model is defined outside this block" -->
```python
class Invoice(Model):
    ...

    def before_save(self) -> None:  # a hook thread: blocking calls work
        if Customer.get(id=self.customer_id).blocked:
            raise Conflict("customer_blocked")

    async def after_create(self) -> None:  # the event loop: await
        await current_cache().adelete("invoice-count")
```

Hook threads belong to the `Database` of the write: as many threads as its pool
has connections (`max_size`, default 10), started at the first `def` hook and
stopped by `Database.close()`. A write running a hook holds a connection, so a
write that locked a row is never kept waiting for a thread by the writes waiting
for that row. Writes sharing one transaction (`asyncio.gather` inside a scope)
share one connection and are not covered by that guarantee, and neither are the
threads of abandoned writes: after a timeout a hook still running Python code
keeps its thread until it returns. They are separate from the
`execution.sync_workers` pool. A write waits for a free thread; when 1024 writes
are already waiting the next one is refused as overloaded, which a request
answers `503` with `Retry-After`. A hook that writes a model with its own `def`
hook uses a second set of threads, and so on; nesting deeper than eight raises
`ModelError`. A request timeout or cancellation rolls the write back and refuses
further blocking calls from the hook; Python code already running in the thread
is not stopped.

## See also

- [Query and write rows](https://hinoki.caspel.dev/dev/queries.md)
- [Transactions](https://hinoki.caspel.dev/dev/transactions.md)
