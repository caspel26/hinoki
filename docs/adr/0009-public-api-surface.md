# ADR 0009 — Top-level `hinoki` public API surface and submodule boundaries

Status: Accepted · 2026-11-28

**Context.** Ahead of `0.1.0`, `hinoki/__init__.py` had grown to 67 eager re-exports spanning HTTP request/response types, authentication providers, parsers, renderers, schema validators and format annotations, rate limiting, CRUD helpers, application modules and runtime configuration. Meanwhile, newer subsystems (`hinoki.orm`, `hinoki.db`, `hinoki.admin`, `hinoki.mail`, `hinoki.events`, `hinoki.sessions`, `hinoki.storage`, `hinoki.cache`, `hinoki.filters`, `hinoki.pagination`, `hinoki.crypto`) kept their symbols inside their own domain submodules with explicit `__all__` lists. The broad eager top-level surface created two problems: inconsistent import paths across subsystems, and ~100 ms of eager startup cost (252 imported modules, 98 of them `hinoki.*`) on every `import hinoki`, even for CLI commands or scripts importing a single submodule.

**Decision.** The top-level `hinoki` package exports a small, stable, memorizable core (**18 symbols**) loaded lazily via PEP 562 (`__getattr__` and `__dir__`) with static `TYPE_CHECKING` imports for `mypy --strict` and IDE completion:

- **Application and routing core**: `Hinoki`, `API`, `RouteGroup`, `Mount`, `Includable`, `crud`.
- **Schema core**: `Schema`, `Field`, `Unset`, `UNSET`.
- **Security core**: `Access`, `Caller`, `Public`.
- **Top-level namespaces**: `http`, `errors`, `settings`, `rules`.
- **Package metadata**: `__version__`.

All other public symbols live in their domain submodules, each of which declares an explicit `__all__` compatible with `mypy --strict` (`no_implicit_reexport`):

- `hinoki.http`: HTTP verbs (`get`, `post`, `put`, `patch`, `delete`, `query`, `websocket`), `Request`, `Response`, `HTML`, `Redirect`, `Answer`, `ResponseSpec`, `Deferred`, `set_cookie`, `UploadedFile`, `Form`, `Query`, `XML`, streaming (`Stream`, `EventStream`, `Event`, `File`), static files (`Static`, [ADR 0011](0011-ui-pages-and-static-files.md)), `Cors`, `Middleware`, `MiddlewareRequest`, `Next`, and WebSocket types (`WebSocket`, `WebSocketClosed`, `CloseCode`).
- `hinoki.auth`: `Access`, `Caller`, `Permission`, `Credentials`, `BaseAuth`, `HeaderAuth`, `BearerAuth`, `APIKeyAuth`.
- `hinoki.schema`: `Schema`, `Field`, `FieldSpec`, `Unset`, `UNSET`, `Invalid`, `SchemaConfig`, `SchemaExtra`, `before_validate`, `field_check`, `field_normalize`, `object_check`, `computed_field`, `derive`, `Email`, `Url`, `Slug`, `Secret`.
- `hinoki.parsers`: `Parser`, `JSONParser`, `FormParser`, `MultiPartParser`, `TextParser`, `BytesParser`, `XMLParser`, `Parsed`, `MultiDict`, `QueryDict`, `UploadedFile`.
- `hinoki.renderers`: `Renderer`, `JSONRenderer`, `HTMLRenderer`, `TextRenderer`, `XMLRenderer`.
- `hinoki.ui` (added by [ADR 0011](0011-ui-pages-and-static-files.md)): the read-only blocks shared with the admin, `Page`, `PageRenderer`, `Component`, `Template` and themes, with an explicit `__all__`.
- `hinoki.resources`: `crud`, `Crud`, `CrudAccess`, `CrudDeclaration`, `RowScope`, `all_rows`, `own_rows`, `from_user`.
- `hinoki.routing`: `Route`, `RouteGroup`, `Mount`, `Includable` and the HTTP verb functions.
- `hinoki.ratelimit`: `RateLimit`, `RateLimitContext`, `RateLimitPolicy`, `DatabaseLimits`, `MemoryLimits`, `RedisLimits`, `RedisRateLimit`, `RateLimitOptions`.
- `hinoki.redis`: `Redis`, `RedisModule`, `RedisStartupError`.
- `hinoki.modules`: `Module`, `ModuleContext`, `Resource`.
- `hinoki.runtime`: `RuntimeConfig`.

**Admission rule for future additions.** New features (such as Redis in `0.2.0`, one-time credentials, or outbound HTTP clients) belong in their own domain submodule with an explicit `__all__`. A symbol is added to `hinoki.__all__` only when it is part of the core contract used across the majority of application endpoints or route files.

**Consequences.**
- `import hinoki` loads only `hinoki` and `hinoki.core` (~3 ms median instead of ~100 ms), speeding up CLI commands and isolated submodule imports.
- Every public domain submodule has a uniform, statically checked `__all__` contract enforced by `tests/publicapicontracttest.py`, which freezes the exact `__all__` of `hinoki`, `hinoki.http`, `hinoki.db`, `hinoki.orm` and `hinoki.admin` for `0.1.x`. Only names in `__all__` are promised; other attributes of a module (for example the imports and internal helpers visible in `dir(hinoki.db)`) are not part of the contract.
- Because Hinoki is pre-`0.1.0`, removed top-level aliases are dropped directly without a runtime deprecation shim, keeping `mypy --strict` and IDE autocomplete clean.

**Alternatives.** Keeping all 67 symbols at top-level (inconsistent with `hinoki.orm`/`hinoki.mail`/`hinoki.admin` and locks a bloated surface into `0.1.x`); adding a `__getattr__` deprecation shim for moved symbols (keeps `TYPE_CHECKING` and autocomplete polluted ahead of `0.1.0`).

**Revisit when** a new core primitive is used in the majority of application files across real projects.
