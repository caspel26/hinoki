# CRUD mixins

A mixin shares behaviour between `@crud` classes through Python inheritance. Hinoki
ships four, and the same mechanism lets a project write its own.

Three words keep the pieces apart:

- a **built-in mixin** shares a mechanism that recurs across applications (ownership,
  tenant scope, soft delete, audit);
- an **application mixin** shares a convention between the resources of one project;
- a **hook** is the single phase of one route that a class customizes (see
  [Hooks in the class form](https://hinoki.caspel.dev/dev/crud.md#hooks-in-the-class-form)).

A mixin only exists where there is inheritance. Behaviour Hinoki composes from a
declaration keeps its own name: `scope=`, `filters=`, `access=`. Use
`scope=owned_by(...)` when one resource needs a boundary and a mixin when several
resources repeat it.

| Mixin | Shares | Adds |
| --- | --- | --- |
| `OwnedMixin` | the row scope of the caller's rows | nothing but the scope |
| `TenantMixin` | `OwnedMixin` with the `tenant` claim | the same scope |
| `SoftDeleteMixin` | restoring deleted rows | `POST /{item_id}/restore` |
| `AuditMixin` | the audit of mutations | two methods called per write |

All of them import from `hinoki.resources`, are used by listing them as bases of the
decorated class, and work with the class form of `crud(...)` only.

## Rows owned by the caller: `OwnedMixin`

`OwnedMixin` declares `owner_column`, optionally `owner_claim` and `owner_key`, and
builds the same `owned_by(...)` row scope. Lookups, updates and deletes follow the
single scope implementation. It adds no hook, so it composes with a base that supplies
`get_queryset`.

<!-- doctest: skip reason="fragment: Note and NoteOut are defined outside this block" -->
```python
from hinoki.resources import OwnedMixin, from_user


class UserOwned(OwnedMixin):  # application mixin: one project convention
    owner_column = "user_id"
    owner_key = from_user("id")


@crud(Note, path="/notes", read=NoteOut, delete=True, access=signed_in)
class Notes(UserOwned): ...
```

`owner_column` may be a forward relation path (`"team__tenant_id"`), which is how a
child resource is scoped through its parent.

## Tenant scope: `TenantMixin`

`TenantMixin` is `OwnedMixin` whose owner is the verified `tenant` claim compared with
`tenant_id`. It is the same row scope, so another tenant's row is a `404` on read,
update, delete and restore. Redeclare `owner_column` or `owner_claim` to name other
ones; the second resource below keeps the mixin and changes only the column.

<!-- doctest: skip reason="fragment: models and schemas are defined outside this block" -->
```python
@crud(Doc, path="/docs", read=DocOut, access=signed_in)
class Docs(TenantMixin): ...


class OrgScoped(TenantMixin):
    owner_column = "org_id"


@crud(Invoice, path="/invoices", read=InvoiceOut, access=signed_in)
class Invoices(OrgScoped): ...
```

## Soft delete and restore: `SoftDeleteMixin`

For a `@db.soft_delete()` model the list, retrieve and update already hide deleted
rows and the generated `delete` marks them. `SoftDeleteMixin` shares the one remaining
part, `POST /{item_id}/restore`: it reads the deleted rows of `get_queryset`,
narrowed by the row scope and the `owner=` column (a row outside them is a `404`,
and so is a live row), calls `arestore()` in the route's transaction and answers the
`read` schema through `to_schema`. Restoring needs the `update` access, also on a
resource with no update action (`CrudAccess(update=...)`); without it the class is a
`RegistrationError` unless it passes `public_writes=True` or states
`CrudAccess(update=Public("reason"))`. Declare your own `restore`
to replace it; a model that is not a soft-delete model is a `RegistrationError`.

<!-- doctest: skip reason="fragment: Note and NoteOut are defined outside this block" -->
```python
@crud(Note, path="/notes", read=NoteOut, delete=True, access=signed_in)
class Notes(UserOwned, SoftDeleteMixin): ...
```

The handwritten equivalent is a `@http.post("/{item_id}/restore", access=...,
atomic=True, errors=(NotFound,))` method of about nine lines plus its imports,
repeated per resource. A value held by a soft-deleted row stays reserved for a unique
column.

## Mutation audit: `AuditMixin`

`AuditMixin` calls one of two methods per generated `create`, `update`, `delete` (and
`restore`) with an `AuditEvent(action, model, key, actor, phase)`:

| Method | Runs | If it raises |
| --- | --- | --- |
| `audit(event)` | inside the write's transaction | the write rolls back |
| `audit_after_commit(event)` | after the commit | logged; the write stays |

Neither runs when the write fails or the row is outside the scope. Both do nothing by
default; override the one you need. A class that overrides either runs its generated
actions on the Python lane, because Rust cannot call the method.

<!-- doctest: skip reason="fragment: Note, NoteOut, signed_in and publish are defined outside this block" -->
```python
@crud(Note, path="/notes", read=NoteOut, access=signed_in)
class Notes(UserOwned, AuditMixin):
    async def audit_after_commit(self, event: AuditEvent) -> None:
        await publish("notes", event.action, event.key)
```

## Share the columns: abstract models

A resource mixin states the rule; the model holds the column it reads. Put the column
and the option in an [abstract model](https://hinoki.caspel.dev/dev/models.md#share-fields-abstract-models-and-mixins)
so every table gets them, then name the column in the mixin.

| Resource mixin | Column it needs on the model |
| --- | --- |
| `OwnedMixin` | the `owner_column` (a `user_id` or a foreign key to the owner) |
| `TenantMixin` | `tenant_id` (or the column you name in `owner_column`) |
| `SoftDeleteMixin` | a nullable `datetime` marked with `@db.soft_delete()`; the option is inherited from an abstract base |
| `AuditMixin` | none |

<!-- doctest: skip reason="fragment: Model, field, db and the schemas are defined outside this block" -->
```python
class PrivateRow(Model, abstract=True):
    user_id: UUID = field(index=True)


@db.soft_delete()
class Archivable(Model, abstract=True):
    deleted_at: datetime | None = field(default=None)


class Note(PrivateRow, Archivable):
    title: str = field(max_length=120)


class UserOwned(OwnedMixin):
    owner_column = "user_id"
    owner_key = from_user("id")


@crud(Note, path="/notes", read=NoteOut, delete=True, access=signed_in)
class Notes(UserOwned, SoftDeleteMixin): ...
```

Each new private model repeats only its own fields and one `@crud` class; the column,
the index and the soft-delete option come from the bases. A model without the column,
or a `SoftDeleteMixin` on a model that is not a soft-delete model, is a
`RegistrationError` at startup. For a child resource whose owner is on the parent, name
the relation path in `owner_column` instead (`"team__tenant_id"`).

## Write your own mixin

An application mixin is a class that derives from `API` (or from a built-in mixin) and
declares what the resources share: class attributes, helper methods, extra routes or a
hook. The decorated class lists it as a base.

<!-- doctest: skip reason="fragment: Report, Invoice and the schemas are defined outside this block" -->
```python
from hinoki import API
from hinoki.resources import OwnedMixin, from_user


class UserOwned(OwnedMixin):
    """Project convention: every private row belongs to one user."""

    owner_column = "user_id"
    owner_key = from_user("id")


class Visible(API):
    """Project convention: archived rows are hidden from the list."""

    async def get_queryset(self, principal: Any) -> Any:
        return self.model.filter(archived=False)


@crud(Report, path="/reports", read=ReportOut, access=signed_in)
class Reports(UserOwned, Visible): ...
```

Rules that apply to any mixin:

- The decorated class comes first in the method resolution order, then the bases left
  to right, so the class overrides what its bases declare.
- A mixin supplies a phase (`get_queryset`, `filter_queryset`, `written_queryset`,
  `to_schema`, `change`, `remove`, `audit`, ...) by declaring the method, and a scope
  by declaring the owner attributes.
- A mixin must not declare `list`, `retrieve`, `create`, `update` or `delete` while
  `crud(...)` generates them, and it cannot be a `crud(...)` resource itself: both are
  a `RegistrationError`.
- Routes a mixin declares are mounted under the CRUD path.

### Override and conflicts

Redeclaring an attribute or hook on the decorated class is the override. Two unrelated
bases that supply the same hook or owner attribute are a `RegistrationError` naming
both, because the method resolution order would pick one silently: declare it on the
decorated class and call `super()` or the base you want. Passing `crud(scope=...)` next
to a mixin that supplies a scope is the same error: a resource has one scope.

<!-- doctest: skip reason="fragment: Reports, UserOwned and Visible are defined outside this block" -->
```python
class Reports(UserOwned, Visible):
    async def get_queryset(self, principal: Any) -> Any:
        rows = await super().get_queryset(principal)  # Visible's rows
        return rows.filter(kind="monthly")
```

### See where each part comes from

`hinoki doctor --action` and its JSON name the class that supplied each contribution:
`scope from:` for the owner attributes, `audit from ...` for the audit methods and
`restore: ...SoftDeleteMixin` for the restore action, together with the effective
override of a hook. Read it to rebuild a resource's behaviour from its declaration.

## Domain actions and child resources

A handwritten action of a mixin-based class reuses the resource's lookup and scope
through `self.scoped_rows(principal)` and `self.scoped_row(item_id, principal)`; see
[Domain actions and child resources](https://hinoki.caspel.dev/dev/crud.md#domain-actions-and-child-resources).

## Lists need no mixin

`crud(filters=..., pagination=...)` with a `FilterSet` already composes filters,
allowed orderings, pagination and the typed envelope declaratively (see
[Filter, order and search the list](https://hinoki.caspel.dev/dev/crud.md#filter-order-and-search-the-list)), and
mixins combine with it: `class Notes(UserOwned, SoftDeleteMixin)` plus
`filters=NoteFilters` narrows only what the scope returned.
