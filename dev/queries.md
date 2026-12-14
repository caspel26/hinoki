# Query and write rows

Queries are explicit: nothing runs until you evaluate a query, values are bound
parameters, and relations load only when you ask. Examples use the Billing
models from [Define models](https://hinoki.caspel.dev/dev/models.md).

## Query rows

=== "Async"

    <!-- doctest: skip reason="fragment: Invoice is defined outside this block" -->
    ```python
    # inside an async operation or handler
    invoice = await Invoice.aget(id=invoice_id)
    maybe = await Invoice.aget_or_none(reference="INV-7")
    unpaid = await Invoice.filter(customer_id=customer.id, paid=False).order_by("reference")
    first = await Invoice.filter(paid=False).afirst()
    count = await Invoice.filter(paid=False).acount()
    page = await Invoice.all().apaginate(PageParams(page=1, page_size=20))
    projected = await Invoice.filter(paid=False).order_by("reference").aproject(InvoiceOut)
    one_projected = await Invoice.aget_as(InvoiceOut, id=invoice_id)
    maybe_projected = await Invoice.aget_or_none_as(InvoiceOut, reference="INV-7")
    ```

=== "Sync"

    <!-- doctest: skip reason="fragment: Invoice is defined outside this block" -->
    ```python
    # inside a sync handler (runs in the bounded worker pool)
    invoice = Invoice.get(id=invoice_id)
    maybe = Invoice.get_or_none(reference="INV-7")
    unpaid = (
        Invoice.filter(customer_id=customer.id, paid=False).order_by("reference").list()
    )
    first = Invoice.filter(paid=False).first()
    count = Invoice.filter(paid=False).count()
    page = Invoice.all().paginate(PageParams(page=1, page_size=20))
    projected = Invoice.filter(paid=False).order_by("reference").project(InvoiceOut)
    one_projected = Invoice.get_as(InvoiceOut, id=invoice_id)
    maybe_projected = Invoice.get_or_none_as(InvoiceOut, reference="INV-7")
    ```

A `QuerySet` is not iterable, so that no loop or serializer runs a query by
accident: iterate the list that `await` or `.list()` returns.

`PageParams` comes from `hinoki.pagination`. `aget` and `aget_as` raise
`Invoice.NotFound` (a 404 in a request) or `MultipleObjectsReturned`. Building a
query (`filter`, `exclude`, `order_by`, `limit`, `offset`, `for_update`,
`select_related`, `prefetch_related`) issues no SQL; awaiting it or calling an evaluation method
does. `aproject` / `project`, `apaginate_as` / `paginate_as`, `aget_as` /
`get_as`, and `aget_or_none_as` / `get_or_none_as` encode eligible scalar,
`select_related`, and 1-level `prefetch_related` (reverse foreign keys and
many-to-many) schemas directly from Rust rows, materializing Python `Schema`
instances lazily from the owned rows if inspected and falling back transparently
when hooks, computed fields, validators, or scoped prefetches are present. A projected item passes `isinstance`, `dataclasses.is_dataclass`, `dataclasses.asdict`, `dataclasses.replace` and `copy.replace` as the `Schema` itself. `dataclasses.fields(type(item))` sees no fields (the class of a projected item is not the `Schema`); use `dataclasses.fields(item)`.

`order_by("author__name")` sorts by a column of a forward relation with a `LEFT JOIN`, so a row with no related row sorts as `NULL` instead of dropping out; `"-author__name"` is descending. An unknown relation (or a reverse or many-to-many one) or column raises `FieldError`.

## Query methods

Every read and write entry point has an async form (`a*`) for `async def`
handlers and a matching sync form for `def` handlers.

### Starting a query on `Model`

| Method | Returns | Behavior |
| --- | --- | --- |
| `Model.all()` | `QuerySet[M]` | All rows (live rows only on `@db.soft_delete()` models). |
| `Model.filter(**conditions)` | `QuerySet[M]` | Shortcut for `Model.all().filter(**conditions)`. |
| `Model.exclude(**conditions)` | `QuerySet[M]` | Shortcut for `Model.all().exclude(**conditions)`. |
| `Model.with_deleted()` | `QuerySet[M]` | Includes soft-deleted rows on `@db.soft_delete()` models. |
| `Model.only_deleted()` | `QuerySet[M]` | Only soft-deleted rows on `@db.soft_delete()` models. |
| `Model.aget(**conditions)` / `Model.get(...)` | `M` | Fetch exactly one row; raises `Model.NotFound` or `MultipleObjectsReturned`. |
| `Model.aget_or_none(**conditions)` / `Model.get_or_none(...)` | `M \| None` | Fetch one row or `None`; still raises `MultipleObjectsReturned` if more than one matches. |

### Chainable `QuerySet` methods

These methods return a new `QuerySet` without touching the database.

| Method | Behavior |
| --- | --- |
| `.filter(**conditions)` | Add one or more `AND` conditions (`field=value` or `field__op=value`). |
| `.exclude(**conditions)` | Keep the rows `.filter(**conditions)` would not return. See [Exclude rows](https://hinoki.caspel.dev/dev/queries.md#exclude-rows). |
| `.for_update(*, nowait=False, skip_locked=False)` | Lock the returned rows until the transaction ends. See [Lock rows](https://hinoki.caspel.dev/dev/queries.md#lock-rows). |
| `.order_by(*names)` | Sort ascending (`"issued_at"`) or descending (`"-issued_at"`). Overrides `@db.ordered_by`. |
| `.limit(count)` | Cap the number of returned rows. |
| `.offset(count)` | Skip the first `count` rows. |
| `.select_related(*names)` | Load forward foreign-key relations in the same query (`JOIN`). See [Relations](https://hinoki.caspel.dev/dev/relations.md). |
| `.prefetch_related(*names, **scoped)` | Load forward, reverse, or many-to-many relations in bounded follow-up queries. Many-to-many links accept scoped querysets (`prefetch_related(tags=Tag.filter(...))`). |

### Evaluating a `QuerySet` (reads)

| Async | Sync | Returns | Behavior |
| --- | --- | --- | --- |
| `await qs` | `qs.list()` | `list[M]` | Fetch all matching model instances. |
| `await qs.afirst()` | `qs.first()` | `M \| None` | First matching row, or `None`. |
| `await qs.aget()` | `qs.get()` | `M` | Exactly one matching row; raises `Model.NotFound` or `MultipleObjectsReturned`. |
| `await qs.acount()` | `qs.count()` | `int` | Count matching rows (ignores `order_by`). |
| `await qs.aexists()` | `qs.exists()` | `bool` | `True` if at least one row matches. |
| `await qs.aproject(Schema)` | `qs.project(Schema)` | `list[S]` | Project matching rows to a `Schema` via the lazy Rust row path when eligible. |
| `await qs.apaginate(params=None, *, concurrent=False, stable=None)` | `qs.paginate(...)` | `Page[M]` | Offset page plus `total`. `concurrent=True` runs rows and count concurrently outside a transaction. `stable` defaults to `params.stable` (`True`); `stable=False` preserves the queryset's `order_by` without appending the primary key. |
| `await qs.apaginate_as(Schema, params=None, *, concurrent=False, stable=None)` | `qs.paginate_as(...)` | `Page[S]` | Offset page projected to `Schema` via the lazy Rust row path (falls back to Python mapping when `stable=False`). |
| `await qs.apaginate_offset(params=None, *, envelope=None, stable=None)` | — | `OffsetPage[M]` | Limit/offset slice plus `total`. `stable` defaults to `params.stable` (`True`). |
| `await qs.apaginate_cursor(params)` | `qs.paginate_cursor(params)` | `CursorPage[M]` | Keyset page using a signed cursor, with no `COUNT` query. |

* `apaginate` runs the count and the page as two statements; concurrent writes
  can make `total` and `items` disagree slightly. `apaginate_cursor` runs one
  statement and no count; see [cursor pagination](https://hinoki.caspel.dev/dev/pagination.md#cursor-keyset-pagination).
* `@db.ordered_by` applies only when a query has no `order_by`. Counts and bulk
  updates ignore it.

### Write and soft-delete methods

| Async | Sync | Target | Behavior |
| --- | --- | --- | --- |
| `Model.acreate(data=None, /, *, returning=True, **values)` | `Model.create(...)` | `Model` | Insert one row from a `Schema` and/or server keywords. |
| `row.asave()` | `row.save()` | instance | Persist changed columns on an existing instance. |
| `row.aupdate_from(data=None, /, **values)` | `row.update_from(...)` | instance | Apply a `Schema` / keywords and save changed columns. |
| `Model.aupdate(*, returning=True, **values)` | `Model.update(...)` | `Model` | Update one row by primary key; raises `NotFound` if missing (`returning=True`). |
| `Model.aupdate_where(conditions, values, *, returning=True)` | `Model.update_where(...)` | `Model` | Conditional `UPDATE` matching `conditions` (supports `field__op`). |
| `qs.aupdate(values, *, returning=True)` | `qs.update(...)` | `QuerySet` | Update all matching rows (refuses `limit`/`offset`). |
| `Model.adelete(**conditions)` / `qs.adelete()` | `delete(...)` | `Model` / `QuerySet` | Delete matching rows (sets delete timestamp on `@db.soft_delete()` models). |
| `row.asoft_delete()` | `row.soft_delete()` | instance | Soft-delete one `@db.soft_delete()` instance. |
| `row.arestore()` / `qs.arestore()` | `restore()` | instance / `QuerySet` | Clear the soft-delete timestamp (`Model.only_deleted().filter(...).arestore()`). |
| `row.ahard_delete()` / `qs.ahard_delete()` | `hard_delete()` | instance / `QuerySet` | Physical SQL `DELETE` on a `@db.soft_delete()` model. |
| `Model.abulk_create(items, *, returning=True)` | `Model.bulk_create(...)` | `Model` | Insert many `Schema` objects or dicts in one transaction/savepoint. |
| `Model.abulk_update(instances)` | `Model.bulk_update(...)` | `Model` | Save changed instances in one transaction/savepoint. |
| `Model.abulk_delete(items)` | `Model.bulk_delete(...)` | `Model` | Delete instances or primary keys in chunks of up to 10 000. |

## Filter operators

`filter(field=value)` and `filter(field__op=value)` accept model field names and
a fixed set of lookup operators compiled in Rust. Every condition in a
`filter(...)` call (or chained `.filter(...).filter(...)`) is combined with
`AND`, values are bound parameters, and SQL identifiers come from model
metadata.

| Lookup | Example | Compiled SQL | Notes |
| --- | --- | --- | --- |
| *(exact)* | `paid=False` | `paid = $1` | Passing `None` (`voided_at=None`) compiles to `IS NULL`. |
| `ne` | `status__ne="draft"` | `status <> $1` | Passing `None` compiles to `IS NOT NULL`. For non-`None` values, `NULL` rows do not match. |
| `gt` | `total__gt=100` | `total > $1` | Rejects `None` (`FieldError`). |
| `gte` | `total__gte=100` | `total >= $1` | Rejects `None` (`FieldError`). |
| `lt` | `total__lt=500` | `total < $1` | Rejects `None` (`FieldError`). |
| `lte` | `total__lte=500` | `total <= $1` | Rejects `None` (`FieldError`). |
| `in` | `status__in=["open", "overdue"]` | `status IN ($1, $2)` | Takes a sequence/set; rejects `str` and `bytes` (`FieldError`) so strings are never split by character. |
| `not_in` | `status__not_in=["void", "draft"]` | `status NOT IN ($1, $2)` | Takes a sequence/set like `in`; refuses `None` inside it. `NULL` rows do not match, except with an empty list, which matches every row. |
| `isnull` | `voided_at__isnull=True` | `voided_at IS NULL` | `False` compiles to `IS NOT NULL`. |
| `contains` | `reference__contains="inv-"` | case-insensitive `LIKE` | Escapes `%`, `_` and `\` literally. Rejected on `Decimal` columns (`FieldError`). |

* `field__ne=value` compiles to `<>` and `field__not_in=[...]` to `NOT IN`: rows
  where the column is `NULL` are not returned. Add an `isnull` filter when they
  matter, or use [`exclude`](https://hinoki.caspel.dev/dev/queries.md#exclude-rows), which keeps them.
* `contains` matches text case-insensitively and treats `%`, `_` and `\`
  literally. SQLite folds ASCII case only; MySQL and MariaDB assume the
  `NO_BACKSLASH_ESCAPES` mode is off (the default).
* Passing `None` with any operator other than exact equality or `ne` raises
  `FieldError`.

### Filtering across relations

* **Forward foreign keys**: traverse a foreign-key relation with `__` and any
  operator above:

  <!-- doctest: skip reason="fragment: Invoice is defined outside this block" -->
  ```python
  invoices = await Invoice.filter(customer__name__contains="acme", paid=False)
  ```

  Hinoki adds the required `JOIN` automatically and matches only live rows when
  the target model uses `@db.soft_delete()`.
* **Many-to-many links**: filter on a target field (`tags__slug="rust"`) or
  test whether any live link exists (`tags__isnull=True` / `False`):

  <!-- doctest: skip reason="fragment: Post is defined outside this block" -->
  ```python
  rust_posts = await Post.filter(tags__slug="rust")
  untagged = await Post.filter(tags__isnull=True)
  ```

  Many-to-many filters compile to a subquery against the bridge table and ignore
  soft-deleted targets. `<link>__isnull` cannot be combined with other
  conditions on the same link.
* **Reverse foreign keys**: filtering from the parent across a reverse relation
  raises `FieldError`; query the child model directly instead.

### Client query filters (`FilterSet`)

For generated CRUD list endpoints, declare accepted HTTP query parameters with
`FilterSet` from `hinoki.filters` instead of passing raw query parameters to
`filter()`. Only declared fields and shapes are accepted; validation and query
compilation run in Rust.

| Declaration | Query string | Behavior |
| --- | --- | --- |
| `paid: Eq[bool]` | `?paid=false` | Exact match (`=`). |
| `status: In[Literal["open", "paid"]]` | `?status=open,paid` | Membership (`IN`, up to 50 comma-separated values). |
| `issued: Range[date]` | `?issued.from=2026-01-01&issued.to=2026-01-31` | Inclusive bounds (`>=` / `<=`); either end is optional (`Bounds[T]`). |
| `search = Search("reference", "notes")` | `?search=inv` | Case-insensitive `contains` matching any listed text column. |
| `ordering = ("issued", "reference")` | `?ordering=-issued` | Allowed sort columns; prefix `-` for descending. |

Supported scalar types for `Eq`, `In`, and `Range` are `bool`, `int`, `float`,
`str`, `Literal["..."]`, `UUID`, `date`, `datetime`, and `Decimal` (optionally
nullable with `| None`). See [Generate CRUD routes](https://hinoki.caspel.dev/dev/crud.md) for full `FilterSet`
usage.

## Reusable queries

A reusable query is a typed class method returning a `QuerySet`. There is no
hidden manager: `Model.all()` means every live row on a soft-delete model and
every row on an ordinary model.

<!-- doctest: skip reason="fragment: Model is defined outside this block" -->
```python
# notes/apps/billing/models.py (continued)
from typing import Self

from hinoki.orm import QuerySet


class Invoice(Model):
    ...  # fields as in Define models
    voided_at: datetime | None = None

    @classmethod
    def open(cls) -> QuerySet[Self]:
        return cls.filter(voided_at=None, paid=False)
```

Pass it where the framework asks for a base query, so every operation sees the
same rows:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/billing/api.py
from typing import Any

from hinoki import API, Caller, admin, crud
from hinoki.filters import Eq, FilterSet
from hinoki.orm import QuerySet

from notes.security import billing_staff

from .models import Invoice
from .schemas import InvoiceOut


class InvoiceFilters(FilterSet):
    paid: Eq[bool]


@crud(
    Invoice,
    path="/invoices",
    read=InvoiceOut,
    access=billing_staff,
    filters=InvoiceFilters,
)
class Invoices(API):
    def get_queryset(self, principal: Caller[Any] | None) -> QuerySet[Invoice]:
        return Invoice.open()


class InvoiceAdmin(admin.ModelAdmin[Invoice]):
    def queryset(self, principal: Caller[Any]) -> QuerySet[Invoice]:
        return Invoice.open()
```

| Rule | Where |
| --- | --- |
| row order | `@db.ordered_by(...)` ([model options](https://hinoki.caspel.dev/dev/model-options.md)) |
| an app-wide policy, such as hiding voided rows | a named class method, used in `get_queryset()` and `ModelAdmin.queryset()` |
| rows that depend on the caller | `get_queryset(principal)` or `ModelAdmin.queryset(principal)` |

!!! warning "Not a security boundary"
    `Model.all()` and raw SQL skip a reusable query. Keep ownership and
    permissions in `access=`, `owner=` and `ModelAdmin.can()`.

## Exclude rows

`exclude(**conditions)` is the exact complement of `filter(**conditions)`: on the
same query, every row is returned by one of the two and never by both. Rows for
which the condition is unknown, because the column is `NULL` or the related row
is missing, are therefore kept by `exclude`:

<!-- doctest: skip reason="fragment: Invoice is defined outside this block" -->
```python
# inside an async operation
others = await Invoice.exclude(reference="INV-7")
open_or_new = await Invoice.filter(customer_id=customer.id).exclude(paid=True)
elsewhere = await Invoice.exclude(customer__name__contains="acme")
both = await Invoice.exclude(paid=True, reference="INV-7")  # NOT (a AND b)
each = await Invoice.exclude(paid=True).exclude(reference="INV-7")  # NOT a AND NOT b
```

| Query | A row whose `state` is `NULL` |
| --- | --- |
| `filter(state="closed")` | not returned |
| `filter(state__ne="closed")` | not returned |
| `filter(state__not_in=["closed"])` | not returned |
| `exclude(state="closed")` | returned |

* Lookups and forward relations work as in `filter`; `exclude()` without
  conditions returns the same query.
* Reverse relations are refused as in `filter`. Many-to-many keys raise
  `FieldError`: filter the related ids first and use `id__not_in`.
* `exclude(...)` counts as a condition for `adelete()` and `aupdate()`, unless it
  matches every row: `exclude(id__in=[])`, like `filter(id__not_in=[])`, reads
  all rows, and a write (`aupdate`, `aupdate_where`, `adelete`, `arestore`,
  `ahard_delete` and their sync forms) with no other condition raises
  `FieldError`.
* A negated condition compiles to `(...) IS NOT TRUE`, which a plain index range
  does not serve, as with `<>`.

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

## Boolean filters with `Q`

Combine conditions with `&` (AND), `|` (OR) and `~` (NOT) using `Q` from
`hinoki.orm`:

<!-- doctest: skip reason="fragment: Item is defined outside this block" -->
```python
from hinoki.orm import Q

items = await Item.filter((Q(category="books") & Q(qty__gte=10)) | Q(featured=True))
non_sale = await Item.filter(~Q(note="sale"))
```

Negation compiles to `(...) IS NOT TRUE`, matching `NULL` rows as well. Forward
foreign-key lookups (`author__name`) work inside `Q`; many-to-many lookups are
refused so outer rows never multiply. Nesting is bounded to 16 levels.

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

PostgreSQL and SQLite compile to `ON CONFLICT (...) DO UPDATE` (or `DO NOTHING`
with `update_fields=()`), while MySQL and MariaDB compile to
`ON DUPLICATE KEY UPDATE` (or `INSERT IGNORE`). `abulk_upsert` / `bulk_upsert`
write validated rows in bounded batches inside a single transaction.

## Typed aggregations and `group_by`

`QuerySet` provides `asum`, `aavg`, `amin`, `amax`, `aaggregate` and
`group_by(...)` (with sync twins `sum`, `avg`, `min`, `max`, `aggregate`):

<!-- doctest: skip reason="fragment: Item is defined outside this block" -->
```python
from hinoki.orm import Count, Max, Sum

total = await Item.all().asum("qty")
by_category = (
    await Item.all()
    .group_by("category")
    .order_by("-total_qty")
    .aaggregate(n=Count(), total_qty=Sum("qty"), max_price=Max("price"))
)
```

Results are coerced to typed Python values (`int`, `float`, `Decimal`,
`datetime`, `None`) rather than partial `Model` instances. Soft-delete scopes
still apply.

### Distinct values, days, hours and related columns

`Count(column, distinct=True)` counts each different value once. A `group_by`
key can also be a column across one forward relation, `TruncDay(column, tz=None)`,
or `TruncHour(column, tz=None)` on a `datetime` column:

<!-- doctest: skip reason="fragment: Rating is defined outside this block" -->
```python
from zoneinfo import ZoneInfo

from hinoki.orm import Count, TruncDay, TruncHour

by_plan = (
    await Rating.all()
    .group_by("user__plan")
    .aaggregate(voters=Count("user_id", distinct=True))
)
# [{"user__plan": "free", "voters": 12}, {"user__plan": "pro", "voters": 4}]

per_day = await (
    Rating.all()
    .group_by(TruncDay("created_at"))
    .order_by("created_at__day")
    .aaggregate(Count())
)
# [{"created_at__day": date(2026, 3, 1), "count": 3}, ...]

rome = ZoneInfo("Europe/Rome")
per_hour = await (
    Rating.all()
    .group_by(TruncHour("created_at", tz=rome))
    .order_by("created_at__hour")
    .aaggregate(Count())
)
# [{"created_at__hour": datetime(2026, 6, 2, 1, tzinfo=rome), "count": 1}, ...]
```

- `TruncDay` returns a `date` under `<column>__day`; `TruncHour` returns an
  aware `datetime` under `<column>__hour`. Only buckets that have rows appear.
  [Group by local day or hour](https://hinoki.caspel.dev/dev/queries.md#group-by-local-day-or-hour) covers `tz`.
- A related key keeps the rows that have no related row, grouped under `None`.
  A soft-deleted related row counts as absent. Reverse and many-to-many
  relations, and paths through two relations, raise `FieldError`.
- Where `None` sorts in `order_by` depends on the database: PostgreSQL puts it
  last in ascending order, SQLite, MySQL and MariaDB put it first.
- Without an alias, a distinct count is named `<column>__count_distinct`. Only
  `Count` takes `distinct`, and SQLite refuses it on a `Decimal` column, which
  it stores as text.
- An aggregate cannot be named like a key, and a key's result name is limited
  to 63 characters. Both raise `FieldError`.

### Group by local day or hour

`TruncDay(column, tz=...)` and `TruncHour(column, tz=...)` group a `datetime`
column by the calendar day or the hour in a named IANA zone. Pass a
`ZoneInfo` from the standard library:

<!-- doctest: skip reason="needs PostgreSQL, run by tests/docsgroupbylocaltest.py" -->
```python
from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from hinoki.orm import Count, Model, TruncDay, TruncHour, uuid_pk


class Order(Model, table="orders"):
    id: UUID = uuid_pk()
    created_at: datetime


rome = ZoneInfo("Europe/Rome")

# inside an async operation or handler
per_day = await (
    Order.all()
    .group_by(TruncDay("created_at", tz=rome))
    .order_by("created_at__day")
    .aaggregate(Count())
)
# [{"created_at__day": date(2026, 3, 29), "count": 3}, ...]

per_hour = await (
    Order.all()
    .group_by(TruncHour("created_at", tz=rome))
    .order_by("created_at__hour")
    .aaggregate(Count())
)
# [{"created_at__hour": datetime(2026, 3, 29, 0, tzinfo=rome), "count": 1}, ...]
```

The bucket values are wall-clock values in that zone:

- `TruncDay` gives a `date`: the local calendar day.
- `TruncHour` gives an aware `datetime` whose `tzinfo` is the zone and whose
  `fold` is `0`: the local hour.
- On a spring-forward day (2026-03-29 in Rome) the day is one bucket of
  23 hours, and the skipped 02:00 hour has no bucket: a row at 01:30 UTC is
  counted under 03:00.
- On an autumn-fallback day (2026-10-25 in Rome) the day is one bucket of 25
  hours. The repeated 02:00 hour is one bucket that counts the rows of both
  occurrences, with `fold=0`.

The zone is set per key, and the backend decides what it accepts:

| Backend | `tz=None` or `ZoneInfo("UTC")` | Any other `ZoneInfo` |
| --- | --- | --- |
| PostgreSQL | UTC | Buckets in that zone, computed by PostgreSQL |
| SQLite, MySQL, MariaDB | UTC | `FieldError` before the query runs |

- `tz=None` means UTC. It does not fall back to `settings.timezone`.
- `tz` must be `None` or a named `ZoneInfo`, such as `ZoneInfo("Europe/Rome")`
  or `ZoneInfo("UTC")`. A `datetime.timezone` (including `datetime.UTC`), a zone
  name string or a `ZoneInfo` loaded from a file without a name raises
  `FieldError` when the key is created.
- The column must be a `datetime`. Timestamps are stored in UTC, so the buckets
  are computed from the stored UTC instant.

## See also

- [Relations](https://hinoki.caspel.dev/dev/relations.md): `select_related` and `prefetch_related`
- [Generate CRUD routes](https://hinoki.caspel.dev/dev/crud.md): `FilterSet` client query parameters
- [Model options](https://hinoki.caspel.dev/dev/model-options.md): `@db.soft_delete()`, `@db.ordered_by()`, `@db.timestamps()`
- [Lifecycle hooks](https://hinoki.caspel.dev/dev/model-hooks.md)
- [Transactions](https://hinoki.caspel.dev/dev/transactions.md)
- [Typing](https://hinoki.caspel.dev/dev/typing.md): what type checkers see for keyword-based methods
