---
status: implemented
---

# HTTP clients

`hinoki.http.clients` provides a bounded, pooling HTTP/1.1 client backed by Rust
(`hinoki-outbound` using `hyper`, `tokio-rustls`, and `webpki-roots`). No
external Python HTTP client dependency is added.

## Using `ClientsModule`

Register `ClientsModule` on your `Hinoki` app so a shared `HTTPClient` is provided
to handlers and closed cleanly at worker shutdown:

```python
from hinoki import Hinoki, Schema, http
from hinoki.http.clients import HTTPClient, ClientsModule, Retry, Timeouts


class Profile(Schema):
    id: str
    email: str


@http.get("/users/{user_id}")
async def fetch_profile(user_id: str, client: HTTPClient) -> Profile:
    res = await client.aget(f"/users/{user_id}")
    res.raise_for_status()
    return res.schema(Profile)


app = Hinoki(
    include=[fetch_profile],
    modules=[
        ClientsModule(
            HTTPClient(
                base_url="https://api.example.com",
                timeouts=Timeouts(connect=2.0, read=10.0, total=20.0),
                retry=Retry(attempts=3),
            )
        )
    ],
)
```

Following Hinoki's `a`-prefix convention, awaitable methods (`aget`, `apost`,
`aput`, `apatch`, `adelete`, `arequest`, `aclose`) have unprefixed blocking
twins (`get`, `post`, `put`, `patch`, `delete`, `request`, `close`) for sync
handlers.

## Safety defaults and redaction

- **Mandatory timeouts**: `Timeouts(connect=5.0, read=30.0, total=60.0)`
  bounds every connect, per-frame read, and whole-request deadline (including
  retries and redirects).
- **Bounded pooling**: at most `max_per_origin` (default `16`) concurrent
  connections per `(scheme, host, port)` origin. Idle connections expire after
  60 seconds and at most 256 idle connections are retained across origins.
- **Bounded replies**: `max_response_bytes` (default `16 MiB`) aborts oversized
  responses with `ClientResponseTooLargeError` before buffering them into memory.
- **Opt-in redirects**: `follow_redirects` is `False` by default. When enabled,
  at most `max_redirects` (default `5`) hops are followed; `Authorization`,
  `Proxy-Authorization`, and `Cookie` headers are stripped on cross-origin
  redirects; `301`/`302`/`303` convert non-`GET`/`HEAD` requests to `GET`.
- **Bounded retries**: `Retry(attempts=1, on_status=(502, 503, 504),
  methods=("GET", "HEAD", "OPTIONS", "PUT", "DELETE"))` uses full-jitter
  exponential backoff in Rust and respects the total request deadline.
- **Secret redaction**: URL userinfo, query strings, and fragments are stripped
  from error messages, `repr(...)`, and `RecordedCall` logs; sensitive headers
  (`Authorization`, `Proxy-Authorization`, `Cookie`, `Set-Cookie`, `X-API-Key`,
  `X-Auth-Token`, `API-Key`) are replaced with `"[REDACTED]"`.

A request's total deadline includes waiting for a pool slot, opening the TCP/TLS
connection, retry delays, redirects, and reading the response body. TCP setup
and TLS negotiation share the configured connect timeout. Cross-origin
redirects also remove `Set-Cookie` alongside the other known sensitive request
headers.

## Host override and repeated response headers

`HTTPClient.arequest(..., host="tenant.example.test")` (and the `aget`, `apost`, ... twins) writes that value as the `Host` header while the connection, the TLS server name and the pool key still use the URL. The value must be `name[:port]`, an IPv4 address or a bracketed IPv6 address with an optional port; a CR, LF, NUL, space, `@` or `/` raises `ValueError` before any connection is made. A `host` entry in `headers=` is still ignored, and the override is dropped if a followed redirect leaves the origin.

`ClientResponse.headers` keeps the last value of a repeated header. `ClientResponse.header_items` lists every header in wire order with repeats kept, so several `Set-Cookie` headers are all there:

```python
res = await client.aget("https://api.example.com/login", host="tenant.example.test")
cookies = [value for name, value in res.header_items if name == "set-cookie"]
```

`ClientsModule.fake(...)` accepts the same `host=` (recorded as a `host` header and passed to an in-memory app) and `FakeReply(header_items=(("set-cookie", "a=1"), ("set-cookie", "b=2")))` for repeated headers.

## Testing with `ClientsModule.fake`

Use `ClientsModule.fake(...)` to stub external services or dispatch against an
in-memory `Hinoki` ASGI app without opening sockets:

```python
fake = ClientsModule.fake(
    routes={("GET", "/users/1"): FakeReply(json={"id": "1", "email": "a@b.test"})}
)
```

Inspect `fake.calls` (`list[RecordedCall]`) to assert requests;
sensitive headers and query strings are redacted in recorded calls.
Fake responses enforce `max_response_bytes` and retry status/method settings.
The fake dispatches directly to a registered route or in-memory ASGI app, so it
does not model sockets, pool contention, connection/read timeouts, redirects, or
network retry delays; use a loopback server for those transport behaviors.
