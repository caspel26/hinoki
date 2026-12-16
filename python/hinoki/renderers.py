"""Response renderers, chosen from the request's ``Accept`` header.

``@http.get("/x", renderers=[JSONRenderer(), CSVRenderer()])`` lists what an action
can answer; the default is JSON only. Negotiation (quality values, wildcards,
specificity) runs in Rust; with no acceptable renderer the answer is 406 before
the handler runs. A renderer receives the JSON-compatible form of the handler's
result and returns bytes. Error bodies are always JSON.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, ClassVar

from hinoki import core

if TYPE_CHECKING:
    from hinoki.http.request import Request
    from hinoki.http.response import Redirect, ResponseHeaders

__all__ = [
    "BytesRenderer",
    "HTMLRenderer",
    "JSONRenderer",
    "NotAcceptableAction",
    "RedirectRenderer",
    "Renderer",
    "TextRenderer",
    "XMLRenderer",
]

MAX_INDENT = 16
MAX_MEDIA_TYPE = 127
_MAX_ACCEPT_IN_ERROR = 80
_MEDIA_TYPE_RE = re.compile(
    r"^[!#$%&'+\-.^_`|~0-9A-Za-z]+/[!#$%&'+\-.^_`|~0-9A-Za-z]+$"
)

LocationFactory = Callable[[Any, "Request"], str]


class Renderer:
    """Base class of response renderers."""

    media_type: str = ""
    # True when ``render`` can take schema instances, UUIDs and datetimes as
    # they are; otherwise it receives the JSON-compatible form.
    consumes_objects: ClassVar[bool] = False

    @property
    def content_type(self) -> str:
        """The ``Content-Type`` header value of an answer (default: the media
        type). Negotiation and the OpenAPI document use ``media_type``."""
        return self.media_type

    def can_render(self, value: object) -> bool:  # noqa: ARG002
        """Whether this renderer can serialize ``value`` (default: ``True``)."""
        return True

    def render(self, value: object, request: Request) -> bytes:
        raise NotImplementedError

    def response_headers(self, value: object) -> Sequence[tuple[str, str]]:  # noqa: ARG002
        """Headers added to a successful answer this renderer wrote for
        ``value`` (default: none)."""
        return ()


DATETIME_UTC = ("+00:00", "Z")
DATETIME_PRECISION = ("us", "ms")
JSON_SEPARATORS = ("compact", "spaced")


def _choice(name: str, value: object, allowed: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"{name} must be one of: {', '.join(allowed)}")
    return value


def _flag(name: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be True or False")
    return value


class JSONRenderer(Renderer):
    """JSON, written by the Rust encoder. Customise without leaving Rust:

    * options: ``JSONRenderer(indent=2, sort_keys=True, default=fn)`` where
      ``default`` is a true fallback called only for types the Rust encoder does
      not handle natively (a custom class, for instance);
    * byte form: ``datetime_utc="Z"`` writes ``Z`` for a zero offset,
      ``datetime_normalize_utc=True`` converts timezone-aware non-UTC datetimes
      to UTC before formatting (naive datetimes are left unchanged),
      ``datetime_precision="ms"`` truncates a fraction of a second to
      milliseconds, ``json_separators="spaced"`` writes ``", "`` and ``": "``,
      ``ensure_ascii=True`` escapes non-ASCII text and ``json_charset=True``
      sends ``application/json; charset=utf-8``, as ``json.dumps`` and Django
      do (the settings ``wire.*`` build the application's default renderer from
      the same options);
    * a subclass overriding ``prepare(value, request)`` to reshape the result
      (envelopes, key renaming) before it is encoded, and/or ``media_type`` (for
      ``application/vnd.api+json``).
    """

    media_type = "application/json"
    consumes_objects = True

    def __init__(  # noqa: PLR0913 - the byte-form options are named public options
        self,
        indent: int | None = None,
        sort_keys: bool = False,
        default: Callable[[Any], Any] | None = None,
        *,
        datetime_utc: str = "+00:00",
        datetime_precision: str = "us",
        datetime_normalize_utc: bool = False,
        json_separators: str = "compact",
        ensure_ascii: bool = False,
        json_charset: bool = False,
    ) -> None:
        if indent is not None and not 0 <= indent <= MAX_INDENT:
            raise ValueError(f"indent must be 0 to {MAX_INDENT} or None")
        utc = _choice("datetime_utc", datetime_utc, DATETIME_UTC)
        precision = _choice(
            "datetime_precision", datetime_precision, DATETIME_PRECISION
        )
        normalize_utc = _flag("datetime_normalize_utc", datetime_normalize_utc)
        separators = _choice("json_separators", json_separators, JSON_SEPARATORS)
        self.indent = indent
        self.sort_keys = sort_keys
        self.default = default
        self.ensure_ascii = _flag("ensure_ascii", ensure_ascii)
        self.json_charset = _flag("json_charset", json_charset)
        # None keeps the encoder on exactly the bytes it always wrote.
        self.wire: core.JsonWire | None = (
            core.JsonWire(
                spaced=separators == "spaced",
                utc_z=utc == "Z",
                millis=precision == "ms",
                normalize_utc=normalize_utc,
            )
            if (utc, precision, normalize_utc, separators)
            != ("+00:00", "us", False, "compact")
            else None
        )

    @property
    def content_type(self) -> str:
        return (
            f"{self.media_type}; charset=utf-8"
            if self.json_charset
            else self.media_type
        )

    def prepare(self, value: object, request: Request) -> object:  # noqa: ARG002
        """Hook: the value to encode (default: unchanged)."""
        return value

    def render(self, value: object, request: Request) -> bytes:
        return core.encode_json(
            self.prepare(value, request),
            self.indent,
            self.sort_keys,
            self.default,
            self.ensure_ascii,
            self.wire,
        )


def is_default_json_renderer(renderer: Renderer) -> bool:
    """Whether this exact renderer has no custom behavior or JSON options."""
    return (
        type(renderer) is JSONRenderer
        and renderer.media_type == "application/json"
        and renderer.indent is None
        and not renderer.sort_keys
        and renderer.default is None
        and renderer.wire is None
        and not renderer.ensure_ascii
        and not renderer.json_charset
        and set(vars(renderer)) == JSON_RENDERER_STATE
    )


class HTMLRenderer(Renderer):
    """A handler that returns ``str`` answers HTML (UTF-8). The string is sent
    as is: escape untrusted data before putting it in."""

    media_type = "text/html; charset=utf-8"

    def can_render(self, value: object) -> bool:
        return isinstance(value, str)

    def render(self, value: object, request: Request) -> bytes:  # noqa: ARG002
        if not isinstance(value, str):
            raise TypeError(
                f"HTMLRenderer needs the handler to return a str, got "
                f"{type(value).__name__}"
            )
        return value.encode()


class TextRenderer(Renderer):
    """A handler that returns ``str`` answers plain text (UTF-8)."""

    media_type = "text/plain; charset=utf-8"

    def can_render(self, value: object) -> bool:
        return isinstance(value, str)

    def render(self, value: object, request: Request) -> bytes:  # noqa: ARG002
        if not isinstance(value, str):
            raise TypeError(
                f"TextRenderer needs the handler to return a str, got "
                f"{type(value).__name__}"
            )
        return value.encode()


class XMLRenderer(Renderer):
    """The result as XML (UTF-8, with an XML declaration), written by the Rust
    encoder, which accepts what the JSON encoder accepts.

    A mapping becomes child elements named by its keys, a list becomes repeated
    ``item`` elements, ``None`` an empty element, and ``true``/``false`` are
    written in lower case. Keys are spelled as JSON spells them (``None`` as
    ``null``, booleans ``true``/``false``, integers in decimal) and any other
    key is refused, as JSON refuses it. A key that is not a valid XML name (it
    has a space, starts with a digit, begins with ``xml``) is written as
    ``<item key="...">`` instead of failing. Characters XML 1.0 cannot carry
    are replaced by U+FFFD. ``XMLRenderer(root="orders", item="order")`` renames
    the root element and the list item.
    """

    media_type = "application/xml; charset=utf-8"
    consumes_objects = True

    def __init__(self, root: str = "response", item: str = "item") -> None:
        if not (core.xml_name_ok(root) and core.xml_name_ok(item)):
            raise ValueError("root and item must be valid XML element names")
        self.root = root
        self.item = item

    def render(self, value: object, request: Request) -> bytes:  # noqa: ARG002
        return core.encode_xml(value, self.root, self.item)


def _checked_bytes_media_type(media_type: object, *, allow_json: bool) -> str:
    if (
        not isinstance(media_type, str)
        or len(media_type) > MAX_MEDIA_TYPE
        or not _MEDIA_TYPE_RE.fullmatch(media_type)
    ):
        raise ValueError(
            "media_type must be a valid 'type/subtype' without wildcards or parameters"
        )
    normalized = media_type.lower()
    _, subtype = normalized.split("/", 1)
    if not allow_json and (subtype == "json" or subtype.endswith("+json")):
        raise ValueError(
            f"{normalized!r} is a JSON media type; use JSONRenderer or pass "
            "allow_json=True"
        )
    return normalized


def _extract_bytes(value: object) -> bytes | None:
    if type(value) is bytes:
        return value
    if isinstance(value, bytes | bytearray | memoryview):
        return bytes(value)
    return None


class BytesRenderer(Renderer):
    """A handler that returns ``bytes`` (or an object whose ``body`` attribute
    is ``bytes``) answers with those raw bytes under ``media_type`` (default
    ``application/octet-stream``).

    ``media_type`` must be a valid ``type/subtype`` token pair without wildcards
    or parameters. JSON media types (``*/json`` and ``*/*+json``) are refused
    unless ``allow_json=True`` is passed explicitly.
    """

    media_type: str = "application/octet-stream"
    consumes_objects = True

    def __init__(
        self,
        media_type: str = "application/octet-stream",
        *,
        allow_json: bool = False,
    ) -> None:
        allow = _flag("allow_json", allow_json)
        self.media_type = _checked_bytes_media_type(media_type, allow_json=allow)

    def can_render(self, value: object) -> bool:
        return (
            _extract_bytes(value) is not None
            or _extract_bytes(getattr(value, "body", None)) is not None
        )

    def render(self, value: object, request: Request) -> bytes:  # noqa: ARG002
        direct = _extract_bytes(value)
        if direct is not None:
            return direct
        body = _extract_bytes(getattr(value, "body", None))
        if body is not None:
            return body
        raise TypeError(
            "BytesRenderer needs the handler to return bytes "
            "(or an object with a bytes body)"
        )


def _checked_redirect_headers(
    headers: ResponseHeaders,
) -> tuple[tuple[bytes, bytes], ...]:
    # Local import avoids circular dependency with hinoki.http.response.
    from hinoki.http.response import encode_header  # noqa: PLC0415

    items = list(headers.items()) if hasattr(headers, "items") else list(headers)
    encoded: list[tuple[bytes, bytes]] = []
    for name, value in items:
        if name.lower() == "location":
            raise ValueError("RedirectRenderer headers cannot include Location")
        encoded.append(encode_header(name, value))
    return tuple(encoded)


def _checked_redirect_media_type(media_type: object) -> str:
    if media_type == "":
        return ""
    if (
        not isinstance(media_type, str)
        or len(media_type) > MAX_MEDIA_TYPE
        or not _MEDIA_TYPE_RE.fullmatch(media_type)
    ):
        raise ValueError(
            f"RedirectRenderer media_type must be a valid 'type/subtype' without "
            f"wildcards or parameters, got {media_type!r}"
        )
    return media_type.lower()


class RedirectRenderer(Renderer):
    """Answer with an HTTP redirect (307 by default) instead of a rendered body.

    Pass ``RedirectRenderer(location, status=307)`` to ``on_not_acceptable=`` on
    a route to redirect any unmatched ``Accept`` header instead of answering
    406, or include ``RedirectRenderer(location, media_type="text/html")`` in
    ``renderers=`` so a matching ``Accept`` header negotiates the redirect.

    ``location`` is a URL string or a callable ``(value, request) -> str``.
    Targets are validated with the same rules as ``http.Redirect``: only
    relative references are allowed unless ``allow_external=True`` is passed,
    and spaces, backslashes and control characters are always refused.
    """

    consumes_objects = True

    def __init__(
        self,
        location: str | LocationFactory,
        *,
        media_type: str = "",
        status: int = 307,
        headers: ResponseHeaders = (),
        allow_external: bool = False,
    ) -> None:
        # Local import avoids circular dependency with hinoki.http.response.
        from hinoki.http.response import (  # noqa: PLC0415
            REDIRECT_STATUSES,
            check_redirect_target,
        )

        if isinstance(status, bool) or status not in REDIRECT_STATUSES:
            raise ValueError(
                "RedirectRenderer status must be 301, 302, 303, 307 or 308, "
                f"got {status!r}"
            )
        allow = _flag("allow_external", allow_external)
        if isinstance(location, str):
            check_redirect_target(location, allow)
        elif not callable(location):
            raise TypeError(
                "RedirectRenderer location must be a str or callable(value, request), "
                f"got {type(location).__name__}"
            )
        self.location: str | LocationFactory = location
        self.media_type: str = _checked_redirect_media_type(media_type)
        self.status: int = status
        self.allow_external: bool = allow
        self.headers: tuple[tuple[bytes, bytes], ...] = _checked_redirect_headers(
            headers
        )

    @property
    def is_static(self) -> bool:
        """Whether ``location`` is a fixed string that needs no handler result."""
        return isinstance(self.location, str)

    def resolve_location(self, value: object, request: Request | None) -> str:
        """Compute and validate the ``Location`` target for this request."""
        if isinstance(self.location, str):
            return self.location
        if request is None:
            raise RuntimeError("RedirectRenderer callable needs a Request")
        # Local import avoids circular dependency with hinoki.http.response.
        from hinoki.http.response import check_redirect_target  # noqa: PLC0415

        target = self.location(value, request)
        if not isinstance(target, str):
            raise TypeError(
                "RedirectRenderer location callable must return a str, got "
                f"{type(target).__name__}"
            )
        check_redirect_target(target, self.allow_external)
        return target

    def redirect_headers(
        self, value: object, request: Request | None, *, vary: bool
    ) -> list[tuple[bytes, bytes]]:
        """Encoded redirect headers including ``Location`` and optional ``Vary``."""
        # Local import avoids circular dependency with hinoki.http.response.
        from hinoki.http.response import encode_header  # noqa: PLC0415

        target = self.resolve_location(value, request)
        head: list[tuple[bytes, bytes]] = [
            encode_header("location", target),
            *self.headers,
        ]
        if vary and not any(name == b"vary" for name, _ in head):
            head.append((b"vary", b"accept"))
        return head

    def render(self, value: object, request: Request) -> bytes:  # noqa: ARG002
        return b""


type NotAcceptableAction = RedirectRenderer | Redirect


def check_not_acceptable(value: object) -> NotAcceptableAction | None:
    """Validate a route's ``on_not_acceptable=`` option at declaration."""
    if value is None:
        return None
    # Local imports avoid circular dependency with errors and http.response.
    from hinoki.errors import RegistrationError  # noqa: PLC0415
    from hinoki.http.response import Redirect  # noqa: PLC0415

    if isinstance(value, (RedirectRenderer, Redirect)):
        return value
    raise RegistrationError(
        "on_not_acceptable must be a RedirectRenderer or http.Redirect, "
        f"got {type(value).__name__} ({value!r}); pass e.g. "
        "RedirectRenderer(location, status=307) or http.Redirect('/path', status=307)"
    )


def _base_media_type(media_type: str) -> str:
    return media_type.split(";", 1)[0].strip().lower()


def _safe_accept_display(accept: str) -> str:
    cleaned = "".join(ch for ch in accept if " " <= ch <= "~")
    if len(cleaned) > _MAX_ACCEPT_IN_ERROR:
        return cleaned[: _MAX_ACCEPT_IN_ERROR - 3] + "..."
    return cleaned


def not_acceptable_message(accept: str, available: str) -> str:
    """Actionable 406 message naming the offending Accept header, available
    media types and how to fix the request."""
    shown = _safe_accept_display(accept)
    if shown:
        return (
            f"Accept {shown!r} does not match any available renderer "
            f"(available: {available}); send one of those media types or omit Accept"
        )
    return (
        f"no available renderer matches this request (available: {available}); "
        "send an Accept header matching one of those media types"
    )


JSON_RENDERER_STATE = {
    "indent",
    "sort_keys",
    "default",
    "wire",
    "ensure_ascii",
    "json_charset",
}

_PLAIN_RENDERER_STATE: dict[type[Renderer], set[str]] = {
    JSONRenderer: JSON_RENDERER_STATE,
    HTMLRenderer: set(),
    TextRenderer: set(),
    XMLRenderer: {"root", "item"},
    BytesRenderer: {"media_type"},
}


def is_native_renderer(renderer: Renderer) -> bool:
    """Whether this is exactly a built-in renderer with only its documented
    options, so the native handler lane may call it without a ``Request``."""
    state = _PLAIN_RENDERER_STATE.get(type(renderer))
    return state is not None and set(vars(renderer)) == state


DEFAULT_RENDERERS: tuple[Renderer, ...] = (JSONRenderer(),)


def check_renderers(renderers: Sequence[Renderer]) -> tuple[Renderer, ...]:
    """Fail at declaration: at least one renderer, distinct media types."""
    found = (*renderers,)  # always a new tuple: identity marks "not chosen"
    if not found:
        raise ValueError(
            "renderers must be a non-empty sequence of Renderer instances; "
            "pass at least one renderer such as JSONRenderer()"
        )
    seen: dict[str, str] = {}
    for renderer in found:
        if not isinstance(renderer, Renderer):
            raise ValueError(
                f"renderers must be Renderer instances, got "
                f"{type(renderer).__name__} ({renderer!r}); pass an instance "
                "such as JSONRenderer()"
            )
        norm = _base_media_type(renderer.media_type)
        if not norm:
            raise ValueError(
                "renderers must be Renderer instances with a non-empty "
                f"media_type; {type(renderer).__name__}.media_type is "
                f"{renderer.media_type!r} — set media_type = 'type/subtype' "
                "on the renderer"
            )
        if norm in seen:
            raise ValueError(
                "renderers must be a list of renderers with distinct media "
                f"types: duplicate media_type {norm!r} from {seen[norm]} and "
                f"{type(renderer).__name__}; remove one or give it a distinct "
                "media_type"
            )
        seen[norm] = type(renderer).__name__
    return found


def negotiate(accept: str, renderers: Sequence[Renderer]) -> Renderer | None:
    """The renderer that best fits ``accept`` (``None`` means 406)."""
    if not renderers:
        return None
    if accept in ("", "*/*"):
        return renderers[0]
    if len(renderers) == 1 and accept == renderers[0].media_type:
        return renderers[0]
    index = core.negotiate_media(accept, [r.media_type for r in renderers])
    return None if index is None else renderers[index]
