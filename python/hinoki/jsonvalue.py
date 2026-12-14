"""``JsonValue``: any value a JSON document holds, as a ``Schema`` field type and
as the type of a ``Model`` column."""

from __future__ import annotations

import datetime
import types
import typing
from decimal import Decimal
from enum import Enum
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network
from pathlib import PurePath
from uuid import UUID

if typing.TYPE_CHECKING:
    from hinoki.fields import Secret
    from hinoki.schema.base import Schema

type JsonValue = (
    dict[str, JsonValue] | list[JsonValue] | str | int | float | bool | None
)
"""An object, array, string, number, boolean or null, nested to any of these.
Numbers are finite, object keys are strings, and a value nests at most 127
containers."""

type JsonSerializable = (
    dict[str, JsonSerializable]
    | list[JsonSerializable]
    | tuple[JsonSerializable, ...]
    | set[JsonSerializable]
    | frozenset[JsonSerializable]
    | str
    | int
    | float
    | bool
    | bytes
    | memoryview
    | UUID
    | datetime.datetime
    | datetime.date
    | datetime.time
    | datetime.timedelta
    | Decimal
    | IPv4Address
    | IPv6Address
    | IPv4Network
    | IPv6Network
    | PurePath
    | Enum
    | Secret
    | Schema
    | None
)
"""Any value ``JSONRenderer`` can encode natively in Rust."""

type JsonObject = dict[str, JsonSerializable]
"""A JSON object whose keys are strings decided at runtime and whose values are
any ``JsonSerializable`` value (nested at most 127 containers, finite numbers,
no NUL)."""


class DecodedText(str):
    """A top-level JSON string a database driver has already decoded, as a row of
    ``db.afetch`` holds it. It is a ``str`` in every way; the class only tells
    ``Model.from_row`` not to read it as JSON text a second time."""

    __slots__ = ()


def _bare(annotation: object) -> object:
    while typing.get_origin(annotation) is typing.Annotated:
        annotation = typing.get_args(annotation)[0]
    return annotation


def _without_none(annotation: object) -> tuple[object, bool]:
    """``(type, optional)`` of an annotation, ``Annotated`` layers removed."""
    base = _bare(annotation)
    if typing.get_origin(base) not in (typing.Union, types.UnionType):
        return base, False
    members = typing.get_args(base)
    rest = [_bare(m) for m in members if m is not type(None)]
    return (rest[0] if len(rest) == 1 else base), len(rest) != len(members)


def json_value_column(annotation: object) -> bool | None:
    """For a column declared ``JsonValue`` or ``JsonValue | None``, whether it
    is the optional form; ``None`` for any other annotation."""
    base, optional = _without_none(annotation)
    return optional if base is JsonValue else None
