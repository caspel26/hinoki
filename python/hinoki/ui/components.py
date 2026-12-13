"""Custom components: ``ui.Component`` and ``ui.Template``.

A component is a ``Schema``: keyword-only, frozen and validated when it is
built, with a ``template`` class attribute::

    class Progress(ui.Component):
        template = '<p class="progress">{{ label }} <b>{{ value }}%</b></p>'
        label: str
        value: int

    Progress(label="Quota", value=40)

The class is prepared (its ``Schema`` built) on first use, or for every
module-level component when the application starts, so that a decorator may
still follow the class statement. A class decorated with
``@dataclasses.dataclass(frozen=True)`` stays a plain frozen dataclass, built
positionally as before: the legacy path, with no ``Schema`` methods.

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
import functools
import inspect
import logging
import os
import sys
import threading
import types
import typing
from collections.abc import Iterator, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar, Literal, dataclass_transform
from uuid import UUID

from hinoki import core
from hinoki.errors import ErrorDetail, RegistrationError, ValidationError
from hinoki.schema import Schema
from hinoki.schema.decorators import _CONFIG_UNSET
from hinoki.schema.meta import SchemaMeta
from hinoki.schema.methodnames import refuse_private_names
from hinoki.ui.blocks import Block
from hinoki.ui.templates import Placed, Raw, TemplateError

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


class ComponentMeta(SchemaMeta):
    """The metaclass of components: a ``Schema`` without Rust field slots, so
    a dataclass decorator still works on it. It has no ``__call__``: a class
    is prepared by the ``__init__`` it first reaches (``route_init``)."""

    def __new__(
        mcs,
        name: str,
        bases: tuple[type, ...],
        namespace: dict[str, Any],
        **kwargs: Any,
    ) -> ComponentMeta:
        kwargs["slots"] = False
        return typing.cast(
            ComponentMeta, super().__new__(mcs, name, bases, namespace, **kwargs)
        )


@dataclasses.dataclass(frozen=True, slots=True)
class BlockShape:
    """What a block field of a ``Schema`` component takes: one block, a
    sequence of blocks (kept as a tuple), or either; and ``None`` when
    optional."""

    one: tuple[type[Block], ...]
    many: tuple[type[Block], ...]
    optional: bool

    @property
    def expected(self) -> str:
        forms = [f"a {kind.__name__}" for kind in self.one]
        forms.extend(f"a list of {kind.__name__}" for kind in self.many)
        if self.optional:
            forms.append("None")
        return "expected " + " or ".join(forms)

    def normalized(self, value: object) -> tuple[object, bool]:
        """``value`` as the field holds it, and whether it is accepted."""
        if (value is None and self.optional) or isinstance(value, self.one):
            return value, True
        if isinstance(value, self.many):
            return (value,), True
        if self.many and isinstance(value, list | tuple):
            accepted = any(
                all(isinstance(each, kind) for each in value) for kind in self.many
            )
            return tuple(value), accepted
        return value, False


def block_shape(annotation: object) -> BlockShape | None:
    """The shape of a block field, or ``None`` for any other annotation."""
    members = union_members(annotation) or (annotation,)
    kept = [member for member in members if member is not type(None)]
    if not kept or not all(slot_kind(member) for member in kept):
        return None
    one = []
    many = []
    for member in kept:
        if is_block_type(member):
            one.append(typing.cast(type[Block], member))
        else:
            many.append(typing.get_args(member)[0])
    return BlockShape(tuple(one), tuple(many), type(None) in members)


def checked_blocks(
    shapes: dict[str, BlockShape], values: dict[str, Any]
) -> dict[str, Any]:
    """``values`` with each block field normalized; a value that is not a
    block where one is expected is a ``ValidationError`` naming the field."""
    problems = []
    for name, shape in shapes.items():
        if name in values:
            value, accepted = shape.normalized(values[name])
            values[name] = value
            if not accepted:
                problems.append(ErrorDetail(name, "type", shape.expected))
    if problems:
        raise ValidationError(problems)
    return values


KIND_ATTR = "__hinoki_kind__"
PREPARES_ATTR = "__hinoki_prepares__"
_preparing = threading.RLock()  # one preparation per class and process


def preparing(init: Any) -> Any:
    """``init`` preparing an instance's class first when it is not prepared:
    the class then holds the ``__init__`` its preparation built."""

    @functools.wraps(init)
    def preparing_init(self: object, *args: Any, **kwargs: Any) -> None:
        cls = type(self)
        if cls.__dict__.get(KIND_ATTR, "") is None:
            prepare_class(cls)
            cls.__init__(self, *args, **kwargs)
        else:
            init(self, *args, **kwargs)

    setattr(preparing_init, PREPARES_ATTR, True)
    return preparing_init


def route_init(cls: type) -> None:
    """Make the ``__init__`` a new component class reaches prepare it first.

    A metaclass ``__call__`` would cost every construction a Python frame;
    the ``__init__`` reached before preparation is the ``Component`` one, a
    custom one of the class body, or that of an already prepared base, and
    only that one checks. A class body ``__init__`` is unwrapped again when
    the class is prepared."""
    if "__dataclass_params__" in cls.__dict__:
        return  # a slotted dataclass rebuilt by its decorator: never routed
    holder = next(klass for klass in cls.__mro__ if "__init__" in klass.__dict__)
    init = holder.__dict__["__init__"]
    if not getattr(init, PREPARES_ATTR, False):
        holder.__init__ = preparing(init)  # type: ignore[misc]


def unroute_init(klass: type) -> None:
    """Put back the class body ``__init__`` ``route_init`` wrapped."""
    init = klass.__dict__.get("__init__")
    if getattr(init, PREPARES_ATTR, False) and klass is not Component:
        klass.__init__ = init.__wrapped__  # type: ignore[misc, union-attr]


def block_init(init: Any) -> Any:
    """``init`` normalizing the block fields of the built class first."""

    @functools.wraps(init)
    def normalizing_init(self: object, *args: Any, **kwargs: Any) -> None:
        shapes = type(self).__dict__.get(BLOCKS_ATTR)
        if kwargs and shapes:
            kwargs = checked_blocks(shapes, kwargs)
        init(self, *args, **kwargs)

    return normalizing_init


def prepare_class(cls: type) -> str:
    """Build every component class of ``cls``'s bases and ``cls`` itself,
    bases first: a class decorated with ``@dataclasses.dataclass`` is a legacy
    dataclass component, any other one a ``Schema``. Returns its kind."""
    kind = cls.__dict__.get(KIND_ATTR)
    if kind is not None:
        return typing.cast(str, kind)
    with _preparing:
        try:
            for klass in reversed(cls.__mro__):
                if klass.__dict__.get(KIND_ATTR, "") is None:
                    prepare_one(klass)
        finally:
            settle_inits(cls)
    return typing.cast(str, cls.__dict__[KIND_ATTR])


def prepare_one(klass: type) -> None:
    unroute_init(klass)
    if "__dataclass_params__" in klass.__dict__:
        setattr(klass, KIND_ATTR, "legacy")
        return
    refuse_private_names(klass, inspect.get_annotations(klass))
    config = klass.__dict__.get(CONFIG_ATTR, _CONFIG_UNSET)
    typing.cast(type[Schema], klass)._build_schema(config)
    shapes = block_shapes(klass)
    setattr(klass, BLOCKS_ATTR, shapes)
    if shapes:
        klass.__init__ = block_init(klass.__init__)  # type: ignore[misc]
    setattr(klass, KIND_ATTR, "schema")


def settle_inits(cls: type) -> None:
    """Keep the own ``__init__`` of each component class of ``cls``'s bases
    routed to preparation exactly while that class, or a subclass reaching
    it, is not prepared: once every class is prepared none checks."""
    for klass in cls.__mro__:
        init = klass.__dict__.get("__init__")
        if init is None or klass is Component or KIND_ATTR not in klass.__dict__:
            continue
        routed = getattr(init, PREPARES_ATTR, False)
        waiting = klass.__dict__[KIND_ATTR] is None or any(
            sub.__dict__.get(KIND_ATTR, "") is None for sub in descendants(klass)
        )
        if waiting and not routed:
            klass.__init__ = preparing(init)  # type: ignore[misc]
        elif routed and not waiting:
            klass.__init__ = init.__wrapped__  # type: ignore[misc]


def descendants(cls: type) -> Iterator[type]:
    sub: type
    for sub in cls.__subclasses__():
        yield sub
        yield from descendants(sub)


CONFIG_ATTR = "__hinoki_component_config__"
BLOCKS_ATTR = "__hinoki_blocks__"


def block_shapes(cls: type) -> dict[str, BlockShape]:
    """The block fields of a built ``Schema`` component, by name."""
    hints = typing.get_type_hints(cls)
    found = {
        field.name: block_shape(hints[field.name]) for field in dataclasses.fields(cls)
    }
    return {name: shape for name, shape in found.items() if shape is not None}


def refuse_legacy(cls: type) -> None:
    if prepare_class(cls) == "legacy":
        raise TypeError(
            f"{cls.__name__} is a dataclass component (it is decorated); remove "
            "@dataclasses.dataclass to use it as a Schema"
        )


@dataclass_transform(kw_only_default=True, frozen_default=True)
class Component(Schema, Block, metaclass=ComponentMeta):
    """The base class of custom components: a ``Schema`` with a ``template``.

    A field is a value (``str``, ``int``, ``float``, ``Decimal``, ``bool``,
    ``date``, ``datetime``, ``UUID`` or an ``Enum``, optionally ``| None``)
    placed with ``{{ field }}``, or a slot (a ``ui.Block``, or a ``tuple`` or
    ``Sequence`` of them) placed with ``{{{ field }}}``. Every field has a
    placeholder and every placeholder names a field. A subclass without a
    ``template`` is an abstract base: it is never loaded and cannot render.
    """

    __hinoki_kind__: ClassVar[str | None] = "abstract"
    template: ClassVar[str | Template]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        # Schema's own build is deferred to the first use: a dataclass
        # decorator may still follow the class statement.
        config = kwargs.pop("config", _CONFIG_UNSET)
        super(Schema, cls).__init_subclass__(**kwargs)
        setattr(cls, CONFIG_ATTR, config)
        setattr(cls, KIND_ATTR, None)
        route_init(cls)

    @classmethod
    def __hinoki_prepare__(cls) -> None:
        prepare_class(cls)

    @classmethod
    def validate(cls, data: object) -> Any:
        refuse_legacy(cls)
        return super().validate(data)

    @classmethod
    def validate_json(cls, raw: bytes) -> Any:
        refuse_legacy(cls)
        return super().validate_json(raw)

    @classmethod
    def from_model(cls, row: object, **extra: Any) -> Any:
        refuse_legacy(cls)
        return super().from_model(row, **extra)

    def dump(self, *args: Any, **kwargs: Any) -> Any:
        refuse_legacy(type(self))
        return super().dump(*args, **kwargs)


Component.__init__ = preparing(Component.__init__)  # type: ignore[method-assign]


def fields(cls: type[Component]) -> tuple[dataclasses.Field[Any], ...]:
    """The fields of a component class, prepared first: ``dataclasses.fields``
    called before the class is first used sees no field yet."""
    prepare_class(cls)
    return dataclasses.fields(cls)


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
    template: core.UiTemplate | core.PageTemplate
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
    if origin is Sequence or origin is list:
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


def relative_template(cls: type, source: str) -> Template:
    """Resolve a file name against the module that assigned the template."""
    path = Path(source)
    if path.is_absolute():
        raise TemplateError("use ui.Template.file for an absolute template path")
    owner = next(base for base in cls.__mro__ if "template" in vars(base))
    try:
        module_file = inspect.getfile(owner)
    except TypeError as exc:
        raise TemplateError(
            f"cannot resolve the path {source!r} against {class_name(owner)}; "
            "use ui.Template.file with an absolute path"
        ) from exc
    return Template.file(Path(module_file).absolute().parent / path)


def template_of(cls: type) -> Template:
    found = getattr(cls, "template", None)
    if isinstance(found, str):
        if found.endswith(".html") and not any(mark in found for mark in "<>{}\r\n"):
            return relative_template(cls, found)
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


def compile_page(
    cls: type, template: Template, source: str, fields: tuple[FieldSpec, ...]
) -> core.PageTemplate:
    name = cls.__qualname__
    file = str(template.path) if template.path is not None else class_name(cls)
    blocks = [field.name for field in fields if field.slot]
    page = core.PageTemplate(
        [("class template", "component", [(name, file, source)])],
        blocks={name: blocks},
    )
    check_page_fields(dict(page.parameters(name)), fields)
    return page


def check_page_fields(params: dict[str, bool], fields: tuple[FieldSpec, ...]) -> None:
    declared = {field.name for field in fields}
    if unknown := sorted(params.keys() - declared):
        raise TemplateError(f"template reads undeclared fields: {', '.join(unknown)}")
    if unused := sorted(declared - params.keys()):
        raise TemplateError(f"template does not read fields: {', '.join(unused)}")


def schema_field_specs(cls: type[Component]) -> tuple[FieldSpec, ...]:
    """The placement of fields whose Python values were validated by Schema."""
    blocks = cls.__dict__[BLOCKS_ATTR]
    return tuple(
        FieldSpec(
            field.name,
            slot=field.name in blocks,
            optional=field.name in blocks and blocks[field.name].optional,
        )
        for field in dataclasses.fields(cls)
    )


def load(cls: type[Component]) -> Loaded:
    """Read and check ``cls``'s template; ``TemplateError`` names the class."""
    try:
        kind = prepare_class(cls)
        template = template_of(cls)
        source = template.read()
        compiled_template: core.PageTemplate | core.UiTemplate
        page_syntax = "{%" in source or "{#" in source
        if page_syntax or (kind == "schema" and "{{{" not in source):
            fields = schema_field_specs(cls) if kind == "schema" else field_specs(cls)
            compiled_template = compile_page(cls, template, source, fields)
        else:
            fields = field_specs(cls)
            compiled_template = compiled(template, source)
            check_placeholders(compiled_template.placeholders(), fields)
    except (TemplateError, RegistrationError) as exc:
        raise TemplateError(f"component {class_name(cls)}: {exc}") from None
    return Loaded(cls.__qualname__, compiled_template, fields)


def loaded(cls: type[Component]) -> Loaded:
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


def file_class_specs(
    names: set[str], overrides: set[str]
) -> dict[str, tuple[FieldSpec, ...]]:
    """Field placements of module-level component classes resolved by file name."""
    found: dict[str, tuple[FieldSpec, ...]] = {}
    if not names:
        return found
    for cls in subclasses(Component):
        name = cls.__name__
        if name not in names:
            continue
        if name not in overrides and getattr(cls, "template", None) is not None:
            continue
        if module_level(cls):
            kind = prepare_class(cls)
            found[cls.__name__] = (
                schema_field_specs(cls) if kind == "schema" else field_specs(cls)
            )
    return found


def check_app_sources(classes: list[type[Component]], directory: Path) -> None:
    folder = directory / "components"
    if not folder.is_dir():
        return
    by_name = {cls.__name__.casefold(): cls for cls in classes}
    for path in sorted(folder.glob("*.html")):
        cls = by_name.get(path.stem.casefold())
        if cls is None:
            continue
        if path.stem != cls.__name__:
            raise TemplateError(
                f"component {class_name(cls)} and {path} differ only in case"
            )
        if "template" in vars(cls):
            raise TemplateError(
                f"component {class_name(cls)} and {path} provide two template "
                "sources; remove the class template to use the app file"
            )


def load_components(app_templates: Path | None = None) -> list[type[Component]]:
    """Load and check every component reachable at module level; the first
    bad one raises ``TemplateError`` naming the class, the file and the
    position. Returns the components checked."""
    found = startup_components()
    if app_templates is not None:
        check_app_sources(found, app_templates)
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


def render_with(
    spec: Loaded, values: dict[str, object], timezone: datetime.tzinfo
) -> Raw:
    template = spec.template
    if isinstance(template, core.PageTemplate):
        html, replaced = template.render(spec.name, values, Placed, timezone)
    else:
        html, replaced = template.render(typing.cast(dict[str, str], values), Raw)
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
    "fields",
    "load_components",
    "loaded",
    "render_with",
    "slot_blocks",
]
