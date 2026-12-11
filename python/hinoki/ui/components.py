"""Custom components: ``ui.Component`` and ``ui.Template``.

A component is a dataclass whose ``template`` is written in the admin's
placeholder syntax, with no logic: ``{{ field }}`` is escaped and
``{{{ slot }}}`` holds blocks rendered by Hinoki::

    @dataclasses.dataclass(frozen=True)
    class Progress(ui.Component):
        template = '<p class="progress">{{ label }} <b>{{ value }}%</b></p>'
        label: str
        value: int

Nothing is read or checked at import. ``Hinoki.prepare()`` (when a worker
starts) and ``hinoki check`` load every component reachable as a module-level
class; any other component is loaded the first time it is rendered. Loading
reads a ``Template.file`` and compiles the template in Rust, which refuses
every placement that escaping cannot protect (``core.UiTemplate``).
"""

from __future__ import annotations

import dataclasses
import datetime
import enum
import logging
import os
import sys
import threading
import types
import typing
from collections.abc import Iterator, Sequence
from decimal import Decimal
from pathlib import Path
from typing import ClassVar, Literal
from uuid import UUID

from hinoki import core
from hinoki.ui.blocks import Block
from hinoki.ui.templates import Raw, TemplateError

MAX_TEMPLATE_BYTES = 64 * 1024
MAX_DEPTH = 16  # components nested in each other's slots
LOADED_ATTR = "__hinoki_component__"
SCALARS: tuple[type, ...] = (
    str,
    int,
    float,
    Decimal,
    bool,
    datetime.date,
    datetime.datetime,
    UUID,
)

log = logging.getLogger("hinoki.ui")
_loading = threading.Lock()  # one load per class and process


class Template:
    """A component's template: ``Template(source)`` inline (the same as a
    plain ``str``), or ``Template.file(path)`` read when the component is
    loaded, never at import. The path must be absolute, for example
    ``Path(__file__).parent / "card.html"``."""

    __slots__ = ("path", "source")

    def __init__(self, source: str) -> None:
        if not isinstance(source, str):
            raise TypeError(
                f"a ui.Template takes the source text, not {type(source).__name__}"
            )
        self.source: str | None = source
        self.path: Path | None = None

    @classmethod
    def file(cls, path: str | os.PathLike[str]) -> Template:
        """A template read from ``path`` when the component is loaded."""
        found = Path(path)
        if not found.is_absolute():
            raise ValueError(
                f"ui.Template.file needs an absolute path such as "
                f"Path(__file__).parent / 'card.html', not {os.fspath(path)!r}"
            )
        template = cls.__new__(cls)
        template.source = None
        template.path = found
        return template

    def __repr__(self) -> str:
        if self.path is not None:
            return f"ui.Template.file({str(self.path)!r})"
        return "ui.Template(...)"

    def read(self) -> str:
        """The source text; a file is read now (at most 64 KiB of UTF-8)."""
        if self.source is not None:
            return self.source
        assert self.path is not None  # noqa: S101 - set by file()
        try:
            data = self.path.read_bytes()
        except OSError as exc:
            raise TemplateError(
                f"{self.path}: cannot read it ({exc.strerror})"
            ) from None
        if len(data) > MAX_TEMPLATE_BYTES:
            raise TemplateError(
                f"{self.path}: a template is at most {MAX_TEMPLATE_BYTES} bytes"
            )
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise TemplateError(f"{self.path}: not valid UTF-8") from None


class Component(Block):
    """The base class of custom components: a dataclass with a ``template``.

    A field is a value (``str``, ``int``, ``float``, ``Decimal``, ``bool``,
    ``date``, ``datetime``, ``UUID`` or an ``Enum``, optionally ``| None``)
    placed with ``{{ field }}``, or a slot (a ``ui.Block``, or a ``tuple`` or
    ``Sequence`` of them) placed with ``{{{ field }}}``. Every field has a
    placeholder and every placeholder names a field. A subclass without a
    ``template`` is an abstract base: it is never loaded and cannot render.
    """

    __slots__ = ()
    template: ClassVar[str | Template]


@dataclasses.dataclass(frozen=True, slots=True)
class FieldSpec:
    """How one field is rendered: a value of ``types``, or a slot."""

    name: str
    slot: bool
    types: tuple[type, ...] = ()
    optional: bool = False


@dataclasses.dataclass(frozen=True, slots=True)
class Loaded:
    """A component class, compiled once: its template and fields."""

    name: str
    template: core.UiTemplate
    fields: tuple[FieldSpec, ...]


def class_name(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


# -- field types ----------------------------------------------------------------


def union_members(annotation: object) -> tuple[object, ...] | None:
    """The members of ``A | B`` or ``Optional[A]``, else ``None``."""
    origin = typing.get_origin(annotation)
    if origin is types.UnionType or origin is typing.Union:
        return typing.get_args(annotation)
    return None


def is_block_type(annotation: object) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, Block)


def slot_kind(annotation: object) -> bool:
    """Whether ``annotation`` is a block, or a tuple or sequence of blocks."""
    if is_block_type(annotation):
        return True
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is tuple:
        return len(args) == 2 and args[1] is Ellipsis and is_block_type(args[0])  # noqa: PLR2004
    if origin is Sequence:
        return len(args) == 1 and is_block_type(args[0])
    return False


def scalar_kind(annotation: object) -> bool:
    if not isinstance(annotation, type):
        return False
    return annotation in SCALARS or issubclass(annotation, enum.Enum)


def field_spec(name: str, annotation: object) -> FieldSpec:
    """The rendering of one field, or ``TemplateError`` for a type with logic."""
    members = union_members(annotation) or (annotation,)
    optional = type(None) in members
    kept = tuple(member for member in members if member is not type(None))
    if kept and all(slot_kind(member) for member in kept):
        return FieldSpec(name, slot=True, optional=optional)
    if kept and all(scalar_kind(member) for member in kept):
        found = tuple(typing.cast(type, member) for member in kept)
        return FieldSpec(name, slot=False, types=found, optional=optional)
    raise TemplateError(
        f"field {name!r} has the type {annotation!r}; a component field is text, "
        "a number, a date, a UUID, an Enum (optionally | None), or ui.Block or a "
        "tuple of them for a slot: templates have no logic, pass text or blocks"
    )


def field_specs(cls: type) -> tuple[FieldSpec, ...]:
    if not dataclasses.is_dataclass(cls):
        raise TemplateError(
            "it is not a dataclass: decorate it with "
            "@dataclasses.dataclass(frozen=True)"
        )
    try:
        hints = typing.get_type_hints(cls)
    except (NameError, TypeError) as exc:
        raise TemplateError(f"its field types cannot be resolved: {exc}") from None
    fields = dataclasses.fields(cls)
    if any(field.name == "template" for field in fields):
        raise TemplateError(
            "template is a field; assign it without an annotation, as a class attribute"
        )
    return tuple(field_spec(field.name, hints[field.name]) for field in fields)


# -- loading --------------------------------------------------------------------


def template_of(cls: type) -> Template:
    found = getattr(cls, "template", None)
    if isinstance(found, str):
        return Template(found)
    if isinstance(found, Template):
        return found
    if found is None:
        raise TemplateError(
            "it has no template: it is an abstract base and cannot be rendered"
        )
    raise TemplateError(
        f"template must be a str or a ui.Template, not {type(found).__name__}"
    )


def compiled(template: Template, source: str) -> core.UiTemplate:
    try:
        return core.UiTemplate(source)
    except ValueError as exc:
        reason, line, column, name = exc.args
        where = (
            f"{template.path}:{line}:{column}"
            if template.path is not None
            else f"template line {line}, column {column}"
        )
        named = f" ({name})" if name else ""
        raise TemplateError(f"{where}: {reason}{named}") from None


def check_placeholders(
    found: list[tuple[str, Literal["text", "url", "slot"]]],
    fields: tuple[FieldSpec, ...],
) -> None:
    """Every placeholder names a field of the right kind; every field is used."""
    by_name = {field.name: field for field in fields}
    for name, kind in found:
        field = by_name.get(name)
        if field is None:
            marks = "{{{ %s }}}" if kind == "slot" else "{{ %s }}"
            raise TemplateError(f"{marks % name} names no field")
        if field.slot and kind != "slot":
            raise TemplateError(
                f"{{{{ {name} }}}} holds blocks: place a slot with {{{{{{ {name} }}}}}}"
            )
        if kind == "slot" and not field.slot:
            raise TemplateError(
                f"{{{{{{ {name} }}}}}} is a slot, but {name} is not a ui.Block: "
                f"write {{{{ {name} }}}} so its value is escaped"
            )
    used = {name for name, _ in found}
    for field in fields:
        if field.name not in used:
            raise TemplateError(f"field {field.name!r} has no placeholder")


def load(cls: type) -> Loaded:
    """Read and check ``cls``'s template; ``TemplateError`` names the class."""
    try:
        template = template_of(cls)
        fields = field_specs(cls)
        ui_template = compiled(template, template.read())
        check_placeholders(ui_template.placeholders(), fields)
    except TemplateError as exc:
        raise TemplateError(f"component {class_name(cls)}: {exc}") from None
    return Loaded(cls.__qualname__, ui_template, fields)


def loaded(cls: type) -> Loaded:
    """``cls`` compiled, loading it on first use: once per class and process."""
    found = cls.__dict__.get(LOADED_ATTR)
    if found is not None:
        return typing.cast(Loaded, found)
    with _loading:
        found = cls.__dict__.get(LOADED_ATTR)
        if found is None:
            found = load(cls)
            setattr(cls, LOADED_ATTR, found)
    return typing.cast(Loaded, found)


def subclasses(root: type) -> Iterator[type]:
    """Every subclass of ``root`` still alive, each once."""
    seen: set[type] = set()
    pending: list[type] = list(root.__subclasses__())
    while pending:
        cls = pending.pop()
        if cls not in seen:
            seen.add(cls)
            yield cls
            pending.extend(cls.__subclasses__())


def module_level(cls: type) -> bool:
    """Whether ``cls`` is what its module's name for it holds now: not a
    class made in a function, replaced by a decorator or by a reload."""
    found: object = sys.modules.get(cls.__module__)
    if found is None or "<locals>" in cls.__qualname__:
        return False
    for part in cls.__qualname__.split("."):
        found = getattr(found, part, None)
    return found is cls


def startup_components() -> list[type[Component]]:
    """The components checked at startup: module-level classes with a
    template, in a stable order."""
    found = [
        cls
        for cls in subclasses(Component)
        if getattr(cls, "template", None) is not None and module_level(cls)
    ]
    return sorted(found, key=class_name)


def load_components() -> list[type[Component]]:
    """Load and check every component reachable at module level; the first
    bad one raises ``TemplateError`` naming the class, the file and the
    position. Returns the components checked."""
    found = startup_components()
    for cls in found:
        loaded(cls)
    return found


# -- values ---------------------------------------------------------------------


def accepts(types_: tuple[type, ...], value: object) -> bool:
    if isinstance(value, bool):
        return bool in types_
    if isinstance(value, int) and float in types_:
        return True
    return isinstance(value, types_)


def value_text(value: object, timezone: datetime.tzinfo) -> str:
    """The text of an accepted value, before escaping."""
    text: str
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, enum.Enum):
        text = str(value.value)
    elif isinstance(value, datetime.datetime):
        moment = value.replace(tzinfo=datetime.UTC) if value.tzinfo is None else value
        text = moment.astimezone(timezone).strftime("%Y-%m-%d %H:%M")
    elif isinstance(value, datetime.date):
        text = value.isoformat()
    else:
        text = str.__str__(value) if isinstance(value, str) else str(value)
    return text


def field_text(
    spec: Loaded, field: FieldSpec, value: object, timezone: datetime.tzinfo
) -> str:
    """A value field's text; a value of another type is a ``TemplateError``
    naming the field, never the value."""
    if value is None and field.optional:
        return ""
    if not accepts(field.types, value):
        expected = " | ".join(kind.__name__ for kind in field.types)
        raise TemplateError(
            f"{spec.name}.{field.name} must be {expected}, not {type(value).__name__}"
        )
    return value_text(value, timezone)


def slot_blocks(spec: Loaded, field: FieldSpec, value: object) -> Sequence[Block]:
    """The blocks a slot holds: one block, a tuple or list of them, or none."""
    if value is None and field.optional:
        return ()
    if isinstance(value, Block):
        return (value,)
    if isinstance(value, tuple | list) and all(isinstance(v, Block) for v in value):
        return tuple(value)
    raise TemplateError(
        f"{spec.name}.{field.name} must hold ui blocks, not {type(value).__name__}"
    )


def render_with(spec: Loaded, values: dict[str, str]) -> Raw:
    html, replaced = spec.template.render(values, Raw)
    for name in replaced:
        log.warning(
            "%s.%s: an unsafe URL was replaced by about:invalid", spec.name, name
        )
    return Raw(html)


__all__ = [
    "MAX_DEPTH",
    "Component",
    "FieldSpec",
    "Loaded",
    "Template",
    "field_text",
    "load_components",
    "loaded",
    "render_with",
    "slot_blocks",
]
