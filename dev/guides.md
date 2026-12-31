# Guides

One page per task. Start with data and endpoints, then add access, rules and runtime concerns as you need them. New to Hinoki? Take the [tutorial](https://hinoki.caspel.dev/dev/tutorial/index.md) or the [quick start](https://hinoki.caspel.dev/dev/quick-start.md) first, or read the [examples](https://github.com/caspel26/hinoki/tree/main/examples) in order: Notes (easy), Tracker (medium) and Blog (complete), plus the focused Mailroom (outbound email), Pantry (a port from FastAPI) and Library (a port from Django Ninja).

## Data

- [Configure a database](https://hinoki.caspel.dev/dev/databases.md): choose the backend, set the URL or connection fields, keep credentials secret.
- [Define models](https://hinoki.caspel.dev/dev/models.md): columns, primary keys, column types, table names and write-time validators.
- [Model options](https://hinoki.caspel.dev/dev/model-options.md): indexes, composite uniqueness, default order, update timestamps and names, as decorators.
- [Relations](https://hinoki.caspel.dev/dev/relations.md): foreign keys, one-to-one, many-to-many association models and explicit loading.
- [Query and write rows](https://hinoki.caspel.dev/dev/queries.md): filters, pagination, reusable queries, creates, updates and bulk writes.
- [Write rows](https://hinoki.caspel.dev/dev/queries-writes.md): locks, `F` expressions, creates, updates, bulk writes and upserts.
- [Aggregations and group by](https://hinoki.caspel.dev/dev/queries-aggregations.md): typed aggregates and `group_by`.
- [Lifecycle hooks](https://hinoki.caspel.dev/dev/model-hooks.md): react to a model's own writes and inspect its changed columns.
- [Events](https://hinoki.caspel.dev/dev/events.md): typed events with explicit handlers that run inside the transaction or after the commit.
- [Background jobs](https://hinoki.caspel.dev/dev/jobs.md): `Schema`-typed jobs with transactional outbox enqueueing, `SKIP LOCKED` database claiming, exponential backoff retries, dead-letter state and `hinoki worker`.
- [Migrations](https://hinoki.caspel.dev/dev/migrations.md): plan, review, apply and check migrations for every app.
- [Schemas](https://hinoki.caspel.dev/dev/schemas.md): declare the data that crosses the API boundary and convert it to and from rows.
- [Scalar field types](https://hinoki.caspel.dev/dev/schema-types.md): enums, literals, dates, decimals, bytes, addresses, secrets and paths.
- [Collections and unions](https://hinoki.caspel.dev/dev/schema-collections.md): sets, tuples, dictionaries, unions, discriminated unions, TypedDicts and dataclasses.
- [Validate input](https://hinoki.caspel.dev/dev/schema-validation.md): constraints, normalization, field and object checks, and input reshaping.
- [Schemas from models](https://hinoki.caspel.dev/dev/model-schemas.md): derive a `Schema` from a `Model` and convert rows with `from_model`.
- [Time and utilities](https://hinoki.caspel.dev/dev/utilities.md): UTC time, the application timezone, test clocks and update timestamps.

## Endpoints

- [Function-based APIs](https://hinoki.caspel.dev/dev/function-endpoints.md): the default pattern: plain functions grouped by a `RouteGroup` that states access, transactions and errors once.
- [Class-based APIs](https://hinoki.caspel.dev/dev/class-endpoints.md): `API` classes for `@crud` resources with hooks, inheritance and resources you ship to others.
- [Register routes](https://hinoki.caspel.dev/dev/routes.md): how `routes.py` and `hinoki.toml` build the route map, with `Mount`, `include=` in tests and `hinoki routes`.
- [Requests and responses](https://hinoki.caspel.dev/dev/endpoints.md): what an action receives (path, query, body, forms, XML, files) and how its result is checked.
- [Idempotent requests](https://hinoki.caspel.dev/dev/idempotency.md): declarative `Idempotency-Key` validation, payload fingerprinting, concurrency control and replay across database, cache and memory stores.
- [Store uploaded files](https://hinoki.caspel.dev/dev/storage.md): bounded memory or local-disk storage with opaque keys and streamed downloads.
- [Store files in S3](https://hinoki.caspel.dev/dev/storage-s3.md): the S3-compatible backend (AWS S3, MinIO) with typed settings, bounded ranged streaming and presigned URLs.
- [Generate CRUD routes](https://hinoki.caspel.dev/dev/crud.md): list, retrieve and write actions from a model, with access and ownership rules.
- [CRUD row scope](https://hinoki.caspel.dev/dev/crud-scope.md): mandatory row scope for generated CRUD.
- [CRUD error answers](https://hinoki.caspel.dev/dev/crud-errors.md): choose the error answers of generated CRUD.
- [CRUD mixins](https://hinoki.caspel.dev/dev/crud-mixins.md): built-in `OwnedMixin`, `TenantMixin`, `SoftDeleteMixin` and `AuditMixin`, how to write an application mixin, and how overrides and conflicts are shown by `hinoki doctor`.
- [Errors](https://hinoki.caspel.dev/dev/errors.md): malformed requests, authentication failures and declared application errors.
- [Validation, binding and database errors](https://hinoki.caspel.dev/dev/errors-validation.md): answers for input that fails binding or validation, and for constraint failures on handwritten routes.
- [Stream a response](https://hinoki.caspel.dev/dev/streaming.md): `Stream`, `EventStream` and `File` answers sent while they are produced, on Kiso and Granian.
- [Serve static files](https://hinoki.caspel.dev/dev/static-files.md): `http.Static` serves a directory from a list built at startup, with `ETag`, `304`, versioned URLs and a native lane on Kiso; the single-page-app recipe.
- [Build HTML pages from blocks](https://hinoki.caspel.dev/dev/ui-pages.md): `ui.Page` and `ui.PageRenderer` render read-only pages from the admin's blocks, with a theme, a strict content-security-policy and JSON errors.
- [Page templates and components](https://hinoki.caspel.dev/dev/templates.md): the template language of pages and components (`{{ }}`, `if`, `for`, `{% use %}` with sections), template-only components in `components/Name.html` placed with `ui.use`, `[ui] templates` and `PageRenderer(templates=)`, checked when the application starts.
- [Build your own components](https://hinoki.caspel.dev/dev/ui-components.md): `ui.Component`, a keyword-only `Schema` with a template that is checked when the application starts, block fields, refused placements and the URL rule.
- [Directory themes](https://hinoki.caspel.dev/dev/themes.md): styles and tokens loaded from a theme directory.
- [WebSockets](https://hinoki.caspel.dev/dev/websockets.md): `@http.websocket` actions with `Access`, typed JSON messages, limits and back-pressure, on Kiso and Granian.
- [Compress responses](https://hinoki.caspel.dev/dev/compression.md): optional brotli and gzip compression of bodies, on Kiso only.
- [Export Prometheus metrics](https://hinoki.caspel.dev/dev/metrics.md): request counters and histograms on a dedicated listener, on Kiso only.
- [Middleware](https://hinoki.caspel.dev/dev/middleware.md): typed `Middleware` around an action or the whole app, identical on Kiso and Granian.
- [Pagination](https://hinoki.caspel.dev/dev/pagination.md): page-number pagination with `PageNumberPagination` and keyset cursors with `CursorPagination`.
- [Choose the error answers of a CRUD resource](https://hinoki.caspel.dev/dev/crud-errors.md#choose-the-error-answers): `errors=CrudErrors(...)` sets the status and code of the duplicate, validation, not-found and foreign-key answers.
- [Filter, order and search a CRUD list](https://hinoki.caspel.dev/dev/crud.md#filter-order-and-search-the-list): `FilterSet` with `Eq`, `In`, `Range`, `Search` and an ordering allow-list.
- [Parsers and renderers](https://hinoki.caspel.dev/dev/codecs.md): other body formats in and out.
- [OpenAPI document](https://hinoki.caspel.dev/dev/openapi.md): the OpenAPI 3.2 document (3.1 on request) generated from routes, signatures and `Schema` declarations, with tag descriptions and per-action or per-group `deprecated`.
- [Import an OpenAPI document](https://hinoki.caspel.dev/dev/import-openapi.md): `hinoki import openapi` turns a JSON document into schemas, errors, access stubs and routes whose handlers raise `NotImplementedError`.
- [Compare two servers](https://hinoki.caspel.dev/dev/parity.md): `hinoki parity` sends one request catalogue to a reference and a candidate server and compares status, headers and JSON by structure, type and key order, with strict known divergences.
- [Diff two contracts](https://hinoki.caspel.dev/dev/diff-contract.md): `hinoki diff-contract` compares two OpenAPI documents and optionally live GET answers, with an allowlist and a nonzero exit on unapproved differences.
- [Explain and replay a request](https://hinoki.caspel.dev/dev/explain.md): `hinoki explain` shows what a recorded request did and writes it as a pytest case.

## Security and checks

- [Authentication and access](https://hinoki.caspel.dev/dev/authentication.md): providers resolve a `Caller`; `Access` policies check permissions.
- [Verify JSON Web Tokens](https://hinoki.caspel.dev/dev/authentication-jwt.md): `JWTAuth` keys, JWKS endpoints, per-token key choice, claims-only tokens on the native lane and token tests.
- [Encrypt values, sign messages and check one-time codes](https://hinoki.caspel.dev/dev/encryption.md): `KeyRing`, `aead_encrypt`/`aead_decrypt`, `hmac_sign`/`hmac_verify` and TOTP.
- [QR codes](https://hinoki.caspel.dev/dev/qr-codes.md): the module matrix and a plain SVG.
- [Images](https://hinoki.caspel.dev/dev/images.md): check an upload and write it back as PNG.
- [Phone numbers](https://hinoki.caspel.dev/dev/phone-numbers.md): parse and validate them.
- [Load your application's user](https://hinoki.caspel.dev/dev/user-resolution.md): `Access(user=...)` and `lookup_user(...)` turn a verified `Caller` into your own user object once per request.
- [Application sessions](https://hinoki.caspel.dev/dev/sessions.md): server-side state, cookie lifecycle, CSRF checks, session authentication and explicit stores.
- [Cookies, redirects and HTML pages](https://hinoki.caspel.dev/dev/cookies.md): set and delete cookies on a `Response`, read `request.cookies`, `Redirect` with open-redirect checks and `HTML`.
- [Hosts, CORS and HTTPS](https://hinoki.caspel.dev/dev/web-security.md): restrict the host names an app answers to, which browser origins may read it, browser security headers, HTTPS redirects and trusted proxies.
- [Rules](https://hinoki.caspel.dev/dev/rules.md): typed promises about your application, checked with a stable ID, a location and an explanation.

## Runtime

- [Application modules](https://hinoki.caspel.dev/dev/modules.md): resources that live as long as a worker, such as a database pool.
- [Redis](https://hinoki.caspel.dev/dev/redis.md): a per-worker bounded pool (`RedisModule`) with Redis-backed sessions (`RedisSessionStore`) and shared rate limits (`RedisRateLimit`), and an explicit fail-closed or fail-open behavior when Redis is unavailable.
- [Cache values](https://hinoki.caspel.dev/dev/cache.md): bounded Rust memory cache, Rust RESP2 Redis client, typed records, or a shared database backend with explicit TTL and failure behavior.
- [Typed cache records](https://hinoki.caspel.dev/dev/cache-records.md): `HashRecord` and `ValueRecord` for `Schema` values with a namespace and a TTL.
- [HTTP clients](https://hinoki.caspel.dev/dev/http-clients.md): several typed HTTP/1.1 clients in Rust with bounded pooling, timeouts, retries, mutual TLS, error mapping, secret redaction and fakes.
- [W3C tracing](https://hinoki.caspel.dev/dev/tracing.md): end-to-end `traceparent` and `tracestate` validation and propagation across Kiso, ORM queries and `HTTPClient`, with bounded async span export.
- [Transactions](https://hinoki.caspel.dev/dev/transactions.md): `atomic=True` on actions, `db.atomic` in application code.
- [Settings](https://hinoki.caspel.dev/dev/settings.md): typed, immutable settings from the environment, dotenv and TOML, with redacted secrets.
- [Serve an application](https://hinoki.caspel.dev/dev/serving.md): `hinoki dev` while you work, `hinoki serve` in production, on Kiso (the default) or Granian.
- [Deploy with Docker](https://hinoki.caspel.dev/dev/deployment.md): a Dockerfile and Compose files for development and production.
- [Kiso server](https://hinoki.caspel.dev/dev/kiso.md): what Hinoki's Rust server runs natively, its limits, workers and signals, reload and reverse-proxy behaviour.
- [Test an application](https://hinoki.caspel.dev/dev/testing.md): test through the whole stack with `ASGIClient`, against a disposable database, from the test `hinoki new` generates.
- [Command line](https://hinoki.caspel.dev/dev/cli.md): every `hinoki` command, the short forms inside a project and the explicit forms outside one.
- [Create a project](https://hinoki.caspel.dev/dev/new-project.md): the interactive `hinoki new` flow, its options and what the generated project contains.
- [Inspect an application](https://hinoki.caspel.dev/dev/inspect.md): check rules, list routes, export the OpenAPI document, show settings and diagnose the environment.
- [Interactive shell](https://hinoki.caspel.dev/dev/shell.md): an async-capable prompt with the app's settings and models.
- [Typing](https://hinoki.caspel.dev/dev/typing.md): what a type checker catches in handlers, decorators and `Schema` construction.

## Integrations

- [Add an admin](https://hinoki.caspel.dev/dev/admin.md): staff pages for your models, with a sign-in page, users, per-model permissions and optional TOTP two-factor authentication.
- [Customize the admin](https://hinoki.caspel.dev/dev/admin-customize.md): columns, hooks, bulk actions, custom pages, templates and themes.
- [Send email](https://hinoki.caspel.dev/dev/email.md): SMTP, console and memory backends from a per-worker mailer, sent after a commit.
- [Durable email queue](https://hinoki.caspel.dev/dev/email-queue.md): an outbox written in the transaction, a separate `hinoki mail worker`, retries with backoff, a dead state and at-least-once delivery.
- [Email templates](https://hinoki.caspel.dev/dev/email-templates.md): typed TOML templates rendered in Rust, checked at startup and previewed from the CLI.
- [Expose actions over MCP](https://hinoki.caspel.dev/dev/app-mcp.md): selected actions as tools for a remote MCP client.
- [Development MCP](https://hinoki.caspel.dev/dev/dev-mcp.md): a server that describes your app to a coding agent; it can run requests against the app only when you enable `--scenarios`.
- [Build with a coding agent](https://hinoki.caspel.dev/dev/ai-workflow.md): a project, rules and tools ready for an agent, the llms.txt files and Markdown mirrors of these docs, and where its authority ends.

## Operating

- [Best practices](https://hinoki.caspel.dev/dev/best-practices.md): project structure, `Schema` contracts, `Access` policies, queries, Rust fast paths, testing and production operations.
- [Sync and async code](https://hinoki.caspel.dev/dev/sync-async.md): the event loop, the bounded sync pool and which style each surface accepts.
- [Benchmarks](https://hinoki.caspel.dev/dev/benchmarks.md): retained measurements with their environment, method and limits.
- [Changelog](https://hinoki.caspel.dev/dev/changelog.md): what each release contains, explorable by version and type.
- [Native CRUD orientation run](https://hinoki.caspel.dev/dev/rust-crud-orientation.md): a workload-specific measurement of generated CRUD.

## Concepts and project

- [Concepts](https://hinoki.caspel.dev/dev/concepts.md): how models, `Schema` classes, actions, workers and rules fit together.
- [Request lifecycle](https://hinoki.caspel.dev/dev/request-lifecycle.md): the order of routing, access, binding, handler, commit and response.
- [Structure an application](https://hinoki.caspel.dev/dev/patterns.md): layers, where each concern lives, and why.
- [Glossary](https://hinoki.caspel.dev/dev/glossary.md): one word, one meaning.
- [Use other libraries](https://hinoki.caspel.dev/dev/ecosystem.md): what owning `Schema` and `Model` means, and the extension points.
- [Migrate from Django and django-ninja](https://hinoki.caspel.dev/dev/migrating-from-django-ninja.md): a concept map, the `django-ninja` compatibility profile, a step-by-step port, a worked run on an existing database and its users, and what has no equivalent.
- [Migrate from FastAPI](https://hinoki.caspel.dev/dev/migrating-from-fastapi.md): a concept map, one endpoint on both sides, the `fastapi` profile, a step-by-step port and what has no equivalent.
- [Porting profiles](https://hinoki.caspel.dev/dev/porting-profiles.md): answer like FastAPI, Django REST framework, Litestar or django-ninja while an API moves to Hinoki.
- [Reference](https://hinoki.caspel.dev/dev/reference/index.md): public names, signatures and docstrings.
- [Status](https://hinoki.caspel.dev/dev/status.md): what works today and what does not yet.
- [Documentation versions](https://hinoki.caspel.dev/dev/documentation-versions.md): how `dev` and release docs are published.
- [Troubleshooting](https://hinoki.caspel.dev/dev/troubleshooting.md): common errors by their message.
- [Toolchain and CI](https://hinoki.caspel.dev/dev/toolchain.md): local and CI commands for contributors.
- [Release checklist](https://hinoki.caspel.dev/dev/release.md): build, check and publish a release.
