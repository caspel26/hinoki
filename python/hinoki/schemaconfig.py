"""Typed, immutable configuration for Schema classes."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

DATETIME_UTC_MODES = ("+00:00", "Z")
DATETIME_PRECISIONS = ("us", "ms")


class SchemaExtra(StrEnum):
    """Policy for unknown string keys in decoded Schema input."""

    FORBID = "forbid"
    IGNORE = "ignore"


class Coerce(StrEnum):
    """How decoded input is read before it is checked.

    ``STRICT`` accepts only the declared JSON types. ``LAX`` also reads the
    values pydantic's lax mode reads: ``"5"``, ``" 5 "`` and ``5.0`` as an
    ``int``; ``"yes"``, ``"on"``, ``"t"``, ``"y"``, ``"1"`` and ``1`` (and their
    opposites) as a ``bool``; text as a ``float``; any form of UUID text as a
    ``UUID``; a bare date as midnight UTC. A number is never read as text, and a
    value that does not convert is refused with the usual ``type`` problem.
    """

    STRICT = "strict"
    LAX = "lax"


@dataclass(frozen=True, slots=True, kw_only=True)
class SchemaConfig:
    """Immutable class-level Schema behavior configuration."""

    extra: SchemaExtra = SchemaExtra.FORBID
    coerce: Coerce = Coerce.STRICT
    datetime_utc: Literal["+00:00", "Z"] | None = None
    datetime_precision: Literal["us", "ms"] | None = None

    def __post_init__(self) -> None:
        if type(self.extra) is not SchemaExtra:
            raise TypeError("extra must be a SchemaExtra member")
        if type(self.coerce) is not Coerce:
            raise TypeError("coerce must be a Coerce member")
        if (
            self.datetime_utc is not None
            and self.datetime_utc not in DATETIME_UTC_MODES
        ):
            raise ValueError(
                f"datetime_utc must be one of {DATETIME_UTC_MODES}, "
                f"got {self.datetime_utc!r}"
            )
        if (
            self.datetime_precision is not None
            and self.datetime_precision not in DATETIME_PRECISIONS
        ):
            raise ValueError(
                f"datetime_precision must be one of {DATETIME_PRECISIONS}, "
                f"got {self.datetime_precision!r}"
            )


__all__ = ["Coerce", "SchemaConfig", "SchemaExtra"]
