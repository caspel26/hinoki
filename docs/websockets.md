---
status: implemented
related:
  - endpoints.md
  - kiso.md
  - streaming.md
  - openapi.md
  - settings.md
---

# WebSockets

`@http.websocket` declares a WebSocket action the way `@http.get` declares an HTTP one.
The handler is an `async def` that receives an `http.WebSocket` and exchanges whole
messages with the client: text, binary or JSON checked against a `Schema`.

<!-- doctest: skip reason="imports chat, a module of the reader's own project or an optional dependency" -->
```python
# chat/echo.py
from hinoki import http

from chat.security import member  # an `Access` policy


@http.websocket("/echo", access=member)
async def echo(socket: http.WebSocket) -> None:
    async for text in socket:
        await socket.send_text(text)
```

Include it like any other action (`Hinoki(include=[echo])`, `routes.py`, `Mount`).
The connection ends when the handler returns (close code `1000`), when the
client closes, or when the handler raises (`1011`; `sys.exit()` and a
`CancelledError` of its own [count as errors](errors.md#exceptions-you-cannot-change)).

Both Kiso and ASGI accept close codes 1000–1003, 1007–1014 and 3000–4999. For example, `await socket.close(4001, "signed out")` sends an application code. A reserved code such as 1006 raises `ValueError`. Hinoki shortens the reason at a UTF-8 character boundary to fit 123 bytes.

## What runs where

On Kiso, the WebSocket protocol runs in Rust: the handshake, frame parsing and
masking, text validation, fragmentation, ping and pong, the close handshake,
the size limits and the timers. The handler only sees whole messages through
two bounded queues; Python runs the handler and, at the handshake, `access` and
the argument binding. Messages cross the Python boundary as `str` and `bytes`.
WebSocket over HTTP/2, `permessage-deflate` and other extensions are not
provided; a client that offers extensions gets none.

Under Granian (any ASGI server) the same actions run through the ASGI
`websocket` scope. The server owns the frames, so Hinoki enforces the Origin
check, request size limits, the per-worker `max_websockets` limit and the
handler lifecycle. The server controls ping and pong timers and frame queues;
use its options for those.

## The handshake

The handshake is an HTTP `GET`, so the usual answers apply **before** the
connection is upgraded and the handler never starts for a refused client:

| Answer | When |
| --- | --- |
| `426` | the request is not a WebSocket upgrade, or asks for a version other than 13 (the answer names `Sec-WebSocket-Version: 13`) |
| `400` | an invalid `Sec-WebSocket-Key`, an unsupported subprotocol, or a path or query value that is not valid |
| `401`, `403` | `access` refused the caller |
| `403` | the `Origin` is not allowed |
| `503` | on Kiso, `execution.max_websockets` connections are open |

Kiso can refuse a WebSocket handshake with the HTTP status shown above. Under
ASGI, Hinoki sends a WebSocket close before acceptance; the server normally
answers the handshake with HTTP `403`. The handler does not start in either
case.

A WebSocket path may not also be an HTTP `GET` route with the same pattern. On
Kiso a plain `GET` that a more specific HTTP route matches (`/rooms/stats`
beside `/rooms/{room}`) goes to the HTTP route; only upgrade requests reach the
WebSocket action. A path with a
parameter is declared as in HTTP: `@http.websocket("/rooms/{room}")`. Path and query
values are bound to handler parameters typed `str`, `int`, `float`, `bool` or
`UUID`; a parameter with a default is optional. A malformed value is refused
with `400` before the upgrade. Annotations are read when the action is
included, so a handler may name a type defined later in its module; an
unsupported parameter type is a `RegistrationError` at `Hinoki(include=...)`.
The decorator keeps the handler's signature for type checkers.

Under ASGI, Hinoki waits for the server's `websocket.connect` event before it
answers: a refusal is sent only to a client that connected, and a client gone
before connecting gets nothing.

### On an `API` class

An `API` class may declare WebSocket actions next to its HTTP ones. The path is
joined to the class prefix, and the handler gets a fresh instance as `self` for
each connection, so the class must be constructible without arguments.
`@http.websocket` on a `staticmethod` or `classmethod` is refused.

```python
from hinoki import API, http


class Rooms(API, path="/rooms"):
    @http.websocket("/{room}")
    async def join(self, room: str, socket: http.WebSocket) -> None:
        await socket.send_text(f"welcome to {room}")
```

## Access and the caller

`access=` takes the same reusable `Access` as an HTTP action and is judged on
the handshake request: its headers, cookies and query string. A browser cannot
set an `Authorization` header on a WebSocket, so use a cookie or a provider that
reads the query. A parameter annotated `Caller` receives the authenticated
caller, as in HTTP. Authorization of what each message may do stays in your
handler, which is also where tenant or ownership checks belong; WebSocket
actions are not part of generated CRUD.

```python
# chat/security.py
from hinoki import Access, Caller
from hinoki.auth import BearerAuth


class Tokens(BearerAuth[str]):
    async def resolve_token(
        self, token: str
    ) -> Caller[str] | None: ...  # look the token up; return None when it is unknown


READ = Access(Tokens(), permissions=["chat:read"])
```

<!-- doctest: skip reason="imports chat, a module of the reader's own project or an optional dependency" -->
```python
# chat/inbox.py
from hinoki import Caller, http

from chat.security import READ


@http.websocket("/inbox", access=READ)
async def inbox(who: Caller[str], socket: http.WebSocket) -> None:
    await socket.send_text(f"hello {who.id}")
```

## Origin

A request without an `Origin` header (not a browser) is accepted. A request
with one must match the host the request was sent to, an origin listed in
`origins=` on the route (`origins=["https://app.example"]`, or `"*"`), or an
origin the application's CORS policy lists by name. A CORS wildcard
(`cors` origins `*`) is not honoured here: a browser sends cookies on a
WebSocket handshake and does not hide the answer from other sites, so an open
policy would let any site use a cookie-authenticated action. Anything else is
refused with `403` before the upgrade. On Granian the check covers the same
sources, through the same Rust predicate. The same-host match requires the
scheme the connection has: `https://` where the connection is `https` (direct
TLS, a trusted proxy reporting `https`, or `wss` on Granian) and `http://`
otherwise, never both. Behind a proxy that terminates TLS without reporting the
scheme, list the page's origin in `origins=` or the CORS origins. The host is
compared exactly, in lower case, port included: no default port or trailing dot
is folded in. Granian handshakes also go through
`allowed_hosts` and trusted-proxy handling, and the route is matched on the raw
path, as for HTTP requests. The same-host match trusts the `Host` header, so an app with
WebSocket routes and `allowed_hosts` left at `*` refuses to start unless `debug` is on, which is for local development only; with `debug` on the app then accepts loopback `Host` names only (`localhost`, `*.localhost`, `127.0.0.0/8`, `[::1]`), any other `Host` receives `400`, and a handshake to it is refused. Name the served hosts with `allowed_hosts` to serve other names.

## Subprotocols

`subprotocols=` names the subprotocols an action speaks, each an HTTP token
(letters, digits and ``!#$%&'*+-.^_`|~``, so `chat.v1` but not `chat/v1`). The server picks the
first one the client offered and returns it in the `101` answer
(`socket.subprotocol`). A client that offers none of them is refused with `400`.
A mapping gives each subprotocol its own `Access`, which runs after the
action's:

<!-- doctest: skip reason="imports chat, a module of the reader's own project or an optional dependency" -->
```python
# chat/feed.py
from hinoki import http

from chat.security import READ


@http.websocket("/feed", subprotocols={"public.v1": None, "staff.v1": READ})
async def feed(socket: http.WebSocket) -> None:
    await socket.send_text(socket.subprotocol or "")
```

## Messages

| Call | Result |
| --- | --- |
| `await socket.receive_text()` | the next text message; a binary one closes with `1003` |
| `await socket.receive_bytes()` | the next binary message; a text one closes with `1003` |
| `await socket.receive_json(schema=None)` | text parsed as JSON, then validated against the `Schema` given or the route's `message` |
| `await socket.send_text(text)`, `send_bytes(data)` | queue a message, waiting while the outgoing queue is full |
| `await socket.send_json(value)` | a JSON text message; with `reply=` on the route, a `dict` is validated against it and an instance of a subclass of it is sent with the fields of `reply` only |
| `await socket.close(code=1000, reason="")` | close after the queued messages |
| `async for message in socket` | each message, until the connection ends; with `message=` on the route, each is a validated `Schema` instance |

Reading or sending on a closed connection raises `http.WebSocketClosed` (with `code` and
`reason`); a handler may let it propagate, since it is not an error. Text that
is not JSON closes with `1007`, JSON that fails validation with `1008`.

<!-- doctest: skip reason="imports chat, a module of the reader's own project or an optional dependency" -->
```python
from hinoki import Schema, http

from chat.security import READ


class Move(Schema):
    x: int
    y: int


class Position(Schema):
    x: int
    y: int
    by: str


@http.websocket("/board", access=READ, message=Move, reply=Position)
async def board(socket: http.WebSocket) -> None:
    async for move in socket:
        await socket.send_json({"x": move.x + 1, "y": move.y, "by": "server"})
```

## Limits and back-pressure

Settings under `execution` (see [settings](settings.md)); enforcement depends
on the server:

| Setting | Default | Effect |
| --- | --- | --- |
| `max_websockets` | `1000` | open connections per worker under Kiso and ASGI; Kiso refuses excess connections with `503`, ASGI refuses them before the handler starts (typically close `403`) |
| `ws_max_message_bytes` | `1048576` | a message (reassembled from its frames) over this closes with `1009`; enforced by Kiso and ASGI; `max_message_bytes=` on the route overrides it |
| `ws_queue` | `64` | Kiso message queue in each direction; a slow handler stops being read from, so TCP back-pressure reaches the client, and `send_*` waits while the client is slow |
| `ws_ping_interval` | `20.0` | Kiso sends pings after this many seconds; `None` turns them off |
| `ws_pong_timeout` | `20.0` | under Kiso, a peer that does not answer a ping within this is dropped (reported to the handler as `1006`) |
| `ws_close_timeout` | `5.0` | under Kiso, how long the close handshake may take before the connection is dropped |

`idle_timeout=` on the route (seconds without a data message from the client,
closing with `1001`) is off by default, since a server-push connection can be
silent from the client on purpose. Frames that are malformed, unmasked from a
client, reserved or oversized control frames, invalid UTF-8 in text, and bad
close codes end the connection with `1002` or `1007` as RFC 6455 requires. A
fragmented message may span at most 4,096 frames, its first one included; a
fragment past that ends the connection with `1002`, whatever the message size. A
write that makes no progress for `execution.request_timeout` seconds drops the
connection.

## Shutdown and reload

When the server stops, Kiso closes every open connection with `1001` and the
handler's `receive` and `send` calls end (`async for` stops, the explicit calls
raise `http.WebSocketClosed`). Connections are part of the graceful drain, so they
get the shutdown timeout to finish and are aborted after it. A `SIGHUP`
reload replaces a worker through the same graceful stop, so its connections
get `1001` and a client is expected to reconnect, which reaches the new worker.

## OpenAPI

OpenAPI 3.1 and 3.2 have no WebSocket operation, so the document describes the actions
under the vendor extension `x-hinoki-websockets`, keyed by path: the handler
docstring, the `message` and `reply` schema components, the subprotocols, the
origins and the handshake's security requirement. They are not listed under
`paths`.

## Not provided

WebSocket over HTTP/2, `permessage-deflate`, and a native (GIL-free) handler
lane for WebSockets. (`RouteGroup.websocket(...)` is supported and inherits the
group's `prefix` and `access`.)
