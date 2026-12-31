---
status: implemented
template: guides.html
---

# Guides

One page per task. Start with data and endpoints, then add access, rules and runtime concerns as you need them. New to Hinoki? Take the [tutorial](tutorial/index.md) or the [quick start](quick-start.md) first, or read the [examples](https://github.com/caspel26/hinoki/tree/main/examples) in order: Notes (easy), Tracker (medium) and Blog (complete), plus the focused Mailroom (outbound email), Pantry (a port from FastAPI) and Library (a port from Django Ninja).

## Data

- [Configure a database](databases.md): choose the backend, set the URL or connection fields, keep credentials secret.
- [Define models](models.md): columns, primary keys, column types, table names and write-time validators.
- [Model options](model-options.md): indexes, composite uniqueness, default order, update timestamps and names, as decorators.
- [Relations](relations.md): foreign keys, one-to-one, many-to-many association models and explicit loading.
- [Query and write rows](queries.md): filters, pagination, reusable queries, creates, updates and bulk writes.
- [Write rows](queries-writes.md): locks, `F` expressions, creates, updates, bulk writes and upserts.
- [Aggregations and group by](queries-aggregations.md): typed aggregates and `group_by`.
- [Lifecycle hooks](model-hooks.md): react to a model's own writes and inspect its changed columns.
- [Events](events.md): typed events with explicit handlers that run inside the transaction or after the commit.
- [Background jobs](jobs.md): `Schema`-typed jobs with transactional outbox enqueueing, `SKIP LOCKED` database claiming, exponential backoff retries, dead-letter state and `hinoki worker`.
- [Migrations](migrations.md): plan, review, apply and check migrations for every app.
- [Schemas](schemas.md): declare the data that crosses the API boundary and convert it to and from rows.
- [Scalar field types](schema-types.md): enums, literals, dates, decimals, bytes, addresses, secrets and paths.
- [Collections and unions](schema-collections.md): sets, tuples, dictionaries, unions, discriminated unions, TypedDicts and dataclasses.
- [Validate input](schema-validation.md): constraints, normalization, field and object checks, and input reshaping.
- [Schemas from models](model-schemas.md): derive a `Schema` from a `Model` and convert rows with `from_model`.
- [Time and utilities](utilities.md): UTC time, the application timezone, test clocks and update timestamps.

## Endpoints

- [Function-based APIs](function-endpoints.md): the default pattern: plain functions grouped by a `RouteGroup` that states access, transactions and errors once.
- [Class-based APIs](class-endpoints.md): `API` classes for `@crud` resources with hooks, inheritance and resources you ship to others.
- [Register routes](routes.md): how `routes.py` and `hinoki.toml` build the route map, with `Mount`, `include=` in tests and `hinoki routes`.
- [Requests and responses](endpoints.md): what an action receives (path, query, body, forms, XML, files) and how its result is checked.
- [Idempotent requests](idempotency.md): declarative `Idempotency-Key` validation, payload fingerprinting, concurrency control and replay across database, cache and memory stores.
- [Store uploaded files](storage.md): bounded memory or local-disk storage with opaque keys and streamed downloads.
- [Store files in S3](storage-s3.md): the S3-compatible backend (AWS S3, MinIO) with typed settings, bounded ranged streaming and presigned URLs.
- [Generate CRUD routes](crud.md): list, retrieve and write actions from a model, with access and ownership rules.
- [CRUD row scope](crud-scope.md): mandatory row scope for generated CRUD.
- [CRUD error answers](crud-errors.md): choose the error answers of generated CRUD.
- [CRUD mixins](crud-mixins.md): built-in `OwnedMixin`, `TenantMixin`, `SoftDeleteMixin` and `AuditMixin`, how to write an application mixin, and how overrides and conflicts are shown by `hinoki doctor`.
- [Errors](errors.md): malformed requests, authentication failures and declared application errors.
- [Validation, binding and database errors](errors-validation.md): answers for input that fails binding or validation, and for constraint failures on handwritten routes.
- [Stream a response](streaming.md): `Stream`, `EventStream` and `File` answers sent while they are produced, on Kiso and Granian.
- [Serve static files](static-files.md): `http.Static` serves a directory from a list built at startup, with `ETag`, `304`, versioned URLs and a native lane on Kiso; the single-page-app recipe.
- [Build HTML pages from blocks](ui-pages.md): `ui.Page` and `ui.PageRenderer` render read-only pages from the admin's blocks, with a theme, a strict content-security-policy and JSON errors.
- [Page templates and components](templates.md): the template language of pages and components (`{{ }}`, `if`, `for`, `{% use %}` with sections), template-only components in `components/Name.html` placed with `ui.use`, `[ui] templates` and `PageRenderer(templates=)`, checked when the application starts.
- [Build your own components](ui-components.md): `ui.Component`, a keyword-only `Schema` with a template that is checked when the application starts, block fields, refused placements and the URL rule.
- [Directory themes](themes.md): styles and tokens loaded from a theme directory.
- [WebSockets](websockets.md): `@http.websocket` actions with `Access`, typed JSON messages, limits and back-pressure, on Kiso and Granian.
- [Compress responses](compression.md): optional brotli and gzip compression of bodies, on Kiso only.
- [Export Prometheus metrics](metrics.md): request counters and histograms on a dedicated listener, on Kiso only.
- [Middleware](middleware.md): typed `Middleware` around an action or the whole app, identical on Kiso and Granian.
- [Pagination](pagination.md): page-number pagination with `PageNumberPagination` and keyset cursors with `CursorPagination`.
- [Choose the error answers of a CRUD resource](crud-errors.md#choose-the-error-answers): `errors=CrudErrors(...)` sets the status and code of the duplicate, validation, not-found and foreign-key answers.
- [Filter, order and search a CRUD list](crud.md#filter-order-and-search-the-list): `FilterSet` with `Eq`, `In`, `Range`, `Search` and an ordering allow-list.
- [Parsers and renderers](codecs.md): other body formats in and out.
- [OpenAPI document](openapi.md): the OpenAPI 3.2 document (3.1 on request) generated from routes, signatures and `Schema` declarations, with tag descriptions and per-action or per-group `deprecated`.
- [Import an OpenAPI document](import-openapi.md): `hinoki import openapi` turns a JSON document into schemas, errors, access stubs and routes whose handlers raise `NotImplementedError`.
- [Compare two servers](parity.md): `hinoki parity` sends one request catalogue to a reference and a candidate server and compares status, headers and JSON by structure, type and key order, with strict known divergences.
- [Diff two contracts](diff-contract.md): `hinoki diff-contract` compares two OpenAPI documents and optionally live GET answers, with an allowlist and a nonzero exit on unapproved differences.
- [Explain and replay a request](explain.md): `hinoki explain` shows what a recorded request did and writes it as a pytest case.

## Security and checks

- [Authentication and access](authentication.md): providers resolve a `Caller`; `Access` policies check permissions.
- [Verify JSON Web Tokens](authentication-jwt.md): `JWTAuth` keys, JWKS endpoints, per-token key choice, claims-only tokens on the native lane and token tests.
- [Encrypt values, sign messages and check one-time codes](encryption.md): `KeyRing`, `aead_encrypt`/`aead_decrypt`, `hmac_sign`/`hmac_verify` and TOTP.
- [QR codes](qr-codes.md): the module matrix and a plain SVG.
- [Images](images.md): check an upload and write it back as PNG.
- [Phone numbers](phone-numbers.md): parse and validate them.
- [Load your application's user](user-resolution.md): `Access(user=...)` and `lookup_user(...)` turn a verified `Caller` into your own user object once per request.
- [Application sessions](sessions.md): server-side state, cookie lifecycle, CSRF checks, session authentication and explicit stores.
- [Cookies, redirects and HTML pages](cookies.md): set and delete cookies on a `Response`, read `request.cookies`, `Redirect` with open-redirect checks and `HTML`.
- [Hosts, CORS and HTTPS](web-security.md): restrict the host names an app answers to, which browser origins may read it, browser security headers, HTTPS redirects and trusted proxies.
- [Rules](rules.md): typed promises about your application, checked with a stable ID, a location and an explanation.

## Runtime

- [Application modules](modules.md): resources that live as long as a worker, such as a database pool.
- [Redis](redis.md): a per-worker bounded pool (`RedisModule`) with Redis-backed sessions (`RedisSessionStore`) and shared rate limits (`RedisRateLimit`), and an explicit fail-closed or fail-open behavior when Redis is unavailable.
- [Cache values](cache.md): bounded Rust memory cache, Rust RESP2 Redis client, typed records, or a shared database backend with explicit TTL and failure behavior.
- [Typed cache records](cache-records.md): `HashRecord` and `ValueRecord` for `Schema` values with a namespace and a TTL.
- [HTTP clients](http-clients.md): several typed HTTP/1.1 clients in Rust with bounded pooling, timeouts, retries, mutual TLS, error mapping, secret redaction and fakes.
- [W3C tracing](tracing.md): end-to-end `traceparent` and `tracestate` validation and propagation across Kiso, ORM queries and `HTTPClient`, with bounded async span export.
- [Transactions](transactions.md): `atomic=True` on actions, `db.atomic` in application code.
- [Settings](settings.md): typed, immutable settings from the environment, dotenv and TOML, with redacted secrets.
- [Serve an application](serving.md): `hinoki dev` while you work, `hinoki serve` in production, on Kiso (the default) or Granian.
- [Deploy with Docker](deployment.md): a Dockerfile and Compose files for development and production.
- [Kiso server](kiso.md): what Hinoki's Rust server runs natively, its limits, workers and signals, reload and reverse-proxy behaviour.
- [Test an application](testing.md): test through the whole stack with `ASGIClient`, against a disposable database, from the test `hinoki new` generates.
- [Command line](cli.md): every `hinoki` command, the short forms inside a project and the explicit forms outside one.
- [Create a project](new-project.md): the interactive `hinoki new` flow, its options and what the generated project contains.
- [Inspect an application](inspect.md): check rules, list routes, export the OpenAPI document, show settings and diagnose the environment.
- [Interactive shell](shell.md): an async-capable prompt with the app's settings and models.
- [Typing](typing.md): what a type checker catches in handlers, decorators and `Schema` construction.

## Integrations

- [Add an admin](admin.md): staff pages for your models, with a sign-in page, users, per-model permissions and optional TOTP two-factor authentication.
- [Customize the admin](admin-customize.md): columns, hooks, bulk actions, custom pages, templates and themes.
- [Send email](email.md): SMTP, console and memory backends from a per-worker mailer, sent after a commit.
- [Durable email queue](email-queue.md): an outbox written in the transaction, a separate `hinoki mail worker`, retries with backoff, a dead state and at-least-once delivery.
- [Email templates](email-templates.md): typed TOML templates rendered in Rust, checked at startup and previewed from the CLI.
- [Expose actions over MCP](app-mcp.md): selected actions as tools for a remote MCP client.
- [Development MCP](dev-mcp.md): a server that describes your app to a coding agent; it can run requests against the app only when you enable `--scenarios`.
- [Build with a coding agent](ai-workflow.md): a project, rules and tools ready for an agent, the llms.txt files and Markdown mirrors of these docs, and where its authority ends.

## Operating

- [Best practices](best-practices.md): project structure, `Schema` contracts, `Access` policies, queries, Rust fast paths, testing and production operations.
- [Sync and async code](sync-async.md): the event loop, the bounded sync pool and which style each surface accepts.
- [Benchmarks](benchmarks.md): retained measurements with their environment, method and limits.
- [Changelog](changelog.md): what each release contains, explorable by version and type.
- [Native CRUD orientation run](rust-crud-orientation.md): a workload-specific measurement of generated CRUD.

## Concepts and project

- [Concepts](concepts.md): how models, `Schema` classes, actions, workers and rules fit together.
- [Request lifecycle](request-lifecycle.md): the order of routing, access, binding, handler, commit and response.
- [Structure an application](patterns.md): layers, where each concern lives, and why.
- [Glossary](glossary.md): one word, one meaning.
- [Use other libraries](ecosystem.md): what owning `Schema` and `Model` means, and the extension points.
- [Migrate from Django and django-ninja](migrating-from-django-ninja.md): a concept map, the `django-ninja` compatibility profile, a step-by-step port, a worked run on an existing database and its users, and what has no equivalent.
- [Migrate from FastAPI](migrating-from-fastapi.md): a concept map, one endpoint on both sides, the `fastapi` profile, a step-by-step port and what has no equivalent.
- [Porting profiles](porting-profiles.md): answer like FastAPI, Django REST framework, Litestar or django-ninja while an API moves to Hinoki.
- [Reference](reference/index.md): public names, signatures and docstrings.
- [Status](status.md): what works today and what does not yet.
- [Documentation versions](documentation-versions.md): how `dev` and release docs are published.
- [Troubleshooting](troubleshooting.md): common errors by their message.
- [Toolchain and CI](toolchain.md): local and CI commands for contributors.
- [Release checklist](release.md): build, check and publish a release.
