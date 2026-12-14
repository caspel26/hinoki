# Errors

Hinoki separates malformed requests, authentication failures and application errors. Handlers may declare the application errors they can raise so clients and generated tools can inspect the contract.

## Built-in HTTP errors

Every public error type lives in one namespace: `from hinoki import errors`. It holds `errors.BadRequest`, `errors.Unauthorized`, `errors.Forbidden`, `errors.NotFound` and `errors.Conflict`, each derived from `errors.APIError`, plus the framework's own failures (`errors.RegistrationError`, `errors.ValidationError`, `errors.ObjectNotFound`, `errors.ErrorRegistry` and the others listed in the [reference](https://hinoki.caspel.dev/dev/reference/web.md)). They carry an HTTP status and a stable `code`. Raise them when the response is an expected part of the API:

```python
from uuid import UUID

from hinoki import Schema, errors, http


class TaskOutput(Schema):
    id: UUID
    done: bool


class TaskAlreadyDone(errors.Conflict):
    code = "task_already_done"
    message = "The task is already done."


@http.post(
    "/tasks/{task_id}/complete", errors=(errors.NotFound, TaskAlreadyDone), atomic=True
)
async def complete(task_id: UUID) -> TaskOutput: ...
```

The Tracker example declares the same error in [`errors.py`](https://github.com/caspel26/hinoki/blob/main/examples/tracker/tracker/apps/tasks/errors.py) and raises it from its `complete` action.

An action may declare several errors. The runtime maps a declared `APIError` to its status and response body. Unexpected exceptions remain server errors; do not expose exception text to clients.

## Your own errors need no registration

Every `APIError` subclass answers by itself with its `status`, `code` and `message`. Pick the base class whose status you want and `raise` it:

| Base class | Status | Use it for |
| --- | --- | --- |
| `errors.BadRequest` | 400 | a malformed or refused request |
| `errors.Unauthorized` | 401 | the caller is not authenticated |
| `errors.Forbidden` | 403 | the caller may not do this |
| `errors.UnknownUser` | 403 | a verified credential whose caller has no user in the application (`Access(user=...)`); code `unknown_user`, a `Forbidden` subclass |
| `errors.NotFound` | 404 | the resource does not exist |
| `errors.Conflict` | 409 | the request contradicts the current state (a duplicate, already done) |
| `errors.TooManyRequests` | 429 | a route's [rate limit policy](https://hinoki.caspel.dev/dev/endpoints.md#rate-limit-an-action) refused the request; `retry_after` seconds are sent as `Retry-After` |
| `errors.APIError` | the `status` you set | anything else |

<!-- doctest: continue -->
```python
class PaymentDeclined(errors.BadRequest):  # answers 400 on its own
    code = "payment_declined"
    message = "The payment was declined."


class QuotaExceeded(errors.APIError):  # any other status
    status = 402
    code = "quota_exceeded"
    message = "The quota is used up."
```

Declare them on the action with `errors=(PaymentDeclined,)` for the contract (OpenAPI, MCP, `strict_errors`). Nothing else is needed.

An error rolls back the action's `atomic=True` transaction. Raise it with `commit=True` (or set `commit = True` on the class) to commit the writes made so far and still answer the error; see [keep writes and still answer an error](https://hinoki.caspel.dev/dev/transactions.md#keep-writes-and-still-answer-an-error).

### Define an error in one call

`errors.define` builds the same kind of class in one line. It returns an ordinary `APIError` subclass, so it works in `raise`, in `errors=(...)` and in the OpenAPI document. The class is attributed to the module that calls `define`:

```python
# notes/apps/idp/errors.py
from hinoki import errors

IdpNotFound = errors.define(
    "IdpNotFound",
    code="011_001",
    status=404,
    message="The identity provider was not found",
)
```

<!-- doctest: skip reason="fragment: http is defined outside this block" -->
```python
@http.get("/idp/{idp_id}", errors=(IdpNotFound,))
async def read_idp(idp_id: int) -> IdpOut:
    raise IdpNotFound()
```

`status` must be 400 to 599 and `code` must not be empty. `base=` picks another parent class and `commit=True` makes the error [keep the transaction's writes](https://hinoki.caspel.dev/dev/transactions.md#keep-writes-and-still-answer-an-error).

### Define a table of errors

When a feature declares many errors that share defaults (such as `commit=True`, a common `status`, or a common `base`), `errors.define_many` builds them in one call and returns an `errors.ErrorTable`:

```python
from hinoki import errors, http

SessionErrors = errors.define_many(
    {
        "expired": (401, "The session has expired."),
        "revoked": (401, "The session was revoked."),
        "locked": errors.ErrorSpec(
            "locked", 423, "The account is locked.", commit=False
        ),
    },
    commit=True,
)


@http.post(
    "/sessions/refresh",
    errors=(SessionErrors.expired, SessionErrors["revoked"], SessionErrors.locked),
    atomic=True,
)
async def refresh_session() -> dict[str, str]:
    raise SessionErrors.expired()
```

* `table` accepts either a mapping (`code -> (status, message)`, `code -> message` when `status=` is set, or `key -> errors.ErrorSpec(...)`) or a sequence of `errors.ErrorSpec(code, status, message, commit=None, details=None, base=None, name=None)` rows. Per-row `commit`, `status` and `base` override the table defaults.
* Every row goes through the same validation and class construction as `errors.define`: codes must be non-empty and unique, statuses must be 400 to 599, `commit` must be a `bool`, `base` an `APIError` subclass and `details` a `Schema` subclass. Each generated class is attributed to the calling module, stays identity-stable per call and supports pickling.
* `ErrorTable` implements `Mapping[str, type[APIError]]` and exposes identifier keys as attributes via `__getattr__ -> type[APIError]`, so mypy types both `SessionErrors.expired` and `SessionErrors["expired"]` as `type[APIError]`. Use indexing (`Table["011_001"]`) for codes that are not Python identifiers or that share a name with a `Mapping` method, and `tuple(Table.values())` to declare every error in the table on an action.

### Typed error details

`details` is public data: a JSON array under the `details` key of the answer. To say what one item contains, set `details_schema` on the class to a `Schema`. Raise the error with one instance of that schema, or a list of them; Hinoki dumps each one (aliases applied), so only declared fields reach the wire:

```python
from typing import Annotated
from uuid import UUID

from hinoki import Schema, errors, http
from hinoki.fields import Field


class InvoiceOut(Schema):
    id: UUID


class LockInfo(Schema):
    invoice_id: UUID
    locked_by: Annotated[str, Field(max_length=64)]


class InvoiceLocked(errors.Conflict):
    code = "invoice_locked"
    message = "The invoice is locked by another update."
    details_schema = LockInfo


@http.post("/invoices/{invoice_id}/send", errors=(errors.NotFound, InvoiceLocked))
async def send_invoice(invoice_id: UUID) -> InvoiceOut:
    raise InvoiceLocked(
        details=LockInfo(invoice_id=invoice_id, locked_by="billing-job")
    )
```

The answer (default formatter), as run:

```json
{"error": "invoice_locked", "request_id": "ad9ebf77b5e8d2480000000000000000", "message": "The invoice is locked by another update.", "details": [{"invoice_id": "8e0c1c2e-0000-4000-8000-000000000001", "locked_by": "billing-job"}]}
```

`errors.define("InvoiceLocked", code=..., status=409, message=..., details=LockInfo)` is the one-call form. The class form is canonical: `define` returns `type[APIError]`, so mypy cannot check the `details=` argument of a `define` result, and the runtime check below does.

* `details` stays optional: `InvoiceLocked()` answers without a `details` key.
* Only an instance of exactly `details_schema` is accepted (a subclass could carry fields the document does not list). A dict, an instance of another schema or a non-sequence raises `TypeError` when the error is created, which the client sees as `500 internal_error` without text. Mypy rejects a `details=` that is not a `Schema`, a sequence of them, a list/tuple, or a mapping (such as a bare string). On a class without `details_schema`, a `Schema` instance is a `TypeError` too: it would be written without being narrowed to declared fields.
* The dumped details are encoded as JSON when the error is created: a value the encoder refuses (an object inside a `dict[str, Any]` field) is a `TypeError`, so every server answers `500 internal_error` instead of failing while the answer is written. Building the item is your code: `LockInfo(locked_by=user_input)` that fails validation raises a `ValidationError` before the error exists, and the framework answers it as it answers any `ValidationError` from an action (`422 validation_error`, naming the fields of the item). Build items from values you trust, or catch the `ValidationError` and raise another error.
* `details_schema` that is not a `Schema` subclass raises `TypeError` when the class is created (or when `define` is called). A class without `details_schema` takes `details` as given, as before.
* A generated CRUD resource cannot map validation to a class that has a `details_schema`: the problems are its details, so `crud(...)` refuses it with a `RegistrationError`.
* `datetime` fields inside typed `details` follow the application's [`ResponseSettings`](https://hinoki.caspel.dev/dev/codecs.md#match-another-stacks-json-bytes) (`datetime_utc="+00:00"` by default; set `ResponseSettings(datetime_utc="Z")` to write UTC offsets with `Z` and `datetime_precision="ms"` to truncate fractional seconds to milliseconds). Non-UTC offsets and naive datetimes keep their text unchanged. To override the format for one error class without changing the rest of the app, set `datetime_utc` and/or `datetime_precision` on the `APIError` subclass (or pass them to `errors.define(...)` / `ErrorSpec(...)`); nearest wins (`Field` over `SchemaConfig` over `APIError` over `ResponseSettings`). This applies to `APIError` subclasses, `errors.define`, `errors.define_many`, and the `event.details` passed to a custom `error_formatter`:

```python
from datetime import UTC, datetime

from hinoki import Hinoki, Schema, errors, http


class LockInfo(Schema):
    locked_at: datetime


class InvoiceLocked(errors.Conflict):
    code = "invoice_locked"
    details_schema = LockInfo
    datetime_utc = "Z"


@http.post("/invoices/lock", errors=(InvoiceLocked,))
async def lock_invoice() -> dict[str, str]:
    raise InvoiceLocked(
        details=LockInfo(locked_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))
    )


app = Hinoki(include=[lock_invoice])
# details[0]["locked_at"] is written as "2026-01-02T03:04:05Z"
# while normal routes keep the app default "+00:00"
```

The OpenAPI document lists the typed details only for the actions that declare the error (see [below](https://hinoki.caspel.dev/dev/errors.md#describe-the-error-body-in-openapi)), and an MCP tool description names the schema and its fields: `409 invoice_locked (details: list of LockInfo with invoice_id, locked_by)`. With [`rules.Actions.require_consistent_errors()`](https://hinoki.caspel.dev/dev/rules.md#an-opt-in-rule-consistent-error-codes) (`HNK-API-004`) `hinoki check` reports two declared errors that share a code but not a status or a `details_schema`.

## Exceptions you cannot change

A library or the database raises its own exception, which is not an HTTP error, and the client would receive `500 internal_error`. Answer it with a function on the app. The function receives the exception and returns the `APIError` to send; an instance can set its own `status`:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/main.py (continued)
from hinoki import errors

from notes.apps.billing.gateway import CardDeclined


@app.error_handler(CardDeclined)
def card_declined(error: CardDeclined) -> errors.APIError:
    return errors.APIError(error.reason, status=402, code="card_declined")
```

`CardDeclined` stands for any exception your code or a library raises, here one the Billing app's payment gateway client defines.

* The most specific class wins: a handler for `HardQuota` is used before one for its base `Quota`. Application handlers are consulted before the built-in ones.
* A handler may be `def` or `async def`. One that fails, or does not return an `APIError`, counts as "not handled" and the client receives `500 internal_error` without the exception text.
* An exception type can be registered once (a second registration raises `ValueError`), and only before the app serves (afterwards `RegistrationError`). The decorator returns the function unchanged. A class or a value that is not a function is refused with `TypeError`.
* `app.errors.handle(Kind)` is the same call without the `app` checks.
* The decorator needs the module-level `app` ([Register routes](https://hinoki.caspel.dev/dev/routes.md#the-application-module)); `app.error_handler(Kind)(handler)` registers a function defined elsewhere.

Built in, with nothing to write: `ObjectNotFound` is answered with `404 not_found`, and a database `UniqueViolation` with `409 unique_conflict` (`errors.UniqueConflict`) without exposing the constraint name. Register your own handler to replace either, or register `@app.error_handler(ForeignKeyViolation)` (imported from `hinoki.db`) to translate foreign-key constraint failures (such as `409`) instead of returning `500 internal_error`. To change these answers for one generated CRUD resource only, give `crud(...)` an [`errors=CrudErrors(...)`](https://hinoki.caspel.dev/dev/crud.md#choose-the-error-answers); the resource's mapping wins over `app.error_handler(...)` on its own routes.

## Customize the error response shape

Pass a synchronous `error_formatter` to `Hinoki(..., error_formatter=...)` (or `app.errors.set_formatter(...)`) to replace the default JSON envelope, `Content-Type`, status or headers for both application and framework errors (`ValidationError`, `InvalidBody`, `APIError`, `404`, `405`, `400 disallowed_host`, and unhandled `500`):

```python
import json
from hinoki import Hinoki
from hinoki.errors import ErrorEvent
from hinoki.http import Response


def format_error(event: ErrorEvent) -> Response | None:
    if event.status == 405:
        return Response(
            405,
            b"<html><body>Method not allowed</body></html>",
            headers={"allow": dict(event.headers).get("allow", "GET")},
            content_type="text/html",
        )
    payload = {
        "error_id": f"APP_{event.status}",
        "error_description": event.message or event.code,
    }
    return Response(
        event.status,
        json.dumps(payload),
        headers=event.headers,
        content_type="application/json",
    )


app = Hinoki(error_formatter=format_error)
```

* Return `None` to keep Hinoki's default JSON response for that event. If the formatter raises or returns an invalid response, Hinoki logs a generic warning and sends the default response. Returned responses are validated again, including their status, body and headers. A formatted `405` retains the router's `Allow` header unless the formatter supplies one.
* `ErrorEvent` carries `method`, `path`, `route`, `query` and `allowed_methods`:
  * `method`: HTTP method (e.g. `"GET"`), or `""` when the answer was made without a request: the [early answers Kiso renders at startup](https://hinoki.caspel.dev/dev/errors.md#early-answers), and `503 not_ready` on ASGI and WSGI. `path` and `query` are then `""` too.
  * `path`: raw requested path (e.g. `"/items/42"`).
  * `route`: registered route template (e.g. `"/items/{item_id}"`), including on a routed `405` (the matched path's template), or `None` before routing or when no route matched (unmatched `404`, startup probe `405`).
  * `query`: raw query string without a leading `?`. Because query strings may carry user-supplied values, Hinoki never emits `query` automatically in default error responses or logs.
  * `allowed_methods`: tuple of allowed HTTP methods on `405` responses (from the router's `Allow` header), or `()` otherwise.
* `ErrorEvent.error` is the `APIError` being answered, and `ErrorEvent.exc` the original exception. It is set for an `APIError` a handler raised, one an `app.error_handler` returned (`exc` is then the exception it translated), the built-in translations (`NotFound`, `Conflict` and the like, from `ObjectNotFound`, a unique or foreign-key violation, `ProtectedError`), the `401 Unauthorized` and `403 Forbidden` of an `Access` policy (on Kiso these are the [early answers](https://hinoki.caspel.dev/dev/errors.md#early-answers) rendered once at startup, so the event has the error but no method, path or query) and a generated CRUD mapping. It is `None` for the framework's own bodies: `422 validation_error`, an unmatched `404`, `405`, `413`, `415`, `400` request errors and `500 internal_error`. A formatter can reshape by catalogue entry:

  ```python
  import json

  from hinoki.errors import ErrorEvent
  from hinoki.http import Response


  def format_error(event: ErrorEvent) -> Response | None:
      if event.error is None:
          return None  # framework answers keep the default body
      body = {"error_id": event.code, "info": event.details or []}
      return Response(event.status, json.dumps(body), content_type="application/json")
  ```
* `ErrorEvent.problems` carries the structured validation problems of a `422` (see below) and `()` for every other answer. A `413 payload_too_large` and a `415` also go through the formatter on ASGI and Kiso.
* The formatter shapes the framework's answers on Kiso, ASGI and WSGI, including those given before an action runs. Kiso gives some of them without entering Python: see [early answers](https://hinoki.caspel.dev/dev/errors.md#early-answers).
* A formatter registered or configured during `on_startup` is rendered after startup and is active before the worker starts serving. A matched request that fails inside the pipeline carries its method, decoded path, route template and raw query to the formatter, including for a request execution timeout (`504`).
* Generated `crud(...)` write/validation errors fall back to the Python lane when `error_formatter` is set so every `400`/`403`/`422` uses your formatter; `2xx` native handlers stay on Kiso's native lane. Non-default [JSON wire settings](https://hinoki.caspel.dev/dev/codecs.md#match-another-stacks-json-bytes) write the default error body in their form and keep generated CRUD on the Python lane for the same reason.
* Narrow a formatter to specific HTTP statuses with `errors.scoped(formatter, statuses)` so Kiso keeps generated CRUD routes (statuses `400`, `401`, `403`, `404`, `408`, `409`, `413`, `415`, `422`, `504`), static mounts (`304`, `404`, `416`), and unmatched answers outside that set on the native lane:

  ```python
  from hinoki import Hinoki, errors
  from hinoki.errors import ErrorEvent
  from hinoki.http import Response


  def format_405(event: ErrorEvent) -> Response | None:
      return Response(404, b'{"error":"not_found"}', content_type="application/json")


  app = Hinoki(error_formatter=errors.scoped(format_405, (405,)))
  ```

  `errors.scoped(...)` returns a callable that answers `None` for any status outside `statuses` and works with `Hinoki(error_formatter=...)`, `app.errors.set_formatter(...)` and `Profile(error_formatter=...)`.

  To give one feature its own error shape, pass the formatter to its `Mount`. It answers every error under the prefix, an unmatched path there included, before the application's formatter; a formatter that returns `None`, or a status outside `error_statuses`, leaves the answer to the application's:

  <!-- doctest: skip reason="fragment: v2_routes is defined outside this block" -->
  ```python
  from hinoki import Hinoki
  from hinoki.routing import Mount

  app = Hinoki(
      include=[
          Mount("/v2", v2_routes, error_formatter=v2_format, error_statuses=(404, 422))
      ]
  )
  ```

  The prefix is matched by whole path segments, and two mounts cannot share a prefix. Without `error_statuses` the formatter is unscoped, which keeps the whole application off Kiso's native error lane; name the statuses to keep it.

### Early answers and middleware {#early-answers}

On ASGI and WSGI the formatter runs for each request and receives its `method`, `path` and `query` (`503 not_ready` is the exception: all three are `""`). On Kiso:

| Answers | The event on Kiso |
| --- | --- |
| unmatched `404` and `405`, the [startup probe](https://hinoki.caspel.dev/dev/serving.md#optional-startup-probe)'s `405`, and everything after an action is chosen (`413`, `415`, `422`, a malformed query string, `504`, ...) except the refusals below | built for the request, as on ASGI |
| `400 bad_host`, `disallowed_host`, `bad_forwarded` and `bad_upgrade`; `403 cors_origin_denied`; `414`; `431`; `426 upgrade_required`; `503 overloaded` and `503 not_ready`; the startup probe's `406` and `400 invalid_query`; the `401` and `403` of `ClaimsJWTAuth` routes that Kiso authenticates itself | rendered **once**, after startup: `method`, `path` and `query` are `""` and `route` is `None` |

For the second row, keep the formatter a function of the event: a timestamp or a counter in it is frozen at startup. `request_id` is a placeholder that Kiso replaces with each request's ID in the headers and in the body, so do not transform it (no truncation or case change). In the body Kiso escapes the ID for your `Content-Type`: as a JSON string for `application/json` and `+json` types, as HTML entities (`& < > \" '`) for any other; generated IDs are hexadecimal and read the same either way. A [trusted inbound ID](https://hinoki.caspel.dev/dev/web-security.md#reverse-proxies-and-request-ids) is client text: where your formatter runs per request it receives the ID as sent and must escape it itself (`html.escape` for HTML), and neither escaping makes it safe inside a script or style block; a body may repeat it up to 64 times, and a worker whose formatter repeats it more often does not start.

The body of an unmatched `404` and of a `405` is the formatter's to shape on every server, and `Allow` lists the methods registered for the path in declaration order (`HEAD` appears right after `GET` when the path's `GET` [answers it](https://hinoki.caspel.dev/dev/endpoints.md#turn-off-head)), unless the formatter returns its own. With an unscoped formatter, or a scoped one that includes `404` or `405`, Kiso sends those unmatched answers through Python so the event has the real path and method, instead of answering natively from a pre-rendered body; a worker that is scanned for paths then pays that cost. These answers are given before an action is chosen, so they keep the application's security headers and request ID whatever a route's [header opt-outs](https://hinoki.caspel.dev/dev/web-security.md#route-header-opt-out) say.

None of the early answers, and no unmatched `404` or `405`, reaches a [middleware](https://hinoki.caspel.dev/dev/middleware.md#order-and-what-stays-outside) on any server. A malformed query string on a matched route does: its `400 invalid_query` is raised inside the action's middleware.

Some answers are outside the formatter: a bare `400` for malformed HTTP/1.1 framing, and the [`WSGIAdapter`](https://hinoki.caspel.dev/dev/serving.md#wsgi)'s own `503` (the application could not start) and `400 bad_content_length`, which are fixed JSON bodies.

```python
import json

from hinoki import Hinoki
from hinoki.errors import ErrorEvent
from hinoki.http import Response
from hinoki.settings import AppSettings


def format_error(event: ErrorEvent) -> Response:
    # No clock or counter: Kiso may render this once and reuse it.
    body = {"code": event.code, "path": event.path, "id": event.request_id}
    return Response(event.status, json.dumps(body), content_type="application/json")


app = Hinoki(
    settings=AppSettings(allowed_hosts=("app.example.com",)),
    error_formatter=format_error,
)
```

A request for another host answers `{"code": "disallowed_host", "path": "", "id": "..."}` on Kiso and the same with the requested path on ASGI and WSGI.

### Structured validation problems

For a `422`, `ErrorEvent.problems` holds the validation problems as `ErrorDetail` objects. The default body still carries only `path`, `code` and `message`; the extra fields are for a formatter and never hold the rejected input:

| Field | Meaning |
| --- | --- |
| `expected` | the declared type of a `type` problem: `"int"`, `"float"`, `"bool"`, `"str"`, `"array"`, `"object"` |
| `got` | the JSON kind received: `"string"`, `"number"`, `"bool"`, `"array"`, `"object"` |
| `ctx` | the limit a bound broke: `{"ge": 1}`, `{"max_length": 50}` |
| `loc` | where it was read: `("body", "payload", "count")`, set when a body, a `Query[...]` schema or a plain path or query parameter (`("query", "n")`) is bound; the Kiso server and the ASGI server give a plain parameter the same problem |

`errors.pydantic_entries(event.problems)` converts them to pydantic-style entries `{"type", "loc", "msg"[, "ctx"]}` for a client that expects that shape:

```python
import json

from hinoki import errors
from hinoki.errors import ErrorEvent
from hinoki.http import Response


def format_error(event: ErrorEvent) -> Response | None:
    if not event.problems:
        return None
    body = {"detail": errors.pydantic_entries(event.problems)}
    return Response(event.status, json.dumps(body), content_type="application/json")
```

Branch on `event.problems`, which is filled for every validation answer, not on the status: a generated CRUD resource that remaps validation with [`errors=CrudErrors(validation=...)`](https://hinoki.caspel.dev/dev/crud.md#choose-the-error-answers) answers another status and still fills `problems`, with `event.exc` the original `ValidationError`.

A body `{"count": "x"}` for `count: int` becomes `{"type": "int_parsing", "loc": ["body", "payload", "count"], "msg": "Input should be a valid integer, unable to parse string as an integer"}`. The mapping covers `required`, type mismatches, `ge`/`le`/`gt`/`lt`, `min_length`/`max_length`, `one_of`, `pattern`, `extra_forbidden` and `datetime`. Anything else, and a union failure, becomes a generic `value_error` with Hinoki's own message. Messages are pydantic's English templates; the detailed text of the UUID parser is not reproduced, and a length bound on a mapping reads as a list's.

### Describe the error body in OpenAPI

The OpenAPI document describes Hinoki's default error bodies (a formatter that answers invalid input with another status than `422` also sets `ErrorContract(validation_status=400)`). When a formatter changes the shape, declare it with an `ErrorContract` so the document matches:

<!-- doctest: continue -->
```python
from typing import Annotated

from hinoki import Hinoki, Schema, errors
from hinoki.fields import Field


class ErrorBody(Schema):
    error_id: Annotated[str, Field(max_length=16)]
    error_description: Annotated[str, Field(max_length=500)]


app = Hinoki(
    error_formatter=format_error,
    error_contract=errors.ErrorContract(body=ErrorBody, code_field="error_id"),
)
```

`body` becomes the `Error` component, the codes an action declares in `errors=(...)` are listed as an `enum` under `code_field`, and `validation_body` (optional) replaces the `422` body. The contract changes only the document; the formatter produces the actual answers.

An error with a [`details_schema`](https://hinoki.caspel.dev/dev/errors.md#typed-error-details) is documented as its own variant of the status: the shared `Error` body, the code as a one-value `enum` and `details` as an array of the schema, on the actions that declare it. The default `Error` component itself does not change, and a status whose declared errors have no `details_schema` is documented exactly as before. As run, the `409` of the example above is:

```json
{"allOf": [
  {"$ref": "#/components/schemas/Error"},
  {"type": "object", "properties": {
    "error": {"enum": ["invoice_locked"]},
    "details": {"type": "array", "items": {"$ref": "#/components/schemas/LockInfo"}}}}]}
```

When one status has typed and untyped errors, the response is an `anyOf` of one such variant per typed error and one variant listing the untyped codes (`anyOf`, because a body without `details` can match several variants). `hinoki openapi --breaking-against` does not compare error response bodies, only request input and success responses, so a change to a typed `details` contract, or to these variants, is not detected. A generated CRUD action that maps validation to a class documents the validation problems as `details` of that answer, not of the shared `Error` component. With an `ErrorContract` the typed details are documented only when it names the field that holds them, `ErrorContract(body=..., code_field="error_id", details_field="where")` (it must be a field of `body`; without it the contract's body is used as is, because the formatter owns the shape). The field must be a list field, or untyped, of `body`.

The consistency rule and the documentation see only the classes an action declares in `errors=(...)`: not the built-in answers of a generated CRUD action that are not declared (`unique_conflict`, `not_found`) nor the `unauthorized` and `forbidden` of an access policy. `HNK-API-004` compares each class with the first class seen for its code.

`code_field=None` is for a body that carries no code, such as `{"detail": "text"}`: an action's declared errors then refer to the `Error` component and list no `enum`. [The `django-ninja` profile](https://hinoki.caspel.dev/dev/migrating-from-django-ninja.md#the-profile) sets it.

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
- A generated CRUD action takes `input_errors=` from its `Mount` or the application; its own [`CrudErrors(validation=...)`](https://hinoki.caspel.dev/dev/crud.md#choose-the-error-answers) wins for the body of a write. On [Kiso](https://hinoki.caspel.dev/dev/kiso.md) a hand-written action keeps its lane; a generated CRUD plan with `input_errors=` or `forbidden_query=` runs in Python (reason `input_errors` or `forbidden_query`).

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
* Mapped classes are listed in OpenAPI and accepted by `ASGIClient(..., strict_errors=True)`. On generated `crud(...)` routes, [`CrudErrors`](https://hinoki.caspel.dev/dev/crud.md#choose-the-error-answers) takes precedence over `db_errors=`.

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

`ModelValidationError` is raised before an ORM insert or update when a Model field constraint or custom validator refuses a value. In an HTTP request it uses the same `422 validation_error` response shape as Schema validation, including field paths, codes and messages. The admin displays the field messages in its form. Keep Schema validation at the request boundary; Model checks also cover non-HTTP writes. See [Model field constraints and validators](https://hinoki.caspel.dev/dev/models.md#model-field-constraints-and-validators).

Every HTTP request receives a request ID in the configured `server.request_id_header` header (`x-request-id` by default). Hinoki generates the ID unless `server.trust_request_id=True` and the request comes from a configured trusted proxy with a valid inbound ID. Built-in error bodies also include `request_id`. A `GET` action may [leave the header out](https://hinoki.caspel.dev/dev/web-security.md#route-header-opt-out) (the ID stays in the body and the log). Use the ID to connect a client report with the server log entry. Unhandled exceptions are logged with the ID and returned as `500 internal_error` without exposing exception text. The `debug` setting adds the exception type, message and traceback to that answer for development.

## Check the contract

Use `ASGIClient(..., strict_errors=True)` in tests to fail if a handler returns an error that it did not declare (an error answered by an `app.error_handler` counts too). `hinoki check` can also enforce rules about access, transaction, response and schema declarations; see [rules](https://hinoki.caspel.dev/dev/rules.md).

Earlier revisions exported these names from `hinoki` itself and kept the HTTP errors in `hinoki.httperrors`; both are gone. Use `errors.<Name>`; `from hinoki import NotFound` raises `ImportError`.
