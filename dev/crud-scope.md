# CRUD row scope

Mandatory row scope for generated CRUD. See [CRUD](https://hinoki.caspel.dev/dev/crud.md) for the rest of the generated API.

## Mandatory row scope

Use `RowScope` (`from hinoki.resources import RowScope`) to declare a reusable row boundary shared by generated CRUD, handwritten actions and many-to-many links:

* `RowScope.by(Invoice, "tenant_id", from_user("tenant_id"))`: reads an attribute from `Caller.user` (or calls a function `key(user)`).
* `RowScope.by_claim(Invoice, "tenant_id", "tenant_id")`: reads a verified JWT claim from `Caller.claims` (compatible with [`ClaimsJWTAuth`](https://hinoki.caspel.dev/dev/authentication-jwt.md#claims-only-tokens-on-the-native-lane)).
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
