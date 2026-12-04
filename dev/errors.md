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

```python
@http.get("/idp/{idp_id}", errors=(IdpNotFound,))
async def read_idp(idp_id: int) -> IdpOut:
    raise IdpNotFound()
```

`status` must be 400 to 599 and `code` must not be empty. `base=` picks another parent class and `commit=True` makes the error [keep the transaction's writes](https://hinoki.caspel.dev/dev/transactions.md#keep-writes-and-still-answer-an-error).

## Exceptions you cannot change

A library or the database raises its own exception, which is not an HTTP error, and the client would receive `500 internal_error`. Answer it with a function on the app. The function receives the exception and returns the `APIError` to send; an instance can set its own `status`:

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
  * `route`: registered route template (e.g. `"/items/{item_id}"`), or `None` before routing or when no route matched (unmatched `404` and `405`).
  * `query`: raw query string without a leading `?`. Because query strings may carry user-supplied values, Hinoki never emits `query` automatically in default error responses or logs.
  * `allowed_methods`: tuple of allowed HTTP methods on `405` responses (from the router's `Allow` header), or `()` otherwise.
* `ErrorEvent.problems` carries the structured validation problems of a `422` (see below) and `()` for every other answer. A `413 payload_too_large` and a `415` also go through the formatter on ASGI and Kiso.
* The formatter shapes the framework's answers on Kiso, ASGI and WSGI, including those given before an action runs. Kiso gives some of them without entering Python: see [early answers](https://hinoki.caspel.dev/dev/errors.md#early-answers).
* A formatter registered or configured during `on_startup` is rendered after startup and is active before the worker starts serving. A matched request that fails inside the pipeline carries its method, decoded path, route template and raw query to the formatter, including for a request execution timeout (`504`).
* Generated `crud(...)` write/validation errors fall back to the Python lane when `error_formatter` is set so every `400`/`403`/`422` uses your formatter; `2xx` native handlers stay on Kiso's native lane. Non-default [JSON wire settings](https://hinoki.caspel.dev/dev/codecs.md#match-another-stacks-json-bytes) write the default error body in their form and keep generated CRUD on the Python lane for the same reason.

### Early answers and middleware {#early-answers}

On ASGI and WSGI the formatter runs for each request and receives its `method`, `path` and `query` (`503 not_ready` is the exception: all three are `""`). On Kiso:

| Answers | The event on Kiso |
| --- | --- |
| unmatched `404` and `405`, the [startup probe](https://hinoki.caspel.dev/dev/serving.md#optional-startup-probe)'s `405`, and everything after an action is chosen (`413`, `415`, `422`, a malformed query string, `504`, ...) except the refusals below | built for the request, as on ASGI |
| `400 bad_host`, `disallowed_host`, `bad_forwarded` and `bad_upgrade`; `403 cors_origin_denied`; `414`; `431`; `426 upgrade_required`; `503 overloaded` and `503 not_ready`; the startup probe's `406` and `400 invalid_query`; the `401` and `403` of `ClaimsJWTAuth` routes that Kiso authenticates itself | rendered **once**, after startup: `method`, `path` and `query` are `""` and `route` is `None` |

For the second row, keep the formatter a function of the event: a timestamp or a counter in it is frozen at startup. `request_id` is a placeholder that Kiso replaces with each request's ID in the headers and in the body, so do not transform it (no truncation or case change). In the body Kiso escapes the ID for your `Content-Type`: as a JSON string for `application/json` and `+json` types, as HTML entities (`& < > \" '`) for any other; generated IDs are hexadecimal and read the same either way. A [trusted inbound ID](https://hinoki.caspel.dev/dev/web-security.md#reverse-proxies-and-request-ids) is client text: where your formatter runs per request it receives the ID as sent and must escape it itself (`html.escape` for HTML), and neither escaping makes it safe inside a script or style block; a body may repeat it up to 64 times, and a worker whose formatter repeats it more often does not start.

The body of an unmatched `404` and of a `405` is the formatter's to shape on every server, and `Allow` lists the methods registered for the path (`HEAD` is added when `GET` is), unless the formatter returns its own. With a formatter that reads the event, Kiso sends each unmatched `404` and `405` through Python so the event has the real path and method, instead of answering natively from a pre-rendered body; a worker that is scanned for paths then pays that cost. These answers are given before an action is chosen, so they keep the application's security headers and request ID whatever a route's [header opt-outs](https://hinoki.caspel.dev/dev/web-security.md#route-header-opt-out) say.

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

`code_field=None` is for a body that carries no code, such as `{"detail": "text"}`: an action's declared errors then refer to the `Error` component and list no `enum`. [The `django-ninja` profile](https://hinoki.caspel.dev/dev/migrating-from-django-ninja.md#the-profile) sets it.

## Validation and binding errors

Input that does not match a path, query, header or body annotation fails before the handler runs. Schema validation is strict and reports field paths with `422`. Unsupported content types receive `415`; malformed supported content receives a parser error. A body larger than `execution.max_body_bytes`, or a multipart part larger than its parser's `max_part_bytes`, receives `413 payload_too_large`. Query strings over `execution.max_query_bytes` receive `414 uri_too_long`; combined headers over `execution.max_header_bytes` receive `431 headers_too_large`. A `Host` outside the `allowed_hosts` setting receives `400 disallowed_host`, and a CORS preflight from an origin outside `cors.origins` receives `403 cors_origin_denied` ([hosts, CORS and HTTPS](https://hinoki.caspel.dev/dev/web-security.md#debug-allowed-hosts-and-cors)). These are framework-level failures and do not need to be listed in the action's `errors=`.

When `security.redirect_https` is enabled, a plain HTTP request receives `308` with an HTTPS `Location` before routing or body parsing. The redirect requires an explicit `allowed_hosts` list and preserves the request method and target. A target that is not a path, such as `OPTIONS *`, is not redirected. See [browser security settings](https://hinoki.caspel.dev/dev/web-security.md#browser-security-headers-and-https).

`ModelValidationError` is raised before an ORM insert or update when a Model field constraint or custom validator refuses a value. In an HTTP request it uses the same `422 validation_error` response shape as Schema validation, including field paths, codes and messages. The admin displays the field messages in its form. Keep Schema validation at the request boundary; Model checks also cover non-HTTP writes. See [Model field constraints and validators](https://hinoki.caspel.dev/dev/models.md#model-field-constraints-and-validators).

Every HTTP request receives a request ID in the configured `server.request_id_header` header (`x-request-id` by default). Hinoki generates the ID unless `server.trust_request_id=True` and the request comes from a configured trusted proxy with a valid inbound ID. Built-in error bodies also include `request_id`. A `GET` action may [leave the header out](https://hinoki.caspel.dev/dev/web-security.md#route-header-opt-out) (the ID stays in the body and the log). Use the ID to connect a client report with the server log entry. Unhandled exceptions are logged with the ID and returned as `500 internal_error` without exposing exception text. The `debug` setting adds the exception type, message and traceback to that answer for development.

## Check the contract

Use `ASGIClient(..., strict_errors=True)` in tests to fail if a handler returns an error that it did not declare (an error answered by an `app.error_handler` counts too). `hinoki check` can also enforce rules about access, transaction, response and schema declarations; see [rules](https://hinoki.caspel.dev/dev/rules.md).

Earlier revisions exported these names from `hinoki` itself and kept the HTTP errors in `hinoki.httperrors`; both are gone. Use `errors.<Name>`; `from hinoki import NotFound` raises `ImportError`.
