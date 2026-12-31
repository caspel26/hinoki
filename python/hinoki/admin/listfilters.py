"""Declared list filters: ``ModelAdmin.filters``.

A client sends ``f.<field>.<operator>=<value>``. Every field, operator and value
is checked against what the admin declared and the column's type, and the
conditions are added to the caller's own scope (``queryset``), so a filter can
only narrow what the caller may already list. A column of a related model is
matched through the admin registered for that model (its scope, ``can`` and
``exclude``), as a related-column search is, and never by a join that would let
a filter reveal rows that admin hides.
"""

from __future__ import annotations

import dataclasses
import typing
from typing import TYPE_CHECKING, Any

from hinoki.admin.forms import (
    UTC_ZONE,
    FieldProblem,
    FormField,
    convert_text,
    kind_of,
    label_of,
    unwrap,
)
from hinoki.admin.modeladmin import ModelAdmin, relation_column
from hinoki.admin.parts import Filter
from hinoki.admin.relatedcolumns import RELATED_MATCHES, related_admin
from hinoki.admin.site import (
    FILTER_PARAM,
    MAX_FILTER_NAME,
    MAX_FILTER_VALUE,
    MAX_FILTERS,
    ListState,
)
from hinoki.admin.templates import Raw, escape
from hinoki.auth import Caller
from hinoki.errors import RegistrationError
from hinoki.orm import Model, QuerySet, current_database
from hinoki.orm.queryset import TEXT_DECIMAL_OPERATORS
from hinoki.orm.relations import Relation
from hinoki.settings import is_secret_hint

if TYPE_CHECKING:
    from hinoki.admin.site import Site

MAX_IN_VALUES = 20
ORDERED = frozenset({"number", "decimal", "date", "time", "datetime"})
ALLOWED_OPS: dict[str, tuple[str, ...]] = {
    "text": ("eq", "ne", "contains", "in", "isnull"),
    "number": ("eq", "ne", "gt", "gte", "lt", "lte", "in", "isnull"),
    "checkbox": ("eq", "isnull"),
    "uuid": ("eq", "ne", "in", "isnull"),
    "enum": ("eq", "ne", "in", "isnull"),
}
DEFAULT_OPS: dict[str, tuple[str, ...]] = {
    "text": ("eq", "contains"),
    "number": ("eq", "gte", "lte"),
    "checkbox": ("eq",),
    "uuid": ("eq",),
    "enum": ("eq",),
}
OP_WORDS = {
    "eq": "is",
    "ne": "is not",
    "contains": "contains",
    "gt": "above",
    "gte": "from",
    "lt": "below",
    "lte": "up to",
    "in": "is one of",
    "isnull": "is empty",
}
TRUE = frozenset({"1", "true", "yes", "on"})
FALSE = frozenset({"0", "false", "no", "off"})


class FilterError(Exception):
    """A list request whose filters are refused, with the HTTP status to answer."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclasses.dataclass(frozen=True, slots=True)
class FilterSpec:
    """One declared filter, resolved against the model: ``column`` is a column of
    ``model``, or of ``relation``'s model when ``relation`` is set."""

    name: str
    label: str
    ops: tuple[str, ...]
    kind: str
    python_type: Any
    nullable: bool
    column: str
    relation: Relation | None = None


def column_type(model: type[Model], column: str) -> tuple[str, Any, bool]:
    """``(kind, type, nullable)`` of a column, as the admin forms read it."""
    python_type, nullable = unwrap(typing.get_type_hints(model)[column])
    kind = kind_of(python_type, None)
    return ("text" if kind == "textarea" else kind), python_type, nullable


def locate(
    entry: ModelAdmin[Any], name: str
) -> tuple[type[Model], str, Relation | None]:
    """The model, column and relation that ``name`` stands for, or ``ValueError``."""
    found = relation_column(entry.model, name)
    model, column = (entry.model, name) if found is None else (found[0].model, found[1])
    relation = None if found is None else found[0]
    if relation is not None and relation.column in entry.exclude:
        raise ValueError("follows an excluded key")
    if column not in model.__columns__:
        raise ValueError("is not a column or a relation column")
    if relation is None and column in entry.exclude:
        raise ValueError("is excluded")
    if column in model.__encrypted_columns__:
        raise ValueError("is an encrypted column")
    if column in secret(model):
        raise ValueError("is a secret column")
    return model, column, relation


def operators(item: Filter, kind: str, nullable: bool) -> tuple[str, ...]:
    """The operators ``item`` offers on a column of ``kind``, or ``ValueError``."""
    if kind not in ALLOWED_OPS and kind not in ORDERED:
        raise ValueError(f"has a {kind} type, which cannot be filtered")
    group = "number" if kind in ORDERED else kind
    ops = item.ops or DEFAULT_OPS[group]
    if isinstance(ops, str) or not ops or len(set(ops)) != len(ops):
        raise ValueError("needs a tuple of distinct operators")
    unknown = [op for op in ops if op not in ALLOWED_OPS[group]]
    if unknown or ("isnull" in ops and not nullable):
        raise ValueError(f"cannot use the operators {unknown or ['isnull']}")
    return tuple(ops)


def spec_for(entry: ModelAdmin[Any], item: Filter) -> FilterSpec:
    """The resolved ``item``, or ``ValueError`` saying why it cannot be one."""
    model, column, relation = locate(entry, item.field)
    kind, python_type, nullable = column_type(model, column)
    ops = operators(item, kind, nullable)
    label = item.label or label_of(item.field.replace("__", " "))
    return FilterSpec(
        item.field, label, ops, kind, python_type, nullable, column, relation
    )


def secret(model: type[Model]) -> frozenset[str]:
    hints = typing.get_type_hints(model)
    return frozenset(c for c in model.__columns__ if is_secret_hint(hints[c]))


def resolve_filters(entry: ModelAdmin[Any], slug: str) -> tuple[FilterSpec, ...]:
    """``entry.filters`` resolved, or ``RegistrationError`` for one that cannot
    be used."""
    specs: dict[str, FilterSpec] = {}
    for declared in entry.filters:
        item = Filter(declared) if isinstance(declared, str) else declared
        try:
            if not isinstance(item, Filter):
                raise ValueError("is not a Filter or a column name")
            if item.field in specs:
                raise ValueError("is declared twice")
            specs[item.field] = spec_for(entry, item)
        except ValueError as error:
            name = item.field if isinstance(item, Filter) else item
            raise RegistrationError(
                f"admin {slug!r}: filters: {name!r} {error}"
            ) from None
    return tuple(specs.values())


def check_targets(
    entry: ModelAdmin[Any], slug: str, models: typing.Mapping[str, ModelAdmin[Any]]
) -> None:
    """Every relation filter names a model that is registered, and a column that
    its admin does not ``exclude``; no relation filter or sort reaches a column
    that the admin of its model lists in ``masked``."""
    for spec in entry.filter_specs:
        if spec.relation is None:
            continue
        target = next(
            (each for each in models.values() if each.model is spec.relation.model),
            None,
        )
        if target is None or spec.column in target.exclude:
            raise RegistrationError(
                f"admin {slug!r}: filters: {spec.name!r} needs a registered "
                f"{spec.relation.model.__name__} admin that shows {spec.column!r}"
            )
        refuse_masked(slug, "filters", spec.name, spec.column, target)
    check_masked_paths(slug, "sort_fields", entry, entry.sort_fields.values(), models)
    check_masked_paths(slug, "search", entry, entry.search, models)


def check_masked_paths(
    slug: str,
    option: str,
    entry: ModelAdmin[Any],
    paths: typing.Iterable[str],
    models: typing.Mapping[str, ModelAdmin[Any]],
) -> None:
    for path in paths:
        found = relation_column(entry.model, path)
        if found is None:
            continue
        for target in models.values():
            if target.model is found[0].model:
                refuse_masked(slug, option, path, found[1], target)


def refuse_masked(
    slug: str, option: str, path: str, column: str, target: ModelAdmin[Any]
) -> None:
    if column in target.masked:
        raise RegistrationError(
            f"admin {slug!r}: {option}: {path!r} reaches {column!r}, which the "
            f"{target.model.__name__} admin lists in masked"
        )


def refuse(message: str, status: int = 400) -> typing.NoReturn:
    raise FilterError(status, message)


def parse_boolean(raw: str) -> bool:
    lowered = raw.lower()
    if lowered in TRUE:
        return True
    if lowered in FALSE:
        return False
    raise FieldProblem("use true or false")


def parse_value(spec: FilterSpec, op: str, raw: str) -> Any:
    """The typed value of ``raw`` for ``op`` on ``spec``; ``FieldProblem`` when it
    does not fit the column."""
    if "\x00" in raw:
        raise FieldProblem("remove the NUL character")
    if op == "isnull":
        return parse_boolean(raw)
    if op == "in":
        parts = [part.strip() for part in raw.split(",")]
        if len(parts) > MAX_IN_VALUES:
            raise FieldProblem(f"at most {MAX_IN_VALUES} values")
        return [parse_value(spec, "eq", part) for part in parts]
    if spec.kind == "checkbox":
        return parse_boolean(raw)
    field = FormField(
        spec.column, spec.label, spec.kind, False, False, False, None, spec.python_type
    )
    return convert_text(field, raw, UTC_ZONE)


Parsed = tuple[FilterSpec, str, Any]


def available_filters(entry: ModelAdmin[Any]) -> tuple[FilterSpec, ...]:
    """Offer and accept only comparisons supported by the active database."""
    if not entry.filter_specs or current_database().dialect != "sqlite":
        return entry.filter_specs
    return tuple(
        dataclasses.replace(
            spec, ops=tuple(op for op in spec.ops if op in TEXT_DECIMAL_OPERATORS)
        )
        if spec.kind == "decimal"
        else spec
        for spec in entry.filter_specs
    )


def parse_filters(
    entry: ModelAdmin[Any], pairs: tuple[tuple[str, str], ...]
) -> list[Parsed]:
    """The typed conditions of ``pairs`` (``("field.op", value)``), or a
    ``FilterError`` for too many, an undeclared field or operator, a repeated
    condition or a value that does not fit."""
    if len(pairs) > MAX_FILTERS:
        refuse(f"At most {MAX_FILTERS} filters per request.")
    declared = {spec.name: spec for spec in available_filters(entry)}
    parsed: list[Parsed] = []
    seen: set[str] = set()
    for key, raw in pairs:
        name, _, op = key.rpartition(".")
        spec = declared.get(name)
        if len(key) > MAX_FILTER_NAME or spec is None:
            refuse("Unknown filter field.")
        if op not in spec.ops:
            refuse("Unknown filter operator.")
        if key in seen:
            refuse("A filter can be used once.")
        seen.add(key)
        if len(raw) > MAX_FILTER_VALUE:
            refuse(f"A filter value has at most {MAX_FILTER_VALUE} characters.")
        try:
            parsed.append((spec, op, parse_value(spec, op, raw)))
        except FieldProblem as problem:
            refuse(f"Filter {spec.label.lower()} {OP_WORDS[op]}: {problem}.")
    return parsed


def lookup(column: str, op: str, value: Any) -> dict[str, Any]:
    return {column if op == "eq" else f"{column}__{op}": value}


async def matching_keys(
    entry: ModelAdmin[Any],
    principal: Caller[Any],
    spec: FilterSpec,
    condition: dict[str, Any],
) -> list[Any]:
    """Keys of the related rows the caller may view that satisfy ``condition``."""
    relation = spec.relation
    assert relation is not None  # noqa: S101 - only called for a relation filter
    target = related_admin(entry, principal, relation)
    if target is None or spec.column in target.exclude:
        refuse("This filter is not available.", 403)
    key = relation.model.__primary_key__
    scoped = target.active_scope(principal).filter(**condition)
    if target.checks_rows():
        rows = await target.visible_rows(principal, scoped)
    else:
        rows = await scoped.stably_ordered().limit(RELATED_MATCHES + 1)
    if len(rows) > RELATED_MATCHES:
        refuse(f"More than {RELATED_MATCHES} related rows match: narrow the filter.")
    return [getattr(row, key) for row in rows]


async def apply_filters(
    entry: ModelAdmin[Any],
    principal: Caller[Any],
    query: QuerySet[Any],
    state: ListState,
) -> QuerySet[Any]:
    """``query`` narrowed by the request's filters. They are added to ``query``,
    the caller's scope, and never replace any of it."""
    for spec, op, value in parse_filters(entry, state.filters):
        condition = lookup(spec.column, op, value)
        if spec.relation is None:
            query = query.filter(**condition)
            continue
        keys = await matching_keys(entry, principal, spec, condition)
        query = query.filter(**{f"{spec.relation.column}__in": keys})
    return query


def option(value: str, label: str, chosen: str) -> str:
    selected = " selected" if value == chosen else ""
    return f'<option value="{escape(value)}"{selected}>{escape(label)}</option>'


def field_input(spec: FilterSpec, op: str, name: str, value: str) -> str:
    label = f"{spec.label} {OP_WORDS[op]}"
    attributes = f'name="{escape(name)}" aria-label="{escape(label)}"'
    if op == "isnull" or spec.kind == "checkbox":
        yes, no = ("Empty", "Not empty") if op == "isnull" else ("Yes", "No")
        options = option("", "Any", value) + option("true", yes, value)
        return f"<select {attributes}>{options}{option('false', no, value)}</select>"
    if spec.kind == "enum" and op != "in":
        options = option("", "Any", value) + "".join(
            option(member.name, member.name, value) for member in spec.python_type
        )
        return f"<select {attributes}>{options}</select>"
    return (
        f'<input {attributes} value="{escape(value)}" maxlength="{MAX_FILTER_VALUE}" '
        f'placeholder="{escape(label)}" autocomplete="off">'
    )


def filter_cell(spec: FilterSpec, op: str, value: str) -> str:
    name = f"{FILTER_PARAM}{spec.name}.{op}"
    return (
        f'<label class="hn-filter"><span>{escape(spec.label)} {OP_WORDS[op]}</span>'
        f"{field_input(spec, op, name, value)}</label>"
    )


def filter_form(site: Site, slug: str, entry: ModelAdmin[Any]) -> Raw:
    """The form that sets the filters; it keeps the search, view and sort."""
    specs = available_filters(entry)
    if not any(spec.ops for spec in specs):
        return Raw("")
    state = site.state
    given = dict(state.filters)
    carried = state.query(page=1, done="", filters=())
    hidden = "".join(
        f'<input type="hidden" name="{escape(name)}" value="{escape(value)}">'
        for name, value in carried.items()
    )
    cells = "".join(
        filter_cell(spec, op, given.get(f"{spec.name}.{op}", ""))
        for spec in specs
        for op in spec.ops
    )
    clear = ""
    if state.filters:
        href = escape(site.url(slug, **state.query(page=1, done="", filters=())))
        clear = f'<a class="hn-btn" href="{href}">Clear filters</a>'
    return Raw(
        f'<form class="hn-filters" method="get" action="{escape(site.url(slug))}" '
        f'aria-label="Filters">{hidden}{cells}'
        f'<button class="hn-btn" type="submit">Filter</button>{clear}</form>'
    )


__all__ = [
    "FilterError",
    "FilterSpec",
    "apply_filters",
    "check_targets",
    "filter_form",
    "parse_filters",
    "resolve_filters",
]
