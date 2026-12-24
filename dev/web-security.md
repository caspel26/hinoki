# Restrict hosts, origins and HTTPS

A new application answers any `Host`, sends no CORS headers, never redirects to
HTTPS and trusts no proxy. That keeps development friction-free; before a
deployment, name what it serves. The built-in groups (`cors`, `security`,
`server`) are set from the environment, `.env` or a TOML file the class names;
a value assigned to such a group in the class body is not read.

```python
# notes/settings.py
from hinoki import settings


class ProjectSettings(
    settings.AppSettings, prefix="NOTES_", dotenv=".env", toml="settings.toml"
):
    pass
```

```toml
# settings.toml
allowed_hosts = ["api.example.com"]

[cors]
origins = ["https://app.example.com"]

[security]
redirect_https = true
hsts_seconds = 31_536_000

[server]
trusted_proxies = ["10.20.0.0/16"]
```

Every field can also come from the environment, which is usually where a
deployment sets them and which wins over the TOML file:

```sh
NOTES_ALLOWED_HOSTS=api.example.com,.example.org
NOTES_CORS__ORIGINS=https://app.example.com,http://localhost:5173
NOTES_SECURITY__REDIRECT_HTTPS=true
```

## Debug, allowed hosts and CORS {#debug-allowed-hosts-and-cors}

These three are off or permissive by default, so an application behaves the same
until you set them.

### `debug` {#debug}

With `debug` on, the `500 internal_error` answer for an unhandled exception also carries a `debug` object:

```json
{
  "error": "internal_error",
  "request_id": "5f0c…",
  "debug": {
    "exception": "builtins.RuntimeError",
    "message": "the cache is cold",
    "traceback": ["Traceback (most recent call last):\n", "…"]
  }
}
```

Declared errors, validation errors and the other framework answers are unchanged, and the exception is logged either way. Exception messages can contain data you would not publish, so keep `debug` off in a deployment; each worker logs a warning at startup while it is on. `debug` changes nothing else: it does not enable documentation pages, relax authentication or skip the host check (with an admin or a WebSocket route and `allowed_hosts` at `*` it narrows the hosts to loopback, see below), and `hinoki dev` does not set it.

### `allowed_hosts` {#allowed_hosts}

The `Host` header of every request must match one entry (the one exception is an action declared [`check_host=False`](https://hinoki.caspel.dev/dev/web-security.md#check_host)):

| Entry | Matches |
| --- | --- |
| `*` (the default) | Any host; nothing is checked |
| `api.example.com` | That host, on any port |
| `.example.org` | `example.org` and every subdomain |
| `127.0.0.1`, `::1` | That address (`[::1]:8000` in the header) |

Matching ignores case, the port and a trailing dot. The header must be exactly one host with an optional port; a request for another host, with two `Host` headers or without a usable one, receives `400 disallowed_host` before routing, authentication and body reading; documentation routes are covered too. Entries are names: a scheme, port, path, non-ASCII text (write an international name in its ASCII IDNA form, `xn--...`) or a partial wildcard such as `*.example.com` fails at load, and `*` cannot be mixed with other entries. A dot entry is as wide as it reads: `.com` allows every `.com` host.

Set the list in a deployment that is reachable under more names than it should answer to. While `allowed_hosts` is `*` (the default, and the case for an app built without settings) and `debug` is off, each worker logs a warning at startup (logger `hinoki.runtime`, shown with the default logging settings): every `Host` header is accepted, so links, redirects and cache keys built from it, such as a password-reset link, can name a host the client chose (Host header injection). Name the hosts the deployment serves to silence it, for example `allowed_hosts=("app.example.com",)`, or `(".example.com",)` for a domain and its subdomains (`NOTES_ALLOWED_HOSTS=app.example.com`). It is only a warning for a plain API, so the default keeps working in development. An app that includes the [admin](https://hinoki.caspel.dev/dev/admin.md) or registers a [WebSocket route](https://hinoki.caspel.dev/dev/websockets.md) is refused at startup instead (the lifespan fails with a message naming `allowed_hosts`, and `hinoki serve` logs the error and exits with status 1; the server may already have logged that it is listening, but it answers no request): the admin's CSRF check and the WebSocket same-origin check compare the `Origin` header with the `Host` header, so with `*` a DNS-rebinding page (`Host: evil.example`, `Origin: https://evil.example`) would pass both. Name the served hosts. `debug` lifts the refusal for local development only, and then the app accepts loopback hosts only: with `debug` on and `allowed_hosts` at `*`, an app that serves an admin or a WebSocket route accepts only the Host names `localhost`, `*.localhost`, any `127.0.0.0/8` address and `[::1]` (with or without a port, in any case, with or without a trailing dot) for the whole app (apart from [`check_host=False`](https://hinoki.caspel.dev/dev/web-security.md#check_host) actions), and any other `Host` receives `400`, so a DNS-rebinding page cannot reach a development server; set `allowed_hosts` to serve other names (an explicit list is always used as given). An app without an admin or a WebSocket route still accepts any `Host` under `debug`. Each worker logs a startup warning while the loopback-only rule applies. With `debug` on the any-host warning is not logged, and the in-process test clients (`ASGIClient`, `SyncClient`) and the MCP `run_scenario` tool, which receive no network `Host` header, do not log it either.

The in-process test clients send no `Host` header, so a test of an application with a restrictive list passes one: `await client.get("/x", headers={"host": "api.example.com"})`.

#### Probes and health checks: `check_host=False` {#check_host}

A load balancer or orchestrator often probes with a `Host` you cannot list, such as the instance's IP address and port. A `GET` action with a literal path can answer such a probe whatever the host, while every other action keeps the list:

```python
# probes/main.py
from hinoki import Hinoki, Public, RouteGroup, http
from hinoki.settings import AppSettings


@http.get("/health", access=Public("probed by the load balancer"), check_host=False)
async def health() -> dict[str, str]:
    return {"status": "ok"}


internal = RouteGroup("/internal")


@internal.get("/live", check_host=False)  # /internal/live
async def live() -> dict[str, bool]:
    return {"live": True}


@http.get("/items")
async def items() -> list[str]:
    return []


def create_app() -> Hinoki:
    return Hinoki(
        settings=AppSettings(allowed_hosts=("app.example.com",)),
        include=[health, internal, items],
    )
```

| Request, with a `Host` outside the list | Answer |
| --- | --- |
| `GET` or `HEAD /health` from `10.1.2.3:8000` | served by the action |
| `GET /items`, `GET /health/` | `400 disallowed_host` |
| `POST /health`, `OPTIONS /health` (a CORS preflight too) | `400 disallowed_host`; with a listed host they stay `405` and the preflight answer |
| a WebSocket upgrade on `/health` | `400 disallowed_host` on Kiso; an ASGI WebSocket handshake with such a host is always refused |

- **Exact path.** Only the action's final path (after prefixes and `Mount`) is exempt, compared with the path the router reads: Kiso and an ASGI server that gives `raw_path` compare it undecoded, so `/heal%74h` is refused. A WSGI server decodes `PATH_INFO` before Hinoki sees it, so there `/heal%74h` is `/health`.
- **One host.** Two `Host` headers, or a value with a comma, are refused like on any other action. Kiso also answers `400 bad_host` to an HTTP/1.1 request without exactly one `Host`. On ASGI and WSGI an HTTP/1.1 request that arrives with no `Host` at all is refused too, but a server may pass a missing header on as an empty one (Granian does), which the exempt action answers like any other unlisted host.
- **No HTTPS redirect.** With [`security.redirect_https`](https://hinoki.caspel.dev/dev/web-security.md#browser-security-headers-and-https), a plain HTTP request with an unlisted host is answered over HTTP, because the `Location` would carry that host. A listed host is redirected as on every other action. Credentials sent to an exempt action under an unlisted host are therefore accepted over plain HTTP.
- **Everything else applies.** `access`, rate limits, middleware, CORS and security headers, the request ID and [`error_formatter`](https://hinoki.caspel.dev/dev/errors.md#customize-the-error-response-shape) work as on any action. A trusted [forwarded host](https://hinoki.caspel.dev/dev/web-security.md#forwarded-host) is judged like `Host`.
- **`Request.host` is unchecked.** On such an action it is whatever the client sent: do not build links, redirects or cache keys from it. Return nothing you would not give to a page that reaches the server through DNS rebinding.

`Hinoki.include` refuses the option (so `hinoki check`, `hinoki routes` and importing the application report it) on a path with a `{parameter}`, a `%` or non-ASCII text; on an action that reads the session, through a `Session` parameter or its `access`; and on a path that a [WebSocket route](https://hinoki.caspel.dev/dev/websockets.md) also matches, such as `/{room}` next to `/health`. Only `http.get`, `RouteGroup.get` and `@http.get` on an `API` method take it: generated CRUD, the admin, the documentation pages and the [startup probe](https://hinoki.caspel.dev/dev/serving.md#optional-startup-probe) always check the host. [`hinoki check`](https://hinoki.caspel.dev/dev/inspect.md#check) and [`hinoki routes`](https://hinoki.caspel.dev/dev/inspect.md#routes) list the exempt actions. A probe can also [leave out some answer headers](https://hinoki.caspel.dev/dev/web-security.md#route-header-opt-out).

### `cors` {#cors}

CORS is off while `cors.origins` is empty: no header is added and `OPTIONS` requests receive `405`. With origins configured:

- A request whose `Origin` is listed receives `access-control-allow-origin` with that origin and `vary: origin`, on every answer including errors, so a browser client can read a `401` or `422` body. `credentials = true` adds `access-control-allow-credentials: true`; `expose_headers` is sent as `access-control-expose-headers`.
- A request from any other origin, or without an `Origin`, is served normally without the permission headers and still carries `vary: origin`, so a shared cache never hands one origin's answer to another; the browser refuses to hand the response to the page. CORS tells browsers what to allow. It is not authentication and does not stop a non-browser client.
- A preflight (`OPTIONS` with `Origin` and `Access-Control-Request-Method`) is answered with `204`, the configured `methods`, `headers` and `max_age`, without reaching a route or its access policy. A preflight from an origin that is not listed receives `403 cors_origin_denied`.

Origins are compared exactly, in lower case as browsers send them: `https://app.example.com` and `https://app.example.com:8443` are different origins, and a trailing slash or path is refused at load. Browsers leave a default port out of `Origin`, so list `https://app.example.com`, not `https://app.example.com:443`. The single entry `*` answers every origin with `access-control-allow-origin: *`; it cannot be combined with `credentials`, and browsers will not send cookies or HTTP authentication to it.

The application policy applies to every route that does not declare its own, including the ASGI and WSGI adapters (see [per-route CORS](https://hinoki.caspel.dev/dev/web-security.md#cors-per-route) below). An answer that already sets `access-control-allow-origin` itself (a `Response` with that header) is sent as it is, without the policy's headers.

### Per-route CORS {#cors-per-route}

An action can carry its own policy with `cors=http.Cors(...)`, for a public feed, a partner endpoint or a route that must not be readable from the origins the rest of the application allows. `http.Cors` takes the fields of `settings.CorsSettings` (`origins`, `methods`, `headers`, `expose_headers`, `credentials`, `max_age`) and requires at least one origin:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/feed/api.py
from hinoki import Schema, http

from notes.security import reader  # an `Access` policy

partner = http.Cors(origins=("https://partner.example",), credentials=True)


class Feed(Schema):
    feed: str


@http.get("/feed/partner", access=reader, cors=partner)
async def partner_feed() -> Feed:
    return Feed(feed="partner")
```

- **Precedence.** The route's policy replaces the application's for that route; nothing is merged, so the application's origins do not apply to it. An action without `cors=` keeps the application policy, and a route with `cors=` works even while the application's `cors.origins` is empty.
- **Preflight.** A preflight is answered for the route the browser asks about: `Access-Control-Request-Method` names the method, the request path names the route. A route with its own policy answers with its own `methods`, `headers`, `max_age` and origin check (`403 cors_origin_denied` for an origin it does not list). A method that no route has on that path is answered by the application policy. A preflight never runs the route's `access` policy, a transaction or the handler.
- **Answers.** Every answer from a matched route, errors from `access` or validation included, carries that route's headers and `vary: origin`. Answers before a route is known (`404`, `405`) carry the application's.
- **Groups and generated CRUD.** `RouteGroup("/feed", cors=http.Cors(...))` is the default of its actions (`cors=None` on an action returns it to the application policy), and `crud(..., cors=http.Cors(...))` gives all generated actions the policy.

Kiso decides these natively; the ASGI and WSGI adapters apply the same rules in Python.

## Security headers and HTTPS {#browser-security-headers-and-https}

Every HTTP response gets `X-Content-Type-Options: nosniff`, the configured `X-Frame-Options` and `Referrer-Policy`, including errors, OpenAPI/docs and admin responses. Defaults are `SAMEORIGIN` and `same-origin`, preserving the admin's existing referrer privacy default. These fields are owned by the app security policy: configured values replace same-named headers returned by a route. A `GET` action can [leave some of them out](https://hinoki.caspel.dev/dev/web-security.md#route-header-opt-out), and a status or a `Mount` can [exclude some](https://hinoki.caspel.dev/dev/web-security.md#security-header-exclusions). To send no `X-Frame-Options` at all, on any answer including those given before routing (an unmatched path, a rejected host, a `405`), set `frame_options` to `None` in code, or to an empty value in the environment (`NOTES_SECURITY__FRAME_OPTIONS=`) or in TOML (`frame_options = ""`). Do it only when another layer owns framing, such as a CSP `frame-ancestors` directive.

The choices are enums rather than arbitrary strings, and environment/TOML values must match the listed wire values exactly. `FrameOptions` provides `deny` and `sameorigin`. `ReferrerPolicy` provides `no-referrer`, `no-referrer-when-downgrade`, `same-origin`, `origin`, `strict-origin`, `origin-when-cross-origin`, `strict-origin-when-cross-origin` and `unsafe-url`. `unsafe-url` can disclose the full referring URL to another origin; use it only when that is intended.

```toml
# settings.toml
[security]
redirect_https = true
hsts_seconds = 31_536_000
hsts_include_subdomains = true
frame_options = "deny"
referrer_policy = "strict-origin"
```

For configuration loaded from the environment, set `NOTES_ALLOWED_HOSTS=api.example.com` and `NOTES_SECURITY__REDIRECT_HTTPS=true`. A wildcard host policy cannot be combined with the redirect: Hinoki requires an explicit host allowlist before constructing an absolute `Location`, which avoids redirecting an attacker supplied `Host` value (a [`check_host=False`](https://hinoki.caspel.dev/dev/web-security.md#check_host) action reached with an unlisted host is not redirected). The redirect is `308`, preserves the method and raw path/query, and runs before route lookup, authentication and body reading. A configured CORS preflight is answered before redirecting so browser preflight requests remain usable.

#### Probes: `security_headers=False` and `request_id=False` {#route-header-opt-out}

A probe that a load balancer reads byte for byte, or that must stay as small as possible, can ask a `GET` action to leave some of these headers out. Both options take `True` (the default) or `False`, and go together with [`check_host=False`](https://hinoki.caspel.dev/dev/web-security.md#check_host) on the same action:

```python
# probes/main.py
from hinoki import Hinoki, Public, http


@http.get(
    "/health",
    access=Public("probed by the load balancer"),
    check_host=False,
    security_headers=False,
    request_id=False,
)
async def health() -> dict[str, str]:
    return {"status": "ok"}


def create_app() -> Hinoki:
    return Hinoki(include=[health])
```

| Option | `False` leaves out of this action's answers | Stays |
| --- | --- | --- |
| `security_headers` | `X-Frame-Options` and `Referrer-Policy` | `X-Content-Type-Options: nosniff` and, on an HTTPS request when `hsts_seconds` is set, `Strict-Transport-Security` |
| `request_id` | the `server.request_id_header` header | the ID itself: it is still generated (or trusted inbound), logged, in `ErrorEvent.request_id`, the middleware request and the `request_id` field of the built-in error bodies |

- **Which answers.** Every answer given once the action is chosen, on Kiso, ASGI and WSGI: the handler's answer (a `HEAD` borrows the `GET` action), streams and files (WSGI cannot serve those), and the errors after routing (`401`, `406`, `422`, `429`, a handler's `APIError`, `500`, `504` for a handler that exceeds `request_timeout` and, on Kiso, `503 overloaded`). A `GET` handler never reads the request body, so a `GET` that carries a body above `max_body_bytes` raises no `413`: it is answered by the action like any other request (checked on Kiso and ASGI; WSGI answered the same in a probe). Answers given before an action is chosen keep the application's headers (a [status rule](https://hinoki.caspel.dev/dev/web-security.md#security-header-exclusions) can change them): an unmatched `404`, a `405` for another method on the path, `400 disallowed_host` and `bad_host`, a preflight, the HTTPS redirect, `414`, `431` and `503 not_ready`; so do the startup probe, the OpenAPI document and the documentation pages. The error body and `Allow` of a `404` or `405` are the [error formatter](https://hinoki.caspel.dev/dev/errors.md#customize-the-error-response-shape)'s to shape; these options do not reach them.
- **GET only.** `http.get`, `RouteGroup.get` and `@http.get` on an `API` method take them; the other decorators raise `TypeError` and `RouteGroup.post(..., request_id=False)` and the like raise `ValueError`. There is no group or class default, and generated CRUD and the admin never opt out.
- **The framework still owns the names.** A handler cannot hand the policy names or the request-id header back: `X-Frame-Options`, `Referrer-Policy`, `X-Content-Type-Options` and `Strict-Transport-Security` that it sets are dropped, so a route cannot send `Strict-Transport-Security: max-age=0` and clear a host's pin. The request-id header is never the handler's: a handler that sets `x-request-id` fails with `500`, and a custom `server.request_id_header` name it sets is dropped.
- **Security trade-off.** Without `X-Frame-Options` the answer can be framed, and without `Referrer-Policy` the browser's default applies to links on it; both matter only for a route that a browser renders. Use the option on machine-read routes, never on one that returns HTML. `nosniff` and HSTS stay because they protect the host and the content type, not one probe. Without the request-id header a client report cannot be matched to a log line from the answer alone (the log and the error body still carry the ID), and the [parity tool](https://hinoki.caspel.dev/dev/parity.md)'s `x-request-id = "present"` property fails for such a route. Neither option touches the host check, CORS, access policies, rate limits or the error formatter.

[`hinoki check`](https://hinoki.caspel.dev/dev/inspect.md#check) and [`hinoki routes`](https://hinoki.caspel.dev/dev/inspect.md#routes) list the actions that opt out.

#### Leave headers out by scope: `host_refusal_excluded_headers`, status, `Mount` and `excluded_headers` {#security-header-exclusions}

Four scopes can name the policy headers an answer leaves out, by their lowercase wire names (`settings.SecurityHeader`: `x-frame-options`, `referrer-policy`, `x-content-type-options`, `strict-transport-security`). The nearest scope that names a set decides it, replacing the wider ones:

1. `security.host_refusal_excluded_headers` on a `400 disallowed_host` answer only (when non-empty);
2. a status listed in `security.status_exclusions`: the answer leaves out `security.status_excluded_headers`;
3. otherwise, the innermost `Mount(..., excluded_security_headers=...)` that holds the action;
4. otherwise, `security.excluded_headers`.

Nothing is excluded by default. Use `host_refusal_excluded_headers` to leave headers such as `X-Frame-Options` out of `400 disallowed_host` refusals without removing them from `400` answers returned by your own actions (on both Kiso and ASGI):

```toml
# settings.toml
[security]
host_refusal_excluded_headers = ["x-frame-options"]
```

In the environment: `NOTES_SECURITY__HOST_REFUSAL_EXCLUDED_HEADERS=x-frame-options`.

A status rule reaches every answer with a listed status, including pre-routing answers such as `bad_host` or an unmatched `404` or `405` (where no `Mount` is known yet) as well as answers an action gives:

```toml
# settings.toml
[security]
status_exclusions = [404]
status_excluded_headers = ["x-frame-options"]
```

In the environment the lists are comma separated: `NOTES_SECURITY__STATUS_EXCLUSIONS=400,404` and `NOTES_SECURITY__STATUS_EXCLUDED_HEADERS=x-frame-options`. Listing statuses with an empty `status_excluded_headers` sends every configured header on them, even where a `Mount` or `excluded_headers` leaves some out.

A `Mount` scopes the set for the actions it holds; an inner `Mount` that names its own replaces the outer one, and `()` sends every configured header again:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/routes.py
from hinoki import Includable, Mount

from notes.apps.widgets import embed_routes, settings_routes

routes: list[Includable] = [
    Mount(
        "/widgets",
        embed_routes,
        Mount("/settings", settings_routes, excluded_security_headers=()),
        excluded_security_headers=("x-frame-options",),
    ),
]
```

- **Strict names and statuses.** An unknown or repeated name, a bare string instead of a list, a status outside `100` to `599` or a repeated one, and `status_excluded_headers` without `status_exclusions` are refused when the settings load or the `Mount` is built.
- **Both servers alike.** Kiso and ASGI/WSGI apply the same sets to every answer, `HEAD` and the native lane included, as well as the answers Kiso gives itself (the host check, unmatched paths, the startup probe, the HTTPS redirect).
- **What it does not add.** An exclusion only leaves out headers the policy sends: `frame_options = None` keeps `X-Frame-Options` off everywhere and `Strict-Transport-Security` still needs `hsts_seconds` and HTTPS. An action with [`security_headers=False`](https://hinoki.caspel.dev/dev/web-security.md#route-header-opt-out) still leaves out `X-Frame-Options` and `Referrer-Policy` whatever its scope says.
- **The same trade-off.** Without `X-Frame-Options` an answer can be framed; exclude it only where a browser does not render the answer or another layer, such as a CSP `frame-ancestors` directive, owns framing.

HSTS defaults off. Hinoki emits it only when the request's effective scheme is HTTPS. Behind TLS termination, configure the exact proxy addresses in `server.trusted_proxies`; an untrusted `X-Forwarded-Proto` does not enable HSTS or suppress the redirect. `hsts_preload` also requires `hsts_include_subdomains` and a `max-age` of at least one year. Use HSTS only after confirming that HTTPS is available for every covered host: browsers retain the policy after the response.

## Reverse proxies and request IDs {#reverse-proxies-and-request-ids}

Forwarded metadata is ignored unless the immediate socket peer matches `server.trusted_proxies`. Configure only the addresses or CIDRs of proxies that remove client-supplied forwarding headers and write their own values. For example:

```toml
# settings.toml
# The private address used by this deployment's ingress, not every private network.
[server]
trusted_proxies = ["10.20.0.0/16"]
request_id_header = "x-correlation-id"
trust_request_id = true
```

From a trusted peer (with the default `server.forwarded_headers = "x-forwarded"`; see [the `Forwarded` header](https://hinoki.caspel.dev/dev/web-security.md#the-forwarded-header) for the RFC 7239 family), Hinoki accepts a single `X-Forwarded-Proto` value of `http` or `https` and walks a bounded `X-Forwarded-For` chain from the peer side to the first untrusted address. `Request.scheme` and `Request.client` use those validated values. Invalid, repeated or ambiguous values fall back to the socket scope. `X-Forwarded-Host` is not used unless you opt in (below): `Host` stays the host of the request.

### Forwarded host

Behind a proxy that rewrites `Host` (for example to the service's internal name), set `server.trust_forwarded_host` so the host the browser used is the host Hinoki sees:

```toml
# settings.toml
allowed_hosts = ["app.example.com"]

[server]
trusted_proxies = ["10.20.0.0/16"]
trust_forwarded_host = true
```

The setting needs `trusted_proxies` (an empty list is refused when settings load). With `allowed_hosts` left at `*`, any host a trusted proxy forwards is accepted and Hinoki logs a warning when the application starts: list the hosts. For a request from a trusted peer, the effective host is the single `X-Forwarded-Host` value, trimmed, when it is one host name or bracketed IPv6 address with an optional port; case, a port and a trailing dot are as acceptable as in `Host`. Several `X-Forwarded-Host` headers, a comma list, an empty value or anything that is not a host fall back to `Host` (requests Python handles log it as a warning; answers Kiso gives natively do not). A request from any other peer keeps its `Host`: the header is ignored, never an error.

`WSGIAdapter` refuses to start with the setting, and with `trusted_proxies` at all, under the default `x-forwarded` family: a WSGI environ files `X_Forwarded_*` and `X-Forwarded-*` under one key, so a client header could replace the proxy's value. Set `server.forwarded_headers = "forwarded"`, or serve with ASGI or Kiso.

One effective host feeds everything that reads the host, on Kiso and on Granian's ASGI interface alike: the `allowed_hosts` check (an effective host that is not listed answers `400 disallowed_host`), `Request.host` and `request.headers["host"]`, the `redirect_https` `Location`, the same-origin test of session and cookie-authenticated unsafe requests, the admin's CSRF check, the WebSocket `Origin` rule and the application MCP's in-process calls. A request without a `Host` header (HTTP/1.0; Kiso refuses it on HTTP/1.1) takes the forwarded host. The proxy must overwrite `X-Forwarded-Host` with its own value, as it does for `X-Forwarded-For`, and list only that proxy in `trusted_proxies`.

### The `Forwarded` header {#the-forwarded-header}

A proxy that writes the RFC 7239 `Forwarded` header instead of `X-Forwarded-*` needs `server.forwarded_headers = "forwarded"`:

```toml
# settings.toml
allowed_hosts = ["app.example.com"]

[server]
trusted_proxies = ["10.20.0.0/16"]
forwarded_headers = "forwarded"
trust_forwarded_host = true
```

`forwarded_headers` chooses **one** family for everything a trusted proxy may supply: `"x-forwarded"` (the default, as described above) or `"forwarded"`. Under `"forwarded"` the scheme comes from `proto=`, the client from `for=` and, with `trust_forwarded_host`, the host from `host=`; `X-Forwarded-Proto`, `X-Forwarded-For` and `X-Forwarded-Host` are ignored, and under `"x-forwarded"` `Forwarded` is ignored. Pick the family your proxy writes **and strips**: a proxy only sanitises the headers it writes, so reading both families would let a client inject through the one the proxy leaves alone. `forwarded_headers = "forwarded"` without `trusted_proxies` has no effect; Hinoki logs a warning when the application starts.

The header is a list: every `Forwarded` header line is read, in order, as one list of elements (`for=192.0.2.60;proto=https;host=app.example.com`, one element per proxy hop, the last written by the proxy that connected). Hinoki walks the list from the right while an element's `for=` is an address in `trusted_proxies`; the first element whose `for=` is not (an untrusted address, `unknown`, an obfuscated `_id`, or none) was written by the outermost trusted proxy and is the only one that supplies the client, the scheme and the host. An element to its left, which a client may have sent, is never used. If every `for=` is a trusted proxy the client stays the socket peer.

The syntax is strict, as RFC 7239 defines it, and read from the raw header lines on every lane:

- a value is a token or a quoted string; no blanks around `;` or `=`; parameter names are case-insensitive; `for`, `by`, `proto` and `host` may appear once per element, while an unknown parameter is checked for syntax, ignored and may repeat; an element carries at most 16 parameters;
- a value that contains `:`, `[` or `]` must be quoted: `for="192.0.2.60:8080"`, `for="[2001:db8::1]:4711"` and `host="app.example.com:8443"` are valid, while the unquoted `for=192.0.2.60:8080` is **not** and is refused;
- `proto` is `http` or `https` (any case); `host` is validated like a `Host` header; the port of `for=` is dropped;
- a quoted string cannot span two header lines; a control byte, a non-ASCII byte, an empty header or more than 32 elements is invalid.
- an IPv4-mapped IPv6 hop (`for="[::ffff:10.0.0.5]"`, or `::ffff:10.0.0.5` in an `X-Forwarded-For` chain) is read as its IPv4 address when walking the chain, so it is a trusted hop of `10.0.0.0/8`. The socket peer is not changed by this: it is still matched as written (see [behind a reverse proxy](https://hinoki.caspel.dev/dev/kiso.md#behind-a-reverse-proxy)).

From a trusted peer, a `Forwarded` header that is not acceptable is answered `400 bad_forwarded`, on Kiso and on ASGI (a WebSocket handshake is refused), including when `trust_forwarded_host` is off. It is never attributed to the proxy, so a malformed header cannot turn into the proxy's address in allow-lists or in an address-keyed rate limit. A request from any other peer keeps its socket values: its `Forwarded` header is ignored, never an error. Note that a client's own malformed `Forwarded` that a proxy passes through ahead of its own element is refused too; the proxy should overwrite the header, or only append to a valid one.

The port of a forwarded host takes no part in `allowed_hosts`, and the `redirect_https` `Location` keeps it except `:80`: `host="app.example.com:8443"` redirects to `https://app.example.com:8443/...`. `WSGIAdapter` refuses `trusted_proxies` (and `trust_forwarded_host`) under `forwarded_headers = "x-forwarded"` because WSGI maps both `X_Forwarded_*` and `X-Forwarded-*` to the same `HTTP_X_FORWARDED_*` key; set `server.forwarded_headers = "forwarded"` (the name `HTTP_FORWARDED` has no hyphen to confuse) or serve with ASGI or Kiso. A WSGI server hands the adapter repeated `Forwarded` headers already joined into one value. Granian joins them with a comma, the list form (checked with two raw `Forwarded` lines); another WSGI server has not been checked, and the adapter cannot tell a quoted string that spanned two lines from one that did not.

On a listener bound to `::`, an IPv4 peer can appear as `::ffff:a.b.c.d`, which a plain IPv4 entry does not match (the proxy is then untrusted); see [behind a reverse proxy](https://hinoki.caspel.dev/dev/kiso.md#behind-a-reverse-proxy).

Request IDs are generated by default. With `trust_request_id=True`, one inbound configured header is accepted only from a trusted immediate peer and only when it is 1–128 visible ASCII characters without commas or controls. Otherwise Hinoki generates a new ID. The selected value appears in `Request.request_id`, built-in error JSON and the configured response header. The proxy must sanitize the incoming header before forwarding it; do not trust a broad network range merely because it is private.

Set `logging.include_request_id=true` to add the resolved ID to Hinoki's own log records while a request is being handled. Text logs append `request_id=<id>` and JSON logs include a `request_id` field. The ID matches the response's configured request ID header. Startup and other records outside a request omit the field. This setting is off by default, and it does not change application or third-party logger handlers.

## Errors and edge cases

- An invalid `allowed_hosts` entry, a `*` mixed with names, or a CORS origin with a path fails when settings load, before any worker starts.
- A served app with the admin or a WebSocket route, `allowed_hosts` at `*` and `debug` off does not start; with `debug` on it answers `400` to every `Host` that is not loopback (`localhost`, `*.localhost`, `127.0.0.0/8`, `[::1]`). The in-process test clients are exempt.
- `redirect_https=True` with `allowed_hosts` left at `*` is refused at load: the redirect needs a host it can trust.
- A request for an unlisted host receives `400 disallowed_host`, except a `GET` or `HEAD` of a [`check_host=False`](https://hinoki.caspel.dev/dev/web-security.md#check_host) action; a preflight from an unlisted origin receives `403 cors_origin_denied`.
- `check_host=False` on a parameterised path, a session-reading action or a path a WebSocket route matches raises `RegistrationError`.
- Tests with a restrictive host list pass the header: `await client.get("/health", headers={"host": "api.example.com"})`.

## See also

- [Settings](https://hinoki.caspel.dev/dev/settings.md): how values are loaded, named and inspected.
- [Kiso server](https://hinoki.caspel.dev/dev/kiso.md#behind-a-reverse-proxy): addresses behind a proxy on Kiso.
- [Errors](https://hinoki.caspel.dev/dev/errors.md): the JSON bodies of these answers.
