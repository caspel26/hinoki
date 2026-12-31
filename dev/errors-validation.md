# Validation, binding and database errors

How Hinoki answers input that fails binding or validation, and database constraint failures on handwritten routes. [Errors](https://hinoki.caspel.dev/dev/errors.md) covers the built-in answers, your own errors and the error body shape.

## Validation and binding errors

Input that does not match a path, query, header or body annotation fails before the handler runs. Schema validation is strict and reports field paths with `422`. Unsupported content types receive `415`; an empty JSON body receives `400` with `code: "missing_body"`, while non-empty malformed supported content receives a parser error (`code: "invalid_json"` for JSON). Hinoki follows RFC 9110 here: `400` indicates missing or syntactically malformed request content, whereas `422` indicates syntactically valid content that fails `Schema` validation (porting profiles such as `hinoki.porting.fastapi` rewrite both `missing_body` and `invalid_json` to `422`). A body larger than `execution.max_body_bytes`, or a multipart part larger than its parser's `max_part_bytes`, receives `413 payload_too_large`. Query strings over `execution.max_query_bytes` receive `414 uri_too_long`; combined headers over `execution.max_header_bytes` receive `431 headers_too_large`. A `Host` outside the `allowed_hosts` setting receives `400 disallowed_host`, and a CORS preflight from an origin outside `cors.origins` receives `403 cors_origin_denied` ([hosts, CORS and HTTPS](https://hinoki.caspel.dev/dev/web-security.md#debug-allowed-hosts-and-cors)). These are framework-level failures and do not need to be listed in the action's `errors=`.

### Answer validation failures with your own error

`input_errors=errors.InputErrors(...)` answers request validation failures with an `APIError` class of your own instead of `422 validation_error`, per input source: `body`, `query` (query parameters, `Query[...]`, filters and pagination) and `path`, with `default` for a source left unnamed. The answer keeps the problems as `details` (`path`, `code`, `message`). A route takes it on its decorator, a `RouteGroup` or an `API` class for its actions, a `Mount` for what it mounts, and `Hinoki(...)` for the whole application; the nearest scope wins (route, then class or group, then `Mount`, then the application), and a route without one keeps the default answer.

```python
from hinoki import errors, http
from hinoki.routing import RouteGroup


class BadPayload(errors.APIError):
    status = 400
    code = "invalid_payload"
    message = "Invalid payload."


class BadParams(errors.APIError):
    status = 422
    code = "invalid_parameters"
    message = "Invalid parameters."


orders = RouteGroup(
    "/orders",
    input_errors=errors.InputErrors(body=BadPayload, query=BadParams, path=BadParams),
)
```

- A request with problems in several sources answers the class of the first one in the order path, query, body, with every problem in `details`.
- The class is an `APIError` subclass with a `4XX` status and no `details_schema`; anything else raises `TypeError`. A `ValidationError` the action raises itself is not remapped.
- The OpenAPI document lists each class under its status with the problems as `details`, and drops the default `422` when every source is mapped. `ASGIClient(..., strict_errors=True)` accepts these codes.
- A generated CRUD action takes `input_errors=` from its `Mount` or the application; its own [`CrudErrors(validation=...)`](https://hinoki.caspel.dev/dev/crud-errors.md#choose-the-error-answers) wins for the body of a write. On [Kiso](https://hinoki.caspel.dev/dev/kiso.md) a hand-written action keeps its lane; a generated CRUD plan with `input_errors=` or `forbidden_query=` runs in Python (reason `input_errors` or `forbidden_query`).

### Decide the answer from all the problems

`input_errors=` also takes a function. It receives every problem of the request at once, as a tuple of `errors.InputProblem`, and returns the `APIError` to answer, or `None` to fall back to the classes of `InputErrors(...)` and then to `422 validation_error`. Pass the function itself, or `errors.InputErrors(answer=..., declares=(...))` to combine it with per-source classes and to list the classes it can return in the OpenAPI document. Here one body answers `422` for problems of shape (a missing field, a wrong type, a bad UUID) and for parameter problems, and `400` when only the body's values are wrong:

```python
# notes/apps/orders/api.py
from typing import Annotated, Literal

from hinoki import Schema, errors
from hinoki.errors import InputProblem, ValidationType
from hinoki.routing import RouteGroup
from hinoki.schema import Field


class InvalidRequest(errors.APIError):
    status = 422
    code = "invalid_request"
    message = "Invalid request."


class InvalidPayload(errors.APIError):
    status = 400
    code = "invalid_payload"
    message = "Invalid payload."


SHAPE = {ValidationType.REQUIRED, ValidationType.TYPE, ValidationType.UUID}


def entry(problem: InputProblem) -> dict[str, object]:
    return {"loc": list(problem.loc), "type": str(problem.type), "msg": problem.msg}


def answer(problems: tuple[InputProblem, ...]) -> errors.APIError:
    shape = [p for p in problems if p.type in SHAPE or p.source != "body"]
    if shape:
        return InvalidRequest(details=[entry(p) for p in shape])
    return InvalidPayload(details=[entry(p) for p in problems])


orders = RouteGroup(
    "/orders",
    input_errors=errors.InputErrors(
        answer=answer, declares=(InvalidRequest, InvalidPayload)
    ),
)


class OrderIn(Schema):
    count: int
    name: Annotated[str, Field(min_length=1, max_length=5)]
    kind: Literal["a", "b"] = "a"


@orders.post("/")
async def create_order(
    order: OrderIn, limit: Annotated[int, Field(ge=1)] = 10
) -> dict[str, int]:
    return {"count": order.count}
```

`{"name": ""}` answers `422 invalid_request` with only the `required` problem of `count`; `{"count": 1, "name": "", "kind": "c"}` answers `400 invalid_payload` with the `min_length` and `one_of` problems; `?limit=0` answers `422` whatever the body holds.

`InputProblem` has these fields; none of them holds the rejected input:

| Field | Meaning |
| --- | --- |
| `source` | `"path"`, `"query"` or `"body"` (`None` when it cannot be told) |
| `loc` | the source, the parameter and the path inside it: `("body", "order", "name")`, `("query", "limit")` |
| `field` | the last name in `loc`: `"name"` |
| `path` | the dotted path of the default `details`: `"order.name"` |
| `type` | an `errors.ValidationType`; the code a custom validator raises itself arrives as plain text |
| `msg` | Hinoki's message: `"must be at least 1 characters"` |
| `ctx` | the bound that was broken (`{"min_length": 1}`), or `None` |
| `detail` | the `ErrorDetail` behind it |

`ValidationType` is a `StrEnum` whose values are the `code` of the default `details`, a stable part of the API: `required`, `type`, `null`, `nul`, `finite`, `uuid`, `datetime`, `date`, `time`, `time_tz`, `duration`, `decimal`, `bytes`, `path`, `ipv4`, `ipv6`, `ipv4network`, `ipv6network`, `one_of` (a `Literal`, an `Enum` or `choices`), `pattern`, `min_length`, `max_length`, `ge`, `le`, `gt`, `lt` (number and date bounds alike), `multiple_of`, `union`, `discriminator_unknown`, `discriminator_required`, `discriminator_type`, `key_min_length`, `key_max_length`, `key_pattern`, `duplicate`, `duplicate_field`, `extra_forbidden`, `unknown`, `depth`, `too_deep` and `invalid_input`.

- The function is synchronous: it runs where the request is refused, on Kiso and on ASGI alike. An `async def` raises `TypeError` when it is passed, and a function that returns anything other than `None` or an `APIError` with a `4XX` status that does not commit is a `500 internal_error`.
- The function sees every problem of the request, so it decides the precedence; branch on `source` and `type` rather than on the order. The `details` it passes are the answer's `details`.
- A function that can return `None` keeps the default `422` in the OpenAPI document; pass `default=` too when it never falls back that far. `declares=` lists the classes it returns; the document shows them under their statuses, and `ASGIClient(..., strict_errors=True)` accepts their codes.
- The same scopes apply as for the classes: route, `RouteGroup` or `API` class, `Mount`, application.

### Answer after your own lookup

A `Schema` body parameter is checked before the action runs, so a caller who sends an invalid body to a row that does not exist, or that is not theirs, gets the validation answer instead of `404` or `403`. Annotate the body `http.Deferred[Schema]` to check it yourself: [access](https://hinoki.caspel.dev/dev/authentication.md), the path and the query are handled as usual, and the body is neither parsed nor checked until the action calls `value()`.

```python
from hinoki import Schema, errors, http

ROWS = {1: "first"}


class Rename(Schema):
    name: str


@http.patch("/notes/{note_id}", input_errors=errors.InputErrors(body=errors.BadRequest))
async def rename(note_id: int, body: http.Deferred[Rename]) -> dict[str, str]:
    if note_id not in ROWS:
        raise errors.NotFound()
    ROWS[note_id] = body.value().name
    return {"name": ROWS[note_id]}
```

`PATCH /notes/9` answers `404` whatever the body holds; `PATCH /notes/1` with `{"name": 3}` answers what an eager body does, `400` here, with the same `details`, because `value()` raises the answer the route's `input_errors=` choose (the default `422 validation_error` without them). Without a call to `value()` the body is never judged, so call it on every path that needs the data.

- `value()` returns the same checked object each time it is called.
- A malformed or unsupported body (invalid JSON, a wrong media type) also waits for `value()`; the body is still read, and `execution.max_body_bytes` still answers `413`, before the action runs.
- Path and query problems are answered before the action, as for any action, and are not part of the problems `value()` raises.
- It takes a JSON `Schema` of a `POST`, `PUT`, `PATCH` or `QUERY` action; anything else raises `RegistrationError` when the routes are bound. The OpenAPI document describes the body as it does a plain `Schema` parameter.
- On [Kiso](https://hinoki.caspel.dev/dev/kiso.md#what-is-native-and-what-still-runs-in-python) such an action is served by the Python pipeline (`lane_reason` `deferred_body`).

### Two-phase validation: structural binding first, semantic constraints after lookup

When you want structural and type checks (plus malformed JSON `400 invalid_json` and empty body `400 missing_body`) to fail in Phase 1 before `Access(user=..., user_timing="after_binding")` and before the handler's row lookup, while deferring declared semantic constraints such as `min_length` or `max_length` to Phase 2 (`value()`), combine `http.Deferred[Schema]` with `errors.InputErrors(defer=(...), deferred=...)`:

```python
from typing import Annotated

from hinoki import Field, Schema, errors, http

ROWS = {1: "first"}


class RenameChecked(Schema):
    name: Annotated[str, Field(min_length=1, max_length=20)]


class BadPayload(errors.APIError):
    status = 400
    code = "bad_payload"
    message = "Invalid payload."


@http.patch(
    "/items/{item_id}",
    input_errors=errors.InputErrors(
        defer=(errors.ValidationType.MIN_LENGTH, errors.ValidationType.MAX_LENGTH),
        deferred=BadPayload,
    ),
)
async def rename_checked(
    item_id: int, body: http.Deferred[RenameChecked]
) -> dict[str, str]:
    if item_id not in ROWS:
        raise errors.NotFound()
    ROWS[item_id] = body.value().name
    return {"name": ROWS[item_id]}
```

* Phase 1 runs before `user_timing="after_binding"` and before the handler: `{"name": 3}` answers `422` (`validation_error`) even when `item_id` does not exist; malformed JSON and empty bodies answer `400` (`invalid_json` / `missing_body`).
* Phase 2 runs when the handler calls `body.value()`: `PATCH /items/9` with `{"name": ""}` answers `404`; `PATCH /items/1` with `{"name": ""}` answers `400` (`bad_payload`) via `deferred=BadPayload`.
* Structural codes (`required`, `type`, `null`, `extra_forbidden`, `union`, `discriminator_*`, `depth`, `too_deep`, `invalid_input`, `duplicate_field`) cannot be listed in `defer=`; `InputErrors` rejects them with `ValueError` when declared.
* `hinoki doctor --action METHOD:/path` and `hinoki routes --format json` report `body_mode`, `deferred_types`, `deferred_error`, and the ordered `precedence` stages for each route.

## Database constraint errors on handwritten routes

By default, Hinoki translates `UniqueViolation` and `ProtectedError` to `409`, while `ForeignKeyViolation`, `CheckViolation` and `NotNullViolation` stay unhandled `500` server errors. Pass `db_errors=errors.DbErrors(...)` on an action (`@http.post(..., db_errors=...)`), a `RouteGroup`, an `API` class, a `Mount` or `Hinoki(...)` to map database constraint failures declaratively on handwritten routes:

<!-- doctest: skip reason="imports notes.apps.billing, a project module that is not in this repository" -->
```python
from hinoki import Schema, errors, http
from notes.apps.billing.models import Invoice

DuplicateNumber = errors.define(
    "DuplicateNumber",
    code="duplicate_number",
    status=400,
    message="An invoice with that number already exists.",
)
InvalidAccount = errors.define(
    "InvalidAccount",
    code="invalid_account",
    status=409,
    message="The referenced account does not exist.",
)


class InvoiceIn(Schema):
    number: str
    account_id: int


@http.post(
    "/invoices",
    atomic=True,
    db_errors=errors.DbErrors(unique=DuplicateNumber, foreign_key=InvalidAccount),
)
async def create_invoice(payload: InvoiceIn) -> dict[str, str]:
    row = await Invoice.acreate(number=payload.number, account_id=payload.account_id)
    return {"number": row.number}
```

* `errors.DbErrors` accepts `unique`, `foreign_key`, `check`, `not_null` and `protected`. Each option takes a `4XX` `APIError` subclass (with `commit=False`), a `4XX` HTTP status integer (which uses the built-in `UniqueConflict`, `ForeignKeyConflict`, `CheckConflict`, `NotNullConflict` or `ProtectedConflict` code at that status), or `None` to leave that failure unmapped. `unique` defaults to `errors.UniqueConflict` (`409`).
* When an `atomic=True` action raises a database error, Hinoki rolls the transaction back before translating the exception into the HTTP error. Key values, constraint names and SQL statements are never included in the response body.
* Mapped classes are listed in OpenAPI and accepted by `ASGIClient(..., strict_errors=True)`. On generated `crud(...)` routes, [`CrudErrors`](https://hinoki.caspel.dev/dev/crud-errors.md#choose-the-error-answers) takes precedence over `db_errors=`.

### Choose the duplicate error for one write

Use `errors.on_duplicate(...)` around a single insert or update when one action needs a specific status (`400` or `409`) and error code for a `UniqueViolation`:

<!-- doctest: skip reason="fragment: Invoice and InvoiceIn come from the earlier examples" -->
```python
@http.post("/invoices/import", atomic=True)
async def import_invoice(payload: InvoiceIn) -> dict[str, str]:
    with errors.on_duplicate(
        status=400, code="duplicate_number", message="Already imported."
    ):
        row = await Invoice.acreate(
            number=payload.number, account_id=payload.account_id
        )
    return {"number": row.number}
```

Pass either a `4XX` `APIError` subclass (`with errors.on_duplicate(DuplicateNumber):`) or `status=` (default `409`), `code=` and `message=`. Because the raised `APIError` never commits, any enclosing `atomic=True` or `db.atomic()` transaction rolls back before the error response is sent, and no key values or SQL reach the client.

When `security.redirect_https` is enabled, a plain HTTP request receives `308` with an HTTPS `Location` before routing or body parsing. The redirect requires an explicit `allowed_hosts` list and preserves the request method and target. A target that is not a path, such as `OPTIONS *`, is not redirected. See [browser security settings](https://hinoki.caspel.dev/dev/web-security.md#browser-security-headers-and-https).

`ModelValidationError` is raised before an ORM insert or update when a Model field constraint or custom validator refuses a value. In an HTTP request it uses the same `422 validation_error` response shape unless an [`app.error_handler`](https://hinoki.caspel.dev/dev/errors.md#exceptions-you-cannot-change) for it is registered as Schema validation, including field paths, codes and messages. The admin displays the field messages in its form. Keep Schema validation at the request boundary; Model checks also cover non-HTTP writes. See [Model field constraints and validators](https://hinoki.caspel.dev/dev/models.md#model-field-constraints-and-validators).

Every HTTP request receives a request ID in the configured `server.request_id_header` header (`x-request-id` by default). Hinoki generates the ID unless `server.trust_request_id=True` and the request comes from a configured trusted proxy with a valid inbound ID. Built-in error bodies also include `request_id`. A `GET` action may [leave the header out](https://hinoki.caspel.dev/dev/web-security.md#route-header-opt-out) (the ID stays in the body and the log). Use the ID to connect a client report with the server log entry. Unhandled exceptions are logged with the ID and returned as `500 internal_error` without exposing exception text. The `debug` setting adds the exception type, message and traceback to that answer for development.
