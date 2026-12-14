# Pagination

An action opts into page-number pagination with `pagination=PageNumberPagination()`, or into [cursor pagination](https://hinoki.caspel.dev/dev/pagination.md#cursor-keyset-pagination) with `pagination=CursorPagination()`. A size you leave out comes from the application's `pagination` settings group; without settings the defaults are `page_size=20` and `max_page_size=100`. The framework parses and validates `page` and `page_size`, injects a `PageParams` value, and documents both query parameters in OpenAPI.

The Billing app lists invoices a page at a time. The handler asks the model for one page, and `Page.map()` turns its rows into `Schema` instances:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/billing/api.py
from hinoki import RouteGroup
from hinoki.pagination import Page, PageNumberPagination, PageParams

from notes.security import billing_staff

from .models import Invoice
from .schemas import InvoiceOut

invoices = RouteGroup("/invoices", access=billing_staff, atomic=True)


@invoices.get("/", pagination=PageNumberPagination())
async def list_invoices(page: PageParams) -> Page[InvoiceOut]:
    return (await Invoice.all().apaginate(page)).map(InvoiceOut.from_model)
```

Pages are one-based. `page_size` defaults to the strategy's configured size and cannot exceed its maximum. Invalid values produce a validation response before the handler runs; `page` is limited to 1 000 000 000, and longer or larger values answer `422` with the code `le`.

`Page` contains `items`, `page`, `page_size`, `total` and the computed `pages`. Empty result sets have zero pages; a page beyond the end has an empty `items` list. `Page.map()` converts each item while preserving the counts and requested page.

## Defaults for the whole application

`settings.AppSettings` has a `pagination` group, set in code, in the environment or in TOML. With the project's settings class:

```python
# notes/settings.py
from hinoki import settings


class ProjectSettings(settings.AppSettings, prefix="NOTES_"):
    pass
```

```sh
export NOTES_PAGINATION__PAGE_SIZE=25
export NOTES_PAGINATION__MAX_PAGE_SIZE=200
```

The application in `notes/main.py` reads them through `Hinoki(settings=ProjectSettings, ...)`.

Precedence, from strongest to weakest: a size set on the action's `PageNumberPagination(...)`, the application's `pagination` settings, then 20 and 100. Each size is resolved separately, so `PageNumberPagination(page_size=10)` keeps its 10 and takes its maximum from the settings. The result must satisfy `1 <= page_size <= max_page_size`: invalid settings fail when they load, and an action whose own size does not fit the resolved other one (for example `PageNumberPagination(max_page_size=10)` under a settings `page_size` of 25) fails when it is included, naming the action. The generated OpenAPI parameters show the resolved values.

Use the queryset's `apaginate`/`paginate` methods for database rows. They append the primary key as the last sort key (after any `order_by`), so rows with equal sort values keep one position across pages. `Page.of(rows, params)` slices an in-memory sequence and counts that sequence; it is not a substitute for database pagination on large tables.

### Concurrent count and rows

Pass `concurrent=True` to run the `COUNT(*)` and page-row queries together on PostgreSQL or MySQL pools with `max_size >= 2`:

<!-- doctest: skip reason="fragment: invoices is defined outside this block" -->
```python
@invoices.get("/fast", pagination=PageNumberPagination(), atomic=False)
async def list_invoices_fast(page: PageParams) -> Page[InvoiceOut]:
    return (await Invoice.all().apaginate(page, concurrent=True)).map(
        InvoiceOut.from_model
    )
```

Because the two queries check out separate pool connections, they may observe slightly different snapshots under concurrent writes (the same trade-off as any non-transactional read). Inside an active transaction (`atomic=True` or `async with db.atomic():`), on SQLite, or when the pool has `max_size < 2`, `apaginate(..., concurrent=True)` automatically runs the count and row queries sequentially on one connection so transactions preserve read-your-writes and single-connection pools never deadlock.

### Direct schema projection

Use `apaginate_as` (or `paginate_as` in sync handlers) to project rows directly to a `Schema` in Rust without constructing intermediate Python `Model` or `Schema` objects on the response path:

<!-- doctest: skip reason="fragment: invoices is defined outside this block" -->
```python
@invoices.get("/projected", pagination=PageNumberPagination())
async def list_invoices_projected(page: PageParams) -> Page[InvoiceOut]:
    return await Invoice.all().apaginate_as(InvoiceOut, page, concurrent=True)
```

The returned `Page[InvoiceOut]` carries the pre-encoded JSON bytes and owned rows. Returning it from a handler emits the exact same JSON as `(await Invoice.all().apaginate(page)).map(InvoiceOut.from_model)` and passes `validate_response=True` checks. Accessing `.items`, calling `.map()`, or inspecting elements materializes the `InvoiceOut` instances from the owned rows without issuing a second database query. Scalar fields, `select_related`, and 1-level `prefetch_related` (reverse foreign keys and many-to-many) are encoded directly in Rust; schemas with computed fields, hooks, validators, custom `dump()`, or scoped prefetches fall back to normal Python hydration transparently.

## Cursor (keyset) pagination

`pagination=CursorPagination(...)` pages by position instead of by offset. A response carries `next` and `previous` cursors that clients should treat as opaque; the database starts each page at the cursor's row through the sort index, so a page costs the same at any depth, and no `COUNT` runs. Use it for long, growing lists or feeds; keep page numbers when users jump to page *n* or need a total.

<!-- doctest: skip reason="fragment: invoices is defined outside this block" -->
```python
# notes/apps/billing/api.py
from hinoki.pagination import CursorPage, CursorPagination, CursorParams


@invoices.get("/feed", pagination=CursorPagination(page_size=20))
async def feed(page: CursorParams) -> CursorPage[InvoiceOut]:
    return (await Invoice.all().apaginate_cursor(page)).map(InvoiceOut.from_model)
```

```sh
export NOTES_PAGINATION__CURSOR_SECRET="$(openssl rand -hex 32)"
```

`GET /invoices/feed?limit=20` answers `{"items": [...], "next": "<cursor>", "previous": null, "page_size": 20}`. Pass `next` as `cursor` to read forward and `previous` to read back. `next` is `null` on the last page; `previous` is `null` on the first. Generated lists switch with `crud(..., pagination=CursorPagination())` and return the same envelope.

* **Ordering.** The page follows the query's `order_by` (or the model's `ordered_by`), with the primary key appended as the final tie-break, so rows with equal sort values are never skipped or repeated. Sort columns must be non-null `int`, `str`, `uuid`, `datetime` or `float` columns; anything else raises a `FieldError`, and a `crud(...)` whose model ordering is invalid fails at registration with a `RegistrationError` naming the model and column (an ordering added by a custom `get_queryset` is checked on each request). A `str` sort value is bounded: at most 1024 bytes per value, and a whole cursor at most 4096 characters, the same limit for issuing and reading. A page whose boundary row exceeds it, and whose link is needed, answers `422` with the field `cursor` and the code `unencodable` (it never answers `500`); order by a shorter column when values can be long. The queryset's own `limit` and `offset` are ignored.
* **Filters and scope.** The cursor holds a position. `get_queryset`, ownership and tenant policies are applied to every page exactly as for the first one, so a cursor cannot reach rows its holder could not list. On a generated list with [client filters](https://hinoki.caspel.dev/dev/crud.md#filter-order-and-search-the-list), the cursor is also bound to the filters and the `ordering` that the client sent: a cursor used with different ones answers `422` with the code `invalid`. A list without client filters keeps its cursors valid as before. The `ordering` columns of the `FilterSet` must be non-null `int`, `str`, `uuid`, `datetime` or `float` columns, checked when the routes are declared.
* **Signing.** Cursors are signed with HMAC-SHA256 in Rust and bound to the table and the ordering they were issued for, so they are tamper-proof. They are not encrypted: a cursor is base64 and readable, and it contains the sort-key values of the boundary row. Do not order a cursor list by a column whose value must stay private, even when the read `Schema` hides it. The secret comes from `CursorPagination(secret=...)` or `pagination.cursor_secret` and must have at least 32 bytes; without one, including the action fails with a `RegistrationError`. Changing the secret invalidates outstanding cursors.
* **Expiry.** `cursor_ttl_seconds` (setting) or `CursorPagination(ttl=...)` makes a cursor expire; the default never does.
* **Errors.** A tampered, malformed, foreign or differently ordered cursor answers `422` with the field `cursor` and the code `invalid`; an expired one answers `422` with `expired`; an unencodable boundary value answers `422` with `unencodable`. `limit` follows the same bounds as `page_size`.
* **Rust path.** The keyset `WHERE`, the signature, the direction handling and, for a generated plain list, the JSON page are produced in Rust.
* **Indexes.** Index the sort columns in the sort order (for example `(rank DESC, id)`) to get the constant-time pages; without one the database sorts the table for every page.
* **Admin.** The admin lists keep page-number pagination.

The `pagination` settings group also takes `cursor_secret` and `cursor_ttl_seconds`; sizes resolve as described above, and `page_size`/`max_page_size` apply to `limit`. The measurements are in `benchmarks/README.md` (`cursorbench.py`).

## Limit/offset pagination, capping and custom envelopes

Use `LimitOffsetPagination` with `OffsetParams` and `OffsetPage[T]` when an endpoint takes `?limit=N&offset=M`. With response validation enabled, the return annotation must match the page type so the response and OpenAPI document describe the same fields.

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
from typing import Any

from hinoki import http
from hinoki.pagination import (
    LimitOffsetPagination,
    OffsetPage,
    OffsetParams,
)
from hinoki.schema import Schema
from notes.apps.notes.models import Note
from notes.apps.notes.schemas import NoteOut


class NoteEnvelope(Schema):
    items: list[NoteOut]
    count: int


def note_envelope(page: OffsetPage[Any]) -> NoteEnvelope:
    return NoteEnvelope(items=page.items, count=page.total)


@http.get(
    "/notes",
    pagination=LimitOffsetPagination(
        limit=20,
        max_limit=100,
        cap_limit=True,
        envelope=note_envelope,
    ),
)
async def list_notes(page: OffsetParams) -> OffsetPage[NoteOut]:
    return (await Note.all().apaginate_offset(page)).map(NoteOut.from_model)
```

The envelope callable receives the page and must have a concrete return annotation. Hinoki validates and narrows the returned value against that annotation, which also defines the OpenAPI response. In this example, `NoteEnvelope.items` exposes the fields declared by `NoteOut`. A returned page uses the envelope declared on its `pagination=` strategy. A different per-page envelope is rejected.

* Leaving `page_size`/`limit` or `max_page_size`/`max_limit` as `None` takes `settings.pagination.page_size` and `settings.pagination.max_page_size` when the action is included (`20` and `100` without settings). Pass `max_page_size=` or `max_limit=` explicitly on the strategy to raise or lower the ceiling for one action, or pass `max_page_size=MAX_NUMBER` / `max_limit=MAX_NUMBER` (`from hinoki.pagination import MAX_NUMBER`) to lift the cap to the engine's integer limit (`1_000_000_000`, which keeps SQL offsets within signed 64-bit integers). Pass `max_number=` (between `1` and `MAX_NUMBER`) to lower the ceiling accepted for `page` or `offset`.
* `PageNumberPagination` also accepts `cap_page_size=True` (clamping `page_size` to `max_page_size` before computing `offset`) and `envelope=callable` (reshaping the page response).
* On `LimitOffsetPagination`, `cap_limit=True` clamps `limit` to `max_limit` instead of raising `422`.
* Both strategies accept `on_overflow="reject" | "clamp"` (default `"reject"`). With `on_overflow="clamp"`:
  * A `page` or `offset` above `max_number` (including values that would exceed signed 64-bit SQL offsets) answers `200` with an empty `items` list and the real `total` (`count`) without sending an overflowing `OFFSET` to the database. `Page` keeps `pages` from `total` and `page_size`; `OffsetPage` keeps `total`, `limit`, and the clamped `offset` (or any custom `envelope=` fields built from them).
  * A `page_size` above `max_page_size` or a `limit` above `max_limit` is clamped to the maximum instead of answering `422`. Non-integer values and values below `1` (or below `0` for `offset`) still answer `422`.
  * Works on handwritten routes and on `crud(..., pagination=PageNumberPagination(on_overflow="clamp"))` alike.

<!-- doctest: skip reason="imports notes.apps.notes, a project module that is not in this repository" -->
```python
from hinoki import http
from hinoki.pagination import Page, PageNumberPagination, PageParams
from notes.apps.notes.models import Note
from notes.apps.notes.schemas import NoteOut


@http.get(
    "/notes", pagination=PageNumberPagination(max_page_size=100, on_overflow="clamp")
)
async def list_notes_clamped(page: PageParams) -> Page[NoteOut]:
    return (await Note.all().apaginate(page)).map(NoteOut.from_model)
```

* Both read only plain digits by default. `coerce=Coerce.LAX` (`from hinoki.schema import Coerce`), as in `LimitOffsetPagination(coerce=Coerce.LAX)`, also reads the integers a [lax `Schema`](https://hinoki.caspel.dev/dev/schema-validation.md#read-loose-input-coercelax) reads: `?limit=%202%20` and `?limit=%2B2` are `2`, while `2.0` and `two` stay a `422`. The bounds are the same.
* In generated `crud(...)` routes, plain `PageNumberPagination` without `envelope=`, `cap_page_size=True`, `on_overflow="clamp"`, `stable=False` or a custom `max_number=` uses Kiso's native CRUD lane (`wire_list_rows`). Setting any of those options or `LimitOffsetPagination` opts the list route into the Python lane (`python_list_rows`).
* Page and offset lists append the primary key as a final tie-breaker by default (`stable=True`) so pages stay stable. Pass `stable=False` on `PageNumberPagination(stable=False)` or `LimitOffsetPagination(stable=False)` (on a route or in `crud(pagination=...)`), or `stable=False` directly to `QuerySet.apaginate(...)` / `QuerySet.apaginate_offset(...)`, or `stable_order=False` to `crud(...)`, to preserve the queryset's own `ORDER BY` without appending the primary key; see [Customizing generated paths](https://hinoki.caspel.dev/dev/crud.md#customizing-generated-paths-schemas-filters-and-responses). When tie-breaking is off and the `ORDER BY` is not unique (or omitted), rows with equal sort keys may repeat or be skipped across pages.

### Ordering modes example

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
from hinoki import http
from hinoki.pagination import (
    MAX_NUMBER,
    LimitOffsetPagination,
    OffsetPage,
    OffsetParams,
    Page,
    PageNumberPagination,
    PageParams,
)
from notes.apps.notes.models import Note
from notes.apps.notes.schemas import NoteOut


# Default (stable=True): appends the primary key after created_at.
@http.get("/notes/stable", pagination=PageNumberPagination(page_size=20))
async def list_notes_stable(page: PageParams) -> Page[NoteOut]:
    return (await Note.all().order_by("created_at").apaginate(page)).map(
        NoteOut.from_model
    )


# Opt-in (stable=False, lifted limit): keeps ORDER BY "created_at" ASC exactly.
# Rows with equal created_at values may repeat or be skipped across pages.
@http.get(
    "/notes/raw-order",
    pagination=LimitOffsetPagination(
        limit=20,
        max_limit=MAX_NUMBER,
        stable=False,
    ),
)
async def list_notes_raw(page: OffsetParams) -> OffsetPage[NoteOut]:
    return (await Note.all().order_by("created_at").apaginate_offset(page)).map(
        NoteOut.from_model
    )
```

### Parameter bounds, duplicates, envelopes and ordering

| Strategy | Query parameters & accepted range | Repeated query keys | Default response envelope | Ordering rules |
| --- | --- | --- | --- | --- |
| `PageNumberPagination` | `page`: `1..max_number` (default `1`, `max_number` defaults to `1_000_000_000`); `page_size`: `1..max_page_size` (default `20`, `max_page_size` defaults to `100`, up to `MAX_NUMBER`; with `cap_page_size=True`, accepts up to `1_000_000_000` and clamps to `max_page_size`). `on_overflow="clamp"` clamps sizes and answers an empty `200` page beyond `max_number`. `integral_decimal=True` accepts integral decimals (`"2.0"`). Below min: `422` `ge`; above max: `422` `le`; non-integer: `422` `type`. | `repeated="reject"` (default): `422` `duplicate`. `repeated="last"`: keeps the last value. | `{"items": [...], "page": int, "page_size": int, "total": int, "pages": int}` (overridable via `envelope=` or `envelope=ItemsPage`). | `stable=True` (default): appends primary key `ASC` as final tie-breaker if not already in `order_by`. `stable=False`: preserves `order_by` exactly; non-unique orders may repeat or skip rows across pages. |
| `LimitOffsetPagination` | `limit`: `1..max_limit` (default `20`, `max_limit` defaults to `100`, up to `MAX_NUMBER`; with `cap_limit=True`, accepts up to `1_000_000_000` and clamps to `max_limit`); `offset`: `0..max_number` (default `0`, `max_number` defaults to `1_000_000_000`). `on_overflow="clamp"` clamps sizes and answers an empty `200` page beyond `max_number`. `integral_decimal=True` accepts integral decimals (`"2.0"`). Below min: `422` `ge`; above max: `422` `le`; non-integer: `422` `type`. | `repeated="reject"` (default): `422` `duplicate`. `repeated="last"`: keeps the last value. | `{"items": [...], "limit": int, "offset": int, "total": int}` (overridable via `envelope=` or `envelope=ItemsPage`). | `stable=True` (default): appends primary key `ASC` as final tie-breaker if not already in `order_by`. `stable=False`: preserves `order_by` exactly; non-unique orders may repeat or skip rows across pages. |
| `CursorPagination` | `limit`: `1..max_page_size` (default `20`, `max_page_size` defaults to `100`, up to `MAX_NUMBER`); `cursor`: opaque string of `1..4096` chars (optional). Invalid/tampered cursor: `422` `invalid`; expired: `422` `expired`; unencodable boundary: `422` `unencodable`. | `limit` rejected with `422` `duplicate`; `cursor` rejected with `422` `invalid`. | `{"items": [...], "next": str \| null, "previous": str \| null, "page_size": int}`. | Always appends primary key as final tie-breaker (`stable_order=False` is refused with `RegistrationError`). |

### Built-in `ItemsPage` envelope and `Query[Filters]` composition

Pass `envelope=ItemsPage` on `PageNumberPagination(...)` or `LimitOffsetPagination(...)` when a list returns `{"items": [...], "count": N}` without writing a per-resource wrapper function; Hinoki specializes `ItemsPage[T]` from the route's `Page[T]` or `OffsetPage[T]` return annotation for both runtime narrowing and OpenAPI. When every item is exactly the declared schema, the envelope is built from the items as they are and its own compiled check accepts them; an item that needs narrowing is still narrowed to the declared fields, and an item of another type is refused as an invalid response. A dictionary callback and `ItemsPage` answer the same bytes; `ItemsPage` adds one schema construction per page, which `benchmarks/envelopebench.py` measures against a callback.

Manual `@http.get` actions can also combine `Query[Filters]` with `page: OffsetParams` (or `PageParams`) as long as the schema's field names and wire aliases are disjoint from the strategy's pagination parameters (otherwise route binding raises `RegistrationError` naming the conflicting keys):

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
from hinoki import Schema, http
from hinoki.pagination import ItemsPage, LimitOffsetPagination, OffsetPage, OffsetParams
from notes.apps.notes.models import Note
from notes.apps.notes.schemas import NoteOut


class NoteQuery(Schema):
    archived: bool | None = None


@http.get(
    "/notes",
    pagination=LimitOffsetPagination(
        limit=20,
        max_limit=100,
        envelope=ItemsPage,
        repeated="last",
        integral_decimal=True,
        on_overflow="clamp",
    ),
)
async def list_notes_filtered(
    filters: http.Query[NoteQuery], page: OffsetParams
) -> OffsetPage[NoteOut]:
    qs = Note.all()
    if filters.archived is not None:
        qs = qs.filter(archived=filters.archived)
    return (await qs.apaginate_offset(page)).map(NoteOut.from_model)
```

### Adopting a legacy input policy

A service that already answers a fixed set of query shapes (`limit=2.0`, repeated keys, values beyond `1e9`) keeps them by declaring one policy and reusing it on every route, rather than hand-parsing `limit` and `offset`:

```python
from hinoki.pagination import ItemsPage, LimitOffsetPagination
from hinoki.schema import Coerce

LEGACY = LimitOffsetPagination(
    coerce=Coerce.LAX,
    integral_decimal=True,
    repeated="last",
    on_overflow="clamp",
    stable=False,
    envelope=ItemsPage,
)
```

| Input | Default | `LEGACY` above |
|---|---|---|
| `limit=2.0` | `422` | `200`, limit 2 |
| `limit=1&limit=2` | `422` `duplicate` | `200`, limit 2 |
| `offset=1000000001` | `422` | `200`, empty page, real `count` |
| `offset` beyond `2**63 - 1` | `422` | `200`, empty page, no giant `OFFSET` sent to the database |

Input acceptance is independent of the envelope: the policy decides which values parse, `ItemsPage` decides the response shape. A route whose item fields are chosen at run time returns `OffsetPage[JsonObject]` and maps or `dataclasses.replace`s the items, keeping the page metadata.

Forms Hinoki does not accept even with the policy, because they are quirks of other validation libraries rather than part of Hinoki's contract: digit-group underscores (`2_0` read as 20). Beyond-SQL-range values answer an empty `200` instead of a server error.
