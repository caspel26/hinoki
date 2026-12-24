# Run writes in transactions

An action opts into a database transaction with `atomic=True`. The transaction
opens for the request and commits only after the handler returns and the
response body is encoded and rendered. Set it once on a `RouteGroup` and every
write method of the group is atomic:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/billing/api.py
from uuid import UUID

from hinoki import RouteGroup

from notes.security import billing_staff

from .models import AuditEvent, Invoice  # AuditEvent: any model of yours
from .schemas import InvoiceIn, InvoiceOut

invoices = RouteGroup("/invoices", access=billing_staff, atomic=True)


@invoices.post("/", status=201)  # atomic: a write method in an atomic group
async def create_invoice(data: InvoiceIn) -> InvoiceOut:
    invoice = await Invoice.acreate(data)
    await AuditEvent.acreate(subject=invoice.reference, action="created")
    return InvoiceOut.from_model(invoice)


@invoices.post("/{invoice_id}/remind", status=204, atomic=False)  # writes nothing
async def remind(invoice_id: UUID) -> None: ...
```

On a single action, write `@http.post("/invoices", atomic=True)`. Hinoki checks
the returned value against the response annotation before encoding it (see
[the response check](https://hinoki.caspel.dev/dev/endpoints.md#the-response-is-checked-against-the-annotation)).

## What rolls back

If the handler raises, response encoding/rendering fails, the request times out, or the task is cancelled, the transaction rolls back before the error response is translated. A value that does not match the response annotation is rejected as a `500`, and the transaction rolled back, unless the action opts out with `validate_response=False`. Returning a streamed response (`Stream`, `EventStream`, or `File`) from an `atomic=True` action annotated `-> http.Response` is rejected as a `500` inside the transaction and rolls back as well, whereas returning a plain non-stream `http.Response` with a `4xx` status (such as `409`) is a normal return and commits; raise an `APIError` when a rejected operation should roll back.

Session persistence (`Session.commit()`) runs after the handler and its `atomic=True` SQL transaction have committed, so a session store write failure happens in a separate boundary after the SQL commit. Do not send email, write local files, or perform another irreversible side effect inside the transaction; arrange it after the transaction commits, or use an outbox owned by the application.

`RouteGroup(..., atomic=True)` makes `POST`, `PUT`, `PATCH` and `DELETE` atomic
by default; `GET` actions are not. An action opts out with `atomic=False`.

### Hold no transaction on purpose

An action that waits on a remote service should not keep a transaction, and with
it a pool connection, open meanwhile. Say so on the route, with a reason, and
wrap the writes in `db.atomic()`:

```python
from hinoki import db, http


@http.post("/payments", atomic=db.NoTransaction("waits for the payment provider"))
async def pay() -> None:
    reference = await call_provider()  # no transaction is open here
    async with db.atomic():
        await record_payment(reference)
```

The action runs exactly as with `atomic=False`. The reason (one line, 8 to 200
characters) satisfies `HNK-TXN-001`, and `hinoki check` lists these actions with
their reasons, as it does for public ones. It is stated per action only, not as
a class or group default.

A project created with `hinoki new` enforces `rules.Transactions.require_atomic()`
(`HNK-TXN-001`), so a write that opts out stops `hinoki check` and startup until
you record the decision, on the route as above or by listing the action in
`except_` in `notes/rules.py`:

```python
# notes/rules.py, listed in `rules` of hinoki.toml
from hinoki import rules

project_rules = rules.RuleSet(
    # ... the other rules
    rules.Transactions.require_atomic(except_=["notes.apps.billing.api.remind"]),
)
```

A temporary exception goes in `hinoki-rules.toml` instead ([waivers](https://hinoki.caspel.dev/dev/rules.md#accept-an-exception-with-a-waiver)).

## Atomic blocks and functions in application code

`db.atomic` (`from hinoki import db`) opens the same kind of scope in your own code, on the database that is current for the task: the one a request makes active, or the one set with `hinoki.orm.use_database(...)`. Use it as a block:

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
# notes/apps/billing/operations.py
from hinoki import db

from .models import AuditEvent, Invoice


async def mark_paid(invoice: Invoice) -> None:
    async with db.atomic():
        invoice.paid = True
        await invoice.asave()
        await AuditEvent.acreate(subject=invoice.reference, action="paid")
```

or as a decorator on an `async def`, with or without parentheses:

<!-- doctest: skip reason="fragment: db is defined outside this block" -->
```python
# notes/apps/billing/operations.py
@db.atomic
async def settle_all() -> int:
    return await Invoice.filter(paid=False).aupdate({"paid": True}, returning=False)


@db.atomic()
async def reopen(invoice_id: UUID) -> None:
    await Invoice.aupdate(id=invoice_id, paid=False)
```

Each call of a decorated function opens its own scope: returning commits, an exception rolls back and propagates. The wrapper keeps the function's name, docstring, signature and annotations (`functools.wraps`).

In a sync handler, hook or helper, use the same API without `await`: `with db.atomic():` as a block, or `@db.atomic` on a plain `def`. The sync model methods (`create`, `update`, `bulk_create`, ...) inside it run in the same transaction:

<!-- doctest: skip reason="fragment: db is defined outside this block" -->
```python
# notes/apps/billing/operations.py
@db.atomic
def settle_all_sync() -> int:
    return Invoice.update_where({"paid": False}, {"paid": True}, returning=False)


def mark_paid_sync(invoice: Invoice) -> None:
    with db.atomic():
        invoice.paid = True
        invoice.save()
```

The sync forms work on a worker thread served by Hinoki or inside [`app.blocking()`](https://hinoki.caspel.dev/dev/sync-async.md#scripts-and-other-synchronous-code), as the sync model methods do; on the event loop they raise `RuntimeError` (use `async with` there). A nested sync scope is a savepoint, like the async one. Raw `Database.aexecute` and `afetch` remain async-only (see [sync and async](https://hinoki.caspel.dev/dev/sync-async.md)).

`db.atomic()` is `current_database().atomic()` resolved when the block is entered or the function is called. When you hold a `Database` yourself (a script, a module lifespan, `ctx.get(Database)`), call `database.atomic()` directly; it behaves the same. `Database.migration()` is the separate, exclusive scope used for migrations.

### Nesting and savepoints

A scope opened while another scope of the same task is already open becomes a savepoint, whether it comes from `atomic=True`, `async with`, or a decorated function. If the database keeps the transaction open, an inner exception rolls back to that savepoint and the outer block can continue. A decorated function called from an `atomic=True` action therefore joins the request's transaction as a savepoint rather than committing on its own.

<!-- doctest: skip reason="fragment: InvoiceIn is defined outside this block" -->
```python
# notes/apps/billing/operations.py
async def create_with_discount(data: InvoiceIn, coupon_id: UUID) -> Invoice:
    async with db.atomic():
        invoice = await Invoice.acreate(data)
        try:
            async with db.atomic():  # SAVEPOINT
                await Coupon.aupdate(id=coupon_id, used=True)
                raise CouponExpired()
        except CouponExpired:
            pass  # only the coupon update is undone
    return invoice  # the invoice committed when the outer block ended
```

Only the owning task can open a nested scope. Avoid concurrent statements
on the same transaction. If a cancelled inner block cannot roll back to its
savepoint, the cancellation still propagates. Even if you catch the resulting
`TimeoutError` inside the outer block, the outer transaction must roll back
and an attempted commit raises `DatabaseError`.

On MySQL and MariaDB, an InnoDB deadlock (1213) ends the whole transaction.
Catching the inner error cannot restore a savepoint. Later statements and
commit fail, so retry the entire outer operation if it is safe to repeat.
A lock wait timeout (1205) leaves the transaction usable only if the server
keeps it open. Avoid DDL in `atomic()`. An implicit commit can make earlier
changes permanent before Hinoki detects that the transaction has ended.

### Decorated functions and routes

A function decorated with `@db.atomic` can also be a route handler (put the HTTP decorator outermost). Binding, OpenAPI and the native server see the original signature, and the handler runs inside its own atomic scope. That scope covers the handler call only: it commits when the handler returns, before the response is encoded. `atomic=True` on the action is the declaration that also covers response encoding, and it is what `HNK-TXN-001` (`rules.Transactions.require_atomic`) reads: the rule does not inspect decorators, so an action that is only decorated with `@db.atomic` is still reported. Prefer `atomic=True` on actions and keep `db.atomic` for application code that the action calls.

On the native server lane, a handler is still Python code: Rust calls the Python function, so a `@db.atomic` function behaves exactly as on the Python pipeline, including the rollback when it raises.

## Row locks

Inside a transaction, `QuerySet.for_update()` locks the rows a read returns until
it ends, and `F` expressions update a column without reading it first:

<!-- doctest: skip reason="fragment: db is defined outside this block" -->
```python
# inside an async operation
async with db.atomic():
    coupon = await Coupon.filter(id=coupon_id).for_update().aget()
```

PostgreSQL aborts the transaction when `for_update(nowait=True)` cannot take a
lock, as after any failed statement: take it in a nested `db.atomic()` to carry
on. See [lock rows](https://hinoki.caspel.dev/dev/queries-writes.md#lock-rows) and
[`F` expressions](https://hinoki.caspel.dev/dev/queries-writes.md#update-with-f-expressions).

## Keep writes and still answer an error

A raised `APIError` rolls the transaction back. When some writes must survive the error, such as deleting an expired session and then answering `401`, raise the error with `commit=True`. The transaction commits, the `after_commit` callbacks run, and the error is answered as usual (and sent to `error_formatter`):

<!-- doctest: skip reason="fragment: VerifyIn is defined outside this block" -->
```python
# notes/apps/auth/api.py
from hinoki import errors, http


class SessionExpired(errors.Unauthorized):
    code = "session_expired"
    message = "The session has expired."


@http.post("/sessions/verify", atomic=True, errors=(SessionExpired,))
async def verify(body: VerifyIn) -> VerifyOut:
    session = await Session.aget_or_none(token=body.token)
    if session is not None and session.expired():
        await Session.adelete(id=session.id)
        raise SessionExpired(commit=True)  # the delete is committed, then 401
    ...
```

Set `commit = True` on the class to always commit. Rules:

- Only an `APIError` commits; any other exception still rolls back.
- Only the outermost scope honours the flag. An error that crosses a nested `db.atomic()` rolls that savepoint back first (all-or-nothing for the inner block); the outer scope then commits what was written before it.
- Without an open transaction (a route without `atomic=True`), the flag does nothing.
- An error raised by `authenticate()` happens before the transaction; the flag is irrelevant.
- The flag is read from the exception the handler raises. An `APIError(commit=True)` returned by an `app.error_handler` does not commit, because the translation happens after the rollback.
- If a database statement fails inside the transaction and you catch the error without an inner `db.atomic()` savepoint, raising `APIError(commit=True)` turns into a `500` because PostgreSQL marks the transaction as aborted until rollback. Wrap fallible statements in an inner `db.atomic()` savepoint if you want earlier writes to commit.
- If the commit itself fails (for example a deferred foreign key), the database error replaces the `APIError`.
- Generated CRUD never sees the flag: hooks that raise run on the Python path, and the native CRUD transaction raises nothing.

## After-commit callbacks

`Database.after_commit(callback)` (for example `current_database().after_commit(...)`) registers a sync or async callable without arguments to run after the outermost transaction commits, which is where email, queue publishing and cache invalidation belong. Callbacks run in registration order; a rollback of the transaction, or of the savepoint scope that registered them, drops them, and an exception in one is logged without undoing the commit. Calling it outside a transaction raises `DatabaseError`. Model hooks register through `self.after_commit(callback)`; see [lifecycle hooks](https://hinoki.caspel.dev/dev/model-hooks.md).

<!-- doctest: skip reason="fragment: InvoiceIn is defined outside this block" -->
```python
# notes/apps/billing/operations.py
from hinoki.orm import current_database


async def issue(data: InvoiceIn) -> Invoice:
    async with db.atomic():
        invoice = await Invoice.acreate(data)
        current_database().after_commit(lambda: publish("invoice.issued", invoice.id))
    return invoice
```

A callback failure is logged and never reported to the client: the commit has already happened, the callback is not retried, and the remaining callbacks still run. `sys.exit()` in a callback, or an `asyncio.CancelledError` of its own (it awaited a task somebody cancelled), is a failure like any other. When the request itself is cancelled while a callback runs, by its deadline or at shutdown, the callbacks that are left do not run. Do not use `after_commit` for work whose failure the response must reflect. For an email, `current_database().after_commit(lambda: mail.asend(message))` sends only once the data is durable and never on rollback; see [send email](https://hinoki.caspel.dev/dev/email.md#send-after-a-commit).

### Observe callback failures with `on_error`

Pass `on_error=` (a sync or async callable taking `BaseException`) to observe or record a post-commit failure — for example incrementing a metric or alerting — in addition to logging it:

<!-- doctest: skip reason="fragment: current_database is defined outside this block" -->
```python
current_database().after_commit(
    lambda: publish("invoice.issued", invoice.id),
    on_error=lambda exc: metrics.record_publish_failure(exc),
)
```

The callback failure is always logged first; if `on_error` itself raises, that failure is logged too. In all cases the commit stays durable and the remaining callbacks still run.

## Errors and edge cases

- `after_commit` outside a transaction, or a nested scope opened from a child task, raises `DatabaseError`.
- The sync forms raise `RuntimeError` on the event loop.
- An action that is only decorated with `@db.atomic` is still reported by `HNK-TXN-001`; declare `atomic=True`.

## See also

- [Rules](https://hinoki.caspel.dev/dev/rules.md): `rules.Transactions.require_atomic` makes atomic writes a checked promise.
- [Lifecycle hooks](https://hinoki.caspel.dev/dev/model-hooks.md): `self.after_commit` in model hooks.
- [Sync and async](https://hinoki.caspel.dev/dev/sync-async.md)
