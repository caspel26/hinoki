# Migrate from FastAPI

This page is for a team that already runs a FastAPI API and ports it to Hinoki one endpoint at a time, keeping the wire contract its clients depend on. It maps concepts, shows one endpoint on both sides, and says plainly what Hinoki does not have.

Three tools do most of the work: [`hinoki import openapi`](https://hinoki.caspel.dev/dev/import-openapi.md) writes the routes and schemas from the old API's OpenAPI document, [`hinoki parity`](https://hinoki.caspel.dev/dev/parity.md) compares the old and the new server request by request, and [the `fastapi` profile](https://hinoki.caspel.dev/dev/porting-profiles.md#fastapi) makes Hinoki write the error bodies FastAPI writes.

The left column of every table names a FastAPI concept as the port starts from it. What this page states about FastAPI's answers is what the profile pins as literal expected values (FastAPI 0.165.0, pydantic 2.14.4, Starlette 1.10.0, [porting profiles](https://hinoki.caspel.dev/dev/porting-profiles.md)). Anything else about those libraries is a description of how they are usually used, not a measurement. Other versions are not verified.

## Concept mapping

| FastAPI | Hinoki | Page |
| --- | --- | --- |
| `FastAPI()`, `app.include_router`, `APIRouter` | `Hinoki(include=[...])`, the `routes` list, `Mount`, `RouteGroup` (functions) or `API` classes | [routes](https://hinoki.caspel.dev/dev/routes.md), [function endpoints](https://hinoki.caspel.dev/dev/function-endpoints.md), [class endpoints](https://hinoki.caspel.dev/dev/class-endpoints.md) |
| `@app.get("/x")`, `@router.post(...)` | `@http.get("/x")`, `@http.post(...)`, or `@group.get(...)`; there is no application object to decorate | [endpoints](https://hinoki.caspel.dev/dev/endpoints.md) |
| pydantic `BaseModel` | `Schema`, Hinoki's own validator (no pydantic) | [schemas](https://hinoki.caspel.dev/dev/schemas.md), [validation](https://hinoki.caspel.dev/dev/schema-validation.md) |
| `Field(ge=1, max_length=5)` | `Field(...)` from `hinoki` with the same bound names | [validation](https://hinoki.caspel.dev/dev/schema-validation.md) |
| `response_model=Out`, `status_code=201` | the return annotation is the response; `status=201` on the decorator | [endpoints](https://hinoki.caspel.dev/dev/endpoints.md#responses) |
| a handler that returns a dict where a model is declared | a `500 internal_error`: the result is checked against the annotation | [the response check](https://hinoki.caspel.dev/dev/endpoints.md#the-response-is-checked-against-the-annotation) |
| path and query parameters | typed path parameters and typed query parameters; `Query[Schema]` for a group of them | [endpoints](https://hinoki.caspel.dev/dev/endpoints.md#bind-request-values) |
| `Header(...)`, `Cookie(...)` parameters | no binding: declare `request: Request` and read `request.headers` and `request.cookies` | [endpoints](https://hinoki.caspel.dev/dev/endpoints.md#bind-request-values), [cookies](https://hinoki.caspel.dev/dev/cookies.md) |
| `Form(...)`, `File(...)`, `UploadFile` | `Form[...]`, `UploadedFile` | [form bodies](https://hinoki.caspel.dev/dev/endpoints.md#form-bodies), [uploads](https://hinoki.caspel.dev/dev/endpoints.md#upload-files) |
| `Depends(get_user)`, `OAuth2PasswordBearer`, `HTTPBearer`, `APIKeyHeader` | `Access(auth=..., permissions=...)` with `BearerAuth` or `HeaderAuth`, read as a `Caller` parameter; there is no `Depends` | [authentication](https://hinoki.caspel.dev/dev/authentication.md), [load your application's user](https://hinoki.caspel.dev/dev/user-resolution.md) |
| a route without a dependency, public by accident | `access=Public("reason")`, listed by `hinoki check` | [authentication](https://hinoki.caspel.dev/dev/authentication.md#declare-a-public-action-with-a-reason) |
| `Depends(get_db)`, a shared client or pool | a `Module` that opens the resource in its `lifespan`; a handler parameter whose type is a `Resource` receives it | [modules](https://hinoki.caspel.dev/dev/modules.md#inject-a-worker-resource-into-a-handler) |
| `lifespan=`, `on_event("startup")` | `Module.lifespan`, `Hinoki(on_startup=..., on_shutdown=...)` | [modules](https://hinoki.caspel.dev/dev/modules.md), [sync and async](https://hinoki.caspel.dev/dev/sync-async.md) |
| `HTTPException(status_code=404, detail="x")`, exception handlers | `APIError` subclasses, `errors.NotFound`, `errors=(...)`, `app.error_handler`, `error_formatter` | [errors](https://hinoki.caspel.dev/dev/errors.md) |
| `RequestValidationError` handler | `input_errors=` on a route, group or application, and the profile's `error_formatter` | [validation and binding errors](https://hinoki.caspel.dev/dev/errors-validation.md#validation-and-binding-errors) |
| `def` handlers (run in a thread pool) and `async def` handlers | both work: `async def` is native and a plain `def` runs on a bounded thread pool (`execution.sync_workers`, `execution.sync_queue`; a full queue answers `503`) | [sync and async](https://hinoki.caspel.dev/dev/sync-async.md) |
| `BackgroundTasks` | `hinoki.jobs`: `Schema`-typed jobs enqueued in the transaction and run by `hinoki worker`; there is no in-process fire-and-forget after the response | [background jobs](https://hinoki.caspel.dev/dev/jobs.md) |
| `Middleware`, `@app.middleware("http")` | typed `Middleware`, application-wide or per action | [middleware](https://hinoki.caspel.dev/dev/middleware.md) |
| `CORSMiddleware`, `TrustedHostMiddleware`, `HTTPSRedirectMiddleware` | the `cors` and `security` settings groups, `allowed_hosts` | [web security](https://hinoki.caspel.dev/dev/web-security.md) |
| `StreamingResponse`, `FileResponse` | streaming responses and `http.File` | [streaming](https://hinoki.caspel.dev/dev/streaming.md) |
| `RedirectResponse`, `HTMLResponse` | `http.Redirect`, `http.HTML` | [cookies, redirects and HTML pages](https://hinoki.caspel.dev/dev/cookies.md) |
| `StaticFiles` | `http.Static` | [static files](https://hinoki.caspel.dev/dev/static-files.md) |
| `WebSocket` routes | `@http.websocket` actions with `Access` and typed JSON messages | [websockets](https://hinoki.caspel.dev/dev/websockets.md) |
| `fastapi-pagination`, `skip`/`limit` parameters written by hand | `pagination=PageNumberPagination(...)`, `LimitOffsetPagination(...)`, cursor pagination | [pagination](https://hinoki.caspel.dev/dev/pagination.md) |
| SQLAlchemy or SQLModel models, Alembic | `Model`, the ORM and `hinoki migrations plan` and `apply`; `hinoki db introspect` writes models for an existing database | [models](https://hinoki.caspel.dev/dev/models.md), [migrations](https://hinoki.caspel.dev/dev/migrations.md) |
| `pydantic-settings`, `BaseSettings` | a typed `AppSettings` subclass read from the environment | [settings](https://hinoki.caspel.dev/dev/settings.md) |
| `slowapi` and similar | `rate_limit=RateLimit(...)` | [rate limit an action](https://hinoki.caspel.dev/dev/endpoints.md#rate-limit-an-action) |
| `TestClient`, dependency overrides | `ASGIClient`; resources are provided by modules, so a test installs another module | [testing](https://hinoki.caspel.dev/dev/testing.md) |
| `/docs`, `/redoc`, `/openapi.json` | `Hinoki(openapi_url=..., docs_url=..., redoc_url=...)`: served only when set (`hinoki new` sets them) | [OpenAPI](https://hinoki.caspel.dev/dev/openapi.md) |
| `httpx` or `requests` for outbound calls | `hinoki.http.clients.HTTPClient`, `HTTPClient.fake` in tests | [HTTP clients](https://hinoki.caspel.dev/dev/http-clients.md) |

## One endpoint on both sides

The FastAPI side, as the port starts from it:

<!-- doctest: skip reason="imports fastapi and pydantic, which Hinoki does not install" -->
```python
from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI()


class ItemIn(BaseModel):
    name: str = Field(max_length=5)
    qty: int = Field(ge=1)


class ItemOut(ItemIn):
    id: int


def current_user(token: str = Depends(oauth2_scheme)) -> User: ...


@app.get("/items/{item_id}", response_model=ItemOut)
async def read(item_id: int, user: User = Depends(current_user)):
    row = ROWS.get(item_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no such item")
    return row


@app.post("/items", response_model=ItemOut, status_code=201)
async def create(data: ItemIn, user: User = Depends(current_user)): ...
```

The same two endpoints in Hinoki, with the `fastapi` profile so that clients keep reading `{"detail": ...}` errors:

```python
from typing import Annotated

from hinoki import Access, Field, Hinoki, http
from hinoki.auth import BearerAuth, Caller
from hinoki.errors import NotFound
from hinoki.porting import fastapi

ROWS = {1: {"id": 1, "name": "tea", "qty": 2}}


class ItemIn(fastapi.Schema):  # reads "5" as 5 and ignores unknown keys, like FastAPI
    name: Annotated[str, Field(max_length=5)]
    qty: Annotated[int, Field(ge=1)]


class ItemOut(ItemIn):
    id: int


class Tokens(BearerAuth[str]):
    def resolve_token(self, token: str) -> Caller[str] | None:
        return Caller("ada", "ada") if token == "good" else None


protected = Access(Tokens())


@http.get("/items/{item_id}", access=protected)
async def read(item_id: int) -> ItemOut:
    row = ROWS.get(item_id)
    if row is None:
        raise NotFound("no such item")
    return ItemOut(**row)


@http.post("/items", status=201, access=protected)
async def create(data: ItemIn) -> ItemOut:
    row = {"id": len(ROWS) + 1, **data.dump()}
    ROWS[row["id"]] = row
    return ItemOut(**row)


app = Hinoki(include=[read, create], profile=fastapi.PROFILE)
```

What changed besides the syntax:

- The user comes from `access=`, not from a parameter default. A handler that needs the caller declares a `Caller` parameter ([authentication](https://hinoki.caspel.dev/dev/authentication.md)); a route with no `access=` is refused at startup unless it says `Public("reason")`.
- The return annotation is the response model, and it is enforced: returning a dictionary where `ItemOut` is declared is a `500`, not a silent conversion.
- The success status is declared on the decorator; the profile does not guess it.
- There is no `Depends`. Per-request work belongs to `Access` and the `Caller`; worker-wide resources belong to a [module](https://hinoki.caspel.dev/dev/modules.md).

## What the profile does and does not do

`Hinoki(profile=fastapi.PROFILE)` writes `{"detail": "text"}` for an error, a `404` for an unmatched route, a `405`, a `401` and the pydantic entries of a `422`, and it describes those bodies in the OpenAPI document. `fastapi.Schema` and `fastapi.FilterSet` are opt-in bases that read loose input and ignore unknown keys. The tables and the differences it cannot close (no `input` key in a `422` entry, `415` for a request without a JSON body, `"1.50"` for a `Decimal` in a plain dictionary) are on [porting profiles](https://hinoki.caspel.dev/dev/porting-profiles.md#fastapi).

It never changes access rules, CSRF, `allowed_hosts`, CORS or the secure defaults of cookies, and it does not change success statuses, paths, parameter names or response models.

## Port an API step by step

1. **Export the old OpenAPI document** as JSON (`/openapi.json` of the running application). `hinoki import openapi` reads JSON only. It is the contract the port is measured against.
2. **Start the project** with `hinoki new` ([new project](https://hinoki.caspel.dev/dev/new-project.md)).
3. **Move the data.** If the API used SQLAlchemy over an existing database, adopt it instead of recreating it: `hinoki db introspect --output models.py` prints models for the tables (read-only), `hinoki migrations adopt APP` records the existing database as that app's baseline without changing it, and `hinoki check --live` reports drift ([adopt an existing database](https://hinoki.caspel.dev/dev/migrations.md#adopt-an-existing-database)). Point `HINOKI_DATABASE_URL` at a **copy** while the old API still writes.
4. **Generate the routes.** `hinoki import openapi spec.json --output src/legacy_api --profile fastapi` writes schemas that derive from `fastapi.Schema`, an error catalogue, security provider stubs that fail closed, and one group per tag whose handlers raise `NotImplementedError` ([import](https://hinoki.caspel.dev/dev/import-openapi.md)). A FastAPI document also lists `HTTPValidationError` and `ValidationError` schemas, which the profile already describes.
5. **Wire the application** with `Hinoki(include=..., profile=fastapi.PROFILE)`. If the old API wrote its own error envelope, pass an `error_formatter` of your own: an explicit argument wins over the profile.
6. **Implement the handlers**, security providers first. Replace each `Depends` by the mechanism in the table: `Access` and `Caller` for the user, a `Module` and a `Resource` for pools and clients, `hinoki.jobs` for `BackgroundTasks`, `request: Request` for headers and cookies. Declare every success status that differs from Hinoki's default.
7. **Compare the two servers** with [`hinoki parity`](https://hinoki.caspel.dev/dev/parity.md) and read every difference against [the profile's tables](https://hinoki.caspel.dev/dev/porting-profiles.md#fastapi). Keep the ones you accept in the parity catalogue.
8. **Gate the port.** `hinoki check` lists the public routes, the routes without security headers and the rest of the rules; `hinoki check --live` compares the models with the database.

## What has no equivalent

Each item was checked against `docs/` and `python/hinoki` when this page was written.

- **`Depends` and dependency overrides.** There is no per-parameter dependency graph. Use `Access` for authentication and permissions, `Caller` for the user, a `Module` with a `Resource` for worker-wide resources, and install another module in a test instead of overriding a dependency.
- **pydantic.** `Schema` is Hinoki's own validator: pydantic models, validators and `model_config` do not carry over, and there is no adapter ([use other libraries](https://hinoki.caspel.dev/dev/ecosystem.md)). Re-declare the model as a `Schema`; `hinoki import openapi` does it from the document.
- **`Header(...)` and `Cookie(...)` parameters**, and their OpenAPI entries. Read `request.headers` and `request.cookies`.
- **`BackgroundTasks`.** Work after the response is a job ([background jobs](https://hinoki.caspel.dev/dev/jobs.md)), not a task bound to the request.
- **SQLAlchemy sessions and Alembic.** The ORM, the migrations and the transaction model are Hinoki's own ([models](https://hinoki.caspel.dev/dev/models.md), [transactions](https://hinoki.caspel.dev/dev/transactions.md)); queries and migration scripts are rewritten, not translated.
- **Third-party FastAPI extensions** that rely on `Depends` or on the Starlette application object.

## Known divergences to expect

What `hinoki parity` typically reports on a ported FastAPI API, and what addresses each:

| Difference | Addressed by |
| --- | --- |
| error body shape and the `422` entries | the profile, or your own `error_formatter` |
| an `input` key in each `422` entry | accept the divergence: Hinoki never echoes rejected input |
| position and parser text of a JSON error | accept the divergence |
| `422` for a request without a body (`415` here) | accept the divergence |
| `1.5` for a `Decimal` in a plain dictionary (`"1.50"` here) | accept the divergence, or return a typed field |
| a success status other than `200` | declare `status=` on the decorator |
| unauthenticated and invalid credentials text | the profile writes `Not authenticated` for a missing credential; a rejected one keeps Hinoki's text |
| unknown keys and loose values in a request | `fastapi.Schema` and `fastapi.FilterSet` |

## See also

A worked port you can run: the [Pantry example](https://github.com/caspel26/hinoki/tree/main/examples/fastapi_port) goes from the exported document to a `hinoki parity` run.

[Porting profiles](https://hinoki.caspel.dev/dev/porting-profiles.md), [import an OpenAPI document](https://hinoki.caspel.dev/dev/import-openapi.md), [compare two servers](https://hinoki.caspel.dev/dev/parity.md), [errors](https://hinoki.caspel.dev/dev/errors.md), [authentication](https://hinoki.caspel.dev/dev/authentication.md), [modules](https://hinoki.caspel.dev/dev/modules.md), [use other libraries](https://hinoki.caspel.dev/dev/ecosystem.md).
