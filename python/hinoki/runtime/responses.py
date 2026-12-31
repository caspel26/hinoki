"""Response values and the mapping from exceptions to HTTP answers."""

from __future__ import annotations

import logging
import traceback
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, cast

from hinoki import core
from hinoki.context import request_id, request_meta
from hinoki.errors import (
    APIError,
    ErrorDetail,
    ErrorEvent,
    ErrorFormatter,
    ErrorRegistry,
    InvalidBody,
    ModelValidationError,
    ValidationError,
    WireFormatter,
    is_wire_only,
)
from hinoki.renderers import JSONRenderer
from hinoki.runtime.endings import handler_error

if TYPE_CHECKING:
    from collections.abc import Sequence

    from hinoki.http.request import Request
    from hinoki.http.stream import Streamed
    from hinoki.renderers import Renderer
    from hinoki.schema.base import Schema

log = logging.getLogger("hinoki.runtime")

# Set by ``crud(errors=...)`` on the answer it builds: the exception it replaced.
# Only this marker, never ``__cause__`` (user code may ``raise X from y``), makes
# ``ErrorEvent.exc`` the original exception.
MAPPED_CAUSE: Final = "hinoki_mapped_cause"

Headers = list[tuple[bytes, bytes]]
RETRY_LATER: Headers = [(b"retry-after", b"1")]
BODYLESS = {HTTPStatus.NO_CONTENT, HTTPStatus.NOT_MODIFIED}
INVALID_BODY_STATUS = {
    "payload_too_large": HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
    "unsupported_media_type": HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
}

SINGLETON_HEADERS = {
    b"content-type",
    b"content-location",
    b"location",
    b"etag",
    b"last-modified",
    b"expires",
    b"date",
    b"retry-after",
    b"server",
    b"age",
    b"content-range",
}


class StreamHandle:
    """A streamed answer on its way to the transport: the object the handler
    returned, the place it holds and, for a ``File``, the resolved path and size."""

    __slots__ = ("answer", "lease", "location")

    def __init__(
        self, answer: Streamed, location: tuple[str, int] | None = None
    ) -> None:
        self.answer = answer
        self.location = location
        self.lease: core.StreamPermit | None = None

    def release(self) -> None:
        if self.lease is not None:
            self.lease.release()


NO_PAYLOAD: Final = object()


@dataclass(frozen=True, slots=True)
class SparseResult:
    """Internal marker for a ``?fields=`` sparse response whose allowlist was
    already enforced by ``chosen_fields`` and whose body flows through the
    route's negotiated renderer."""

    value: object


@dataclass(slots=True)
class Response:
    status: int
    body: bytes = b""
    headers: Headers = field(default_factory=list)
    stream: StreamHandle | None = None
    payload: object = NO_PAYLOAD
    strict: bool = False  # the payload's response check is fused into its encoding

    @classmethod
    def rendered(
        cls,
        status: int,
        body: bytes,
        media_type: str,
        vary: bool,
        extra: Sequence[tuple[str, str]] = (),
    ) -> Response:
        head: Headers = [(b"content-type", media_type.encode())]
        if vary:
            head.append((b"vary", b"accept"))
        if extra:
            head.extend(
                (name.encode("latin-1"), value.encode("latin-1"))
                for name, value in extra
            )
        return cls(status, body, head)

    @classmethod
    def json(
        cls, status: int, payload: object, headers: Headers | None = None
    ) -> Response:
        head: Headers = [(b"content-type", b"application/json"), *(headers or [])]
        return cls(status, core.encode_json(payload), head)


class HTTPError(Exception):
    """Raised inside request handling to answer with a specific response."""

    def __init__(
        self, status: int, error: str, headers: Headers | None = None, **extra: object
    ) -> None:
        super().__init__(error)
        rid = str(extra.get("request_id", request_id.get()))
        message = extra.get("message")
        details = extra.get("details")
        self.status = int(status)
        self.code = error
        self.extra_headers: Headers = list(headers or [])
        self.message: str | None = message if isinstance(message, str) else None
        self.details: list[dict[str, Any]] | None = (
            details if isinstance(details, list) else None
        )
        self.rid = rid
        self.problems: tuple[ErrorDetail, ...] = ()
        self.api_error: APIError | None = None
        self.body = {"error": error, "request_id": rid, **extra}
        self.response = Response.json(status, self.body, headers)

    def rendered(self, renderer: Renderer) -> Response:
        """The default answer with ``renderer`` writing the body (the form the
        JSON wire settings choose) in place of the compact one."""
        head: Headers = [
            (b"content-type", renderer.content_type.encode()),
            *self.extra_headers,
        ]
        items = _wire_detail_items(self.api_error)
        payload = {**self.body, "details": items} if items is not None else self.body
        base_wire = renderer.wire if isinstance(renderer, JSONRenderer) else None
        wire = _error_wire(base_wire, self.api_error)
        if isinstance(renderer, JSONRenderer) and wire is not renderer.wire:
            body = core.encode_json(
                renderer.prepare(payload, cast("Request", None)),
                renderer.indent,
                renderer.sort_keys,
                renderer.default,
                renderer.ensure_ascii,
                wire,
            )
        else:
            body = renderer.render(payload, cast("Request", None))
        return Response(self.status, body, head)


def _error_wire(
    base: core.JsonWire | None, error: APIError | None
) -> core.JsonWire | None:
    if error is None:
        return base
    cls = type(error)
    if cls.datetime_utc is None and cls.datetime_precision is None:
        return base
    spaced = False if base is None else base.spaced
    utc_z = (
        (False if base is None else base.utc_z)
        if cls.datetime_utc is None
        else cls.datetime_utc == "Z"
    )
    millis = (
        (False if base is None else base.millis)
        if cls.datetime_precision is None
        else cls.datetime_precision == "ms"
    )
    if not (spaced or utc_z or millis):
        return None
    return core.JsonWire(spaced=spaced, utc_z=utc_z, millis=millis)


def _rendered_wire(err: HTTPError, wire: core.JsonWire) -> Response:
    items = _wire_detail_items(err.api_error)
    payload = {**err.body, "details": items} if items is not None else err.body
    head: Headers = [(b"content-type", b"application/json"), *err.extra_headers]
    return Response(err.status, core.encode_json(payload, wire=wire), head)


def _wire_detail_items(error: APIError | None) -> list[Schema] | None:
    """Typed ``details`` instances for wire encoding when ``error.details`` still
    matches them; ``None`` if the error has none or ``details`` was changed."""
    if error is None or error._detail_items is None or error.details is None:
        return None
    if error.details != [item.dump() for item in error._detail_items]:
        return None
    return list(error._detail_items)


def decode_headers(headers: Headers) -> tuple[tuple[str, str], ...]:
    return tuple(
        (name.decode("latin-1"), value.decode("latin-1")) for name, value in headers
    )


def format_error(
    event: ErrorEvent, default: Response, formatter: ErrorFormatter | None
) -> Response:
    """Apply ``formatter`` to ``event``, falling back to ``default`` on ``None``
    or when the formatter fails."""
    if formatter is None:
        return default
    try:
        custom = formatter(event)
        if custom is None:
            return default
        # Local import avoids circular dependency with hinoki.http.response.
        from hinoki.http.response import Response as HandlerResponse  # noqa: PLC0415
        from hinoki.http.stream import Streamed  # noqa: PLC0415

        if not isinstance(custom, HandlerResponse) or isinstance(custom, Streamed):
            raise TypeError("formatter did not return a Response")
        if (
            not isinstance(custom.status, int)
            or isinstance(custom.status, bool)
            or not isinstance(custom.body, bytes)
        ):
            raise ValueError("invalid response status or body")
        checked = HandlerResponse.raw(custom.status, custom.body, custom.headers)
        seen: set[bytes] = set()
        for name, _ in checked.headers:
            if name in SINGLETON_HEADERS and name in seen:
                raise ValueError("duplicate singleton header")
            seen.add(name)
        headers = list(checked.headers)
        if checked.status == HTTPStatus.METHOD_NOT_ALLOWED and b"allow" not in seen:
            headers.extend(
                (name, value)
                for name, value in default.headers
                if name.lower() == b"allow"
            )
        return Response(checked.status, checked.body, headers)
    except BaseException as exc:
        handler_error(exc)  # raises what is not the formatter's own failure
        # Formatter exceptions can contain request data or secrets.
        log.warning("error_formatter failed; using default error response")
        return default


def _allowed_methods(headers: Headers) -> tuple[str, ...]:
    methods: list[str] = []
    for name, value in headers:
        if name.lower() == b"allow":
            for part in value.decode("latin-1").split(","):
                stripped = part.strip()
                if stripped:
                    methods.append(stripped)
    return tuple(methods)


def _event_details(
    err: HTTPError, formatter: ErrorFormatter
) -> list[dict[str, Any]] | None:
    items = _wire_detail_items(err.api_error)
    base = formatter.renderer.wire if isinstance(formatter, WireFormatter) else None
    wire = _error_wire(base, err.api_error)
    if wire is not None and not is_wire_only(formatter) and items is not None:
        encoded = core.encode_json(items, wire=wire)
        return cast("list[dict[str, Any]]", core.decode_json(encoded))
    return err.details


def format_http_error(
    err: HTTPError,
    formatter: ErrorFormatter | None,
    exc: Exception | None = None,
) -> Response:
    if formatter is None:
        wire = _error_wire(None, err.api_error)
        return err.response if wire is None else _rendered_wire(err, wire)
    if isinstance(formatter, WireFormatter):
        default = err.rendered(formatter.renderer)
    else:
        wire = _error_wire(None, err.api_error)
        default = err.response if wire is None else _rendered_wire(err, wire)
    method, path, route, query = request_meta.get()
    event = ErrorEvent(
        status=err.status,
        code=err.code,
        message=err.message,
        details=_event_details(err, formatter),
        request_id=err.rid,
        headers=decode_headers(err.extra_headers),
        exc=exc,
        method=method,
        path=path,
        route=route,
        query=query,
        allowed_methods=_allowed_methods(err.extra_headers),
        problems=err.problems,
        error=err.api_error,
    )
    return format_error(event, default, formatter)


def public_error(
    error: APIError,
    formatter: ErrorFormatter | None = None,
    exc: Exception | None = None,
) -> Response:
    extra: dict[str, Any] = {"message": error.message}
    if error.details is not None:
        extra["details"] = error.details
    err = HTTPError(error.status, error.code, checked_headers(error.headers), **extra)
    err.api_error = error
    mapped = getattr(error, MAPPED_CAUSE, None)
    if isinstance(mapped, Exception):
        exc = mapped
        if isinstance(mapped, ValidationError):
            err.problems = tuple(mapped.details)
    return format_http_error(err, formatter, exc=exc or error)


def checked_headers(headers: dict[str, str]) -> list[tuple[bytes, bytes]]:
    """The headers of an ``APIError`` that pass the same checks as a ``Response``'s
    (no control characters, no framing headers); the others are dropped and logged."""
    if not headers:
        return []
    kept, dropped = core.checked_headers(headers)
    for problem in dropped:
        log.warning("error header dropped: %s", problem)
    return kept


def builtin_error(
    exc: Exception, formatter: ErrorFormatter | None = None
) -> Response | None:
    """Answers for the framework's own request errors."""
    if isinstance(exc, HTTPError):
        return format_http_error(exc, formatter, exc=exc)
    if isinstance(exc, ValidationError):
        details = [
            {"path": d.path, "code": d.code, "message": d.message} for d in exc.details
        ]
        status = HTTPStatus.UNPROCESSABLE_ENTITY
        err = HTTPError(status, "validation_error", details=details)
        err.problems = tuple(exc.details)
        return format_http_error(err, formatter, exc=exc)
    if isinstance(exc, InvalidBody):
        status = INVALID_BODY_STATUS.get(exc.code, HTTPStatus.BAD_REQUEST)
        return format_http_error(
            HTTPError(status, exc.code, message=exc.message), formatter, exc=exc
        )
    return None


def debug_details(exc: Exception) -> dict[str, Any]:
    """What ``debug=True`` adds to the answer for an unhandled exception."""
    kind = type(exc)
    return {
        "exception": f"{kind.__module__}.{kind.__qualname__}",
        "message": str(exc),
        "traceback": traceback.format_exception(exc),
    }


def _framework_answer(exc: Exception, registry: ErrorRegistry) -> Response | None:
    """``builtin_error``, unless an application handler owns this Model rule.

    Only a handler registered for ``ModelValidationError`` or a subclass counts:
    one for ``Exception``, ``ModelError`` or ``ValidationError`` leaves the
    ``422`` as it is.
    """
    if isinstance(exc, ModelValidationError) and any(
        issubclass(kind, ModelValidationError) and kind in registry.handlers
        for kind in type(exc).__mro__
    ):
        return None
    return builtin_error(exc, registry.formatter)


async def error_response(
    exc: Exception, rid: str, registry: ErrorRegistry, debug: bool = False
) -> Response:
    """The HTTP answer for any exception raised while serving a request. With
    ``debug`` an unhandled exception is also described in the body."""
    known = _framework_answer(exc, registry)
    if known is not None:
        return known
    public = exc if isinstance(exc, APIError) else await registry.translate(exc)
    return _translated(public, exc, rid, debug, registry.formatter)


def error_response_now(
    exc: Exception, rid: str, registry: ErrorRegistry, debug: bool = False
) -> Response | None:
    """``error_response`` without a coroutine, or ``None`` when an application
    handler matches ``exc`` and may need to await."""
    known = _framework_answer(exc, registry)
    if known is not None:
        return known
    if isinstance(exc, APIError):
        return public_error(exc, registry.formatter)
    if not registry.is_builtin(exc):
        return None
    return _translated(
        registry.translate_builtin(exc), exc, rid, debug, registry.formatter
    )


def _translated(
    public: APIError | None,
    exc: Exception,
    rid: str,
    debug: bool,
    formatter: ErrorFormatter | None = None,
) -> Response:
    if public is not None:
        return public_error(public, formatter, exc=exc)
    log.error("unhandled error in request %s", rid, exc_info=exc)
    status = HTTPStatus.INTERNAL_SERVER_ERROR
    if debug:
        details = debug_details(exc)
        err = HTTPError(status, "internal_error", request_id=rid, debug=details)
    else:
        err = HTTPError(status, "internal_error", request_id=rid)
    return format_http_error(err, formatter, exc=exc)
