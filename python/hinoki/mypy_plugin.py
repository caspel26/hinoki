"""A mypy plugin that checks the field names and value types that ``Model``
methods take as keyword arguments.

Enable it in the project's mypy configuration::

    [tool.mypy]
    plugins = ["hinoki.mypy_plugin"]

``Post.acreate(titel="x")`` and ``Post.aupdate(views="many")`` then fail type
checking instead of failing at run time: a write method takes the model's
columns (and ``returning``), each with the column's type. ``filter``, ``aget``
and the like check the value of a plain ``field=value`` condition against the
column's type, or ``None`` (the condition is then ``IS NULL``); lookups
(``title__contains``) and relation names are left alone, because a reverse
relation is not known statically. Findings use mypy's ``call-arg`` (unknown
field) and ``arg-type`` (wrong value type) error codes.
"""

from __future__ import annotations

from collections.abc import Callable

from mypy import errorcodes
from mypy.nodes import Expression, TypeInfo, Var
from mypy.plugin import MethodContext, Plugin
from mypy.subtypes import is_subtype
from mypy.types import (
    CallableType,
    Instance,
    NoneType,
    ProperType,
    Type,
    TypeType,
    TypeVarType,
    UnionType,
    get_proper_type,
)

try:
    from mypy.subtypes import has_any_type  # type: ignore[attr-defined,unused-ignore]
except ImportError:  # before mypy 2.5
    from mypy.checkexpr import has_any_type  # type: ignore[attr-defined,unused-ignore]

MODEL = "hinoki.orm.model.Model"
EXPRESSIONS = "hinoki.orm.expressions"
OPTIONS = frozenset({"returning"})
# Methods whose keywords are column values, and those whose keywords are filters.
WRITES: tuple[str, ...] = (
    *("acreate", "create", "aupdate", "update", "assign", "aupdate_from"),
    *("update_from", "from_schema", "aupdate_within"),
)
FILTERS: tuple[str, ...] = (
    *("filter", "exclude", "aget", "aget_or_none", "aget_as", "aget_or_none_as"),
    *("adelete", "get", "get_or_none", "get_as", "get_or_none_as", "delete"),
)
CHECKED = dict.fromkeys(WRITES, "write") | dict.fromkeys(FILTERS, "filter")


def model_of(receiver: Type) -> Instance | None:
    """The model class a method is called on (``Post.acreate`` or ``post.assign``).
    Unparameterized ``type[Model]`` has no concrete columns and is skipped."""
    found: ProperType = get_proper_type(receiver)
    if isinstance(found, TypeType):
        found = get_proper_type(found.item)
    elif isinstance(found, CallableType) and found.is_type_obj():
        found = get_proper_type(found.ret_type)
    if isinstance(found, TypeVarType):
        found = get_proper_type(found.upper_bound)
    if (
        isinstance(found, Instance)
        and found.type.fullname != MODEL
        and found.type.has_base(MODEL)
    ):
        return found
    return None


def columns_of(model: Instance) -> dict[str, Type | None]:
    """The annotated, non-``ClassVar`` attributes a model declares, by name."""
    columns: dict[str, Type | None] = {}
    for info in reversed(model.type.mro):
        if info.fullname == MODEL or not info.has_base(MODEL):
            continue
        for name, symbol in info.names.items():
            node = symbol.node
            if (
                isinstance(node, Var)
                and not node.is_classvar
                and not node.is_property
                and not name.startswith("_")
            ):
                columns[name] = node.type
    return columns


class HinokiPlugin(Plugin):
    def get_method_hook(self, fullname: str) -> Callable[[MethodContext], Type] | None:
        owner, _, method = fullname.rpartition(".")
        kind = CHECKED.get(method)
        if kind is None:
            return None
        symbol = self.lookup_fully_qualified(owner)
        info = symbol.node if symbol is not None else None
        if not isinstance(info, TypeInfo) or not info.has_base(MODEL):
            return None
        return check_write if kind == "write" else check_filter


def keywords(ctx: MethodContext) -> list[tuple[str, Type, Expression]]:
    """``(name, type, node)`` of every explicit keyword argument of the call."""
    found = []
    for names, types, nodes in zip(ctx.arg_names, ctx.arg_types, ctx.args, strict=True):
        for name, arg_type, node in zip(names, types, nodes, strict=True):
            if name is not None:
                found.append((name, arg_type, node))
    return found


def check_write(ctx: MethodContext) -> Type:
    model = model_of(ctx.type)
    if model is None:
        return ctx.default_return_type
    columns = columns_of(model)
    for name, arg_type, node in keywords(ctx):
        if name in OPTIONS:
            continue
        if name not in columns:
            ctx.api.fail(
                f'Unexpected field "{name}" for "{model.type.name}"',
                node,
                code=errorcodes.CALL_ARG,
            )
            continue
        expected = columns[name]
        if expected is not None and mismatched(arg_type, expected):
            report_type(ctx, name, arg_type, expected, node)
    return ctx.default_return_type


def mismatched(got: Type, expected: Type) -> bool:
    """Whether ``got`` can be rejected for a column of type ``expected``. An
    ``Any`` or ``object`` value and a query expression (``F("n") + 1``) are
    accepted: they are only known at run time."""
    if has_any_type(got):
        return False
    proper = get_proper_type(got)
    if isinstance(proper, Instance) and (
        proper.type.fullname == "builtins.object"
        or proper.type.module_name == EXPRESSIONS
    ):
        return False
    return not is_subtype(got, expected)


def check_filter(ctx: MethodContext) -> Type:
    """A ``field=value`` condition takes the column's type or ``None``, which
    compiles to ``IS NULL`` on any column, so an optional value is accepted."""
    model = model_of(ctx.type)
    if model is None:
        return ctx.default_return_type
    columns = columns_of(model)
    for name, arg_type, node in keywords(ctx):
        column = columns.get(name)
        if column is None:
            continue
        expected = UnionType.make_union([column, NoneType()])
        if mismatched(arg_type, expected):
            report_type(ctx, name, arg_type, expected, node)
    return ctx.default_return_type


def report_type(
    ctx: MethodContext, name: str, got: Type, expected: Type, node: Expression
) -> None:
    ctx.api.fail(
        f'Argument "{name}" has incompatible type "{got}"; expected "{expected}"',
        node,
        code=errorcodes.ARG_TYPE,
    )


def plugin(_version: str) -> type[Plugin]:
    return HinokiPlugin
