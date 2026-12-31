# Write rows

Locks, `F` expressions, creates, updates, bulk writes and upserts. Examples use the Billing models from [Define models](https://hinoki.caspel.dev/dev/models.md); [Query and write rows](https://hinoki.caspel.dev/dev/queries.md) covers reads.

## Lock rows

`for_update()` locks the rows a query returns until the transaction ends, so a
read-modify-write cannot lose another writer's change:

<!-- doctest: skip reason="fragment: db is defined outside this block" -->
```python
# inside an async operation
async with db.atomic():
    invoice = await Invoice.filter(id=invoice_id).for_update().aget()
    if not invoice.paid:
        invoice.paid = True
        await invoice.asave()
```

A query that meets a held row waits for it. `skip_locked=True` leaves held rows
out, which suits a queue of workers, and `nowait=True` raises
`hinoki.db.LockNotAvailable` at once; the two cannot be combined. PostgreSQL
aborts the whole transaction after that error, so take the lock in a nested
`db.atomic()` when the transaction should go on:

<!-- doctest: skip reason="fragment: Invoice is defined outside this block" -->
```python
# notes/apps/billing/operations.py (PostgreSQL, MySQL or MariaDB)
from uuid import UUID

from hinoki import db, errors
from hinoki.db import LockNotAvailable


class InvoiceBusy(errors.Conflict):
    code = "invoice_busy"
    message = "The invoice is being changed."


async def claim_unpaid(limit: int) -> list[Invoice]:
    async with db.atomic():
        query = Invoice.filter(paid=False).order_by("reference").limit(limit)
        claimed = await query.for_update(skip_locked=True)
        for invoice in claimed:
            await invoice.aupdate_from(paid=True)
    return claimed


async def mark_paid(invoice_id: UUID) -> Invoice:
    async with db.atomic():
        try:
            async with db.atomic():  # savepoint
                query = Invoice.filter(id=invoice_id).for_update(nowait=True)
                invoice = await query.aget()
        except LockNotAvailable:
            raise InvoiceBusy() from None
        return await invoice.aupdate_from(paid=True)
```

`LockNotAvailable` is a `DatabaseError`; unhandled, it answers `500` like any
other. It also reports a lock wait that ran past a server's lock timeout.

When PostgreSQL, MySQL or MariaDB break a deadlock, the transaction they roll
back raises `hinoki.db.Deadlock`, also a `DatabaseError`. Running the whole
transaction again is safe for the database (inside a savepoint on PostgreSQL only the savepoint is rolled back); whether it is safe for the
application depends on what else the code did, so Hinoki repeats only its own
[generated CRUD writes](https://hinoki.caspel.dev/dev/crud.md#a-deadlocked-write-is-run-again).

| On a locked query | Behavior |
| --- | --- |
| `await qs`, `afirst`, `aget`, `aexists` and their sync forms | Lock the rows they return. Outside a transaction they raise `DatabaseError`; building the query needs none. |
| `select_related` and filters across a relation | PostgreSQL locks only the queried model's rows. MySQL and MariaDB raise `FieldError`: they could not leave the joined rows unlocked. |
| `prefetch_related` | The prefetch queries lock nothing. A scoped prefetch or link `within=` query that uses `for_update` raises `FieldError`. |
| many-to-many conditions | Only the outer rows are locked. |
| `acount`, `apaginate*`, `aproject`, `aget_as`, `aget_or_none_as` and cursor pages | `FieldError`: lock with `limit()` and read the rows instead. |
| `aupdate`, `adelete`, `arestore`, `ahard_delete` | The lock option is ignored; the statement takes its own locks. |

* SQLite has no row locks. Every Hinoki transaction on SQLite already holds the
  database write lock from its start, so plain `for_update()` adds no SQL there
  and a competing transaction waits at its start, up to the busy timeout.
  `nowait` and `skip_locked` raise `FieldError`.
* Do not lock in a generated CRUD `get_queryset`: the list actions count or page
  that query and fail, and a retrieve outside a transaction fails too.
* An `async def` handler that uses `for_update` runs on the Python lane of the
  native server.

## Update with `F` expressions

`F("column") + n` and `F("column") - n` make the database compute the new value
from the stored row, in one statement, so concurrent updates cannot overwrite
each other. They are values of `QuerySet.aupdate`, `Model.aupdate`,
`Model.aupdate_where` and their sync forms:

```python
# notes/apps/billing/stock.py
from typing import Annotated
from uuid import UUID, uuid4

from hinoki import Field
from hinoki.orm import F, Model, pk


class Product(Model):
    id: UUID = pk(default_factory=uuid4)
    stock: Annotated[int, Field(ge=0)] = 0
    sold: int = 0


async def sell(product_id: UUID, quantity: int) -> Product:
    return await Product.aupdate(
        id=product_id, stock=F("stock") - quantity, sold=F("sold") + quantity
    )


async def restock_empty(quantity: int) -> int:
    return await Product.aupdate_where(
        {"stock": 0}, {"stock": F("stock") + quantity}, returning=False
    )
```

Here `sell` raises `ModelValidationError` and changes nothing when the stock
would drop below zero. To update only when enough is left, put that in the
condition instead (`Product.filter(id=pid, stock__gte=n)`), which updates no row.

* The column written and the column read must both be `int`, both `float` or both
  `Decimal`, and neither may be the primary key or an enum; a foreign key cannot
  be written. A column may read another one only when the same update does not
  write it.
* An `int` column takes an `int` amount, a `float` column an `int` or `float`, a
  `Decimal` column a `Decimal` or `int` with no more places than its
  `decimal_places`. Anything else raises `FieldError`; other arithmetic on `F`
  raises `TypeError`.
* `Decimal` arithmetic is refused on SQLite, which stores a `Decimal` as text.
* An instance never holds an expression: `asave`, `acreate`, `abulk_create` and
  `abulk_update` raise `FieldError`.
* `NULL` plus or minus anything stays `NULL`.
* Integer or numeric overflow raises `DatabaseError` with `sqlstate == "22003"`
  and writes nothing. MySQL and MariaDB report it in strict mode, their default;
  other modes are not supported.
* When the written column declares field checks, they run on the new rows inside
  the write's transaction; a failure raises `ModelValidationError` and rolls the
  update back. SQLite integer columns are read back the same way to catch
  overflow. Such an update reads every changed row even with `returning=False`,
  and its count is then the matched rows on every database.
* That check needs a savepoint. Inside a transaction owned by another task (for
  example `asyncio.gather` or `create_task` within `db.atomic()`, or your own
  `run_sync` call from a sync handler) the update raises `DatabaseError` before
  writing: run it in the owning task, or use the sync `update` and
  `update_where` methods. A `def` model hook of a write made from another task
  is refused the same way, sync methods included.
* As for any queryset update, no model hooks run and no events are emitted;
  `@db.timestamps()` stamps the row and a tracked status column written with `F`
  stamps its `changed_at`, even when the amount is zero.

## Create and update

<!-- doctest: skip reason="fragment: Invoice is defined outside this block" -->
```python
# inside an async operation
invoice = await Invoice.acreate(InvoiceIn(reference="INV-8"), customer_id=customer.id)
invoice.paid = True
await invoice.asave()  # updates the changed columns
await invoice.aupdate_from(InvoicePatch(paid=False))
changed = await Invoice.aupdate_where({"id": invoice.id, "paid": False}, {"paid": True})
```

* Keywords set by the server win over values from a `Schema`; a `Schema` never
  carries the primary key.
* `asave()` writes changed columns and refuses a primary-key change.
* `aupdate_where(conditions, values)` puts ownership and state checks in the
  SQL condition: use it for conditional writes instead of read-then-write.
* `QuerySet.aupdate(values)` and `adelete()` act on every matching row, ignore
  ordering and refuse a query with `limit` or `offset`; select the keys first
  and filter on `id__in=[...]`.

On a model decorated with `@db.soft_delete()`, `adelete()` / `delete()` sets the
delete timestamp with a scoped `UPDATE`; use `arestore()` / `restore()` to clear
it, and `ahard_delete()` / `hard_delete()` for a physical `DELETE`. Model
queries are live-only by default; `Model.with_deleted()` and
`Model.only_deleted()` are explicit class-level scopes. Relations use the live
scope too: reverse relations, many-to-many links, and forward
`select_related`/`prefetch_related`, where a referenced soft-deleted row reads
as `None`. A filter across a relation (`parent__name=...`) joins live rows
only.

For `@db.track_status()`, instance saves bump `changed_at` only when the value
actually changes. Bulk `QuerySet.aupdate()` cannot compare stored values and
bumps the timestamp whenever the tracked field appears in `values`, including
when it equals the stored value.

## Writing many rows at once

`abulk_create`, `abulk_update` and `abulk_delete` (sync `bulk_*`) each run in
one transaction, or a savepoint inside an open one:

<!-- doctest: skip reason="fragment: Invoice is defined outside this block" -->
```python
# inside an async operation
rows = await Invoice.abulk_create(
    [
        {"reference": "A-1", "customer_id": customer.id},
        {"reference": "A-2", "customer_id": customer.id},
    ]
)
rows[0].paid = True
await Invoice.abulk_update(rows)  # saves changed rows only
deleted = await Invoice.abulk_delete([rows[0], rows[1].id])  # instances or keys
```

* `abulk_create` takes `Schema` objects or dicts, each carrying every required
  value, and returns the rows in order; defaults, factories, validation and
  hooks apply as for `acreate`. It takes no server keywords: put them in each
  item.
* `abulk_update` refuses an unsaved instance and returns every instance it
  was given, unchanged ones included; `abulk_delete` returns how many
  rows existed, deletes in chunks of at most 10 000 keys and runs no hooks.
* One statement per row (per chunk for deletes): these give atomicity, not a
  batching speed-up.

## Writes that do not read the row back

By default a write returns the stored row (`RETURNING` on PostgreSQL and SQLite,
a follow-up `SELECT` in the same transaction on MySQL and MariaDB).
`returning=False` skips that:

<!-- doctest: skip reason="fragment: Invoice is defined outside this block" -->
```python
# inside an async operation
draft = await Invoice.acreate(reference="D-1", customer_id=customer.id, returning=False)
count = await Invoice.aupdate(id=draft.id, paid=True, returning=False)
count = await Invoice.filter(customer_id=customer.id).aupdate(
    {"paid": False}, returning=False
)
```

| Method | Default | `returning=False` |
| --- | --- | --- |
| `acreate`, `insert` | the stored row | the same instance, holding the sent values |
| `aupdate` | the stored row; `NotFound` when nothing matches | `int` row count; `0`, no `NotFound` |
| `aupdate_where`, `QuerySet.aupdate` | `list` of stored rows | `int` row count |

Nothing is re-read: database-side changes (timestamp precision, numeric scale,
JSON normalization, triggers) are not reflected; read with `aget` when you need
them. `@db.timestamps()` and validation still run. PostgreSQL and SQLite count
matched rows; MySQL and MariaDB count rows whose values changed. A model cannot
declare a field named `returning`.

## Upserts (`aupsert`, `abulk_upsert`)

`Model.aupsert(...)` (and sync `upsert(...)`) inserts a row or updates it on
conflict:

<!-- doctest: skip reason="fragment: Item is defined outside this block" -->
```python
item = await Item.aupsert(
    conflict_target="sku",
    sku="SKU-1",
    category="books",
    qty=10,
)
```

Use a primary key or a unique key for `conflict_target`. An update returns
the stored row even when all assigned values already match. Pass
`update_fields=()` to skip an existing row and return `None` on that
conflict. With `returning=False`, both inserts and updates return `None`.

PostgreSQL and SQLite use `ON CONFLICT`. MySQL and MariaDB require the key
to be declared on the model. Hinoki tries the insert in a transaction, with an
`ON DUPLICATE KEY UPDATE` that changes nothing and locks the duplicate row, so
concurrent upserts of one key wait for each other instead of deadlocking. Then
it locks the row matching the requested key and updates only that row. If only a different unique key conflicts, the write raises
`UniqueViolation`, including with `update_fields=()`.

`abulk_upsert` and `bulk_upsert` write validated rows in bounded batches
inside one transaction. MySQL and MariaDB resolve each row separately and
count one for an insert, two for a changed update and zero for a skipped
or unchanged row.
