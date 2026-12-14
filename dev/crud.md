# Generate CRUD routes

`crud(...)` generates model-backed routes: list and retrieve always, create, update and delete when you ask for them. Use it as a value in `routes.py` for plain CRUD, or apply it to an `API` class to add hooks and handwritten actions ([class-based APIs](https://hinoki.caspel.dev/dev/class-endpoints.md)). For public signatures and option details, see the [generated CRUD API reference](https://hinoki.caspel.dev/dev/reference/crud.md).

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/billing/routes.py
from hinoki import Includable, crud

from notes.security import billing_staff

from .models import Invoice
from .schemas import InvoiceIn, InvoiceOut, InvoicePatch

routes: list[Includable] = [
    crud(
        Invoice,
        path="/invoices",
        read=InvoiceOut,
        create=InvoiceIn,
        update=InvoicePatch,
        delete=True,
        access=billing_staff,
    ),
]
```

<!-- doctest: skip reason="fragment: derive is defined outside this block" -->
```python
# notes/apps/billing/schemas.py (continued)
@derive(Invoice, only=("reference", "paid"), partial=True)
class InvoicePatch(Schema): ...
```

## Generated actions

| Keyword | Action | Method and path | Success |
| --- | --- | --- | --- |
| always | `list` | `GET /invoices` | `Page[InvoiceOut]` |
| always | `retrieve` | `GET /invoices/{item_id}` | `InvoiceOut` |
| `create=InvoiceIn` | `create` | `POST /invoices` | `201`, `InvoiceOut` |
| `update=InvoicePatch` | `update` | `PATCH /invoices/{item_id}` | `200`, `InvoiceOut` |
| `delete=True` | `delete` | `DELETE /invoices/{item_id}` | `204`, no body |

Writes run in a transaction. `pagination=` selects the pagination policy of the list route: `PageNumberPagination()` (the default) or `CursorPagination()` for keyset [cursor pagination](https://hinoki.caspel.dev/dev/pagination.md#cursor-keyset-pagination). `omit=` takes any generated action name (`"list"`, `"retrieve"`, `"create"`, `"update"`, `"delete"`) to drop it so you can omit it or write your own handler instead. The generated actions are ordinary routes, visible to OpenAPI, `hinoki routes` and the route registry; nothing is registered at import time.

### Access per action

`access=` takes one `Access`, which protects **every** generated action including reads, or `CrudAccess` to set actions apart. An action without its own entry uses `default`; `None` means public:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/billing/routes.py (variant)
from hinoki.resources import CrudAccess

from notes.security import billing_admin, billing_staff

access = CrudAccess(
    default=billing_staff, list=None, retrieve=None, delete=billing_admin
)
```

Here list and retrieve are public, create and update need `billing_staff`, delete needs `billing_admin`. Unknown action names raise `TypeError`. Generated writes always need a policy: a write left without one raises `RegistrationError` (when a `@crud` class is declared, or when a `crud(...)` value is included) unless you pass `public_writes=True` on purpose. The `access=` of `crud(...)` covers generated actions only; on a protected `@crud` class (any resource where at least one generated action has an `Access` policy), every handwritten action must declare `access=...` explicitly (or `access=None` to make it public on purpose), and omitting `access=` raises `RegistrationError` when the class is declared.

Rules see a generated action under the module that declares the `crud(...)` value: the value in `notes/apps/billing/routes.py` produces `notes.apps.billing.routes.InvoiceCrud.list`, `.retrieve`, `.create`, `.update` and `.delete`, and the class form uses its class (`notes.apps.billing.api.Invoices.list`). So the scaffold's `match="notes.*"` rules check them, and a public list goes in `except_` like any other action:

<!-- doctest: skip reason="fragment: Actions is defined outside this block" -->
```python
Actions.require_access(
    match="notes.*",
    except_=["notes.api.health", "notes.apps.billing.routes.InvoiceCrud.list"],
)
```

The same names select [MCP tools](https://hinoki.caspel.dev/dev/app-mcp.md#choose-the-tools): `tools=["notes.apps.billing.*"]` also publishes the generated reads, and the writes with `allow_writes=True`.

How the name is chosen:

* A shared helper that wraps `crud(...)` and is called at the top level of a feature module names the actions after that feature module, not after the helper's module.
* `name="ArchiveCrud"` sets the class name; `name="notes.apps.archive.ArchiveCrud"` sets the module too. Pass it when the value is built deeper (a factory that calls another factory, or a function run from `main.py`), or when one module declares two `crud(...)` values for the same model. `name=` is for the function form only.
* Two different classes whose actions would share a name raise `RegistrationError` when included, naming both paths, so one `except_` entry, waiver or MCP pattern never covers both by accident.
* One value mounted twice (`Mount("/a", notes)` and `Mount("/b", notes)`) keeps one name, as any `API` class or function does: an exception for it covers both mounts.

## Filter, order and search the list

Declare what a client may ask for in a `FilterSet` and pass it as `filters=`. It works for `crud(...)` as a value and as `@crud(...)` on an `API` class.

```python
# notes/apps/billing/filters.py
from datetime import date
from typing import Literal

from hinoki.filters import Eq, FilterSet, In, Range, Search


class InvoiceFilters(FilterSet):
    paid: Eq[bool]
    status: In[Literal["open", "paid", "overdue"]]
    issued: Range[date]
    search = Search("reference", "customer_name")
    ordering = ("issued", "reference")
```

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/billing/routes.py
from hinoki import crud

from notes.apps.billing.filters import InvoiceFilters

invoices = crud(
    Invoice,
    path="/invoices",
    read=InvoiceOut,
    access=billing_staff,
    filters=InvoiceFilters,
)
```

| Declaration | Request | Meaning |
| --- | --- | --- |
| `paid: Eq[bool]` | `?paid=false` | equals the value |
| `status: In[...]` | `?status=open,overdue` | equals any of at most 50 comma-separated values |
| `issued: Range[date]` | `?issued.from=2024-01-01&issued.to=2024-03-31` | inclusive bounds, either one optional |
| `discount: Eq[int \| None]` | `?discount.null=true` | no value (`true`) or a value (`false`); only for a nullable column and a `T \| None` argument |
| `search = Search("reference", "customer_name")` | `?search=acme` | the text is contained in any of the columns, ignoring case; `%` and `_` are literal |
| `ordering = ("issued", "reference")` | `?ordering=-issued,reference` | sort keys from the list, `-` for descending |

Each attribute name is the column it filters. Types are `bool`, `int`, `float`, `str`, `UUID`, `date`, `datetime` (an RFC 3339 instant, read as UTC), `Decimal` and `Literal[...]` of strings; an `Eq`, `In` or `Range` is also what the typed OpenAPI parameter documents. A bool, UUID or `Literal` has no `Range`. An empty value (`?paid=`) is ignored.

Without `filters=` a generated list ignores query parameters it does not know (`?name=x` returns the unfiltered page); with `filters=` an unknown one is a `422`, as described below.

A name that is not declared, an operator that the field does not have (`?paid.from=1`), a value of the wrong type or outside the `Literal`, a repeated parameter, an ordering key outside `ordering`, or a value that is too long is a `422` listing every problem with its `path` and a `code` (`type`, `choice`, `unknown`, `operator`, `duplicate`, `too_long`, `too_many`); the message never repeats the client's value. Values are parsed and coerced in Rust, bound as parameters and never become SQL text, and column names come only from the declaration, checked against the model when the routes are declared.

SQLite keeps a `Decimal` column as text, which compares by spelling and orders alphabetically, not numerically. A `Range[Decimal]` filter (`?amount.from=...`/`?amount.to=...`) or an `ordering` entry naming a `Decimal` column is a `422` there, with `code` `unsupported` and `path` naming the field (or `ordering`); only equality (`Eq`, `In`, `.null`) is checked against a `Decimal` column on SQLite. PostgreSQL and MySQL compare and order a `Decimal` numerically and accept the full `Range`.

A filter's produced names (its own name, `.from`/`.to` for a `Range`, `.null` when nullable, plus `search` and `ordering` when declared) must not collide with the pagination parameters (`page`/`page_size`, or `cursor`/`limit`): a `FilterSet` that does is refused when the routes are declared, for `crud(...)` and for a manual `@http.get` action alike.

The list applies, in this order: `get_queryset(principal)` (tenant and visibility), the client's filters combined with AND on top of it, the `filter_queryset` hook, the client's ordering and then pagination. A client filter can only narrow what `get_queryset` returned. The client's `ordering` replaces the order that `get_queryset` or the model set, always ends with the primary key so pages are stable, and without it that order stays.

`filter_queryset(self, query, params, principal)` is an optional hook of the class form; `params` is the `InvoiceFilters` instance (`params.paid`, `params.status` as a list, `params.issued` as `Bounds(from_, to)`, `params.search_term`, `params.is_null("discount")`, each `None` when the client did not send it):

<!-- doctest: skip reason="fragment: Invoice is defined outside this block" -->
```python
# notes/apps/billing/api.py
from typing import Any

from hinoki import API, Caller, crud
from hinoki.orm import QuerySet


@crud(
    Invoice,
    path="/invoices",
    read=InvoiceOut,
    access=billing_staff,
    filters=InvoiceFilters,
)
class Invoices(API):
    def filter_queryset(
        self,
        query: QuerySet[Invoice],
        params: InvoiceFilters,
        principal: Caller[Any] | None,
    ) -> QuerySet[Invoice]:
        if params.paid is None:
            return query.filter(archived=False)
        return query
```

The Tracker example's [`TaskFilters`](https://github.com/caspel26/hinoki/blob/main/examples/tracker/tracker/apps/tasks/filters.py) and its `Tasks` class in [`api.py`](https://github.com/caspel26/hinoki/blob/main/examples/tracker/tracker/apps/tasks/api.py) show a filtered, owner-scoped list.

The filters belong to the `list` action: `omit=("list",)` with `filters=` is refused. With `CursorPagination` the ordering columns must be non-null `int`, `str`, `UUID`, `datetime` or `float` columns, and a cursor is bound to the filters and ordering of the request that issued it ([details](https://hinoki.caspel.dev/dev/pagination.md#cursor-keyset-pagination)). On Kiso, a filtered list with `PageNumberPagination` and no custom `get_queryset` or `filter_queryset` hook runs on the native generated-CRUD list lane (with `CursorPagination` or custom hooks staying on the Python lane, where rows are still encoded in Rust); the [admin](https://hinoki.caspel.dev/dev/admin.md) lists have their own filters and do not use this one. A `FilterSet` also works on its own: `InvoiceFilters.parse({"paid": ["true"]})` returns the typed instance or raises `ValidationError`.

## Hooks in the class form

Apply `@crud(...)` to a class whose bases are `API` or other `API` subclasses (see [Share helpers through a base class](https://hinoki.caspel.dev/dev/crud.md#share-helpers-through-a-base-class)). These methods change what the generated actions do; every other decorated method is a handwritten action:

When `detail=` supplies a retrieve schema, its model and fields are checked at
registration just like the `read=` schema. Relation ID fields also need a link
scope, for example `detail=InvoiceDetail, links={"tags": all_rows(Tag)}`.
A custom `to_schema` hook may supply fields that are not model columns.

| Hook | Called for | Purpose |
| --- | --- | --- |
| `get_queryset(principal)` | every action | The base query: tenant or visibility filters. Builds a query, does no I/O |
| `filter_queryset(query, params, principal)` | list | Narrows the list after the client's [filters](https://hinoki.caspel.dev/dev/crud.md#filter-order-and-search-the-list); `params` is the `FilterSet` instance |
| `to_schema(item)` | every answer | A response shape that needs loaded relations |
| `written_queryset(principal)` | after a write | Loads response relations of the written row |
| `store(values, principal)` | create | Creates the row |
| `change(item, scoped_queryset, values, principal)` | update | Updates the row |
| `remove(item, scoped_queryset, principal)` | delete | Deletes the row |

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/billing/api.py
from typing import Any

from hinoki import API, Caller, crud

from notes.security import billing_staff

from .models import Invoice
from .schemas import InvoiceIn, InvoiceOut


def normalised(reference: str) -> str:
    return reference.strip().upper()


@crud(
    Invoice, path="/invoices", read=InvoiceOut, create=InvoiceIn, access=billing_staff
)
class Invoices(API):
    async def store(self, values: dict[str, Any], principal: Caller[Any]) -> Invoice:
        values["reference"] = normalised(str(values["reference"]))
        return await Invoice.acreate(**values)
```

Each hook may be `def` or `async def`. Sync hooks run on Hinoki's bounded executor and use the sync ORM methods (`Invoice.create(**values)`); async hooks run on the event loop and use the async ones. A sync hook must not return an un-awaited coroutine.

When reads are public, `principal` is `None`; when the action has an access policy, it is the authenticated `Caller`. When every generated action that calls a hook has an access policy, you can annotate the parameter with a non-optional `Caller[User]` (no `| None` guard needed). At class declaration Hinoki checks that no public generated action can call a hook expecting a non-optional `Caller[...]`, and that `Caller[User]` matches the user type of a parameterized `BaseAuth[User]` provider; any mismatch raises `RegistrationError`. For mixed public/protected resources, annotate `Caller[User] | None` (or `Caller[Any] | None`).

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/billing/api.py (protected CRUD with typed Caller)
from hinoki import API, Caller, crud
from hinoki.orm import QuerySet

from notes.security import StaffUser, billing_staff

from .models import Invoice
from .schemas import InvoiceOut


@crud(Invoice, path="/invoices", read=InvoiceOut, access=billing_staff)
class Invoices(API):
    def get_queryset(self, caller: Caller[StaffUser]) -> QuerySet[Invoice]:
        return Invoice.filter(account_id=caller.user.account_id)
```

Apply visibility filters (such as `archived=False`) in `get_queryset` or `filter_queryset`, and enforce mandatory tenant or account boundaries with [`RowScope`](https://hinoki.caspel.dev/dev/crud.md#mandatory-row-scope) via `scope=`; `owner=` is an independent write safeguard, not read authorization. Relations are never loaded implicitly: load them in `to_schema`, and in `written_queryset` for the answer to a write, independently of filters that might hide the changed row from later list requests. Writes are constrained by the mandatory `scope=`, the query of `get_queryset`, the primary key and the owner column inside the mutation statement. `change` and `remove` must write through that `scoped_queryset` (call `super()` to keep the default mutation).

With `owner=` and generated reads, Hinoki issues a `UserWarning` when neither `scope=` nor a `get_queryset` override bounds the reads. The warning is attributed to the resource declaration. Set `scope=`, override `get_queryset`, or omit the read actions. For intentionally public reads, a standard-library warning filter matching `<Model>: owner=<column> constrains writes only` preserves native-lane eligibility.

### Share helpers through a base class

The decorated class may derive from `API` subclasses that hold helpers and extra routes shared by several resources. The generated actions come first in the method resolution order. A base may supply a hook (a `get_queryset` that builds the owner-scoped query, say), and the decorated class overrides it by declaring it. Two unrelated bases that declare the same hook are a `RegistrationError` naming both, because the method resolution order would pick one silently: declare the hook on the decorated class and call `super()` or the base you want. [`hinoki doctor --action`](https://hinoki.caspel.dev/dev/crud.md#inspect-the-generated-routes) names the class that supplied each hook. A base that is itself a `crud(...)` resource, or that declares `list`, `retrieve`, `create`, `update` or `delete` while `crud(...)` generates it, raises `RegistrationError`. Routes of the base are mounted under the CRUD path.

<!-- doctest: skip reason="fragment: API is defined outside this block" -->
```python
class UserOwned(API):
    def owner_label(self) -> str:
        return "owned"

    @http.get("/stats")
    async def stats(self) -> dict[str, str]:
        return {"label": self.owner_label()}


@crud(Device, path="/devices", read=DeviceOut)
class Devices(UserOwned):
    async def get_queryset(self, principal: Any) -> Any:
        return Device.filter(label=self.owner_label())
```

### Rows owned by a base class: `OwnedMixin`

Use a mixin when several resources of one project share the same owner
criterion; use `scope=owned_by(...)` when one resource needs it. `OwnedMixin`
is plain Python inheritance: it declares `owner_column`, optionally
`owner_claim` and `owner_key`, and builds the same `owned_by(...)` row scope,
so lookups, updates and deletes follow the single scope implementation. It adds
no hook, so it composes with a base that supplies `get_queryset`.

<!-- doctest: skip reason="fragment: Note and NoteOut are defined outside this block" -->
```python
from hinoki.resources import OwnedMixin, from_user


class UserOwned(OwnedMixin):  # application mixin: one project convention
    owner_column = "user_id"
    owner_key = from_user("id")


@crud(Note, path="/notes", read=NoteOut, delete=True, access=signed_in)
class Notes(UserOwned): ...
```

Redeclaring an owner attribute on the decorated class is the override. Passing
`crud(scope=...)` next to the mixin, or two unrelated bases supplying the same
owner attribute, is a `RegistrationError` naming both declarations. The
function form of `crud(...)` does not take mixins. `hinoki doctor --action`
and its JSON show `scope from:` with the class that supplied each attribute.

Naming: a *mixin* is Python inheritance, a *scope* or *policy* is behaviour
Hinoki composes from a declaration, and a *hook* is one visible phase of a
route. ### Soft delete and restore: `SoftDeleteMixin`

For a `@db.soft_delete()` model the list, retrieve and update already hide
deleted rows and the generated `delete` marks them. `SoftDeleteMixin` shares
the one remaining part, `POST /{item_id}/restore`, across resources: it reads
`Model.only_deleted()` narrowed by the row scope (another owner's deleted row
is a 404, a live row is a 404), calls `arestore()` in the route's transaction
and answers the `read` schema through `to_schema`. Restoring needs the
`update` access. Declare your own `restore` to replace it; a model that is not
a soft-delete model is a `RegistrationError`.

<!-- doctest: skip reason="fragment: Note and NoteOut are defined outside this block" -->
```python
@crud(Note, path="/notes", read=NoteOut, delete=True, access=signed_in)
class Notes(UserOwned, SoftDeleteMixin): ...
```

The handwritten equivalent is a `@http.post("/{item_id}/restore", access=...,
atomic=True, errors=(NotFound,))` method of about nine lines plus its imports,
repeated per resource. A value held by a soft-deleted row stays reserved for a
unique column. `hinoki doctor --action` shows `restore: ...SoftDeleteMixin`.

### Tenant scope: `TenantMixin`

`TenantMixin` is `OwnedMixin` whose owner is the verified `tenant` claim
compared with `tenant_id`. It is the same row scope, so another tenant's row is
a 404 on read, update, delete and restore. Redeclare `owner_column` or
`owner_claim` to name other ones; the second resource below keeps the mixin and
changes only the column.

<!-- doctest: skip reason="fragment: models and schemas are defined outside this block" -->
```python
@crud(Doc, path="/docs", read=DocOut, access=signed_in)
class Docs(TenantMixin): ...


class OrgScoped(TenantMixin):
    owner_column = "org_id"


@crud(Invoice, path="/invoices", read=InvoiceOut, access=signed_in)
class Invoices(OrgScoped): ...
```

### Mutation audit: `AuditMixin`

`AuditMixin` calls one of two methods per generated `create`, `update`,
`delete` (and `restore`) with an `AuditEvent(action, model, key, actor, phase)`:

| Method | Runs | If it raises |
| --- | --- | --- |
| `audit(event)` | inside the write's transaction | the write rolls back |
| `audit_after_commit(event)` | after the commit | logged; the write stays |

Neither runs when the write fails or the row is outside the scope. Both do
nothing by default; override the one you need. A class that overrides either runs
its generated actions on the Python lane, because Rust cannot call the method.
`hinoki doctor --action` shows `audit: audit from ..., audit_after_commit from ...`.

### Filterable lists need no mixin

`crud(filters=..., pagination=...)` with a `FilterSet` already composes
filters, allowed orderings, pagination and the typed envelope declaratively
(see [Filter, order and search the list](https://hinoki.caspel.dev/dev/crud.md#filter-order-and-search-the-list)),
and mixins combine with it: `class Notes(UserOwned, SoftDeleteMixin)` plus
`filters=NoteFilters` narrows only what the scope returned.

## Field selection: `fields=`

`crud(fields=True)` lets the list and the detail take `?fields=id,title` and answer
only those fields. The allowlist is the public `read` schema (the detail schema for
the detail); `fields=("id", "title")` narrows it. A name outside the allowlist, a
repeated `fields` or more than 64 names is a `422`, so a request can never show a
field the schema leaves out. Without `?fields=` the answer is unchanged.

<!-- doctest: skip reason="fragment: Doc, DocOut and access are defined outside this block" -->
```python
@crud(Doc, path="/docs", read=DocOut, access=access, fields=True)
class Docs(UserOwned): ...
```

The projection runs after the row scope and the filters, on the Python lane. It
does not combine with a custom pagination envelope, and it selects top-level names
only (no `author.name`).

## Domain actions and child resources

A domain action (close, revoke, unredeem) is a handwritten action of the `@crud` class
with its own `access=` and `atomic=True`. `self.scoped_rows(principal)` gives the rows
the generated detail would show (`get_queryset` narrowed by the row scope);
`self.scoped_row(item_id, principal)` gives one, and a missing id and another
owner's row are the same `404`. The rule stays in a plain function that receives the
row and writes through `row.aupdate_within(rows, ...)`, so the write cannot leave the
boundary; an `APIError` it raises rolls the transaction back.

<!-- doctest: skip reason="fragment: Ticket, TicketOut, access and close_ticket are defined outside this block" -->
```python
@crud(Ticket, path="/tickets", read=TicketOut, access=access)
class Tickets(TenantMixin):
    @http.post("/{item_id}/close", access=access, atomic=True)
    async def close(self, item_id: UUID, caller: Caller[object]) -> TicketOut:
        rows = await self.scoped_rows(caller)
        ticket = await rows.filter(id=item_id).aget()
        return await close_ticket(ticket, rows)
```

A child resource (a membership, a comment) needs no new declaration: a mixin's
`owner_column` takes a forward relation path (`owner_column = "team__tenant_id"`),
so reads and deletes go through the parent, and a create or update whose parent is
outside the scope answers `422 unknown_reference` and writes nothing (see
[scoping through forward relations](https://hinoki.caspel.dev/dev/crud.md#scoping-through-forward-relations)).

## Mandatory row scope

Use `RowScope` (`from hinoki.resources import RowScope`) to declare a reusable row boundary shared by generated CRUD, handwritten actions and many-to-many links:

* `RowScope.by(Invoice, "tenant_id", from_user("tenant_id"))`: reads an attribute from `Caller.user` (or calls a function `key(user)`).
* `RowScope.by_claim(Invoice, "tenant_id", "tenant_id")`: reads a verified JWT claim from `Caller.claims` (compatible with [`ClaimsJWTAuth`](https://hinoki.caspel.dev/dev/authentication.md#claims-only-tokens-on-the-native-lane)).
* `RowScope.by_caller(Invoice, "account_id")`: matches a text column against `Caller.id`.

<!-- doctest: skip reason="fragment: Invoice is defined outside this block" -->
```python
from hinoki import API, Caller, crud
from hinoki.resources import RowScope, from_user
from hinoki.orm import QuerySet

invoice_scope = RowScope.by(Invoice, "tenant_id", from_user("tenant_id"))
tag_scope = RowScope.by(Tag, "tenant_id", from_user("tenant_id"))


@crud(
    Invoice,
    path="/invoices",
    read=InvoiceOut,
    create=InvoiceIn,
    update=InvoicePatch,
    delete=True,
    access=billing_staff,
    owner="owner_id",
    scope=invoice_scope,
    links={"tags": tag_scope},
)
class Invoices(API):
    def get_queryset(self, caller: Caller[StaffUser]) -> QuerySet[Invoice]:
        # Presentation filter only; scope= still enforces the tenant boundary.
        return Invoice.filter(archived=False)
```

Passing `scope=` to `crud(...)` guarantees:

* Every active generated action requires an `Access` policy; `create` assigns `scope.column` on the server, and `create=`/`update=` schemas, `assign=` and `owner=` cannot write it.
* A missing, empty or type-incompatible scope value stops the request with `403 Forbidden` before any database query runs.
* Hinoki validates that `get_queryset`, `filter_queryset` and `written_queryset` return a `QuerySet` of the CRUD model, then re-applies `scope=` with `AND` after each hook and in post-write reloads. A hook that replaces the query with `Invoice.all()` can still adjust presentation filters inside the tenant, never across tenants.
* Reuse `invoice_scope.apply(query, caller)`, `invoice_scope.for_caller(caller)` and `invoice_scope.value_for(caller)` in handwritten actions and domain operations. Write hooks (`change`, `remove`) must mutate the `scoped_queryset` provided by the framework rather than an unscoped query.

Hooks run inside the transaction and before the commit, so do not send mail or publish external events from them. They are trusted application code: do not bypass the scoped query with an unscoped write or raw SQL. Hinoki checks the persisted item after create and update for model identity and server-assigned fields, but cannot sandbox arbitrary side effects.

With a [user resolver](https://hinoki.caspel.dev/dev/user-resolution.md) on the policy (`Access(auth=tokens, user=lookup_user(Account, "subject"))`), `RowScope.by(...)`, `owner=` and `assign=` also work on a `ClaimsJWTAuth` policy, and a hook annotated `Caller[Account]` registers. A caller without a user answers `403 unknown_user` before any query and before path, query or body binding (`422`); see [what happens, in order](https://hinoki.caspel.dev/dev/user-resolution.md#what-happens-in-order) if you need `422` before `403`.

### Rows owned by the caller

For a resource whose rows belong to the calling principal (notes, drafts, saved searches), `owned_by(Model, column)` names the row scope that limits every generated action to the caller's rows. It returns a plain `RowScope`, so it adds no enforcement of its own and keeps every guarantee above.

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/notes/routes.py
from hinoki import API, crud
from hinoki.resources import owned_by

from notes.security import member  # Access(auth=tokens, ...) with a ClaimsJWTAuth
from .models import Note, Tag  # Note.owner_id and Tag.owner_id are text columns
from .schemas import NoteIn, NoteOut, NotePatch

note_owner = owned_by(Note, "owner_id")


@crud(
    Note,
    path="/notes",
    read=NoteOut,
    create=NoteIn,  # must not declare owner_id
    update=NotePatch,  # must not declare owner_id
    delete=True,
    access=member,
    scope=note_owner,
    links={"tags": owned_by(Tag, "owner_id")},
)
class Notes(API):
    pass
```

`owned_by` picks the `RowScope` constructor from its arguments:

| Call | Owner value | Constructor |
| --- | --- | --- |
| `owned_by(Note, "owner_id")` | `Caller.id` (the token `sub`) | `RowScope.by_caller` |
| `owned_by(Note, "owner_id", claim="uid")` | the verified claim `uid` | `RowScope.by_claim` |
| `owned_by(Note, "account_id", key=from_user("id"))` | an attribute of `Caller.user` | `RowScope.by` |

Passing both `claim=` and `key=` raises `RegistrationError`, and so does a column that is not text when neither is given: a `Caller.id` is text, so an `int` or `uuid` column that references your user model needs `key=from_user("id")` with `Access(user=lookup_user(...))`. The scope also works in `links=` for private many-to-many targets and in handwritten actions (`note_owner.for_caller(caller)`). It is not `own_rows`, which is only a `links=` entry keyed on `Caller.id`.

What a client sees, for a caller Alice and another owner Bob:

* **list** (page, offset and cursor pagination, filters, search, ordering): only Alice's rows, with `total` counting only hers. A filter on the owner column for Bob's id answers `200` with an empty page. A cursor issued to another owner never exposes a foreign row, because every page re-applies the scope.
* **retrieve, update and delete** of one of Bob's ids answer `404` with the same body as an id that does not exist, so the status gives no hint that the row exists. This differs on purpose from `owner=`, which answers `403` on a foreign write and does not limit reads.
* **create** stores the caller as the owner. The create and update schemas cannot declare the owner column (`RegistrationError`), so a body that sends `owner_id` answers `422` (or the field is dropped under `SchemaExtra.IGNORE`) and no row is written.
* **many-to-many links** to a target that `owned_by(Tag, "owner_id")` hides answer `422` with the code `unknown_reference`, as for an id that does not exist.
* **hooks** can narrow the query but never widen it: the scope is re-applied after `get_queryset`, `filter_queryset` and `written_queryset`. A `store` that sets another owner answers `500` and the transaction is rolled back; a `change` that moves the row to another owner leaves the scope, answers `404` and is rolled back.

Every active action needs an `Access`; a `Public(...)` or missing policy on any of them is a `RegistrationError`, and so are `owner=` or `assign=` on the same column. A missing, empty or non-text claim named by `claim=`, or a `key(user)` that returns `None`, answers `403` before any query. A token with an empty `sub` is refused while authenticating, with `401`, before the scope is reached. With a resolver, a caller without a user answers `403 unknown_user`.

Updates are generated from `update=` and limited to the caller's rows; the owner column is never writable. Transferring a row to another owner is not a generated action. Write it as a handwritten action with an explicit rule.

**Lanes.** `owned_by(Model, column)` and the `claim=` form on a text column stay on the native lane under an unmodified `ClaimsJWTAuth` policy without hooks, with the other conditions in [the native lane](https://hinoki.caspel.dev/dev/crud.md#native-lane). A `max_length` on the owner column sends `create` to the Python lane. `key=`, any `Access(user=...)` (reason `user_resolver`), `int` or `uuid` owner columns and hooks run on the Python lane; `hinoki routes --lanes` names the reason. Both lanes answer with the same status and body. On the Python lane a subject longer than the column's `max_length` is refused with `422` and stores nothing.

Things the scope does not check:

* **Several issuers.** `owned_by(...)` with the default source matches the raw `Caller.id`. Under `AnyOf` with two issuers, the same `sub` from the second issuer matches the first issuer's rows. Use `claim=` with an issuer-qualified claim, a provider that puts the issuer into `Caller.id`, or a resolver with `key=` (see [several providers and issuers](https://hinoki.caspel.dev/dev/user-resolution.md#several-providers-and-issuers)).
* **Foreign keys in input.** A create or update schema that exposes a plain foreign key such as `folder_id` lets a caller reference another owner's row. Leave the key out of the input, or check it in `store` and `change` with `folder_owner.for_caller(caller)`.
* **Collation.** MySQL and MariaDB compare text case- and accent-insensitively by default, so `owner_id = ?` can match a subject that differs in case or accents. This holds for every `RowScope`, not only `owned_by`. Give the scope column a binary collation such as `utf8mb4_bin`.
* **Client-chosen unique values.** When a client chooses the primary key or another unique column, a `create` that collides with another owner's row answers `409 unique_conflict`. That tells the client the value exists (an existence oracle) and lets it squat a value. Keep primary keys server-generated and make uniqueness per owner, for example a composite unique constraint on `(owner_id, slug)`.

### Scoping through forward relations

When ownership or tenant membership lives on a related model, `RowScope.by`, `RowScope.by_claim`, `RowScope.by_caller` and `owned_by` accept a `__`-separated forward relation path of one or two hops (foreign key or one-to-one) ending in a column on the target model:

<!-- doctest: skip reason="fragment: Card is defined outside this block" -->
```python
from hinoki import API, crud
from hinoki.resources import from_user, owned_by

card_scope = owned_by(Card, "board__user_id", key=from_user("id"))
comment_scope = owned_by(Comment, "card__board__user_id", key=from_user("id"))


@crud(
    Card,
    path="/cards",
    read=CardOut,
    create=CardIn,  # declares board_id
    update=CardPatch,
    delete=True,
    access=member,
    scope=card_scope,
)
class Cards(API):
    pass
```

At registration, Hinoki verifies that every hop is a forward `ForeignKey` or `OneToOne` relation on the current model, that the path has at most two hops, and that the final column exists on the target model with a compatible type (`text` for `by_caller`, or `text`, `int`, `uuid` or `bool` for `by` and `by_claim`). Invalid hops, reverse or many-to-many relations, deeper paths and incompatible final columns raise `RegistrationError`.

Every mandatory boundary guarantee holds for relation-path scopes:

* **reads, filters, ordering and pagination**: Hinoki applies the relation path as a SQL subquery boundary (`AND`) on every query, including soft-delete checks on intermediate models. Rows whose parent or grandparent is outside the scope or soft-deleted are invisible (`404` on retrieve, update and delete).
* **create and update**: unlike a direct column, a relation path cannot be server-assigned. Instead, `create` requires the first-hop foreign-key column (such as `board_id`) to reference a target row that is itself inside the caller's scope; an omitted, null, missing, soft-deleted or foreign target answers `422` with `code="unknown_reference"` on the foreign-key field (the same shape as a hidden many-to-many target). An `update` that changes the foreign-key column runs the same target-in-scope check and also constrains the `UPDATE` statement to rows currently in scope.
* **hooks, `links=` and handwritten actions**: `card_scope.for_caller(caller)` and `card_scope.apply(query, caller)` enforce the same boundary on reads and bulk writes (`aupdate` / `adelete`), and `links={"cards": card_scope}` scopes many-to-many targets through the relation path. Relation-path scopes run on the Python lane.

### Generate or hand-write

Each action is generated **or** handwritten, never both. Omit any action via `omit=` (or leave `create=`, `update=`, or `delete=True` out) and declare an explicit method on the class:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
from uuid import UUID

from hinoki import API, Caller, crud, http
from hinoki.errors import Forbidden, NotFound
from notes.security import StaffUser

from .models import Invoice
from .schemas import InvoiceIn, InvoiceOut, InvoicePatch
from .scopes import billing_staff, invoice_scope, tag_scope


@crud(
    Invoice,
    path="/invoices",
    read=InvoiceOut,
    create=InvoiceIn,
    update=InvoicePatch,
    delete=True,
    access=billing_staff,
    owner="owner_id",
    scope=invoice_scope,
    links={"tags": tag_scope},
    omit=("update",),
)
class Invoices(API):
    @http.patch(
        "/{item_id}", access=billing_staff, atomic=True, errors=(NotFound, Forbidden)
    )
    async def update(
        self, item_id: UUID, data: InvoicePatch, caller: Caller[StaffUser]
    ) -> InvoiceOut:
        row = await invoice_scope.for_caller(caller).filter(id=item_id).aget()
        if row.owner_id != caller.id:
            raise Forbidden("You cannot change this item.")
        # apply domain updates inside the transaction using invoice_scope
        ...
```

When `omit=("update",)` (or any other subset) drops a generated action, the remaining generated actions keep their behavior and native-lane eligibility. A method named like an action that `crud(...)` still generates (`list`, `retrieve`, `create`, `update`, `delete`) raises `RegistrationError` when the class is declared. A handwritten route at the same method and path as a still-generated one fails when the class is included.

## Reuse

CRUD configuration is plain Python values. Share one `Access` or `CrudAccess`, or bind your defaults once:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/billing/resources.py
from functools import partial

from hinoki import crud

from notes.security import billing_staff

staff_crud = partial(crud, access=billing_staff)
```

`staff_crud(Invoice, path="/invoices", read=InvoiceOut)` works as a value and as a class decorator. A `@crud` class accepts no base other than `API`, so mixins do not apply.

## Many-to-many fields

A model with `many_to_many(...)` ([relations](https://hinoki.caspel.dev/dev/relations.md#many-to-many)) exposes an ids field named `<field>_ids` by default: `tags` gives `tags_ids`. `ids_name=` overrides the default. The examples below declare `tags: ClassVar[ManyToMany[Tag]] = many_to_many(Tag, ids_name="tag_ids")`, so their schemas say `tag_ids`; without `ids_name` they would say `tags_ids`. The field is a bounded set of the target's keys. Declare it in the schemas and give the targets a scope with `links=`; `all_rows(Tag)` is the explicit way to allow every row:

<!-- doctest: skip reason="fragment: Schema is defined outside this block" -->
```python
class PostOut(Schema):
    id: UUID
    title: str
    tag_ids: Annotated[set[UUID], Field(max_length=20)]


class PostPatch(Schema):
    title: str | Unset = UNSET
    tag_ids: Annotated[set[UUID], Field(max_length=20)] | Unset = UNSET


@crud(
    Post,
    path="/posts",
    read=PostOut,
    update=PostPatch,
    access=writer,
    links={"tags": lambda user: Tag.filter(owner=user)},
)
class Posts(API): ...
```

* `links=` is required for every relation whose ids field appears in a schema; pass a `RowScope`, `own_rows(Target, column)`, `all_rows(Target)`, or a callable taking `Caller.user` (`None` on public routes). The class form can override `link_queryset(relation, principal)` instead.
* A write replaces the whole set; an omitted field keeps it and `[]` clears it. Only the links inside the scope are replaced, so links to targets the caller cannot see are neither shown nor removed.
* An id that does not exist and an id outside the scope give the same `422` (type `unknown_reference`) without echoing the id; more ids than the field's `max_length` is a `422` too. The owner row is checked against `get_queryset` and the owner policy first, and the row and its links are written in one transaction.
* A read schema includes the ids through a prefetch bounded by the field's limit: one joined target-and-bridge query per owner chunk and relation. Each statement reads that chunk under the database's transaction isolation, and shared targets appear once per link in its rows. Rust builds eligible models; Python orchestrates the prefetch and handles custom row builders. See [many-to-many prefetch](https://hinoki.caspel.dev/dev/relations.md#many-to-many).
* The `max_length` of every ids field in a create or update schema is required.
* `own_rows(Tag, "owner")` scopes the targets to those whose text `owner` column equals the caller's id (`Caller.id`); `all_rows(Tag)` allows every row. The owner value is checked again inside the write's transaction, after the owner row is locked.

### Native lane

A route with `scope=` or an ids field runs on the [native lane](https://hinoki.caspel.dev/dev/kiso.md#generated-crud) when the scopes are `RowScope.by_claim(...)` or `RowScope.by_caller(...)` on text columns with `ClaimsJWTAuth`, and every relation it exposes is scoped with `all_rows(...)`, `own_rows(...)`, `RowScope.by_caller(...)`, or `RowScope.by_claim(...)` (`identity_key=caller_id` when the resource also sets `owner=`), the target's key is an `int`, `UUID` or `str`, the read field is a non-nullable `set` whose only constraint is `max_length` (at least the relation's `max_items`), with plain items (no item constraints, enums or literals), the create field is required with a `max_length` and the update field is `... | Unset = UNSET`. Rust checks every required `RowScope` before querying (`403` on missing or non-string claim), reads the ids of a page with one `SELECT` on the bridge (a row with more links than `max_items` is a `500`: the stored data broke its bound), and on create and update it parses and bounds the set, assigns server `scope=`/`owner=`, locks the owner row inside the row scope, checks the targets inside the link scope and replaces the links in the same transaction as the row; the answers (`403`, `404`, `422` `unknown_reference`, `max_length`) match the Python lane. A key Rust cannot read (a string longer than the key's `max_length`, for example) is answered by the Python lane. `RowScope.by(...)`, a scope callable, an `Access(user=...)` resolver (reason `user_resolver`), a `link_queryset` override, a model or lifecycle hook, or a `Linked`/`Unlinked` handler keeps the route on the Python lane, which accepts the same schemas and also an optional create field and any other rule the schema states.

## Security and validation

Set `owner="author_id"` to assign that column from the authenticated caller on create and constrain update and delete. `identity_key` extracts the owner value from `Caller.user`; its default reads `.id`. `assign` maps additional server-owned columns to functions of the caller's user object. Use `from_user("publication_id")` (from `hinoki`) to declare an attribute (or dotted attribute path such as `from_user("org.id")`) read from `Caller.user`; any callable such as `operator.attrgetter` also works:

<!-- doctest: skip reason="fragment: Post is defined outside this block" -->
```python
from hinoki import crud
from hinoki.resources import from_user

posts = crud(
    Post,
    path="/posts",
    read=PostOut,
    create=PostCreate,
    access=editor,
    owner="author_id",
    assign={"publication_id": from_user("publication_id")},
)
```

When the policy declares a [user resolver](https://hinoki.caspel.dev/dev/user-resolution.md), `Caller.user` is what it returns, so `from_user(...)` and the default `identity_key` read the resolved user even with `ClaimsJWTAuth`.

Client schemas cannot accept server-assigned fields. Generated writes require an access policy even when `owner` is configured.

With `ClaimsJWTAuth` there is no user object, so use `identity_key=caller_id` (from `hinoki.resources`): the owner value is then the caller's `Caller.id` (the token `sub`). A foreign update or delete answers `403` and a missing row `404`. This is the only owner declaration that can run natively; see [authentication](https://hinoki.caspel.dev/dev/authentication.md#claims-only-tokens-on-the-native-lane).

At declaration Hinoki rejects abstract models, unknown schema fields, unsafe nullable fields, missing required create values, update schemas that can overwrite omitted fields, primary-key updates, unknown assigned columns and incompatible derived schemas. `only=` and `exclude=` schemas remain subject to the same checks.

A stored row that the `read=` schema refuses (for example a `max_length` that the data exceeds) is a server fault: the action answers `500`, the response does not repeat the stored values, and the server log names the model, the read schema, the field and the code. Client input that fails a create or update schema answers `422`. A create that breaks a unique constraint answers `409 unique_conflict` unless the resource's own [`errors=`](https://hinoki.caspel.dev/dev/crud.md#choose-the-error-answers) or an error handler you register says otherwise; the resource wins on its own routes, then `app.error_handler(...)`, then the default.

## Choose the error answers

A generated resource answers constraint failures with the application-wide defaults: `409 unique_conflict` for a duplicate, `422 validation_error` for input that fails a schema or the model, `404 not_found` for a missing or out-of-scope row, and `500` for a foreign-key failure. `errors=CrudErrors(...)` gives one resource its own status and code for each kind, without leaving `crud(create=, update=)`, so the generated contract and the checks stay:

```python
# notes/apps/billing/errors.py
from hinoki import errors

ReferenceTaken = errors.define(
    "ReferenceTaken",
    code="invoice_reference_taken",
    status=409,
    message="This invoice reference is already in use.",
)
InvalidInvoice = errors.define(
    "InvalidInvoice",
    code="invalid_invoice",
    status=400,
    message="The invoice is invalid.",
)
UnknownInvoice = errors.define(
    "UnknownInvoice", code="invoice_not_found", status=404, message="No such invoice."
)
UnknownCustomer = errors.define(
    "UnknownCustomer",
    code="unknown_customer",
    status=400,
    message="The customer does not exist.",
)
```

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/billing/routes.py
from hinoki import Includable, crud
from hinoki.resources import CrudErrors

from notes.security import billing_staff

from .errors import InvalidInvoice, ReferenceTaken, UnknownCustomer, UnknownInvoice
from .models import Invoice
from .schemas import InvoiceIn, InvoiceOut, InvoicePatch

routes: list[Includable] = [
    crud(
        Invoice,
        path="/invoices",
        read=InvoiceOut,
        create=InvoiceIn,
        update=InvoicePatch,
        delete=True,
        access=billing_staff,
        errors=CrudErrors(
            duplicate=ReferenceTaken,
            validation=InvalidInvoice,
            not_found=UnknownInvoice,
            reference=UnknownCustomer,
        ),
    ),
]
```

A field left out keeps today's answer. `errors=` takes `CrudErrors`, never a tuple of classes (the route decorators' `errors=(...)` only documents answers). Each field takes an `APIError` subclass, a class or an `errors.define(...)` result, which is built with no arguments so its `status`, `code` and `message` are the answer, or a synchronous function `(CrudFailure) -> APIError | None` whose `None` keeps the default answer:

| Field | Matches | On | Default |
| --- | --- | --- | --- |
| `duplicate` | a `UniqueViolation`, the primary key included | `create`, `update` | `409 unique_conflict` |
| `validation` | every `ValidationError` of the action: body and path binding, the model's own constraints and `unknown_reference`/`too_many_links` | `create`, `update` | `422 validation_error` |
| `not_found` | this model's `NotFound`, for a missing row and a row outside `scope=` or `get_queryset` alike | `retrieve`, `update`, `delete` | `404 not_found` |
| `reference` | a `ForeignKeyViolation`, and a `ProtectedError` on delete | `create`, `update`, `delete` | the application's handler, else `500` |

<!-- doctest: skip reason="fragment: ReferenceTaken is defined outside this block" -->
```python
from hinoki import errors
from hinoki.resources import CrudErrors, CrudFailure


def duplicate(failure: CrudFailure) -> errors.APIError | None:
    # constraint is the database's name on PostgreSQL and None on SQLite and MySQL
    if failure.constraint == "invoice_reference_key":
        return ReferenceTaken()
    return None  # keep 409 unique_conflict


invoice_errors = CrudErrors(duplicate=duplicate, declares=(ReferenceTaken,))
```

`CrudFailure` carries `kind`, `action`, `model`, `constraint` and the original `error`. Never put the constraint name in the answer. Branch on `kind` and `constraint` only: the text of `error` can differ between the native and the Python lane. `declares=` lists the classes a function may return, so the [OpenAPI document](https://hinoki.caspel.dev/dev/openapi.md), MCP and `ASGIClient(strict_errors=True)` know them; a class given directly is declared on the actions of its kind.

* **Statuses are 4xx only**, and an answer never commits: a class with another status, with `commit=True`, that needs arguments to be built, or that answers `422` for a kind other than `validation` is refused with `RegistrationError` when `crud(...)` is called, as is a coroutine function, a value that is neither a class nor a function, a kind without a generated action it can happen on, and a `declares=` that holds a `422` class unless `validation` is a class (it would replace the documented validation answer, which a function can still leave in place). A function that raises, returns something that is not an `APIError`, or returns a non-4xx or committing answer falls back to the default answer and logs one warning (the model, the action, the kind and the exception type, never its message).
* **Validation keeps its problems.** A class mapped to `validation` is built with the problems as `details`, so the answer is `{"error": <code>, "message": <message>, "details": [{"path", "code", "message"}], "request_id": ...}`; the client's value is never echoed. The OpenAPI document of such an action lists the class instead of `422`; a function leaves `422` documented and adds `declares=`. A path id that is not an id on `retrieve` and `delete` is not a validation of those actions and stays `422`; `update` maps it with the body.
* **Not mapped:** `InvalidBody` (`400 invalid_json`, `415`), the list's filter `422`, a `403` for access, scope or owner, a server fault such as a stored row the read schema refuses, handwritten actions of a `@crud` class, and another model's `NotFound` raised inside a hook. An error raised by an `Access` provider, rate limit or session check runs before the action and is never remapped.
* **After rollback.** The mapping runs after the action's transaction has rolled back. A hook that writes a second row and then fails leaves nothing behind. A `store` hook that hits another table's unique key also answers `duplicate`: constraint names are not portable, so only a function on PostgreSQL can tell the tables apart.
* **Formatters.** An [`error_formatter`](https://hinoki.caspel.dev/dev/errors.md#customize-the-error-response-shape) receives the mapped `status`, `code` and `message`, `event.exc` is the original exception and `event.problems` holds the validation problems. Branch on `event.problems`, not on `event.status == 422`.
* **Lanes.** Mapping `duplicate`, `not_found` or `reference` leaves the action on the [native lane](https://hinoki.caspel.dev/dev/kiso.md#generated-crud): a failure that comes back from Rust is translated in Python. Mapping `validation` moves `create` and `update` to the Python lane (reason `crud_validation_errors`, shown by `hinoki routes --lanes`), because Rust renders its `422` from a fixed template; `list`, `retrieve` and `delete` stay native.

### Check the body after the lookup

`input_errors=errors.InputErrors(...)` answers invalid input of the generated `create` and `update` like it does on a handwritten route. With `defer=`, the generated `update` checks those constraints after the access policy and the row lookup, so a missing user, a foreign row or an unknown id answers before them, while a wrong type or a value over the schema's own limit still answers `422` first. The `change` hook then receives the checked values, which is where a domain rule and field encryption live:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/archives/api.py
from typing import Any

from hinoki import API, crud, errors
from hinoki.orm import QuerySet
from hinoki.resources import from_user, owned_by

from notes.security import domain_user_access

from .models import Archive
from .schemas import ArchiveOut, ArchivePatch
from .services import apply_archive_rules


@crud(
    Archive,
    path="/archives",
    read=ArchiveOut,
    update=ArchivePatch,
    access=domain_user_access,
    scope=owned_by(Archive, "user_id", key=from_user("id")),
    input_errors=errors.InputErrors(
        defer=(errors.ValidationType.MIN_LENGTH,), deferred=BadPayload
    ),
)
class Archives(API):
    async def change(
        self,
        item: Archive,
        scoped: QuerySet[Archive],
        values: dict[str, Any],
        principal: Any,
    ) -> Archive:
        return await super().change(
            item, scoped, await apply_archive_rules(values), principal
        )
```

The default keeps the eager `422`. A semantic limit that shares a constraint family with a structural one (`max_length=10000` in the schema and 255 in the domain) stays in the hook: `defer=` takes a constraint type, not a threshold. `input_errors=` together with `errors=CrudErrors(validation=...)` is a `RegistrationError`, because both would answer invalid input. A resource with `input_errors=` runs `create` and `update` on the Python lane (reason `input_errors`).

## Model hooks and Kiso

Generated create and PATCH update write through the model, so its [lifecycle hooks](https://hinoki.caspel.dev/dev/model-hooks.md) run: create calls `acreate`, and update saves the item with the scoped query's conditions in its UPDATE, so a row that left the caller's scope since it was read is refused (`403`/`404`). A model that defines any of `before_save`, `before_create`, `after_create` or `after_save` is not eligible for the native create and update routes; they use the Python lane, while its list, retrieve and delete routes stay native. Deleting does not run hooks. A handler registered for the model's `Created`, `Updated` or `Deleted` [event](https://hinoki.caspel.dev/dev/events.md#model-events) likewise moves only the matching action (`create`, `update`, `delete`) to the Python lane, where the event is emitted; update then saves the instance with the scoped UPDATE, as it does for hooks.

On Kiso, eligible generated routes execute in Rust when their schemas and model are supported and the resource has no access policy (other than an unmodified `ClaimsJWTAuth`), owner or assignment rule (other than `identity_key=caller_id`) or custom hook. Ineligible and stale plans use the Python lane. See [Kiso: generated CRUD](https://hinoki.caspel.dev/dev/kiso.md#generated-crud); no switch is required.

## Inspect the generated routes

```sh
hinoki routes --path /billing/invoices
```

```text
GET     /billing/invoices            StaffTokens[billing:manage] notes.apps.billing.routes.InvoiceCrud.list
POST    /billing/invoices            StaffTokens[billing:manage] notes.apps.billing.routes.InvoiceCrud.create
DELETE  /billing/invoices/{item_id}  StaffTokens[billing:manage] notes.apps.billing.routes.InvoiceCrud.delete
GET     /billing/invoices/{item_id}  StaffTokens[billing:manage] notes.apps.billing.routes.InvoiceCrud.retrieve
PATCH   /billing/invoices/{item_id}  StaffTokens[billing:manage] notes.apps.billing.routes.InvoiceCrud.update
```

Generated routes appear in the OpenAPI document with their schemas, access policies, status codes and pagination. See the [CRUD API reference](https://hinoki.caspel.dev/dev/reference/crud.md). Prefer a handwritten action when a workflow has its own state transitions, errors or side effects beyond one model mutation.

## Customizing generated paths, schemas, filters and responses

* `detail=DetailSchema` gives `retrieve` its own output schema while `read=` stays on `list`, `create` and `update`.
* `item_name="id"` renames the `{item_id}` path parameter on `retrieve`, `update` and `delete`.
* `update_method="PUT"` serves the generated `update` on `PUT` instead of the default `PATCH`; the body stays a partial update, so choose it only to keep an existing wire contract.
* `operation_ids={"list": "list_items", ...}` sets explicit OpenAPI `operationId` values per action.
* On `FilterSet`, set `extra = "ignore"` to ignore undeclared query keys instead of returning `422`, and use `Annotated[..., FilterParam(alias=..., from_name=..., to_name=...)]` to expose query parameter names that differ from the model column.
* `errors=CrudErrors(...)` chooses the status and code of the duplicate, validation, not-found and foreign-key answers of one resource; see [Choose the error answers](https://hinoki.caspel.dev/dev/crud.md#choose-the-error-answers).
* Combine `Pagination(..., envelope=...)` (including the built-in `ItemsPage` envelope for `{"items": [...], "count": N}`), `to_schema` (for item shaping) and [`Hinoki(..., error_formatter=...)`](https://hinoki.caspel.dev/dev/errors.md#customize-the-error-response-shape) (for generated `400`/`404`/`409`/`422` answers) to adapt generated CRUD wire formats without replacing the generated routes. Note that plain `PageNumberPagination` uses the native CRUD lane (`wire_list_rows`), whereas setting `envelope=`, `cap_page_size=True`, `stable=False`, a custom `max_number=`, `repeated="last"`, `integral_decimal=True`, or `LimitOffsetPagination` opts the list route into the Python lane (`python_list_rows`).
* `stable_order=False` (or `pagination=PageNumberPagination(stable=False)` / `LimitOffsetPagination(stable=False)`) stops the generated list from appending the primary key to its order: an unordered query reaches the database unordered, while `@db.ordered_by`, `get_queryset` and client `order` still apply. When the order is not unique, rows may repeat or be skipped across pages. `CursorPagination` needs an order and refuses `stable_order=False` with `RegistrationError`. The list also stays off the native CRUD lane (reason `unordered`).
