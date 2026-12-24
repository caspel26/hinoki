# CRUD error answers

Choose the error answers of generated CRUD. See [CRUD](https://hinoki.caspel.dev/dev/crud.md) for the rest of the generated API.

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

* **Statuses are 4xx only**, and an answer never commits: a class with another status, with `commit=True`, that needs arguments to be built, or that answers `422` for a kind other than `validation` is refused with `RegistrationError` when `crud(...)` is called, as is a coroutine function, a value that is neither a class nor a function, a kind without a generated action it can happen on, and a `declares=` that holds a `422` class unless `validation` is a class (it would replace the documented validation answer, which a function can still leave in place). A function that raises (or ends with `sys.exit()`), returns something that is not an `APIError`, or returns a non-4xx or committing answer falls back to the default answer and logs one warning (the model, the action, the kind and the exception type, never its message).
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
