"""Small utilities shared by application code."""

from __future__ import annotations

import sys
from datetime import UTC, date, datetime
from typing import Protocol
from uuid import UUID

from hinoki import core

__all__ = [
    "Clock",
    "utc_now",
]


class Clock(Protocol):
    """A callable clock; inject one when time-dependent behavior needs control."""

    def __call__(self) -> datetime: ...


# From Python 3.14 ``uuid7`` is the standard library function itself, so a field
# declared with either name has the same default factory.
if sys.version_info >= (3, 14):
    # The alias marks an explicit re-export for type checkers.
    from uuid import uuid7 as uuid7  # noqa: PLC0414
else:

    def uuid7() -> UUID:
        """Return a time-ordered UUID version 7 (RFC 9562).

        On Python 3.14 and later this name is the standard library
        ``uuid.uuid7``; on 3.12 and 3.13 the value is generated in Rust.
        """
        return UUID(bytes=core.make_uuid7())


def utc_now() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(UTC)


def utc_today(clock: Clock = utc_now) -> date:
    """Return the UTC calendar date from an aware clock value."""
    return _read_utc(clock).date()


def _read_utc(clock: Clock) -> datetime:
    value = clock()
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("a Hinoki clock must return a timezone-aware datetime")
    try:
        offset = value.utcoffset()
    except (OverflowError, ValueError) as exc:
        raise ValueError("a Hinoki clock returned an invalid timezone") from exc
    if offset is None:
        raise ValueError("a Hinoki clock must return a timezone-aware datetime")
    return value.astimezone(UTC)
