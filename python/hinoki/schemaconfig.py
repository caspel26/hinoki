"""Typed, immutable configuration for Schema classes."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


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

    def __post_init__(self) -> None:
        if type(self.extra) is not SchemaExtra:
            raise TypeError("extra must be a SchemaExtra member")
        if type(self.coerce) is not Coerce:
            raise TypeError("coerce must be a Coerce member")


__all__ = ["Coerce", "SchemaConfig", "SchemaExtra"]
