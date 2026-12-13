"""Update expressions: ``F("column") + n`` and ``F("column") - n``, computed by
the database from the stored row, and the checks an update runs on them."""

from __future__ import annotations

import dataclasses
import math
import re
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo

from hinoki.errors import FieldError

if TYPE_CHECKING:
    from hinoki.fieldtypes import FieldType
    from hinoki.orm.model import Model

type Amount = int | float | Decimal

NUMERIC_KINDS = frozenset({"int", "float", "decimal"})
_MAX_I64 = (1 << 63) - 1


@dataclasses.dataclass(frozen=True, slots=True)
class F:
    """A column of the row being updated, for ``F("n") + 1`` in an update."""

    name: str

    def __add__(self, amount: Amount) -> Delta:
        if not _is_amount(amount):
            return NotImplemented  # Python then raises TypeError
        return Delta(self.name, "+", amount)

    __radd__ = __add__

    def __sub__(self, amount: Amount) -> Delta:
        if not _is_amount(amount):
            return NotImplemented
        return Delta(self.name, "-", amount)


@dataclasses.dataclass(frozen=True, slots=True)
class Delta:
    """``F(column) +/- amount``; only valid as a value of an update."""

    column: str
    sign: Literal["+", "-"]
    amount: Amount


def _is_amount(value: object) -> bool:
    return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


def has_expressions(values: Iterable[Any]) -> bool:
    return any(isinstance(value, F | Delta) for value in values)


def refuse_expressions(values: Iterable[Any]) -> None:
    """An instance holds stored values, never an expression."""
    if has_expressions(values):
        raise FieldError(
            "F(...) expressions apply to Model.aupdate, aupdate_where and "
            "QuerySet.aupdate, not to an instance"
        )


def split_deltas(
    model: type[Model], values: Mapping[str, Any], dialect: str
) -> tuple[dict[str, Any], dict[str, Delta]]:
    """The plain values of an update and its checked expressions, by column."""
    plain: dict[str, Any] = {}
    deltas: dict[str, Delta] = {}
    for target, value in values.items():
        if isinstance(value, F | Delta):
            deltas[target] = check_delta(model, target, value, values, dialect)
        else:
            plain[target] = value
    return plain, deltas


def check_delta(
    model: type[Model],
    target: str,
    delta: F | Delta,
    assigned: Mapping[str, Any],
    dialect: str,
) -> Delta:
    """``delta`` as it may be written to ``target``, its amount in the column's
    own type."""
    where = f"{model.__name__}.{target}"
    if isinstance(delta, F):
        raise FieldError(f"{where}: F(...) needs + or - an amount")
    check_delta_columns(model, target, delta.column, where)
    if delta.column != target and delta.column in assigned:
        # MySQL reads the new value there, PostgreSQL and SQLite the old one.
        raise FieldError(f"{where} reads {delta.column}, which this update also writes")
    field_type = model.__field_types__[target]
    amount = delta_amount(field_type, delta.amount, where)
    if dialect == "sqlite" and field_type.kind == "decimal":
        raise FieldError(
            f"{where}: Decimal arithmetic is not supported on SQLite (stored as "
            "text); use PostgreSQL or MySQL"
        )
    return Delta(delta.column, delta.sign, amount)


def check_delta_columns(
    model: type[Model], target: str, source: str, where: str
) -> None:
    model.check_field(source)
    types = model.__field_types__
    kinds = {types[column].kind for column in (target, source)}
    enums = any(types[column].enum_class is not None for column in (target, source))
    if len(kinds) != 1 or not kinds <= NUMERIC_KINDS or enums:
        raise FieldError(
            f"{where}: F(...) arithmetic needs int, float or Decimal columns "
            "of the same type"
        )
    if model.__primary_key__ in (target, source):
        raise FieldError(f"{where}: F(...) cannot read or write the primary key")
    foreign = {item.column for item in model.__relations__.values() if item.forward}
    if target in foreign:
        raise FieldError(f"{where}: F(...) cannot write a foreign key")


def delta_amount(field_type: FieldType, amount: object, where: str) -> Amount:
    if not isinstance(amount, bool):
        if field_type.kind == "int" and type(amount) is int and abs(amount) <= _MAX_I64:
            return amount
        if field_type.kind == "float" and isinstance(amount, int | float):
            return float_amount(amount, where)
        if field_type.kind == "decimal" and isinstance(amount, int | Decimal):
            return exact_amount(Decimal(amount), field_type.info.decimal_places, where)
    raise bad_amount(amount, where)


def bad_amount(amount: object, where: str) -> FieldError:
    return FieldError(f"{where}: {amount!r} is not an amount this column can take")


def float_amount(amount: int | float, where: str) -> float:
    try:
        number = float(amount)
    except OverflowError:
        raise bad_amount(amount, where) from None
    if not math.isfinite(number):
        raise bad_amount(amount, where)
    return number


def exact_amount(amount: Decimal, places: int | None, where: str) -> Decimal:
    """A finite amount with no more places than the column keeps: PostgreSQL
    and MySQL would round the rest away silently."""
    exponent = amount.as_tuple().exponent
    if not isinstance(exponent, int) or (places is not None and -exponent > places):
        raise bad_amount(amount, where)
    return amount


def needs_row_check(model: type[Model], targets: Iterable[str], dialect: str) -> bool:
    """Whether the written rows must be read and checked before the write may
    commit: a target has field checks, or SQLite could overflow an integer."""
    checked = model.__field_validation_fields__
    return any(
        target in checked
        or (dialect == "sqlite" and model.__field_types__[target].kind == "int")
        for target in targets
    )


class Q:
    """Composable boolean filter expression supporting ``&``, ``|``, and ``~``."""

    __slots__ = ("children", "connector", "filters", "negated")

    def __init__(
        self,
        *children: Q,
        connector: Literal["AND", "OR"] = "AND",
        negated: bool = False,
        **filters: Any,
    ) -> None:
        for child in children:
            if not isinstance(child, Q):
                raise TypeError("Q positional arguments must be Q instances")
        self.children: tuple[Q, ...] = children
        self.filters: tuple[tuple[str, Any], ...] = tuple(filters.items())
        self.connector: Literal["AND", "OR"] = connector
        self.negated: bool = negated

    def __and__(self, other: object) -> Q:
        if not isinstance(other, Q):
            return NotImplemented
        return self._combine(other, "AND")

    def __or__(self, other: object) -> Q:
        if not isinstance(other, Q):
            return NotImplemented
        return self._combine(other, "OR")

    def _combine(self, other: Q, conn: Literal["AND", "OR"]) -> Q:
        if not self:
            return other
        if not other:
            return self
        if not self.negated and self.connector == conn and not self.filters:
            left: tuple[Q, ...] = self.children
        else:
            left = (self,)
        if not other.negated and other.connector == conn and not other.filters:
            right: tuple[Q, ...] = other.children
        else:
            right = (other,)
        return Q(*left, *right, connector=conn)

    def __invert__(self) -> Q:
        return Q(
            *self.children,
            connector=self.connector,
            negated=not self.negated,
            **dict(self.filters),
        )

    def __bool__(self) -> bool:
        return bool(self.children or self.filters)

    def __repr__(self) -> str:
        prefix = "~" if self.negated else ""
        parts = [repr(c) for c in self.children]
        parts.extend(f"{k}={v!r}" for k, v in self.filters)
        return f"{prefix}Q({', '.join(parts)}, connector={self.connector!r})"


_ZONE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+)*$")


def _validate_zone(tz: ZoneInfo | None) -> None:
    if tz is None:
        return
    if not isinstance(tz, ZoneInfo):
        raise FieldError(f"tz must be a ZoneInfo or None, got {type(tz).__name__}")
    if tz.key is None or not _ZONE_RE.fullmatch(tz.key):
        raise FieldError(f"tz must be a named IANA ZoneInfo, got {tz!r}")


@dataclasses.dataclass(frozen=True, slots=True)
class TruncDay:
    """A ``group_by`` key: the calendar day of a ``datetime`` column (UTC when
    ``tz`` is ``None`` or ``ZoneInfo('UTC')``; PostgreSQL supports any named
    IANA ``ZoneInfo``). The result rows hold it as a ``date`` under
    ``<column>__day``."""

    column: str
    tz: ZoneInfo | None = None

    def __post_init__(self) -> None:
        _validate_zone(self.tz)


@dataclasses.dataclass(frozen=True, slots=True)
class TruncHour:
    """A ``group_by`` key: the calendar hour of a ``datetime`` column (UTC when
    ``tz`` is ``None`` or ``ZoneInfo('UTC')``; PostgreSQL supports any named
    IANA ``ZoneInfo``). The result rows hold it as an aware ``datetime``
    (``tzinfo=tz or UTC``, ``fold=0``) under ``<column>__hour``."""

    column: str
    tz: ZoneInfo | None = None

    def __post_init__(self) -> None:
        _validate_zone(self.tz)


@dataclasses.dataclass(frozen=True, slots=True)
class Aggregate:
    """Typed aggregate expression for ``QuerySet.aaggregate`` and ``group_by``."""

    func: Literal["count", "sum", "avg", "min", "max"]
    column: str | None
    alias: str | None = None
    distinct: bool = False

    def __post_init__(self) -> None:
        if self.distinct and (self.func != "count" or self.column is None):
            raise FieldError("distinct is only for Count of a column")

    def default_alias(self) -> str:
        if self.alias is not None:
            return self.alias
        if self.column is None:
            return self.func
        suffix = f"{self.func}_distinct" if self.distinct else self.func
        return f"{self.column}__{suffix}"


def Count(
    column: str | None = None, *, alias: str | None = None, distinct: bool = False
) -> Aggregate:
    """Count rows (``column=None``) or non-null values of ``column``; with
    ``distinct=True``, each different value once."""
    return Aggregate("count", column, alias, distinct)


def Sum(column: str, *, alias: str | None = None) -> Aggregate:
    """Sum numeric values of ``column``."""
    return Aggregate("sum", column, alias)


def Avg(column: str, *, alias: str | None = None) -> Aggregate:
    """Average numeric values of ``column``."""
    return Aggregate("avg", column, alias)


def Min(column: str, *, alias: str | None = None) -> Aggregate:
    """Minimum value of ``column``."""
    return Aggregate("min", column, alias)


def Max(column: str, *, alias: str | None = None) -> Aggregate:
    """Maximum value of ``column``."""
    return Aggregate("max", column, alias)
