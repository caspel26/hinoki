"""HTTP clients for other services: pooled HTTP/1.1 in Rust, timeouts, retries
and fakes."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, ClassVar, Self, TypedDict, Unpack
from urllib.parse import urlencode, urlsplit

from hinoki import core
from hinoki.blocking import run_sync
from hinoki.core import (
    ClientConnectError,
    ClientProtocolError,
    ClientRedirectError,
    ClientResponseTooLargeError,
    ClientTimeoutError,
    ClientTLSError,
    HTTPClientError,
    prepare_request,
    redact_header_text,
    redact_url_text,
)
from hinoki.core import (
    NativeHTTPClient as _NativeClient,
)
from hinoki.fields import Secret
from hinoki.modules import Module, ModuleContext, Resource
from hinoki.schema import Schema
from hinoki.tracing import current_trace, start_span

_log = logging.getLogger(__name__)
_UNSET = object()
_HTTP_ERROR_STATUS = 400
_HTTP_SERVER_ERROR_STATUS = 500
_HOST = re.compile(r"(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?", re.ASCII)
_MAX_HOST = 255
_MAX_PORT = 65535


class RequestOptions(TypedDict, total=False):
    """Per-request overrides for ``HTTPClient.arequest`` and ``HTTPClient.request``."""

    params: Mapping[str, str | int | float | bool] | None
    headers: Mapping[str, str] | None
    json: object
    data: bytes | str | None
    timeouts: Timeouts | None
    retry: Retry | None
    follow_redirects: bool | None
    max_response_bytes: int | None
    host: str | None
    errors: Mapping[int, type[Exception] | None] | None


_REQUEST_OPTION_KEYS: frozenset[str] = frozenset(RequestOptions.__annotations__)
_OPTION_HINTS: dict[str, str] = {
    "body": "use 'data' for raw bytes/text or 'json' for a JSON payload",
    "content": "use 'data' for raw bytes/text or 'json' for a JSON payload",
    "timeout": "use 'timeouts=Timeouts(...)'",
    "retries": "use 'retry=Retry(...)'",
    "query": "use 'params'",
}


def _check_request_options(options: Mapping[str, object]) -> None:
    unknown = [key for key in options if key not in _REQUEST_OPTION_KEYS]
    if not unknown:
        return
    if len(unknown) == 1:
        key = unknown[0]
        hint = _OPTION_HINTS.get(key)
        suffix = f" ({hint})" if hint else ""
        raise TypeError(
            f"HTTPClient request got an unexpected keyword argument {key!r}{suffix}"
        )
    names = ", ".join(repr(key) for key in unknown)
    raise TypeError(f"HTTPClient request got unexpected keyword arguments: {names}")


class ClientStatusError(HTTPClientError):
    """Raised by ``ClientResponse.raise_for_status()`` on 4xx/5xx replies."""

    def __init__(self, status: int, url: str) -> None:
        self.status = status
        self.url = redact_url_text(url)
        super().__init__(f"HTTP {status} from {self.url}")


def check_host(host: str) -> str:
    """A caller-chosen ``Host`` value: ``name[:port]`` or ``[ipv6][:port]``.

    The native client applies the same rule; the fake transport shares it so a
    test cannot pass with a value the real client would refuse."""
    port = host.rpartition(":")[2] if _HOST.fullmatch(host) else ""
    if (
        len(host) > _MAX_HOST
        or not _HOST.fullmatch(host)
        or (port.isdigit() and int(port) > _MAX_PORT)
    ):
        raise ValueError("invalid URL: invalid Host override")
    return host


def _to_ms(value: float | timedelta, label: str) -> int:
    seconds = value.total_seconds() if isinstance(value, timedelta) else float(value)
    if seconds <= 0:
        raise ValueError(f"{label} must be positive")
    return max(1, int(seconds * 1000))


@dataclass(frozen=True, slots=True)
class Timeouts:
    """Connect, per-read, and total request timeouts."""

    connect: float | timedelta = 5.0
    read: float | timedelta = 30.0
    total: float | timedelta = 60.0

    def as_ms(self) -> tuple[int, int, int]:
        return (
            _to_ms(self.connect, "connect timeout"),
            _to_ms(self.read, "read timeout"),
            _to_ms(self.total, "total timeout"),
        )


@dataclass(frozen=True, slots=True)
class Retry:
    """Bounded retry policy with jittered exponential backoff in Rust."""

    attempts: int = 1
    on_status: tuple[int, ...] = (502, 503, 504)
    methods: tuple[str, ...] = ("GET", "HEAD", "OPTIONS", "PUT", "DELETE")

    def __post_init__(self) -> None:
        if isinstance(self.attempts, bool) or self.attempts < 1:
            raise ValueError("retry attempts must be >= 1")


def _redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {k.lower(): redact_header_text(k, v) for k, v in headers.items()}


@dataclass(slots=True)
class ClientResponse:
    """Response returned by ``HTTPClient``."""

    status: int
    headers: dict[str, str]
    body: bytes
    url: str
    header_items: tuple[tuple[str, str], ...] = ()
    """Every response header in wire order, repeats kept (``set-cookie``);
    ``headers`` keeps only the last value of a repeated name."""

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")

    def json(self) -> Any:
        try:
            return core.decode_json(self.body)
        except ValueError as exc:
            raise ClientProtocolError("response body is not valid JSON") from exc

    def schema[S: Schema](self, model: type[S]) -> S:
        return model.validate(self.json())

    def raise_for_status(self) -> Self:
        if self.status >= _HTTP_ERROR_STATUS:
            raise ClientStatusError(self.status, self.url)
        return self

    def __repr__(self) -> str:
        safe_url = redact_url_text(self.url)
        return (
            f"ClientResponse(status={self.status}, url={safe_url!r}, "
            f"bytes={len(self.body)})"
        )


@dataclass(frozen=True, slots=True)
class FakeReply:
    """Canned response for ``ClientsModule.fake(...)``."""

    status: int = 200
    json: object = None
    text: str | None = None
    body: bytes = b""
    headers: Mapping[str, str] | None = None
    header_items: Sequence[tuple[str, str]] = ()
    """Repeated headers appended after ``headers``, e.g. two ``set-cookie``."""

    def to_response(self, url: str) -> ClientResponse:
        hdrs: dict[str, str] = {}
        if self.headers:
            hdrs.update({k.lower(): v for k, v in self.headers.items()})
        if self.json is not None:
            payload = core.encode_json(self.json)
            hdrs.setdefault("content-type", "application/json")
        elif self.text is not None:
            payload = self.text.encode("utf-8")
            hdrs.setdefault("content-type", "text/plain; charset=utf-8")
        else:
            payload = self.body
        items = [*hdrs.items(), *((k.lower(), v) for k, v in self.header_items)]
        hdrs.update(dict(items))
        return ClientResponse(
            status=self.status,
            headers=hdrs,
            body=payload,
            url=redact_url_text(url),
            header_items=tuple(items),
        )


@dataclass(frozen=True, slots=True)
class RecordedCall:
    """Recorded request on a fake transport (secrets redacted)."""

    method: str
    url: str
    headers: dict[str, str]
    body: bytes

    def __repr__(self) -> str:
        return (
            f"RecordedCall(method={self.method!r}, "
            f"url={redact_url_text(self.url)!r}, "
            f"headers={_redact_headers(self.headers)!r}, bytes={len(self.body)})"
        )


type RouteHandler = FakeReply | Callable[[RecordedCall], FakeReply]


def _encode_body(
    json: object, data: bytes | str | None, hdrs: list[tuple[str, str]]
) -> bytes:
    if json is not _UNSET and data is not None:
        raise ValueError("pass either json or data, not both")
    encoded = b""
    if json is not _UNSET:
        if not any(k.lower() == "content-type" for k, _ in hdrs):
            hdrs.append(("content-type", "application/json"))
        payload = core.dump_for_storage(json) if isinstance(json, Schema) else json
        encoded = core.encode_json(payload)
    elif isinstance(data, str):
        encoded = data.encode("utf-8")
    elif isinstance(data, bytes):
        encoded = data
    return encoded


def _append_params(
    url: str, params: Mapping[str, str | int | float | bool] | None
) -> str:
    if not params:
        return url
    qs = urlencode([(k, str(v)) for k, v in params.items()])
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{qs}"


class _FakeTransport:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        routes: Mapping[tuple[str, str], RouteHandler] | None = None,
        app: Any = None,
    ) -> None:
        self.base_url = base_url
        self.routes = dict(routes or {})
        self.app = app
        self.calls: list[RecordedCall] = []
        self.closed = False
        self._asgi_client: Any = None

    def reset(self) -> None:
        self.calls.clear()

    async def request(
        self,
        method: str,
        full_url: str,
        headers: list[tuple[str, str]],
        body: bytes,
        max_response_bytes: int,
    ) -> ClientResponse:
        if self.closed:
            raise ClientConnectError("HTTP client is closed")
        upper = method.upper()
        call = RecordedCall(
            method=upper,
            url=redact_url_text(full_url),
            headers=_redact_headers(dict(headers)),
            body=body,
        )
        self.calls.append(call)
        parsed = urlsplit(full_url)
        path_only = parsed.path or "/"
        handler = self.routes.get((upper, path_only)) or self.routes.get(
            (upper, full_url)
        )
        if handler is not None:
            reply = handler(call) if callable(handler) else handler
            response = reply.to_response(full_url)
            if len(response.body) > max_response_bytes:
                raise ClientResponseTooLargeError(
                    f"response body exceeds {max_response_bytes} byte limit"
                )
            return response
        if self.app is not None:
            response = await self._dispatch_asgi(upper, parsed, headers, body, full_url)
            if len(response.body) > max_response_bytes:
                raise ClientResponseTooLargeError(
                    f"response body exceeds {max_response_bytes} byte limit"
                )
            return response
        raise ClientConnectError(
            f"no fake route registered for {upper} {redact_url_text(full_url)}"
        )

    async def _asgi_adapter(self) -> Any:
        if not hasattr(self.app, "asgi"):
            return self.app
        if self._asgi_client is None:
            from hinoki.testing import ASGIClient  # noqa: PLC0415

            self._asgi_client = ASGIClient(self.app)
            await self._asgi_client.__aenter__()
        return self._asgi_client.adapter

    def _asgi_scope(
        self, method: str, parsed: Any, headers: list[tuple[str, str]]
    ) -> dict[str, Any]:
        raw_headers = [
            (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers
        ]
        return {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": parsed.scheme or "http",
            "path": parsed.path or "/",
            "raw_path": (parsed.path or "/").encode("latin-1"),
            "query_string": (parsed.query or "").encode("latin-1"),
            "headers": raw_headers,
            "server": (parsed.hostname or "testserver", parsed.port or 80),
        }

    async def _dispatch_asgi(
        self,
        method: str,
        parsed: Any,
        headers: list[tuple[str, str]],
        body: bytes,
        full_url: str,
    ) -> ClientResponse:
        adapter = await self._asgi_adapter()
        scope = self._asgi_scope(method, parsed, headers)
        sent = False
        status_code = 500
        resp_headers: dict[str, str] = {}
        resp_items: list[tuple[str, str]] = []
        chunks: list[bytes] = []

        async def receive() -> dict[str, Any]:
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                for k, v in message.get("headers", ()):
                    name = k.decode("latin-1").lower()
                    resp_headers[name] = v.decode("latin-1")
                    resp_items.append((name, resp_headers[name]))
            elif message["type"] == "http.response.body":
                chunks.append(bytes(message.get("body", b"")))

        await adapter(scope, receive, send)
        return ClientResponse(
            status=status_code,
            headers=resp_headers,
            body=b"".join(chunks),
            url=redact_url_text(full_url),
            header_items=tuple(resp_items),
        )

    async def close(self) -> None:
        self.closed = True
        if self._asgi_client is not None:
            client = self._asgi_client
            self._asgi_client = None
            await client.__aexit__(None, None, None)


@dataclass(frozen=True, slots=True)
class TLS:
    """TLS settings of one client. The certificate, key and CA bundle are PEM text.

    ``cert`` and ``key`` identify this client to servers that ask for it (mutual
    TLS). ``ca`` adds roots to the public ones. ``verify=False`` accepts any
    server certificate, so anyone on the path can impersonate the service."""

    cert: str | Secret | None = None
    key: str | Secret | None = field(default=None, repr=False)
    ca: str | None = None
    verify: bool = True

    def __post_init__(self) -> None:
        if (self.cert is None) != (self.key is None):
            raise ValueError("TLS cert and key are given together")
        if not self.verify and self.ca is not None:
            raise ValueError("TLS ca has no effect with verify=False")


def _pem(value: str | Secret | None) -> str | None:
    return value.reveal() if isinstance(value, Secret) else value


@dataclass
class HTTPClient(Resource):
    """Bounded, pooling HTTP/1.1 client backed by Rust.

    Create one instance per service you call and use it directly; give the
    instances to ``ClientsModule`` so they close at worker shutdown. To have
    handlers receive a client as a parameter, declare a subclass for it.

    ``error=BillingUnavailable`` (an argument, or a class keyword of a subclass)
    makes every failed call (no reply, or a status of 400 and above) raise
    ``BillingUnavailable()`` after logging it. ``errors={404: InvoiceMissing}``
    on a call maps single statuses, and ``{404: None}`` returns that reply.
    """

    _error_type: ClassVar[type[Exception] | None] = None

    base_url: str | None = None
    headers: Mapping[str, str] | None = None
    timeouts: Timeouts = field(default_factory=Timeouts)
    retry: Retry = field(default_factory=Retry)
    max_per_origin: int = 16
    follow_redirects: bool = False
    max_redirects: int = 5
    max_response_bytes: int = 16 * 1024 * 1024
    tls: TLS = field(default_factory=TLS)
    allow_private_addresses: bool = False
    error: type[Exception] | None = None
    _transport: _NativeClient | _FakeTransport = field(init=False, repr=False)

    def __post_init__(self) -> None:
        c_ms, r_ms, t_ms = self.timeouts.as_ms()
        default_hdrs = list((self.headers or {}).items())
        self._transport = _NativeClient(
            base_url=self.base_url,
            default_headers=default_hdrs,
            connect_timeout_ms=c_ms,
            read_timeout_ms=r_ms,
            total_timeout_ms=t_ms,
            retry_attempts=self.retry.attempts,
            retry_statuses=list(self.retry.on_status),
            retry_methods=list(self.retry.methods),
            max_per_origin=self.max_per_origin,
            follow_redirects=self.follow_redirects,
            max_redirects=self.max_redirects,
            max_response_bytes=self.max_response_bytes,
            tls_cert=_pem(self.tls.cert),
            tls_key=_pem(self.tls.key),
            tls_ca=self.tls.ca,
            tls_verify=self.tls.verify,
            allow_private_addresses=self.allow_private_addresses,
        )
        if not self.tls.verify:
            _log.warning("%s does not verify server certificates", type(self).__name__)

    def __init_subclass__(
        cls, *, error: type[Exception] | None = None, **kwargs: Any
    ) -> None:
        super().__init_subclass__(**kwargs)
        if error is not None:
            cls._error_type = error

    @property
    def _failure(self) -> type[Exception] | None:
        return self.error or type(self)._error_type

    def _mapped(
        self, status: int, errors: Mapping[int, type[Exception] | None]
    ) -> type[Exception] | None:
        if status in errors:
            return errors[status]
        return self._failure if status >= _HTTP_ERROR_STATUS else None

    def _log_failure(self, level: int, method: str, url: str, reason: object) -> None:
        _log.log(
            level,
            "%s: %s %s failed: %s",
            type(self).__name__,
            method.upper(),
            redact_url_text(url),
            reason,
        )

    @classmethod
    def fake(
        cls,
        routes: Mapping[tuple[str, str], RouteHandler] | None = None,
        *,
        app: Any = None,
        base_url: str | None = "https://fake.local",
        headers: Mapping[str, str] | None = None,
        error: type[Exception] | None = None,
    ) -> Self:
        """A client of this class that opens no socket: it answers from
        ``routes`` or an in-memory app and records every call."""
        client = cls(base_url=base_url, headers=headers, error=error)
        client._transport = _FakeTransport(base_url=base_url, routes=routes, app=app)
        return client

    @property
    def calls(self) -> list[RecordedCall]:
        """What a fake client was asked to send; empty on a real one."""
        if isinstance(self._transport, _FakeTransport):
            return self._transport.calls
        return []

    def reset(self) -> None:
        """Forget the recorded calls of a fake client."""
        if isinstance(self._transport, _FakeTransport):
            self._transport.reset()

    async def _arequest_fake(
        self,
        transport: _FakeTransport,
        method: str,
        full_url: str,
        hdrs: list[tuple[str, str]],
        body: bytes,
        options: RequestOptions,
    ) -> ClientResponse:
        """Run the request on the in-process fake under the retry and deadline."""
        retry = options.get("retry")
        timeouts = options.get("timeouts")
        max_response_bytes = options.get("max_response_bytes")
        full_url, merged = prepare_request(
            transport.base_url, full_url, list((self.headers or {}).items()), hdrs
        )
        host = options.get("host")
        if host is not None:
            merged.append(("host", check_host(host)))
        active_retry = retry or self.retry
        active_timeouts = timeouts or self.timeouts
        total = _to_ms(active_timeouts.total, "total timeout") / 1000
        loop = asyncio.get_running_loop()
        deadline = loop.time() + total
        retry_methods = {name.upper() for name in active_retry.methods}
        attempts = active_retry.attempts if method.upper() in retry_methods else 1
        limit = (
            max_response_bytes
            if max_response_bytes is not None
            else self.max_response_bytes
        )
        for attempt in range(attempts):
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise ClientTimeoutError("request total timeout")
            try:
                response = await asyncio.wait_for(
                    transport.request(method, full_url, merged, body, limit),
                    timeout=remaining,
                )
            except TimeoutError as exc:
                raise ClientTimeoutError("request total timeout") from exc
            if attempt + 1 == attempts or response.status not in active_retry.on_status:
                return response
            remaining = max(0, deadline - loop.time())
            await asyncio.sleep(min(0.1 * (2**attempt), remaining))
        raise ClientTimeoutError("request total timeout")

    async def arequest(
        self,
        method: str,
        url: str,
        **options: Unpack[RequestOptions],
    ) -> ClientResponse:
        _check_request_options(options)
        try:
            response = await self._send(method, url, options)
        except HTTPClientError as exc:
            failure = self._failure
            if failure is None:
                raise
            self._log_failure(logging.ERROR, method, url, exc)
            raise failure() from exc
        mapped = self._mapped(response.status, options.get("errors") or {})
        if mapped is None:
            return response
        expected = response.status < _HTTP_SERVER_ERROR_STATUS
        level = logging.WARNING if expected else logging.ERROR
        self._log_failure(level, method, response.url, f"status {response.status}")
        raise mapped() from ClientStatusError(response.status, response.url)

    async def _send(
        self, method: str, url: str, options: RequestOptions
    ) -> ClientResponse:
        params = options.get("params")
        headers = options.get("headers")
        json = options.get("json", _UNSET)
        data = options.get("data")
        hdrs = list((headers or {}).items())
        body = _encode_body(json, data, hdrs)
        full_url = _append_params(url, params)
        active_trace = current_trace()
        if active_trace is None:
            return await self._dispatch_send(method, full_url, hdrs, body, options)
        with start_span(
            f"HTTP {method}",
            kind="client",
            attributes={"http.method": method, "url.path": urlsplit(full_url).path},
        ) as child:
            _inject_trace_headers(hdrs, child.traceparent, child.tracestate)
            return await self._dispatch_send(method, full_url, hdrs, body, options)

    async def _dispatch_send(
        self,
        method: str,
        full_url: str,
        hdrs: list[tuple[str, str]],
        body: bytes,
        options: RequestOptions,
    ) -> ClientResponse:
        timeouts = options.get("timeouts")
        retry = options.get("retry")
        follow_redirects = options.get("follow_redirects")
        max_response_bytes = options.get("max_response_bytes")
        host = options.get("host")
        if isinstance(self._transport, _FakeTransport):
            return await self._arequest_fake(
                self._transport,
                method,
                full_url,
                hdrs,
                body,
                options,
            )
        c_ms, r_ms, t_ms = (
            timeouts.as_ms() if timeouts is not None else (None, None, None)
        )
        status, raw_hdrs, resp_body, clean_url = await self._transport.request(
            method=method,
            url=full_url,
            headers=hdrs,
            body=body,
            host=host,
            connect_timeout_ms=c_ms,
            read_timeout_ms=r_ms,
            total_timeout_ms=t_ms,
            retry_attempts=retry.attempts if retry is not None else None,
            retry_statuses=list(retry.on_status) if retry is not None else None,
            retry_methods=list(retry.methods) if retry is not None else None,
            follow_redirects=follow_redirects,
            max_response_bytes=max_response_bytes,
        )
        return ClientResponse(
            status=status,
            headers={k.lower(): v for k, v in raw_hdrs},
            body=resp_body,
            url=clean_url,
            header_items=tuple((k.lower(), v) for k, v in raw_hdrs),
        )

    def request(
        self,
        method: str,
        url: str,
        **options: Unpack[RequestOptions],
    ) -> ClientResponse:
        _check_request_options(options)
        return run_sync(self.arequest(method, url, **options))

    async def aget(self, url: str, **options: Unpack[RequestOptions]) -> ClientResponse:
        return await self.arequest("GET", url, **options)

    def get(self, url: str, **options: Unpack[RequestOptions]) -> ClientResponse:
        _check_request_options(options)
        return run_sync(self.aget(url, **options))

    async def apost(
        self, url: str, **options: Unpack[RequestOptions]
    ) -> ClientResponse:
        return await self.arequest("POST", url, **options)

    def post(self, url: str, **options: Unpack[RequestOptions]) -> ClientResponse:
        _check_request_options(options)
        return run_sync(self.apost(url, **options))

    async def aput(self, url: str, **options: Unpack[RequestOptions]) -> ClientResponse:
        return await self.arequest("PUT", url, **options)

    def put(self, url: str, **options: Unpack[RequestOptions]) -> ClientResponse:
        _check_request_options(options)
        return run_sync(self.aput(url, **options))

    async def apatch(
        self, url: str, **options: Unpack[RequestOptions]
    ) -> ClientResponse:
        return await self.arequest("PATCH", url, **options)

    def patch(self, url: str, **options: Unpack[RequestOptions]) -> ClientResponse:
        _check_request_options(options)
        return run_sync(self.apatch(url, **options))

    async def adelete(
        self, url: str, **options: Unpack[RequestOptions]
    ) -> ClientResponse:
        return await self.arequest("DELETE", url, **options)

    def delete(self, url: str, **options: Unpack[RequestOptions]) -> ClientResponse:
        _check_request_options(options)
        return run_sync(self.adelete(url, **options))

    async def aclose(self) -> None:
        await self._transport.close()

    def close(self) -> None:
        run_sync(self.aclose())

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def __repr__(self) -> str:
        safe = redact_url_text(self.base_url) if self.base_url else None
        name = type(self).__name__
        return f"{name}(base_url={safe!r}, max_per_origin={self.max_per_origin})"


class ClientsModule(Module):
    """Closes its clients at worker shutdown. A client that is the only one of
    its class is also provided to handlers under that class."""

    name = "clients"

    def __init__(self, *clients: HTTPClient) -> None:
        if not clients:
            raise ValueError("ClientsModule needs at least one client")
        self.clients = clients

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        kinds = Counter(type(client) for client in self.clients)
        for client in self.clients:
            if kinds[type(client)] == 1:
                ctx.provide(type(client), client)
        try:
            yield
        finally:
            await asyncio.gather(*(client.aclose() for client in self.clients))


def _inject_trace_headers(
    hdrs: list[tuple[str, str]], traceparent: str, tracestate: str | None
) -> None:
    lower_keys = {k.lower() for k, _ in hdrs}
    if "traceparent" not in lower_keys:
        hdrs.append(("traceparent", traceparent))
    if tracestate and "tracestate" not in lower_keys:
        hdrs.append(("tracestate", tracestate))


__all__ = [
    "TLS",
    "ClientConnectError",
    "ClientProtocolError",
    "ClientRedirectError",
    "ClientResponse",
    "ClientResponseTooLargeError",
    "ClientStatusError",
    "ClientTLSError",
    "ClientTimeoutError",
    "ClientsModule",
    "FakeReply",
    "HTTPClient",
    "HTTPClientError",
    "RecordedCall",
    "Retry",
    "Timeouts",
]
