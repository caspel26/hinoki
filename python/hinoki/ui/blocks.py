"""Read-only content blocks: ``Text``, ``Notice``, ``Table``, ``Details``,
``Stats`` and ``Section``. Every string a block holds is escaped when it is
rendered; a block never carries HTML."""

from __future__ import annotations

import dataclasses
import re
import types
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, ClassVar, Literal

if TYPE_CHECKING:  # parts.Link is a Block: a runtime import would be circular
    from hinoki.ui.parts import Stat

NOTICE_KINDS = ("info", "ok", "error")
CSS_CLASS = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*(?:\s+[A-Za-z_][A-Za-z0-9_-]*)*")
SAFE_ATTR = re.compile(r"(?:id|role|title|lang|dir|tabindex|(?:data|aria)-[a-z0-9-]+)")
EMPTY_ATTRS: Mapping[str, str] = types.MappingProxyType({})

type Cell = Any


def validate_css_class(value: str) -> str:
    """Validate a whitespace-separated CSS class list; empty is allowed."""
    if not isinstance(value, str):
        raise TypeError(f"css_class must be a str, not {type(value).__name__}")
    stripped = " ".join(value.split())
    if stripped and not CSS_CLASS.fullmatch(stripped):
        raise ValueError(
            f"css_class: {value!r} is not a valid CSS class list "
            "(letters, digits, '-' and '_' separated by spaces)"
        )
    return stripped


def validate_attrs(attrs: Mapping[str, str] | None) -> Mapping[str, str]:
    """Validate safe HTML attributes (id, role, title, lang, dir, tabindex,
    data-*, aria-*); event handlers, style and URL attributes are refused."""
    if not attrs:
        return EMPTY_ATTRS
    if not isinstance(attrs, Mapping):
        raise TypeError(f"attrs must be a mapping, not {type(attrs).__name__}")
    clean: dict[str, str] = {}
    for key, val in attrs.items():
        if not isinstance(key, str) or not SAFE_ATTR.fullmatch(key):
            raise ValueError(
                f"attrs: {key!r} is not an allowed HTML attribute "
                "(allowed: id, role, title, lang, dir, tabindex, data-*, aria-*)"
            )
        if not isinstance(val, str):
            raise TypeError(f"attrs[{key!r}] must be a str, not {type(val).__name__}")
        clean[key] = val
    return types.MappingProxyType(clean)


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
    css_class: str = dataclasses.field(default="", kw_only=True)
    attrs: Mapping[str, str] = dataclasses.field(default=EMPTY_ATTRS, kw_only=True)

    def __post_init__(self) -> None:
        object.__setattr__(self, "css_class", validate_css_class(self.css_class))
        object.__setattr__(self, "attrs", validate_attrs(self.attrs))


@dataclasses.dataclass(frozen=True, slots=True)
class Notice(Block):
    """A message box; ``kind`` is ``"info"``, ``"ok"`` or ``"error"``."""

    text: str
    kind: str = "info"
    css_class: str = dataclasses.field(default="", kw_only=True)
    attrs: Mapping[str, str] = dataclasses.field(default=EMPTY_ATTRS, kw_only=True)

    def __post_init__(self) -> None:
        if self.kind not in NOTICE_KINDS:
            raise ValueError(
                f"Notice kind must be one of {NOTICE_KINDS}, not {self.kind!r}"
            )
        object.__setattr__(self, "css_class", validate_css_class(self.css_class))
        object.__setattr__(self, "attrs", validate_attrs(self.attrs))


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
    css_class: str = dataclasses.field(default="", kw_only=True)
    attrs: Mapping[str, str] = dataclasses.field(default=EMPTY_ATTRS, kw_only=True)

    def __post_init__(self) -> None:
        rows = tuple(tuple(row) for row in self.rows)
        for row in rows:
            if len(row) != len(self.columns):
                raise ValueError(
                    f"a Table row has {len(row)} cells for {len(self.columns)} columns"
                )
        object.__setattr__(self, "columns", tuple(self.columns))
        object.__setattr__(self, "rows", rows)
        object.__setattr__(self, "css_class", validate_css_class(self.css_class))
        object.__setattr__(self, "attrs", validate_attrs(self.attrs))


@dataclasses.dataclass(frozen=True, slots=True)
class Details(Block):
    """A record's labelled values, one per line: ``Details({"Title": post.title})``.
    A value is any ``Table`` cell (text, number, date, ``None``, ``Badge``,
    ``Avatar``, ``Link``, ``ActionButton``); labels and values are escaped.
    Place it in a ``Section`` for a titled card."""

    fields: Mapping[str, Cell]
    empty: str = "Nothing to show."
    css_class: str = dataclasses.field(default="", kw_only=True)
    attrs: Mapping[str, str] = dataclasses.field(default=EMPTY_ATTRS, kw_only=True)

    def __post_init__(self) -> None:
        fields = dict(self.fields)
        for label in fields:
            if not isinstance(label, str):
                raise TypeError(
                    f"a Details label must be text, not {type(label).__name__}"
                )
        object.__setattr__(self, "fields", types.MappingProxyType(fields))
        object.__setattr__(self, "css_class", validate_css_class(self.css_class))
        object.__setattr__(self, "attrs", validate_attrs(self.attrs))


class Stats(Block):
    """A row of stat cards."""

    __slots__ = ("attrs", "css_class", "stats")

    def __init__(
        self,
        *stats: Stat,
        css_class: str = "",
        attrs: Mapping[str, str] | None = None,
    ) -> None:
        self.stats = stats
        self.css_class = validate_css_class(css_class)
        self.attrs = validate_attrs(attrs)


class Section(Block):
    """A titled card holding other blocks; sections do not nest. ``None`` and
    ``False`` arguments are skipped for compact conditional blocks."""

    __slots__ = ("attrs", "blocks", "css_class", "title")

    def __init__(
        self,
        title: str,
        *blocks: Block | Literal[False] | None,
        css_class: str = "",
        attrs: Mapping[str, str] | None = None,
    ) -> None:
        kept: list[Block] = []
        for block in blocks:
            if block is None or block is False:
                continue
            if isinstance(block, Section):
                raise TypeError("a Section cannot contain a Section")
            kept.append(block)
        self.title = title
        self.blocks = tuple(kept)
        self.css_class = validate_css_class(css_class)
        self.attrs = validate_attrs(attrs)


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
