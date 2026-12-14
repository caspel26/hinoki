"""Small value types applications use to configure the admin."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping
from typing import Any

from hinoki.ui.parts import SAFE_HREF, TONES, Avatar, Badge, Link, Stat, Tone


@dataclasses.dataclass(frozen=True, slots=True)
class Event:
    """One line of the recent-activity panel."""

    text: str
    when: str
    icon: str = "pencil"
    tone: Tone | str = Tone.ACCENT


class Refusal(Exception):
    """A write the admin refuses with a message meant for the person: raised from
    ``save`` or ``remove``, it is shown on the form and rolls the write back."""


@dataclasses.dataclass(frozen=True, slots=True)
class Extra:
    """A form field that is not a column of the model.

    ``kind`` is ``"password"`` (a masked input that is never filled in again) or
    ``"choices"`` (a set of checkboxes: ``choices`` are ``(value, label)`` pairs
    and the submitted value is a ``frozenset`` of the checked ones). The values
    reach ``ModelAdmin.check`` and ``save`` next to the model's own columns."""

    name: str
    label: str
    kind: str
    note: str = ""
    choices: tuple[tuple[str, str], ...] = ()


@dataclasses.dataclass(frozen=True, slots=True)
class Tab:
    """A saved filter shown as a tab: ``Tab("Drafts", {"published": False})``."""

    label: str
    filters: Mapping[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True, slots=True)
class Filter:
    """A list filter on a column, or on a column of a forward relation
    (``"author__name"``): ``Filter("price", ops=("gte", "lte"))``.

    ``ops`` are the operators a client may use, among ``eq``, ``ne``,
    ``contains`` (text), ``gt``, ``gte``, ``lt``, ``lte`` (ordered types), ``in``
    and ``isnull`` (nullable columns); unset, the column's type picks them."""

    field: str
    ops: tuple[str, ...] = ()
    label: str = ""


@dataclasses.dataclass(frozen=True, slots=True)
class Fieldset:
    """A titled group of form fields; ``collapsed`` renders it closed."""

    title: str
    fields: tuple[str, ...]
    collapsed: bool = False


# What an activity provider and a role function look like.
ActivityProvider = Callable[[Any], Any]

__all__ = [
    "SAFE_HREF",
    "TONES",
    "ActivityProvider",
    "Avatar",
    "Badge",
    "Event",
    "Extra",
    "Fieldset",
    "Filter",
    "Link",
    "Refusal",
    "Stat",
    "Tab",
    "Tone",
]
