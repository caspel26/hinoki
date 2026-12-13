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

__all__ = [
    "BytesRenderer",
    "HTMLRenderer",
    "JSONRenderer",
    "Renderer",
    "TextRenderer",
    "XMLRenderer",
]

MAX_INDENT = 16
MAX_MEDIA_TYPE = 127
_MEDIA_TYPE_RE = re.compile(
    r"^[!#$%&'+\-.^_`|~0-9A-Za-z]+/[!#$%&'+\-.^_`|~0-9A-Za-z]+$"
)


class Renderer:
    """Base class of response renderers."""

    media_type: ClassVar[str] = ""
    # True when ``render`` can take schema instances, UUIDs and datetimes as
    # they are; otherwise it receives the JSON-compatible form.
    consumes_objects: ClassVar[bool] = False

    @property
    def content_type(self) -> str:
        """The ``Content-Type`` header value of an answer (default: the media
        type). Negotiation and the OpenAPI document use ``media_type``."""
        return self.media_type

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
      ``default`` turns a value that is not JSON (a ``Decimal``, a ``Path``) into
      one that is;
    * byte form: ``datetime_utc="Z"`` writes ``Z`` for a zero offset,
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
            )
            if (utc, precision, separators) != ("+00:00", "us", "compact")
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

    def render(self, value: object, request: Request) -> bytes:  # noqa: ARG002
        if not isinstance(value, str):
            raise TypeError("HTMLRenderer needs the handler to return a str")
        return value.encode()


class TextRenderer(Renderer):
    """A handler that returns ``str`` answers plain text (UTF-8)."""

    media_type = "text/plain; charset=utf-8"

    def render(self, value: object, request: Request) -> bytes:  # noqa: ARG002
        if not isinstance(value, str):
            raise TypeError("TextRenderer needs the handler to return a str")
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

    media_type: ClassVar[str] = "application/octet-stream"
    consumes_objects = True

    def __init__(
        self,
        media_type: str = "application/octet-stream",
        *,
        allow_json: bool = False,
    ) -> None:
        allow = _flag("allow_json", allow_json)
        # The type is per instance, unlike the other renderers' class constant.
        self.media_type = _checked_bytes_media_type(  # type: ignore[misc]
            media_type, allow_json=allow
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
    types = [r.media_type for r in found]
    if not found or "" in types or len(set(types)) != len(types):
        raise ValueError(
            "renderers must be a non-empty list of renderers with distinct media types"
        )
    return found


def negotiate(accept: str, renderers: Sequence[Renderer]) -> Renderer | None:
    """The renderer that best fits ``accept`` (``None`` means 406)."""
    index = core.negotiate_media(accept, [r.media_type for r in renderers])
    return None if index is None else renderers[index]
