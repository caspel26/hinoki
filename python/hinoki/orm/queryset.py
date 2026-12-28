"""Lazy, immutable queries over the Rust compiler: filters, joins, loading,
ordering, counting, pagination and bulk update/delete. Nothing runs until an
``a...`` call (or its sync twin inside a sync handler)."""

from __future__ import annotations

import builtins
import contextlib
import dataclasses
import weakref
from collections import OrderedDict
from collections.abc import (
    AsyncIterator,
    Callable,
    Generator,
    Iterable,
    Iterator,
    Mapping,
)
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Literal, cast, overload
from zoneinfo import ZoneInfo

from hinoki import core, events
from hinoki.blocking import run_sync
from hinoki.db import (
    Database,
    DatabaseError,
    lending_transaction,
    locking_exclusively,
    may_nest,
    stored_rows,
)
from hinoki.errors import FieldError, ModelError, MultipleObjectsReturned
from hinoki.orm import encryption
from hinoki.orm.context import current_database
from hinoki.orm.expressions import (
    Aggregate,
    Avg,
    Delta,
    Max,
    Min,
    Q,
    Sum,
    TruncDay,
    TruncHour,
    has_expressions,
    needs_row_check,
    split_deltas,
)
from hinoki.orm.keyset import fetch_page
from hinoki.orm.relations import (
    ALIAS_PREFIX,
    STORE,
    Hidden,
    Relation,
    forward_value,
    store,
)
from hinoki.pagination import (
    DEFAULT_PAGE_SIZE,
    MAX_SQL_OFFSET,
    CursorPage,
    CursorParams,
    ItemsPage,
    OffsetPage,
    OffsetParams,
    Page,
    PageParams,
)
from hinoki.utils import _read_utc

if TYPE_CHECKING:
    from hinoki.core import Row
    from hinoki.events import EventBus
    from hinoki.orm.model import Model
    from hinoki.schema import Schema

# Case-insensitive text matching; ``%`` and ``_`` of the value are literal.
TEXT_MATCHES = frozenset({"contains", "startswith", "endswith", "iexact"})
OPERATORS = {"gt", "gte", "lt", "lte", "ne", "in", "not_in", "isnull"} | TEXT_MATCHES
MEMBERSHIP = frozenset({"in", "not_in"})
SEPARATOR = "__"
MAX_NAME = 63  # the shortest limit of the supported databases
# One ``exclude`` call is the filter ``(NOT_GROUP, NOT_OP, [condition, ...])``.
NOT_GROUP = ""
NOT_OP = "not"
AND_OP = "and"
OR_OP = "or"
GROUP_OPS = frozenset({NOT_OP, AND_OP, OR_OP})
IN_CHUNK = 10000
# Dialects without INSERT/UPDATE ... RETURNING: the written rows are re-selected.
NO_RETURNING = frozenset({"mysql", "mariadb"})


@dataclasses.dataclass(frozen=True, slots=True)
class Loading:
    """Relations a query joins for filtering, joins and loads, or prefetches."""

    joined: tuple[str, ...] = ()
    selected: tuple[str, ...] = ()
    prefetched: tuple[str, ...] = ()
    scoped: tuple[tuple[str, QuerySet[Any]], ...] = ()
    """Many-to-many prefetches narrowed by a query of the target model."""


@dataclasses.dataclass(frozen=True, slots=True)
class SubQuery:
    """``column [NOT] IN (SELECT select FROM table ...)``: a condition across a
    to-many relation, run as a subquery so the outer rows never multiply."""

    column: str
    negated: bool
    table: str
    select: str
    model: type[Model]
    joins: tuple[tuple[str, str, str, str, bool, list[str], str | None], ...] = ()
    filters: tuple[tuple[str, str, list[Any]], ...] = ()
    checks: tuple[tuple[str, str, list[Any]], ...] = ()
    """The filters on ``model``'s own columns, for the SQLite Decimal check."""
    subfilters: tuple[SubQuery, ...] = ()
    is_scope: bool = False

    def raw(self) -> core._RawSub:
        inner = (
            self.table,
            self.select,
            list(self.joins),
            list(self.filters),
            [sub.raw() for sub in self.subfilters],
        )
        return (self.column, self.negated, inner)


_UNSET: Any = object()
_JOINED_PLAN_CACHE: weakref.WeakKeyDictionary[
    type[Model],
    dict[
        tuple[str, ...],
        tuple[core._ModelRows, tuple[core._ModelRows, ...], core._ModelRows],
    ],
] = weakref.WeakKeyDictionary()

_SELECT_SQL_CACHE_MAX = 128
_MAX_CACHED_IN_ARITY = 8
_MAX_I64 = (1 << 63) - 1
_SCALAR_CACHEABLE_OPS = frozenset({"eq", "ne", "gt", "gte", "lt", "lte"})

type _FilterSig = tuple[tuple[str, str, int], ...]
type _SelectSqlKey = tuple[
    str,
    str,
    _FilterSig,
    tuple[tuple[str, bool], ...],
    bool,
    bool,
    tuple[str, ...],
    tuple[str, ...],
]
_SELECT_SQL_CACHE: weakref.WeakKeyDictionary[
    type[Model], OrderedDict[_SelectSqlKey, str]
] = weakref.WeakKeyDictionary()
_SIMPLE_GET_SQL_CACHE: weakref.WeakKeyDictionary[
    type[Model], dict[tuple[tuple[str, ...], str], str]
] = weakref.WeakKeyDictionary()

_PROJECTION_HOOKS: list[
    tuple[
        Callable[..., Any],
        Callable[..., Any],
        Callable[..., Any],
        Callable[..., Any],
        object,
    ]
] = []


def _projection_hooks() -> tuple[
    Callable[..., Any],
    Callable[..., Any],
    Callable[..., Any],
    Callable[..., Any],
    object,
]:
    if not _PROJECTION_HOOKS:
        # local import avoids circular dependency with hinoki.orm.model
        from hinoki.orm.projection import (  # noqa: PLC0415
            _MODEL_GET_FALLBACK,
            paginate_projected,
            project_list,
            project_model_one,
            project_one,
        )

        _PROJECTION_HOOKS.append(
            (
                project_list,
                project_one,
                paginate_projected,
                project_model_one,
                _MODEL_GET_FALLBACK,
            )
        )
    return _PROJECTION_HOOKS[0]


def _valid_bound_int(value: int | None) -> bool:
    return value is None or (type(value) is int and 0 <= value <= _MAX_I64)


def _filter_signature(
    filters: tuple[tuple[str, str, list[Any]], ...],
) -> _FilterSig | None:
    sig: list[tuple[str, str, int]] = []
    for col, op, values in filters:
        arity = len(values)
        if op in _SCALAR_CACHEABLE_OPS and arity == 1:
            sig.append((col, op, 1))
        elif op in ("isnull", "notnull") and arity == 0:
            sig.append((col, op, 0))
        elif op in MEMBERSHIP and arity <= _MAX_CACHED_IN_ARITY:
            sig.append((col, op, arity))
        else:
            return None
    return tuple(sig)


def _select_cache_get(model: type[Model], key: _SelectSqlKey) -> str | None:
    bucket = _SELECT_SQL_CACHE.get(model)
    if bucket is None:
        return None
    sql = bucket.get(key)
    if sql is not None and len(bucket) >= _SELECT_SQL_CACHE_MAX:
        bucket.move_to_end(key)
    return sql


def _select_cache_put(model: type[Model], key: _SelectSqlKey, sql: str) -> None:
    bucket = _SELECT_SQL_CACHE.get(model)
    if bucket is None:
        bucket = OrderedDict()
        _SELECT_SQL_CACHE[model] = bucket
    bucket[key] = sql
    if len(bucket) > _SELECT_SQL_CACHE_MAX:
        bucket.popitem(last=False)


def _collect_filter_params(
    filters: Iterable[tuple[str, str, list[Any]]],
    params: list[Any],
) -> None:
    for _, op, values in filters:
        if op in GROUP_OPS:
            _collect_filter_params(values, params)
        else:
            params.extend(values)


def _collect_select_params(
    filters: tuple[tuple[str, str, list[Any]], ...],
    limit_to: int | None,
    offset_by: int | None,
) -> list[Any]:
    if not filters:
        if limit_to is None:
            return [] if offset_by is None else [offset_by]
        return [limit_to] if offset_by is None else [limit_to, offset_by]
    params: list[Any] = []
    _collect_filter_params(filters, params)
    if limit_to is not None:
        params.append(limit_to)
    if offset_by is not None:
        params.append(offset_by)
    return params


def compile_simple_get_sql(
    model: type[Model],
    filter_columns: tuple[str, ...],
    dialect: str,
) -> str:
    """Compile or return a cached ``SELECT ... WHERE ... LIMIT ?`` template for
    simple equality lookups on ``model``."""
    fast_bucket = _SIMPLE_GET_SQL_CACHE.get(model)
    fast_key = (filter_columns, dialect)
    if fast_bucket is not None:
        hit = fast_bucket.get(fast_key)
        if hit is not None and model in _SELECT_SQL_CACHE:
            return hit
    soft_col = model.__soft_delete__
    sig_items: list[tuple[str, str, int]] = (
        [(soft_col, "isnull", 0)] if soft_col is not None else []
    )
    sig_items.extend((col, "eq", 1) for col in filter_columns)
    sig = tuple(sig_items)
    order = tuple((n.removeprefix("-"), n.startswith("-")) for n in model.__ordering__)
    key: _SelectSqlKey = ("select", dialect, sig, order, True, False, (), ())
    sql = _select_cache_get(model, key)
    if sql is None:
        filters: list[tuple[str, str, list[Any]]] = [
            (col, op, [None] if arity else []) for col, op, arity in sig
        ]
        refuse_unsupported_columns(model, filters, order, dialect)
        sql, _ = core.compile_query(
            "select",
            model.__table__,
            columns=list(model.__columns__),
            filters=filters,
            order=list(order),
            limit=2,
            offset=None,
            joins=[],
            keyset=None,
            dialect=dialect,
        )
        _select_cache_put(model, key, sql)
    if fast_bucket is None:
        fast_bucket = {}
        _SIMPLE_GET_SQL_CACHE[model] = fast_bucket
    if len(fast_bucket) < _SELECT_SQL_CACHE_MAX:
        fast_bucket[fast_key] = sql
    return sql


class QuerySet[M: Model]:
    """Lazy, immutable query description; nothing runs until an ``a...`` call."""

    __slots__ = (
        "filters",
        "implicit_filter_count",
        "limit_to",
        "loading",
        "lock",
        "model",
        "offset_by",
        "order",
    )

    subfilters: tuple[SubQuery, ...] = ()

    def __init__(
        self,
        model: type[M],
        filters: tuple[tuple[str, str, list[Any]], ...] = (),
        order: tuple[tuple[str, bool], ...] | None = None,
        limit_to: int | None = None,
        offset_by: int | None = None,
        loading: Loading = Loading(),
    ) -> None:
        self.model = model
        self.filters = filters
        # ``None``: the model's default ordering (``@ordered_by``); ``()`` is explicit.
        self.order = (
            tuple((n.removeprefix("-"), n.startswith("-")) for n in model.__ordering__)
            if order is None
            else order
        )
        self.limit_to = limit_to
        self.offset_by = offset_by
        self.loading = loading
        self.implicit_filter_count = 0
        # ``None``, or how ``for_update`` waits: "wait", "nowait", "skip_locked".
        self.lock: str | None = None

    def derive(
        self,
        *,
        filters: Any = _UNSET,
        order: Any = _UNSET,
        limit_to: Any = _UNSET,
        offset_by: Any = _UNSET,
        loading: Any = _UNSET,
        implicit_filter_count: Any = _UNSET,
        lock: Any = _UNSET,
    ) -> QuerySet[M]:
        query = object.__new__(QuerySet)
        query.model = self.model
        query.filters = self.filters if filters is _UNSET else filters
        query.order = self.order if order is _UNSET else order
        query.limit_to = self.limit_to if limit_to is _UNSET else limit_to
        query.offset_by = self.offset_by if offset_by is _UNSET else offset_by
        query.loading = self.loading if loading is _UNSET else loading
        query.implicit_filter_count = (
            self.implicit_filter_count
            if implicit_filter_count is _UNSET
            else implicit_filter_count
        )
        query.lock = self.lock if lock is _UNSET else lock
        return query

    def has_explicit_write_filter(self) -> bool:
        """Whether the caller narrowed a write: neither the default live/deleted
        marker of a model scope counts, nor a condition that matches every row."""
        narrowing = sum(not matches_every_row(item) for item in self.filters)
        return narrowing > self.implicit_filter_count or bool(self.subfilters)

    def with_subfilters(self, extra: tuple[SubQuery, ...]) -> QuerySet[M]:
        """The query with more conditions across a many-to-many relation."""
        query = LinkedQuerySet(
            self.model,
            self.filters,
            self.order,
            self.limit_to,
            self.offset_by,
            self.loading,
            (*self.subfilters, *extra),
        )
        query.implicit_filter_count = self.implicit_filter_count
        query.lock = self.lock
        return query

    def filter(self, *q_objects: Q, **conditions: Any) -> QuerySet[M]:
        query = self._apply_q(q_objects, negate=False) if q_objects else self
        if not conditions:
            return query
        try:
            for key, value in conditions.items():
                query = query.with_condition(key, value)
        except FieldError:
            # A many-to-many key is not a column: retry with the relation
            # filters grouped, so a query on a plain model pays nothing for them.
            if not self.model.__links__:
                raise
            return query.filter_with_links(conditions)
        return query

    def deleted_instead(self) -> QuerySet[M]:
        """This query over the soft-deleted rows instead of the live ones. Only
        the top-level live-row condition goes (the implicit one, or the same one
        stated again); every other condition stays, also one that an ``all()``
        override adds."""
        column = cast("str", self.model.__soft_delete__)
        live: tuple[str, str, list[Any]] = (column, "isnull", [])
        kept = tuple(item for item in self.filters if item != live)
        implicit = max(0, self.implicit_filter_count - (len(self.filters) - len(kept)))
        query = self.derive(filters=kept).filter(**{f"{column}__isnull": False})
        return query.derive(implicit_filter_count=implicit + 1)

    def exclude(self, *q_objects: Q, **conditions: Any) -> QuerySet[M]:
        """The rows ``filter(...)`` would not return, those where a
        condition is ``NULL`` included. Several conditions of one call are
        negated together: ``NOT (a AND b)``."""
        query = self._apply_q(q_objects, negate=True) if q_objects else self
        if not conditions:
            return query
        for key in conditions:
            name = key.partition(SEPARATOR)[0]
            if name in self.model.__links__:
                raise FieldError(
                    f"exclude cannot cross the many-to-many relation {name!r}; "
                    "filter the related ids first and use id__not_in"
                )
        negated = query.derive(filters=())
        for key, value in conditions.items():
            negated = negated.with_condition(key, value)
        group = (NOT_GROUP, NOT_OP, list(negated.filters))
        return query.derive(filters=(*query.filters, group), loading=negated.loading)

    def _apply_q(self, q_objects: tuple[Q, ...], *, negate: bool) -> QuerySet[M]:
        joined = list(self.loading.joined)
        nodes: list[Filter] = []
        for q_obj in q_objects:
            if not isinstance(q_obj, Q):
                raise TypeError(f"filter expected Q, got {type(q_obj).__name__}")
            node = _compile_q_node(self.model, q_obj, joined)
            if node is not None:
                nodes.append(node)
        if not nodes:
            return self
        cur = self.loading
        loading = Loading(tuple(joined), cur.selected, cur.prefetched, cur.scoped)
        if negate:
            group = (NOT_GROUP, NOT_OP, nodes)
            return self.derive(filters=(*self.filters, group), loading=loading)
        return self.derive(filters=(*self.filters, *nodes), loading=loading)

    def filter_with_links(self, conditions: Mapping[str, Any]) -> QuerySet[M]:
        query = self
        links: dict[str, list[tuple[str, Any]]] = {}
        for key, value in conditions.items():
            name, _, rest = key.partition(SEPARATOR)
            if name in self.model.__links__:
                links.setdefault(name, []).append((rest, value))
            else:
                query = query.with_condition(key, value)
        for name, items in links.items():
            query = query.with_subfilters((self.model.__links__[name].subquery(items),))
        return query

    def with_condition(self, key: str, value: Any) -> QuerySet[M]:
        resolved = _resolve_relation_condition(self.model, key, value)
        if resolved is None:
            return self.derive(
                filters=(*self.filters, condition(self.model, key, value))
            )
        added, join_paths = resolved
        cur = self.loading
        joined = tuple(dict.fromkeys((*cur.joined, *join_paths)))
        return self.derive(
            filters=(*self.filters, added),
            loading=Loading(joined, cur.selected, cur.prefetched, cur.scoped),
        )

    def select_related(self, *names: str) -> QuerySet[M]:
        """Load forward relations in the same query (one JOIN each)."""
        relations = self.model.__relations__
        for name in names:
            rel = relations.get(name)
            if rel is None or not rel.forward:
                self.forward(name)
        cur = self.loading
        merged = (
            names
            if not cur.selected and len(names) <= 1
            else tuple(dict.fromkeys((*cur.selected, *names)))
        )
        return self.derive(
            loading=Loading(cur.joined, merged, cur.prefetched, cur.scoped)
        )

    def _validate_scoped_prefetches(self, scoped: dict[str, QuerySet[Any]]) -> None:
        links = self.model.__links__
        for name, query in scoped.items():
            if name not in links:
                raise FieldError(
                    f"{self.model.__name__} has no many-to-many relation {name!r}"
                )
            if not isinstance(query, QuerySet):
                raise FieldError(f"prefetch_related({name}=...) takes a query")
            links[name].check_within(query)

    def prefetch_related(self, *names: str, **scoped: QuerySet[Any]) -> QuerySet[M]:
        """Load relations with bounded queries per owner chunk.

        ``prefetch_related(tags=Tag.filter(...))`` loads only matching targets
        for a many-to-many relation.
        """
        links = self.model.__links__
        relations = self.model.__relations__
        for name in names:
            if name not in links and name not in relations:
                self.relation(name)
        cur = self.loading
        if not scoped:
            pair_distinct = len(names) == len(set(names))
            merged = (
                names
                if not cur.prefetched and pair_distinct
                else tuple(dict.fromkeys((*cur.prefetched, *names)))
            )
            return self.derive(
                loading=Loading(cur.joined, cur.selected, merged, cur.scoped)
            )
        self._validate_scoped_prefetches(scoped)
        merged = tuple(dict.fromkeys((*cur.prefetched, *names, *scoped)))
        kept = tuple(item for item in cur.scoped if item[0] not in scoped)
        extra = (*kept, *scoped.items())
        return self.derive(loading=Loading(cur.joined, cur.selected, merged, extra))

    def relation(self, name: str) -> Relation:
        relation = self.model.__relations__.get(name)
        if relation is None:
            known = sorted(self.model.__relations__) or "none"
            raise FieldError(
                f"{self.model.__name__} has no relation {name!r} (relations: {known})"
            )
        return relation

    def forward(self, name: str) -> Relation:
        relation = self.relation(name)
        if not relation.forward:
            raise FieldError(
                f"{self.model.__name__}.{name} is a reverse relation; "
                f"use prefetch_related({name!r})"
            )
        return relation

    def order_by(self, *names: str) -> QuerySet[M]:
        """Sort by columns; ``"-name"`` is descending and ``"author__name"`` sorts
        by a column of a forward relation (a LEFT JOIN: rows with no related row
        sort as ``NULL`` instead of dropping out)."""
        parsed = []
        joined = self.loading.joined
        for name in names:
            column = name.removeprefix("-")
            if SEPARATOR in column and column not in self.model.__columns__:
                column, joined = self._related_order(column, joined)
            else:
                self.model.check_field(column)
            parsed.append((column, name.startswith("-")))
        cur = self.loading
        loading = Loading(joined, cur.selected, cur.prefetched, cur.scoped)
        return self.derive(order=tuple(parsed), loading=loading)

    def _related_order(
        self, column: str, joined: tuple[str, ...]
    ) -> tuple[str, tuple[str, ...]]:
        relation_name, _, rest = column.partition(SEPARATOR)
        relation = self.model.__relations__.get(relation_name)
        if relation is None or not relation.forward:
            raise FieldError(
                f"{self.model.__name__} cannot be ordered by {column!r}: "
                f"{relation_name!r} is not a forward relation"
            )
        relation.model.check_field(rest)
        if relation_name not in joined:
            joined = (*joined, relation_name)
        return f"{ALIAS_PREFIX}{relation_name}.{rest}", joined

    def limit(self, count: int) -> QuerySet[M]:
        return self.derive(limit_to=count)

    def offset(self, count: int) -> QuerySet[M]:
        return self.derive(offset_by=count)

    def for_update(
        self, *, nowait: bool = False, skip_locked: bool = False
    ) -> QuerySet[M]:
        """Lock the rows this query returns until the transaction ends. A held
        row is waited for; ``nowait`` raises ``LockNotAvailable`` instead and
        ``skip_locked`` leaves it out. Running the query needs an open
        transaction."""
        if nowait and skip_locked:
            raise FieldError("for_update takes nowait or skip_locked, not both")
        mode = "wait"
        if nowait:
            mode = "nowait"
        elif skip_locked:
            mode = "skip_locked"
        return self.derive(lock=mode)

    def refuse_lock(self, action: str) -> None:
        if self.lock is not None:
            raise FieldError(
                f"{action} cannot run on a for_update() query; lock the rows with "
                "limit() and read them instead"
            )

    def refuse_cursor_lock(self) -> None:
        if self.lock is not None:
            raise FieldError("for_update cannot run on a cursor page")

    def check_lock(self, dialect: str, cursor: bool) -> None:
        """Refuse a locked statement this database or page style cannot honour."""
        if self.lock is None:
            return
        if cursor:
            self.refuse_cursor_lock()
        if dialect == "sqlite" and self.lock != "wait":
            raise FieldError(
                "for_update(nowait/skip_locked) is not supported on SQLite: a "
                "SQLite transaction already holds the database write lock"
            )
        if dialect in NO_RETURNING and self.joins():
            raise FieldError(
                "for_update cannot lock a joined query on MySQL or MariaDB; drop "
                "select_related or the filter across a relation, or lock the "
                "related rows with their own query"
            )

    def joins(
        self, counting: bool = False
    ) -> list[tuple[str, str, str, str, bool, list[str], str | None]]:
        """Joins for selected relations (with columns) and filtered ones (without).
        A count needs only the filtered ones: loading a to-one relation cannot
        change the number of rows. A soft-deleted related row does not match the
        join, so it reads as absent."""
        wanted = (
            self.loading.joined
            if counting
            else (
                *self.loading.selected,
                *self.loading.joined,
            )
        )
        names = dict.fromkeys(wanted)
        return [
            _join_spec(self.model, name, name in self.loading.selected)
            for name in names
        ]

    def _compile_cached(
        self,
        kind: str,
        dialect: str,
        limit_to: int | None,
        offset_by: int | None,
        order: tuple[tuple[str, bool], ...] | None = None,
    ) -> tuple[str, list[Any]] | None:
        if (
            self.lock is not None  # locked statements are never cached
            or kind not in ("select", "count")
            or not _valid_bound_int(limit_to)
            or not _valid_bound_int(offset_by)
        ):
            return None
        sig = () if not self.filters else _filter_signature(self.filters)
        if sig is None:
            return None
        resolved_order = self.order if order is None else order
        selected = () if kind == "count" else self.loading.selected
        key: _SelectSqlKey = (
            kind,
            dialect,
            sig,
            resolved_order,
            limit_to is not None,
            offset_by is not None,
            selected,
            self.loading.joined,
        )
        cached = _select_cache_get(self.model, key)
        if cached is not None:
            return cached, _collect_select_params(self.filters, limit_to, offset_by)
        refuse_unsupported_columns(self.model, self.filters, resolved_order, dialect)
        sql, params = core.compile_query(
            kind,
            self.model.__table__,
            columns=list(self.model.__columns__),
            filters=list(self.filters),
            order=list(resolved_order),
            limit=limit_to,
            offset=offset_by,
            joins=self.joins(counting=kind == "count"),
            keyset=None,
            dialect=dialect,
        )
        _select_cache_put(self.model, key, sql)
        return sql, params

    def compile(
        self,
        kind: str = "select",
        dialect: str = "postgres",
        keyset: tuple[list[tuple[str, bool]], list[Any]] | None = None,
    ) -> tuple[str, list[Any]]:
        if keyset is None:
            cached = self._compile_cached(kind, dialect, self.limit_to, self.offset_by)
            if cached is not None:
                return cached
        self.check_lock(dialect, keyset is not None)
        refuse_unsupported_columns(self.model, self.filters, self.order, dialect)
        return core.compile_query(
            kind,
            self.model.__table__,
            columns=list(self.model.__columns__),
            filters=list(self.filters),
            order=list(self.order),
            limit=self.limit_to,
            offset=self.offset_by,
            joins=self.joins(counting=kind == "count"),
            keyset=keyset,
            dialect=dialect,
            lock=self.lock,
        )

    def compile_through(
        self,
        join: core._RawJoin,
        bridge_filter: core._RawFilter,
        limit: int,
        dialect: str,
    ) -> tuple[str, list[Any]]:
        order = list(self.order)
        key = self.model.__primary_key__
        if not any(column == key for column, _ in order):
            order.append((key, False))
        refuse_unsupported_columns(self.model, self.filters, tuple(order), dialect)
        for sub in self.subfilters:
            refuse_unsupported_columns(sub.model, sub.checks, (), dialect)
        return core.compile_query(
            "select",
            self.model.__table__,
            columns=list(self.model.__columns__),
            filters=[*self.filters, bridge_filter],
            order=order,
            limit=limit,
            joins=[*self.joins(), join],
            subfilters=[sub.raw() for sub in self.subfilters],
            dialect=dialect,
            linked=True,
        )

    def build(self, row: dict[str, Any]) -> M:
        own = {column: row[column] for column in self.model.__columns__}
        instance = self.model.from_row(own)
        for name in self.loading.selected:
            relation = self.forward(name)
            related_model = relation.model
            prefix = f"{ALIAS_PREFIX}{name}{SEPARATOR}"
            values = {
                c: row[f"{prefix}{index}"]
                for index, c in enumerate(related_model.__columns__)
            }
            key = related_model.__primary_key__
            found = None if values[key] is None else related_model.from_row(values)
            foreign = getattr(instance, relation.column)
            store(instance, name, forward_value(foreign, found))
        return instance

    async def load(self, instances: list[M]) -> None:
        for name in self.loading.prefetched:
            await self.prefetch(name, instances)

    async def prefetch(self, name: str, instances: list[M]) -> None:
        if name in self.model.__links__:
            within = dict(self.loading.scoped).get(name)
            await self.model.__links__[name].prefetch(instances, within)
            return
        relation = self.relation(name)
        if relation.forward:
            await self.prefetch_forward(relation, instances)
        else:
            await self.prefetch_reverse(relation, instances)

    async def prefetch_forward(self, relation: Relation, instances: list[M]) -> None:
        key = relation.model.__primary_key__
        wanted = {getattr(i, relation.column) for i in instances} - {None}
        rows = await fetch_in(relation.model, key, list(wanted), live_only=True)
        by_key = {getattr(row, key): row for row in rows}
        for instance in instances:
            foreign = getattr(instance, relation.column)
            found = by_key.get(foreign)
            store(instance, relation.name, forward_value(foreign, found))

    async def prefetch_reverse(self, relation: Relation, instances: list[M]) -> None:
        key = self.model.__primary_key__
        found = await fetch_in(
            relation.model,
            relation.column,
            [getattr(i, key) for i in instances],
            live_only=True,
        )
        children: dict[Any, list[Model]] = {}
        for row in found:
            children.setdefault(getattr(row, relation.column), []).append(row)
        for instance in instances:
            related = children.get(getattr(instance, key), [])
            if relation.one_to_one:
                if len(related) > 1:
                    raise MultipleObjectsReturned(
                        f"{type(instance).__name__}.{relation.name} expected at most "
                        f"one {relation.model.__name__}; found {len(related)}"
                    )
                store(instance, relation.name, related[0] if related else None)
            else:
                store(instance, relation.name, related)

    def __await__(self) -> Generator[Any, None, builtins.list[M]]:
        return self.fetch().__await__()

    def uses_stock_builders(self) -> bool:
        """False when ``build`` or ``_hydrate`` was overridden or patched: the
        native row builder would silently skip that code."""
        cls = type(self)
        if cls is QuerySet:
            return (
                QuerySet.build is _STOCK_QS_BUILD
                and QuerySet._hydrate is _STOCK_QS_HYDRATE
            )
        return (
            getattr(self.build, "__func__", None) is _STOCK_QS_BUILD
            and getattr(self._hydrate, "__func__", None) is _STOCK_QS_HYDRATE
        )

    def joined_plan(self, plan: core._ModelRows) -> core._ModelRows | None:
        """The native builder for ``plan``'s model with its ``select_related``
        relations, laid out as ``build`` reads them; ``None`` when a related
        model must go through ``from_row``."""
        selected = self.loading.selected
        per_model = _JOINED_PLAN_CACHE.get(self.model)
        related_plans: list[core._ModelRows] = []
        joins = []
        for name in selected:
            related = self.forward(name).model
            related_plan = related.row_plan()
            # a soft-deleted row is stored as ``Hidden``, which only ``build`` does
            if related_plan is None or related.__soft_delete__ is not None:
                return None
            related_plans.append(related_plan)
            key = list(related.__columns__).index(related.__primary_key__)
            prefix = f"{ALIAS_PREFIX}{name}{SEPARATOR}"
            joins.append((name, related_plan, prefix, key, self.forward(name).column))
        related_tuple = tuple(related_plans)
        if per_model is not None:
            cached = per_model.get(selected)
            if cached is not None and cached[0] is plan and cached[1] == related_tuple:
                return cached[2]
        built = plan.joined(joins, STORE, Hidden)
        if per_model is None:
            per_model = {}
            _JOINED_PLAN_CACHE[self.model] = per_model
        per_model[selected] = (plan, related_tuple, built)
        return built

    def _model_plan(self) -> core._ModelRows | None:
        plan = self.model.row_plan() if self.uses_stock_builders() else None
        if plan is not None and self.loading.selected:
            return self.joined_plan(plan)
        return plan

    async def fetch(self) -> list[M]:
        """Run the query and build the rows; what ``await queryset`` returns."""
        database = current_database()
        sql, params = self.compile(dialect=database.dialect)
        return await self.fetch_compiled(database, sql, params)

    async def fetch_compiled(
        self, database: Database, sql: str, params: list[Any]
    ) -> list[M]:
        """Run ``sql`` compiled from this query and build its rows."""
        if self.lock is not None and database.active() is None:
            raise DatabaseError(
                "for_update needs an open transaction: run the query inside "
                "database.atomic() or an atomic=True action"
            )
        plan = self._model_plan()
        fetch_models = getattr(database, "fetch_models", None)
        if plan is not None and fetch_models is not None:
            instances: list[M] = await fetch_models(sql, list(params), plan)
            await self.load(instances)
            return instances
        rows = await stored_rows(database, sql, params)
        return await self._hydrate(rows)

    async def _hydrate(self, rows: list[Row]) -> list[M]:
        """Build and load rows already fetched by this query or a safe fallback."""
        instances = [self.build(row) for row in rows]
        await self.load(instances)
        return instances

    async def afirst(self) -> M | None:
        rows = await self.limit(1)
        return rows[0] if rows else None

    async def aget(self) -> M:
        rows = await self.limit(2)
        if not rows:
            raise self.model.NotFound(f"{self.model.__name__} not found")
        if len(rows) > 1:
            raise MultipleObjectsReturned(f"{self.model.__name__}: several rows match")
        return rows[0]

    def _has_user_subfilters(self) -> bool:
        return any(not sub.is_scope for sub in self.subfilters)

    def crosses_relations(self) -> bool:
        """Whether a condition of this query reads another table's rows."""
        return bool(self.loading.joined) or self._has_user_subfilters()

    def locks_row(self, *, hold: bool = False, defer: bool = False) -> bool:
        """Whether ``lock_for_write`` locks the row it is asked about. ``defer``
        leaves a relation-path scope unlocked: the caller checks it afterwards."""
        if hold or self.crosses_relations():
            return True
        if defer:
            return False
        # A relation-path scope is a subquery too: a write would see it, but on
        # MySQL and MariaDB a read that decides the write would not.
        return bool(self.subfilters) and current_database().dialect in NO_RETURNING

    async def lock_for_write(
        self, key: Any, *, hold: bool = False, defer: bool = False
    ) -> QuerySet[M]:
        """The query to write the one row ``key`` through; used by the writes
        Hinoki makes itself. A query that crosses no relation is returned as it
        is, with the row locked first when ``hold`` is set. Otherwise the row is
        locked until the open transaction ends, and the result writes it without
        a join: ``NotFound`` when the row has left this query. The lock comes
        first because a database need not recheck a subquery after waiting."""
        if not self.locks_row(hold=hold, defer=defer):
            return self
        model = self.model
        dialect = current_database().dialect
        refuse_unsupported_columns(model, self.filters, (), dialect)
        # A row outside the query is refused before anything locks it: it may
        # be another tenant's.
        if not await self.derive(lock=None).aexists():
            raise model.NotFound(f"{model.__name__} not found")
        crossing = self.crosses_relations()
        if crossing or hold:
            row = QuerySet(model.concrete()).filter(**{model.__primary_key__: key})
            if not await row.derive(lock=self.lock or "wait"):
                raise model.NotFound(f"{model.__name__} not found")
        if crossing:
            return await self._written_by_key(key, dialect)
        if self.subfilters and dialect in NO_RETURNING:
            await self.check_committed(dialect, "current")
        return self

    async def _written_by_key(self, key: Any, dialect: str) -> QuerySet[M]:
        """For the locked row ``key``: this query without its joins."""
        model = self.model
        column = model.__primary_key__
        own = tuple(item for item in self.filters if item[0] in model.__columns__)
        # Conditions already on the model's own columns stay beside the new one:
        # wrapping them would add a level of nesting at every rewrite.
        beside = tuple(
            dataclasses.replace(s, is_scope=True)  # a write of this row may use it
            for s in self.subfilters
            if s.column in model.__columns__
        )
        nested = tuple(s for s in self.subfilters if s.column not in model.__columns__)
        conditions: tuple[SubQuery, ...] = ()
        if dialect in NO_RETURNING:
            # The write's own subquery would read this transaction's snapshot,
            # so the conditions are checked here, on the committed rows.
            await self.check_committed(dialect, "share")
        else:
            if not await self.derive(lock=None).aexists():
                raise model.NotFound(f"{model.__name__} not found")
            matched = SubQuery(
                column,
                False,
                model.__table__,
                column,
                model,
                tuple(self.joins(counting=True)),
                self.filters,
                self.filters,
                nested,
                is_scope=True,
            )
            conditions = (*beside, matched)
        cur = self.loading
        query = LinkedQuerySet(
            model,
            own,
            tuple(item for item in self.order if item[0] in model.__columns__),
            self.limit_to,
            self.offset_by,
            Loading((), cur.selected, cur.prefetched, cur.scoped),
            conditions,
        )
        query.implicit_filter_count = self.implicit_filter_count
        return query.filter(**{column: key})

    async def aget_current(self) -> M:
        """``aget`` for a row the transaction has locked, as it is committed
        now: MySQL and MariaDB answer a plain ``SELECT`` from the snapshot."""
        database = current_database()
        if database.dialect not in NO_RETURNING:
            return await self.aget()
        # A current read locks every table it joins, so the related rows that are
        # only loaded are read apart, without a lock.
        cur = self.loading
        loaded = tuple(dict.fromkeys((*cur.selected, *cur.prefetched)))
        query = self.derive(loading=Loading(cur.joined, (), loaded, cur.scoped))
        # The row is already locked for writing; what a filter joins is only read.
        sql, params = query.compile_current(database.dialect, "share")
        rows = await stored_rows(database, sql, params)
        if not rows:
            raise self.model.NotFound(f"{self.model.__name__} not found")
        item = query.build(rows[0])
        await query.load([item])
        for name in loaded:
            await query._read_hidden(item, name, database)
        return item

    async def _read_hidden(self, item: M, name: str, database: Database) -> None:
        """A forward relation the plain read did not find may be a row made
        while this transaction waited: read that one as committed now."""
        relation = self.model.__relations__.get(name)
        if relation is None or not relation.forward:
            return
        if not isinstance(item.__dict__.get(STORE, {}).get(name), Hidden):
            return
        key = getattr(item, relation.column)
        column = relation.model.__primary_key__
        # In the snapshot but deleted: hidden for good, and not to be locked.
        if await fetch_in(relation.model, column, [key]):
            return
        query = relation.model.all().filter(**{column: key})
        sql, params = query.compile_current(database.dialect, "share")
        rows = await stored_rows(database, sql, params)
        if rows:
            store(item, name, forward_value(key, query.build(rows[0])))

    async def check_committed(self, dialect: str, lock: str) -> None:
        """MySQL and MariaDB: raise ``NotFound`` unless a row matches this query
        as committed now. ``lock`` is ``"share"`` when the rows are only checked
        or already locked, ``"current"`` when the caller will write them: two
        writers holding a share lock on one row would deadlock."""
        if locking_exclusively():
            lock = "exclusive"
        sql, params = core.compile_query(
            "select",
            self.model.__table__,
            columns=[self.model.__primary_key__],
            filters=list(self.filters),
            joins=self.joins(counting=True),
            subfilters=self._raw_subfilters(dialect),
            dialect=dialect,
            lock=lock,
        )
        if not await current_database().afetch(sql, *params):
            raise self.model.NotFound(f"{self.model.__name__} not found")

    def compile_current(
        self, dialect: str, lock: str = "current"
    ) -> tuple[str, list[Any]]:
        """MySQL and MariaDB: the rows of this query as committed now, locked
        for writing, or with ``lock="share"`` against writers. ``compile`` with
        ``FOR UPDATE`` appended would filter on
        the transaction's snapshot."""
        refuse_unsupported_columns(self.model, self.filters, self.order, dialect)
        return core.compile_query(
            "select",
            self.model.__table__,
            columns=list(self.model.__columns__),
            filters=list(self.filters),
            order=list(self.order),
            limit=self.limit_to,
            offset=self.offset_by,
            joins=self.joins(),
            subfilters=self._raw_subfilters(dialect),
            dialect=dialect,
            lock=lock,
        )

    @contextlib.asynccontextmanager
    async def locked_for_write(self, key: Any) -> AsyncIterator[QuerySet[M]]:
        """``lock_for_write`` for a caller that may not be in a transaction."""
        if not self.crosses_relations():
            yield self
            return
        async with write_transaction(current_database()):
            yield await self.lock_for_write(key)

    def _raw_subfilters(self, dialect: str) -> list[core._RawSub] | None:
        if not self.subfilters:
            return None
        for sub in self.subfilters:
            refuse_unsupported_columns(sub.model, sub.checks, (), dialect)
        return [sub.raw() for sub in self.subfilters]

    @overload
    async def aupdate(
        self, values: Mapping[str, Any], *, returning: Literal[True] = ...
    ) -> builtins.list[M]: ...
    @overload
    async def aupdate(
        self, values: Mapping[str, Any], *, returning: Literal[False]
    ) -> int: ...
    @overload
    async def aupdate(
        self, values: Mapping[str, Any], *, returning: bool
    ) -> builtins.list[M] | int: ...
    async def aupdate(
        self, values: Mapping[str, Any], *, returning: bool = True
    ) -> builtins.list[M] | int:
        """Update the rows this query matches (its filters are part of the
        statement) and return them. Ordering and loading are ignored; a query
        with ``limit`` or ``offset`` is refused, because the statement would
        change every matching row. ``returning=False`` reads nothing back and
        returns the row count the database reports instead.

        A value may be ``F("column") + n`` or ``F("column") - n``: the database
        computes it from the stored row. When the written column has field
        checks, they run on the new rows and a failure rolls the update back."""
        if not self.has_explicit_write_filter() or not values:
            raise FieldError("aupdate needs filters and values")
        self.refuse_window("aupdate")
        for name in values:
            self.model.check_field(name)
        values, deltas = update_values(self.model, values)
        if self.loading.joined or self._has_user_subfilters():
            raise FieldError("updates cannot filter across a relation")
        database = current_database()
        raw_subs = self._raw_subfilters(database.dialect)
        sql, params = write_statement(
            self.model,
            "update",
            list(values.items()),
            list(self.filters),
            returning=returning or checks_rows(self.model, deltas, database),
            dialect=database.dialect,
            offsets=deltas,
            subfilters=raw_subs,
        )
        by_key = self.model.__primary_key__ not in values
        if checks_rows(self.model, deltas, database):
            written = await checked_rows(
                self.model,
                sql,
                params,
                list(self.filters),
                deltas,
                by_key=by_key,
                subfilters=raw_subs,
            )
            return written if returning else len(written)
        if not returning:
            return await database.aexecute(sql, *params)
        rows = await written_rows(
            self.model,
            sql,
            params,
            list(self.filters),
            by_key=by_key,
            subfilters=raw_subs,
        )
        return [self.model.from_row(row) for row in rows]

    async def adelete(self, *, max_cascade_rows: int | None = None) -> int:
        """Delete the rows this query matches; returns how many. A query
        without filters is refused so it cannot wipe the table, and so is one
        with ``limit`` or ``offset``: the statement would delete every match.
        ``max_cascade_rows`` replaces the model's ``__max_cascade_rows__`` for
        its python-enforced ``on_delete`` rules."""
        if not self.has_explicit_write_filter():
            raise FieldError("adelete needs at least one condition")
        self.refuse_window("adelete")
        if self.loading.joined or self._has_user_subfilters():
            raise FieldError(
                "adelete cannot filter across a relation; look the keys up first"
            )
        if self.model.__referrers__:
            # local import: cascade imports this module
            from hinoki.orm.cascade import cascade_delete  # noqa: PLC0415

            return await cascade_delete(self, max_rows=max_cascade_rows)
        return await self.delete_rows()

    async def delete_rows(self) -> int:
        """The delete (or soft delete) itself, without python-enforced
        ``on_delete`` rules."""
        database = current_database()
        refuse_unsupported_columns(self.model, self.filters, (), database.dialect)
        raw_subs = self._raw_subfilters(database.dialect)
        soft_column = self.model.__soft_delete__
        if soft_column is not None:
            assignments = [
                (
                    soft_column,
                    _read_utc(self.model.__soft_delete_clock__ or self.model.__clock__),
                )
            ]
            if self.model.__updated_at__ is not None:
                assignments.append(
                    (self.model.__updated_at__, _read_utc(self.model.__clock__))
                )
            filters = [*self.filters, (soft_column, "isnull", [])]
            sql, params = write_statement(
                self.model,
                "update",
                assignments,
                filters,
                returning=False,
                dialect=database.dialect,
                subfilters=raw_subs,
            )
        else:
            filters = list(self.filters)
            sql, params = core.compile_query(
                "delete",
                self.model.__table__,
                filters=filters,
                subfilters=raw_subs,
                dialect=database.dialect,
            )
        bus = events.listener(events.Deleted, self.model)
        if bus is None:
            return await database.aexecute(sql, *params)
        return await self.delete_observed(bus, database, sql, params)

    async def arestore(self) -> int:
        """Restore deleted rows selected by this query."""
        column = self.model.__soft_delete__
        if column is None:
            raise ModelError(f"{self.model.__name__} does not support soft deletion")
        if not self.has_explicit_write_filter():
            raise FieldError("arestore needs at least one explicit condition")
        self.refuse_window("arestore")
        if self.loading.joined or self._has_user_subfilters():
            raise FieldError("arestore cannot filter across a relation")
        filters = [*self.filters, (column, "notnull", [])]
        return await self.update_deleted_marker(column, None, filters)

    async def ahard_delete(self, *, max_cascade_rows: int | None = None) -> int:
        """Physically delete rows selected by this query; ``max_cascade_rows``
        as in ``adelete``."""
        if not self.has_explicit_write_filter():
            raise FieldError("ahard_delete needs at least one explicit condition")
        self.refuse_window("ahard_delete")
        if self.loading.joined or self._has_user_subfilters():
            raise FieldError("ahard_delete cannot filter across a relation")
        if self.model.__referrers__:
            # local import: cascade imports this module
            from hinoki.orm.cascade import cascade_delete  # noqa: PLC0415

            return await cascade_delete(self, hard=True, max_rows=max_cascade_rows)
        return await self.hard_delete_rows()

    async def hard_delete_rows(self) -> int:
        """The physical delete itself, without python-enforced ``on_delete``."""
        database = current_database()
        refuse_unsupported_columns(self.model, self.filters, (), database.dialect)
        raw_subs = self._raw_subfilters(database.dialect)
        sql, params = core.compile_query(
            "delete",
            self.model.__table__,
            filters=list(self.filters),
            subfilters=raw_subs,
            dialect=database.dialect,
        )
        bus = events.listener(events.Deleted, self.model)
        if bus is None:
            return await database.aexecute(sql, *params)
        return await self.delete_observed(bus, database, sql, params)

    async def update_deleted_marker(
        self, column: str, value: Any, filters: list[Filter]
    ) -> int:
        """Update deletion state and return affected rows."""
        database = current_database()
        refuse_unsupported_columns(self.model, filters, (), database.dialect)
        raw_subs = self._raw_subfilters(database.dialect)
        assignments = [(column, value)]
        if self.model.__updated_at__ is not None:
            assignments.append(
                (self.model.__updated_at__, _read_utc(self.model.__clock__))
            )
        sql, params = write_statement(
            self.model,
            "update",
            assignments,
            filters,
            returning=False,
            dialect=database.dialect,
            subfilters=raw_subs,
        )
        return await database.aexecute(sql, *params)

    async def delete_observed(
        self, bus: EventBus, database: Database, sql: str, params: list[Any]
    ) -> int:
        """``adelete`` that emits ``Deleted`` (when it removed rows), inside a
        transaction when an ``in_transaction`` handler may fail it."""
        guard = (
            write_transaction(database)
            if bus.wants_transaction(events.Deleted, self.model)
            else contextlib.nullcontext()
        )
        async with guard:
            count = await database.aexecute(sql, *params)
            if count:
                await bus.emit(events.Deleted(self.model, count))
        return count

    def refuse_window(self, action: str) -> None:
        if self.limit_to is not None or self.offset_by is not None:
            key = self.model.__primary_key__
            raise FieldError(
                f"{action} does not apply limit/offset and would change every "
                f"matching row; fetch the rows first, then filter({key}__in=[...])"
            )

    async def acount(self) -> int:
        self.refuse_lock("acount")
        database = current_database()
        sql, params = self.derive(order=(), limit_to=None, offset_by=None).compile(
            "count", database.dialect
        )
        rows = await database.afetch(sql, *params)
        return int(rows[0]["count"])

    async def aexists(self) -> bool:
        return await self.afirst() is not None

    def list(self) -> builtins.list[M]:
        """Sync ``await queryset`` for sync handlers."""
        return run_sync(self.fetch())

    def first(self) -> M | None:
        return run_sync(self.afirst())

    def get(self) -> M:
        return run_sync(self.aget())

    @overload
    def update(
        self, values: Mapping[str, Any], *, returning: Literal[True] = ...
    ) -> builtins.list[M]: ...
    @overload
    def update(
        self, values: Mapping[str, Any], *, returning: Literal[False]
    ) -> int: ...
    @overload
    def update(
        self, values: Mapping[str, Any], *, returning: bool
    ) -> builtins.list[M] | int: ...
    def update(
        self, values: Mapping[str, Any], *, returning: bool = True
    ) -> builtins.list[M] | int:
        """Sync ``aupdate``."""
        with blocked_write(values):
            if not returning:
                return run_sync(self.aupdate(values, returning=False))
            return run_sync(self.aupdate(values))

    def delete(self, *, max_cascade_rows: int | None = None) -> int:
        """Sync ``adelete``."""
        return run_sync(self.adelete(max_cascade_rows=max_cascade_rows))

    def restore(self) -> int:
        """Sync ``arestore``."""
        return run_sync(self.arestore())

    def hard_delete(self, *, max_cascade_rows: int | None = None) -> int:
        """Sync ``ahard_delete``."""
        return run_sync(self.ahard_delete(max_cascade_rows=max_cascade_rows))

    def count(self) -> int:
        return run_sync(self.acount())

    def exists(self) -> bool:
        return run_sync(self.aexists())

    def paginate(
        self,
        params: PageParams | None = None,
        *,
        concurrent: bool = False,
        stable: bool | None = None,
    ) -> Page[M]:
        return run_sync(self.apaginate(params, concurrent=concurrent, stable=stable))

    def project[S: Schema](self, schema: type[S]) -> builtins.list[S]:
        """Sync ``aproject``."""
        return run_sync(self.aproject(schema))

    def get_as[S: Schema](self, schema: type[S]) -> S:
        """Sync ``aget_as``."""
        return run_sync(self.aget_as(schema))

    def get_or_none_as[S: Schema](self, schema: type[S]) -> S | None:
        """Sync ``aget_or_none_as``."""
        return run_sync(self.aget_or_none_as(schema))

    def paginate_as[S: Schema](
        self,
        schema: type[S],
        params: PageParams | None = None,
        *,
        concurrent: bool = False,
        stable: bool | None = None,
    ) -> Page[S]:
        """Sync ``apaginate_as``."""
        return run_sync(
            self.apaginate_as(schema, params, concurrent=concurrent, stable=stable)
        )

    def stably_ordered(self) -> QuerySet[M]:
        """The queryset with the primary key as the last sort key, so rows with
        equal sort values keep a fixed position from one page to the next."""
        key = self.model.__primary_key__
        if any(column == key for column, _ in self.order):
            return self
        return self.derive(order=(*self.order, (key, False)))

    async def aproject[S: Schema](self, schema: type[S]) -> builtins.list[S]:
        """Project matching rows directly to ``schema`` in Rust when eligible,
        returning a lazy ``list[S]`` that emits pre-encoded JSON with zero
        Python ``Model``/``Schema`` allocations and materializes transparently
        on Python access without a second database query."""
        self.refuse_lock("aproject")
        project_list, _, _, _, _ = _projection_hooks()
        result: builtins.list[S] = await project_list(self, schema, current_database())
        return result

    async def aget_as[S: Schema](self, schema: type[S]) -> S:
        """Fetch exactly one row and project it directly to ``schema`` in Rust
        when eligible; raises ``Model.NotFound`` or ``MultipleObjectsReturned``
        otherwise."""
        self.refuse_lock("aget_as")
        _, project_one, _, _, _ = _projection_hooks()
        found: S | None = await project_one(
            self, schema, current_database(), allow_none=False
        )
        if found is None:
            msg = f"{self.model.__name__} matching query does not exist."
            raise self.model.NotFound(msg)
        return found

    async def aget_or_none_as[S: Schema](self, schema: type[S]) -> S | None:
        """Fetch at most one row and project it directly to ``schema`` in Rust
        when eligible; returns ``None`` if no row matches and raises
        ``MultipleObjectsReturned`` if several match."""
        self.refuse_lock("aget_or_none_as")
        _, project_one, _, _, _ = _projection_hooks()
        found: S | None = await project_one(
            self, schema, current_database(), allow_none=True
        )
        return found

    async def apaginate_as[S: Schema](
        self,
        schema: type[S],
        params: PageParams | None = None,
        *,
        concurrent: bool = False,
        stable: bool | None = None,
    ) -> Page[S]:
        """Paginate and project matching rows directly to ``schema`` in Rust
        when eligible, returning a lazy ``Page[S]`` that emits pre-encoded JSON
        and materializes ``.items`` transparently without a second query."""
        self.refuse_lock("apaginate_as")
        resolved = PageParams(1, DEFAULT_PAGE_SIZE) if params is None else params
        if resolved.overflow or resolved.offset > MAX_SQL_OFFSET:
            return Page([], resolved.page, resolved.page_size, await self.acount())
        use_stable = resolved.stable if stable is None else stable
        if not use_stable:
            return (
                await self.apaginate(resolved, concurrent=concurrent, stable=False)
            ).map(schema.from_model)
        _, _, paginate_projected, _, _ = _projection_hooks()
        page: Page[S] = await paginate_projected(
            self, schema, resolved, current_database(), concurrent=concurrent
        )
        return page

    async def apaginate(
        self,
        params: PageParams | None = None,
        *,
        concurrent: bool = False,
        stable: bool | None = None,
    ) -> Page[M]:
        """One page plus the total. The primary key is the final sort key so
        pages are stable unless ``stable=False`` (here or on the strategy).

        With ``concurrent=True``, the row and count queries run together on
        pools with capacity for at least two connections (outside an active
        transaction); SQLite, single-connection pools and active transactions
        always run them sequentially. ``stable=False`` leaves the order as it is.
        """
        self.refuse_lock("apaginate")
        resolved = PageParams(1, DEFAULT_PAGE_SIZE) if params is None else params
        if resolved.overflow or resolved.offset > MAX_SQL_OFFSET:
            total = await self.acount()
            return Page([], resolved.page, resolved.page_size, total)
        use_stable = resolved.stable if stable is None else stable
        ordered = self.stably_ordered() if use_stable else self
        if not concurrent:
            total = await self.acount()
            window = ordered.limit(resolved.page_size).offset(resolved.offset)
            return Page(await window, resolved.page, resolved.page_size, total)
        window = ordered.limit(resolved.page_size).offset(resolved.offset)
        items, total = await self._fetch_page_concurrent(window)
        return Page(items, resolved.page, resolved.page_size, total)

    async def apaginate_offset(
        self,
        params: OffsetParams | None = None,
        *,
        envelope: Callable[[OffsetPage[Any]], object]
        | type[ItemsPage[Any]]
        | None = None,
        stable: bool | None = None,
    ) -> OffsetPage[M]:
        """One limit/offset slice plus the total, ordered stably by primary key
        unless ``stable=False`` (here or on the strategy)."""
        self.refuse_lock("apaginate_offset")
        resolved = OffsetParams(DEFAULT_PAGE_SIZE, 0) if params is None else params
        if resolved.overflow or resolved.offset > MAX_SQL_OFFSET:
            total = await self.acount()
            return OffsetPage([], resolved.limit, resolved.offset, total, envelope)
        use_stable = resolved.stable if stable is None else stable
        ordered = self.stably_ordered() if use_stable else self
        total = await self.acount()
        window = ordered.limit(resolved.limit).offset(resolved.offset)
        return OffsetPage(
            await window, resolved.limit, resolved.offset, total, envelope
        )

    async def _fetch_page_concurrent(
        self, window: QuerySet[M]
    ) -> tuple[builtins.list[M], int]:
        """Fetch rows and total count for ``window`` via the native page path,
        falling back cleanly when a custom builder or database stub is used."""
        database = current_database()
        rows_sql, rows_params = window.compile(dialect=database.dialect)
        count_sql, count_params = self.derive(
            order=(), limit_to=None, offset_by=None
        ).compile("count", database.dialect)
        plan = window._model_plan()
        fetch_page_models = getattr(database, "fetch_page_models", None)
        if plan is not None and fetch_page_models is not None:
            instances: builtins.list[M]
            instances, total = await fetch_page_models(
                rows_sql,
                list(rows_params),
                count_sql,
                list(count_params),
                plan,
                concurrent=True,
            )
            await window.load(instances)
            return instances, total
        fetch_page_rows = getattr(database, "fetch_page_rows", None)
        if fetch_page_rows is not None:
            rows, total = await fetch_page_rows(
                rows_sql,
                list(rows_params),
                count_sql,
                list(count_params),
                concurrent=True,
            )
            return await window._hydrate(rows), total
        total = await self.acount()
        return await window, total

    async def apaginate_cursor(self, params: CursorParams) -> CursorPage[M]:
        """One keyset page: ordered like this query with the primary key as the
        final sort key, bounded by the signed cursor in ``params``, without a
        COUNT. This query's filters apply; its limit and offset do not."""
        self.refuse_lock("apaginate_cursor")
        return await fetch_page(self, params)

    def paginate_cursor(self, params: CursorParams) -> CursorPage[M]:
        return run_sync(self.apaginate_cursor(params))

    def group_by(self, *keys: str | TruncDay | TruncHour) -> GroupedQuerySet[M]:
        """Group matching rows for ``aaggregate(...)``. A key is a column, a
        column across one forward relation (``author__plan``), ``TruncDay`` or
        ``TruncHour`` of a ``datetime`` column."""
        if not keys:
            raise FieldError("group_by requires at least one column")
        groups = tuple(_group_key(self.model, key) for key in keys)
        cur = self.loading
        relations = (group.relation for group in groups if group.relation)
        joined = tuple(dict.fromkeys((*cur.joined, *relations)))
        loading = Loading(joined, cur.selected, cur.prefetched, cur.scoped)
        return GroupedQuerySet(self.derive(loading=loading), groups)

    async def aaggregate(
        self, *exprs: Aggregate, **named_exprs: Aggregate
    ) -> dict[str, Any]:
        """Compute typed aggregates over all matching rows."""
        specs = _collect_aggregate_specs(exprs, named_exprs)
        rows = await GroupedQuerySet(self, ()).aaggregate(*specs)
        if not rows:
            return {
                spec.default_alias(): 0 if spec.func == "count" else None
                for spec in specs
            }
        return rows[0]

    def aggregate(self, *exprs: Aggregate, **named_exprs: Aggregate) -> dict[str, Any]:
        return run_sync(self.aaggregate(*exprs, **named_exprs))

    async def asum(self, column: str) -> int | float | Decimal | None:
        """Sum numeric values of ``column`` across matching rows."""
        res = await self.aaggregate(total=Sum(column))
        return cast("int | float | Decimal | None", res["total"])

    def sum(self, column: str) -> int | float | Decimal | None:
        return run_sync(self.asum(column))

    async def aavg(self, column: str) -> float | Decimal | None:
        """Average numeric values of ``column`` across matching rows."""
        res = await self.aaggregate(avg=Avg(column))
        return cast("float | Decimal | None", res["avg"])

    def avg(self, column: str) -> float | Decimal | None:
        return run_sync(self.aavg(column))

    async def amin(self, column: str) -> Any:
        """Minimum value of ``column`` across matching rows."""
        res = await self.aaggregate(min_val=Min(column))
        return res["min_val"]

    def min(self, column: str) -> Any:
        return run_sync(self.amin(column))

    async def amax(self, column: str) -> Any:
        """Maximum value of ``column`` across matching rows."""
        res = await self.aaggregate(max_val=Max(column))
        return res["max_val"]

    def max(self, column: str) -> Any:
        return run_sync(self.amax(column))


class GroupedQuerySet[M: Model]:
    """A grouped query built with ``QuerySet.group_by(...)``."""

    __slots__ = ("groups", "limit_to", "offset_by", "order", "query")

    def __init__(
        self,
        query: QuerySet[M],
        groups: tuple[_GroupKey, ...],
        order: tuple[tuple[str, bool], ...] = (),
        limit_to: int | None = None,
        offset_by: int | None = None,
    ) -> None:
        self.query = query
        self.groups = groups
        self.order = order
        self.limit_to = limit_to
        self.offset_by = offset_by

    def order_by(self, *fields: str) -> GroupedQuerySet[M]:
        order = tuple(
            (f[1:], True) if f.startswith("-") else (f, False) for f in fields
        )
        return GroupedQuerySet(
            self.query, self.groups, order, self.limit_to, self.offset_by
        )

    def limit(self, count: int) -> GroupedQuerySet[M]:
        return GroupedQuerySet(
            self.query, self.groups, self.order, count, self.offset_by
        )

    def offset(self, count: int) -> GroupedQuerySet[M]:
        return GroupedQuerySet(
            self.query, self.groups, self.order, self.limit_to, count
        )

    async def aaggregate(
        self, *exprs: Aggregate, **named_exprs: Aggregate
    ) -> list[dict[str, Any]]:
        specs = _collect_aggregate_specs(exprs, named_exprs)
        database = current_database()
        _validate_aggregate_specs(
            self.query.model, self.groups, specs, self.order, database.dialect
        )
        refuse_unsupported_columns(
            self.query.model, self.query.filters, (), database.dialect
        )
        subfilters = (
            [sub.raw() for sub in self.query.subfilters]
            if isinstance(self.query, LinkedQuerySet)
            else None
        )
        sql, params = core.compile_aggregate(
            self.query.model.__table__,
            [(g.source, g.alias, g.compiled_trunc) for g in self.groups],
            [
                (
                    "count_distinct" if s.distinct else s.func,
                    s.column,
                    s.default_alias(),
                )
                for s in specs
            ],
            filters=list(self.query.filters),
            joins=self.query.joins(counting=True),
            subfilters=subfilters,
            order=list(self.order),
            limit=self.limit_to,
            offset=self.offset_by,
            dialect=database.dialect,
        )
        rows = await stored_rows(database, sql, params)
        return [
            _coerce_aggregate_row(self.query.model, self.groups, specs, row)
            for row in rows
        ]

    def aggregate(
        self, *exprs: Aggregate, **named_exprs: Aggregate
    ) -> list[dict[str, Any]]:
        return run_sync(self.aaggregate(*exprs, **named_exprs))


# Row-wire selection must compare against the ORM's original methods, not
# whichever implementations happen to be installed when an app is included.
ROW_WIRE_METHODS = (
    "derive",
    "order_by",
    "limit",
    "offset",
    "apaginate",
    "apaginate_cursor",
    "__await__",
    "fetch",
    "fetch_compiled",
    "_hydrate",
    "build",
    "load",
)
ROW_WIRE_METHODS_ORIGINAL = tuple(getattr(QuerySet, name) for name in ROW_WIRE_METHODS)


_STOCK_QS_BUILD: Any = QuerySet.build
_STOCK_QS_HYDRATE: Any = QuerySet._hydrate

TEXT_DECIMAL_OPERATORS = frozenset({"eq", "ne", "in", "not_in", "isnull", "notnull"})


def decimal_value(model: type[Model], name: str, value: Any) -> Decimal:
    """A filter value for a ``Decimal`` column: exact numbers only, never a float."""
    if isinstance(value, bool) or not isinstance(value, Decimal | int | str):
        raise FieldError(
            f"{model.__name__}.{name} is a Decimal column: filter with a Decimal, "
            f"an int or a numeric string, not {type(value).__name__}"
        )
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise FieldError(
            f"{model.__name__}.{name}: {value!r} is not a number"
        ) from None
    if not number.is_finite():
        raise FieldError(f"{model.__name__}.{name}: {value!r} is not a finite number")
    return number


def _resolve_relation_condition(
    model: type[Model], key: str, value: Any
) -> tuple[Filter, tuple[str, ...]] | None:
    """Resolve one or more forward relation hops in ``key`` into a joined
    ``Filter`` and the ordered join paths needed, or ``None`` for a direct
    column."""
    if SEPARATOR not in key:
        return None
    cur_model = model
    hops: list[str] = []
    rest = key
    while SEPARATOR in rest:
        head, _, tail = rest.partition(SEPARATOR)
        rel = cur_model.__relations__.get(head)
        if rel is None or not tail:
            break
        if not rel.forward:
            raise FieldError(
                f"cannot filter {cur_model.__name__} across the reverse relation "
                f"{head!r}; query {rel.model.__name__} instead"
            )
        hops.append(head)
        cur_model = rel.model
        rest = tail
    if not hops:
        return None
    name, op, values = condition(cur_model, rest, value)
    alias = f"{ALIAS_PREFIX}{SEPARATOR.join(hops)}"
    paths = tuple(SEPARATOR.join(hops[: i + 1]) for i in range(len(hops)))
    return (f"{alias}.{name}", op, values), paths


def _join_spec(
    model: type[Model], path: str, selected: bool
) -> tuple[str, str, str, str, bool, list[str], str | None]:
    """Build one Rust join tuple for a 1-hop or multi-hop forward relation path."""
    parts = path.split(SEPARATOR)
    cur_model = model
    for hop in parts[:-1]:
        cur_model = cur_model.__relations__[hop].model
    rel = cur_model.__relations__.get(parts[-1])
    if rel is None or not rel.forward:
        known = sorted(cur_model.__relations__) or "none"
        raise FieldError(
            f"{cur_model.__name__} has no forward relation {parts[-1]!r} "
            f"(relations: {known})"
        )
    local = (
        rel.column
        if len(parts) == 1
        else f"{ALIAS_PREFIX}{SEPARATOR.join(parts[:-1])}.{rel.column}"
    )
    columns = list(rel.model.__columns__) if selected else []
    return (
        rel.model.__table__,
        f"{ALIAS_PREFIX}{path}",
        local,
        rel.model.__primary_key__,
        True,
        columns,
        rel.model.__soft_delete__,
    )


def column_kind(model: type[Model], column: str) -> str:
    """The field kind of ``column`` (own, or ``rel_<path>.<column>`` through a
    join)."""
    owner, _, name = column.rpartition(".")
    if owner:
        for part in owner.removeprefix(ALIAS_PREFIX).split(SEPARATOR):
            relation = model.__relations__.get(part)
            if relation is None:
                return ""  # pragma: no cover - callers pass valid relation names
            model = relation.model
    field_type = model.__field_types__.get(name)
    return "" if field_type is None else field_type.kind


def refuse_unsupported_columns(
    model: type[Model],
    filters: Iterable[tuple[str, str, list[Any]]],
    order: Iterable[tuple[str, bool]],
    dialect: str,
) -> None:
    """Refuse a comparison or ordering the column and database cannot answer."""
    filters = list(filters)
    for column, op, _ in leaf_conditions(filters):
        if op not in ("isnull", "notnull"):
            encryption.refuse_encrypted(model, column, "compared with a value")
    for column, _ in order:
        encryption.refuse_encrypted(model, column, "ordered by")
        if column_kind(model, column) == "jsonvalue":
            raise FieldError(f"{column} is a JsonValue column: it cannot be ordered by")
    if dialect == "sqlite":
        refuse_sqlite_decimal(model, leaf_conditions(filters), order)
    elif dialect in NO_RETURNING:
        refuse_mysql_json(model, leaf_conditions(filters))


def matches_every_row(item: tuple[str, str, list[Any]]) -> bool:
    """An empty ``__not_in``, or an exclusion of conditions no row can meet:
    ``NOT (a AND b)`` holds everywhere as soon as one of them never does."""
    _, op, values = item
    if op == NOT_OP:
        return any(matches_no_row(member) for member in values)
    if op == OR_OP:
        return any(matches_every_row(member) for member in values)
    if op == AND_OP:
        return all(matches_every_row(member) for member in values)
    return op == "not_in" and not values


def matches_no_row(item: tuple[str, str, list[Any]]) -> bool:
    """``IN`` over nothing but ``NULL``, an empty list included."""
    _, op, values = item
    if op == NOT_OP:
        return all(matches_every_row(member) for member in values)
    if op == OR_OP:
        return all(matches_no_row(member) for member in values)
    if op == AND_OP:
        return any(matches_no_row(member) for member in values)
    return op == "in" and all(value is None for value in values)


def leaf_conditions(
    filters: Iterable[tuple[str, str, list[Any]]],
) -> Iterator[tuple[str, str, list[Any]]]:
    """``filters`` with each group replaced by its leaf conditions."""
    for item in filters:
        if item[1] in GROUP_OPS:
            yield from leaf_conditions(item[2])
        else:
            yield item


def _q_leaf(model: type[Model], key: str, value: Any, joined: list[str]) -> Filter:
    name, _, _ = key.partition(SEPARATOR)
    if name in model.__links__:
        raise FieldError(
            f"Q(...) cannot cross many-to-many relation {name!r}; "
            "filter the related ids first and use id__in"
        )
    resolved = _resolve_relation_condition(model, key, value)
    if resolved is None:
        return condition(model, key, value)
    added, join_paths = resolved
    for path in join_paths:
        if path not in joined:
            joined.append(path)
    return added


def _compile_q_node(model: type[Model], q_obj: Q, joined: list[str]) -> Filter | None:
    parts: list[Filter] = [
        _q_leaf(model, key, val, joined) for key, val in q_obj.filters
    ]
    for child in q_obj.children:
        compiled = _compile_q_node(model, child, joined)
        if compiled is not None:
            parts.append(compiled)
    if not parts:
        return None
    if len(parts) == 1:
        node = parts[0]
    else:
        group_op = OR_OP if q_obj.connector == "OR" else AND_OP
        node = (NOT_GROUP, group_op, parts)
    if not q_obj.negated:
        return node
    if node[1] == AND_OP:
        return (NOT_GROUP, NOT_OP, node[2])
    return (NOT_GROUP, NOT_OP, [node])


@dataclasses.dataclass(frozen=True, slots=True)
class _GroupKey:
    """A checked ``group_by`` key: ``column`` of ``model``, read through
    ``relation`` when that is not the queried model."""

    alias: str
    model: type[Model]
    column: str
    relation: str | None
    trunc: Literal["day", "hour"] | None = None
    tz: ZoneInfo | None = None

    @property
    def source(self) -> str:
        """The column as the statement names it."""
        if self.relation is None:
            return self.column
        return f"{ALIAS_PREFIX}{self.relation}.{self.column}"

    @property
    def zone_name(self) -> str | None:
        """Non-UTC zone name for SQL compilation, or ``None`` for UTC."""
        if self.tz is None or self.tz.key == "UTC":
            return None
        return self.tz.key

    @property
    def compiled_trunc(self) -> tuple[str, str | None] | None:
        if self.trunc is None:
            return None
        return (self.trunc, self.zone_name)


def _unpack_group_key(
    key: str | TruncDay | TruncHour,
) -> tuple[str, Literal["day", "hour"] | None, ZoneInfo | None, str]:
    if isinstance(key, TruncDay):
        return key.column, "day", key.tz, "TruncDay"
    if isinstance(key, TruncHour):
        return key.column, "hour", key.tz, "TruncHour"
    if not isinstance(key, str):
        raise FieldError(f"cannot group by {type(key).__name__}")
    return key, None, None, ""


def _group_key(model: type[Model], key: str | TruncDay | TruncHour) -> _GroupKey:
    name, trunc, tz, label = _unpack_group_key(key)
    target, column, relation_name = model, name, None
    head, separator, rest = name.partition(SEPARATOR)
    if separator and head in model.__relations__:
        relation = model.__relations__[head]
        if not relation.forward:
            raise FieldError(f"cannot group across the reverse relation {head!r}")
        target, column, relation_name = relation.model, rest, head
    target.check_field(column)
    encryption.refuse_encrypted(target, column, "grouped by")
    if trunc is not None and target.__field_types__[column].kind != "datetime":
        raise FieldError(f"{label}({name!r}) requires a datetime column")
    alias = f"{name}{SEPARATOR}{trunc}" if trunc is not None else name
    if len(alias) > MAX_NAME:
        raise FieldError(
            f"group_by key {alias!r} is longer than the {MAX_NAME} characters a "
            "database allows for a name"
        )
    return _GroupKey(alias, target, column, relation_name, trunc, tz)


def _collect_aggregate_specs(
    exprs: tuple[Aggregate, ...], named_exprs: dict[str, Aggregate]
) -> list[Aggregate]:
    specs: list[Aggregate] = []
    for expr in exprs:
        if not isinstance(expr, Aggregate):
            raise TypeError(f"expected Aggregate, got {type(expr).__name__}")
        specs.append(expr)
    for alias, expr in named_exprs.items():
        if not isinstance(expr, Aggregate):
            raise TypeError(f"expected Aggregate, got {type(expr).__name__}")
        specs.append(dataclasses.replace(expr, alias=alias))
    if not specs:
        raise FieldError("aggregate requires at least one Aggregate expression")
    return specs


def _validate_one_aggregate(model: type[Model], spec: Aggregate, dialect: str) -> None:
    if spec.column is None:
        if spec.func != "count":
            raise FieldError(f"{spec.func} requires a column name")
        return
    model.check_field(spec.column)
    encryption.refuse_encrypted(model, spec.column, "aggregated")
    ft = model.__field_types__[spec.column]
    if spec.distinct and dialect == "sqlite" and ft.kind == "decimal":
        raise FieldError(
            f"{spec.column} is a Decimal column stored as text on SQLite: a "
            "distinct count would tell 1 from 1.0; use PostgreSQL or MySQL"
        )
    if spec.func not in ("sum", "avg"):
        return
    if ft.kind not in ("int", "float", "decimal") or ft.enum_class is not None:
        raise FieldError(
            f"{spec.func}({spec.column!r}) requires an int, float or Decimal column"
        )
    if dialect == "sqlite" and ft.kind == "decimal":
        raise FieldError(
            f"{spec.column} is a Decimal column stored as text on SQLite: "
            f"{spec.func} is not supported there; use PostgreSQL or MySQL"
        )


def _validate_aggregate_specs(
    model: type[Model],
    groups: tuple[_GroupKey, ...],
    specs: list[Aggregate],
    order: tuple[tuple[str, bool], ...],
    dialect: str,
) -> None:
    for group in groups:
        if group.zone_name is not None and dialect != "postgres":
            raise FieldError(
                f"timezone {group.zone_name!r} is not supported on {dialect}; "
                "only PostgreSQL supports non-UTC truncation"
            )
    keys = {group.alias for group in groups}
    aliases: set[str] = set()
    for spec in specs:
        alias = spec.default_alias()
        if alias in aliases:
            raise FieldError(f"duplicate aggregate alias {alias!r}")
        if alias in keys:
            raise FieldError(f"aggregate alias {alias!r} is also a group_by key")
        aliases.add(alias)
        _validate_one_aggregate(model, spec, dialect)
    allowed_order = keys | aliases
    for name, _ in order:
        if name not in allowed_order:
            model.check_field(name)
            encryption.refuse_encrypted(model, name, "ordered by")


def _coerce_column_value(model: type[Model], column: str, value: Any) -> Any:
    if value is None:
        return None
    if column in model.__timestamp_columns__ and isinstance(value, str):
        return core.read_stored_timestamp(value)
    if (reader_entry := model.__column_readers__.get(column)) is not None:
        return reader_entry[1](value)
    return value


def _coerce_group_value(group: _GroupKey, value: Any) -> Any:
    if group.trunc == "day":
        return None if value is None else date.fromisoformat(value)
    if group.trunc == "hour":
        if value is None:
            return None
        return datetime.fromisoformat(value).replace(tzinfo=group.tz or UTC, fold=0)
    return _coerce_column_value(group.model, group.column, value)


def _coerce_sum(kind: str, value: Any) -> int | float | Decimal:
    if kind == "int":
        return int(value)
    if kind == "decimal":
        return Decimal(str(value))
    return float(value)


def _coerce_aggregate_value(model: type[Model], spec: Aggregate, value: Any) -> Any:
    if value is None:
        return 0 if spec.func == "count" else None
    if spec.func == "count":
        return int(value)
    if spec.column is None:
        return value
    ft = model.__field_types__[spec.column]
    if spec.func == "avg":
        result: Any = Decimal(str(value)) if ft.kind == "decimal" else float(value)
    elif spec.func == "sum":
        result = _coerce_sum(ft.kind, value)
    else:
        result = _coerce_column_value(model, spec.column, value)
    return result


def _coerce_aggregate_row(
    model: type[Model],
    groups: tuple[_GroupKey, ...],
    specs: list[Aggregate],
    row: Row,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        group.alias: _coerce_group_value(group, row[group.alias]) for group in groups
    }
    for spec in specs:
        alias = spec.default_alias()
        out[alias] = _coerce_aggregate_value(model, spec, row.get(alias))
    return out


def refuse_mysql_json(
    model: type[Model], filters: Iterable[tuple[str, str, list[Any]]]
) -> None:
    """MySQL and MariaDB compare a JSON column with a parameter as text, so a
    ``JsonValue`` comparison there would answer wrongly."""
    for column, op, _ in filters:
        if op in JSON_OPERATORS and column_kind(model, column) == "jsonvalue":
            raise FieldError(
                f"{column} is a JsonValue column: only __isnull is supported on "
                "MySQL and MariaDB"
            )


def refuse_sqlite_decimal(
    model: type[Model],
    filters: Iterable[tuple[str, str, list[Any]]],
    order: Iterable[tuple[str, bool]],
) -> None:
    """SQLite keeps a ``Decimal`` as text, which compares by spelling
    (``12.3`` and ``12.30`` differ) and orders alphabetically: only equality
    is allowed there, and no ordering."""
    for column, op, _ in filters:
        if op not in TEXT_DECIMAL_OPERATORS and column_kind(model, column) == "decimal":
            raise FieldError(
                f"{column} is a Decimal column stored as text on SQLite: "
                f"{op} comparisons are not supported there; use PostgreSQL or MySQL"
            )
    for column, _ in order:
        if column_kind(model, column) == "decimal":
            raise FieldError(
                f"{column} is a Decimal column stored as text on SQLite: "
                "ordering by it is not supported there; use PostgreSQL or MySQL"
            )


class LinkedQuerySet[M: Model](QuerySet[M]):
    """A query with conditions across a many-to-many relation. Plain queries
    never carry them, so they pay nothing for the feature."""

    __slots__ = ("subfilters",)

    def __init__(
        self,
        model: type[M],
        filters: tuple[tuple[str, str, list[Any]], ...] = (),
        order: tuple[tuple[str, bool], ...] | None = None,
        limit_to: int | None = None,
        offset_by: int | None = None,
        loading: Loading = Loading(),
        subfilters: tuple[SubQuery, ...] = (),
    ) -> None:
        super().__init__(model, filters, order, limit_to, offset_by, loading)
        self.subfilters = subfilters

    def derive(  # noqa: PLR0913 - one keyword per queryset slot
        self,
        *,
        filters: Any = _UNSET,
        order: Any = _UNSET,
        limit_to: Any = _UNSET,
        offset_by: Any = _UNSET,
        loading: Any = _UNSET,
        implicit_filter_count: Any = _UNSET,
        lock: Any = _UNSET,
        subfilters: Any = _UNSET,
    ) -> QuerySet[M]:
        query = LinkedQuerySet(
            self.model,
            self.filters if filters is _UNSET else filters,
            self.order if order is _UNSET else order,
            self.limit_to if limit_to is _UNSET else limit_to,
            self.offset_by if offset_by is _UNSET else offset_by,
            self.loading if loading is _UNSET else loading,
            self.subfilters if subfilters is _UNSET else subfilters,
        )
        query.implicit_filter_count = (
            self.implicit_filter_count
            if implicit_filter_count is _UNSET
            else implicit_filter_count
        )
        query.lock = self.lock if lock is _UNSET else lock
        return query

    def compile(
        self,
        kind: str = "select",
        dialect: str = "postgres",
        keyset: tuple[list[tuple[str, bool]], list[Any]] | None = None,
    ) -> tuple[str, list[Any]]:
        self.check_lock(dialect, keyset is not None)
        refuse_unsupported_columns(self.model, self.filters, self.order, dialect)
        for sub in self.subfilters:
            refuse_unsupported_columns(sub.model, sub.checks, (), dialect)
        return core.compile_query(
            kind,
            self.model.__table__,
            columns=list(self.model.__columns__),
            filters=list(self.filters),
            order=list(self.order),
            limit=self.limit_to,
            offset=self.offset_by,
            joins=self.joins(counting=kind == "count"),
            keyset=keyset,
            subfilters=[sub.raw() for sub in self.subfilters],
            dialect=dialect,
            lock=self.lock,
        )


def condition(model: type[Model], key: str, value: Any) -> tuple[str, str, list[Any]]:
    """Parse ``name``, ``name__op`` into ``(column, operator, values)``."""
    name, _, suffix = key.rpartition(SEPARATOR)
    if not name or suffix not in OPERATORS:
        name, suffix = key, "eq"
    model.check_field(name)
    if suffix == "isnull":
        return name, "isnull" if value else "notnull", []
    encryption.refuse_encrypted(model, name, "compared with a value")
    if model.__field_types__[name].kind == "jsonvalue":
        return json_condition(model, key, name, suffix, value)
    if value is None:
        if suffix not in {"eq", "ne"}:
            raise FieldError(f"{key} cannot compare with None")
        return name, "isnull" if suffix == "eq" else "notnull", []
    values = condition_values(key, suffix, value)
    if suffix == "not_in":
        refuse_null_member(key, values)
    if model.__field_types__[name].kind == "decimal":
        if suffix in TEXT_MATCHES:
            raise FieldError(f"{key}: {suffix} does not apply to a Decimal column")
        values = [decimal_value(model, name, item) for item in values]
    return name, suffix, values


JSON_OPERATORS = frozenset({"eq", "ne", "in", "not_in"})


def json_condition(
    model: type[Model], key: str, name: str, suffix: str, value: Any
) -> tuple[str, str, list[Any]]:
    """A filter on a ``JsonValue`` column: whole values compared as JSON.
    ``None`` means SQL NULL on an optional column and JSON ``null`` otherwise."""
    if suffix not in JSON_OPERATORS:
        raise FieldError(f"{key}: {suffix} does not apply to a JsonValue column")
    stores_null = name in model.__json_null_columns__
    if value is None and (suffix == "not_in" or not stores_null):
        if suffix in MEMBERSHIP:
            raise FieldError(f"{key} cannot compare with None")
        return name, "isnull" if suffix == "eq" else "notnull", []
    values = [value] if value is None else condition_values(key, suffix, value)
    if suffix == "not_in" and not stores_null:
        refuse_null_member(key, values)
    return name, suffix, [json_operand(key, item, stores_null) for item in values]


def json_operand(key: str, value: Any, stores_null: bool) -> Any:
    """One compared value as a JSON parameter; ``None`` inside ``__in`` of an
    optional column stays SQL NULL, which matches nothing."""
    if value is None and not stores_null:
        return None
    if fault := core.json_value_fault(value, key):
        raise FieldError(f"{fault[0]}: {fault[2]}")
    return core.JsonParam(value)


def condition_values(key: str, suffix: str, value: Any) -> list[Any]:
    """The values one filter compares with: ``__in`` and ``__not_in`` take a
    collection, never a string, which would be split into its characters."""
    if suffix not in MEMBERSHIP:
        return [value]
    if isinstance(value, str | bytes):
        raise FieldError(f"{key} needs a list of values, not a string")
    return list(value)


def refuse_null_member(key: str, values: list[Any]) -> None:
    if any(item is None for item in values):
        field_name = key.removesuffix(f"{SEPARATOR}not_in")
        raise FieldError(
            f"{key} cannot hold None: NOT IN with NULL matches no row; combine "
            f"with {field_name}__isnull"
        )


Filter = tuple[str, str, list[Any]]


def write_statement(  # noqa: PLR0913 - one keyword per write compilation slot
    model: type[Model],
    kind: str,
    assignments: list[tuple[str, Any]],
    filters: list[Filter],
    *,
    returning: bool,
    dialect: str,
    offsets: Mapping[str, Delta] | None = None,
    subfilters: list[core._RawSub] | None = None,
) -> tuple[str, list[Any]]:
    """An INSERT or UPDATE that returns every column when ``returning`` is set
    and the dialect supports it, and nothing otherwise. ``offsets`` are the
    columns an UPDATE computes from the stored row."""
    reads = returning and dialect not in NO_RETURNING
    offsets = offsets or {}
    if kind == "update":
        assigned = dict(assignments)
        for track in model.__status_tracks__:
            written = track.field in assigned or track.field in offsets
            if written and track.changed_at not in assigned:
                assigned[track.changed_at] = _read_utc(track.clock or model.__clock__)
        assignments = list(assigned.items())
    if model.__hashed_columns__:
        assignments = encryption.derive_hashes(model, assignments)
    if model.__encrypted_columns__:
        assignments = encryption.seal_assignments(model, assignments)
    if model.__json_columns__:
        assignments = json_assignments(model, assignments)
    refuse_unsupported_columns(model, filters, (), dialect)
    return core.compile_query(
        kind,
        model.__table__,
        assignments=assignments,
        filters=filters,
        returning=list(model.__columns__) if reads else [],
        subfilters=subfilters,
        dialect=dialect,
        offsets=[
            (target, delta.column, delta.sign == "-", delta.amount)
            for target, delta in offsets.items()
        ],
    )


def json_assignments(
    model: type[Model], assignments: list[tuple[str, Any]]
) -> list[tuple[str, Any]]:
    """The values written to JSON columns as JSON parameters. ``None`` is SQL
    NULL, except on a ``JsonValue`` column where it is JSON ``null``."""
    columns = frozenset(model.__json_columns__)
    return [
        (
            column,
            core.JsonParam(value)
            if column in columns
            and (value is not None or column in model.__json_null_columns__)
            and not isinstance(value, core.JsonParam)
            else value,
        )
        for column, value in assignments
    ]


def tracked_values(model: type[Model], values: dict[str, Any]) -> dict[str, Any]:
    """Add the changed-at values for status fields present in a bulk update."""
    tracked = dict(values)
    for item in model.__status_tracks__:
        if item.field in tracked and item.changed_at not in tracked:
            tracked[item.changed_at] = _read_utc(item.clock or model.__clock__)
    return tracked


def update_values(
    model: type[Model], values: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Delta]]:
    """What a queryset update writes: the checked plain values, the timestamps
    among them, and the checked expressions."""
    deltas: dict[str, Delta] = {}
    if has_expressions(values.values()):
        values, deltas = split_deltas(model, values, current_database().dialect)
    timestamp = model.__updated_at__
    if timestamp is not None:
        values = {**values, timestamp: _read_utc(model.__clock__)}
    tracked = tracked_values(model, {**values, **deltas})
    plain = {name: value for name, value in tracked.items() if name not in deltas}
    return model.validate_values(plain), deltas


def blocked_write(values: Mapping[str, Any]) -> AbstractContextManager[None]:
    """Around the wait of a sync update with expressions: its thread is blocked,
    so the task running it may open the savepoint a row check rolls back."""
    if has_expressions(values.values()):
        return lending_transaction()
    return contextlib.nullcontext()


def checks_rows(
    model: type[Model], deltas: Mapping[str, Delta], database: Database
) -> bool:
    return bool(deltas) and needs_row_check(model, deltas, database.dialect)


async def checked_rows[M: Model](
    model: type[M],
    sql: str,
    params: list[Any],
    filters: list[Filter],
    deltas: Mapping[str, Delta],
    *,
    by_key: bool,
    subfilters: list[core._RawSub] | None = None,
) -> list[M]:
    """Run an update with expressions and check the rows it wrote before it may
    commit. It needs a transaction or savepoint of its own: without one, a
    caller that caught the error would still commit the refused values."""
    database = current_database()
    active = database.active()
    if active is not None and not may_nest(active):
        raise DatabaseError(
            f"F(...) on {model.__name__} checks the new rows in a savepoint, and "
            "this task cannot open one in a transaction another task owns; "
            "update from the owning task, or with the sync update methods"
        )
    async with write_transaction(database):
        rows = await written_rows(
            model, sql, params, filters, by_key=by_key, subfilters=subfilters
        )
        return [checked_row(model, row, deltas, database.dialect) for row in rows]


def checked_row[M: Model](
    model: type[M], row: Row, targets: Iterable[str], dialect: str
) -> M:
    if dialect == "sqlite":
        refuse_overflow(model, row, targets)
    instance = model.from_row(row)
    model.validate_values({name: getattr(instance, name) for name in targets})
    return instance


def refuse_overflow(model: type[Model], row: Row, targets: Iterable[str]) -> None:
    """SQLite turns an integer that overflows into a float instead of failing."""
    for name in targets:
        if model.__field_types__[name].kind == "int" and type(row[name]) is float:
            error = DatabaseError("integer out of range")
            error.sqlstate = "22003"
            error.constraint = error.table = None
            raise error


def write_transaction(database: Database) -> AbstractAsyncContextManager[Any]:
    """The transaction a write runs in: a savepoint when one is open and this
    task may nest in it (its owner, or the write of a ``def`` model hook). When
    it belongs to another task (a sync handler's ``run_sync`` writes from a
    helper task while its owner waits), that transaction already rolls
    everything back on an error, so none is nested."""
    active = database.active()
    if active is None:
        return database.atomic()
    if not may_nest(active):
        return contextlib.nullcontext()
    return database.atomic(shared=True)


async def written_rows(
    model: type[Model],
    sql: str,
    params: list[Any],
    filters: list[Filter],
    *,
    by_key: bool = False,
    subfilters: list[core._RawSub] | None = None,
) -> list[Row]:
    """The stored rows after a write compiled by ``write_statement``. MySQL and
    MariaDB have no RETURNING: the rows are selected on the same transaction
    connection so the return value remains stable. With ``by_key`` the matching
    primary keys are locked before the write and read back afterwards, so rows
    that stop matching ``filters`` because of the write are still returned."""
    database = current_database()
    if database.dialect not in NO_RETURNING:
        return await stored_rows(database, sql, params)
    async with write_transaction(database):
        key = model.__primary_key__
        # A key lookup cannot leave its own filter, so it needs no pre-read.
        if by_key and (
            subfilters or any(name != key or op != "eq" for name, op, _ in filters)
        ):
            keys = await locked_keys(
                model, filters, database.dialect, subfilters=subfilters
            )
            if not keys:
                return []
            filters = [(key, "in", keys)]
            subfilters = None
        await database.aexecute(sql, *params)
        rows: list[Row] = []
        for group in read_back_groups(key, filters):
            select_sql, select_params = core.compile_query(
                "select",
                model.__table__,
                columns=list(model.__columns__),
                filters=group,
                subfilters=subfilters,
                dialect=database.dialect,
            )
            rows.extend(await stored_rows(database, select_sql, select_params))
        return rows


def read_back_groups(key: str, filters: list[Filter]) -> list[list[Filter]]:
    """``filters``, or the locked keys split so each statement stays small."""
    if len(filters) != 1 or filters[0][:2] != (key, "in"):
        return [filters]
    keys = filters[0][2]
    return [
        [(key, "in", keys[start : start + IN_CHUNK])]
        for start in range(0, len(keys), IN_CHUNK)
    ]


async def locked_keys(
    model: type[Model],
    filters: list[Filter],
    dialect: str,
    *,
    subfilters: list[core._RawSub] | None = None,
) -> list[Any]:
    """The primary keys ``filters`` match, locked in key order so two writers
    cannot take the same rows in opposite orders, until the transaction ends."""
    key = model.__primary_key__
    sql, params = core.compile_query(
        "select",
        model.__table__,
        columns=[key],
        filters=filters,
        subfilters=subfilters,
        order=[(key, False)],
        dialect=dialect,
        lock="current",
    )
    rows = await current_database().afetch(sql, *params)
    return [row[key] for row in rows]


async def fetch_in(
    model: type[Model], column: str, values: list[Any], *, live_only: bool = False
) -> list[Any]:
    """Rows of ``model`` whose ``column`` is one of ``values`` (chunked so the
    statement stays far below PostgreSQL's parameter limit)."""
    found: list[Model] = []
    for start in range(0, len(values), IN_CHUNK):
        chunk = values[start : start + IN_CHUNK]
        base = model.all() if live_only else QuerySet(model)
        found.extend(await base.filter(**{f"{column}__in": chunk}))
    return found


async def delete_keys(model: type[Model], keys: list[Any]) -> int:
    """Delete the rows whose primary key is in ``keys``, chunked like
    ``fetch_in``; returns how many were deleted."""
    key = model.__primary_key__
    deleted = 0
    for start in range(0, len(keys), IN_CHUNK):
        chunk = keys[start : start + IN_CHUNK]
        deleted += await QuerySet(model).filter(**{f"{key}__in": chunk}).adelete()
    return deleted
