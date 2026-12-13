"""Read-only content blocks: ``Text``, ``Notice``, ``Table``, ``Details``,
``Stats`` and ``Section``. Every string a block holds is escaped when it is
rendered; a block never carries HTML."""

from __future__ import annotations

import dataclasses
import types
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:  # parts.Link is a Block: a runtime import would be circular
    from hinoki.ui.parts import Stat

NOTICE_KINDS = ("info", "ok", "error")

type Cell = Any


class Block:
    """The base class of every block a page or a section holds. A ``Schema``
    field typed with blocks holds Python objects only: it cannot be read from
    or written to JSON (``__hinoki_python_only__``)."""

    __slots__ = ()
    __hinoki_python_only__: ClassVar[bool] = True


Children = Sequence[Block]
"""The type of a component's ``children`` and other block lists:
``children: ui.Children = ()``. A ``Schema`` component keeps the blocks given
as a tuple."""


@dataclasses.dataclass(frozen=True, slots=True)
class Text(Block):
    """A paragraph."""

    text: str


@dataclasses.dataclass(frozen=True, slots=True)
class Notice(Block):
    """A message box; ``kind`` is ``"info"``, ``"ok"`` or ``"error"``."""

    text: str
    kind: str = "info"

    def __post_init__(self) -> None:
        if self.kind not in NOTICE_KINDS:
            raise ValueError(
                f"Notice kind must be one of {NOTICE_KINDS}, not {self.kind!r}"
            )


@dataclasses.dataclass(frozen=True, slots=True)
class Table(Block):
    """A plain read-only table. A cell is text, a number, a date, ``None``, a
    ``Badge``, ``Avatar`` or ``Link``; anything else is shown as escaped text.
    ``caption`` names the table for assistive technology (default: the title of
    its section or page)."""

    columns: Sequence[str]
    rows: Sequence[Sequence[Cell]]
    empty: str = "Nothing to show."
    caption: str = ""

    def __post_init__(self) -> None:
        rows = tuple(tuple(row) for row in self.rows)
        for row in rows:
            if len(row) != len(self.columns):
                raise ValueError(
                    f"a Table row has {len(row)} cells for {len(self.columns)} columns"
                )
        object.__setattr__(self, "columns", tuple(self.columns))
        object.__setattr__(self, "rows", rows)


@dataclasses.dataclass(frozen=True, slots=True)
class Details(Block):
    """A record's labelled values, one per line: ``Details({"Title": post.title})``.
    A value is any ``Table`` cell (text, number, date, ``None``, ``Badge``,
    ``Avatar``, ``Link``, ``ActionButton``); labels and values are escaped.
    Place it in a ``Section`` for a titled card."""

    fields: Mapping[str, Cell]
    empty: str = "Nothing to show."

    def __post_init__(self) -> None:
        fields = dict(self.fields)
        for label in fields:
            if not isinstance(label, str):
                raise TypeError(
                    f"a Details label must be text, not {type(label).__name__}"
                )
        object.__setattr__(self, "fields", types.MappingProxyType(fields))


class Stats(Block):
    """A row of stat cards."""

    __slots__ = ("stats",)

    def __init__(self, *stats: Stat) -> None:
        self.stats = stats


class Section(Block):
    """A titled card holding other blocks; sections do not nest."""

    __slots__ = ("blocks", "title")

    def __init__(self, title: str, *blocks: Block) -> None:
        for block in blocks:
            if isinstance(block, Section):
                raise TypeError("a Section cannot contain a Section")
        self.title = title
        self.blocks = blocks


__all__ = [
    "Block",
    "Cell",
    "Children",
    "Details",
    "Notice",
    "Section",
    "Stats",
    "Table",
    "Text",
]
