---
status: implemented
---

# HTTP clients

`hinoki.http.clients` provides bounded, pooling HTTP/1.1 clients backed by Rust
(`hinoki-outbound` using `hyper`, `tokio-rustls`, and `webpki-roots`). No
external Python HTTP client dependency is added.

## Declaring clients

Declare one `HTTPClient` subclass per service you call and give the instances to
`ClientsModule`. A handler asks for the class it needs, and the module closes
every client at worker shutdown:

```python
from hinoki import Hinoki, Schema, http
from hinoki.http.clients import ClientsModule, HTTPClient, Retry, Timeouts


class Billing(HTTPClient):
    pass


class Ledger(HTTPClient):
    pass


class Invoice(Schema):
    id: str
    total: int


@http.get("/invoices/{invoice_id}")
async def read_invoice(invoice_id: str, billing: Billing) -> Invoice:
    res = await billing.aget(f"/invoices/{invoice_id}")
    res.raise_for_status()
    return res.schema(Invoice)


app = Hinoki(
    include=[read_invoice],
    modules=[
        ClientsModule(
            Billing(
                base_url="https://billing.example.com",
                timeouts=Timeouts(connect=2.0, read=10.0, total=20.0),
                retry=Retry(attempts=3),
            ),
            Ledger(base_url="https://ledger.example.com"),
        )
    ],
)
```

An application that calls a single service can pass a plain `HTTPClient(...)` and
ask for `HTTPClient`. `ClientsModule` takes at most one instance of each class.
A service function outside a handler takes the client as an argument; a client
also works on its own, as an `async with` block.

## Errors

A client returns every reply it receives; failures to get one raise a subclass of
`HTTPClientError` (`ClientConnectError`, `ClientTimeoutError`, `ClientTLSError`,
`ClientProtocolError`, `ClientRedirectError`, `ClientResponseTooLargeError`).
Give a client class an `error=` to turn both kinds of failure into one
application exception, and map single statuses per call:

```python
class BillingUnavailable(Exception):
    pass


class InvoiceMissing(Exception):
    pass


class Billing(HTTPClient, error=BillingUnavailable):
    pass


async def total(billing: Billing, invoice_id: str) -> int:
    res = await billing.aget(f"/invoices/{invoice_id}", errors={404: InvoiceMissing})
    return res.schema(Invoice).total
```

- With `error=`, a call that gets no reply, or a status of `400` and above,
  raises `BillingUnavailable()`. Subclasses inherit it.
- `errors={status: ExceptionClass}` wins over the class error, works without one
  and may name any status. `errors={404: None}` returns that reply.
- The exceptions are built without arguments. The cause is chained: an
  `HTTPClientError`, or a `ClientStatusError` carrying the status.
- Each mapped failure is logged on the `hinoki.http.clients` logger, as a warning
  below `500` and an error otherwise, with the class, method and redacted URL.
  Bodies and headers are never logged.

## TLS

By default a client verifies servers against the public `webpki-roots` bundle and
presents no certificate. `TLS` changes that for one client:

```python
from hinoki.fields import Secret
from hinoki.http.clients import TLS, HTTPClient


def ledger(url: str, cert: str, key: Secret, private_ca: str) -> HTTPClient:
    return HTTPClient(base_url=url, tls=TLS(cert=cert, key=key, ca=private_ca))
```

- `cert` and `key` are PEM text (the certificate may carry its chain), given
  together, for servers that require mutual TLS. Encrypted keys are not
  supported. `key` accepts a `Secret` (`from hinoki.fields import Secret`) and
  never appears in `repr` or error messages. Nothing is written to disk.
- `ca` is a PEM bundle added to the public roots.
- `verify=False` accepts any server certificate and logs a warning when the
  client is built: anyone on the network path can then impersonate the service.
- Unreadable material, or a key that does not match its certificate, raises
  `ValueError` when the client is built.
- Each client keeps its own TLS configuration and connection pool. Its
  certificate is offered to every server it connects to that asks for one,
  including absolute URLs and followed redirects: use a client with a
  certificate only for the service that expects it.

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

A fake client accepts the same `host=` (recorded as a `host` header and passed to an in-memory app) and `FakeReply(header_items=(("set-cookie", "a=1"), ("set-cookie", "b=2")))` for repeated headers.

## Testing with fake clients

`HTTPClient.fake(...)`, called on your client class, returns a client that opens
no socket: it answers from registered routes or an in-memory `Hinoki` app. Give it
to `ClientsModule` in place of the real one:

```python
from hinoki.http.clients import ClientsModule, FakeReply

billing = Billing.fake(
    {("GET", "/invoices/1"): FakeReply(json={"id": "1", "total": 40})}
)
module = ClientsModule(billing)
```

Inspect `billing.calls` (`list[RecordedCall]`) to assert requests, and clear them
with `billing.reset()`; sensitive headers and query strings are redacted in
recorded calls. Fake replies enforce `max_response_bytes`, retry status and
method settings, and error mapping. The fake dispatches directly to a registered
route or in-memory app, so it does not model sockets, TLS, pool contention,
connection or read timeouts, redirects, or network retry delays; use a loopback
server for those transport behaviors.
