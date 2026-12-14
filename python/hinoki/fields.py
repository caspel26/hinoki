"""Field declarations: constraints, defaults and the ``UNSET`` sentinel."""

from __future__ import annotations

import enum
import hmac
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from types import UnionType
from typing import (
    Annotated,
    Any,
    Final,
    Literal,
    Union,
    get_args,
    get_origin,
    overload,
)

__all__ = [
    "UNSET",
    "Email",
    "Field",
    "Secret",
    "Slug",
    "Unset",
    "Url",
]


class Unset(enum.Enum):
    """Type of ``UNSET``: a field that was absent from the input (PATCH)."""

    _SENTINEL = "UNSET"

    def __repr__(self) -> str:
        return "UNSET"

    def __bool__(self) -> Literal[False]:
        return False


UNSET: Final = Unset._SENTINEL


@dataclass(frozen=True, slots=True)
class FieldInfo:
    """Constraints, alias and default of one schema field."""

    min_length: int | None = None
    max_length: int | None = None
    pattern: str | None = None
    ge: float | Decimal | None = None
    le: float | Decimal | None = None
    gt: float | Decimal | None = None
    lt: float | Decimal | None = None
    one_of: tuple[Any, ...] | None = None
    max_digits: int | None = None
    decimal_places: int | None = None
    multiple_of: int | Decimal | None = None
    strip: bool | None = None
    lower: bool | None = None
    upper: bool | None = None
    alias: str | None = None
    discriminator: str | None = None
    default_factory: Callable[[], Any] | None = None
    description: str | None = None
    examples: tuple[Any, ...] | None = None
    deprecated: bool | None = None
    datetime_utc: Literal["+00:00", "Z"] | None = None
    datetime_precision: Literal["us", "ms"] | None = None

    def notes(self) -> dict[str, object]:
        """The documentation-only options that were set; they never validate."""
        names = ("description", "examples", "deprecated")
        return {n: getattr(self, n) for n in names if getattr(self, n) is not None}

    def wire_options(self) -> dict[str, object]:
        """The serialization-only options that were set; they never validate."""
        names = ("datetime_utc", "datetime_precision")
        return {n: getattr(self, n) for n in names if getattr(self, n) is not None}

    def constraints(self) -> dict[str, object]:
        """Only the constraints that were actually set."""
        names = (
            "min_length",
            "max_length",
            "pattern",
            "ge",
            "le",
            "gt",
            "lt",
            "one_of",
            "max_digits",
            "decimal_places",
            "multiple_of",
            "strip",
            "lower",
            "upper",
        )
        return {n: getattr(self, n) for n in names if getattr(self, n) is not None}


# A default (``name: T = Field(...)``) takes only what does not validate: the
# wire name, a discriminator, wire format options and the documentation notes.
# Constraints belong in ``Annotated[T, Field(...)]``, where the third overload
# types them.
@overload
def Field[T](
    *,
    default_factory: Callable[[], T],
    alias: str | None = None,
    description: str | None = None,
    examples: Sequence[Any] | None = None,
    deprecated: bool | None = None,
    datetime_utc: Literal["+00:00", "Z"] | None = None,
    datetime_precision: Literal["us", "ms"] | None = None,
) -> T: ...
@overload
def Field(
    *,
    alias: str | None = None,
    discriminator: str | None = None,
    description: str | None = None,
    examples: Sequence[Any] | None = None,
    deprecated: bool | None = None,
    datetime_utc: Literal["+00:00", "Z"] | None = None,
    datetime_precision: Literal["us", "ms"] | None = None,
) -> Any: ...
@overload
def Field(
    *,
    min_length: int | None = None,
    max_length: int | None = None,
    pattern: str | None = None,
    ge: float | Decimal | None = None,
    le: float | Decimal | None = None,
    gt: float | Decimal | None = None,
    lt: float | Decimal | None = None,
    one_of: Sequence[Any] | None = None,
    max_digits: int | None = None,
    decimal_places: int | None = None,
    multiple_of: int | Decimal | None = None,
    strip: bool | None = None,
    lower: bool | None = None,
    upper: bool | None = None,
    format: str | None = None,
    alias: str | None = None,
    discriminator: str | None = None,
    description: str | None = None,
    examples: Sequence[Any] | None = None,
    deprecated: bool | None = None,
    datetime_utc: Literal["+00:00", "Z"] | None = None,
    datetime_precision: Literal["us", "ms"] | None = None,
) -> FieldInfo: ...
def Field(**options: Any) -> Any:
    """Declare constraints (inside ``Annotated``) or a default factory.

    ``tags: list[str] = Field(default_factory=list)`` gives a per-instance
    default; ``title: Annotated[str, Field(min_length=1)]`` adds constraints.
    """
    if "format" in options:
        options = resolve_format(options)
    if options.get("one_of") is not None:
        # a tuple: hashable, so ``Annotated`` can cache it
        options["one_of"] = tuple(options["one_of"])
    if options.get("examples") is not None:
        options["examples"] = tuple(options["examples"])
    datetime_utc = options.get("datetime_utc")
    if datetime_utc is not None and datetime_utc not in ("+00:00", "Z"):
        raise ValueError(
            f"datetime_utc must be one of ('+00:00', 'Z'), got {datetime_utc!r}"
        )
    datetime_precision = options.get("datetime_precision")
    if datetime_precision is not None and datetime_precision not in ("us", "ms"):
        msg = (
            "datetime_precision must be one of ('us', 'ms'), "
            f"got {datetime_precision!r}"
        )
        raise ValueError(msg)
    return FieldInfo(**options)


def carries_field(hint: object) -> bool:
    """Whether ``hint`` is ``Annotated[...]`` with a ``Field(...)`` among its
    metadata, at the top or inside an ``Optional``/union arm."""
    if get_origin(hint) is Annotated:
        return any(
            isinstance(mark, FieldInfo) for mark in getattr(hint, "__metadata__", ())
        )
    if get_origin(hint) in (Union, UnionType):
        return any(carries_field(arm) for arm in get_args(hint))
    return False


# Ready-made patterns for common formats; they run in the Rust engine like any pattern
# (whole value, linear time). ``Field(format="email")`` is ``Field(pattern=...)``.
FORMATS = {
    "email": r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}",
    "url": r"https?://[^\s/?#]+([/?#]\S*)?",
    "slug": r"[a-z0-9]+(-[a-z0-9]+)*",
    "hex_color": r"#[0-9a-fA-F]{6}",
}


def resolve_format(options: dict[str, Any]) -> dict[str, Any]:
    """Replace ``format=`` by the pattern it stands for."""
    name = options.pop("format")
    if name not in FORMATS:
        raise ValueError(f"unknown format {name!r}; known: {sorted(FORMATS)}")
    if options.get("pattern") is not None:
        raise ValueError("use format= or pattern=, not both")
    return {**options, "pattern": FORMATS[name]}


# Ready-made annotations: ``email: Email`` is ``Annotated[str, Field(format="email")]``.
Email = Annotated[str, Field(format="email")]
Url = Annotated[str, Field(format="url")]
Slug = Annotated[str, Field(format="slug")]


MASK = "**********"
"""What a ``Secret`` shows instead of its value."""


class Secret:
    """Text that never shows itself: ``repr``, ``str``, ``dump()`` and JSON
    responses give ``**********``; ``reveal()`` returns the text.

    The one secret type of Hinoki: a ``Schema`` field, a ``Settings`` field, a
    ``JWTKey`` and ``SessionSettings(csrf_secret=...)`` all take it."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError("Secret takes a str")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return f"Secret({MASK!r})"

    def __str__(self) -> str:
        return MASK

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Secret) and hmac.compare_digest(
            self._value.encode(), other._value.encode()
        )

    def __hash__(self) -> int:
        return hash((Secret, self._value))

    def __len__(self) -> int:
        return len(self._value)

    def __bool__(self) -> bool:
        return bool(self._value)


type SecretInput = (
    bytes
    | bytearray
    | memoryview
    | str
    | Secret
    | Sequence[bytes | bytearray | memoryview | str | Secret]
)


def secret_bytes(value: bytes | bytearray | memoryview | str | Secret) -> bytes:
    """The bytes of key material given as bytes, text (UTF-8) or a ``Secret``."""
    if isinstance(value, Secret):
        return value.reveal().encode()
    return value.encode() if isinstance(value, str) else bytes(value)


def _secret_item(item: object, label: str) -> bytes:
    if isinstance(item, (bytes, bytearray, memoryview, str, Secret)):
        return secret_bytes(item)
    raise TypeError(f"{label} must be bytes, str, Secret or a sequence of them")


def secret_keys(
    value: SecretInput,
    *,
    min_bytes: int = 0,
    label: str = "secret",
) -> tuple[bytes, ...]:
    """Normalize one secret or a non-empty sequence of secrets to key bytes.

    The first key signs new tokens; every key verifies existing ones.
    """
    keys: tuple[bytes, ...]
    if isinstance(value, (bytes, bytearray, memoryview, str, Secret)):
        keys = (secret_bytes(value),)
    elif isinstance(value, Sequence):
        if not value:
            raise ValueError(f"{label} cannot be empty")
        keys = tuple(_secret_item(item, label) for item in value)
    else:
        raise TypeError(f"{label} must be bytes, str, Secret or a sequence of them")
    for key in keys:
        if len(key) < min_bytes:
            raise ValueError(f"{label} needs at least {min_bytes} bytes")
    return keys
