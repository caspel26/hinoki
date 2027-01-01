# 📋 Release Notes

What each Hinoki release contains, newest first.

## [Unreleased]

## [0.1.0rc4] - 2026-12-31

### ✨ New Features

- **Text lookups**: `startswith`, `endswith` and `iexact` join `contains` in `filter`, `exclude` and `Q`: case-insensitive, with `%` and `_` taken literally.
> `docs/queries.md`

- **Encrypted model fields**: `field(encrypted=True)` seals a text column with the database's key ring (`database.encryption_keys`) and hands the model the plaintext. `field(hash_of=...)` adds a keyed-hash column to look up exact values (`database.hash_keys`, `Model.hashes`), and `Model.areencrypt()` or `hinoki db reencrypt` moves stored rows to new keys.
> `docs/encryption.md`

- **Hidden model fields**: `field(repr=False)` leaves a column out of `repr(model)`, so a password hash or a token does not reach a log.
> `docs/models.md`

- **Model rules see every app at start-up**: in a project with `hinoki.toml`, the application imports the models of all its apps before the rules run, as `hinoki check` does.
> `docs/rules.md`

- **Larger many-to-many relations**: `many_to_many(..., max_items=)` accepts up to 1,000,000 links per owner; the default stays 1,000.
> `docs/relations.md`

- **Check constraints**: `@db.check("low", "<=", "high", name=...)` declares a comparison of two columns that the database enforces on every write, on PostgreSQL, SQLite, MySQL and MariaDB.
> `docs/model-options.md`

- **Post-quantum key exchange**: the Kiso server and Hinoki's database, Redis, HTTP and mail clients offer the hybrid `X25519MLKEM768` group, with the classic groups as fallback.
> `docs/deployment.md`

- **Phone numbers**: `hinoki.phone.parse` and `is_valid` read and validate phone numbers with libphonenumber's rules.
> `docs/phone-numbers.md`

- **Images**: `hinoki.images.ImageProcessor` checks PNG, JPEG, GIF, WEBP and BMP uploads and writes them back as resized or squared PNG, off the event loop and with bounded memory.
> `docs/images.md`

- **QR codes**: `hinoki.qr.encode` turns text or bytes into a module matrix and a plain SVG.
> `docs/qr-codes.md`

- **Encrypt for another reader**: `hinoki.crypto.aead_encrypt` and `aead_decrypt` use AES-GCM with 16, 24 or 32 byte keys and the bare `nonce || ciphertext || tag` layout.
> `docs/encryption.md`

- **Encrypt values, sign with HMAC and check TOTP codes**: `hinoki.crypto` exports `KeyRing` (AES-256-GCM with key rotation), `hmac_sign`, `hmac_verify`, `totp_secret`, `totp_code` and `totp_verify`, with 6 to 8 digits, a chosen period and SHA-1, SHA-256 or SHA-512.
> `docs/encryption.md`

- **Sign JWTs with RSA and P-256 keys, and read PEM**: `JWTKey.from_pem` reads private and public keys, and `issue()` signs `RS256` and `ES256` as well as `EdDSA` and HMAC.
> `docs/authentication-jwt.md`

- **Trusted origins and session cookie options**: `security.trusted_origins` lets listed origins write with a session or cookie credential; `SessionSettings` takes `cookie_domain`, `cookie_path` and `cookie_samesite`, and `session.expire_after()` gives one session its own lifetime.
> `docs/sessions.md`, `docs/settings.md`

- **Lock the row before a CRUD hook**: `crud(..., lock_item=True)` locks the row before `change` and `remove` read it, so a hook that decides from the row sees it as it is.
> `docs/crud.md`

- **Deadlock error**: `hinoki.db.Deadlock`, a `DatabaseError`, is raised for the transaction that PostgreSQL, MySQL or MariaDB roll back to break a deadlock.
> `docs/queries-writes.md`

- **Deadlocked CRUD writes run again**: a generated create, update, delete or restore that the database rolls back to break a deadlock is repeated, up to five times in all.
> `docs/crud.md`

### 📚 Documentation

- **Deploy with Docker**: a guide with a Dockerfile and Compose files for development and production.
> `docs/deployment.md`

## [0.1.0rc3] - 2026-12-24

### Upgrading from rc2

- Apply the new migrations of the apps you use: `jobs` 0002 (unique idempotency keys), `mailqueue` 0002 and `sessions` 0002 (case-sensitive comparisons on MySQL and MariaDB).
- A generated CRUD action with no policy of its own now inherits the access declared on the class.
- `WSGIAdapter` refuses `server.trusted_proxies` with the default `x-forwarded` header family.
- A custom `Cache` used by `CacheIdempotency` needs `aset_bytes_when`; a custom `JobBackend` receives `attempt` in `ack` and `fail`.
- The rule `require_access` and the other action rules now check WebSocket routes too, so an application that started before may be refused.
- A configured S3 credential provider that fails is an error: no other credentials are tried.

### Added

- `ModelAdmin.masked` names columns the admin keeps out of search, sorting and filters.

- The Kiso server runs two Tokio threads per worker by default (`server.runtime_threads`, unset means `2`; Granian and WSGI keep `1`). On one worker with eight cores for the load generator on the same host, JSON routes served about 1.3 to 2 times as many requests per second as with one thread and database routes were within 3%; the same held with the server limited to two CPUs. Set `server.runtime_threads = 1` to restore the single thread.
- `@http.get(..., constant=True)` serves an answer that never changes straight from Rust. The Kiso server runs the handler once at startup and answers later `GET` and `HEAD` requests without calling Python, with the same status and headers as the ordinary path. It is opt-in per action and refused for actions that cannot be answered this way.
- Projected reads (`aget_as`, `aget_or_none_as`) on a primary-key equality with one or two `prefetch_related` relations run the prefetch queries in the same pipelined PostgreSQL round trip as the main query, holding the pooled connection for one round trip instead of two.

### Fixed

- **Access and data exposure**: restore stays inside the rows the caller may change; admin related choices follow `can()`; MCP calls only the route a tool exposes; stored idempotent answers carry no cookies; a NUL byte in a bound value is refused.
- **Idempotency, cache and sessions**: keys are claimed atomically on every lane; conditional database cache writes are atomic; read-only sessions extend without rewriting data.
- **Database and ORM**: SQLite rejects statements after an automatic rollback and keeps foreign keys across cancelled migrations and close timeouts; PostgreSQL bounds connection creation; MySQL upserts no longer deadlock on duplicates; `TINYINT` wider than `(1)` reads as an integer; a bulk delete whose `OR` group matches every row is refused.
- **Jobs and email**: leases are renewed and attempts fenced; idempotency keys are unique; `enqueue` refuses messages that could never be sent; the mail worker survives database errors; the send timeout covers rendering.
- **Server, runtime and parsers**: handlers that exit or cancel themselves answer `500`; work per request is bounded for unions, statement caches and unknown JWT keys; WebSocket timers and close codes hold under load and on ASGI.
- **Admin**: inline changes are audited and respect their limit; parallel sign-in guesses are counted; one active superuser always remains.
- **Storage, outbound and CLI**: failed multipart uploads are aborted; dead idle Redis connections are dropped; query-only redirects keep the path; worker commands keep the application's exit status.

## [0.1.0rc2] - 2026-12-17

### Fixed

- `hinoki new` run from an installed package generates a project that installs `hinoki-api` from PyPI. It used to point the project at the repository's default branch, so `uv sync` needed Git and compiled the Rust extension from unreleased code.

## [0.1.0rc1] - 2026-12-17

### 🎯 Summary

The first release candidate of Hinoki `0.1.0`. This is the first release, so every entry below describes what Hinoki does. A short tour first; each step links to its guide.

**1. Declare a model, a schema and generated CRUD** (`docs/models.md`, `docs/crud.md`). One declaration drives routing, validation, access, the OpenAPI document and the test client (excerpt of the Blog's posts app):

```python
@db.table("posts")
class Post(Model):
    id: UUID = pk(default_factory=uuid4)
    title: str = field(max_length=80, index=True)
    body: str = field(max_length=2000, default="")


routes: list[Includable] = [
    crud(
        Post,
        path="",
        read=PostOut,
        create=PostIn,
        update=PostPatch,
        delete=True,
        access=CrudAccess(default=writers, list=readers, retrieve=readers),
        filters=PostFilters,
    ),
    stats,
]
```

**2. Write what is not CRUD as a plain function** (`docs/function-endpoints.md`). `@http.get`, `@http.post`, `@http.put`, `@http.patch`, `@http.delete` and `@http.query` take the same `access` and `atomic` options:

```python
@http.get("/stats", access=readers)
async def stats() -> PostStats:
    return PostStats(total=await Post.all().acount())
```

**3. Let the project check itself** (`docs/rules.md`). `hinoki check` runs the architecture rules before the server starts and names the file, the line and the fix:

```console
$ hinoki check
blog/apps/posts/api.py:13: HNK-TXN-001 [violated] POST /posts/drafts (create_draft) does not declare atomic=True
  fix: add atomic=True to the action, or declare it on its RouteGroup(..., atomic=True) or API class; ...
9 rule(s): 1 violated, 0 unverifiable, 0 waived
```

**4. Change tables through reviewed SQL** (`docs/migrations.md`). Nothing connects to a database when you import an app:

```sh
hinoki migrations plan posts     # writes the SQL file to review
hinoki migrations apply          # runs it, explicitly
```

**5. Run it** (`docs/quick-start.md`, `docs/serving.md`). A new project serves on Kiso, Hinoki's own Rust server, with interactive API docs:

```sh
hinoki new blog
cd blog
hinoki dev          # API docs at http://127.0.0.1:8000/docs
hinoki routes       # every route with its access policy
```

Beyond this tour the release covers authentication and access policies, SQLite, PostgreSQL, MySQL and MariaDB, a cache, events, email, storage, background jobs and outbound HTTP clients, an admin, MCP servers for the application and for development, and `hinoki llms` for coding agents. The entries below list each one. Four complete projects in `examples/` (Notes, Tracker, Blog, Mailroom) show them together.

### ✨ New Features

#### 🧩 CRUD composition

- **`OwnedMixin`**: a `@crud` class that inherits it takes its row scope from `owner_column`, `owner_claim` and `owner_key`, reusing `owned_by`; rival declarations raise `RegistrationError`, and `hinoki doctor --action` names the class that supplied each attribute.
- **`SoftDeleteMixin`**: a `@crud` class that inherits it gets `POST /{item_id}/restore` for a soft-delete model, scoped by the row scope, under the `update` access and in the route's transaction; `hinoki doctor --action` names the mixin.
- **`TenantMixin`**: `OwnedMixin` over the `tenant` claim and `tenant_id` column, with `owner_column` and `owner_claim` to redeclare; the same row scope for read, write and delete.
- **`AuditMixin`**: `audit(event)` runs inside the write's transaction and rolls it back on failure, `audit_after_commit(event)` runs after the commit; `hinoki doctor --action` shows which class supplies each.
- **Field selection**: `crud(fields=True)` (or a tuple of names) lets the list and the detail take `?fields=id,title`; the allowlist is the public schema, any other name is a `422` without echoing it, and OpenAPI declares the `fields` parameter. Selecting fields runs on the Python lane through the route's negotiated `JSONRenderer`, composes with `ItemsPage` pagination envelopes, and pairs with `resolve_fields(self, item, fields, principal)` on `@crud` classes for on-demand or permission-gated fields.
- **Domain actions**: `scoped_rows(principal)` and `scoped_row(item_id, principal)` give a handwritten action of a `@crud` class the generated detail's `get_queryset` and row scope, so the action keeps the same `404` and writes inside the boundary.

#### 📦 Installation and applications

- **Optional lossy query decoding**: `server.lossy_query = true` decodes a query string that is not valid UTF-8 with U+FFFD instead of answering `400 invalid_query`, on the Python pipeline, the native lane and the startup probe; form bodies stay strict.
> `crates/bindings/src/request/parse.rs`, `python/hinoki/settings.py`, `docs/settings.md`

- **Ordering through a relation and an admin History page**: `order_by("author__name")` sorts by a forward relation's column; the admin takes `relation__column` in `sort_fields`, `ordering` and tab filters, and `Admin(history=read)` shows each row's audit entries on a History page.
> `python/hinoki/orm/queryset.py`, `python/hinoki/admin/`, `docs/queries.md`, `docs/admin-customize.md`

- **A disposable PostgreSQL database per test**: `hinoki.testing.disposable_postgres()` creates a uniquely named database on the server in `HINOKI_TEST_DATABASE_URL`, optionally migrates it, yields its URL and drops it afterwards.
> `python/hinoki/testing.py`, `docs/testing.md`

- **Checked ORM keywords with an optional mypy plugin**: with `plugins = ["hinoki.mypy_plugin"]` (enabled in projects created by `hinoki new`), a misspelled column (`call-arg`) or a value of the wrong type (`arg-type`) passed to `acreate`, `aupdate`, `assign` and the plain `field=value` conditions of `filter` and `aget` is a type error; a filter condition also takes `None` (`IS NULL`), and `Any`, query expressions, lookups and relation names are left alone. `hinoki check` reports disabled security headers or request ids through `HNK-SEC-001`, which `hinoki new` turns on; without the rule, `check` notes the header opt-outs with the `require_security_headers(except_=[...])` line that accepts them. Conflicting routes or Mounts name both declarations with a fix.
> `python/hinoki/mypy_plugin.py`, `python/hinoki/scaffold.py`, `python/hinoki/cli/check.py`, `docs/typing.md`, `docs/rules.md`, `docs/inspect.md`

- **One package, a small top-level import**: install `hinoki-api` (`hinoki-api[granian]` adds Granian) and `import hinoki`. Release wheels target Linux x86_64 and aarch64 and macOS arm64 and x86_64 on Python 3.12 or later (tested on 3.12 to 3.14); on Windows, run Hinoki inside WSL2. The top-level `hinoki` module exports only the core names and loads them lazily; everything else is imported from its submodule (`hinoki.http`, `hinoki.auth`, `hinoki.schema`, `hinoki.resources`, `hinoki.rules` and so on).
> `python/hinoki/__init__.py`, `docs/release.md`, `docs/adr/0009-public-api-surface.md`

- **Projects in `hinoki.toml`**: a project names its application, its apps (with or without `models` and `migrations`; an app with neither is API-only) and ordered `[project] routes`, `middleware` and `rules`; apps can add `events`, `email_templates` and `commands`. `Hinoki()` loads every list you do not pass yourself (an explicit value, even an empty one, wins), and `manifest_routes()`, `manifest_events()`, `manifest_middleware()`, `manifest_rules()`, `manifest_email_templates()` and `manifest_commands()` are the explicit forms. HTTP routes are exposed in the project's `routes.py` with `Mount("/billing", billing_routes)`.
> `python/hinoki/project.py`, `docs/routes.md`, `docs/new-project.md`

- **Typed settings**: immutable settings classes read from the environment, dotenv files and TOML, with `*_FILE` variables for secrets and redacted output; the built-in groups are `execution`, `lifecycle`, `logging`, `docs`, `server`, `pagination`, `cors`, `compression`, `metrics`, `events`, `security`, `response` and `admin`, and optional `email`, `cache` and `database` groups install their modules. A group may declare its own default (`mail: Mail = Mail(host=...)`): a child variable replaces one field, the others keep that default, and `hinoki settings` labels such values `section default`.
> `python/hinoki/settings.py`, `docs/settings.md`

- **Modules, resources and the worker lifespan**: application `Module`s own resources such as a database pool for the life of a worker, handlers declare `Resource` parameters by type, a missing provider is a startup error, and `on_startup` and `on_shutdown` run around a defined lifespan with graceful shutdown. Installing or importing Hinoki opens no connection and changes no database.
> `python/hinoki/modules.py`, `docs/modules.md`

- **Sync and async code**: handlers, hooks and most APIs come in pairs, the `a`-prefixed awaitable and the blocking twin (`aget` and `get`, `asave` and `save`); blocking work runs on a bounded sync pool, and `hinoki.blocking.run_sync` calls async code from sync code. `with app.blocking():` opens the application's modules on a private loop so a script can use the blocking model, transaction, cache and client calls, and management commands, startup and shutdown hooks and the shell find the same database and cache. A blocking call made where it cannot run names the method and, where there is one, its `a`-prefixed twin.
> `python/hinoki/blocking.py`, `python/hinoki/app.py`, `python/hinoki/runtime/session.py`, `python/hinoki/runtime/services.py`, `docs/sync-async.md`

#### 🧭 HTTP and routing

- **Decorated actions**: `@http.get`, `@http.post`, `@http.put`, `@http.patch`, `@http.delete` and `@http.query` (`from hinoki import http`) declare an action on a function or an `API` class method, with `access=` and `atomic=` on the decorator. Trailing-slash route templates such as `@http.get("/login/")` match exactly as distinct routes from `/login` (with separate `405` `Allow` lists, no redirects, and OpenAPI keeping the template as written), and `405` `Allow` lists methods in registration order with `HEAD` right after `GET`. A `RouteGroup` states a prefix, access, transactions and errors once, and its decorators take the same typed options as `http.*`. An `API` class takes the same defaults as a `RouteGroup` as class keywords (`access`, `atomic`, `errors`, `tags`, `cors`, `include_in_schema`, `renderers`), inherited by subclasses and overridden per action; the rules, `hinoki doctor --action` and `hinoki routes --format json` (`atomic`, `tags`, `inherited`) read the effective values. An empty path `""` inside an `API` class or a `RouteGroup` maps to its own prefix. A `GET` action also answers `HEAD` by running its handler; `head=False` on an action, a `RouteGroup` or an `API` class, or `implicit_head=False` on `Mount`, `Admin` or `Hinoki`, answers `HEAD` with `405` instead (nearest scope wins). A `GET` action declared with `atomic=True` or `atomic=db.NoTransaction(...)` defaults to `head=False` unless the action states `head=True`, and `hinoki check` lists atomic `GET` actions that answer `HEAD`.
> `crates/bindings/src/router.rs`, `python/hinoki/routing.py`, `python/hinoki/api.py`, `python/hinoki/app.py`, `python/hinoki/admin/core.py`, `python/hinoki/cli/check.py`, `docs/function-endpoints.md`, `docs/class-endpoints.md`, `docs/endpoints.md`

- **Request binding**: an action receives path, query, header and cookie values, a JSON `Schema` body, `Query[Schema]`, XML, bounded multipart uploads (`UploadedFile`) and `Form[Schema]` for the text parts next to files. A scalar query parameter may be optional (`q: str | None = None`) and may carry `Field(...)` constraints in `Annotated`, answered like the same field of a `Schema` on every server and described in OpenAPI; a route with a `Field(...)` on a query parameter runs on Kiso's Python lane. A path parameter takes no `Field(...)`. `request.cookies` exposes the parsed `Cookie` header. `errors.InputErrors(body=, query=, path=)` (as `input_errors=` on a route, group, `Mount` or the app, nearest scope wins) answers input validation with a chosen 4xx `APIError` class per source instead of `422 validation_error`, `forbidden_query=` rejects named query keys with `extra_forbidden` while other unknown keys stay ignored, and `responses=` with `http.Answer(value, status=, headers=)` declares several typed statuses and headers for one action, and a `Schema` body annotated `http.Deferred[Schema]` is checked when the action calls `value()`, so its own lookup can answer `404` or `403` before a body problem, which then answers as `input_errors=` say; adding `errors.InputErrors(defer=(...), deferred=...)` enables two-phase validation where structural/type binding and JSON framing fail in Phase 1 while declared semantic constraints wait for `value()`, with precedence reported by `hinoki doctor --action` and `hinoki routes --format json`.
> `python/hinoki/runtime/binding.py`, `python/hinoki/sources.py`, `python/hinoki/runtime/pipeline.py`, `python/hinoki/runtime/queryparams.py`, `python/hinoki/runtime/servercore.py`, `python/hinoki/cli/routes.py`, `python/hinoki/cli/actioninfo.py`, `docs/endpoints.md`, `docs/errors.md`, `docs/kiso.md`

- **Checked responses**: every response is checked against the action's return annotation (`ResponseContractError` answers `500`), and an annotation that cannot be checked stops the start. An ORM `Model` in a return annotation is refused; convert rows with `Out.from_model(row)` or a projection. A subclass instance is sent as the class the annotation or the `Schema` field declares, with its wire names and computed fields, so fields a subclass adds never reach the wire; custom object renderers receive a `hinoki.core.Narrowed` view.
> `python/hinoki/runtime/responsecheck.py`, `docs/endpoints.md`, `docs/model-schemas.md`

- **Errors**: declared `APIError` classes (`errors.define(...)` builds one in a call) answer with their status and code; `APIError(commit=True)` commits the action's writes before answering. An `error_formatter` shapes the framework's error answers on Kiso, Granian and WSGI, including those Kiso gives before Python runs (rendered once after startup, so their event carries no request method, path or query; the request ID may appear more than once in the body and is escaped there for the content type), while malformed HTTP framing and the WSGI adapter's own startup and `Content-Length` refusals keep fixed answers. It builds each response from an `ErrorEvent` whose `problems` carry `loc`, `expected`, `got` and `ctx` but never the rejected value; `errors.pydantic_entries(...)` converts them and `errors.ErrorContract` documents the formatter's body in OpenAPI. A class can set `details_schema` (or `errors.define(..., details=Schema)`) to type its `details`: they are raised as `Schema` instances, dumped to the wire, documented as per-error `anyOf` variants only where the error is declared, and `ErrorContract(details_field=...)` says where a custom body keeps them. `ErrorEvent.error` is the `APIError` being answered, `ErrorEvent.route` carries the matched route template on a routed `405`, `errors.scoped(formatter, statuses)` restricts an `error_formatter` to specific status codes so unrelated CRUD routes, static mounts and unmatched answers stay on Kiso's native lane, `Mount(prefix, ..., error_formatter=..., error_statuses=...)` gives one feature its own error shape ahead of the application's, and the opt-in rule `rules.Actions.require_consistent_errors()` (`HNK-API-004`) reports a code declared with two statuses or detail schemas. `errors.define_many(table, *, commit=False, status=None, base=APIError)` declares a whole table of errors from a mapping or `errors.ErrorSpec` rows with a shared `commit` default, per-row overrides and the same validation as `define`, and returns a read-only `errors.ErrorTable` with typed attribute access. `ResponseSettings.datetime_utc` also applies to the typed `details` of an `APIError`. `input_errors=` also takes a function that receives each validation problem (source, location, field, stable `errors.ValidationType`, message) and returns the `APIError` to answer, per route, group, `API`, `Mount` or app; `errors.DbErrors` and `errors.on_duplicate(...)` map unique, foreign-key, check, not-null and protected database failures to chosen errors on handwritten routes; `datetime_utc` and `datetime_precision` can be set per `Schema`, field or `APIError`.
> `python/hinoki/errors.py`, `python/hinoki/openapi.py`, `python/hinoki/rules.py`, `crates/kiso/src/early.rs`, `docs/errors.md`

- **Cookies, redirects and HTML**: `Response.set_cookie(...)` and `Response.delete_cookie(...)` write every standard attribute and validate the `__Secure-`, `__Host-`, `__Http-` and `__Host-Http-` prefixes; `response.cookie_format = "django"` writes the `http.cookies` form. `http.Redirect(url)` refuses absolute targets and control characters unless `allow_external=True`, and `http.HTML(body)` sends an HTML page.
> `python/hinoki/http/response.py`, `docs/cookies.md`

- **Parsers, renderers and JSON**: JSON, form, multipart, text, bytes and XML parsers and JSON, HTML and XML renderers; JSON and XML are read and written by the Rust core. Empty JSON bodies fail with `400` (`missing_body`) separately from malformed non-empty JSON (`invalid_json`). `Decimal`, dates, times, `bytes`, `memoryview`, sets, IP addresses, paths, enum members and `Secret` (always masked) are written in their wire form at any depth, with `default=` invoked only for types the Rust encoder does not handle natively. Reading refuses more than 128 nested levels and writing more than 200, and `NaN` and infinities are refused. The `response` settings (`datetime_utc`, `datetime_precision`, `datetime_normalize_utc`, `json_separators`, `ensure_ascii`, `json_charset`) choose the JSON bytes, also as `JSONRenderer` keywords. `BytesRenderer(media_type=...)` negotiates a raw `bytes` answer such as `application/pdf`, documented as binary in the OpenAPI document. `RedirectRenderer` and `on_not_acceptable=` answer a redirect instead of 406, and `Renderer.can_render` lets `text/*` negotiation fall back instead of failing for a value the renderer cannot draw.
> `python/hinoki/renderers.py`, `python/hinoki/parsers.py`, `docs/codecs.md`

- **Pagination**: `PageNumberPagination` (sizes from the `pagination` settings), `LimitOffsetPagination` and `QuerySet.apaginate_offset`, with `cap_page_size` and `cap_limit` to clamp a size instead of refusing it, `ItemsPage` as a built-in generic `{"items": [...], "count": N}` `envelope=` whose envelope is built from exact items without the Python validation walk, `Query[Schema]` composition alongside disjoint pagination parameters, and `CursorPagination` with signed, readable keyset cursors that run no `COUNT` and answer `422` when tampered with, foreign or expired (it needs `pagination.cursor_secret` of at least 32 bytes). `QuerySet.apaginate(..., concurrent=True)` runs the page and count queries together on a pool of at least two connections outside a transaction, and one after the other on SQLite. `coerce=Coerce.LAX` on the page-number and limit/offset strategies reads padded and signed integers, `integral_decimal=True` accepts integral decimals such as `"2.0"`, and `repeated="last"` keeps the last value of repeated `page`, `page_size`, `limit` or `offset` keys instead of reporting `422` with code `duplicate` (a repeated `cursor` still reports `invalid`). `stable=False` keeps a queryset's own `ORDER BY` without the primary-key tie-break (on routes and `crud(pagination=...)`), and `max_number=` and `max_page_size=`/`max_limit=` set the bounds (up to `MAX_NUMBER`), on routes and through `crud(pagination=...)`. `on_overflow="clamp"` answers an empty page instead of 422 for page or offset values beyond the SQL range. Pagination policies compose into one reusable declaration for a service with a fixed legacy input matrix (documented in `docs/pagination.md`). `query_coerce=Coerce.LAX` gives bare `int`, `float`, `bool` and `UUID` query parameters the lax coercion of `Query[Schema]`.
> `python/hinoki/pagination.py`, `python/hinoki/runtime/binding.py`, `python/hinoki/resources.py`, `crates/bindings/src/web.rs`, `docs/pagination.md`, `docs/crud.md`

- **Streamed responses**: an action annotated `-> Stream`, `-> EventStream` (server-sent events with `Event`) or `-> File` is sent while it is produced, on Kiso and Granian; a slow client slows the producer, a client that leaves closes the source, and Kiso sends a `File` without its bytes entering Python. `execution.max_streams`, `execution.stream_idle_timeout` and `execution.sse_keepalive` bound them; `atomic=True`, MCP and `WSGIAdapter` refuse streamed actions.
> `python/hinoki/http/stream.py`, `docs/streaming.md`

- **Static files**: `http.Static("/static", directory)` serves a directory under a prefix (`GET` and `HEAD`, optional `access=`), from a list of files built when each worker starts, so no request path reaches the file system: dotfiles, links that leave the directory, unportable names and listings are never served. Files answer with a content type from a fixed table, a weak `ETag`, `Last-Modified`, `304` for `If-None-Match` and `If-Modified-Since`, and `immutable` caching for the versioned URL that `static.url(name)` returns (`private` on a mount with `access=`); SVG and XML files carry a sandboxing policy; `Range` is not supported. Public mounts can also be declared as `[[static]]` tables in `hinoki.toml`. On Kiso a public mount without middleware, rate limit or custom error formatter is answered in Rust without Python; a directory over 20,000 files or a missing one stops startup, and `WSGIAdapter` refuses a mount.
> `python/hinoki/http/static.py`, `python/hinoki/project.py`, `crates/bindings/src/staticfiles.rs`, `docs/static-files.md`

- **WebSockets**: `@http.websocket("/path/{param}")` on a function, an `API` method or a `RouteGroup.websocket(...)` declares an action with `access=`, typed `message=` and `reply=` schemas, `subprotocols=`, `origins=`, `max_message_bytes=` and `idle_timeout=`. On Kiso the handshake, framing, ping and pong, limits and bounded queues run in Rust; Granian serves the same actions over ASGI. A same-host `Origin` must use the connection's scheme on both servers, a refused handshake is an ordinary HTTP answer, and the `execution.max_websockets` and `ws_*` settings bound connections. WebSockets over HTTP/2 and `permessage-deflate` are not provided.
> `python/hinoki/websocket.py`, `docs/websockets.md`

- **Middleware**: typed `Middleware` around one action or the whole application, identical on Kiso and Granian, and listed project-wide in `[project] middleware` (the first entry runs outermost).
> `python/hinoki/http/middleware.py`, `docs/middleware.md`

- **CORS per route**: the `cors` settings group sets the application policy, and `cors=http.Cors(origins=(...))` on an action, a `RouteGroup` or `crud(...)` replaces it for those routes; a preflight is answered without running access checks, a transaction or the handler.
> `python/hinoki/http/cors.py`, `docs/web-security.md`

- **Rate limits**: `RateLimit(limit, window)` from `hinoki.ratelimit` counts in a database table shared by every worker and host, or in memory with `MemoryLimits` for development, with `key`, `scope`, `tenant`, `cost`, `on_error` and `headers=True` for `RateLimit-*` headers; a refusal answers `429`. The table belongs to the optional `ratelimit` app (`hinoki.ratelimit_store`) and is never created implicitly. A subclass can override `acheck(context)` or supply its own policy.
> `python/hinoki/ratelimit.py`, `docs/endpoints.md`

- **Declarative `Idempotency-Key`**: `idempotent=Idempotency(...)` on actions, `RouteGroup` and `API` validates `Idempotency-Key`, hashes method, target and body, prevents concurrent duplicate execution (`409` or bounded wait), refuses payload mismatches (`422`), releases claims on 5xx/errors and replays cached responses with `Idempotency-Replayed: true` across `DatabaseIdempotency`, `CacheIdempotency` and `MemoryIdempotency`.
> `python/hinoki/idempotency.py`, `python/hinoki/idempotency_store/`, `docs/idempotency.md`

- **OpenAPI document**: an OpenAPI 3.2 document (3.1 with `docs.openapi_version` or `Hinoki(openapi_version="3.1")`) built from routes, signatures and schemas, with `QUERY` as the `query` operation (`x-query` in 3.1), Swagger UI and ReDoc pages, per-action `tags`, `deprecated`, `operation_id` and `include_in_schema`, and tag descriptions with `Hinoki(tags=[TagMetadata(...)])` (`hinoki.tagmeta`; `name`, `description`, and in 3.2 `summary`, `parent`, `kind` and `externalDocs`, written once each in declaration order; a repeated or invalid tag stops startup). `RouteGroup` and `API` classes take `deprecated=` as the default of their actions, and refuse `operation_id=`. A deprecated action also sends a `Deprecation` header and logs on the `hinoki.deprecated` logger. Component names never collide, and `Decimal` bounds and examples are written as text. Use 3.1 for tools that do not read 3.2 yet.
> `python/hinoki/openapi.py`, `python/hinoki/tagmeta.py`, `python/hinoki/routing.py`, `docs/openapi.md`

- **Branded documentation**: `Hinoki(docs_brand=DocsBrand(...))` or `docs.brand.*` sets `info.title`, `description`, `contact`, `license` and `x-logo` in the OpenAPI document, and the page title, favicon, logo bar, accent colour, font, custom stylesheet and footer of the bundled Swagger UI and ReDoc, without a CDN or a weaker `Content-Security-Policy`. Assets are same-site paths: another origin stops startup, and `hinoki check` reports a brand file nothing serves. Without a brand the pages and the document are unchanged.
> `python/hinoki/docsui/brand.py`, `python/hinoki/settings.py`, `docs/openapi.md`

#### 🧩 Schemas

- **`Schema` classes**: strict, typed declarations of the data that crosses the API boundary, with scalar types (enums, literals, dates, decimals, bytes, addresses, `Secret`, paths), collections, unions, discriminated unions, `hinoki.schema.JsonValue` (any JSON value, checked), `TypedDict` and dataclasses. Fields live in `__slots__` (a class combining two field-declaring bases sets `slots=False`, and `Schema` does not mix with `abc.ABC` or `Protocol` bases); plain schemas construct, validate, replace, dump, copy and decode a JSON body in one Rust pass, and `Schema.validate_json(raw)` exposes that pass. A field may be named like a class method (`fields`, `specs`, `validate`...), which stays callable on the class; the names of instance methods (`dump`, `replace`, `to_dict`) are refused with the alias to write instead. `Unset` is a single-member `Enum`, so `is not UNSET` narrows `T | Unset` fields natively in type checkers. `JsonObject` (`dict[str, JsonSerializable]`) types a JSON object whose keys are decided at runtime and whose values are any type `JSONRenderer` serializes natively, accepted by the response check and the `HNK-API-002` and `HNK-SCH-001` rules and rendered natively as compact UTF-8 JSON.
> `python/hinoki/schema/`, `docs/schemas.md`, `docs/schema-types.md`, `docs/schema-collections.md`

- **Validation**: `Field(...)` constraints, `field_normalize`, `field_check`, `object_check`, `before_validate` and `computed_field`, with structured problems that never echo the input. `SchemaConfig(coerce=Coerce.LAX)` reads loose input such as `"5"` as `5` from a fixed table; strict is the default.
> `python/hinoki/schemaconfig.py`, `docs/schema-validation.md`

- **Schemas from models**: `@derive(Model, only=(...))` builds a `Schema` from a model and `Out.from_model(row)` converts a row; `aget_as`, `aproject` and `apaginate_as` project rows straight to JSON in Rust, and `aget_as` results work with `dataclasses.asdict` and `dataclasses.replace`.
> `python/hinoki/derive.py`, `python/hinoki/orm/projection.py`, `docs/model-schemas.md`

- **One `Secret` type**: `Secret` (from `hinoki.schema`, also `settings.Secret`) holds secrets in schemas, settings and keys; `reveal()` reads it, and `repr`, `str`, `dump()` and responses show `**********`.
> `python/hinoki/fields.py`, `docs/schema-types.md`

#### 🗄️ Models, ORM and migrations

- **Databases**: SQLite (the development default), PostgreSQL, MySQL and MariaDB, with SQL compiled and executed in Rust, a pool of at most 10 connections by default (`database.max_size`), TLS options per backend and a warning for a remote PostgreSQL URL without `sslmode`. The SQLite writer-lock wait follows `Database.connect(wait=...)`, MySQL `TIME` columns read as ISO text, and a `datetime` field reads SQLite text without an offset (`YYYY-MM-DD HH:MM:SS[.fraction]`, as `CURRENT_TIMESTAMP` writes it) as UTC over a `TIMESTAMP`, `DATETIME` or `TEXT` column, in models, relations and generated CRUD endpoints, and refuses other text that is not RFC 3339 without echoing it; a `str` field over a `text` column keeps the text, and `check --live` and `migrations adopt` accept a SQLite `text` column for a `datetime` field. SQLite reads legacy integer values into `Decimal` exactly, and `check --live` checks decimal storage for TEXT affinity.
> `python/hinoki/db.py`, `docs/databases.md`

- **Models and queries**: models with typed columns, primary keys, write-time validators, option decorators (indexes, uniqueness, default order, update timestamps), lifecycle hooks with instance state and after-commit callbacks, query sets with filters, `select_related`, `prefetch_related` and `abulk_*` writes in one transaction each. A `hinoki.schema.JsonValue` column holds any JSON value (object, array, string, number, boolean or null), checked on write and compared by `=`, `__ne`, `__in`, `__not_in` and `__isnull` (only `__isnull` on MySQL and MariaDB); `dict` and `list` columns return the stored JSON without checking its kind. `def` hooks (`before_save`, `before_create`, `after_create`, `after_save`) run off the event loop, so blocking model, transaction, cache and client calls work in them and join the write's transaction, a hooked write made by a hook is a savepoint, and each `def` hook costs a thread hand-off (an `async def` hook runs on the loop). A column or method that would hide something a `Model` uses internally raises `RegistrationError` when the class is defined. Under mypy strict, `acreate`, `create`, `aupdate` and `update` accept an unpacked `dict[str, str]` or `dict[str, object]`; for the two updates the result is then the model or `int` unless the call passes `returning=True`.
> `python/hinoki/orm/`, `python/hinoki/runtime/hookthreads.py`, `docs/models.md`, `docs/model-options.md`, `docs/model-hooks.md`, `docs/queries.md`, `docs/typing.md`

- **Row locks**: `QuerySet.for_update(nowait=..., skip_locked=...)` locks the rows a read returns inside a transaction (`FOR UPDATE OF` on PostgreSQL, `FOR UPDATE` on MySQL and MariaDB, the SQLite transaction's own write lock), and `hinoki.db.LockNotAvailable` reports a lock that `nowait` could not take.
> `python/hinoki/orm/queryset.py`, `crates/orm/src/query.rs`, `docs/queries.md`, `docs/transactions.md`

- **Update expressions**: `F("column") + n` and `F("column") - n` in queryset and primary-key updates compute the new value in the database in one statement; field checks of the written column run on the new rows before the write commits.
> `python/hinoki/orm/expressions.py`, `python/hinoki/orm/queryset.py`, `docs/queries.md`

- **Exclusions**: `exclude(...)` returns the rows a `filter(...)` with the same conditions does not, `NULL` ones included, and `__not_in` compiles to `NOT IN`.
> `python/hinoki/orm/queryset.py`, `crates/orm/src/query.rs`, `docs/queries.md`

- **Boolean `Q` filters, upserts and typed aggregations**: `Q(...)` composes `&`, `|` and `~` filter trees in Rust; `Model.aupsert`/`upsert` and `abulk_upsert`/`bulk_upsert` compile dialect-specific conflict handling (`ON CONFLICT` / `ON DUPLICATE KEY UPDATE`); and `QuerySet.asum`, `aavg`, `amin`, `amax`, `aaggregate` and `group_by(...)` return typed scalar or dictionary results without partial models. `Count(column, distinct=True)` counts distinct values, and `group_by` also takes a column across one forward relation, `TruncDay(column, tz=None)` (`date` under `<column>__day`) or `TruncHour(column, tz=None)` (aware `datetime` under `<column>__hour`), in UTC on every database or any named IANA `ZoneInfo` on PostgreSQL with local wall-clock DST semantics. `TruncDay(column, tz=...)` and `TruncHour(column, tz=...)` group a `datetime` column by local day or hour in a named IANA zone on PostgreSQL (SQLite, MySQL and MariaDB accept UTC only).
> `python/hinoki/orm/expressions.py`, `python/hinoki/orm/queryset.py`, `python/hinoki/orm/model.py`, `crates/orm/src/query.rs`, `docs/queries.md`

- **Lifecycle utilities**: compose `UUIDModel`, `TimestampedModel` and `SoftDeleteModel`; declare `uuid_pk()` (UUIDv4, or `version=7`) and `urlsafe_token()` columns; `hinoki.utils.uuid7` is `uuid.uuid7` on Python 3.14 and Rust-backed before. `@db.soft_delete()` hides deleted rows from default queries (`with_deleted()` and `only_deleted()` are explicit), `@db.track_status(...)` records status changes, and instances expose `previous()` and `changed_fields`.
> `python/hinoki/orm/model.py`, `python/hinoki/utils.py`, `docs/models.md`, `docs/utilities.md`

- **Relations**: foreign keys, one-to-one, and `foreign_key(..., enforce="python")` to apply `CASCADE`, `SET_NULL` and `RESTRICT` in the ORM inside a transaction, bounded in depth and rows (`ProtectedError` and `CascadeTooLarge` answer `409`). `OnDelete.PROTECT` refuses a delete even when the referencing row would be removed by it, and the row bound of a cascade is set per model (`__max_cascade_rows__`) or per call (`adelete(max_cascade_rows=...)`).
> `python/hinoki/orm/cascade.py`, `docs/relations.md`

- **Many-to-many**: `tags: ClassVar[ManyToMany[Tag]] = many_to_many(Tag)` generates and migrates a bridge table and gives the owner `aadd`, `aremove`, `aset`, `alist`, `acount` and `aexists`, bounded by `max_items` and scoped with `within=`, plus `tags__name` filters and `prefetch_related("tags")` in one query per chunk.
> `python/hinoki/orm/links.py`, `docs/relations.md`

- **Transactions**: `atomic=True` on an action and `db.atomic` as a block or decorator, sync and async; a transaction rolls back before an HTTP error is sent, and `current_database().after_commit(callback, *, on_error=...)` runs work after the commit with an optional sync or async error observer. `atomic=db.NoTransaction("reason")` records why an action holds no transaction, satisfies `HNK-TXN-001` and is listed by `hinoki check`.
> `python/hinoki/db.py`, `docs/transactions.md`

- **Migrations**: file-based migrations per app, planned, reviewed and applied with `hinoki migrations plan|status|apply|sql`, never at startup (`plan --dialect {postgres,sqlite,mysql,mariadb}` selects a target SQL dialect offline without resolving a database URL; a migration may add `NNNN-name.<dialect>.sql` beside `NNNN-name.sql`, which `apply` runs instead on that dialect, MySQL's file also serving MariaDB). `hinoki migrations adopt APP` records an existing PostgreSQL or SQLite database as a baseline, `hinoki db introspect` prints models for its tables (a recognised database default such as `now()`, `gen_random_uuid()` or a text, boolean or integer literal of up to 18 digits becomes the application default, so a database whose defaults are all recognised round-trips through `check --live` and `HNK-DB-004` clean; a default on a foreign key column, a PostgreSQL `character(N)` default and an integer of 19 digits or more stay comments, and a column named like a name the generated source reads, such as `str` or `field`, is omitted with a note), and `hinoki check --live` reports drift between models and the live schema through rule `HNK-DB-003` and, when the rule set lists the opt-in `HNK-DB-004`, the columns whose default or generated value Hinoki never uses; all three only read the database.
  SQLite introspection accepts absolute file URLs and reports unreadable schemas as CLI errors.
> `python/hinoki/orm/migrations.py`, `python/hinoki/orm/migrator.py`, `python/hinoki/cli/adopt.py`, `docs/migrations.md`, `docs/cli.md`

#### 🏗️ CRUD

- **Generated CRUD**: `crud(...)` and the `@crud(...)` class form generate `list`, `retrieve`, `create`, `update` and `delete` actions from a model; `omit=` skips any of them, `detail=`, `item_name=` and `operation_ids=` shape them, `stable_order=False` drops the primary-key tie-breaker, and a class can inherit helpers and extra routes from `API` bases. Hooks (`get_queryset`, `filter_queryset`, `written_queryset`, `store`, `change`, `remove`) can take a typed `Caller[User]`, and `assign=` accepts `from_user("attr")`. `errors=CrudErrors(...)` gives one resource its own status and code for the duplicate, validation, not-found and foreign-key answers (a class or a function per kind, 4xx only, after rollback); the mapped classes are documented in OpenAPI, and mapping `validation` moves `create` and `update` to the Python lane (`crud_validation_errors`). `update_method="PUT"` serves the generated update on `PUT`. `input_errors=InputErrors(defer=...)` makes the generated update check those body constraints after the access policy and the row lookup (a refused user or a foreign row answers first, while structural errors still answer `422` first) and hands the `change` hook the checked values; it moves `create` and `update` to the Python lane (`input_errors`) and cannot be combined with `CrudErrors(validation=...)`. A base class can supply a hook, two unrelated bases declaring the same hook are a `RegistrationError`, and `hinoki doctor --action` names the class that supplied the schemas, access, query and each hook in text and JSON.
> `python/hinoki/resources.py`, `docs/crud.md`

- **Access and row scope**: `CrudAccess` sets a policy per action, and a protected `@crud` class requires an explicit `access=` on its handwritten actions. `RowScope.by(...)`, `RowScope.by_claim(...)` and `RowScope.by_caller(...)` with `scope=` apply a mandatory row boundary to every generated action and assign the scope column on create; `owner=` constrains writes and warns when reads stay unscoped. `owned_by(Model, column)` names the common case, the rows owned by the calling principal: it picks `RowScope.by_caller`, `by_claim` (`claim=`) or `by` (`key=`) and answers `404` for a foreign row, identical to a missing one. `owned_by(...)` and `RowScope` accept a path of one or two forward relations (`"remote__user_id"`) as a mandatory boundary on reads, writes, links and `for_caller`.
> `python/hinoki/resources.py`, `docs/crud.md`

- **Filter, order and search**: `filters=` takes a `FilterSet` with `Eq`, `In`, `Range`, `.null`, `Search` and an `ordering` allow-list; values are checked in Rust, anything undeclared is a `422` that never echoes the value, filters can only narrow `get_queryset`, cursors are bound to the filters, and OpenAPI lists typed parameters. `FilterParam` renames a parameter and `extra="ignore"` ignores unknown keys.
> `python/hinoki/filters.py`, `docs/crud.md`

- **Many-to-many fields**: generated CRUD reads and writes a relation as a `<field>_ids` set; `links=` with `all_rows(Tag)`, `own_rows(Tag, column)` or a scope is required, an out-of-scope id answers like a missing one, and a write replaces the set in one transaction.
> `python/hinoki/resources.py`, `docs/crud.md`

#### 🔐 Authentication and security

- **Providers and `Access` policies**: providers (`HeaderAuth`, `APIKeyAuth`, `BearerAuth`, `JWTAuth`, `ClaimsJWTAuth`, `SessionAuth` or your own `BaseAuth`) resolve a `Caller`, and reusable `Access` policies check permissions. `AnyOf(...)`, or a list in `Access(auth=[...])`, tries 1 to 8 providers in order with one `401` challenge. `Public("reason")` makes an action public on purpose, and `hinoki check` lists every public action with its reason. `Access(user=...)` and `lookup_user(...)` load the application's user once per request for a verified caller, on both lanes, and answer `403` with `unknown_user` when there is none; `Access(user=..., user_timing="after_binding")` defers user resolution until after path, query and body binding so malformed inputs still fail with `422`. `JWTAuth` and `ClaimsJWTAuth` subclasses whose `resolve_claims` accepts a second argument receive the request's `Credentials` (`None` outside a request).
> `python/hinoki/auth.py`, `python/hinoki/resources.py`, `docs/authentication.md`, `docs/user-resolution.md`

- **Cookie credentials**: a provider that reads a cookie requires an `Origin` or `Sec-Fetch-Site` same-origin signal on unsafe methods.
> `python/hinoki/auth.py`, `docs/authentication.md`

- **Sessions and CSRF**: server-side sessions with memory and database stores, cookie lifecycle and CSRF checks; `SessionSettings.csrf_secret`, `AdminSettings.secret` and `Csrf` accept a key ring (`tuple[Secret, ...]`, active key first) for rotation.
> `python/hinoki/sessions.py`, `docs/sessions.md`

- **Asymmetric JWT verification**: `JWTAuth` and `ClaimsJWTAuth` verify `RS256` (2048 to 8192-bit keys) and `ES256` tokens from public keys given as JWK (`JWTKey.from_jwk`, `public_jwk()`), and an unmodified `ClaimsJWTAuth` with these keys is authenticated by Rust.
> `python/hinoki/crypto.py`, `crates/bindings/src/jwt.rs`, `crates/bindings/src/jwk.rs`, `docs/authentication.md`

- **Keys from JWKS endpoints**: `JWKSSource` fetches and caches a JWKS with the application's `HTTPClient` (TTL, at most one fetch per refresh interval whatever the `kid`, bounded size, cached keys during an outage, `503 auth_unavailable` without usable keys), `JWKSCache` keeps per-issuer sources under a fetch budget, and a `keys_for` hook picks keys per token from its unverified header and claims (`UnverifiedToken`).
> `python/hinoki/crypto.py`, `docs/authentication.md`

- **Passwords and tokens**: `PasswordHasher` with `hash` and `ahash`, `verify` and `averify` and `needs_rehash`, `JWTKey` and `KeySet` key sets and `random_token`.
> `python/hinoki/crypto.py`, `docs/authentication.md`

- **Hosts, proxies and HTTPS**: `allowed_hosts` restricts the answered hosts. With the default `*`, an application with an admin or a WebSocket route refuses to start unless `debug` is on, and then answers loopback hosts only. `server.trusted_proxies` and `server.trust_forwarded_host` read forwarded headers from trusted peers only, and `server.forwarded_headers = "forwarded"` reads the RFC 7239 `Forwarded` header (`proto=`, `for=`, `host=`, strict syntax, the element written by the outermost trusted proxy) instead of `X-Forwarded-*`, answering `400 bad_forwarded` to an unacceptable one from a trusted peer, and the `security` group adds browser headers, HSTS and an opt-in `308` HTTPS redirect. Paths with a NUL byte or a dot segment and repeated `Host` headers are refused. A `GET` action declared `check_host=False` answers any single `Host` on its exact literal path (for load-balancer and orchestrator probes), without an HTTPS redirect for a host outside the list, while other methods, CORS preflights and upgrades on that path still answer `400`; `hinoki check` and `hinoki routes` list such actions. `security.frame_options` set to `None` sends no `X-Frame-Options` on any answer, those before routing included. A `GET` action declared `security_headers=False` answers without `X-Frame-Options` and `Referrer-Policy` (`X-Content-Type-Options` and HSTS stay) and one declared `request_id=False` answers without the request-id header, on Kiso, ASGI and WSGI once the action is chosen; `hinoki check` and `hinoki routes` list them. `security.excluded_headers`, `Mount(..., excluded_security_headers=...)` and `security.status_exclusions` with `security.status_excluded_headers` leave chosen security headers (`SecurityHeader`) out of every answer, one Mount or chosen statuses such as the early `400 disallowed_host`; the nearest scope wins and Kiso and ASGI answer alike. `security.host_refusal_excluded_headers` removes chosen security headers from the disallowed-host 400 only.
> `python/hinoki/runtime/proxy.py`, `python/hinoki/routing.py`, `python/hinoki/runtime/pipeline.py`, `crates/bindings/src/server/routes.rs`, `crates/bindings/src/server/core.rs`, `crates/kiso/src/headers.rs`, `docs/web-security.md`

#### 📮 Cache, events, email, storage and HTTP clients

- **Redis module**: `RedisModule` owns one bounded Redis pool per worker in its lifespan (no import-time I/O, a `Secret` URL, event-loop affinity, closed on shutdown, `startup_check="none"` or `"ping"`, or built from a `redis: settings.RedisSettings` group with `url`, `pool_size`, `timeout` and `startup_check` through `RedisModule.from_settings`) and provides the `Redis` resource, whose `cache` is a `RedisCache` for typed `HashRecord` and `ValueRecord` commands. `RedisSessionStore` shares sessions across workers and hosts (atomic Lua writes, native expiry, revocation tombstones, `delete_by_subject`) and always fails closed with `SessionUnavailable`; `RedisRateLimit` (`RedisLimits`) shares one exact GCRA budget counted in Rust, with `on_error="closed"` or `"open"` while Redis is unavailable. Neither changes a handler signature. Redis Cluster and Sentinel are not supported.
> `python/hinoki/redis.py`, `python/hinoki/settings.py`, `python/hinoki/sessions.py`, `python/hinoki/ratelimit.py`, `crates/bindings/src/ratelimit.rs`, `crates/ratelimit/src/store.rs`, `docs/redis.md`
- **Cache**: `MemoryCache` (per worker), `DatabaseCache` (shared) and `RedisCache` (a Rust RESP2 client that never pickles values) behind one `Cache` API with `aget`/`get`, `aset`/`set`, `pop`, hash fields, `ttl` and `ping`; `HashRecord` and `ValueRecord` give typed records, `ValueRecord[Profile]` storing the `Schema` its type argument names (`HashRecord.update` on Redis is one atomic `EVAL`, so the Redis user needs that command), and a `cache: settings.CacheSettings` field installs `CacheModule`. `aupdate_bytes` is an atomic read-modify-write with bounded retries on every backend, and `RedisCache.apublish` sends a message on a channel. `Cache.namespace(..., max_value_bytes=...)` and per-call `max_value_bytes=` overrides bound reads and writes within each backend's hard ceiling (inherited by nested namespaces), and cache failures distinguish `CacheUnavailable` (503, with typed `cause`) from `CacheCommandError` (500, with sanitized `kind`) without leaking keys, payloads or credentials. `CacheUnavailable.reply_code` and `CacheCommandError.reply_code` carry the Redis reply word (`CacheReplyCode`: `LOADING`, `BUSY`, `MASTERDOWN`, `TRYAGAIN`, `CLUSTERDOWN`, `WRONGPASS`, `NOAUTH`, ...) and never keys, payloads or secrets, and `MAX_REDIS_VALUE_BYTES` (`16_777_152`) is the public hard value ceiling.
> `python/hinoki/cache.py`, `crates/bindings/src/resp.rs`, `docs/cache.md`, `docs/reference/cache.md`

- **File storage**: `MemoryFileStorage` and `LocalFileStorage` behind `FileStorage` (`asave`/`save`, `aread`/`read`, `aexists`/`exists`, `adelete`/`delete`), bounded, with opaque keys and streamed downloads.
> `python/hinoki/storage.py`, `docs/storage.md`

- **S3-compatible file storage**: `S3FileStorage` stores files in AWS S3 or MinIO behind the `FileStorage` API (sync and async twins), with an own SigV4 signer over Hinoki's HTTP client (no new dependency), path-style, virtual-hosted and dualstack addressing, unambiguous path-prefixed `endpoint` URLs, `adelete_object`/`delete_object` single-request deletes, multipart and bounded streaming uploads, object listing/head/copy/batch-delete/tagging/versioning and bucket admin, SSE/ACL/storage-class/SHA-256 checksum options, presigned GET/PUT/HEAD/DELETE URLs and presigned POST policies (with `field_casing` and `content_type_mode` options), bounded standard retries with jitter, a lazy refreshable credential chain (static, env/`*_FILE`, profile, container, IMDSv2, OIDC web identity, STS `AssumeRole`), and typed `StoredFileNotFound`, `StorageAccessDenied` and `StorageUnavailable` errors that never carry a key, URL or credential.
> `python/hinoki/s3.py`, `python/hinoki/s3_credentials.py`, `python/hinoki/s3_helpers.py`, `python/hinoki/s3_retry.py`, `python/hinoki/s3_signing.py`, `python/hinoki/s3_types.py`, `docs/storage-s3.md`, `docs/adr/0013-s3-storage-own-sigv4.md`

- **Typed events**: `events.Handlers` registers `in_transaction` handlers (they can roll the writer's transaction back) and `after_commit` handlers by event class, with timeouts and bounds from the `events` settings. Model writes and generated CRUD emit `Created`, `Updated` and `Deleted`; refused requests emit `AuthRejected` and `RateLimited` without credentials or paths. Delivery stays in one worker, with no queue or retry, and `hinoki events` lists the handlers.
> `python/hinoki/events.py`, `docs/events.md`

- **Persistent jobs and transactional outbox**: `Job[Schema]` in `hinoki.jobs` validates and enqueues typed jobs inside the caller's database transaction (`aenqueue`/`enqueue`), supports `idempotency_key` deduplication, delayed `available_at`, W3C `traceparent` propagation, `FOR UPDATE SKIP LOCKED` claiming in `DatabaseJobBackend`, exponential backoff retries, per-job timeouts, dead-letter state and `hinoki worker` sharing the application lifespan. `MemoryJobBackend` selects the next ready job without sorting the candidate queue and accepts `max_completed=` to bound retained completed records.
> `python/hinoki/jobs.py`, `python/hinoki/jobs_store/`, `python/hinoki/cli/worker.py`, `docs/jobs.md`

- **Send email**: an `email: settings.EmailSettings` field opens one `Mailer` per worker; `mail.send(...)` (blocking) and `mail.asend(...)` deliver over SMTP with TLS, authentication, a bounded pool and retries, or use the `console` and `memory` backends. Messages can carry attachments and `mail.InlineImage` parts; failures are `EmailError` with `kind` and `possibly_sent` and never contain addresses, bodies or passwords. Plain sends have no queue and no guaranteed delivery.
> `python/hinoki/mail.py`, `docs/email.md`

- **Durable email queue**: `EmailQueue` in `hinoki.mailqueue` writes a message into the `hinoki_email_outbox` table inside the caller's transaction (a rollback drops it) with an `idempotency_key`, a delay and a bounded size; `hinoki mail worker` claims messages with a lease (`FOR UPDATE SKIP LOCKED` where supported, stale-lease reclaim), delivers them with bounded concurrency and send timeouts, retries with exponential backoff up to `max_attempts`, moves permanent failures and exhausted messages to a `dead` state, and drains on `SIGTERM`. Delivery is at least once: a worker killed after the server accepted a message and before the acknowledgement causes a duplicate, marked `possibly_sent` (`possibly_sent="hold"` dead-letters such messages instead). `hinoki mail queue stats|dead|requeue` and `EmailQueue.astats` show the state; an explicit `mailqueue` migration creates the table, with `message_json` as `LONGTEXT` on MySQL and MariaDB.
> `python/hinoki/mailqueue.py`, `python/hinoki/mailqueue_store/`, `python/hinoki/cli/mailqueue.py`, `docs/email-queue.md`, `docs/adr/0014-durable-email-queue.md`

- **Long text columns**: `field(long_text=True)` on a `str` stores more than 64 KiB: `LONGTEXT` on MySQL and MariaDB, `text` on PostgreSQL and SQLite; the migration state records the logical type `longtext`.
> `python/hinoki/orm/model.py`, `python/hinoki/orm/migrations.py`, `crates/bindings/src/migrations.rs`, `docs/models.md`

- **Email templates**: `mail.Template` renders a subject, HTML and text from a small fixed language (values, `if`, `for`, comments) with a single-level `mail.Layout`, from TOML with per-locale variants, rendered and escaped in Rust; a template with a `Schema` context is checked when a worker starts. `hinoki mail check` and `hinoki mail preview NAME [--locale ...]` work without sending, and rule `HNK-MAIL-001` checks templates in `hinoki check`.
> `python/hinoki/mail.py`, `docs/email-templates.md`

- **HTTP clients**: `HTTPClient` in `hinoki.http.clients` is a pooling HTTP/1.1 client in Rust with mandatory timeouts covering the whole call, bounded retries, opt-in redirects that drop credentials across origins, SSRF address filtering that blocks resolved loopback, private, link-local/metadata and other non-public addresses by default (`allow_private_addresses=False`, checked on every request and redirect hop), `TLS` with client certificates, secret redaction, mapping of failed calls to application errors, a validated `host=` header, `ClientResponse.header_items` with repeated headers kept, `RequestOptions` typing and runtime rejection of unknown request keyword arguments (`TypeError`), and `HTTPClient.fake(...)`; `ClientsModule` closes the clients.
> `python/hinoki/http/clients.py`, `docs/http-clients.md`

- **W3C tracing**: strict Rust `traceparent` and bounded `tracestate` parsing and generation across Kiso access logs, the request pipeline, ORM query spans (never recording parameter values) and outbound `HTTPClient` calls, with bounded async span export through `TracingModule`; without a module the trace context is created lazily, on the first `current_trace()`, so a request that never reads it does no tracing work.
> `crates/kiso/src/trace.rs`, `python/hinoki/tracing.py`, `docs/tracing.md`

#### ⚙️ Server, serving and performance behaviour

- **Kiso, Granian and WSGI**: `hinoki dev` (with reload on Python, configuration, template and theme asset changes, including the directories of the configured `[ui] theme` and `[admin] theme` outside the project and the themes they extend, located without importing anything, and a printed docs URL) and `hinoki serve` run Kiso, Hinoki's Rust HTTP/1.1 server with optional TLS and, over TLS, HTTP/2 (`server.http2`), an access log and bounded execution; `--server granian` and any ASGI server also work, and `hinoki.wsgi.WSGIAdapter` wraps the application for WSGI servers.
> `python/hinoki/serve.py`, `docs/serving.md`, `docs/kiso.md`

- **Native lanes**: on Kiso, an `async def` handler provably limited to ORM reads and stock writes is driven from Rust without an asyncio task (a route whose provider or rate limit policy has an `async def` hook outside that limit starts in an asyncio task, so `asyncio.timeout` and the current task work there), and eligible generated CRUD actions run their SQL and transaction in Rust; every other route uses the Python lane with the same answers, and `hinoki routes --lanes` names the lane and the reason for every route, in plain words with the change that would move it and, for a handler the lane cannot prove, the file and line. `hinoki routes --output FILE` writes an opt-in lane snapshot, and `hinoki routes --check FILE` or `hinoki check --lanes-against FILE` warn when a route leaves the native lane. `hinoki doctor` summarizes the routes by lane, and the development MCP action tools return the same lane fields as `hinoki routes --format json`.
> `python/hinoki/runtime/`, `docs/kiso.md`

- **Reload on `SIGHUP`**: `kill -HUP` on the `hinoki serve` supervisor replaces workers one at a time on the same socket, keeping the old ones if a new one fails to start (`server.sighup = "stop"` turns it off).
> `python/hinoki/runtime/supervisor.py`, `docs/kiso.md`

- **Response compression**: Kiso can compress bodies with brotli or gzip (`compression.enabled`, off by default), with negotiation, `Vary`, size and type rules, stream flushing and a bound on concurrent compressions.
> `python/hinoki/settings.py`, `docs/compression.md`

- **Prometheus metrics**: Kiso can serve request, event-handler, email and rate-limit metrics from a dedicated listener (`metrics.listen`, off by default; `metrics.allow` or `metrics.token` off the loopback), with one series per worker.
> `python/hinoki/settings.py`, `docs/metrics.md`

#### 🤖 CLI, AI and MCP

- **Project commands**: `hinoki new` creates a project and asks for a first app (`--app NAME`, `--no-app`), agent files (`--agent-files`) and a development MCP config (`--mcp`, `--no-mcp`); `hinoki app create|add|list`, `hinoki shell` with top-level `await`, `hinoki manage`, `hinoki completion`, `hinoki version` and `hinoki doctor` (including `--action METHOD:/path` for single-action effective policy — `access`, `user_timing`, `no_transaction_reason`, `head`, `cors`, `idempotent`, `rate_limit`, `middleware_count` — lane inspection shared with MCP `explain_action`, and `application.admin_scope` warnings when a `RowScope`-protected `crud(...)` model is registered in `Admin` without a row scope or `queryset()` override) cover the rest. On a colour terminal, `hinoki new`, `hinoki app create`, the shell and Kiso open with a banner of aligned key and value rows.
> `python/hinoki/cli/`, `docs/cli.md`, `docs/new-project.md`

- **Rules and checks**: `hinoki.rules` declares typed promises about an application (`Actions`, `Transactions`, `Schemas`, `Models`, `Imports`) checked by `hinoki check` with a stable ID, a location and an explanation, waivable in `hinoki-rules.toml`; `--live` adds the live-schema rule and `--allow-effects` the email template rule.
> `python/hinoki/rules.py`, `docs/rules.md`, `docs/inspect.md`

- **Inspect an application**: `hinoki routes` (access policy and lane per route), `hinoki settings` (sources, secrets redacted), `hinoki openapi` (print, write or `--breaking-against` a baseline) and `hinoki llms`, which writes the API as llms.txt Markdown; `Hinoki(llms_url="/llms.txt")` or `docs.llms_url` serves it.
> `python/hinoki/cli/`, `docs/inspect.md`, `docs/openapi.md`

- **MCP for agents**: `hinoki mcp` describes a project to a coding agent and runs requests against it only with `--scenarios`; `expose_as_mcp()` serves selected actions as tools to a remote MCP client; `hinoki skills` writes optional agent skills, and the generated `AGENTS.md` points at the docs' `llms.txt`.
> `python/hinoki/ai/`, `docs/dev-mcp.md`, `docs/app-mcp.md`, `docs/ai-workflow.md`

- **Debug and contract tools**: `hinoki explain` and `hinoki.journal` (an opt-in, bounded request journal for the test clients, which also lists each request guard with its verdict and each Redis call with its masked key, outcome, size and TTL, so a commit, an external call and its failure can be read in order) explain a request or an error code and write a request as a pytest case with `--as-test` (keeping `Host`, cookie names and tenant headers, and `--check module:function` calling the project's own assertions on the reply); `hinoki diff-contract` compares two OpenAPI documents and optionally live GET answers (with `--header NAME=VALUE` for Host, cookie or tenant context), with an allowlist and a nonzero exit on unapproved differences; `hinoki check --suggest` prints the mechanical fixes as a unified diff and `--fix` applies them; the development MCP server adds `run_check`, `run_doctor` and, with `hinoki mcp --tests`, `run_tests`, which return only failures; the Python examples in `docs/` run as tests.
> `python/hinoki/journal.py`, `python/hinoki/cli/explain.py`, `python/hinoki/cli/diffcontract.py`, `python/hinoki/cli/checkfix.py`, `docs/explain.md`, `docs/diff-contract.md`

#### 🛠️ Admin

- **UI pages and components**: `hinoki.ui` holds the read-only blocks the admin uses (`Section`, `Text`, `Notice`, `Table`, `Details`, `Stats`, `Chart`, `Link`) and renders whole pages: a handler returns a `ui.Page` and a `ui.PageRenderer` included in the application sends a themed HTML document with a strict `Content-Security-Policy` and `Cache-Control: no-store`, serves its own stylesheet, and answers other statuses through `respond(page, status=...)`; errors keep the JSON contract. A renderer can add response headers with `Renderer.response_headers`. `ui.Component` defines your own block as a keyword-only `Schema`, validated when it is built, with an inline template, a module-relative `.html` file name or `ui.Template.file` and conditional rendering over its fields (a class decorated with `@dataclasses.dataclass(frozen=True)` keeps working positionally); its block fields (`ui.Block`, `ui.Children` and sequences of blocks) make it Python-only, so `validate` and routes that read or return it refuse it; `hinoki.toml` `[[apps]] components`, module-level discovery and `hinoki check` load it, and its template is refused at startup wherever escaping cannot protect a value (script, style, event handlers, unquoted or name positions, unsafe URL layouts), with URL values checked when rendered. Components render in ui pages and admin pages alike.
> `python/hinoki/ui/`, `python/hinoki/renderers.py`, `crates/bindings/src/uitemplate.rs`, `docs/ui-pages.md`, `docs/ui-components.md`

- **Page templates and template-only components**: pages and components share one template language in the `{% %}` family (`{{ value }}`, `if`/`elif`/`else` with `not`, `for`/`empty` with `loop.index`, `loop.first` and `loop.last`, comments, and components called with `{% use Name ... /%}` or `{% use Name %}...{% enduse %}` with named `{% section %}`s). A file `components/Name.html` in the app's templates directory (`[ui] templates` in `hinoki.toml`) or in a renderer's own directory (`ui.PageRenderer(templates=...)`) is a component whose parameters are inferred from the template; `ui.use("Name", **values)` places it from Python as a block, in ui pages and admin pages alike. Every template is compiled and every call site checked when a worker starts and by `hinoki check`, with the file, line and column of each problem; `ui.use` names are checked against the prepared renderers when it is called.
> `python/hinoki/ui/uses.py`, `python/hinoki/ui/templates.py`, `crates/template/src/page/`, `docs/templates.md`

- `hinoki.ui` pages and blocks: `ui.Page` supports separate `head_title`, `heading=False`, `body_class`, compact conditional blocks (`None`/`False` skipped in `ui.Page` and `ui.Section`), and opt-in `inline_scripts` with per-page cryptographic CSP nonces; `Text`, `Notice`, `Table`, `Details`, `Stats`, `Section` and `Link` accept `css_class` and safe `attrs` (`id`, `role`, `title`, `lang`, `dir`, `tabindex`, `data-*`, `aria-*`); `ui.Link` supports `mailto:` and `tel:` schemes.

- `ui.PageRenderer` adds `icons` (`"all"`, `"used"`, `"none"`), `minimal=True` for lean standalone pages, `fragment()` / `respond_fragment()` for HTML partials, `reload()` for in-process template reloading, and startup `check_uses=` (plus `ui.check_uses(target, renderer)`) for deterministic `ui.use(...)` verification.

- Page templates support `{% if x is none %}` and `{% if x is not none %}` (and `elif`), distinguishing `None` from falsy values such as `0` and `""` while guarding non-`None` branches for parameter inference.

- **Admin staging shared between workers and typed outcomes**: `Admin(stage_dir=...)` (or the `admin.stage_dir`, `admin.stage_max_entries` and `admin.stage_max_bytes` settings) stages the form and uploads of a confirmed action in a directory shared by workers, so the preview can run on one worker and the confirmation on another, with an atomic single-use claim, the confirmation's ten-minute TTL, `stage_max_entries` and `stage_max_bytes` limits, account and permission checks in both requests, and cleanup of expired, cancelled and abandoned files. `Redirect(outcome=admin.ActionOutcome(...))` keeps counts and per-row problems (`admin.RowIssue`) for the account that ran an action and shows them on the page the redirect lands on, on any worker.
> `python/hinoki/admin/`, `docs/admin-customize.md`

- **Admin pages**: `hinoki.admin` ships in `hinoki-api` and is mounted explicitly (`Mount("/admin", site)`) with its own users, migrations, sign-in page and per-model permissions. `ModelAdmin.scope` accepts a `RowScope` applied automatically in `queryset()` and enforced by `can()`. Forms cover `date`, `time`, `Decimal`, `Enum`, foreign keys and many-to-many fields, lists have search, sorting (`sort_fields` maps shown columns to own columns), tabs, bulk actions (`@admin.action(..., notices=...)` fills `{count}` in declared completion notices) and page sizes from 1 to 500 rows, `ModelAdmin.export = True` adds a key-paged CSV download (`GET /{model}/export.csv`, secret and excluded columns omitted, `display_for` and `spreadsheet_text` applied), `autocomplete_fields` keeps large foreign keys as bounded selects narrowed by `?q_<field>=`, `Admin(dashboard_stats=...)` (1–24, default `6`) bounds dashboard `Stat` cards, soft-deleted rows can be restored, and related-row fields respect the target admin's scope and the user's permissions. `AdminAccounts(hasher=...)` takes a `PasswordHasher` subclass that verifies legacy hashes and upgrades them to Argon2id at sign-in (`needs_rehash`). `columns` and `search` can name a column across a foreign key (`reseller__name`), read through the related model's admin. `ModelAdmin.display_for` shows a list cell by caller, and a row's title follows what `display` shows. Model forms save empty text for the columns in `blank`, edit the JSON columns in `json_fields`, and `buttons()` adds action buttons to a row's page. `inlines` edits child rows on the parent's page, saved in the same transaction through the child model's admin. A button can ask before its action runs (`confirm=`), and `Redirect(tone=)` colours the notice that follows. `page.action_form` puts several forms on a page, each posting to its own action, and `admin.Choices(loader)` fills a form select per caller. An action takes uploaded files as parameters, `Annotated[UploadedFile, admin.File(max_bytes=..., accept=(".csv",))]`, with the size and extension checked before it runs. `Admin(trailing_slash=True)` serves every admin page, the sign-in page included, only at its path with a trailing slash (`/admin/login/`), with matching links and redirects. `confirm=` on actions and bulk actions takes a function of `admin.ConfirmContext` returning an `admin.Confirmation(title, body)`, and `ModelAdmin.delete_confirmation` does the same for deletes, over the scoped selection with the same signed token. `Admin(trailing_slash=True)` works under `Mount("/admin", site)` and slashless URLs answer 308; bulk actions keep `return_to`, and a model list opened with `?return_to=` (a path inside the admin) carries it through its links, shows a **Back** link and sends the selected rows' action, its confirmation and its notice back there; `Inline(readonly=True, limit=...)` shows a bounded read-only table; deleting a row that a `PROTECT` or `RESTRICT` key references answers 409 with the viewable dependents.
> `python/hinoki/admin/`, `docs/admin.md`, `docs/admin-customize.md`

- **Custom pages, actions, audit, and downloads**: `@site.page("/path", ...)` supports top-level and nested paths with typed parameters (`UUID`, `int`, `str`), single or multi-permission checks (respecting `ModelAdmin.can`), escaped content blocks (`Page`, `Section`, `Table`, `Details`, `Stats`, `Chart` (server-drawn bar and line charts with a data table), `Text`, `Notice`, `Form` (with `cancel=` validated inside the admin), `ActionButton`; a `Stat` with `href=` is a link) that plain functions can build for reuse (returning one block, or a `tuple[Block, ...]` unpacked into `Page` or `Section`; `Block` is exported for the annotation), `page.row`, `page.rows` and `action.row` that read rows through the registered `ModelAdmin`'s scope, soft delete, grants and `can` (with `narrow=` to add to the query), `page.button` that builds an `ActionButton` from an `@site.action` handler or its path and returns to the current page or to `return_to=`, `@site.detail(Model)` on an `admin.DetailPage[Model]` subclass that serves one row's page (fields, extra blocks and buttons) behind the model's view permission, `Redirect(to=...)` with open-redirect protection, and `Download` / `StreamDownload` (with `spreadsheet_text` formula-prefix escaping) for safe attachment exports (`text/csv`, `application/pdf`, etc.). `@site.action(...)` declares POST-only mutating actions with CSRF, optional `confirm=` server-enforced confirmation (using signed `_confirmed` tokens bound to the caller, CSRF nonce, action and path, also used by row deletes and bulk actions), optional `form=` validation, file uploads (`UploadedFile`), atomic savepoints, and transactional `AuditEntry` logging via `Admin(audit=...)`; `confirm=` also combines with `form=` and file parameters to run the preview callback inside a rolled-back savepoint (`ConfirmContext.data`, `files`, `scoped_rows`), render read-only `Confirmation.blocks` with custom `submit`, `tone`, and `can_confirm`, stage validated input and temporary uploads behind a single-use `_stage` + `_confirmed` token, and clean up temporary files on confirm, cancel, expiry, or eviction. `Admin(audit_models=True)` also emits `AuditEntry` records inside the view savepoint for built-in model writes and bulk actions (changed non-secret/non-excluded field names only, capped at 500 characters; off by default).
> `python/hinoki/admin/pages.py`, `python/hinoki/admin/actions.py`, `python/hinoki/admin/staging.py`, `python/hinoki/admin/confirm.py`, `python/hinoki/admin/detail.py`, `python/hinoki/admin/views.py`, `docs/admin-customize.md`

- **Themes**: four themes (`studio`, `console`, `paper`, `bento`) in light and dark, chosen with `admin.theme`, with a configurable logo, keyboard and reduced-motion support. The built-in admin and ui markup is a set of page components (`hinoki/ui/assets/components/<Component>.html`) whose values are published in `hinoki.ui.contexts` (contract 1); an address value they place that is not `http`, `https`, `mailto`, `tel` or relative becomes `about:invalid`, with a warning on the `hinoki.ui` logger. State that only shows at times is hidden with the `hidden` attribute, not by the stylesheet alone: the sign-in page has a keyboard skip link, and the bulk action bar of a list is `hidden` until rows are selected, when `admin.js` shows it, and `base.css` hides every `[hidden]` element. `Admin(templates=...)` replaces a component with a file of its documented name (`navitem.html`, `form.html`, ...), checked when the admin is created. Creating an `Admin` reads none of the built-in files: the application reads the components and assets when it starts, and serves versioned assets from them. `ui.Theme.load(path)` validates a directory's manifest, CSS, tokens and asset names, with built-in inheritance or independent styles. A theme directory's `components/` replace or add page components for the admin and ui pages (below a renderer's own templates, above the app's), `extends` chains up to four directory or installed themes with cycles refused, and its `assets/` are served from memory beside the theme stylesheet with content-tokened addresses. `ui.PageRenderer(theme=...)`, `Admin(theme=...)`, `admin.theme` and `[ui] theme` in `hinoki.toml` accept a built-in name, a theme directory path or the name of a theme installed through the `hinoki.themes` entry-point group. `hinoki check` composes the configured theme and every included admin and page renderer, and `hinoki check --theme PATH` checks one theme directory without a project; each manifest, token, stylesheet and component problem is listed with its file, line, column and source line, and a token nothing reads is a warning. `hinoki theme new NAME --from THEME` writes a copy of a built-in or installed theme with its tokens and every component under its contract, and `--blank` a theme that extends nothing. A theme's `AdminShell` and `AdminSidebar` receive the navigation as data (`nav_items`, `extra_items`) and the shell the brand and user card, so a shell can draw its own navigation; `UiDocument` passes the page renderer's `site` to `Document`. `examples/themes` holds two complete themes, `ledger` (extends `studio`, with a font asset, a new component and a header navigation) and `blank` (extends nothing). Theme and override components load nothing from another origin (a literal scheme or host in `src`, `srcset`, `poster`, `ping`, `href` on `<use>`, ...), hold no literal link with a scheme other than `http`, `https`, `mailto` or `tel`, and place `{{ csrf }}` only in the form's csrf input or pass it on as `csrf=csrf`; these are refused at startup with the file, line and column.
> `python/hinoki/admin/themes.py`, `python/hinoki/ui/contexts.py`, `python/hinoki/ui/templates.py`, `python/hinoki/ui/theme_directory.py`, `python/hinoki/ui/theme_sources.py`, `python/hinoki/cli/themecheck.py`, `python/hinoki/cli/theme.py`, `docs/admin-customize.md`, `docs/themes.md`, `docs/cli.md#theme`, `examples/themes`

- **Sign-in protection**: `LoginWindow` (per worker, with a startup warning when several workers use it) or `DatabaseLoginWindow` (shared, admin migration `0003-rate-limits`) limit sign-in attempts; a successful sign-in upgrades an outdated password hash, and `hinoki admin create-superuser|set-password` apply `admin.min_password_length`.
- **Admin two-factor authentication**: users turn on a TOTP factor (RFC 6238: HMAC-SHA1, 6 digits, 30-second steps, one step of drift, a time step accepted once) with ten single-use recovery codes, and `admin.mfa_required` makes it mandatory. A password alone opens only a short-lived pending sign-in (`admin.mfa_pending_minutes`) that reaches the challenge and sign-out; a valid code swaps it for a full session with a new token. Enrolment needs a recent sign-in and the password, shows the key and `otpauth://` URI once, and confirmation ends the other sessions; revoking needs the password and a code and erases the secret. Secrets are encrypted with AES-256-GCM under the versioned `admin.mfa_keys` ring (rotation keeps old keys, `hinoki admin mfa-reencrypt` moves secrets, a missing key fails closed), attempts per scope go through the shared database `RateLimit` and fail closed, all state lives in the `0004-mfa` migration's tables, and `hinoki admin mfa-reset` recovers a locked-out user.
> `python/hinoki/admin/users/`, `docs/admin.md`

- **Declarative admin list filters**: `ModelAdmin.filters` takes column names or `admin.Filter(field, ops=..., label=...)`, also across a forward relation (`author__name`); typed values, per-type operators (`eq`, `ne`, `contains`, `gt`, `gte`, `lt`, `lte`, `in`, `isnull`) and relation paths are checked against the model at registration, and a list request (`f.<field>.<op>=value`) with an undeclared field or operator, a bad value or too many values is a `400` (a related model the caller may not view, a `403`). Filters narrow the caller's own scope and never replace it, a related column is matched through the related model's admin, and totals, page numbers and counts cover only the rows the caller may view; the form escapes every value and the page links, tabs, sorting and search keep the filters.
> `python/hinoki/admin/listfilters.py`, `python/hinoki/admin/modeladmin.py`, `python/hinoki/admin/lists.py`, `docs/admin.md`, `docs/admin-customize.md`

#### 🔁 Porting and import tools

- **Porting profiles**: `Hinoki(profile=...)` with `hinoki.porting.fastapi`, `hinoki.porting.django_rest_framework`, `hinoki.porting.litestar` or `hinoki.porting.django_ninja` answers errors and invalid input in the shapes those frameworks write (the django-ninja profile also matches its JSON bytes, datetimes and cookies); `Profile.replace` and `without` change one effect, and `hinoki check` lists every effect. The django-ninja helpers (`Schema`, `FilterSet`, `LimitOffset`, `crud`) are opt-in per declaration.
> `python/hinoki/profiles.py`, `python/hinoki/porting/`, `docs/porting-profiles.md`, `docs/migrating-from-django-ninja.md`, `docs/migrating-from-fastapi.md`

- **`hinoki import openapi`**: turns an OpenAPI 3.x JSON document into a package of schemas, errors, access stubs and routes whose handlers raise `NotImplementedError`; output is deterministic, a re-run never overwrites an edited file, nothing in the document is executed or fetched, and `--verify` compares the regenerated document with the input.
> `python/hinoki/openapiimport/`, `docs/import-openapi.md`

- **`hinoki parity`**: `hinoki parity run` sends one request catalogue to a reference and a candidate server and compares status, headers and body; only `GET` runs by default, secrets come from the environment and are redacted, and `hinoki parity init --from-openapi` writes a starter catalogue.
> `python/hinoki/parity/`, `docs/parity.md`

#### 🧪 Testing

- **Test clients**: `ASGIClient` and `SyncClient` test through the whole stack, read streamed answers with `stream()`, take the query string as `query=` (a `?` in the path raises `ValueError`) and accept `datetime` and `UUID` values in `json=`; `hinoki new` generates a first test against a disposable database. Fakes and recorders (`HTTPClient.fake(...)`, the `memory` mail backend, event `capture()`, test clocks) avoid real services.
> `python/hinoki/testing.py`, `docs/testing.md`

### 📚 Documentation

- **Documentation site**: guides for every feature, a tutorial, the API reference, a glossary, troubleshooting, best practices and the benchmark method, with `llms.txt`, `llms-full.txt` and a Markdown copy of every page for agents, versioned `dev` and release docs, and this explorable changelog.
> `docs/`, `docsite/`, `docs/documentation-versions.md`

- **Examples**: Notes (easy), Tracker (medium), Blog (complete) and Mailroom (email), each a self-contained project with its own `hinoki.toml`, tests and README.
> `examples/`
