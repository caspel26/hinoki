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
when hooks, computed fields, validators, or scoped prefetches are present. On PostgreSQL, `aget_as` on a primary-key equality (`Article.filter(id=7)`) with one or two prefetches sends the main query and the prefetch queries in one pipelined round trip; the prefetch rows are used only when the main query returns exactly that row, so the result and the errors are the same as when they run one after the other. A projected item passes `isinstance`, `dataclasses.is_dataclass`, `dataclasses.asdict`, `dataclasses.replace` and `copy.replace` as the `Schema` itself. `dataclasses.fields(type(item))` sees no fields (the class of a projected item is not the `Schema`); use `dataclasses.fields(item)`.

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
| `.for_update(*, nowait=False, skip_locked=False)` | Lock the returned rows until the transaction ends. See [Lock rows](https://hinoki.caspel.dev/dev/queries-writes.md#lock-rows). |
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
| `startswith` | `reference__startswith="inv-"` | case-insensitive `LIKE` | As `contains`, matched at the start. |
| `endswith` | `email__endswith="@example.com"` | case-insensitive `LIKE` | As `contains`, matched at the end. |
| `iexact` | `title__iexact="the hobbit"` | case-insensitive `LIKE` | Equality ignoring case. |

* `field__ne=value` compiles to `<>` and `field__not_in=[...]` to `NOT IN`: rows
  where the column is `NULL` are not returned. Add an `isnull` filter when they
  matter, or use [`exclude`](https://hinoki.caspel.dev/dev/queries.md#exclude-rows), which keeps them.
* `contains`, `startswith`, `endswith` and `iexact` match text
  case-insensitively and treat `%`, `_` and `\` literally. SQLite folds ASCII
  case only; MySQL and MariaDB assume the `NO_BACKSLASH_ESCAPES` mode is off
  (the default). The MySQL family compares by the column's collation, which by
  default also ignores accents (`cafe` matches `café`). A plain index does not
  serve them.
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

The write guard follows empty membership tests through nested `Q` groups.
For example, `await Item.filter(Q(category="books") | Q(id__not_in=[])).adelete()`
raises `FieldError` because the second branch matches every row. With `&`,
the category still limits the delete.

## Writes and aggregations

Locks, `F` expressions, creates, updates, bulk writes and upserts are on [Write rows](https://hinoki.caspel.dev/dev/queries-writes.md). `group_by` and typed aggregates are on [Aggregations and group by](https://hinoki.caspel.dev/dev/queries-aggregations.md).

## See also

- [Relations](https://hinoki.caspel.dev/dev/relations.md): `select_related` and `prefetch_related`
- [Generate CRUD routes](https://hinoki.caspel.dev/dev/crud.md): `FilterSet` client query parameters
- [Model options](https://hinoki.caspel.dev/dev/model-options.md): `@db.soft_delete()`, `@db.ordered_by()`, `@db.timestamps()`
- [Lifecycle hooks](https://hinoki.caspel.dev/dev/model-hooks.md)
- [Transactions](https://hinoki.caspel.dev/dev/transactions.md)
- [Typing](https://hinoki.caspel.dev/dev/typing.md): what type checkers see for keyword-based methods
