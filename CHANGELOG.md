# 📋 Release Notes

All notable user-facing changes to Hinoki are recorded here, newest first. Hinoki is pre-alpha, so any release may change the API and the migration format. Entries below `Unreleased` have not been published; this repository has no tagged release yet.

## [Unreleased]

- **`def` model hooks run off the event loop**: blocking model, transaction, cache and client calls now work in `before_save`, `before_create`, `after_create` and `after_save` and join the write's transaction, a hooked write made by a hook is a savepoint, and a hook may open `db.atomic()` inside a sync handler's scope. **Breaking:** a `def` hook no longer sees a running loop, context variables it sets do not reach the caller, and each such hook costs a thread hand-off (an `async def` hook runs on the loop as before).
> `python/hinoki/orm/model.py`, `python/hinoki/runtime/hookthreads.py`, `python/hinoki/db.py`, `docs/model-hooks.md`
- **Blocking calls in scripts and commands (`app.blocking()`)**: `with app.blocking():` opens the application's modules on a private loop so a script can use the blocking model, transaction, cache and client calls. Management commands now find the database and the cache (before, `current_database()` and `current_cache()` failed in them), startup and shutdown hooks and the shell find the cache, and a Ctrl-C during a blocking call cancels it.
> `python/hinoki/app.py`, `python/hinoki/runtime/session.py`, `python/hinoki/runtime/services.py`, `docs/sync-async.md`
- **Blocking call errors name the method**: a blocking call made on the event loop or in a thread without a Hinoki sync context now names the method and its `a...` twin (cache, records, models, querysets, HTTP clients), for example ``await `ValueRecord.aget` `` in place of the text about sync model methods; `QuerySet.list` and `with db.atomic()` get a general message, a database cache `get` names `get_bytes`, and the refusal after a request ended reads `blocking calls are refused`.
> `python/hinoki/blocking.py`, `docs/cache.md`
- **Porting profiles for FastAPI, Django REST framework and Litestar**: `hinoki.porting.fastapi`, `hinoki.porting.django_rest_framework` and `hinoki.porting.litestar` each offer `PROFILE` and a loose `Schema`, answering errors and invalid input in the shapes those frameworks wrote when run; `hinoki import openapi --profile` accepts them. `ErrorContract(validation_status=...)` documents a validation status other than `422`.
> `python/hinoki/porting/`, `python/hinoki/errors.py`, `python/hinoki/openapi.py`, `python/hinoki/cli/importer.py`, `docs/porting-profiles.md`
- **`X-Forwarded-Host` from trusted proxies**: `server.trust_forwarded_host = true` (needs `server.trusted_proxies`) lets a peer in `trusted_proxies` replace `Host` with a single valid `X-Forwarded-Host`; a comma list, several headers or an empty value fall back to `Host`, and the header from any other peer is ignored. The effective host feeds the `allowed_hosts` check (`400 disallowed_host`), `Request.host`, the `redirect_https` `Location`, the session, cookie-auth and admin CSRF origin tests, the WebSocket `Origin` rule and the application MCP, identically on Kiso and Granian's ASGI interface. `WSGIAdapter` refuses to start with the setting, because WSGI cannot tell `X_Forwarded_Host` from `X-Forwarded-Host`.
> `python/hinoki/runtime/proxy.py`, `python/hinoki/settings.py`, `crates/kiso/src/proxy.rs`, `crates/bindings/src/policy.rs`, `crates/bindings/src/server/routes.rs`, `docs/web-security.md`, `docs/settings.md`
- **Plain parameter `422` problems on Kiso**: a path or query parameter the Kiso server rejects (`int`, `float`, `bool`, `uuid`, a missing or repeated query key) now reaches an `error_formatter` with the same `ErrorDetail` the ASGI server builds (`loc=("query", name)`, `expected`, `got`), so the `django-ninja` profile writes identical `422` bytes on both servers; the default `422` body does not change and no submitted value enters a problem.
> `crates/bindings/src/server/core.rs`, `crates/bindings/src/server/prepared.rs`, `crates/kiso/src/plan.rs`, `python/hinoki/runtime/pipeline.py`, `docs/errors.md`, `docs/migrating-from-django-ninja.md`
- **`django-ninja` profile and migration guide**: `Hinoki(profile=hinoki.porting.django_ninja.PROFILE)` makes errors `{"detail": ...}` with pydantic-style `422` entries (`type`, `loc`, `msg`, `ctx`), writes JSON and cookies the way django-ninja on Django does (`, ` separators, ASCII escapes, `charset=utf-8`, `Z` and millisecond datetimes, Django `Set-Cookie`), and describes those bodies in OpenAPI (`ErrorContract(code_field=None)` lists no code enum). The declaration-level helpers `ninja.Schema` (lax, unknown keys ignored), `ninja.FilterSet`, `ninja.LimitOffset` (`{"items", "count"}`, capped at 1000) and `ninja.crud` are opt-in and never applied globally; `Profile.replace` and `without` change one effect, an explicit argument wins over the profile and the profile over settings, a profile `wire` over a changed `settings.response` is a startup error, and `hinoki check` lists every effect (text and JSON). `hinoki import openapi --profile django-ninja` derives the generated schemas from `ninja.Schema`. Pagination problems now carry their source, type and bound for an `error_formatter`. The new page `docs/migrating-from-django-ninja.md` maps concepts, gives the port recipe and lists what has no equivalent.
> `python/hinoki/profiles.py`, `python/hinoki/porting/django_ninja.py`, `python/hinoki/app.py`, `python/hinoki/errors.py`, `python/hinoki/pagination.py`, `python/hinoki/cli/check.py`, `python/hinoki/cli/importer.py`, `docs/migrating-from-django-ninja.md`
- **`RateLimit.acheck` overrides**: a `RateLimit` subclass that overrides `acheck(context)` is awaited on the event loop and keeps the refusal handling (`TooManyRequests(60)` gives `429`); only the stock `check`/`acheck` pair takes the native decision path, and a check-only custom policy still works.
> `python/hinoki/runtime/pipeline.py`, `docs/endpoints.md`
- **`settings.CacheSettings`**: a `cache: settings.CacheSettings` field installs `CacheModule` with the `memory` (default, per process), `database` or `redis` backend, each with its own group (`cache.memory`, `cache.redis`, `redis.url` is a `Secret` that also reads `*_FILE`); a field of an unselected backend, `redis` without a URL, `database` without a `database` group and a second `CacheModule` in `modules=` are startup errors.
> `python/hinoki/settings.py`, `python/hinoki/cache.py`, `python/hinoki/app.py`, `docs/settings.md`, `docs/cache.md`
- **`hinoki parity`**: `hinoki parity run CATALOGUE --ref URL --cand URL [--report FILE] [--matrix FILE]` sends one TOML or JSON request catalogue to a reference and a candidate server and compares status, headers (ignore list or allowlist, repeated headers as multisets) and body (JSON by strict type, key order, duplicate keys and `NaN`; text or bytes otherwise), with `{ env = ... }` as the only way to carry a secret and every output redacted. Only `GET` runs by default (`--allow-mutations` or `--skip-mutations` for the rest), redirects are compared and never followed, strict known divergences exit 1 when `fixed`, and exit codes are 0 equal, 1 diverged or fixed, 2 usage, 3 incomplete. Optional read-only database rows (`--ref-db`, `--cand-db`; one guarded `select` or `with` per case, 1000 rows, 5 s), operator-run recorders for outbound calls, `hinoki parity init --from-openapi`, and a library form (`Catalogue`, `Runner.arun_case`). `HTTPClient` gains `host=` (a validated `Host` header; the connection and TLS name still use the URL) and `ClientResponse.header_items` (every response header in order, repeats kept).
> `python/hinoki/parity/`, `python/hinoki/cli/parity.py`, `python/hinoki/http/clients.py`, `crates/outbound/src/lib.rs`, `crates/bindings/src/outbound.rs`, `docs/parity.md`, `docs/http-clients.md`, `docs/cli.md`
- **`hinoki import openapi`**: `hinoki import openapi SPEC [--output DIR] [--package NAME] [--check] [--verify]` turns an OpenAPI 3.x JSON document into a package (`schemas.py`, `errors.py` with an optional `ErrorContract`, `security.py` with fail-closed provider stubs and `Access`/`Public` policies, a `RouteGroup` per tag whose handlers raise `NotImplementedError`, and a `hinoki-import.json` manifest). Output is deterministic; a re-run never overwrites an edited file (`<file>.new` and exit 1, missing handler stubs are appended after reading the file with `ast`), names are kept stable across runs, and the document is only data: nothing is executed or fetched, with limits on size, nesting and counts. `--verify` imports the result in a `python -I` subprocess and compares the regenerated OpenAPI document with the input. `hinoki db introspect` now writes non-BMP characters in names correctly and drops NUL and bidirectional controls from its comments (shared `hinoki.sourcenames`).
> `python/hinoki/openapiimport/`, `python/hinoki/cli/importer.py`, `python/hinoki/sourcenames.py`, `docs/import-openapi.md`, `docs/cli.md`
- **`HNK-DB-003`, `hinoki migrations adopt` and adopted-table docs**: `Models.match_live_schema()` is now a rule (id, explanation, `hinoki-rules.toml` waivers, a docs row) and `hinoki check --live` reports a model/live-schema drift through it, one violation per missing table, column, key, foreign key or index; a rule set that lists it reports `unverifiable` without `--live`, and it never runs at application startup. `hinoki migrations adopt APP [--database URL] [--schema NAME] [--name SLUG] [--dry-run]` reads a PostgreSQL or SQLite database (read-only), checks it has what the models name and writes a `0001-adopted` baseline with `adopted = true` and no SQL, so `plan --check` exits 0; MySQL and MariaDB are refused. `docs/migrations.md`, `docs/inspect.md`, `docs/rules.md` and `docs/models.md` gain the worked example, the `--live` option, the rule row and the app-side defaults paragraph.
> `python/hinoki/rules.py`, `python/hinoki/orm/drift.py`, `python/hinoki/cli/adopt.py`, `python/hinoki/cli/livedrift.py`, `python/hinoki/orm/migrations.py`, `docs/migrations.md`, `docs/rules.md`
- **Response settings (JSON bytes)**: `response.datetime_utc="Z"`, `response.datetime_precision="ms"`, `response.json_separators="spaced"`, `response.ensure_ascii` and `response.json_charset` write the JSON bytes a Django or django-ninja backend writes (`2026-01-02T03:04:05.678Z`, `, ` and `: `, `\u00e9`, `application/json; charset=utf-8`) for routes without their own renderers and for error bodies; they are also `JSONRenderer` keywords and `core.JsonWire`. Defaults write today's bytes, and a route with these options is served by the Python lane (`response_options` in `hinoki routes --lanes`).
> `python/hinoki/settings.py`, `python/hinoki/renderers.py`, `crates/bindings/src/request/json.rs`, `docs/codecs.md`, `docs/settings.md`
- **Protected cookie prefixes and wire fixes**: `__Secure-`, `__Host-`, `__Http-` and `__Host-Http-` cookie names are validated (deletion of an `__Http-` name carries `HttpOnly`), `response.cookie_format = "django"` quotes any value `http.cookies` would quote, also for error formatter responses, `http.Redirect` and `http.HTML` refuse a second `Location` or `Content-Type`, and the application MCP envelope uses the default `wire` JSON settings.
> `python/hinoki/http/response.py`, `python/hinoki/errors.py`, `python/hinoki/ai/mcpapp.py`, `crates/bindings/src/web.rs`, `docs/cookies.md`, `docs/app-mcp.md`
- **Response cookies, `Redirect`, `HTML` and `request.cookies`**: `Response.set_cookie(...)` and `Response.delete_cookie(...)` write `Max-Age`, `Expires`, `Path`, `Domain`, `Secure`, `HttpOnly` and `SameSite` (an empty value is allowed), `response.cookie_format = "django"` writes the header in the `http.cookies` form (`bff_token=""; expires=Thu, 01 Jan 1970 00:00:00 GMT; Max-Age=0; Path=/`), `http.Redirect(url, status=302)` refuses absolute targets and control characters unless `allow_external=True`, `http.HTML(body)` sends `text/html; charset=utf-8`, and `request.cookies`, `MiddlewareRequest.cookies` and `Credentials.cookies` expose the parsed `Cookie` header (trailing spaces of a cookie name are now dropped).
> `python/hinoki/http/response.py`, `crates/bindings/src/web.rs`, `docs/cookies.md`
- **HTTP clients (`hinoki.http.clients`)**: a pooling HTTP/1.1 client in Rust (`crates/outbound`, `hyper` + `tokio-rustls`) with any number of `HTTPClient` instances closed by `ClientsModule` (and injected by class when subclassed), mandatory timeouts, bounded retries, opt-in redirects that drop credential headers across origins, secret redaction, `TLS` (client certificate, extra CAs, verification switch), mapping of failed calls to application exceptions (`error=`, `errors=`) and `HTTPClient.fake(...)`.
- **HTTP client deadline, pool and retry fixes**: the total timeout covers pool wait, connect, retry delays, redirects and the body, TCP and TLS setup share the connect timeout, idle connections expire and are capped at 256 across origins, a cross-origin redirect also drops `Set-Cookie`, the per-request `Retry` (statuses and methods) reaches the transport, and fake clients enforces `max_response_bytes`.
> `crates/outbound/`, `crates/bindings/src/outbound.rs`, `python/hinoki/http/clients.py`, `docs/http-clients.md`
- **Cache `pop`, hashes, `ttl`, `ping` and `RedisCache`**: the cache API gains an atomic `pop`, hash fields, `ttl` and `ping`, and `RedisCache` is a bounded Redis backend that never pickles values.
> `python/hinoki/cache.py`, `docs/cache.md`
- **Rust RESP2 Redis client & typed cache records**: moved `RedisCache` transport to Rust (`crates/bindings/src/resp.rs` with `tokio` + `rustls`), added `HashRecord` and `ValueRecord` in `hinoki.cache`, and added `a`-prefixed async / unprefixed sync twins.
- **Atomic `HashRecord.update`**: the Redis update is one server-side `EVAL` (`EXISTS` and `HSET`) that keeps the key's expiration and returns `False` for a missing or expired record, so the Redis user needs permission for those commands; a Redis connection is reused only after a complete reply.
- **`SchemaConfig(coerce=Coerce.LAX)`**: a schema declared lax reads loose input (`"5"` as `5`, `"yes"` as `True`, a bare date as midnight UTC) from a fixed table, in Rust; strict stays the default, and a `crud(...)` with a lax schema leaves the native plan (`lax_schema`).
> `python/hinoki/schemaconfig.py`, `crates/bindings/src/schema/coerce.rs`, `docs/schema-validation.md`, `docs/schemas.md`
- **Structured validation problems**: `ErrorEvent.problems` carries `expected`, `got`, `ctx` and `loc` (never the rejected value), `errors.pydantic_entries(...)` converts them to pydantic-style entries, `errors.define(...)` builds an `APIError` class in one call and `errors.ErrorContract` describes a formatter's body in OpenAPI.
> `python/hinoki/errors.py`, `python/hinoki/openapi.py`, `crates/bindings/src/schema/`, `docs/errors.md`, `docs/schema-validation.md`
- **`hinoki db introspect` and `hinoki check --live`**: `db introspect` prints models for the tables of an existing PostgreSQL or SQLite database using read-only queries, writing what it cannot model as a comment; `check --live` reports where the models and the live schema differ.
> `python/hinoki/cli/db.py`, `python/hinoki/cli/livedrift.py`, `python/hinoki/orm/introspect.py`, `python/hinoki/orm/modelsource.py`, `docs/cli.md`, `docs/migrations.md`
- **Python-side `on_delete`**: `foreign_key(..., enforce="python")` applies `CASCADE`, `SET_NULL` and `RESTRICT` in the ORM for schemas whose foreign keys have no `ON DELETE` rule, inside a transaction, bounded in depth and rows; `ProtectedError` and `CascadeTooLarge` answer `409`.
> `python/hinoki/orm/cascade.py`, `python/hinoki/orm/queryset.py`, `docs/relations.md`, `docs/models.md`
- **`auth.AnyOf`**: combines 1 to 8 providers for one action: the first `Caller` wins, a wrong credential stops the chain (unless `on_invalid="continue"`), a request without credentials gets one `401` with one `WWW-Authenticate` challenge, and OpenAPI lists the members as alternatives.
> `python/hinoki/auth.py`, `python/hinoki/openapi.py`, `docs/authentication.md`
- **A list of providers in `Access`**: `Access(auth=[HeaderToken(), CookieSession()])` is shorthand for `AnyOf(...)` with its default options: the providers are alternatives, tried in order.
> `python/hinoki/auth.py`, `docs/authentication.md`
- **`APIError(commit=True)`**: an error raised with `commit=True` (or from a class with `commit = True`) commits the writes of the action's transaction and is then answered as usual; only route and user `atomic` scopes honour it, and any other exception still rolls back.
> `python/hinoki/errors.py`, `python/hinoki/db.py`, `docs/errors.md`, `docs/transactions.md`
- **Inherited CRUD bases and `stable_order=False`**: a `@crud(...)` class may derive from `API` subclasses that hold helpers and extra routes, and `stable_order=False` stops the generated list from appending the primary key to its order (the list then stays off the native CRUD lane).
> `python/hinoki/resources.py`, `python/hinoki/filters.py`, `docs/crud.md`, `docs/pagination.md`
- **`Public(reason)`**: `access=Public("reason")` declares an action public on purpose: it runs without authentication, `HNK-ACC-001` accepts it, `hinoki check` lists every public action with its reason and `hinoki routes --format json` adds `public_reason`. `@http` decorators, `crud(...)` and WebSocket actions accept it; `RouteGroup(access=...)` and the application MCP endpoint refuse it.
> `python/hinoki/auth.py`, `python/hinoki/routing.py`, `python/hinoki/cli/check.py`, `docs/authentication.md`, `docs/rules.md`
- **Empty route path on classes**: `@http.post("")` inside `API(path="/x")` (or a `RouteGroup("/x")`) now maps to `/x` exactly; a bare `""` outside a class or group is still refused.
- **Request and response contract fixes.** Composed cookie auth finds providers stored in mappings. Derived `FilterSet` classes keep inherited parameter names, CRUD validates detail schemas at registration, and `Page[T]` validation rejects offset pages. Error formatters fall back on invalid responses, keep the router's `Allow` on 405s, and use the worker's startup configuration for Kiso early responses.
> `python/hinoki/auth.py`, `python/hinoki/filters.py`, `python/hinoki/resources.py`, `python/hinoki/runtime/`, `crates/kiso/`

- **Quickstart and CRUD navigation**: show the first `/health` request and expected response in the README quickstart, and link the CRUD guide directly to its API reference.
> `README.md`, `docs/crud.md`

- **Admin theme polish & accessibility**: Raised `line-strong` contrast to WCAG 1.4.11 (≥ 3:1) across `studio`, `console`, and `paper`, added `--hn-check` for high-contrast checkboxes on `bento` light, fixed `console` sticky table headers and drawer offset, refined `paper` editorial typography/measure and `bento` mobile rail/dark borders, and added drawer `Escape`/focus handling, `⌘K` macOS shortcut detection, `prefers-reduced-motion` guards, and optional `--hn-font-data`/`--hn-drawer-shadow`/`--hn-login-shadow`/`--hn-topbar-h` tokens.

---

### 💥 Breaking Changes

#### 🔐 `PasswordHasher` sync/async pair renamed, no aliases
> `python/hinoki/crypto.py`, `python/hinoki/admin/users/`, `docs/authentication.md`, `docs/admin.md`, `docs/sync-async.md`, `docs/modules.md`, `examples/blog/`

The sync and async forms now read as a pair: `hash_sync` -> `hash`, `verify_sync` -> `verify`, and the awaitable `hash` -> `ahash`, `verify` -> `averify`. The old names are gone, so `hasher.hash(...)` is now blocking: change `await hasher.hash(x)` to `await hasher.ahash(x)` and `hasher.hash_sync(x)` to `hasher.hash(x)` (same for `verify`). A custom hasher passed to `AdminAccounts(hasher=...)` must implement `hash`, `ahash` and `averify` (and optionally `needs_rehash`).

#### 🔁 Cache, file storage and `RateLimit` sync/async pairs renamed, no aliases
> `python/hinoki/cache.py`, `python/hinoki/storage.py`, `python/hinoki/ratelimit.py`, `docs/cache.md`, `docs/storage.md`, `docs/sync-async.md`

Same convention as `PasswordHasher`: the `a` prefix is the awaitable and the bare name is the blocking twin; the `_sync` suffix is gone. `Cache`, `MemoryCache` and `DatabaseCache`: `get`, `set`, `delete`, `get_bytes`, `set_bytes` -> `aget`, `aset`, `adelete`, `aget_bytes`, `aset_bytes`, and `get_sync`, `set_sync`, `delete_sync`, `get_bytes_sync`, `set_bytes_sync` -> `get`, `set`, `delete`, `get_bytes`, `set_bytes`. `FileStorage`, `MemoryFileStorage` and `LocalFileStorage`: `save`, `read`, `exists`, `delete` -> `asave`, `aread`, `aexists`, `adelete`, and `save_sync`, `read_sync`, `exists_sync`, `delete_sync` -> `save`, `read`, `exists`, `delete`. `RateLimit`: `decide`, `check` -> `adecide`, `acheck`, and `decide_sync`, `check_sync` -> `decide`, `check`. `get_schema`, `set_schema`, `get_or_set` and `open_response` have no blocking twin and keep their names. Change `await cache.get(k)` to `await cache.aget(k)` and `cache.get_sync(k)` to `cache.get(k)` (likewise for the others); a custom `Cache` or `FileStorage` backend must implement the new names.

#### 🧹 Slim top-level `hinoki` public surface and lazy exports ([ADR 0009](docs/adr/0009-public-api-surface.md))
> `python/hinoki/__init__.py`, `python/hinoki/http/__init__.py`, `python/hinoki/schema/__init__.py`, `python/hinoki/auth.py`, `python/hinoki/runtime/__init__.py`, `docs/`, `examples/`, `tests/`

Reduced `hinoki.__all__` from 67 eager re-exports to 17 core symbols (`API`, `UNSET`, `Access`, `Caller`, `Field`, `Hinoki`, `Includable`, `Mount`, `RouteGroup`, `Schema`, `Unset`, `__version__`, `crud`, `errors`, `http`, `rules`, `settings`), loaded lazily via `__getattr__` (cutting `import hinoki` startup time from ~100 ms / 252 modules to ~3 ms / 8 modules). Import domain-specific symbols from their submodules instead:

- `hinoki.http`: `Request`, `Response`, `set_cookie`, `UploadedFile`, `Form`, `Query`, `XML`
- `hinoki.auth`: `APIKeyAuth`, `BaseAuth`, `BearerAuth`, `HeaderAuth`, `Permission` (plus `Access` and `Caller`)
- `hinoki.schema`: `Invalid`, `SchemaConfig`, `SchemaExtra`, `before_validate`, `field_check`, `field_normalize`, `object_check`, `computed_field`, `derive`, `Email`, `Url`, `Slug`, `Secret`
- `hinoki.parsers`: `Parser`, `JSONParser`, `FormParser`, `MultiPartParser`, `TextParser`, `BytesParser`, `XMLParser`
- `hinoki.renderers`: `Renderer`, `JSONRenderer`, `HTMLRenderer`, `XMLRenderer`
- `hinoki.modules`: `Module`, `ModuleContext`, `Resource`
- `hinoki.ratelimit`: `RateLimit`, `RateLimitContext`, `RateLimitPolicy`
- `hinoki.resources`: `Crud`, `CrudAccess`, `RowScope`, `all_rows`, `own_rows`, `from_user`
- `hinoki.routing`: `Route`
- `hinoki.runtime`: `RuntimeConfig`

#### 📦 Move rule families to `hinoki.rules`
> `python/hinoki/__init__.py`, `python/hinoki/scaffold.py`, `README.md`, `docs/rules.md`, `docs/transactions.md`, `docs/tutorial/5-rules.md`, `docs/tutorial/8-projects.md`, `examples/blog/blog/rules.py`, `examples/tracker/tracker/rules.py`, `examples/mailroom/mailroom/rules.py`, `tests/publicapicontracttest.py`, `tests/rulestest.py`, `tests/atomictest.py`, `tests/autoloadtest.py`, `tests/checkclitest.py`, `tests/importrulestest.py`, `tests/projects/rulesapp.py`, `tests/schemacollectionstest.py`, `tests/schemaenumstest.py`, `tests/schemaunionstest.py`

Removed the top-level `hinoki.Actions`, `hinoki.Imports`, `hinoki.Models`, `hinoki.Schemas` and `hinoki.Transactions` exports. Import the module with `from hinoki import rules` and use `rules.Actions`, `rules.Transactions`, etc., or import specific names from `hinoki.rules`.


#### 🗺️ Explicit project route map and removal of `[[apps]] routes` / `prefix`
> `python/hinoki/project.py`, `python/hinoki/scaffold.py`, `python/hinoki/cli/project.py`, `docs/routes.md`, `docs/cli.md`

Registering an app in `hinoki.toml` and exposing its HTTP routes in the project's `routes.py` are now separate decisions:

- Removed `routes` and `prefix` from `[[apps]]` in `hinoki.toml` (`load_manifest()` rejects them with a `ProjectError` migration hint showing the `Mount(...)` line to add to `<project>/routes.py`, without inventing a target when only `prefix` is present).
- Removed `--prefix` from `hinoki app create`, and removed `--routes` and `--prefix` from `hinoki app add`. `hinoki app create` prints the `Mount("/<name>", <name>_routes)` snippet instead of editing `<project>/routes.py`.
- `manifest_routes()` and automatic `Hinoki(settings=ProjectSettings)` loading now read only `[project] routes` (returning `[]` when omitted). Scaffolded `main.py` omits `include=manifest_routes()` and relies on automatic `[project] routes` loading; explicit `include=` (including `include=[]`) continues to override it.

Before:
```toml
[[apps]]
name = "billing"
models = "acme.apps.billing.models"
migrations = "acme.apps.billing.migrations"
routes = "acme.apps.billing.routes:routes"
prefix = "/billing"
```

After:
```toml
# hinoki.toml
[[apps]]
name = "billing"
models = "acme.apps.billing.models"
migrations = "acme.apps.billing.migrations"
```
```python
# acme/routes.py
routes: list[Includable] = [health, Mount("/billing", billing_routes)]
```

#### 🧹 Remove deprecated `hinoki.Reply` alias and `hinoki.reply` shim
> `python/hinoki/__init__.py`, `python/hinoki/reply.py`

Removed the deprecated `hinoki.Reply` top-level alias and the `hinoki.reply` compatibility module. Import `Response` (`hinoki.Response`, `hinoki.http.Response`, or `hinoki.http.response.Response`) and `ResponseHeaders` / `set_cookie` / `encode_header` from `hinoki.http.response` instead.

#### 🧹 Remove legacy `Schema(..., model=...)` class keyword
> `python/hinoki/schema/base.py`, `python/hinoki/schema/meta.py`, `python/hinoki/schema/decorators.py`, `python/hinoki/derive.py`, `docs/model-schemas.md`, `docs/schema-validation.md`

Removed the legacy `class Out(Schema, model=Model)` class keyword and `@derive(...)` without a model argument (`TypeError`). Use `@derive(Model, only=(...))` (or `@derive(Model)`) instead.

#### 🧹 Remove implicit `Model → Schema` HTTP response conversion
> `python/hinoki/runtime/pipeline.py`, `docs/model-schemas.md`, `docs/endpoints.md`

Handlers annotated with a `Schema` return type no longer implicitly convert a returned `Model` via `from_model()`; returning a `Model` now fails the response contract check with `500 internal_error` (`ResponseContractError`, rolling back `atomic=True` transactions before the HTTP response). Convert explicitly with `Out.from_model(row)` or an ORM projection (`QuerySet.aproject`, `apaginate_as`, generated CRUD).

### ✨ New Features

#### 🌍 Multi-locale email templates and layouts
> `python/hinoki/mail.py`, `python/hinoki/mailcli.py`, `tests/mailtemplatemoduletest.py`, `tests/mailclitest.py`, `docs/email-templates.md`, `docs/adr/0007-email-templates.md`, `docs/reference/email.md`

- Added dual-mode TOML parsing (`default_locale` + `[locales.<tag>]`, up to `MAX_LOCALES = 32`) for `Template.file`, `Template.from_toml`, `Layout.file`, and `Layout.from_toml`, verifying every locale variant against the shared `Schema` (reporting `name[locale]` on failure).
- Added `locale=` to `Template.render`, `Template.message`, `TemplateBase.load`, `TemplateBase.compiled`, `Layout.load`, and `Mailer.loaded_template`, with exact normalized tag, language-prefix, and `default_locale` fallback resolution.
- Added `--locale` to `hinoki mail preview`.

#### 🧯 `error_formatter` for error responses

- Added `error_formatter`, which shapes framework and application error responses on ASGI, Kiso and the early answers rendered by the Rust core (404, 405 and other transport errors); `ErrorEvent` carries the method, path, route template and query (`python/hinoki/errors.py`, `docs/errors.md`).

#### 🔌 Dedicated MCP prompt and `--mcp` / `--no-mcp` flag in `hinoki new`
> `python/hinoki/cli/new.py`, `python/hinoki/scaffold.py`, `tests/scaffoldtest.py`, `docs/new-project.md`, `docs/quick-start.md`, `docs/cli.md`, `docs/dev-mcp.md`, `docs/ai-workflow.md`

Separated `.mcp.json` (development MCP server configuration) from `--agent-files` (`AGENTS.md`, `CLAUDE.md`) in `hinoki new`:

- Added `--mcp` / `--no-mcp` (default: enabled) and a dedicated interactive prompt (`Development MCP config (.mcp.json)?`).
- `--agent-files` / `--no-agent-files` now controls only `AGENTS.md` and `CLAUDE.md`; passing `--no-mcp` omits `.mcp.json` and adapts `AGENTS.md` so it does not reference a missing MCP config.
- Preserves `--no-input` defaults (both agent instructions and `.mcp.json` remain generated by default).

#### 🔐 Key rotation for admin and session CSRF secrets, multi-worker `LoginWindow` warning, `RouteGroup.websocket`, and MySQL `TIME` parity
> `python/hinoki/fields.py`, `python/hinoki/settings.py`, `python/hinoki/admin/`, `python/hinoki/sessions.py`, `python/hinoki/serve.py`, `python/hinoki/routing.py`, `python/hinoki/app.py`, `crates/orm/src/mysql.rs`, `docs/`, `tests/`

- **Key rotation**: `AdminSettings.secret`, `Admin(secret=...)`, `Csrf`, and `SessionSettings.csrf_secret` now accept either a single `Secret` or a non-empty `tuple[Secret, ...]` key ring (active key first, retired keys following for verification; `Csrf.issue()` re-mints cookies signed by retired keys onto the active key).
- **Multi-worker `LoginWindow` warning**: `hinoki serve` now logs a startup warning when `workers > 1` and an included `Admin` uses the default in-memory `LoginWindow` limiter.
- **`RouteGroup.websocket(...)`**: `RouteGroup` now supports declaring WebSocket endpoints inheriting the group `prefix`, `access`, and enclosing `Mount` prefixes.
- **MySQL `TIME` decoding**: `crates/orm/src/mysql.rs` now decodes native MySQL `TIME` columns (`HH:MM:SS` / `HH:MM:SS.ffffff`) into canonical ISO text values and rejects negative or `>= 24h` durations with a type error.

#### ✉️ Email template comments, single-level layouts, inline CID images, `send` / `asend`, and manifest auto-import
> `crates/mail/`, `crates/bindings/src/mail*.rs`, `python/hinoki/mail.py`, `python/hinoki/project.py`, `python/hinoki/app.py`, `docs/email.md`, `docs/email-templates.md`, `docs/adr/0007-email-templates.md`, `docs/adr/0008-outbound-email.md`

- **Email templates** (`hinoki.mail`): added `{# ... #}` comments (with standalone-line removal) and single-level `mail.Layout` (`Layout`, `Layout.file`, `Layout.from_toml`, `{% content %}`) passed via `layout=` on `Template`, `Template.file`, and `Template.from_toml`, validated together through the Rust HTML XSS context classifier and shared size/node budgets.
- **Inline images (CID)**: added `mail.InlineImage(content_id, data, content_type, filename=None)` and `inline_images` on `Message` and `Template.message`, emitting RFC 2387 `multipart/related; type="text/html"` with `Content-ID` and `Content-Disposition: inline`, sharing `max_attachments` and `max_message_bytes`.
- **Sync/async email sending**: aligned `hinoki.mail` with Hinoki's ORM convention — `mail.send(...)` / `Mailer.send(...)` are synchronous (delegating to `hinoki.blocking.run_sync` and refusing the event loop), and `mail.asend(...)` / `Mailer.asend(...)` are asynchronous.
- **Manifest auto-import (`hinoki.toml`)**: added `[project] email_templates` / `commands` and per-app `[[apps]] email_templates` / `commands`, with `manifest_email_templates()` and `manifest_commands()` automatically loaded by `Hinoki()` when omitted.

#### 📦 Align `hinoki.admin` packaging with `hinoki-api` wheel
> `python/hinoki/admin/__init__.py`, `CLAUDE.md`, `docs/admin.md`, `examples/blog/hinoki.toml`, `tests/adminpackagingtest.py`

Clarified that `hinoki.admin` (including its UI assets and user migrations) ships in the base `hinoki-api` package with explicit mounting (`Mount("/admin", site)`) and explicit migrations rather than as a separate optional extra.

#### 🧩 Optional persistence and `--no-models` apps in `hinoki.toml`
> `python/hinoki/project.py`, `python/hinoki/cli/project.py`, `python/hinoki/cli/migrations.py`, `python/hinoki/__main__.py`

Apps registered in `hinoki.toml` may now omit both `models` and `migrations` to represent API-only apps (`hinoki app create <name> --no-models` or `hinoki app add <name>` without `--models`). Declaring only one of `models` or `migrations` is rejected with `ProjectError`. `ProjectManifest.persistent_apps()` computes topological order over the full app dependency graph before filtering to persistent apps, and `hinoki migrations plan/status/apply/sql` skip API-only apps unless explicitly targeted with `--app`.

#### 📄 Limit/offset pagination

- Added `LimitOffsetPagination`, `QuerySet.apaginate_offset`, `cap_page_size` and `cap_limit` to clamp sizes instead of rejecting them, and response envelopes whose return annotation drives validation, serialization and OpenAPI; generated `crud` lists use the offset strategy (`python/hinoki/pagination.py`, `docs/pagination.md`).

#### ✂️ Uniform `crud(..., omit=...)` and removal of `replaces=`
> `python/hinoki/resources.py`, `python/hinoki/runtime/crudplan.py`, `python/hinoki/routing.py`, `python/hinoki/api.py`, `python/hinoki/app.py`, `docs/crud.md`, `docs/class-endpoints.md`, `docs/endpoints.md`

`crud(..., omit=...)` now uniformly accepts any subset of the five generated CRUD actions (`"list"`, `"retrieve"`, `"create"`, `"update"`, `"delete"`, or `Crud.*` members), skipping omitted write actions from write/schema/link checks while keeping remaining eligible actions on the native lane. The legacy `replaces=` option on `@http.*` decorators, `Route`, `RouteGroup`, `API`, and `Hinoki` has been removed in favor of explicit `omit=` and standard `@http.*` methods.

#### 🛡️ Reusable `RowScope` and `crud(..., scope=...)` with Rust native-lane parity
> `python/hinoki/auth.py`, `python/hinoki/crypto.py`, `python/hinoki/resources.py`, `python/hinoki/runtime/crudplan.py`, `crates/bindings/src/jwt.rs`, `crates/bindings/src/crudplan.rs`, `crates/bindings/src/nativecrud.rs`, `crates/bindings/src/nativelinks.rs`, `crates/bindings/src/kiso.rs`, `docs/crud.md`, `docs/kiso.md`

`RowScope` (`hinoki.RowScope`) declares a reusable mandatory row boundary across generated CRUD, handwritten actions and many-to-many `links=`: `RowScope.by(model, column, key)` reads from `Caller.user`, `RowScope.by_claim(model, column, claim)` reads a verified claim from the new immutable `Caller.claims` mapping (`ClaimsJWTAuth` populates it automatically), and `RowScope.by_caller(model, column)` binds `Caller.id`. Passing `scope=` to `crud(...)` requires an `Access` policy on every active generated action, assigns the scope column server-side on `create`, forbids it in input schemas/`assign`/`owner`, rejects missing, empty or type-incompatible scope values with `403` before any query, validates the model returned by `get_queryset`/`filter_queryset`/`written_queryset`, and unconditionally re-applies the mandatory boundary after hooks and during post-write reloads. Declarative `RowScope.by_caller` and `RowScope.by_claim` (on both resource `scope=` and `links=`) compile into `CrudPlan` SQL templates and run on Kiso's native lane with `ClaimsJWTAuth`. See [mandatory row scope](docs/crud.md#mandatory-row-scope).

#### ⚡ Concurrent pagination and guarded Rust row-to-JSON projection
> `crates/orm/src/database.rs`, `crates/bindings/src/db.rs`, `crates/bindings/src/rows.rs`, `crates/bindings/src/request/json.rs`, `python/hinoki/orm/projection.py`, `python/hinoki/orm/queryset.py`, `docs/pagination.md`, `docs/queries.md`

`QuerySet.apaginate(..., concurrent=True)` runs the page rows query and the `COUNT(*)` query concurrently on connection pools with at least two connections outside transactions, falling back to sequential execution inside transactions and on SQLite. `QuerySet.aproject` / `project` and `QuerySet.apaginate_as` / `paginate_as` project rows directly to UTF-8 JSON bytes in Rust off-GIL with lazy Python materialization on element/item access, preserving exact JSON parity and `validate_response=True` checks.

#### 🤖 `hinoki llms` and an opt-in `llms_url`
> `python/hinoki/ai/llms.py`, `python/hinoki/cli/llms.py`, `python/hinoki/app.py`, `python/hinoki/settings.py`, `python/hinoki/docsui/__init__.py`, `python/hinoki/runtime/pipeline.py`, `docs/openapi.md`, `docs/inspect.md`

`hinoki llms [TARGET] [--output FILE | --check FILE]` renders the application's OpenAPI document as an [llms.txt](https://llmstxt.org/) Markdown text for a coding agent: operations grouped by first tag with summary, deprecation, security scheme names and request and response components, `QUERY` included in both OpenAPI versions. Like `hinoki openapi` it opens no database, and `--check` exits `1` on drift. `Hinoki(llms_url="/llms.txt")` or the `docs.llms_url` setting serves the same text as `text/markdown`, off by default and without needing `openapi_url`; it answers `HEAD` like the OpenAPI document and leaves out what the document leaves out. See [describe the API for agents](docs/openapi.md#llms).

#### 🧭 `AGENTS.md` points at Hinoki's docs for agents
> `python/hinoki/scaffold.py`, `docs/ai-workflow.md`

The `AGENTS.md` that `hinoki new` writes names `https://hinoki.caspel.dev/llms.txt`, `llms-full.txt` and the per-page Markdown, and tells the agent to prefer them and the development MCP over guessing from other frameworks.

#### 🧰 Detail schemas, `item_name`, `operation_ids` and filter parameter names

- `crud(...)` takes `detail=`, `item_name=` and `operation_ids=`, and `FilterSet` gains `extra="ignore"` and `FilterParam` to rename a field's query parameters (`python/hinoki/resources.py`, `docs/crud.md`).

#### 🔌 WebSockets on `API` classes and typed decorators
> `python/hinoki/websocket.py`, `python/hinoki/api.py`, `python/hinoki/app.py`, `python/hinoki/runtime/asgi.py`, `docs/websockets.md`

`@http.websocket` works on `API` class methods under the class prefix, keeps the handler signature for type checkers and reads annotations at include time, so forward references resolve. Under ASGI a refusal waits for `websocket.connect`. Non-finite `float` parameters are refused.

#### 📎 `Form[Schema]` next to uploaded files
> `python/hinoki/runtime/binding.py`, `python/hinoki/runtime/requests.py`, `python/hinoki/openapi.py`, `docs/endpoints.md`

A `Form[Schema]` parameter binds the text parts of a multipart body next to `UploadedFile` parameters, and OpenAPI documents the body as one object with the schema's fields and the files.

#### 🔑 Password hash upgrade on admin sign-in

- After a successful sign-in `AdminAccounts` calls the hasher's `needs_rehash` (when it has one) and stores a fresh hash (`python/hinoki/admin/`, `docs/admin.md`).

#### 🧩 Model lifecycle utilities
> `crates/bindings/src/crypto.rs`, `python/hinoki/utils.py`, `python/hinoki/orm/model.py`, `python/hinoki/orm/mixins.py`, `python/hinoki/orm/options.py`, `python/hinoki/orm/queryset.py`, `python/hinoki/admin/`, `docs/models.md`, `docs/queries.md`

Models can compose `UUIDModel`, `TimestampedModel` and `SoftDeleteModel`, declare configurable UUID primary keys with `uuid_pk()` (UUIDv4 by default, Rust-generated RFC 9562 `version=7` / `uuid7()`, or any custom `default_factory`), declare Rust CSPRNG URL-safe token columns with `urlsafe_token()`, mark a nullable datetime with `@db.soft_delete()`, and stack `@db.track_status()` decorators to record status changes. Soft-deleted rows leave default model and reverse-relation queries; `with_deleted()` and `only_deleted()` provide explicit scopes, while restore and hard-delete APIs make physical deletion opt-in in the admin. Instance snapshots expose `previous()` and `changed_fields`. Ordinary unique constraints still include deleted rows; `ON DELETE` actions run only for hard deletes. Bulk `QuerySet.aupdate()` timestamps any included tracked field because it does not preload old values. See [model lifecycle utilities](docs/models.md#lifecycle-utilities), [queries](docs/queries.md) and [admin customization](docs/admin-customize.md#soft-deleted-models).

#### 🧩 Typed handler resources, storage, sessions and cache
> `python/hinoki/modules.py`, `python/hinoki/runtime/binding.py`, `python/hinoki/storage.py`, `python/hinoki/sessions.py`, `python/hinoki/cache.py`, `docs/modules.md`, `docs/storage.md`, `docs/sessions.md`, `docs/cache.md`

Handlers can declare concrete `Resource` parameters provided by application `Module`s; a missing provider is reported during startup. File storage offers bounded in-memory and local-disk backends, sessions offer memory and database stores with `SessionAuth`, and cache offers worker-local memory and shared-database backends. Each feature documents its resource ownership, cross-worker behavior, limits and errors; in-memory state remains local to its owning worker. See [modules](docs/modules.md), [file storage](docs/storage.md), [sessions](docs/sessions.md) and [cache](docs/cache.md).

#### 🧭 Typed `Caller` hooks and `from_user` in `@crud`
> `python/hinoki/resources.py`, `python/hinoki/runtime/crudplan.py`, `python/hinoki/__init__.py`, `examples/tracker/tracker/apps/tasks/api.py`, `examples/blog/blog/apps/blog/api.py`, `docs/crud.md`

`@crud` hooks (`get_queryset`, `filter_queryset`, `written_queryset`, `store`, `change`, `remove`) now accept a non-optional `Caller[User]` annotation when every generated action calling that hook is protected by an `Access` policy; declaring a non-optional `Caller` on a hook reachable by a public action, or mismatching `Caller[User]` against a parameterized `BaseAuth[User]`, fails at registration time with `RegistrationError`. `from_user("attr")` (also exported as `hinoki.from_user`) provides a declarative attribute extractor for `crud(..., assign=...)` as an alternative to `operator.attrgetter` while preserving full compatibility with arbitrary callables and the conservative Python-lane fallback. See [CRUD](docs/crud.md).

#### 🚦 Shared rate limit
> `python/hinoki/ratelimit.py`, `python/hinoki/ratelimit_store`, `python/hinoki/admin/users/limits.py`, `python/hinoki/runtime/pipeline.py`, `python/hinoki/runtime/kiso.py`, `python/hinoki/openapi.py`, `crates/ratelimit`, `crates/bindings/src/ratelimit.rs`, `crates/kiso/src/metrics.rs`, `crates/orm`

`hinoki.RateLimit(limit, window)` limits a route with counters in a database table shared by every worker and host (or in memory with `MemoryLimits`, for development). It is counted in the Rust core by a cell rate algorithm, in one statement per request, on async and sync handlers, and a route stays on Kiso's native handler lane. Options: `key` (`"client"`, `"caller"` or a function), `scope`, `tenant`, `cost`, `unknown_factor`, `on_error` (`"closed"` answers `503`, `"open"` admits), `headers=True` for `RateLimit-*` response headers (listed in OpenAPI), and `clock`. Keys are hashed before they reach SQL. The default scope is the method and the route template. The table `hinoki_rate_limits` (indexed on `state`) belongs to the optional `ratelimit` app (`hinoki app add ratelimit --models hinoki.ratelimit_store.models --migrations hinoki.ratelimit_store.migrations`); nothing creates it implicitly. `hinoki_rate_limit_decisions_total{decision}` counts decisions in the metrics. `Database::execute_scalar` (Rust ORM crate) runs a statement and returns its one value. Arguments are validated at construction (`timeout` 0.001 to 5 seconds, no bool, the integer maxima of the core). `MemoryLimits` keeps its buckets on the instance, so routes sharing it share counters. A worker's metrics replace an earlier worker's in the same process, and the limiters let go of the worker's database at shutdown.

Migration note: `DatabaseLoginWindow` of the admin now uses the same algorithm and a new table `hinoki_admin_rate_limits` (admin migration `0003-rate-limits`, apply it before using the policy). It no longer reads `hinoki_admin_login_windows`, which stays in place unused. `AdminAccounts` still defaults to the per-worker `LoginWindow`.

#### 📨 Email templates
> `python/hinoki/mail.py`, `python/hinoki/mailcli.py`, `python/hinoki/app.py`, `python/hinoki/rules.py`, `crates/mail/src/template`, `crates/bindings/src/mailtemplate.rs`, `crates/kiso/src/metrics.rs`, `examples/mailroom`

`mail.Template` renders a subject, an HTML body and an optional text body from a small fixed language (`{{ path }}`, `{% if %}`, `{% for %}`; no expressions, filters, includes or inheritance). Templates come from a TOML file (`Template.file`), TOML text (`Template.from_toml`) or strings, with a context `Schema` or a plain `dict`, and are listed in `Hinoki(email_templates=[...])` or `EmailModule(templates=[...])`. Parsing, checking, rendering, HTML escaping (inserted values only), the refusal of control characters in a subject value and the plain text derived from the HTML are Rust, with fixed limits. A template with a `Schema` is read and checked when a worker starts: an unknown variable, an unused field, a `Secret` field or a wrong shape stops the start. `template.message(context, to=...)` returns a `Message` for `mail.send`. Failures are `TemplateError` (kind `template`, with a `reason`, part, line, column and variable, never a value), counted as outcome `template` in `hinoki_email_messages_total` when a mailer is current. `hinoki mail check` and `hinoki mail preview NAME [--context FILE] [--part ...]` check and render templates without sending, and the opt-in rule `HNK-MAIL-001` (`hinoki.rules.EmailTemplatesMatch`) checks them in `hinoki check --allow-effects`. See [Email templates](docs/email-templates.md) and the `examples/mailroom` project.

#### ✉️ Send email
> `python/hinoki/mail.py`, `python/hinoki/settings.py`, `python/hinoki/app.py`, `python/hinoki/runtime/kiso.py`, `crates/mail`, `crates/bindings/src/mail.rs`, `crates/kiso/src/metrics.rs`

An `email: settings.EmailSettings` field installs `EmailModule`, which opens one `hinoki.mail.Mailer` per worker and closes it at shutdown. `await mail.send(mail.Message(to=("ada@example.com",), subject=..., text=..., html=...))` delivers over SMTP (STARTTLS, implicit TLS or, on the loopback or with `allow_insecure`, none; `PLAIN` and `LOGIN` authentication; a bounded pool; timeouts; retries of transient failures), or prints (`console`) or keeps (`memory`, `mailer.outbox`) the message. Rendering, header and address validation (a line break or other control character is refused; text that looks like an encoded word is encoded), limits, the SMTP conversation, TLS verification (it cannot be turned off) and the pool are Rust; the message and the result cross the binding as Python objects. Failures are `EmailError` with a `kind`, reply code, `attempts` and `possibly_sent`, and their text never holds an address, subject, body, password or server reply. Send after a commit with `current_database().after_commit(...)`; from a sync handler use `run_sync(mail.send(...))`. With `metrics.listen` on Kiso the families `hinoki_email_messages_total`, `hinoki_email_send_duration_seconds` and `hinoki_email_retries_total` are exported. There is no queue and no guaranteed delivery, no SMTPUTF8, XOAUTH2 or DKIM, and the admin sends no email. See [Send email](docs/email.md).

#### 🔗 Many-to-many relations
> `python/hinoki/orm/links.py`, `python/hinoki/resources.py`, `python/hinoki/schema/__init__.py`, `crates/orm/src/links.rs`, `crates/bindings/src/links.rs`

`tags: ClassVar[ManyToMany[Tag]] = many_to_many(Tag)` generates and migrates a bridge table and gives the owner `aadd`, `aremove`, `aset`, `alist`, `acount` and `aexists` (bounded by `max_items`, native SQL, owner row locked, `within=` scopes), `tags__name` filters and `prefetch_related("tags")`. Generated CRUD reads and writes the relation as a `<field>_ids` set (`tags_ids`; `ids_name=` renames it); `links=` (or `all_rows(Tag)`) is mandatory and scopes the targets, an out-of-scope id answers like a missing one (`422`), and a write replaces the set inside one transaction. See [many-to-many](docs/relations.md#many-to-many) and [many-to-many fields](docs/crud.md#many-to-many-fields). The admin edits the relation as a limited multi-select that respects the target admin's scope and the user's permissions ([admin](docs/admin-customize.md#many-to-many-fields)), and the development MCP's `inspect_project` describes it. Routes whose schemas carry an ids field run on the native generated-CRUD lane when `links=` entries are `all_rows(Target)` or `own_rows(Target, column)` (new: targets whose text `column` equals the caller's id, applied in the ids read and inside the write's locked transaction), reading the ids with one extra query per page and writing the bridge in the row's transaction; a custom scope callable, a hook or a `Linked`/`Unlinked` handler keeps the route on the Python lane, and the answers are the same. The reverse side of a relation applies the declaring side's `max_items`, both ends lock the declaring rows first (scoped by `within=`) and then the owner row, a refused write undoes itself in a savepoint even when the caller catches the error, links stored beyond `max_items` read as a server fault (`StoredLinksOverLimit`, `500`), and the owner row is locked and re-checked against its scope before the bridge is written (a row deleted meanwhile answers `404`, one taken out of scope `403`). `within=` is keyword-only on every `LinkSet` method; a many-to-many annotated without `ClassVar` is a registration error; `state_of`/`plan` include the generated bridges of the owners they are given; `prefetch_related` refuses unknown relation names; `Schema.from_model` reads prefetched ids into set fields.

#### 🔎 Filter, order and search generated lists
> `python/hinoki/filters.py`, `python/hinoki/resources.py`, `python/hinoki/runtime/binding.py`, `python/hinoki/runtime/rowplan.py`, `python/hinoki/orm/keyset.py`, `python/hinoki/pagination.py`, `python/hinoki/openapi.py`, `crates/bindings/src/filters.rs`

`crud(Invoice, path="/invoices", read=InvoiceOut, filters=InvoiceFilters)` makes the list accept the query parameters of a `hinoki.filters.FilterSet`: `Eq[T]` (`?paid=false`), `In[T]` (`?status=open,overdue`), `Range[T]` (`?issued.from=...&issued.to=...`), `?name.null=true` for nullable fields, `Search("reference", "customer_name")` (`?search=acme`) and an `ordering` allow-list (`?ordering=-issued`). Names, operators, types and values are checked in Rust; anything outside the declaration is a `422` with structured problems (`type`, `choice`, `unknown`, `operator`, `duplicate`, `too_long`, `too_many`) that never echo the client's value, and no client text becomes an SQL identifier. The filters are combined with AND on top of `get_queryset` and can only narrow it; the optional `filter_queryset(query, params, principal)` hook of the class form runs next, then the client's ordering (with the primary key as the last key) and pagination. A `CursorPagination` cursor is now bound to the client's filters and ordering (a different set answers `422 invalid`; unfiltered cursors stay valid). The list documents typed parameters in OpenAPI 3.1 and 3.2, with an `enum` for `ordering`. On Kiso, an offset-paginated filtered list without custom `get_queryset`/`filter_queryset` hooks runs on the native generated-CRUD list lane; cursor pagination and custom hooks stay on the Python lane. The wire path of a plain list now orders by the primary key only when the query has no order, as before; a client `ordering` always ends with it. A `Range[Decimal]` filter or an `ordering` entry naming a `Decimal` column is a named `422 unsupported` on SQLite (it stores a `Decimal` as text, which only compares by equality); a `FilterSet` field whose produced name collides with the pagination parameters (`page`/`page_size` or `cursor`/`limit`) is refused when the routes are declared, for `crud(...)` and for a manual action alike. See [filter, order and search the list](docs/crud.md#filter-order-and-search-the-list).

#### 📘 OpenAPI 3.2 and `query` as a first-class method
> `python/hinoki/openapi.py`, `python/hinoki/app.py`, `python/hinoki/settings.py`, `python/hinoki/ai/openapidiff.py`, `python/hinoki/ai/mcp.py`, `python/hinoki/ai/mcpapp.py`, `python/hinoki/docsui/`

The generated document is now OpenAPI `3.2.0`, and an `@http.query` action is written as the path item's `query` operation instead of the `x-query` extension. `Hinoki(openapi_version="3.1")` or `docs.openapi_version = "3.1"` keeps a `3.1.0` document with `x-query`; nothing else in the document differs. `hinoki openapi --breaking-against` treats `x-query` and `query` as the same operation, so a 3.1 baseline compares with a 3.2 document. The bundled viewers are now Swagger UI 5.35.1 and ReDoc 3.2.0, since the previous 5.17.14 and 2.1.5 refused a 3.2 document; ReDoc 3 is served as a JavaScript module. Some third-party tools read only 3.1 (`@apidevtools/swagger-parser` 13.1.0 rejects every 3.2 document), so set `openapi_version` to `3.1` for them. See [the document version](docs/openapi.md#the-document-version).

#### 📣 Typed events
> `python/hinoki/events.py`, `python/hinoki/cli/events.py`, `python/hinoki/project.py`, `python/hinoki/cli/project.py`, `python/hinoki/settings.py`, `python/hinoki/runtime/pipeline.py`, `python/hinoki/runtime/requests.py`, `python/hinoki/runtime/lifespan.py`, `python/hinoki/runtime/kiso.py`, `crates/kiso/src/metrics.rs`, `crates/bindings/src/metrics.rs`, `crates/bindings/src/kiso.rs`

`events.Handlers` registers handlers by event class: `@handlers.in_transaction(E)` (async, runs in the writer's transaction and can roll it back) and `@handlers.after_commit(E)` (runs after the outermost commit, failures are logged and never propagated). Applications list their collections in `Hinoki(events=[...])` or declare `events = "module:attribute"` per app in `hinoki.toml` (`manifest_events()`, `hinoki app add --events`; the module is yours to write, `hinoki app create` generates none). Order is deterministic; each handler has a timeout, and handlers per event and nested depth are bounded (`events` settings). `Created[M]`, `Updated[M]` and `Deleted[M]` are emitted by the model write paths (`acreate`, `asave`, the bulk methods, `adelete` and generated CRUD) only when a handler or `capture()` listens; an `in_transaction` handler makes the write transactional so it can roll it back, bulk and filter UPDATEs (`QuerySet.aupdate`) emit nothing, and a model with a handler for one of them leaves the native lane for the matching generated create, update or delete (reason `model_event_handlers`). Nothing registers by import and delivery stays inside one worker: no queue, no retry. `AuthRejected` (`missing`, `invalid` or `forbidden`, route template and method) and `RateLimited` (policy class name, route template, `retry_after`) are emitted when an access policy or a rate-limit policy refuses a request, from the one place each decision is made; they take `after_commit` handlers only (`in_transaction` is refused at registration), carry no credential, caller, address or raw path, cannot change the response, are bounded by `events.handler_timeout`, and cost nothing without a handler. While a handler listens for `AuthRejected`, Kiso leaves native authentication of those routes to Python (reason `auth_event_handlers` for generated CRUD). `hinoki events` lists the registered handlers, the limits and the apps' `events` targets. Worker lifecycle events are not included (use `on_startup` and `on_shutdown`). With `metrics.listen` on Kiso, every handler run is counted in `hinoki_events_total{event,phase,outcome}` and timed in `hinoki_event_handler_duration_seconds{event,phase}`; the series are fixed at startup from the registered handlers, so no label comes from a payload, and a bus without metrics pays one `None` check per run. See [Events](docs/events.md#authentication-and-rate-limit-events) and [Metrics](docs/metrics.md#event-handlers).

#### 🧱 Project-wide middleware and rules in `hinoki.toml`
> `python/hinoki/app.py`, `python/hinoki/project.py`, `python/hinoki/cli/project.py`, `python/hinoki/scaffold.py`

The `[project]` table takes two ordered lists of `module:attribute` entries, edited by hand (there is no command): `middleware = [...]` (each entry one `Middleware` or a list or tuple of them; the first listed runs outermost, with no dependency ordering) and `rules = [...]` (each entry a `RuleSet`; they are merged in listed order, and the same rule, with the same id and summary, listed by two entries is a `ProjectError` naming both). `manifest_middleware()` and the new `manifest_rules()` are the explicit forms, next to `manifest_events()`. `Hinoki()` loads routes, events, middleware and rules on its own for each of `include=`, `events=`, `middleware=` and `rules=` you leave out (an explicit value, even `()` or an empty `RuleSet()`, wins), and `hinoki check` and `hinoki mcp` use the app's rules when `--rules` is not given. Events stay per app. `hinoki new` writes `rules = ["<package>.rules:project_rules"]` and its `main.py` no longer passes `rules=`. A list that is not `module:attribute` strings, or a target that does not import or has the wrong type, is a `ProjectError`. The per-app `middleware` key, `hinoki app add --middleware` and the `middleware` field of `hinoki app list` are removed. See [Middleware](docs/middleware.md#declaring-middleware-in-hinokitoml) and [Rules](docs/rules.md#which-rules-run).

#### 🔌 WebSockets
> `crates/kiso/src/ws.rs`, `crates/kiso/src/wsrun.rs`, `crates/bindings/src/websocket.rs`, `crates/bindings/src/server/mod.rs`, `python/hinoki/websocket.py`, `python/hinoki/runtime/websockets.py`, `python/hinoki/runtime/asgisocket.py`, `python/hinoki/openapi.py`, `python/hinoki/settings.py`

`@http.websocket("/path/{param}")` declares a WebSocket action with `access=`, `message=` and `reply=` (`Schema` classes), `subprotocols=`, `origins=`, `max_message_bytes=` and `idle_timeout=`; the handler is an `async def` that takes an `http.WebSocket` and reads and sends text, binary or typed JSON messages. On Kiso the handshake, framing, masking, UTF-8 checks, ping and pong, the close handshake, message size limits, bounded queues and timers run in Rust; a refused handshake (`426`, `400`, `401`, `403`, an Origin that is not allowed, `503` over the connection limit) is an ordinary HTTP answer before the upgrade, and a server stop or reload closes open connections with `1001`. Granian serves the same actions through the ASGI `websocket` scope. New `execution` settings `max_websockets`, `ws_max_message_bytes`, `ws_queue`, `ws_ping_interval`, `ws_pong_timeout` and `ws_close_timeout`. The OpenAPI document describes the actions under `x-hinoki-websockets`. WebSocket over HTTP/2 and `permessage-deflate` are not provided. See [WebSockets](docs/websockets.md).

#### 🌿 A branch banner for the CLI
> `python/hinoki/terminal.py`, `python/hinoki/runtime/banner.py`, `python/hinoki/cli/new.py`, `python/hinoki/cli/shellui.py`

The banner of `hinoki new`, `hinoki app create`, the shell and Kiso at start is now a branch (`╭─`, `│`, `╰─`) titled `Hinoki` or `Kiso`, with the tagline and the version, then aligned key and value rows: Kiso's mode, workers, scheme, access log and native lane; the Python version, documentation and source for `hinoki new`; the application, settings, models and Python version for the shell. Without colour the output is the same plain line. See [`hinoki new`](docs/new-project.md#how-it-looks-in-a-terminal) and [Kiso](docs/kiso.md).

#### 🧭 Cursor (keyset) pagination
> `crates/orm/src/query.rs`, `crates/bindings/src/cursor.rs`, `crates/bindings/src/rows.rs`, `crates/bindings/src/db.rs`, `python/hinoki/pagination.py`, `python/hinoki/orm/keyset.py`, `python/hinoki/resources.py`, `python/hinoki/settings.py`

`pagination=CursorPagination()` pages generated lists and handwritten routes by position: the response carries signed, tamper-proof but readable (not encrypted) `next` and `previous` cursors that clients should treat as opaque, runs no `COUNT`, and costs the same at any depth when the sort columns are indexed. The keyset `WHERE`, the signature and, for generated lists, the JSON page are built in Rust. The cursor holds only a position, so `get_queryset`, ownership and tenant policies apply to every page; a tampered, foreign or expired cursor answers `422`. A secret of at least 32 bytes is required (`CursorPagination(secret=...)` or `pagination.cursor_secret`); `cursor_ttl_seconds` is optional. See [cursor pagination](docs/pagination.md#cursor-keyset-pagination).

#### 📣 Deprecated actions tell their callers
> `python/hinoki/runtime/deprecation.py`, `python/hinoki/runtime/binding.py`, `python/hinoki/runtime/pipeline.py`, `python/hinoki/runtime/servercore.py`, `python/hinoki/runtime/crudplan.py`, `python/hinoki/routing.py`, `python/hinoki/cli/routes.py`

`deprecated=True` or `deprecated=date(2026, 11, 22)` on an action (or on `crud(...)`) now also adds a `Deprecation` header to its responses and logs a warning on the `hinoki.deprecated` logger when it is called, at most once a minute per action. The action leaves the native lane (`lane_reason` `deprecated`).

```python
@http.get("/v1/tasks", deprecated=date(2026, 11, 22))
async def list_tasks_v1() -> list[str]: ...
```

#### 🏷️ Per-action OpenAPI controls
> `python/hinoki/routing.py`, `python/hinoki/openapi.py`, `python/hinoki/resources.py`, `python/hinoki/app.py`, `python/hinoki/ai/mcpapp.py`

`@http.get(..., include_in_schema=False)` leaves an action out of the OpenAPI document without changing how it is served or protected; `tags`, `deprecated` and `operation_id` describe it. `RouteGroup(...)` and `crud(...)` take the same controls, and a duplicate `operation_id` stops registration. MCP refuses an action that is left out.

```python
@http.get("/ops/reindex", access=admin_only, include_in_schema=False)
async def reindex() -> dict[str, str]: ...
```

#### 🔄 Reload on SIGHUP in Kiso
> `python/hinoki/runtime/supervisor.py`, `python/hinoki/runtime/kiso.py`, `python/hinoki/runtime/wsgiworker.py`, `python/hinoki/runtime/listener.py`, `python/hinoki/serve.py`, `python/hinoki/settings.py`

`kill -HUP` on the supervisor of `hinoki serve` replaces the workers one at a time on the same listening socket: a new worker imports the code and reads the settings again, reports once its lifespan has started and it serves, and only then is the old one stopped gracefully. A new worker that does not start keeps the old ones running and the reload stops with an error. New setting `server.sighup` (`"reload"`, the default, or `"stop"` for the earlier behavior; Kiso only). `hinoki serve` now runs a supervisor even with one worker unless `sighup` is `"stop"`; on Windows, which has no `SIGHUP`, nothing changes. A worker that is stopping now answers requests already sent to it instead of refusing them with `503`, and a replacement worker's metrics use the next free `worker` number. See [reload on `SIGHUP`](docs/kiso.md#reload-on-sighup).

#### ⚡ One-pass JSON bodies for plain schemas
> `crates/bindings/src/schema/typeddecode/mod.rs`, `crates/bindings/src/schema/mod.rs`, `python/hinoki/schema/__init__.py`, `python/hinoki/runtime/pipeline.py`

On Kiso, the JSON body of a `Schema` parameter without `pattern`, `normalize`, `one_of`, collections, `@before_validate` or checks is read by Rust straight into the instance's fields, without the intermediate dict and list tree. Any invalid or unusual body falls back to the ordinary decode and validation on the same bytes, so errors do not change. `Schema.validate_json(raw)` returns the instance, or `None` when the ordinary path must run. See [one-pass JSON body](docs/schema-validation.md#one-pass-json-body).

Schema fields now live in `__slots__`: they are no longer in `vars(instance)`, and a class that combines two bases that declare fields needs `slots=False` on all but one (a `RegistrationError` says so). Classes made with `model=` keep their fields in the instance dict. `Schema` now has a metaclass, so it cannot be combined with an `abc.ABC` or `Protocol` base.

The same plain schemas now construct (`Item(...)`), `validate`, `validate_text`, `replace` and `dump` in Rust, with the same results and errors; anything outside the plan runs the Python code. A `default_factory` whose value is rejected may be called twice. `validate` reads a plain dict straight into the slots, and `copy`, `deepcopy` and pickling of an instance run in Rust. See [native constructor and `validate`](docs/schema-validation.md#native-constructor-and-validate).

#### 📈 Prometheus metrics on Kiso
> `crates/kiso/src/metrics.rs`, `crates/kiso/src/scrape.rs`, `crates/bindings/src/metrics.rs`, `python/hinoki/settings.py`, `python/hinoki/serve.py`, `python/hinoki/runtime/supervisor.py`

Kiso can serve request metrics in the Prometheus text format from a dedicated listener (`metrics.listen`, off by default; Kiso only, and `hinoki serve --server granian` refuses it). Requests by route pattern, method and status class, duration histograms, requests in flight, response bytes and errors are counted in Rust with atomics; with several workers each keeps its series, told apart by a `worker` label. A `listen` address off the loopback needs `metrics.allow` or `metrics.token`. See [export Prometheus metrics](docs/metrics.md).

#### 🌐 Per-route CORS
> `python/hinoki/http/cors.py`, `python/hinoki/routing.py`, `python/hinoki/resources.py`, `python/hinoki/runtime/pipeline.py`, `python/hinoki/runtime/origins.py`, `python/hinoki/runtime/servercore.py`, `crates/bindings/src/server/mod.rs`

`@http.get(..., cors=http.Cors(origins=(...)))` gives one action its own CORS policy, which replaces the application's for that route; `RouteGroup(..., cors=...)` sets a default for its actions and `crud(..., cors=...)` for the generated ones. A preflight is answered for the route named by `Access-Control-Request-Method` and the path (Kiso decides it natively), without running `access`, a transaction or the handler. See [CORS per route](docs/web-security.md#cors-per-route).

#### 🗜️ Response compression on Kiso
> `crates/kiso/src/compress.rs`, `crates/kiso/src/encode.rs`, `crates/bindings/src/compression.rs`, `python/hinoki/settings.py`, `python/hinoki/runtime/kiso.py`, `python/hinoki/serve.py`

Kiso can compress response bodies with brotli or gzip. It is off by default and Kiso only: `hinoki serve --server granian` refuses `compression.enabled`. A new `compression` settings group (`enabled`, `encodings`, `min_size`, `types`, `event_streams`, `files`, `gzip_level`, `brotli_quality` (0 to 9), `max_concurrent`) controls it. Kiso negotiates `accept-encoding`, adds `Vary`, skips small bodies, other content types and answers with `cache-control: no-transform`, flushes a stream whenever its producer pauses, and sends an answer uncompressed when `max_concurrent` compressions are already running. The release wheel grows with the two new Rust crates (flate2 and brotli). See [compress responses](docs/compression.md).

#### 🌊 Streaming responses
> `python/hinoki/http/stream.py`, `python/hinoki/runtime/streaming.py`, `crates/bindings/src/streamlimit.rs`, `crates/bindings/src/filelocate.rs`, `crates/bindings/src/tally.rs`, `crates/bindings/src/disposition.rs`, `python/hinoki/runtime/kiso.py`, `python/hinoki/runtime/asgi.py`, `python/hinoki/testing.py`, `crates/kiso`, `crates/bindings`

An action annotated `-> Stream`, `-> EventStream` or `-> File` is sent while it is produced, on Kiso and on Granian: `Stream` for bytes or text from an async or plain iterable, `EventStream` and `Event` for server-sent events, and `File` for a file that Kiso sends without its bytes entering Python. A slow client slows the producer down, a client that leaves closes the source, and a stream that fails after the head is cut instead of ending as complete. New settings `execution.max_streams` (64), `execution.stream_idle_timeout` and `execution.sse_keepalive` (15 s). `atomic=True`, a generator handler and status `204`/`304` are refused at registration; `WSGIAdapter` refuses an application with a streamed action when it starts, and the application MCP endpoint will not expose one. `ASGIClient.stream()` and `SyncClient.stream()` read the pieces as they are sent, and `client.get()` stops with `BodyTooLarge` on a body that does not end. See [stream a response](docs/streaming.md).

#### 🧭 Create an app at the end of `hinoki new`
> `python/hinoki/cli/new.py`, `python/hinoki/cli/appprompts.py`, `python/hinoki/scaffold.py` (#405, #408, #410)

`hinoki new` creates a project without models. In an interactive terminal it now asks whether to create the first app and reuses the same code as `hinoki app create`; `--app NAME` creates it without asking and `--no-app` skips the question. Project and app names may contain single underscores.

#### 📍 Docs URL when the dev server starts
> `python/hinoki/serve.py`, `python/hinoki/runtime/supervisor.py` (#411)

`hinoki dev` prints the documentation URL next to the server address.

#### 🎨 Admin theme and logo
> `python/hinoki/settings.py`, `python/hinoki/admin/core.py`, `python/hinoki/admin/authviews.py` (#399, #421)

The `admin.theme` setting selects the default admin theme, and the admin logo is configurable.

#### 🖥️ Terminal banner
> `python/hinoki/runtime/banner.py`, `python/hinoki/terminal.py` (#412, #415)

The Hinoki box appears on every colour terminal and shows Kiso's startup in the `hinoki new` box.

---

### 🔧 Improvements

#### 🔒 Explicit `access=` on handwritten actions of protected `@crud` classes (breaking)
> `python/hinoki/routing.py`, `python/hinoki/websocket.py`, `python/hinoki/resources.py`, `examples/blog/blog/apps/blog/api.py`, `docs/crud.md`, `docs/class-endpoints.md`

Handwritten `@http.*` and `@http.websocket` actions on a protected `@crud` class (any resource where at least one generated action has an `Access` policy) must now declare `access=...` explicitly (or `access=None` to make the action public on purpose). Route descriptors distinguish omitted `access` from explicit `access=None`, so omitting `access=` raises `RegistrationError` at class declaration instead of silently exposing a public endpoint.

```python
@crud(Post, path="/posts", read=PostOut, create=PostCreate, access=editor)
class Posts(API):
    @http.get("/", access=None)  # public on purpose
    async def listing(self) -> list[PostOut]: ...
```

#### 📦 Wheel and sdist smoke tests

- The release workflow installs the built wheel in clean Python 3.12, 3.13 and 3.14 environments and builds and installs the source distribution outside the checkout; the smoke script exercises a JSON body round trip. The lockfile moves `curve25519-dalek` to 5.1.0.

#### ⚡ Fewer allocations per native-lane response, and a one-pass response check
> `crates/kiso/src/headers.rs`, `crates/bindings/src/server/core.rs`, `crates/bindings/src/server/routes.rs`, `crates/bindings/src/server/prepared.rs`, `crates/bindings/src/request/pyapi.rs`, `crates/bindings/src/request/json.rs`, `python/hinoki/runtime/pipeline.py`, `python/hinoki/runtime/nativelane.py`

Response heads share the server's policy headers and move the answer's own headers instead of copying them, `header_dict` is filled directly for plain ASCII headers, and a route without a rate limit no longer hands its peer address to the request data. A route that returns `list[dict[str, object]]` with `validate_response=True` on the native lane is checked while Rust encodes it, so the list is walked once; any value the one-pass check cannot vouch for (subclasses, non-`str` keys, objects that could run Python code, encode errors) takes the previous two-step path, so the same `ResponseContractError` or encode error is raised and the bytes are identical. A route whose rows the one-pass check cannot vouch for (for example rows holding datetimes) stops using it after the first such response and keeps the previous behaviour. No API changes. On a loopback run on one machine, `/json-10k` served about 9% more requests per second; the other routes measured within noise. These are relative figures, not benchmark claims.

#### 🔗 One query per many-to-many prefetch chunk
> `python/hinoki/orm/links.py`, `python/hinoki/orm/queryset.py`, `crates/bindings/src/modelrows.rs`, `crates/orm/src/query.rs`, `docs/relations.md`

Many-to-many prefetch reads targets and their bridge in one bounded query per
owner chunk. On PostgreSQL, NULL now sorts before non-NULL values in ascending
order and after them in descending order even when targets fit in one chunk,
matching the order previously used when target reads spanned multiple chunks.

#### 🔐 One `Secret` type (breaking)
> `python/hinoki/fields.py`, `python/hinoki/settings.py`, `python/hinoki/crypto.py`, `python/hinoki/sessions.py`, `crates/bindings/src/pytypes.rs`, `docs/schema-types.md`, `docs/settings.md`

`SecretStr` is removed; `hinoki.Secret` (also `settings.Secret`) is the only secret type, for `Schema` fields, settings, `JWTKey(key=...)` and `SessionSettings(csrf_secret=...)`. Read it with `reveal()`; `repr` gives `Secret('**********')`, `str`, `dump()` and responses `**********`. Settings coerce text into a `Secret | None` field.

```python
from hinoki import Secret
from hinoki.crypto import JWTKey

key = JWTKey("2026-11", "HS256", Secret("from-a-secret-manager-at-least-32-bytes"))
```

#### 🧹 Public exports (breaking)
> `python/hinoki/orm/__init__.py`, `python/hinoki/db.py`, `python/hinoki/http/`, `python/hinoki/reply.py`

`hinoki.orm` no longer exports internals (`IN_CHUNK`, `MARK`, `OPERATORS`, `SEPARATOR`, `SNAPSHOT`, `FieldMeta`, `condition`, `database_var`, `fetch_in`); `hinoki.db` exports `AtomicScope` and `DatabaseModule`, `hinoki` exports `TextParser`, `hinoki.http` exports `set_cookie`, and the response header alias in `hinoki.http.response` is now `ResponseHeaders`.

#### 🧾 Wire forms at any depth (breaking)
> `crates/bindings/src/request/json.rs`, `crates/bindings/src/xml_encode.rs`, `docs/codecs.md`

The JSON and XML encoders write `Decimal`, `date`, `time`, `timedelta`, `bytes`, sets, IP addresses, paths, `Secret` and enum members in their wire form anywhere, including at the top level, instead of raising `TypeError` outside a `Schema`. A `JSONRenderer(default=...)` hook still sees such values first outside a `Schema`, except a `Secret`, which is always masked.

#### ⚡ Lifecycle models on the native CRUD lane
> `crates/bindings/src/crudplan.rs`, `crates/bindings/src/nativecrud.rs`, `crates/bindings/src/rows.rs`, `python/hinoki/runtime/crudplan.py`, `python/hinoki/runtime/rowplan.py`, `python/hinoki/runtime/servercore.py`, `python/hinoki/runtime/requests.py`, `python/hinoki/runtime/pipeline.py`, `python/hinoki/runtime/kiso.py`, `docs/kiso.md`

Generated `crud(...)` routes over `SoftDeleteModel`, `UUIDModel` (`uuid_pk()` with UUIDv4 or `version=7`), `urlsafe_token()` columns and `Decimal` or `date` columns now run on Kiso's native CRUD lane instead of falling back to Python. A soft delete stamps `deleted_at` (and `updated_at`) in Rust, and every native read only sees live rows, with the same SQL as the Python lane. A `Decimal` that Rust cannot render exactly as Python would, such as one Python writes in exponent form, is handed back to Python. `Enum` columns and `CursorPagination` lists still use the Python lane. With debug logging on, startup logs the reason each generated CRUD route stays on the Python lane.

The Python lane also does less work per request:

- row-wire list guards run once per worker start instead of on every request, and soft-delete lists use them;
- a JSON `Schema` body is validated in one Rust pass from the bytes;
- a request Kiso has already routed no longer repeats the host, CORS, redirect, probe and size checks in Python;
- native responses are moved rather than copied;
- the CRUD query string is parsed once.

#### ⚡ Native Kiso lane for filtered `crud(...)` lists
> `crates/bindings/src/filters.rs`, `crates/bindings/src/crudplan.rs`, `crates/bindings/src/nativecrud.rs`, `python/hinoki/runtime/crudplan.py`, `python/hinoki/core.pyi`, `docs/crud.md`, `docs/status.md`

Offset-paginated (`PageNumberPagination`) generated `crud(...)` `list` endpoints with a plain `FilterSet` and no custom `get_queryset`/`filter_queryset` hooks now run on Kiso's native Rust lane: query parsing, filter predicates (`Eq`, `In`, `Range`, `.null`, `Search`), dialect-aware `LIKE` escaping and stable primary-key tie-breaker ordering execute without invoking Python `FilterSet.parse`, while invalid requests (422), `CursorPagination`, custom hooks and SQLite `Decimal` filters fall back transparently to the Python lane. See [CRUD](docs/crud.md#filter-order-and-search-the-list).

#### ✨ A softer cursor glow on the homepage
> `theme/static/js/home.js`, `theme/static/css/home.css`

The hero glow now follows the cursor with a smaller, softer ellipse and a short eased motion that settles when the pointer stops. It stays visible over the IDE panel while keeping its code clear, fades on entry and exit, and remains off for coarse pointers and reduced-motion preferences.

#### 📦 Release build and package name
> `pyproject.toml`, `crates/bindings/src/lib.rs`, `.github/workflows/release-build.yml`, `scripts/smoke_wheel.py`, `python/hinoki/scaffold.py`, `python/hinoki/serve.py`, `docs/release.md`

The PyPI package is now named `hinoki-api` (the module is still `import hinoki`, the command still `hinoki`), because the `hinoki` name belongs to an unrelated project. Generated projects depend on `hinoki-api[server]` and name it under `[tool.uv.sources]`. A new `Release build` workflow builds manylinux x86_64/aarch64 and macOS arm64/x86_64 wheels and the sdist, smoke-tests each wheel and keeps them as artifacts; it publishes nothing. Windows is not supported natively: building the extension there stops with a message that points to WSL2. `docs/release.md` is the release checklist.

#### 🧾 XML responses written in Rust
> `crates/bindings/src/xml_encode.rs`, `python/hinoki/renderers.py`, `python/hinoki/core.pyi`, `docs/codecs.md`

`XMLRenderer` now writes through `core.encode_xml` instead of Python. It takes the same values as `JSONRenderer` and shares its depth limit (200) and its rules for UUIDs, datetimes, `Schema` instances and `dump()` objects. Behavior change: a float exponent is no longer zero-padded (`1e-7`, not `1e-07`). Everything else is byte-identical. `docs/codecs.md` now states the exact round-trip rules (`None`, `""`, `{}` and `[]` all read back as `None`).

#### ⚡ Less work per request
> `python/hinoki/schemafast.py`, `python/hinoki/schema/__init__.py`, `python/hinoki/runtime/pipeline.py`, `python/hinoki/runtime/binding.py`

A request now does less Python work with the same behaviour: a coroutine that finishes without suspending runs inline with no task and no timer, the `Request` object is built only when the action, a renderer or a body needs it, response header shapes are computed once per route shape, and a `Schema` whose fields hold exactly the declared types is accepted by a compiled per-class check instead of the full validation. A `Schema` that overrides `_validate_instance`, `native_schema` or `specs` keeps the full validation. Indicative single-core runs on a loaded host gave about +40% to +70% on a minimal action and +28% on a one-row read; the official comparative numbers are not yet re-measured.

On Kiso, an ORM read chain that uses `select_related(...)` now stays on the native handler lane, since the join is part of the same single query; `prefetch_related` still runs in an asyncio task (`python/hinoki/runtime/nativeproof.py`). An indicative single-core run of a one-row joined read gave about +14%.

#### 🔒 Hardened HTTP and WSGI edges
> `crates/kiso/src/conn.rs`, `crates/kiso/src/stream.rs`, `crates/bindings/src/wsgi.rs` (#389, #401, #402)

Middleware, raw responses and the WSGI path are stricter: a path with a NUL byte or a dot segment is refused, and a WSGI stream whose application goes silent is reset.

#### 🦀 Native page encoding and joined rows
> `crates/bindings/src/request/mod.rs`, `crates/bindings/src/schema/mod.rs`, `crates/bindings/src/modelrows.rs`, `python/hinoki/orm/queryset.py`

The JSON encoder writes a `Page` of `Schema` instances directly instead of building the dumped dicts first; a `Page` subclass or an item with a custom `dump` still goes through `dump()`. Encoding a `Schema` no longer raises and catches a `KeyError` per class lookup. Queries with `select_related(...)` now build the model and its joined instances in the native row builder whenever every involved model can already use it (no custom `from_row` or row hooks). The produced JSON and instances are unchanged. Indicative single-core runs gave about +21% on a paginated list of 20 rows, a further +4% on that list with a joined author, and +2% to +4% on a minimal action; the official comparative numbers are not yet re-measured.

#### 🗄️ Database defaults and messages
> `python/hinoki/db.py`, `crates/orm/src/database.rs` (#395, #397)

The database pool defaults to the settings size of 10, and a URL scheme that lacks its slashes is named in the error.

#### 🧮 JSON is read and written by the Rust core
> `python/hinoki/jsontext.py`, `crates/bindings/src/request/mod.rs`, `crates/bindings/src/modelrows.rs`

The command line, the migration state files, the JSON log format, the MCP server and the test client no longer use Python's `json` module. Output is the same data with compact separators (`{"a":1}`) where it was not indented, and floats such as `1e-07` print as `1e-7`. Command-line, log, MCP and migration-state output stays ASCII. What changes for callers:

- `NaN` and infinities are refused when written or read.
- Reading refuses more than 128 nested arrays or objects (the standard library allowed about 1000); this applies to MCP input and to the test client.
- The test client's `json=` also accepts `datetime` and `UUID` values.
- A JSON column whose bytes start with a UTF-8 byte order mark raises `FieldError`.

---

### 🔒 Security

- **Breaking.** Any `Field(...)` on a scalar path or query parameter of an HTTP or WebSocket route now fails registration with a `RegistrationError`, including `Field(description=...)` and optional forms such as `Annotated[int, Field(ge=1)] | None` on a WebSocket. It was silently ignored before, so the constraint never ran. Declare constraints in a `Schema` taken as `Query[Schema]` or as the body; on a WebSocket validate in the handler. (`python/hinoki/runtime/binding.py`, `python/hinoki/websocket.py`, `python/hinoki/fields.py`, `docs/endpoints.md`)
- **Breaking.** Serving an admin or a WebSocket route with `allowed_hosts` at its default `*` (also for an app built without settings) now refuses to start unless `debug` is on, and with `debug` on it accepts loopback `Host` names only (`localhost`, `*.localhost`, `127.0.0.0/8`, `[::1]`; any other `Host` receives `400`, so DNS rebinding against a local development server is refused; apps without an admin or WebSocket route accept any `Host` as before, and an explicit `allowed_hosts` is used as given): the admin's CSRF check and the WebSocket same-origin check compare `Origin` with the client-supplied `Host`, so DNS rebinding passed both. Set `allowed_hosts` to the served hosts; `debug` only lifts the refusal for local development; serving a non-loopback name there needs `allowed_hosts`. Apps without those features still only log the startup warning, which an app built without settings now also logs (it never did before), and the in-process test clients are unchanged. See [Hosts, CORS and HTTPS](docs/web-security.md#allowed_hosts). (`python/hinoki/runtime/asgi.py`, `python/hinoki/runtime/origins.py`, `crates/kiso/src/hosts.rs`, `python/hinoki/app.py`, `docs/web-security.md`, `docs/admin.md`, `docs/websockets.md`, `docs/settings.md`, `examples/blog/README.md`)
- **Breaking.** One scheme-exact WebSocket `Origin` rule now serves Kiso and Granian. Kiso accepted both `https://host` and `http://host` as a same-host `Origin` on a connection it did not know to be TLS, while Granian accepted only the scheme of the connection. Both lanes now call one Rust predicate: a same-host `Origin` must use the scheme the connection has (`https` for direct TLS or a trusted proxy reporting it, `wss` on Granian; otherwise `http`). Behind a TLS-terminating proxy that does not report the scheme, a page on `https://app.example` is now refused with `403` on Kiso too: list it in `origins=` on the route or in the CORS origins, or have the trusted proxy send `X-Forwarded-Proto`. A literal `*` `Origin` no longer matches a CORS `*`. (`crates/bindings/src/web.rs`, `crates/bindings/src/server/routes.rs`, `python/hinoki/runtime/asgisocket.py`, `docs/websockets.md`)
- **Breaking.** A subclass instance is sent as the type the response or the `Schema` field declares, so fields a subclass adds (`Private(Public)`) no longer reach the wire. Narrowed positions: `Schema` fields (`S`, `S | None`, `list[S]`, `list[S | None]`, `list[list[S]]`, `tuple[S, ...]`, `tuple[S, T]`, `dict[str, S]`, a generic `Envelope[S]`), lazy `aget_as` / `aproject` projections held in any of them, the return annotation of a `@computed_field` (including a type parameter such as `-> T` on `Envelope[S]`), the `reply=` of a WebSocket route (`send_json`), and the top level of a response: `S`, `S | None`, `list[S]` (also when a tuple is returned, with `validate_response=False`: the response check answers `500` for it), `Page[S]`, `CursorPage[S]`, `dict[str, S]`, `tuple[S, ...]`, `tuple[S, T]`, `list[S | None]`, `list[list[S]]`, a union of `S` with other types, a `TypedDict` of them, the abstract forms `Sequence[S]`, `MutableSequence[S]`, `Collection[S]`, `Iterable[S]`, `set[S]`, `frozenset[S]`, `Set[S]`, `MutableSet[S]` (a set holding a subclass instance is written as a list in set iteration order, not deterministic for subclass members), `Mapping[str, S]` and `MutableMapping[str, S]`, and a PEP 695 `type` alias of any of these (a generic one too). The JSON, XML and `dump()` encoders write the declared class's fields and `@computed_field` values only; an exact instance costs one pointer comparison, and lists and pages of exact instances are sent unchanged. Written whole: a position typed `Any` or `object` (no declared schema), a dataclass, a `Page` inside another container, a value that is not a `list`, `tuple`, `set`, `frozenset` or `dict` where a collection is declared (a generator, a mapping that is not a `dict`: the JSON and XML encoders refuse it), and a `TypedDict` that refers to itself, narrowed at its first level only (a `Tree` nested in it, at any depth, is written as it is). Custom object-consuming renderers (`consumes_objects = True`, or a `JSONRenderer` overriding `prepare`) always receive a `hinoki.core.Narrowed` view for declared `Schema` positions—including exact instances, never the raw class—which reads as the declared class (`isinstance`, its fields and computed values as attributes, `dump()` with the keywords of `Schema.dump`), so a subclass instance in a nested field cannot leak through attribute walking. (`crates/bindings/src/schema/narrow.rs`, `crates/bindings/src/responsecheck.rs`, `python/hinoki/runtime/pipeline.py`, `python/hinoki/runtime/binding.py`, `python/hinoki/runtime/responsecheck.py`, `python/hinoki/websocket.py`, `docs/model-schemas.md`, `docs/schemas.md`, `docs/codecs.md`, `docs/websockets.md`)
- **Breaking.** When a declared `Schema` overrides `dump()`, the declared class's `dump()` now runs on the instance restricted to the declared fields (a subclass's own `dump()` no longer decides the shape, at top level or in nested positions). (`crates/bindings/src/schema/serialize.rs`, `crates/bindings/src/schema/narrow.rs`, `crates/bindings/src/request/json.rs`, `crates/bindings/src/xml_encode.rs`, `docs/model-schemas.md`)
- **Breaking.** Fail-closed annotation checks for narrowing: a `@computed_field` whose return annotation does not resolve (such as a `TYPE_CHECKING`-only import under `from __future__ import annotations`) raises `RegistrationError` at the first compile of the class (`validate`, body decoding, `dump` or OpenAPI; not at `Hinoki(include=...)` or `hinoki check`); a recursive PEP 695 `type` alias holding a `Schema` is refused at startup with `RegistrationError` even with `validate_response=False`; a PEP 695 `type` alias with a `TypeVarTuple` parameter is refused at startup with `RegistrationError`; a `TypedDict` return annotation whose key does not resolve is refused at bind with `RegistrationError` naming the action, the `TypedDict` and the key; a recursive `TypedDict` holding a `Schema` that requires narrowing is refused at bind even with `validate_response=False`. (`python/hinoki/computed.py`, `python/hinoki/runtime/binding.py`, `python/hinoki/runtime/responsecheck.py`, `docs/model-schemas.md`)
- **Breaking.** A narrowed value is written with the wire names (aliases) an exact instance uses and keeps the declared `@computed_field` values: a subclass of a `Field(alias="ID")` schema used to write `{"ident":3}` and now writes `{"ID":3}`, and a declared computed field is no longer dropped. The computed value is read from the subclass instance, so an override in the subclass decides it, and a computed field that returns a subclass instance is written as the class its return annotation declares.
- **Breaking.** `dump_for_storage`, which `Cache.set_schema` uses to store a `Schema`, now writes a subclass instance held in a field with the fields its declared class has: for a `Holder` with `inner: Public` that holds a `Private(Public)`, the cache stores `{"inner": {"id": 1}}` where it stored `{"inner": {"id": 1, "secret": "s"}}`. The value passed to `set_schema` itself is still written with its own class's fields (`python/hinoki/cache.py`, `crates/bindings/src/schema/serialize.rs`, `docs/schemas.md`).

### 🐛 Fixes

- **Atomic stream rollback:** returning a streamed response (`Stream`, `EventStream`, or `File`) from an `atomic=True` action annotated `-> http.Response` now discards the stream and raises `ResponseContractError` inside the transaction block so the SQL transaction rolls back before translating the `500` response; intentional non-stream `Response` returns such as `409` still commit (`python/hinoki/runtime/pipeline.py`, `docs/transactions.md`, `docs/sessions.md`).
- **Cookie-authenticated unsafe requests:** providers that read a cookie (`JWTAuth` and `ClaimsJWTAuth` with a cookie, or a `BaseAuth` with `uses_cookie`) now require an `Origin` or `Sec-Fetch-Site` same-origin signal on unsafe methods; such routes leave the native handler and claims lanes so the check runs before authentication (`python/hinoki/auth.py`, `docs/authentication.md`).
- **Typed `RouteGroup` decorator options:** `RouteGroup.get`, `post`, `put`, `patch`, `delete`, and `query` now expose the same typed keyword-only options as `http.*` instead of `**options: Any`, so type checkers reject mistyped or misspelled route options at check time (`python/hinoki/routing.py`, `docs/typing.md`, `docs/function-endpoints.md`).
- **Unresolved PEP 695 type aliases:** a PEP 695 `type` alias naming an undefined symbol in a return annotation (such as `type Bad = list[Undefined]`) now raises `RegistrationError` naming the action at startup, both with and without `validate_response`, instead of a raw `NameError` (`python/hinoki/runtime/responsecheck.py`, `python/hinoki/runtime/binding.py`).
- **MCP tool response headers:** a nested MCP tool dispatch no longer overwrites the endpoint CORS and rate-limit headers, and `origin`, `sec-fetch-site` and `x-csrf-token` are forwarded to the dispatched route (`python/hinoki/ai/mcpapp.py`, `docs/app-mcp.md`).
- **Test client query in the path:** `ASGIClient` and `SyncClient` (`request`, `stream` and the method shortcuts) raise `ValueError` when `path` contains `?` or `#`, instead of routing the whole string as a path and answering a confusing 404. Pass the query string as `query=` (`client.get("/b", query="n=999")`). `python/hinoki/testing.py`, `docs/testing.md`
- **`@crud` owner reads:** `crud(..., owner=...)` constrains writes only; declaring it with generated `list` or `retrieve` and no `get_queryset` override now emits a `UserWarning` at registration, attributed to the declaring code, because every owner's rows are readable (`python/hinoki/resources.py`, `docs/crud.md`).
- **ORM models in response annotations:** a `Model` anywhere in a return annotation now raises `RegistrationError` at startup, even with `validate_response=False` (`python/hinoki/runtime/binding.py`, `docs/endpoints.md`).
- **Projected items as dataclasses:** `aget_as` / `get_as` results pass `dataclasses.is_dataclass` and work with `dataclasses.asdict` and `dataclasses.replace` (`python/hinoki/orm/projection.py`, `docs/queries.md`).
- **OpenAPI names and decimals.** Security schemes, page envelopes and `Schema` classes that would share a component name get a numeric suffix instead of overwriting each other; page envelopes of scalar items are named after the item (`Page_integer`). `Decimal` bounds are written as `x-minimum`/`x-maximum`/`x-exclusiveMinimum`/`x-exclusiveMaximum` strings and decimal examples as text. `Field(description=..., examples=..., deprecated=..., discriminator=...)` used as a default now reaches the schema, and its overloads type-check as a default.
- **Invalid stored rows in native CRUD:** a natively fetched row that no longer satisfies the read schema is answered with a generic `500 internal_error` that leaks no validation details (`python/hinoki/runtime/crudplan.py`).
- **Kiso request heads:** blank lines before the request line now count toward `execution.max_header_bytes`, so the head bound matches what the HTTP parser reads (`crates/kiso/src/framing.rs`).
- **Admin forms and lists:** create and edit forms accept `date`, `time`, `Decimal` and `Enum` columns (a select of member names); required columns of these types no longer make creation fail. A soft-delete model with custom `tabs` keeps its Deleted tab, an admin at `Admin(prefix="")` links to `/`, the bento theme keeps Sign out and Change password on phones, the bulk bar works without JavaScript, and the paper and bento lists keep column sorting and select-all. Navigation links drop a stale success banner, the search form and tab bar are omitted when there is nothing to search or choose, and the admin UI reads its component and icon files on first use instead of at import (`python/hinoki/admin/`).
- **WebSocket admission limits over ASGI:** the ASGI adapter refuses a handshake before the app is ready, over the request size bounds or past `max_websockets`, and both the ASGI and Kiso origin checks refuse a repeated `Origin` or `Host` header (`docs/websockets.md`).
- **`hinoki admin`:** the command builds `AdminAccounts` from the project's `admin` settings, so `admin.min_password_length` applies to `create-superuser` and `set-password` (`python/hinoki/cli/admin.py`).
- **MCP, OpenAPI diff and rules:** `expose_as_mcp()` refuses an exposure that selects no allowed action, a streaming action or an action left out of the schema when it is built, not on the first call; `hinoki openapi --breaking-against` also reports a parameter that becomes required or changes type, a newly required request body and a dropped response body; generated `time` samples carry a UTC offset; `Schemas.forbid_exposure` reports a `dict` return as unverifiable (`python/hinoki/ai/`, `python/hinoki/rules.py`).
- **Failed atomic commit:** a database error raised by `commit` (such as a deferred foreign key) is re-raised without a second rollback and without its misleading log line (`python/hinoki/runtime/`).
- **SQLite lock waits:** the SQLite writer-lock wait now follows a larger `Database.connect(wait=...)` value instead of always ending after five seconds; the default remains five seconds (`crates/orm/src/sqlite.rs`).
- **Long page indexes:** the sticky table of contents now scrolls within the viewport instead of extending over the footer (`theme/static/css/base.css`).
- **Schema and ORM binding:** raw native slot stores require a plain absolute offset, `NativeInit` exposes the initializer signature, a `Schema` with a field named `fields` keeps its declared fields, and values assigned to a model JSON column bind as JSON on writes.
- **Security review fixes:** WebSocket handshakes over ASGI route on the raw path and honour `allowed_hosts` and trusted proxies, and the same-origin check compares the scheme (also on Kiso over HTTPS); a duplicate `Host` on HTTP/1.0 is refused; a non-numeric `Host` port no longer breaks WSGI; the admin form uses the admin timezone; documentation URLs are escaped; a full sign-in table keeps blocked addresses, sign-in and password change count apart, and a user name is delayed after repeated failures; MySQL `require_ssl` precedes a URL fragment; Kiso's WSGI host bounds the body bytes being read; a remote PostgreSQL URL without `sslmode` and a world-readable TLS key log a warning.
- **Manifests and scaffolds:** names and paths with characters above the Basic Multilingual Plane (for example emoji) are written as valid TOML; they used to be written as surrogate-pair escapes, which TOML rejects (`python/hinoki/projectcli.py`, `python/hinoki/scaffold.py`).
- **Admin foreign keys and hooks:** a foreign-key field whose target is not registered in the admin or not viewable by the caller is read-only, and a save on a model with hooks updates through the admin queryset scope (`python/hinoki/admin/`, `docs/admin.md`).
- **`hinoki check`:** it imports the manifest's models before running the rules and warns when it ran no rules (`python/hinoki/checkcli.py`, #391, #393).
- **Migrations:** a plan error no longer suggests running `migrations plan` (#392).
- **Admin login window:** IPv4-mapped IPv6 clients count in their IPv4 login window (`python/hinoki/admin/`).
- **Model validation:** text length errors count characters, not items (`python/hinoki/orm/model.py`, #396).
- **WSGI:** a plain WSGI callable reads its settings from the environment (`python/hinoki/runtime/wsgiworker.py`, #400).
- **Admin secret error:** the error for an app with no admin secret names the real environment variable (for example `BLOG_ADMIN__SECRET`, from the settings class prefix) instead of a placeholder (`python/hinoki/admin/core.py`, `python/hinoki/app.py`).
- **`hinoki doctor`:** when the application cannot be built because of a Hinoki declaration error, the finding shows that error's message and a fix that points to it, instead of only the exception class (`python/hinoki/cli/doctor.py`, `docs/inspect.md`).
- **`hinoki routes`:** the handler column stays aligned when an access name is longer than 24 characters, in plain and coloured output (`python/hinoki/cli/routes.py`, `python/hinoki/cli/reportui.py`).
- **JSON nesting limits:** reading accepts exactly 128 nested arrays or objects and writing exactly 200, as documented; the 129th and the 201st are refused. An empty innermost array or object used to count as one more, and a `Schema` object is now counted as a container (`crates/bindings/src/request.rs`).

---

### 📚 Documentation

The docs site publishes `llms.txt`, `llms-full.txt` and a Markdown copy of every page at the site root and under each version, generated at build time by `docsite/llms.py` and checked in CI (`docs/ai-workflow.md`, `.github/workflows/deploy-docs.yml`).

The docsite has a new navigation, rules explorer, entry cards, footer and page transitions. The README is restructured around an animated request flow, the demo is rendered in HD at 60 fps, the comparative benchmark page is reorganized, and documentation links point at `hinoki.caspel.dev` (#388, #406, #409, #413, #416, #417, #419, #420, #423, #425, #426).

Kiso's fuzz workflow now covers request-line framing and request-head limits
with `head_framing` and `request_head_limits` (`fuzz/`,
`.github/workflows/fuzz.yml`, `docs/kiso.md`).

The [benchmarks page](docs/benchmarks.md) now shows a run on a dedicated 8 vCPU AMD EPYC server, with Fastify, Hono and `Bun.serve` as an extra group and the load average held at or below 2 before every sample. Hinoki in this run is commit `478e1452`.

The [benchmarks page](docs/benchmarks.md) is redesigned: 8 workers and 1 worker sit behind tabs, a Summary compares Hinoki on Kiso with the other stacks (ratios of medians, ties and unsettled results shown), and each route has its own table with the ratio, p50, p99, range and CV; the other runtimes stay a separate view (#529).

The README, the site description and the docs home now use the repository description, and the README's `Write an API` example follows the recommended syntax: `crud(...)` with `update` and `delete` in `routes.py` and a handwritten `@http.get` action. The footer credits MkDocs in a compact link (#531).

---

### 🎯 Summary

This is the running list of changes since the repository started. The first tagged release will be 0.1.0: `Unreleased` becomes `[0.1.0] - date`.
