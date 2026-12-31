# Configure an application with settings

Settings are typed, immutable classes. You declare the fields your application
needs; Hinoki adds the groups every application has, reads values from the
environment, `.env` and TOML once, and refuses to start when something is wrong.

```python
# notes/settings.py
from typing import Literal

from hinoki import settings


class ProjectSettings(settings.AppSettings, prefix="NOTES_", dotenv=".env"):
    database: settings.DatabaseSettings
    support_email: str = "support@example.com"
    stripe_key: settings.Secret | None = None
    theme: Literal["light", "dark"] = "light"
```

`notes/main.py` passes the class with `Hinoki(settings=ProjectSettings)`, which
loads it while building the application. Your fields are then on `app.settings`,
and modules read them as `ctx.settings`.

## Declare fields

A field without a default is required. Use plain types (`str`, `int`, `bool`,
`tuple[str, ...]`, `Literal[...]`, `X | None`), `settings.Secret` for anything
confidential, and a `settings.Settings` subclass for a group of your own. Settings
types live in the `hinoki.settings` namespace (`settings.AppSettings`,
`settings.DatabaseSettings`, `settings.Secret`, `settings.Settings`,
`settings.SettingsError`); name your loaded value `app_settings` so the namespace
is not shadowed.

`settings.AppSettings` brings the built-in groups: `execution`, `lifecycle`,
`logging`, `docs`, `server`, `pagination`, `cors`, `compression`, `metrics`, `security`, `response`, `events` and `admin`, plus
`timezone`, `debug` and `allowed_hosts` (see [Hosts, CORS and HTTPS](https://hinoki.caspel.dev/dev/web-security.md)).
`docs.openapi_url`, `docs.docs_url`, `docs.redoc_url` and `docs.llms_url` default to `None`; the
generated `main.py` passes `openapi_url` and `docs_url` as `Hinoki(...)` arguments, which win over settings; the other two stay off. `llms_url` must start with `/`.

## Built-in fields and defaults

| Group | Field | Default | Constraint or effect |
| --- | --- | --- | --- |
| `execution` | `sync_workers` | `8` | `1` to `1024` worker threads; [`def` event handlers](https://hinoki.caspel.dev/dev/events.md#threads-of-def-handlers) get further threads of the same number, and `def` [hooks inside a transaction](https://hinoki.caspel.dev/dev/crud.md#the-row-a-hook-is-handed) up to one thread per database connection |
| `execution` | `sync_queue` | `64` | `0` or greater queued calls |
| `execution` | `request_timeout` | `30.0` seconds | Must be positive; request expiry returns `504` |
| `execution` | `max_body_bytes` | `1048576` (1 MiB) | `1` to `1073741824` bytes; larger request bodies return `413` |
| `execution` | `max_query_bytes` | `8192` (8 KiB) | `1` to `1048576` raw query-string bytes; larger queries return `414` |
| `execution` | `max_header_bytes` | `32768` (32 KiB) | `1` to `1048576` combined header bytes; larger headers return `431` |
| `execution` | `max_streams` | `64` | `1` or greater; streams open at once per worker, more answer `503` with `Retry-After: 1` before the handler runs |
| `execution` | `stream_idle_timeout` | `None` (uses `request_timeout`) | Must be positive; seconds a `Stream` may stay silent before it is cut |
| `execution` | `sse_keepalive` | `15.0` seconds | Must be positive; quiet seconds before an `EventStream` sends a comment (`keepalive=None` on the stream turns it off) |
| `execution` | `max_websockets` | `1000` | `1` or greater; open [WebSocket](https://hinoki.caspel.dev/dev/websockets.md) connections per worker (Kiso), more are refused with `503` before the upgrade |
| `execution` | `ws_max_message_bytes` | `1048576` (1 MiB) | `1` to `1073741824`; a larger WebSocket message closes the connection with `1009` |
| `execution` | `ws_queue` | `64` | `1` or greater; messages queued in each direction of a WebSocket (Kiso) |
| `execution` | `ws_ping_interval` | `20.0` seconds | Must be positive, or `None` to send no pings (Kiso) |
| `execution` | `ws_pong_timeout` | `20.0` seconds | Must be positive; a peer that does not answer a ping in time is dropped (Kiso) |
| `execution` | `ws_close_timeout` | `5.0` seconds | Must be positive; how long a WebSocket close handshake may take (Kiso) |
| `lifecycle` | `startup_timeout` | `30.0` seconds | Must be positive |
| `lifecycle` | `shutdown_timeout` | `10.0` seconds | Must be positive |
| `logging` | `level` | `info` | `debug`, `info`, `warning`, `error` or `critical` |
| `logging` | `format` | `text` | `text` or `json` |
| `logging` | `config` | unset | `module:attribute` of a `logging.config.dictConfig` mapping (or a function returning one) for your own loggers, handlers and formatters |
| `logging` | `include_request_id` | `false` | Add the active request ID to Hinoki log records for request correlation |
| `docs` | `title` | `Hinoki API` | OpenAPI info title |
| `docs` | `version` | `0.1.0` | OpenAPI info version |
| `docs` | `openapi_url` | `None` | JSON document route; disabled when `None` |
| `docs` | `docs_url` | `None` | Swagger UI route; requires `openapi_url` |
| `docs` | `redoc_url` | `None` | ReDoc route; requires `openapi_url` |
| `docs` | `llms_url` | `None` | llms.txt route; does not need `openapi_url` |
| `docs` | `openapi_version` | `3.2` | `3.2` or `3.1`: the document's `openapi` version; `Hinoki(openapi_version=...)` overrides it. See [the document version](https://hinoki.caspel.dev/dev/openapi.md#the-document-version) |
| `docs` | `brand` | empty | Branding of the OpenAPI document, Swagger UI and ReDoc: `title`, `logo`, `logo_background`, `favicon`, `accent_color`, `font_family`, `css`, `footer`, `description_markdown`, `contact.{name,url,email}`, `license.{name,identifier,url}`; `Hinoki(docs_brand=...)` overrides it, `None` disables it. See [brand the document and the viewers](https://hinoki.caspel.dev/dev/openapi.md#brand) |
| `server` | `server` | `kiso` | `granian` or `kiso`; `--server` overrides it. See [Kiso server](https://hinoki.caspel.dev/dev/kiso.md) |
| `server` | `interface` | `asgi` | `asgi` or `wsgi`: what `hinoki serve` calls (a Hinoki application or a WSGI callable); `--interface` overrides it. See [WSGI](https://hinoki.caspel.dev/dev/serving.md#wsgi) |
| `pagination` | `page_size` | `20` | Page size an action's `PageNumberPagination()` leaves out; `1` to `max_page_size`. See [Pagination](https://hinoki.caspel.dev/dev/pagination.md) |
| `pagination` | `max_page_size` | `100` | Largest `page_size` a client may ask for |
| `pagination` | `cursor_secret`, `cursor_ttl_seconds` | unset | `settings.Secret` of at least 32 bytes that signs cursors, and an optional lifetime in seconds; see [Pagination](https://hinoki.caspel.dev/dev/pagination.md) |
| `events` | `handler_timeout` | `5.0` seconds | Must be positive; seconds each handler may run. See [Events](https://hinoki.caspel.dev/dev/events.md) |
| `events` | `max_handlers` | `16` | `1` or greater; handlers per event and phase |
| `events` | `max_depth` | `4` | `1` or greater; how deep handlers may emit events |
| `server` | `host` | `127.0.0.1` | Bind address used by `hinoki dev/serve` |
| `server` | `port` | `8000` | `1` to `65535` |
| `server` | `workers` | `1` | `1` to `256`; `dev` uses one worker for reload |
| `server` | `runtime_threads` | unset | Tokio threads per worker; positive. Unset means `2` on Kiso and `1` under Granian and WSGI |
| `server` | `backlog` | `1024` | Must be positive |
| `server` | `access_log` | unset | One line per request on either server. Unset logs in `hinoki dev` only (or whenever `access_log_format` is set); `true` or `false` decides for `dev` and `serve` |
| `server` | `access_log_skip` | unset | Kiso only: paths the log leaves out, exact or a `*` prefix; failures are still logged |
| `server` | `server_timing` | unset | Kiso only: add a `Server-Timing` header with the time taken and the serving lane; unset means `hinoki dev` only, so browser developer tools show it |
| `server` | `sighup` | unset | Kiso only, `hinoki serve`: `"reload"` (also what unset means) replaces the workers one at a time on `SIGHUP`, `"stop"` stops the server instead; see [reload on `SIGHUP`](https://hinoki.caspel.dev/dev/kiso.md#reload-on-sighup) |
| `server` | `reuse_port` | unset | Kiso only: on Linux, multi-worker `hinoki serve` on a non-zero port gives each worker its own `SO_REUSEPORT` socket; `false` forces one shared listening descriptor everywhere; refused under Granian |
| `server` | `recent_requests` | unset | Kiso only: file that also receives each request as a JSON line for `hinoki mcp`'s `recent_requests` tool; works with the access log off |
| `server` | `access_log_slow_ms` | unset | Kiso only: keep only answers at least this slow (ms); failures are still logged |
| `server` | `access_log_format` | unset | Kiso only (Granian refuses it): `pretty`, `plain`, `json` or `logger` (route to the `hinoki.access` Python logger). Unset is `pretty` on a colour terminal and `plain` otherwise |
| `server` | `max_connections` | unset (10000) | Kiso only: open-connection limit, `1` to `1000000`; refused under Granian |
| `server` | `header_read_timeout` | unset (10 seconds) | Kiso only: time to receive request headers, and the keep-alive idle limit; refused under Granian |
| `server` | `body_read_timeout` | unset (10 seconds) | Kiso only: silence allowed while a body is read (at most half of `execution.request_timeout`); refused under Granian |
| `server` | `write_timeout` | unset (30 seconds) | Kiso only: how long a response write may make no progress before the connection is closed; above 0 and at most 3600; refused under Granian |
| `server` | `native_dispatch` | unset (on) | Kiso only: run the `async def` handlers it can prove safe without an asyncio task (see [the native handler lane](https://hinoki.caspel.dev/dev/kiso.md#the-native-handler-lane)); `false` keeps every handler in an asyncio task; refused under Granian |
| `server` | `tls_cert_file`, `tls_key_file` | unset | PEM certificate chain and private key; both or neither, and both must exist. Serves HTTPS on either server; Kiso reads them once at start |
| `server` | `http2` | `false` | Serve HTTP/2 over TLS (ALPN `h2`, with `http/1.1` as fallback); needs `tls_cert_file` and `tls_key_file`, otherwise refused when settings load. No cleartext HTTP/2; on either server |
| `server` | `trusted_proxies` | empty | IP addresses or CIDRs allowed to supply forwarded client/protocol metadata; an IPv6 zone id (`fe80::1%lo0`) is refused when settings load, whichever server runs |
| `server` | `trust_forwarded_host` | `false` | Let a peer in `trusted_proxies` replace `Host` with a single valid `X-Forwarded-Host` (needs `trusted_proxies`; see [forwarded host](https://hinoki.caspel.dev/dev/web-security.md#forwarded-host)) |
| `server` | `forwarded_headers` | `x-forwarded` | The header family a peer in `trusted_proxies` is read from: `x-forwarded` (`X-Forwarded-Proto`, `-For`, `-Host`) or `forwarded` (RFC 7239 `proto=`, `for=`, `host=`); one family only. An unacceptable `Forwarded` header from a trusted peer answers `400 bad_forwarded` (see [the `Forwarded` header](https://hinoki.caspel.dev/dev/web-security.md#the-forwarded-header)) |
| `server` | `request_id_header` | `x-request-id` | HTTP header used for generated request IDs; other framework-owned names are refused |
| `server` | `trust_request_id` | `false` | Accept a validated inbound ID only from a peer in `trusted_proxies` |
| `server` | `lossy_query` | `false` | Decode a query string that is not valid UTF-8 (a stray `%ff`, or non-ASCII bytes) with U+FFFD in place of the bad bytes instead of answering `400 invalid_query`. Per process, on both servers and every lane; form bodies stay strict |
| `cors` | `origins` | empty | Allowed browser origins (`scheme://host[:port]`), or the single entry `*`; empty disables CORS |
| `cors` | `methods` | `GET, POST, PUT, PATCH, DELETE, QUERY` | Methods a preflight allows |
| `cors` | `headers` | `authorization, content-type` | Request headers a preflight allows |
| `cors` | `expose_headers` | empty | Response headers a browser script may read |
| `cors` | `credentials` | `false` | Allow cookies and HTTP authentication; refused together with `*` |
| `cors` | `max_age` | `600` seconds | `0` to `86400`; how long a browser may cache a preflight |
| `compression` | `enabled` | `false` | Compress responses with brotli or gzip; Kiso only (`serve --server granian` refuses it). The other `compression` fields are in [compress responses](https://hinoki.caspel.dev/dev/compression.md#settings) |
| `metrics` | `listen` | unset | `host:port` of the Prometheus metrics listener; Kiso only (`serve --server granian` refuses it). The other `metrics` fields are in [export Prometheus metrics](https://hinoki.caspel.dev/dev/metrics.md#settings) |
| `admin` | `secret` | unset | The server secret (32+ bytes, from the environment or `*_FILE`) that keys the admin's CSRF tokens; an admin without its own `secret=` needs it |
| `admin` | `session_hours` | `12` | `1` to `720`; a signed-in admin session ends this long after sign-in, whatever else happens |
| `admin` | `mfa_keys` | unset | `settings.Secret` or list of `<key id>:<32 bytes, URL-safe base64>` that encrypts TOTP secrets (first encrypts, all decrypt); see [two-factor authentication](https://hinoki.caspel.dev/dev/admin.md#two-factor) |
| `admin` | `mfa_required` | `false` | A password alone never opens the admin; needs `mfa_keys` |
| `admin` | `mfa_pending_minutes` | `10` | `1` to `60`; lifetime of a sign-in that waits for its code and of a pending setup |
| `admin` | `mfa_recent_minutes` | `15` | `1` to `60`; how recent a sign-in must be to change the factor |
| `admin` | `idle_minutes` | `120` | `1` to `session_hours * 60`; ... or this long after its last request |
| `admin` | `stage_dir` | none | a directory every worker can read and write, used for staged confirmations and action outcomes by an `Admin` that names no `stage_dir=`; without it they stay per worker |
| `admin` | `stage_max_entries` | `128` | `1` to `100000`; staged entries kept before the oldest are removed |
| `admin` | `stage_max_bytes` | `33554432` | `1` to `17179869184`; bytes of staged files kept before the oldest are removed |
| `admin` | `min_password_length` | `12` | `8` to `128`; the shortest password the admin's own users may have |
| `admin` | `theme` | unset | The theme of an `Admin` without its own `theme=`: a built-in name (`studio`, `console`, `paper`, `bento`), an [installed theme](https://hinoki.caspel.dev/dev/themes.md#installed-themes) or the path of a [theme directory](https://hinoki.caspel.dev/dev/themes.md); an unknown name is refused when the settings load, a path is read when the application starts |
| `response` | `cookie_format` | `standard` | `settings.CookieFormat.STANDARD` or `.DJANGO`: the `Set-Cookie` form `Response.set_cookie` and `delete_cookie` write ([cookies](https://hinoki.caspel.dev/dev/cookies.md#header-form)) |
| `response` | `datetime_utc` | `+00:00` | `+00:00` or `Z`: how JSON writes a datetime whose offset is zero ([JSON bytes](https://hinoki.caspel.dev/dev/codecs.md#match-another-stacks-json-bytes)) |
| `response` | `datetime_precision` | `us` | `us` or `ms`: keep a datetime's or time's fraction of a second, or cut it to three digits |
| `response` | `datetime_normalize_utc` | `false` | Convert timezone-aware non-UTC datetimes to UTC before formatting; naive datetimes are left unchanged |
| `response` | `json_separators` | `compact` | `compact` (`,` and `:`) or `spaced` (`, ` and `: `, as `json.dumps`) |
| `response` | `ensure_ascii` | `false` | Write non-ASCII text in JSON as `\uXXXX` escapes |
| `response` | `json_charset` | `false` | Send JSON answers as `application/json; charset=utf-8` |
| `security` | `redirect_https` | `false` | Send known HTTP requests to HTTPS with `308`; requires explicit `allowed_hosts` |
| `security` | `hsts_seconds` | `0` | `0` to `63072000`; emit HSTS only when the effective scheme is HTTPS |
| `security` | `hsts_include_subdomains` | `false` | Add `includeSubDomains`; requires nonzero `hsts_seconds` |
| `security` | `hsts_preload` | `false` | Add `preload`; requires subdomains and at least one year of HSTS |
| `security` | `frame_options` | `sameorigin` | `settings.FrameOptions.DENY` or `.SAMEORIGIN`; `None` (empty in the environment or TOML) sends no header |
| `security` | `referrer_policy` | `same-origin` | A supported `settings.ReferrerPolicy` enum value |
| `security` | `trusted_origins` | `()` | Other origins (`https://host[:port]`) whose unsafe requests may use a session or cookie credential ([trusted origins](https://hinoki.caspel.dev/dev/sessions.md#trusted-origins)) |
| `security` | `excluded_headers` | `()` | `settings.SecurityHeader` names (`x-frame-options`, `referrer-policy`, `x-content-type-options`, `strict-transport-security`) every answer leaves out unless a `Mount` or a status rule says otherwise ([exclusions](https://hinoki.caspel.dev/dev/web-security.md#security-header-exclusions)) |
| `security` | `status_exclusions` | `()` | Statuses (`100` to `599`) whose answers leave out `status_excluded_headers` instead, before routing too (`400 disallowed_host`, unmatched `404`) |
| `security` | `status_excluded_headers` | `()` | The `settings.SecurityHeader` names left out of the `status_exclusions` answers; needs `status_exclusions` |
| `security` | `host_refusal_excluded_headers` | `()` | The `settings.SecurityHeader` names left out of `400 disallowed_host` refusals only, leaving valid action `400` answers untouched; takes precedence over `status_exclusions` and `excluded_headers` |
| (top level) | `timezone` | `UTC` | IANA timezone name used by `app.now()` |
| (top level) | `debug` | `false` | Adds exception details to `500` answers; development only |
| (top level) | `allowed_hosts` | `*` | Host names, `.domain` or `*`; other `Host` values receive `400` (except on [`check_host=False`](https://hinoki.caspel.dev/dev/web-security.md#check_host) actions); `*` with `debug` off refuses to start an app that includes the admin or a WebSocket route; with `debug` on, such an app accepts loopback hosts only (`localhost`, `*.localhost`, `127.0.0.0/8`, `[::1]`) |

A porting [profile](https://hinoki.caspel.dev/dev/migrating-from-django-ninja.md#the-profile) is not a setting: `Hinoki(profile=...)` takes an object whose effects include functions and classes, which environment variables cannot carry. Precedence is an explicit `Hinoki(...)` argument, then the profile, then settings, then the default. A profile that sets `response` while `settings.response` differs from `ResponseSettings()` is a startup error naming both; `profile.without("response", "cookies")` lets the settings decide.

`settings.DatabaseSettings` is an optional field you declare in your own settings class, not a `settings.AppSettings` group. Its `url` defaults to `sqlite://./.hinoki/local.sqlite3`; `max_size` defaults to `10` connections per worker and must be at least `1`. `encryption_keys` (a `Secret` or a tuple, sealing key first; default none) is the key ring of [encrypted model fields](https://hinoki.caspel.dev/dev/encryption.md#encrypt-a-model-column), and `hash_keys`, in the same form, the keys of their [lookup hashes](https://hinoki.caspel.dev/dev/encryption.md#look-up-an-exact-value).

`settings.EmailSettings` is optional in the same way: an `email: settings.EmailSettings` field installs the [email module](https://hinoki.caspel.dev/dev/email.md). Its `backend` (`smtp`, `console` or `memory`) is required and has no default; `password` is a `Secret` (`NOTES_EMAIL__PASSWORD` or `NOTES_EMAIL__PASSWORD_FILE`). Every field, its default and its range are in [send email](https://hinoki.caspel.dev/dev/email.md#settings).

`settings.CacheSettings` is optional in the same way: a `cache: settings.CacheSettings` field (declared without a default) installs the [cache module](https://hinoki.caspel.dev/dev/cache.md#configure-the-cache-from-settings), so no `modules=` entry is needed. With nothing set it is the in-process memory cache. Putting your own `CacheModule` in `modules=` next to the field is an error (two caches).

| Group | Field | Default | Constraint or effect |
| --- | --- | --- | --- |
| `cache` | `backend` | `memory` | `memory`, `database` or `redis`; `database` needs the application's `database` group |
| `cache` | `max_value_bytes` | unset (1 MiB) | `1` or greater; the largest value on any backend |
| `cache.memory` | `max_entries`, `max_bytes` | unset (10000 entries, 64 MiB) | `1` or greater; `memory` only |
| `cache.redis` | `url` | required for `redis` | `settings.Secret` (`NOTES_CACHE__REDIS__URL` or `NOTES_CACHE__REDIS__URL_FILE`); `redis://` or `rediss://` |
| `cache.redis` | `pool_size` | unset (8) | `1` or greater connections per worker; `redis` only |
| `cache.redis` | `timeout` | unset (2.0 seconds) | More than 0 and at most 3600; per command; `redis` only |
| `cache.redis` | `tls` | unset | `true` or `false`; unset follows the URL scheme; `redis` only |

A field of a backend that is not selected is an error that names the fields and never the values; the per-backend fields are unset by default so that setting one is detectable.

`settings.RedisSettings` is optional as well: declare `redis: settings.RedisSettings` and list the class in `modules=[RedisModule]`, which builds the [Redis module](https://hinoki.caspel.dev/dev/redis.md#configure-redis-from-settings) from the group. The group is separate from `cache.redis`.

| Group | Field | Default | Constraint or effect |
| --- | --- | --- | --- |
| `redis` | `url` | required | `settings.Secret` (`NOTES_REDIS__URL` or `NOTES_REDIS__URL_FILE`); `redis://` or `rediss://` |
| `redis` | `pool_size` | `8` | `1` to `64` connections per worker |
| `redis` | `timeout` | `2.0` seconds | More than 0 and at most 3600; connecting, waiting for a connection and each command |
| `redis` | `startup_check` | `none` | `none` or `ping`; `ping` stops a worker that cannot reach Redis |

## Where values come from

`load` is the only place configuration is read; `Hinoki(settings=ProjectSettings)`
calls it for you. Highest first:

| Source | Example |
| --- | --- |
| `overrides=` in code (tests) | `ProjectSettings.load(overrides={"theme": "dark"})` |
| the process environment | `NOTES_THEME=dark` |
| a `*_FILE` variable (container secrets) | `NOTES_STRIPE_KEY_FILE=/run/secrets/stripe` |
| the `.env` file the class names | `NOTES_THEME=dark` in `.env` |
| the TOML file the class names | `theme = "dark"` in `settings.toml` |
| the default in the class | `theme: ... = "light"` |

Name a TOML file on the class with `toml="settings.toml"` (a project created with
`--server granian` already does). Tables map to groups: `[database]` with
`max_size = 12` sets `database.max_size`. TOML cannot hold `settings.Secret`
values or the database URL; keep those in the environment or `*_FILE` files.
`load(prefix=..., dotenv=..., toml=...)` overrides what the class declared. A
TOML file named on the class or passed to `load` must exist and parse (an empty
file is fine); a missing `.env` is skipped. Relative `.env` and TOML paths
resolve from the current directory, so start the server from the project root.

Load the class yourself when module code needs a typed value before the
application exists:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/main.py
from hinoki import Hinoki

from notes.settings import ProjectSettings

settings = ProjectSettings.load()
app = Hinoki(settings=settings, title=f"Notes ({settings.theme})")
```

Routes, events, middleware and rules come from `hinoki.toml`, so `Hinoki(...)`
needs no `include=`, `events=` or `rules=` here.

## Variable names

The variable is the prefix plus the field name in capitals; a group nests with a
double underscore.

| Field | Variable |
| --- | --- |
| `support_email` | `NOTES_SUPPORT_EMAIL` |
| `stripe_key` | `NOTES_STRIPE_KEY` |
| `database.url` | `NOTES_DATABASE__URL` |
| `execution.sync_workers` | `NOTES_EXECUTION__SYNC_WORKERS` |
| `logging.format` | `NOTES_LOGGING__FORMAT` |

Values are converted strictly: integers are ASCII digits (no `1_000`, no `0x10`), booleans are `true/false/yes/no/on/off/1/0`, lists are comma separated (use `tuple[str, ...]` to keep them immutable), `Literal[...]` takes one of its choices, and an empty value for `X | None` means `None`.

## Mistakes fail at startup, all at once

A variable that starts with your prefix and looks like one of your settings but names no field is an error (a typo guard; `strict=False` turns it off). It looks like a setting when its first word starts a field's variable (`NOTES_DATABASE_URL`, `NOTES_SERVER__PROT`) or when it is spelt close to one (`NOTES_THEMES`). Other variables that only share the prefix belong to another program and are ignored: systemd's `JOURNAL_STREAM` does not break a project whose prefix is `JOURNAL_`. A missing required value, a bad number or a value that is not one of the choices is an error too, and **every problem is listed together**, with variable names and reasons but never values:

```text
invalid settings:
  NOTES_EXECUTION__SYNC_WORKERS: must be an integer
  NOTES_DATABASE__MAX_SIZE: must be an integer
  NOTES_THEMES: unknown setting
```

## Keep secrets secret

* Declare them as `settings.Secret` (or `settings.Secret | None`). A `settings.Secret` (the same type as `hinoki.schema.Secret`) prints as `**********` in `repr`, `str`, logs and error messages, and as `***` in `describe()` and the settings command; you get the real text only with `secret.reveal()`, at the one place that needs it (where the payment client is built: `app_settings.stripe_key.reveal()`).
* Put secrets in the environment, a secret manager that exports variables, or **files**: with Docker or Kubernetes secrets set `NOTES_STRIPE_KEY_FILE=/run/secrets/stripe`; the file's content (without the trailing newline) is the value. Only a regular file up to 64 KiB is read; setting both `NOTES_STRIPE_KEY` and `NOTES_STRIPE_KEY_FILE` is an error.
* A `.env` file is for development; never commit it. Pickling or serialising a settings object stores its secrets in plain text, so don't.
* A `validate()` method you add to a group shows its message in errors, so never put a field's value in it.

## See what is in effect

```sh
hinoki settings
```

```text
NOTES_DATABASE__URL            environment  ***
NOTES_EXECUTION__SYNC_WORKERS  default      8
NOTES_STRIPE_KEY               file         ***
NOTES_THEME                    .env         dark
```

The second column is where each value came from: `override`, `environment`,
`.env`, `toml`, `file`, `section default` or `default`. The command reads the prefix, `.env` and
TOML file the class declares; `--prefix`, `--dotenv` and `--toml` override them.
`--format json` prints the same for tools, and `--example` writes a ready
`.env.example`: every variable with its default and type, required values blank
to fill in, and the optional ones with no printable default (secrets such as the
database URL, values that default to unset) commented out, so a copied file
keeps their defaults:

```sh
hinoki settings --example > .env.example
```

## Logging and your own loggers {#your-own-loggers}

Declare loggers, handlers and formatters with a standard [`logging.config.dictConfig`](https://docs.python.org/3/library/logging.config.html#logging-config-dictschema) mapping, and point `logging.config` at it:

```python
# notes/logs.py
LOGGING = {
    "version": 1,
    "formatters": {"short": {"format": "%(levelname)s %(name)s %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "short"}},
    "loggers": {"orders": {"handlers": ["console"], "level": "INFO"}},
}
```

```sh
NOTES_LOGGING__CONFIG=notes.logs:LOGGING
```

The value may also name a function that returns the mapping. It is applied when each worker starts, right after Hinoki's own `hinoki` logger setup, with `disable_existing_loggers` off unless your mapping sets it. A mapping that configures the `hinoki` logger replaces Hinoki's handler on it. A target that cannot be imported or is not a mapping raises during startup. Kiso's access log is written by Kiso; set `server.access_log_format = "logger"` to route it through the `hinoki.access` logger.

## Database connection ownership {#8-database-connection-ownership}

A `database: settings.DatabaseSettings` field is all it takes: Hinoki installs
`DatabaseModule` for it (a module declared in `modules=` replaces it). With
nothing configured, the URL is the local SQLite file
`sqlite://./.hinoki/local.sqlite3`, and the module creates its hidden directory
and file when it starts. [Configure a database](https://hinoki.caspel.dev/dev/databases.md) covers the URL,
the connection fields, TLS and each backend.

The module opens a pool in each worker's startup lifespan, fails startup if the
database is unreachable, and closes that worker's pool on shutdown. Nothing
connects when modules or models are imported. Each worker owns its own pool,
so budget `replicas × workers × max_size` against the server database's
connection limit.

One-off scripts have a different lifecycle: they open a short-lived `Database`
themselves ([use the database from a script](https://hinoki.caspel.dev/dev/databases.md#use-the-database-from-a-script)).
`examples/blog/blog/apps/blog/seed.py` does so, applies migrations, inserts synthetic rows and
closes the pool in `finally`. It is a one-time seed for a fresh disposable
database, not a repeatable reset:

```sh
cd examples/blog
export BLOG_DATABASE__URL=postgresql://app:password@localhost/blog
uv run python -m blog.apps.blog.seed
```

Use a disposable database for the example. The seed command is not a production migration mechanism and is not run at app startup.

## Defaults for a group of your own

A field typed as a `settings.Settings` subclass may declare its own default for the group. A child variable replaces one field of it and every other field keeps the default your class declared; only the fields nothing configures fall back to the group class's own defaults.

```python
from hinoki import settings


class Mail(settings.Settings):
    host: str = "smtp.internal.test"
    port: int = 587
    password: settings.Secret = settings.Secret("replace-me")


class ProjectSettings(settings.Settings, prefix="APP_"):
    mail: Mail = Mail(host="smtp.corp.test")
```

With `APP_MAIL__PORT=2525`, `hinoki settings` shows `APP_MAIL__HOST` as `section default` (`smtp.corp.test`), `APP_MAIL__PORT` as `environment` (`2525`) and `APP_MAIL__PASSWORD` as `default` with the value hidden. A `section default` row is a value that differs from the group class's own default, so you can see which default your class replaced and which survived. The merge is per field; there is no policy to switch it.

## Errors and edge cases

- Setting both `NOTES_STRIPE_KEY` and `NOTES_STRIPE_KEY_FILE` is an error; only a regular file up to 64 KiB is read.
- A variable with your prefix that looks like a setting (same first word, or a close spelling) but names no field is an error; other variables that only share the prefix, such as `JOURNAL_STREAM`, are ignored. Pass `strict=False` to `load` to turn the check off.
- The `server` group is applied by `hinoki dev` and `hinoki serve`, not by other ASGI servers ([Serving](https://hinoki.caspel.dev/dev/serving.md#settings-that-apply-to-one-server-only)).

## See also

- [Hosts, CORS and HTTPS](https://hinoki.caspel.dev/dev/web-security.md)
- [Own resources with modules](https://hinoki.caspel.dev/dev/modules.md)
- [Configure a database](https://hinoki.caspel.dev/dev/databases.md#configure-the-application)
