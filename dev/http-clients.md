# HTTP clients

`hinoki.http.clients` provides bounded, pooling HTTP/1.1 clients backed by Rust
(`hinoki-outbound` using `hyper`, `tokio-rustls`, and `webpki-roots`). No
external Python HTTP client dependency is added.

## Using clients

Create one `HTTPClient` per service you call and use it directly. Give the
instances to `ClientsModule` so they close at worker shutdown. Building a client
opens no connection:

```python
from hinoki import Hinoki, Schema, http
from hinoki.http.clients import ClientsModule, HTTPClient, Retry, Timeouts


class Invoice(Schema):
    id: str
    total: int


class Account(Schema):
    id: str
    balance: int


billing = HTTPClient(
    base_url="https://billing.example.com",
    timeouts=Timeouts(connect=2.0, read=10.0, total=20.0),
    retry=Retry(attempts=3),
)
ledger = HTTPClient(base_url="https://ledger.example.com")


@http.get("/invoices/{invoice_id}")
async def read_invoice(invoice_id: str) -> Invoice:
    res = await billing.aget(f"/invoices/{invoice_id}")
    res.raise_for_status()
    return res.schema(Invoice)


@http.get("/accounts/{account_id}")
async def read_account(account_id: str) -> Account:
    res = await ledger.aget(f"/accounts/{account_id}")
    res.raise_for_status()
    return res.schema(Account)


app = Hinoki(
    include=[read_invoice, read_account],
    modules=[ClientsModule(billing, ledger)],
)
```

A client closed by the module stays closed. [JWT keys read from a JWKS
endpoint](https://hinoki.caspel.dev/dev/authentication-jwt.md#keys-from-a-jwks-endpoint) are fetched with such a client.

## Receiving a client as a parameter

Handler parameters are resolved by type, so a client that handlers should
receive needs a class of its own. This keeps handlers free of globals, lets each
application build the client from its settings, and lets tests install a fake:

<!-- doctest: continue -->
```python
class Billing(HTTPClient):
    pass


class Ledger(HTTPClient):
    pass


@http.get("/summary/{invoice_id}")
async def summary(invoice_id: str, billing: Billing, ledger: Ledger) -> list[int]:
    invoice = (await billing.aget(f"/invoices/{invoice_id}")).schema(Invoice)
    account = (await ledger.aget(f"/accounts/{invoice_id}")).schema(Account)
    return [invoice.total, account.balance]


def build(billing_url: str, ledger_url: str) -> Hinoki:
    clients = ClientsModule(Billing(base_url=billing_url), Ledger(base_url=ledger_url))
    return Hinoki(include=[summary], modules=[clients])
```

`ClientsModule` provides a client under its class when it is the only one of that
class. With several plain `HTTPClient` instances none of them can be requested by
type (a handler that asks for one stops the application at startup); with a
single one, a handler may ask for `HTTPClient`. A service function
outside a handler takes the client as an argument; a client also works on its
own, as an `async with` block.

## Errors

A client returns every reply it receives; failures to get one raise a subclass of
`HTTPClientError` (`ClientConnectError`, `ClientTimeoutError`, `ClientTLSError`,
`ClientProtocolError`, `ClientRedirectError`, `ClientResponseTooLargeError`).
Give a client an `error=` to turn both kinds of failure into one application
exception, as an argument (`HTTPClient(base_url=..., error=BillingUnavailable)`)
or as a class keyword, and map single statuses per call:

<!-- doctest: continue -->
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

- With `error=` (the argument wins over the class keyword), a call that gets no
  reply, or a status of `400` and above,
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
handlers. All request methods accept only the options declared in
`RequestOptions` (`params`, `headers`, `json`, `data`, `timeouts`, `retry`,
`follow_redirects`, `max_response_bytes`, `host`, `errors`); unknown keyword
arguments (such as `body=` instead of `data=`/`json=`) fail type checking and
raise `TypeError` at runtime before any request is sent.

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
  at most `max_redirects` (default `5`) hops are followed; `Authorization` and
  every other sensitive header listed below are stripped on cross-origin
  redirects; `301`/`302`/`303` convert non-`GET`/`HEAD` requests to `GET`.
- **Bounded retries**: `Retry(attempts=1, on_status=(502, 503, 504),
  methods=("GET", "HEAD", "OPTIONS", "PUT", "DELETE"))` uses full-jitter
  exponential backoff in Rust and respects the total request deadline.
- **Private-address blocking (SSRF protection)**: `allow_private_addresses`
  is `False` by default. After DNS resolution and before opening the TCP
  socket (including on every followed redirect hop), `HTTPClient` rejects
  loopback (`127.0.0.0/8`, `::1`), private (`10.0.0.0/8`, `172.16.0.0/12`,
  `192.168.0.0/16`, `fc00::/7`), link-local/metadata (`169.254.0.0/16`,
  `fe80::/10`), CGNAT (`100.64.0.0/10`), multicast, unspecified, broadcast,
  and IPv4-mapped IPv6 (`::ffff:...`) addresses with `ClientConnectError`.
  Set `allow_private_addresses=True` when calling a local or internal
  service on purpose.
- **Secret redaction**: URL userinfo, query strings, and fragments are stripped
  from error messages, `repr(...)`, and `RecordedCall` logs; sensitive headers
  (`Authorization`, `Proxy-Authorization`, `Cookie`, `Set-Cookie`, `X-API-Key`,
  `X-Auth-Token`, `API-Key`) are replaced with `"[REDACTED]"`.

A request's total deadline includes waiting for a pool slot, opening the TCP/TLS
connection, retry delays, redirects, and reading the response body. TCP setup
and TLS negotiation share the configured connect timeout. A redirect to another
origin drops every header in the sensitive list above, whether it was set on the
client or on the call; credentials under other header names are not recognised.
A redirect whose `Location` cannot be used raises `ClientProtocolError`.

## URLs

A request URL is absolute, or is resolved against `base_url`. A path starting
with `/` replaces the whole path of `base_url`; a query-only reference starting
with `?` keeps the full path of `base_url` (including its last segment) and
replaces only the query string; any other relative path replaces its last
segment. To keep a prefix, end `base_url` with `/` and use relative paths: with
`base_url="https://billing.example.com/v2/"`, `aget("invoices")` requests
`/v2/invoices`, `aget("?page=2")` requests `/v2/?page=2`, and `aget("/health")`
requests `/health`. Followed redirects use the same resolution rules. URLs
carrying userinfo are refused, in `base_url` when the client is built. Fake
clients resolve URLs and validate headers exactly as real ones do.

## Host override and repeated response headers

`HTTPClient.arequest(..., host="tenant.example.test")` (and the `aget`, `apost`, ... twins) writes that value as the `Host` header while the connection, the TLS server name and the pool key still use the URL. The value must be `name[:port]`, an IPv4 address or a bracketed IPv6 address with an optional port; a CR, LF, NUL, space, `@` or `/` raises `ValueError` before any connection is made. A `host` entry in `headers=` is still ignored, and the override is dropped if a followed redirect leaves the origin.

`ClientResponse.headers` keeps the last value of a repeated header. `ClientResponse.header_items` lists every header in wire order with repeats kept, so several `Set-Cookie` headers are all there:

<!-- doctest: skip reason="fragment: client is defined outside this block" -->
```python
res = await client.aget("https://api.example.com/login", host="tenant.example.test")
cookies = [value for name, value in res.header_items if name == "set-cookie"]
```

A fake client accepts the same `host=` (recorded as a `host` header and passed to an in-memory app) and `FakeReply(header_items=(("set-cookie", "a=1"), ("set-cookie", "b=2")))` for repeated headers.

## Testing with fake clients

`HTTPClient.fake(...)`, called on your client class, returns a client that opens
no socket: it answers from registered routes or an in-memory `Hinoki` app. Give it
to `ClientsModule` in place of the real one:

<!-- doctest: skip reason="fragment: Billing is defined outside this block" -->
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
