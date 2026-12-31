# Requests and responses

This page covers what one action receives and what it returns. How to organise actions is in [Function-based APIs](https://hinoki.caspel.dev/dev/function-endpoints.md) and [Class-based APIs](https://hinoki.caspel.dev/dev/class-endpoints.md); how they reach the application is in [Register routes](https://hinoki.caspel.dev/dev/routes.md). The fragments below add actions to the `invoices` group of the Billing app, which supplies their access policy and transactions.

## Declare an action

```python
# notes/api.py
from hinoki import Schema, http


class Health(Schema):
    status: str


@http.get("/health")
def health() -> Health:
    return Health(status="ok")
```

Use `@http.get`, `@http.post`, `@http.put`, `@http.patch`, `@http.delete` or `@http.query` (`from hinoki import http`), or the same methods on a `RouteGroup`. Route templates match paths exactly, including a trailing slash: `@http.get("/login/")` and `@http.get("/login")` are distinct actions with separate `405` `Allow` lists, and Hinoki never redirects between them. `/` remains the root path, empty segments such as `/login//` are rejected as templates and answer `404` on requests, OpenAPI records the declared path as written, and a `{*name}` tail route (used by `http.Static`) neither accepts a trailing slash in its template nor matches a request path ending in `/`. Hinoki also answers `HEAD` through each `GET` route: it runs the GET response path and returns the same status and representation headers without a body, so the GET handler runs for HEAD requests too ([turn it off](https://hinoki.caspel.dev/dev/endpoints.md#turn-off-head) for a handler that writes). A `405` response's `Allow` header lists the path's methods in registration order, with `HEAD` right after `GET` whenever the path's `GET` answers it.

| Option | Meaning |
| --- | --- |
| `status` | Success status (default `200`) |
| `access` | `Access` policy; `None` is public |
| `atomic` | `True` runs the action in a transaction ([transactions](https://hinoki.caspel.dev/dev/transactions.md)); there is no `transaction` option. `db.NoTransaction("reason")` [opts out and says why](https://hinoki.caspel.dev/dev/transactions.md#hold-no-transaction-on-purpose). Left out, the action takes the default of its class or `RouteGroup` (`False` otherwise); `atomic=None` is the same as leaving it out ("inherit") |
| `pagination` | Page-number policy ([pagination](https://hinoki.caspel.dev/dev/pagination.md)) |
| `parsers`, `renderers` | Body formats in and out ([codecs](https://hinoki.caspel.dev/dev/codecs.md)) |
| `errors` | `APIError` classes the action may raise ([errors](https://hinoki.caspel.dev/dev/errors.md)) |
| `rate_limit` | A rate-limit policy ([below](https://hinoki.caspel.dev/dev/endpoints.md#rate-limit-an-action)) |
| `cors` | `http.Cors(...)`: this action's own CORS policy, replacing the application's ([CORS](https://hinoki.caspel.dev/dev/web-security.md#cors-per-route)) |
| `head` | `GET` only: `False` answers `HEAD` with `405` instead of running the handler ([turn off `HEAD`](https://hinoki.caspel.dev/dev/endpoints.md#turn-off-head)). Left out, the action takes the default of its class or `RouteGroup`, then of the application |
| `check_host` | `GET` only: `False` answers a `Host` outside `allowed_hosts` on this literal path, for probes ([`check_host=False`](https://hinoki.caspel.dev/dev/web-security.md#check_host)) |
| `security_headers`, `request_id` | `GET` only: `False` answers without `X-Frame-Options` and `Referrer-Policy`, or without the request-id header, for probes ([opt out per route](https://hinoki.caspel.dev/dev/web-security.md#route-header-opt-out)) |
| `include_in_schema`, `tags`, `deprecated`, `operation_id` | What the [OpenAPI document](https://hinoki.caspel.dev/dev/openapi.md#per-action-controls) says about the action; `include_in_schema=False` leaves it out without changing how it is served or protected (left out, the action takes its class or group default; `include_in_schema=None` is the same as leaving it out, "inherit"), and `deprecated` (`True` or a `date`) also adds a `Deprecation` header and a warning log ([deprecate an action](https://hinoki.caspel.dev/dev/openapi.md#deprecate-an-action)) |
| `validate_response` | `False` skips the [response check](https://hinoki.caspel.dev/dev/endpoints.md#the-response-is-checked-against-the-annotation) |

Each option is checked when the route is declared or registered.

## Turn off `HEAD`

A `HEAD` request runs the `GET` handler and drops the body. For a handler that writes, such as one that redeems an invitation or consumes a login state, a link checker or a scanner sending `HEAD` has the same effect as a real visit. `head=False` answers it with `405` before access checks and the handler:

```python
from hinoki import Hinoki, http


@http.get("/invites/redeem/{code}", head=False)
async def redeem(code: str) -> dict[str, str]:
    return {"redeemed": code}
```

```text
$ curl -I localhost:8000/invites/redeem/abc
HTTP/1.1 405 Method Not Allowed
allow: GET
```

`Hinoki(implicit_head=False)` does the same for every `GET` action that does not say otherwise. You can also scope the default with `Mount(prefix, *items, implicit_head=...)`, `Admin(..., implicit_head=...)`, `RouteGroup(prefix, head=...)` or `class Invites(API, head=...)`. The nearest statement wins: the action's `head=`, then its `RouteGroup`, `API` class or `Admin`, then the innermost `Mount` that sets `implicit_head=`, then outer `Mount`s, then `Hinoki`. `head=True` turns it back on for one action.

A `GET` action that declares `atomic=True` or `atomic=db.NoTransaction(...)` without stating `head=` gets `head=False` automatically, overriding every enclosing default (`RouteGroup`, `API`, `Mount` and `Hinoki`). Only `head=True` on the action itself turns `HEAD` back on, and `hinoki check` lists every such action under `Atomic GET actions answering HEAD:` (`atomic_get_head` in JSON). This is a rule about `atomic=` on `GET` actions, not general write detection: a non-atomic `GET` that writes to a cache, sends email, calls an outbound service or mutates state outside `atomic=` still answers `HEAD` unless you set `head=False` or `implicit_head=False`.

The documentation pages, the OpenAPI document and the [startup probe](https://hinoki.caspel.dev/dev/serving.md) are not actions and keep answering `HEAD`. Actions generated by `crud(...)` follow the enclosing `Mount` and application settings.

The fragments below continue `notes/apps/billing/api.py` from [function APIs](https://hinoki.caspel.dev/dev/function-endpoints.md). Besides its imports they use these:

```python
from typing import Annotated

from hinoki import Field
from hinoki.http import XML, Form, Query, Request, UploadedFile
from hinoki.parsers import MultiPartParser
from hinoki.schema import Coerce
```

## Read with a body: `@http.query`

`QUERY` is the HTTP method for a read whose input does not fit a query string: it is safe and idempotent like `GET`, and carries a body like `POST`.

<!-- doctest: skip reason="fragment: Schema is defined outside this block" -->
```python
# notes/apps/billing/api.py (continued)
class InvoiceSearch(Schema):
    text: Annotated[str, Field(min_length=1, max_length=40)]
    limit: Annotated[int, Field(ge=1, le=100)] = 20


@invoices.query("/search")
async def search_invoices(data: InvoiceSearch) -> list[InvoiceOut]:
    rows = await Invoice.filter(reference__contains=data.text).limit(data.limit)
    return InvoiceOut.from_models(rows)
```

```sh
curl -X QUERY http://127.0.0.1:8000/billing/invoices/search -H 'content-type: application/json' -d '{"text": "2026"}'
```

* The body is bound, parsed and validated exactly as for `POST`: the same parsers, size limit and `400`/`413`/`415`/`422` answers.
* A `QUERY` action must not change state. `RouteGroup(atomic=True)` applies to `POST`, `PUT`, `PATCH` and `DELETE` only; pass `atomic=True` on the action if the read needs a transaction.
* `@http.query` inside an `API` class works like the other methods. A `405` answer lists `QUERY` in `Allow` where it is available; `HEAD` is answered through `GET` routes only. Hinoki sends no `Accept-Query` or cache headers by itself.
* The method is recent. Granian passes it through over ASGI and WSGI (both are tested), but a proxy, gateway, firewall or HTTP client may reject it, and browsers send a CORS preflight for it. Keep a `GET` or `POST` route beside it when clients cannot send `QUERY`.
* In the OpenAPI document a `QUERY` operation appears under the path's `query` field (`x-query` with `openapi_version="3.1"`); see [OpenAPI](https://hinoki.caspel.dev/dev/openapi.md#query-operations).

## Bind request values

A NUL character in a bound HTTP path or query parameter fails validation before the handler runs. For example, `?q=a%00b` for `q: str` returns `422` on both ASGI and Kiso.

Typed path parameters come from the path, query parameters from the query string, and a body parameter from the request body. Declare `request: Request` as the first parameter when you need headers, cookies or raw request data; it is injected only when that parameter is annotated.

<!-- doctest: skip reason="fragment: Schema is defined outside this block" -->
```python
# notes/apps/billing/api.py (continued)
class InvoiceLabel(Schema):
    id: UUID
    locale: Annotated[str, Field(max_length=35)]


@invoices.get("/{invoice_id}/label")
async def invoice_label(request: Request, invoice_id: UUID) -> InvoiceLabel:
    locale = request.headers.get("accept-language", "en")[:35]
    return InvoiceLabel(id=invoice_id, locale=locale)
```

Request path, query and body values are validated before the handler runs; a `Schema` body uses `Schema.validate()` and reports nested field errors with its parameter prefix. To look a row up first and judge the body afterwards, see [answer after your own lookup](https://hinoki.caspel.dev/dev/errors-validation.md#answer-after-your-own-lookup). Discriminated request variants belong in a wrapper `Schema` field (`Annotated[Cat | Dog, Field(discriminator="kind")]`); bare union body parameters are not supported. Hinoki does not coerce input values into different types, except in `Query[...]`, [`Form[...]`](https://hinoki.caspel.dev/dev/endpoints.md#form-bodies), [`XML[...]`](https://hinoki.caspel.dev/dev/endpoints.md#xml-bodies) and [lax query parameters](https://hinoki.caspel.dev/dev/endpoints.md#read-loose-query-parameters).

Return a `Schema` built from the row: `InvoiceOut.from_model(row)` or `InvoiceOut.from_models(rows)` ([model schemas](https://hinoki.caspel.dev/dev/model-schemas.md)). A returned `dict` or `Model` where a `Schema` is declared is a `500 internal_error` ([the response check](https://hinoki.caspel.dev/dev/endpoints.md#the-response-is-checked-against-the-annotation)). Use a wrapper `Schema` for a discriminated response union too; bare union return annotations are rejected by OpenAPI generation.

## Query strings as a Schema

`Query[...]` reads a whole query string into a `Schema`, for any method:

<!-- doctest: skip reason="fragment: Schema is defined outside this block" -->
```python
# notes/apps/billing/api.py (continued)
class InvoiceFilter(Schema):
    paid: bool = False
    limit: Annotated[int, Field(ge=1, le=100)] = 20


@invoices.get("/recent")
async def recent_invoices(filters: Query[InvoiceFilter]) -> InvoiceRecent:
    rows = await Invoice.filter(paid=filters.paid).limit(filters.limit)
    return InvoiceRecent(items=InvoiceOut.from_models(rows))  # ?paid=true&limit=5
```

Text is converted to the `int`, `float` and `bool` the `Schema` declares before the strict validation (a repeated key fills a `list` field, a single one still does). A value that does not convert, a repeated key for a scalar, a missing required field and an unknown key (by default) are `422` errors, reported with the parameter name as prefix. The `Schema` owns the whole query string, so the action takes no other query or page parameters, at most one `Query[...]`, and it cannot be a path parameter. OpenAPI lists one query parameter per field.

## Optional and constrained query parameters

A query parameter is `str`, `int`, `float`, `bool` or `UUID`. A default makes it optional, and `| None = None` says that it may be absent. `Field(...)` in `Annotated` adds constraints and documentation:

<!-- doctest: skip reason="fragment: invoices is defined outside this block" -->
```python
# notes/apps/billing/api.py (continued)
@invoices.get("/lookup")
async def lookup_invoices(
    reference: Annotated[str, Field(max_length=40)] | None = None,
    paid: bool | None = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
) -> list[InvoiceOut]:
    rows = Invoice.all()
    if reference is not None:
        rows = rows.filter(reference=reference)
    if paid is not None:
        rows = rows.filter(paid=paid)
    return InvoiceOut.from_models(await rows.limit(limit))  # ?paid=true&limit=5
```

`?limit=101` is a `422` whose detail is `{"path": "limit", "code": "le", "message": "must be less than or equal to 100"}`.

* The text is converted first, so a missing, repeated or unconvertible value fails as for any other scalar parameter. The constraints then run on the converted value, with the codes and messages of the same field in a `Schema`, reported under the parameter name. `strip`, `lower` and `upper` change the value the handler receives.
* A default other than `None` is checked once, when the routes are declared, and reaches the handler as written. One that the `Field(...)` rejects (`Annotated[int, Field(ge=1)] = 0`) or would rewrite (`"A "` under `strip`) raises `RegistrationError`; change it, or write `| None = None`.
* `Annotated[str | None, Field(max_length=40)] = None` means the same as the spelling above. A `str` without `max_length` is accepted, and [`Schemas.require_string_limits()`](https://hinoki.caspel.dev/dev/rules.md) looks at request `Schema` classes only.
* `X | None` needs a default (`= None`). A list or another shape is a field of a `Schema` taken as `Query[...]` (above).
* `Field(alias=...)`, `discriminator` and `default_factory`, and `Field(...)` written as the default (`q: str = Field(...)`), raise `RegistrationError` when the routes are declared; so do other types.
* A path parameter takes neither `| None` nor `Field(...)`: nothing would enforce it. The path and query parameters of a [WebSocket](https://hinoki.caspel.dev/dev/websockets.md) route take no `Field(...)` either; validate inside the handler.
* OpenAPI describes the constraints on the parameter. On [Kiso](https://hinoki.caspel.dev/dev/kiso.md#what-is-native-and-what-still-runs-in-python), a route with a `Field(...)` on a query parameter, even one with only a `description`, is served by the Python pipeline (`hinoki routes --lanes` shows `constrained_query_parameter`).

### Read loose query parameters

Query parameters are strict by default: `?limit=+5` and `?paid=yes` are `422`. `query_coerce=Coerce.LAX` (`from hinoki.schema import Coerce`) reads the bare `int`, `float`, `bool` and `UUID` query parameters of an action with the rules of a [lax `Schema`](https://hinoki.caspel.dev/dev/schema-validation.md#read-loose-input-coercelax). A `RouteGroup`, an `API` class and `Hinoki(...)` take the option too; the nearest scope wins (route, then group or class, then application), and `query_coerce=Coerce.STRICT` on an action keeps it strict inside a lax group.

<!-- doctest: skip reason="fragment: continues notes/apps/billing/api.py, where invoices is defined" -->
```python
# notes/apps/billing/api.py (continued)
@invoices.get("/legacy", query_coerce=Coerce.LAX)
async def legacy_invoices(
    paid: bool | None = None, limit: Annotated[int, Field(ge=1, le=100)] = 20
) -> list[InvoiceOut]:
    rows = Invoice.all() if paid is None else Invoice.filter(paid=paid)
    return InvoiceOut.from_models(await rows.limit(limit))  # ?paid=YES&limit=%2B5
```

| Declared | Also accepted |
| --- | --- |
| `int` | an optional `+` sign and surrounding spaces: `%205%20`, `%2B5` |
| `float` | an optional `+` sign, surrounding spaces and an exponent: `%2B1.5`, `1e3` |
| `bool` | `true`, `false`, `yes`, `no`, `on`, `off`, `t`, `f`, `y`, `n`, `1`, `0` in any case, surrounding spaces trimmed |
| `UUID` | any form of UUID text: plain hex, braces, `urn:uuid:`, upper case, surrounding spaces |

Anything else is refused as in strict mode, with the same problem: `5.0`, `1_000` and `0x1` for an `int`, `2` for a `bool`, `nan` and `inf` for a `float`. `Field(...)` constraints run on the converted value. `str` parameters, path parameters and `Query[...]` schemas (which follow their own `Schema` config) are not affected. On [Kiso](https://hinoki.caspel.dev/dev/kiso.md#what-is-native-and-what-still-runs-in-python) a lax action is served by the Python pipeline (`hinoki routes --lanes` shows `lax_query_parameter`).

### Refuse specific query keys

Unknown query keys are ignored, except the ones named in `forbidden_query=`: each one present answers `422 validation_error` with an `extra_forbidden` problem under its name. A `RouteGroup` or an `API` class takes the option too, and an action adds its own names to theirs.

<!-- doctest: skip reason="fragment: invoices is defined outside this block" -->
```python
# notes/apps/billing/api.py (continued)
@invoices.get("/open", forbidden_query=("page",))
async def open_invoices(limit: int = 20) -> list[InvoiceOut]:
    return InvoiceOut.from_models(await Invoice.filter(paid=False).limit(limit))
```

`?page=2` is a `422` whose detail is `{"path": "page", "code": "extra_forbidden", "message": "Extra inputs are not permitted"}`; `?other=1` is still ignored. A name the action reads itself (a query parameter, a field or alias of its `Query[...]`, a pagination or `FilterSet` parameter), including one inherited from the group or class, raises `RegistrationError` when the routes are bound. On [Kiso](https://hinoki.caspel.dev/dev/kiso.md#what-is-native-and-what-still-runs-in-python) such a route is served by the Python pipeline (`lane_reason` `forbidden_query`).

## Form bodies

A plain `Schema` parameter is a strict JSON body. Wrap it in `Form[...]` to read the same `Schema` from a form, whose values are all text:

<!-- doctest: skip reason="fragment: invoices is defined outside this block" -->
```python
# notes/apps/billing/api.py (continued)
@invoices.post("/import", status=201)
async def import_invoice(data: Form[InvoiceIn]) -> InvoiceOut:
    return InvoiceOut.from_model(await Invoice.acreate(data))  # reference=INV-1
```

Before validation, text is converted to the `int`, `float` and `bool` the `Schema` declares (and a lone value of a `list` field becomes a one-item list); `Schema` and JSON stay strict. A value that does not convert, or several values for a scalar, fails with the normal `422` type error. Empty text is not turned into `None`, and nested `Schema` fields are not read from form keys. An action with a `Form[...]` parameter and no `parsers=` uses `FormParser` (add `MultiPartParser()` explicitly for multipart text fields). `Form[...]` is valid only for the `Schema` body of a POST, PUT, PATCH or QUERY action, takes only form parsers (a JSON body needs a plain `Schema` parameter, so one cannot be coerced by mistake), and appears in OpenAPI as `application/x-www-form-urlencoded`.

## XML bodies

`XML[...]` reads a `Schema` from an `application/xml` body: the elements under the root become the fields, text is converted to the declared `int`, `float` and `bool`, and the strict validation follows.

<!-- doctest: skip reason="fragment: Schema is defined outside this block" -->
```python
# notes/apps/billing/api.py (continued)
class Line(Schema):
    sku: Annotated[str, Field(max_length=40)]
    qty: int


class Order(Schema):
    customer: Annotated[str, Field(max_length=120)]
    lines: list[Line]


@invoices.post("/orders", status=201)
async def receive_order(data: XML[Order]) -> OrderReceipt:
    return OrderReceipt(lines=len(data.lines))
    # <order><customer>Ada</customer><lines><sku>a</sku><qty>2</qty></lines></order>
```

A repeated element is a list (a single one still fills a `list` field), nested elements fill nested `Schema` fields, and an empty element is `None`. Attributes are not read and namespace prefixes are dropped (`<a:x>` and `<b:x>` are both `x`). Malformed XML, a DTD, a custom entity, mixed text and child elements, a character XML 1.0 forbids (a control character other than tab, carriage return and line feed, written directly or as `&#1;`), an `encoding` declaration other than UTF-8, or exceeding `XMLParser(max_depth=..., max_elements=...)` is `400 invalid_xml`. `max_depth` defaults to 32 and may be raised to at most 1000 (`hinoki.parsers.MAX_XML_DEPTH`); a larger value raises `ValueError` when the parser is created. As with `Form[...]`, the action takes only `XMLParser` (selected when `parsers=` is omitted), and the OpenAPI document lists `application/xml`.

## Upload files

Bind a file by the multipart field name. An action that declares a file parameter and no `parsers=` gets `MultiPartParser()` automatically, with its default limits, unless the application's `parsers=` include one; pass `parsers=[MultiPartParser(...)]` to change them. `UploadedFile` contains the client filename, claimed content type and in-memory `bytes`; it does not save files or validate their content.

<!-- doctest: skip reason="fragment: invoices is defined outside this block" -->
```python
# notes/apps/billing/api.py (continued)
@invoices.post(
    "/{invoice_id}/attachments",
    status=201,
    parsers=[MultiPartParser(max_parts=4, max_part_bytes=512_000)],
)
async def attach(
    request: Request, invoice_id: UUID, document: UploadedFile
) -> Attached:
    title = request.POST.get("title", "")[:120]
    # Validate content and choose a generated storage name before saving.
    return Attached(title=title, filename=document.filename, size=document.size)


@invoices.post("/{invoice_id}/scans", status=201)  # MultiPartParser() selected
async def attach_scans(invoice_id: UUID, scans: list[UploadedFile]) -> Attached: ...
```

`UploadedFile` requires exactly one part with that name. `list[UploadedFile]` requires at least one and keeps repeated parts in order. To make a single file optional, write `file: UploadedFile | None = None`. Declare the text fields next to the files as a `Form[Schema]` parameter; they are converted and validated like any form body (a failure is `422` with the parameter's path, such as `meta.pages`). A plain JSON `Schema` body cannot be combined with files and is refused at registration. Use `request.POST` for undeclared text fields or `request.FILES` when names or repetitions are dynamic.

<!-- doctest: skip reason="fragment: Schema is defined outside this block" -->
```python
class ScanMeta(Schema):
    title: str
    pages: int


@invoices.post("/{invoice_id}/scan", status=201)
async def attach_scan(
    invoice_id: UUID, meta: Form[ScanMeta], scan: UploadedFile
) -> Attached:
    return Attached(title=meta.title, filename=scan.filename, size=scan.size)
```
 Parser precedence for a file action: its own `parsers=` (which must then include `MultiPartParser`, or registration fails), then an application-wide `Hinoki(parsers=[...])` that includes a `MultiPartParser`, then the automatic `MultiPartParser()`. An application parser list without multipart does not apply to file actions, and actions without file parameters keep their parsers.

All declared files require `multipart/form-data`. A missing file is a `422` validation error; a wrong media type is `415`; malformed multipart is `400`; a part or complete body over its configured limit is `413 payload_too_large`. A zero-byte body with no `Content-Type` is treated as absent input for optional files; an explicitly multipart empty body is malformed, while a valid closing-boundary-only body has no parts. The default complete-body limit is 1 MiB, and the parser buffers bytes in memory: this API is for bounded small uploads, not streaming.

!!! warning
    Concurrent uploads multiply memory use. Keep limits conservative, never use the supplied filename as a filesystem path, and verify content instead of trusting the declared media type. See [parsers and renderers](https://hinoki.caspel.dev/dev/codecs.md#upload-files) and [testing uploads](https://hinoki.caspel.dev/dev/testing.md#test-file-uploads).

## Responses

Return a value matching the declared response type, or return `Response` (`from hinoki.http import Response`) when the handler must set a status, headers or body that a typed result cannot express, annotated as `InvoiceOut | Response`. Declare expected `APIError` subclasses in `errors=(...)`; their status, stable code and message feed the OpenAPI document and the strict test client ([errors](https://hinoki.caspel.dev/dev/errors.md)). Paginated actions are described in [pagination](https://hinoki.caspel.dev/dev/pagination.md). `http.Redirect`, `http.HTML` and the cookie methods of `Response` are in [cookies, redirects and HTML pages](https://hinoki.caspel.dev/dev/cookies.md); a handler may be annotated `-> http.Redirect` or `-> http.HTML`.

### Serve a fixed answer

A `GET` action whose answer never changes can opt in with `constant=True`. The Kiso server runs the handler once at startup, encodes the JSON answer, and serves every later `GET` and `HEAD` from Rust without calling Python. Status and headers match the ordinary answer.

```python
from hinoki import http


@http.get("/limits", constant=True)
async def limits() -> dict[str, int]:
    return {"max_items": 100}
```

The handler does not run per request, so its side effects (logging, counters) do not happen and its result is frozen until the worker restarts. Use it only for static data. Startup fails with a clear error when the action cannot be answered this way: a handler that is not an `async def` without parameters, one that uses `await`, one that returns `None` or a `Response`, or an action with an `access` policy. `rate_limit=`, `middleware=` and `pagination` are refused at declaration. With CORS configured, and on servers other than Kiso, the action runs normally on each request.

### Rate limit an action

`RedisRateLimit` counts the same budget in Redis instead of a table: see [Redis](https://hinoki.caspel.dev/dev/redis.md#rate-limits).

`RateLimit(limit, window)` admits `limit` requests per `window` seconds for one key. Its counters live in a database table that every worker and host shares, so the limit holds across workers and after a restart. A route names it with `rate_limit=`:

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
# notes/apps/accounts/api.py
from hinoki import http
from hinoki.ratelimit import RateLimit

from .schemas import LoginIn, SessionOut


@http.post("/auth/login", rate_limit=RateLimit(3, 3600, headers=True), atomic=True)
async def login(data: LoginIn) -> SessionOut: ...
```

The default storage, `DatabaseLimits()`, uses the `Database` of the worker and the `hinoki_rate_limits` table. Hinoki never creates it at import or at startup: register the app that owns it and apply its migration once per deployment.

```sh
hinoki app add ratelimit --models hinoki.ratelimit_store.models --migrations hinoki.ratelimit_store.migrations
hinoki migrations apply ratelimit
```

The algorithm is a cell rate (GCRA): a burst of `limit` is admitted at once, then one more request every `window / limit` seconds. A refused request uses up no quota. One statement counts each request, in the native core, on the async path and on the sync path alike. A route that otherwise runs on Kiso's native handler lane stays there.

| Argument | Meaning |
| --- | --- |
| `key` | `"client"` (default, the trusted client address; an IPv6 address counts by its /64), `"caller"` (the authenticated caller's id; an anonymous request falls back to the client) or a plain function of the `RateLimitContext` returning a string |
| `scope` | What the quota belongs to; the method and the route template (`GET /items`) by default, so one path under two methods has two quotas. Routes that give the same `scope` share one quota |
| `tenant` | A plain function of the context returning an extra key segment, so tenants never share a bucket |
| `cost` | What one request spends, at most `limit` |
| `unknown_factor` | A request with no known client address shares one bucket `unknown_factor` times as large (default 10). Set `server.trusted_proxies` behind a proxy |
| `headers` | `True` adds `RateLimit-Limit`, `RateLimit-Remaining` and `RateLimit-Reset` (whole seconds) to admitted and refused answers; the OpenAPI document lists them. Off by default |
| `on_error` | `"closed"` (default) answers `503 rate_limit_unavailable` when the table is unreachable or missing; `"open"` admits the request, counts it as `failed_open` and logs once a minute |
| `storage` | `DatabaseLimits(table=..., max_rows=..., timeout=..., sweep_every=...)` or `MemoryLimits(max_rows=..., sweep_every=...)`, which counts in one worker's memory and forgets on restart: for development and tests only. The buckets belong to the `MemoryLimits` instance, so routes given the same instance and the same `scope` and `tenant` count together |
| `clock` | A function returning an aware `datetime`; `hinoki.testing.ManualClock` in tests |

`window` is a whole number of seconds from 1 to 86,400. Arguments are checked when the route is declared: `limit` is a whole number from 1 to 4,294,967,295 and at most one request per microsecond of the `window`, and `timeout` is from 0.001 to 5 seconds; anything else is a `ValueError`. Keys are hashed in the native core and only the digest is stored: no address, user id or custom key reaches SQL, logs or metrics. The table holds about `max_rows` buckets (default 1,000,000): each worker counts them every `sweep_every` hits, so the cap can be exceeded by the new keys that arrive between two counts. The migration indexes its `state` column; expired rows are deleted in small batches, oldest first, while requests are counted (on PostgreSQL a bucket renewed meanwhile is kept), and once the table is full of live rows every new key of a `scope` counts in one shared overflow bucket of that `scope`, `unknown_factor` times as large, until rows expire. Keys already in the table keep their own buckets; the overflow bucket adds at most one row per `scope`, and while it is in use the `tenant` segment does not separate new keys. A flood of new keys therefore spends the overflow bucket and is refused, never admitted without a count. A key part is limited to 1,024 bytes, and an oversized one is answered `503`. One check, the wait for a connection, the sweep of expired rows and the count included, is bounded by `timeout` seconds (default 0.5, at most 5); the sweep gets at most half of it and runs before the count, so a stale "full" mark never refuses the first new key after rows expire. Hosts stamp buckets with their own clock, so keep host clocks in sync. A refusal and the unavailable and failed-open outcomes are counted in the [metrics](https://hinoki.caspel.dev/dev/metrics.md#what-is-exported); an `unavailable` outcome also counts a key, tenant or clock function that raised.

Any object with a `check` method is a policy too, when the application needs another store or rule:

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
# notes/apps/accounts/api.py
from hinoki import errors, http
from hinoki.ratelimit import RateLimitContext

from .stores import RedisStore  # your module's resource


class LoginLimit:
    async def check(self, context: RateLimitContext) -> None:
        store = context.resource(RedisStore)  # provided by a module, per worker
        if not await store.allow(f"login:{context.client}", limit=5, window=60):
            raise errors.TooManyRequests(retry_after=60)


@http.post("/auth/login", rate_limit=LoginLimit(), atomic=True)
async def login(data: LoginIn) -> SessionOut: ...
```

`check` is `def` or `async def` and returns to allow the request. It runs after the route is matched and the caller authenticated, and before the body is read, parsed or handled, so a refused request costs neither a body read nor a password hash. A sync `check` runs on the bounded executor, so it must use a sync client with finite timeouts (cancelling the waiter does not stop its thread); an async one runs on the event loop.

A `RateLimit` subclass may override `acheck(context)` to run an asynchronous policy; an overridden `check(context)` remains supported for synchronous policies.

`RateLimitContext` holds only `method`, `route` (the path template), `client` (the trusted client address, `None` when unknown; a forwarded address counts only from a configured trusted proxy), `caller` (the authenticated `Caller`, `None` on a public route) and `resource(kind)`, which returns the worker-owned resource that a [module](https://hinoki.caspel.dev/dev/modules.md) provided, such as a Redis client or the `Database`. It carries no headers, credentials, body or query values.

The refusal is `errors.TooManyRequests(retry_after)`: status 429, code `rate_limited`, and `Retry-After` set to `retry_after`, a whole number of seconds from 1 to 86,400 (anything else is refused when the error is created). The route documents it in OpenAPI by itself, with `Retry-After` as a required integer header. Only that error answers 429. Any other exception from the policy or its store, including a `TooManyRequests` that was built without its constructor, is answered `503 rate_limit_unavailable`: the request is refused rather than allowed unchecked, the answer and the log name the route and never the exception, and the application's error handlers and debug output never see it. Cancellation is not caught.

Limiting failed credentials of a `BearerAuth` provider belongs in that provider, because authentication runs first.

The policy runs after the route is matched and the caller is authenticated, so it never sees a request whose credentials were refused and cannot throttle failed authentication attempts (guessing a password or a token). To bound those, limit at the reverse proxy, or put the limit on an unauthenticated login route (as `/auth/login` above), where the handler checks the credentials after the policy has run.

A refusal emits a `RateLimited` [event](https://hinoki.caspel.dev/dev/events.md#authentication-and-rate-limit-events) (policy class name, route template, `retry_after`; no key, caller or address) when the application has a handler for it. A handler cannot change the `429`.

### The response is checked against the annotation

Every action's return value is checked against its return annotation, and the annotation itself is checked when the app starts. There is nothing to switch on.

<!-- doctest: skip reason="fragment: invoices is defined outside this block" -->
```python
# notes/apps/billing/api.py (continued)
@invoices.get("/{invoice_id}/raw")
async def raw_invoice(invoice_id: UUID) -> InvoiceOut:
    return {"id": invoice_id}  # a dict is not an InvoiceOut: 500 internal_error
```

- **At startup.** An annotation that cannot be checked stops the app with a `RegistrationError` that names the action: no annotation, `Any`, `object`, `set[...]`, a plain class, or `Response` inside a collection. ORM `Model` types are refused anywhere in the response annotation, including nested containers and unions; convert rows to a `Schema` or explicit mapping. `validate_response=False` skips value checks but does not permit a `Model` response annotation.
- **At runtime.** A result that does not match is a `500 internal_error`, because the fault is the server's, not the client's. With the [`debug` setting](https://hinoki.caspel.dev/dev/web-security.md#debug) on (development only; `hinoki dev` does not turn it on) the answer names the action, the type it returned and the annotation it broke, for example `raw_invoice returned a dict that does not match its return annotation InvoiceOut`. Without debug the body is generic. The log and the answer never contain the value itself. With `atomic=True` the check runs inside the transaction, so a mismatch rolls the write back.
- **What is accepted.** A `Schema` class, `list[...]`, `dict[str, ...]` and `Page[...]` of these, `str`, `int`, `float`, `bool` (a `bool` is not an `int`), `bytes`, `datetime`, `date`, `UUID`, `Decimal`, `None`, plain `dict` and `list`, `Any` or `object` as an item type, and unions of these. `Annotated[...]` and a PEP 695 `type` alias are unwrapped (a recursive alias stops the app with a `RegistrationError`; with `validate_response=False` too when it holds a `Schema`, because it cannot be narrowed; an alias that cannot be resolved, such as one with a `TypeVarTuple` parameter, is refused the same way, naming the action). The check never coerces.
- **`Response`.** `-> Response` and `InvoiceOut | Response` are accepted: a returned `Response` carries its own status, headers and body and is not checked. The OpenAPI document describes `InvoiceOut | Response` by its typed arm, `InvoiceOut`. `Redirect` and `HTML` are `Response` subclasses: `-> http.Redirect` is documented as a `3XX` with a `Location` header and `-> http.HTML` as `text/html`. Actions with a bodyless status (`204`, `304`) are not checked.
- **What it does not check.** A `Schema` instance is valid by construction, so the check is about the shape of the result, not the field values. A custom renderer or a `dump()` override can still change the bytes afterwards.

### Answer several statuses

An action that answers more than one status declares the other statuses in `responses=`, each with its body `Schema` (or `None` for no body), and returns an `http.Answer` for them. `ResponseSpec` adds the headers a status sends and a description; on the declared status it may only add those, because its body is the return annotation. The annotation names `http.Answer` beside the typed result:

<!-- doctest: skip reason="fragment: Schema is defined outside this block" -->
```python
# notes/apps/billing/api.py (continued)
from hinoki.http import ResponseSpec


class Health(Schema):
    status: str


class Gone(Schema):
    reason: str


@invoices.get("/health", responses={503: Health})
async def health(up: bool = True) -> Health | http.Answer:
    if up:
        return Health(status="ok")
    return http.Answer(Health(status="down"), status=503)


CACHE = {"Cache-Control": "How long the answer may be cached."}


@invoices.get(
    "/{invoice_id}/summary",
    responses={
        200: ResponseSpec(headers=CACHE),
        404: ResponseSpec(Gone, headers=CACHE),
    },
)
async def invoice_summary(invoice_id: UUID) -> InvoiceOut | http.Answer:
    cache = [("cache-control", "max-age=60")]
    row = await Invoice.filter(id=invoice_id).afirst()
    if row is None:
        return http.Answer(Gone(reason="no such invoice"), status=404, headers=cache)
    return http.Answer(InvoiceOut.from_model(row), headers=cache)
```

- `http.Answer(value, status=None, headers=())`: without `status` the value is checked against the return annotation like a plain result; with another status the value must be an instance of the `Schema` declared for it (or `None` where `None` is declared). Headers and cookies are sent as on a `Response`; `Content-Type` comes from the renderer, so a `Content-Type` in the headers of an `http.Answer` or a `ResponseSpec` raises `ValueError`, and one added to the answer afterwards is a `500 internal_error`.
- A status not in `responses=`, a value of another type, or an `http.Answer` returned by an action whose annotation does not name it is a `500 internal_error`, as for [the response check](https://hinoki.caspel.dev/dev/endpoints.md#the-response-is-checked-against-the-annotation). `responses=` without an `http.Answer` arm in the annotation raises `RegistrationError` when the routes are bound; a body on `204` or `304` raises `ValueError`.
- The OpenAPI document lists each status with its body under the action's media types, its headers and description.
- On [Kiso](https://hinoki.caspel.dev/dev/kiso.md#what-is-native-and-what-still-runs-in-python) an action whose annotation names `http.Answer` is served by the Python pipeline (`lane_reason` `typed_answers`).

## See also

- [Errors](https://hinoki.caspel.dev/dev/errors.md)
- [Parsers and renderers](https://hinoki.caspel.dev/dev/codecs.md)
- [Authentication](https://hinoki.caspel.dev/dev/authentication.md)
