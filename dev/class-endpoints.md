# Class-based APIs

A class-based API is a subclass of `API` whose methods carry the same `@http.*` decorators as functions. A class adds a path prefix, inheritance and, with `@crud(...)`, generated routes with hooks. Like a `RouteGroup`, it can state access, transactions, errors, tags and CORS once for its actions ([class defaults](https://hinoki.caspel.dev/dev/class-endpoints.md#class-defaults-and-overrides)). For ordinary endpoints prefer [functions and a `RouteGroup`](https://hinoki.caspel.dev/dev/function-endpoints.md).

## When to use it

| Use a class for | Example |
| --- | --- |
| Generated CRUD plus hooks or extra actions | `@crud(Invoice, ...)` with `get_queryset` and a `pay` action |
| Actions that several resources inherit or override | A base `API` with a `counts` action, reused under two prefixes |
| A resource you ship for other projects to include | The admin |

A class that only puts three functions under a prefix gains nothing over a `RouteGroup`.

## A plain class

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/billing/reports.py
from hinoki import API, Schema, http

from notes.security import billing_staff

from .models import Invoice


class InvoiceCounts(Schema):
    open: int
    paid: int


class Reports(API, path="/reports"):
    @http.get("/counts", access=billing_staff)
    async def counts(self) -> InvoiceCounts:
        return InvoiceCounts(
            open=await Invoice.filter(paid=False).acount(),
            paid=await Invoice.filter(paid=True).acount(),
        )
```

`path=` is the class prefix; each action's path is relative to it, so this action is served at `/billing/reports/counts` once `Reports` is in `routes.py`.

An action whose path is `""` (or `"/"`) takes the class prefix exactly, so a single-endpoint class maps to its own path:

<!-- doctest: skip reason="fragment: API is defined outside this block" -->
```python
class Logout(API, path="/auth/logout"):
    @http.post("")  # served at POST /auth/logout
    def logout(self) -> None: ...
```

Outside a class or `RouteGroup`, an empty path is refused when the route is included.

## Inherit and override

A subclass inherits every routed method. Members are resolved by name, most derived first:

<!-- doctest: skip reason="fragment: Reports is defined outside this block" -->
```python
# notes/apps/billing/reports.py (continued)
class ArchiveReports(Reports, path="/archive"):  # /archive/counts, own prefix
    pass


class PublicReports(Reports):  # inherits path="/reports"
    def counts(self) -> None:  # redefined without a decorator: no route
        return None
```

| In the subclass | Result |
| --- | --- |
| Nothing | The route is inherited, under the subclass's `path=` or the inherited one |
| The same name with a decorator | Replaces the inherited route |
| The same name without a decorator | Drops the inherited route |

Include only the classes you serve. A base and a subclass with the same prefix are two copies of every inherited route, and the application refuses the second.

## Generated CRUD with hooks

`@crud(...)` generates list and retrieve, plus the writes you give a `Schema` for, on a class whose only base is `API`. Hooks change what the generated actions do; any other decorated method is a handwritten action:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/billing/api.py
from typing import Any
from uuid import UUID

from hinoki import API, Caller, crud, errors, http
from hinoki.orm import QuerySet

from notes.security import billing_staff

from .models import Invoice
from .schemas import InvoiceIn, InvoiceOut


class InvoiceAlreadyPaid(errors.Conflict):
    code = "invoice_already_paid"
    message = "The invoice is already paid."


@crud(
    Invoice, path="/invoices", read=InvoiceOut, create=InvoiceIn, access=billing_staff
)
class Invoices(API):
    def get_queryset(self, principal: Caller[Any] | None) -> QuerySet[Invoice]:
        return Invoice.all().order_by("reference")

    @http.post(
        "/{item_id}/pay",
        access=billing_staff,
        atomic=True,
        errors=(errors.NotFound, InvoiceAlreadyPaid),
    )
    async def pay(self, item_id: UUID) -> InvoiceOut:
        changed = await Invoice.aupdate_where(
            {"id": item_id, "paid": False}, {"paid": True}
        )
        if not changed:
            await Invoice.aget(id=item_id)  # 404 when it does not exist
            raise InvoiceAlreadyPaid()
        return InvoiceOut.from_model(changed[0])
```

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
# notes/apps/billing/routes.py
from hinoki import Includable

from .api import Invoices

routes: list[Includable] = [Invoices]
```

| Route | Source | Access |
| --- | --- | --- |
| `GET /billing/invoices` | generated `list` (paginated) | `billing_staff` |
| `GET /billing/invoices/{item_id}` | generated `retrieve` | `billing_staff` |
| `POST /billing/invoices` | generated `create` (`create=InvoiceIn`, atomic) | `billing_staff` |
| `POST /billing/invoices/{item_id}/pay` | handwritten `pay` | its own `access=` |

The `access=` of `crud(...)` covers generated actions only; a handwritten method states its own. `pay` changes the row only if it is still unpaid, in one statement, so two concurrent calls cannot both succeed. Hooks, `CrudAccess`, `owner=` and every keyword are in [Generate CRUD routes](https://hinoki.caspel.dev/dev/crud.md).

When a resource needs no code, `crud(...)` is a value, not a class:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/billing/routes.py
from hinoki import Includable, crud

from notes.security import billing_staff

from .models import Invoice
from .schemas import InvoiceIn, InvoiceOut

routes: list[Includable] = [
    crud(
        Invoice,
        path="/invoices",
        read=InvoiceOut,
        create=InvoiceIn,
        access=billing_staff,
    ),
]
```

To let clients filter, order and search the generated list, pass a `FilterSet` as `filters=InvoiceFilters` to `@crud(...)` or to the value form. The class then may define `filter_queryset(self, query, params: InvoiceFilters, principal)`, which runs after `get_queryset` and the client's filters, so it can only narrow further; see [filter, order and search the list](https://hinoki.caspel.dev/dev/crud.md#filter-order-and-search-the-list). The Tracker example's [`Tasks` class](https://github.com/caspel26/hinoki/blob/main/examples/tracker/tracker/apps/tasks/api.py) combines `filters=`, `owner=`, a `get_queryset` scope, a `remove` hook and a handwritten `complete` action.

## One instance per request

Hinoki creates the class with no arguments for every request and calls the method on that instance. Keep `self` empty:

- Take request data as parameters: `request: Request`, `caller: Caller[Staff]`, path and body values.
- Reach worker resources through a [module](https://hinoki.caspel.dev/dev/modules.md), never through attributes set on `self` or on the class.
- Do not define an `__init__` that needs arguments. Hinoki refuses it when the class is included.

A class that keeps the stock constructor and sets no `response_headers` is eligible for the [native handler lane](https://hinoki.caspel.dev/dev/kiso.md#the-native-handler-lane) like a function. `hinoki routes --lanes` shows the choice per route.

## Class defaults and overrides {#class-defaults-and-overrides}

A class takes the same defaults as a [`RouteGroup`](https://hinoki.caspel.dev/dev/function-endpoints.md#group-defaults-and-overrides), as keywords next to `path=`:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/billing/invoices.py
from hinoki import API, Public, Schema, errors, http

from notes.security import billing_staff


class InvoiceOut(Schema):
    id: int


class Rates(Schema):
    usd: float


class AlreadyPaid(errors.Conflict):
    code = "invoice_already_paid"
    message = "The invoice is already paid."


class Invoices(
    API,
    path="/invoices",
    access=billing_staff,
    atomic=True,
    errors=(errors.NotFound,),
    tags=("invoices",),
):
    @http.get("/{item_id}")  # billing_staff, not atomic (GET)
    async def detail(self, item_id: int) -> InvoiceOut: ...

    @http.post(
        "/{item_id}/pay", errors=(AlreadyPaid,)
    )  # atomic, NotFound + AlreadyPaid
    async def pay(self, item_id: int) -> InvoiceOut: ...

    @http.post("/{item_id}/preview", atomic=False)  # opts out of the default
    async def preview(self, item_id: int) -> InvoiceOut: ...

    @http.get("/rates", access=Public("exchange rates are public data"))
    async def rates(self) -> Rates: ...
```

| Keyword | Meaning on the class | On the action |
| --- | --- | --- |
| `access=` | Policy for every action that states none | `access=other` replaces it; `Public("reason")` or `access=None` makes the action public |
| `atomic=True` | `POST`, `PUT`, `PATCH` and `DELETE` run in a transaction | `atomic=False` opts out; `atomic=True` works on any method |
| `errors=`, `tags=` | Placed before the action's own, without repeats | Added to; there is no removal |
| `cors=` | Default `http.Cors` | `cors=None` keeps the application's policy |
| `include_in_schema=False` | Leaves every action out of the OpenAPI document | `include_in_schema=True` puts one back |
| `deprecated=` | `True`, `False` or a `datetime.date`: the default for every action ([deprecate an action](https://hinoki.caspel.dev/dev/openapi.md#deprecate-an-action)) | Replaces it; `deprecated=False` takes one out |
| `head=False` | No `GET` action answers `HEAD` ([turn off `HEAD`](https://hinoki.caspel.dev/dev/endpoints.md#turn-off-head)) | `head=True` puts one back |
| `renderers=` | Default response renderers for every action | `renderers=[...]` replaces them for that action |

`operation_id=` is refused on a class (`ValueError`): one value cannot name several actions, so each action declares its own.

Rules:

- **Nothing set, nothing changed.** A class that passes none of these keywords mounts its routes exactly as written. The defaults are resolved when the class's routes are built, so `Invoices.routes()`, `app.routes`, OpenAPI, the MCP, the rules and `hinoki routes` all see the effective values. `Invoices.__action_defaults__` shows what the class states; it is a reserved name, so a class attribute called `defaults` of your own is untouched.
- **Inheritance.** A subclass inherits the defaults of its base, and a keyword it passes replaces that one default (`errors=` and `tags=` replace the base's list; write `errors=(*Base.__action_defaults__.errors, Extra)` to extend it). A base without `path=` shares defaults between classes. Inherited actions take the defaults of the class that is mounted, like `path=`.
- **Several bases.** With `class Both(Tagged, Secured)` the defaults of every `API` base apply, not only the first in the MRO. If two bases state the same option with different values, creating the class raises `RegistrationError` naming the option. A base reached by two paths counts once.
- **`operationId`.** A class keyword never changes it. An action mounted by one class keeps the id derived from where its handler is defined (`Base_pay` for an action inherited from `Base`); only when more than one class mounts the same handler, each class gets its own (`One_pay`, `Two_pay`).
- **`None` means inherit.** On the decorators, `atomic=None`, `include_in_schema=None` and `head=None` are the same as leaving the option out: the class or group default applies. `access=None` and `cors=None` are real values (public, and the application's CORS policy).
- **No silent public.** `access=Public(...)` on a class raises `RegistrationError`, and so does `access=None` on a subclass whose base states an access default: public is written on each action with `Public("reason")`.
- **WebSocket actions** take only the `access` default.
- **`@crud` classes.** A class `access=` default applies to every generated action that does not declare its own policy in `crud(...)` (including `CrudAccess(...)` actions left unset), as well as to handwritten actions. An explicit `access=Public(...)` or explicit `CrudAccess(list=None)` stays public, and an explicit policy on `crud(...)` wins over the class default. Other class defaults (`atomic=`, `tags=`, `cors=`, `include_in_schema=`, `deprecated=`, `errors=`) reach handwritten actions only; generated actions keep what `crud(...)` states (except `renderers=`, which `crud(...)` does not declare).
- **Rules read the effective value.** `HNK-TXN-001` and `HNK-ACC-001` pass an action that inherits `atomic=True` or an access policy, and still report `atomic=False` or `access=None` written on an action (the `HNK-TXN-001` message says `declares atomic=False, overriding its class/group default` when it overrides one) (use `Public("reason")` for a public one).
- **Not covered:** `operation_id`, `status`, `rate_limit`, `middleware`, `parsers`, `renderers`, `check_host`, security headers and request ids stay per action.

`hinoki routes --format json` shows `atomic`, `tags` and `inherited` for each route.

## Best practices

1. **Use a class for `@crud`, inheritance or a shipped resource**, functions otherwise.
2. **One base, `API`.** A `@crud` class accepts no other base. Share configuration with a value (`staff_crud = functools.partial(crud, access=billing_staff)`) instead of a mixin.
3. **State `access=`, `atomic=` and `errors=` once, on the class.** An action overrides a default only where it differs. On a protected `@crud` class, a handwritten action without its own `access=` raises `RegistrationError` unless the class states `access=` (pass `access=None` on the action to make it public on purpose).
4. **Scope writes in the statement** (`aupdate_where` with the conditions), not check-then-write.
5. **Hooks build queries.** `get_queryset` does no I/O; load relations explicitly in `to_schema` or `written_queryset`.
6. **Let `crud` generate or omit, not compete.** To write any generated action yourself, pass it in `omit=` (for example `omit=("list",)` or `omit=("update",)`), or leave `create=` / `update=` / `delete=True` out.

## Test it

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# tests/invoicestest.py
from notes.apps.billing.api import Invoices
from notes.security import billing_staff


def test_invoice_routes() -> None:
    routes = {(r.method, r.path): r for r in Invoices.routes()}
    pay = routes["POST", "/invoices/{item_id}/pay"]
    assert (pay.access, pay.atomic) == (billing_staff, True)
    assert ("GET", "/invoices/{item_id}") in routes
```

`Invoices.routes()` lists the class routes with its own prefix, without an application. Request tests are the same as for functions: build `Hinoki(include=[Mount("/billing", routes)])` and use `ASGIClient` ([function-based APIs](https://hinoki.caspel.dev/dev/function-endpoints.md#test-it), [testing](https://hinoki.caspel.dev/dev/testing.md)).

## Pitfalls

| Symptom | Cause | Fix |
| --- | --- | --- |
| `RegistrationError: … is created without arguments per request` | An `__init__` with required arguments | Remove it; take values as parameters |
| `RegistrationError` on a `@staticmethod` or `@classmethod` route | Routes are instance methods | Drop the decorator and keep `self` |
| `RegistrationError: Invoices: a crud(...) class has exactly one base, API` | A mixin or another base | Share a `functools.partial(crud, ...)` or `Access` values |
| `RegistrationError` naming `create` (or `list`, …) | A method named like an action `crud` generates | Rename it, or stop generating that action (`omit=`, no `create=`) |
| `RegistrationError: … access=None would make the actions that inherit the default policy public` | A subclass passes `access=None` over a base access default | Put `Public("reason")` on each public action |
| `RegistrationError: … Public(...) is only for actions` | `access=Public(...)` on a class | Move it to the action |
| `RegistrationError: … is declared by two classes (/a and /b)` | Two different classes (often two `crud(...)` values for one model in one module) give an action the same qualified name | Rename one class, or pass `crud(..., name="ArchiveCrud")` |
| `RegistrationError` naming a handwritten action and `access=` | A handwritten action on a protected `@crud` class omitted `access=` | Add `access=...` to its decorator, or `access=None` to make it public on purpose |
| A route vanished in a subclass | The method was redefined without a decorator | Re-declare it with its decorator |
