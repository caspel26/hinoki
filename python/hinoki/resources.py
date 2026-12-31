"""Class-based CRUD generation, composable with ordinary API methods."""

from __future__ import annotations

import asyncio
import collections.abc
import contextlib
import copy
import dataclasses
import enum
import functools
import inspect
import operator
import os
import sys
import types
import typing
import warnings
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date
from operator import attrgetter
from typing import Any, ClassVar, Literal, NoReturn, cast
from uuid import UUID

from hinoki.access import Access
from hinoki.api import API
from hinoki.auth import BaseAuth, Caller, Public
from hinoki.blocking import hook_runner
from hinoki.db import StaleRow, locking_exclusively, may_run_again
from hinoki.errors import (
    APIError,
    ErrorDetail,
    FieldError,
    Forbidden,
    InputErrors,
    OwnerOutOfScope,
    RegistrationError,
    ValidationError,
)
from hinoki.fields import UNSET, Unset
from hinoki.fieldtypes import FieldType
from hinoki.filters import FilterSet, Select
from hinoki.handlerhints import called_signature, hints_of, signature_of
from hinoki.http.cors import Cors
from hinoki.http.request import Request
from hinoki.http.response import Response
from hinoki.orm import Model, QuerySet
from hinoki.orm.context import current_database
from hinoki.orm.keyset import CursorRequest, cursor_order, fetch_request, prepare
from hinoki.orm.model import MARK, FieldMeta
from hinoki.orm.queryset import (
    MAX_NAME,
    NO_RETURNING,
    SEPARATOR,
    TEXT_DECIMAL_OPERATORS,
    SubQuery,
    column_kind,
    locked_keys,
)
from hinoki.orm.relations import ALIAS_PREFIX, LinkEnd, Relation
from hinoki.pagination import (
    CursorPage,
    CursorPagination,
    CursorParams,
    ItemsPage,
    LimitOffsetPagination,
    OffsetPage,
    OffsetParams,
    Page,
    PageNumberPagination,
    PageParams,
    Pagination,
)
from hinoki.routing import (
    DECLARED_AT,
    REPEATABLE,
    ActionDefaults,
    Options,
    Route,
    RouteDeclaration,
    check_deprecated,
    check_flag,
    check_input_errors,
    check_tags,
    route_of,
)
from hinoki.runtime.responses import SparseResult
from hinoki.schema import Schema
from hinoki.schema.base import schema_computed_fields, schema_fields
from hinoki.schema.encoding import encode
from hinoki.sources import Deferred
from hinoki.websocket import WebSocketRoute, websocket_of

if typing.TYPE_CHECKING:
    from hinoki.runtime.rowplan import RowWireSelection

__all__ = [
    "AuditEvent",
    "AuditMixin",
    "Crud",
    "CrudAccess",
    "CrudDeclaration",
    "CrudErrors",
    "CrudFailure",
    "OwnedMixin",
    "RowScope",
    "SoftDeleteMixin",
    "TenantMixin",
    "UserLookup",
    "all_rows",
    "caller_id",
    "crud",
    "from_user",
    "lookup_user",
    "own_rows",
    "owned_by",
]

ITEM = "/{item_id}"
GENERATED = "hinoki_generated"
ACTIONS = ("list", "retrieve", "create", "update", "delete")
WRITE_ACTIONS = ("create", "update", "delete")
HOOKS = (
    "get_queryset",
    "filter_queryset",
    "to_schema",
    "resolve_fields",
    "written_queryset",
    "store",
    "change",
    "remove",
    "link_queryset",
)
INTERNAL_HOOKS = ("reload_written",)


class Crud(enum.StrEnum):
    """The generated CRUD action names (each is also its plain string)."""

    LIST = "list"
    RETRIEVE = "retrieve"
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"


CrudAction = Literal["list", "retrieve", "create", "update", "delete"]


def caller_id(user: object) -> NoReturn:
    """Marker for ``identity_key``: the owner value is ``Caller.id``, so the
    caller needs no user object. It is never called."""
    raise TypeError("caller_id is read from the Caller, not called")  # pragma: no cover


@dataclasses.dataclass(frozen=True, slots=True)
class UserAttr:
    """Declarative attribute extractor returned by ``from_user(...)``."""

    attr: str
    _getter: Callable[[Any], Any] = dataclasses.field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if (
            not isinstance(self.attr, str)
            or not self.attr
            or not all(part.isidentifier() for part in self.attr.split("."))
        ):
            raise ValueError(
                f"from_user({self.attr!r}) requires a valid attribute name "
                "or dotted path"
            )
        object.__setattr__(self, "_getter", attrgetter(self.attr))

    def __call__(self, user: Any) -> Any:
        return self._getter(user)


def from_user(attr: str) -> UserAttr:
    """Extract ``attr`` (or a dotted attribute path) from ``Caller.user`` for
    ``crud(..., assign={...})`` or ``identity_key=...``."""
    return UserAttr(attr)


def _is_single_key(model: type[Model], column: str) -> bool:
    """The column alone identifies one row: the primary key or a unique column."""
    if column == model.__primary_key__:
        return True
    return any(
        item.name == column and item.metadata.get(MARK, FieldMeta()).unique
        for item in dataclasses.fields(cast("Any", model))
    )


@dataclasses.dataclass(frozen=True, slots=True)
class UserLookup[M: Model]:
    """The resolver ``lookup_user(...)`` returns: the row of ``model`` whose
    unique ``column`` equals ``Caller.id`` (or the verified claim ``claim``)."""

    model: type[M]
    column: str
    claim: str | None = None

    def __post_init__(self) -> None:
        model = self.model
        if not (isinstance(model, type) and issubclass(model, Model)):
            raise RegistrationError("lookup_user model must be a Model subclass")
        if model.__abstract__:
            raise RegistrationError(
                f"{model.__name__} is abstract; lookup_user requires a concrete Model"
            )
        field_type = model.__field_types__.get(self.column)
        if field_type is None:
            raise RegistrationError(
                f"{model.__name__} has no column {self.column!r} for lookup_user"
            )
        if field_type.kind not in {"str", "int", "uuid"}:
            raise RegistrationError(
                f"lookup_user({model.__name__}, {self.column!r}) needs a text, "
                "integer or uuid column"
            )
        if not _is_single_key(model, self.column):
            raise RegistrationError(
                f"lookup_user({model.__name__}, {self.column!r}) needs the primary "
                "key or a unique column, so one subject maps to at most one row"
            )
        if self.claim is not None and not (self.claim and isinstance(self.claim, str)):
            raise RegistrationError("lookup_user claim must be a non-empty string")

    async def __call__(self, caller: Caller[Any]) -> M | None:
        raw = caller.id if self.claim is None else caller.claims.get(self.claim)
        kind = self.model.__field_types__[self.column].kind
        if kind == "int":
            raw = _canonical_int(raw)
        elif kind == "uuid" and isinstance(raw, str):
            raw = _canonical_uuid(raw)
        value = _coerce_scope_value(kind, raw)
        if value is None:
            return None
        return await self.model.aget_or_none(**{self.column: value})


_INT64_DIGITS = 19  # len(str(2**63 - 1))


def _canonical_int(raw: Any) -> Any:
    """``raw`` as an integer when it is one, or spells one in its single
    canonical form (no sign, no leading zeros, ASCII digits), and fits a signed
    64-bit column; ``None`` when it does not. Other values pass through."""
    if isinstance(raw, str):
        if not (raw.isascii() and raw.isdecimal()) or len(raw) > _INT64_DIGITS:
            return None
        number = int(raw)
        return number if str(number) == raw and number < 2**63 else None
    if type(raw) is int and not -(2**63) <= raw < 2**63:
        return None
    return raw


def _canonical_uuid(raw: str) -> UUID | None:
    """The UUID ``raw`` spells in its canonical hyphenated form (any case), so
    one row has one subject string."""
    try:
        parsed = UUID(raw)
    except ValueError:
        return None
    return parsed if str(parsed) == raw.lower() else None


def lookup_user[M: Model](
    model: type[M], column: str, *, claim: str | None = None
) -> UserLookup[M]:
    """A resolver for ``Access(user=...)``: the row of ``model`` whose unique
    ``column`` equals ``Caller.id``, or the verified claim ``claim``. A caller
    with no such row has no user (``403 unknown_user``)."""
    return UserLookup(model, column, claim)


def _resolved_type(annotation: Any) -> Any:
    """What a resolver's return annotation promises: the user type, without
    ``None`` and without the ``Awaitable`` of a plain ``def`` returning one."""
    if typing.get_origin(annotation) in (
        collections.abc.Awaitable,
        collections.abc.Coroutine,
    ):
        annotation = typing.get_args(annotation)[-1]
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        rest = [arg for arg in typing.get_args(annotation) if arg is not type(None)]
        return functools.reduce(operator.or_, rest) if rest else Any
    return annotation


def access_user_type(policy: Access) -> Any:
    """The user type ``Caller.user`` has under ``policy``: the resolver's when
    it declares one, else the provider's ``T``."""
    resolver = policy.user
    if resolver is None:
        return _auth_user_type(policy.auth)
    if isinstance(resolver, UserLookup):
        return resolver.model
    function = (
        resolver
        if isinstance(resolver, types.FunctionType | types.MethodType)
        else type(resolver).__call__
    )
    try:
        annotation = typing.get_type_hints(function).get("return", Any)
    except (NameError, TypeError):
        return Any
    return _resolved_type(annotation)


def _coerce_scope_value(kind: str, raw: Any) -> Any:
    coercers: dict[str, Callable[[Any], Any]] = {
        "str": lambda val: val if isinstance(val, str) and val else None,
        "int": lambda val: val if type(val) is int else None,
        "uuid": _coerce_uuid_scope,
        "bool": lambda val: val if type(val) is bool else None,
    }
    if raw is None:
        return None
    coerce = coercers.get(kind)
    return coerce(raw) if coerce is not None else raw


def _coerce_uuid_scope(raw: Any) -> UUID | None:
    resolved: UUID | None = raw if isinstance(raw, UUID) else None
    if resolved is None and isinstance(raw, str):
        with contextlib.suppress(ValueError):
            resolved = UUID(raw)
    return resolved


MAX_SCOPE_HOPS = 2
SCOPE_COLUMN_KINDS = frozenset({"str", "int", "uuid", "bool"})


def _resolve_scope_hop(
    root: type[Model], current: type[Model], path: str, hop: str
) -> Relation:
    if hop in current.__links__:
        raise RegistrationError(
            f"{root.__name__}: RowScope path {path!r} cannot cross many-to-many "
            f"relation {hop!r} on {current.__name__}; only forward foreign-key "
            "or one-to-one relations are allowed"
        )
    rel = current.__relations__.get(hop)
    if rel is None:
        raise RegistrationError(
            f"{root.__name__}: RowScope path {path!r}: {current.__name__} "
            f"has no relation {hop!r}"
        )
    if not rel.forward:
        raise RegistrationError(
            f"{root.__name__}: RowScope path {path!r} cannot cross reverse "
            f"relation {hop!r} on {current.__name__}; only forward foreign-key "
            "or one-to-one relations are allowed"
        )
    if rel.model.__abstract__:
        raise RegistrationError(
            f"{root.__name__}: RowScope path {path!r} references abstract "
            f"model {rel.model.__name__}"
        )
    return rel


def _resolve_scope_path(
    model: type[Model], column: str
) -> tuple[tuple[Relation, ...], type[Model], str, FieldType]:
    """Validate a direct column or forward relation path (at most 2 hops) for
    ``RowScope`` and return ``(hops, target_model, target_column, field_type)``."""
    if not isinstance(column, str) or not column:
        raise RegistrationError(
            f"{model.__name__}: invalid RowScope column path {column!r}"
        )
    parts = column.split(SEPARATOR)
    if any(not part for part in parts):
        raise RegistrationError(
            f"{model.__name__}: invalid RowScope column path {column!r}"
        )
    if len(parts) == 1:
        field_type = model.__field_types__.get(column)
        if field_type is None:
            raise RegistrationError(
                f"{model.__name__} has no column {column!r} for RowScope"
            )
        return (), model, column, field_type
    if len(parts) - 1 > MAX_SCOPE_HOPS:
        raise RegistrationError(
            f"{model.__name__}: RowScope path {column!r} exceeds the maximum "
            f"of {MAX_SCOPE_HOPS} relation hops"
        )
    cur = model
    rels: list[Relation] = []
    for hop in parts[:-1]:
        rel = _resolve_scope_hop(model, cur, column, hop)
        rels.append(rel)
        cur = rel.model
    if len(rels) == MAX_SCOPE_HOPS and len(f"{ALIAS_PREFIX}{rels[1].name}") > MAX_NAME:
        raise RegistrationError(
            f"{model.__name__}: RowScope path {column!r} join alias exceeds "
            f"{MAX_NAME} characters"
        )
    leaf = parts[-1]
    field_type = cur.__field_types__.get(leaf)
    if field_type is None:
        raise RegistrationError(
            f"{model.__name__}: RowScope path {column!r}: {cur.__name__} "
            f"has no column {leaf!r}"
        )
    return tuple(rels), cur, leaf, field_type


@dataclasses.dataclass(frozen=True, slots=True)
class RowScope[M: Model, U]:
    """Declarative mandatory row boundary for CRUD, manual actions, and links.

    ``column`` may be a direct column of ``model`` or a ``__``-separated path
    across one or two forward relations (foreign-key or one-to-one), for
    example ``"remote__user_id"`` or ``"remote__workspace__user_id"``.

    Instantiate via :meth:`by`, :meth:`by_claim`, or :meth:`by_caller`.
    """

    model: type[M]
    column: str
    _source: Literal["user", "claim", "caller"]
    _key: UserAttr | Callable[[U], Any] | str | None = None
    _hops: tuple[Relation, ...] = dataclasses.field(
        init=False, repr=False, compare=False
    )
    _target_model: type[Model] = dataclasses.field(
        init=False, repr=False, compare=False
    )
    _target_column: str = dataclasses.field(init=False, repr=False, compare=False)
    _target_kind: str = dataclasses.field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not (isinstance(self.model, type) and issubclass(self.model, Model)):
            raise RegistrationError("RowScope model must be a Model subclass")
        if self.model.__abstract__:
            raise RegistrationError(
                f"{self.model.__name__} is abstract; RowScope requires a concrete Model"
            )
        hops, target_model, target_column, field_type = _resolve_scope_path(
            self.model, self.column
        )
        if field_type.kind not in SCOPE_COLUMN_KINDS:
            raise RegistrationError(
                f"RowScope({self.model.__name__}, {self.column!r}) requires a "
                f"text, integer, uuid, or boolean column, got {field_type.kind}"
            )
        sealed = target_model.__encrypted_columns__ | target_model.__hashed_columns__
        if target_column in sealed:
            raise RegistrationError(
                f"RowScope({self.model.__name__}, {self.column!r}) names an "
                "encrypted or hash column, which cannot be compared with a caller"
            )
        if self._source == "caller" and field_type.kind != "str":
            raise RegistrationError(
                f"RowScope.by_caller({self.model.__name__}, {self.column!r}) "
                "requires a text column"
            )
        if self._source == "claim" and (
            not isinstance(self._key, str) or not self._key
        ):
            raise RegistrationError(
                "RowScope.by_claim claim name must be a non-empty string"
            )
        if self._source == "user" and not callable(self._key):
            raise RegistrationError(
                "RowScope.by requires a callable key or from_user(...)"
            )
        object.__setattr__(self, "_hops", hops)
        object.__setattr__(self, "_target_model", target_model)
        object.__setattr__(self, "_target_column", target_column)
        object.__setattr__(self, "_target_kind", field_type.kind)

    @property
    def is_relation_path(self) -> bool:
        """True when this scope traverses one or two forward relations."""
        return bool(self._hops)

    @property
    def fk_column(self) -> str | None:
        """The local foreign-key column of the first hop, or ``None`` for a
        direct column scope."""
        return self._hops[0].column if self._hops else None

    @classmethod
    def by(
        cls,
        model: type[M],
        column: str,
        key: UserAttr | Callable[[U], Any],
    ) -> RowScope[M, U]:
        """Scope rows of ``model`` by ``column == key(caller.user)``."""
        return cls(model=model, column=column, _source="user", _key=key)

    @classmethod
    def by_claim(cls, model: type[M], column: str, claim: str) -> RowScope[M, Any]:
        """Scope rows of ``model`` by ``column == caller.claims[claim]``."""
        return cls(model=model, column=column, _source="claim", _key=claim)

    @classmethod
    def by_caller(cls, model: type[M], column: str) -> RowScope[M, Any]:
        """Scope rows of ``model`` by ``column == caller.id``."""
        return cls(model=model, column=column, _source="caller", _key=None)

    def value_for(self, caller: Caller[U] | None) -> Any:
        """Resolve and validate the mandatory scope value for ``caller``."""
        if caller is None:
            raise Forbidden("You cannot access this item.")
        if self._source == "caller":
            raw: Any = caller.id
        elif self._source == "claim":
            raw = caller.claims.get(cast(str, self._key))
        else:
            if caller.user is None:
                raise Forbidden("You cannot access this item.")
            raw = cast(Callable[[U], Any], self._key)(caller.user)
        value = _coerce_scope_value(self._target_kind, raw)
        if value is None:
            raise Forbidden("You cannot access this item.")
        return value

    def _subquery(self, value: Any) -> SubQuery:
        first = self._hops[0]
        filters: list[tuple[str, str, list[Any]]] = []
        if first.model.__soft_delete__ is not None:
            filters.append((first.model.__soft_delete__, "isnull", []))
        if len(self._hops) == 1:
            joins: tuple[
                tuple[str, str, str, str, bool, list[str], str | None], ...
            ] = ()
            leaf_filter = (self._target_column, "eq", [value])
        else:
            second = self._hops[1]
            alias = f"{ALIAS_PREFIX}{second.name}"
            joins = (
                (
                    second.model.__table__,
                    alias,
                    second.column,
                    second.model.__primary_key__,
                    True,
                    [],
                    second.model.__soft_delete__,
                ),
            )
            leaf_filter = (f"{alias}.{self._target_column}", "eq", [value])
        filters.append(leaf_filter)
        return SubQuery(
            first.column,
            False,
            first.model.__table__,
            first.model.__primary_key__,
            first.model,
            joins,
            tuple(filters),
            (leaf_filter,),
            is_scope=True,
        )

    @property
    def parent_model(self) -> type[Model]:
        """The model the scoped foreign key of a relation path points at."""
        return self._hops[0].model

    async def target_in_scope(self, fk_value: Any, caller: Caller[U] | None) -> bool:
        """Return whether ``fk_value`` identifies a live related row inside
        this relation-path scope for ``caller``."""
        found = self._target(fk_value, caller)
        # Read first without a lock: another's parent is refused untouched.
        if found is None or not await found.aexists():
            return False
        dialect = current_database().dialect
        if dialect in NO_RETURNING:
            try:
                await found.check_committed(dialect, "share")
            except self.parent_model.NotFound:
                return False
        return True

    async def target_visible(self, fk_value: Any, caller: Caller[U] | None) -> bool:
        """``target_in_scope`` without the lock of a MySQL current read."""
        found = self._target(fk_value, caller)
        return found is not None and await found.aexists()

    def _target(self, fk_value: Any, caller: Caller[U] | None) -> QuerySet[Any] | None:
        value = self.value_for(caller)
        if fk_value is None:
            return None
        first = self._hops[0]
        lookup = (
            self._target_column
            if len(self._hops) == 1
            else f"{self._hops[1].name}{SEPARATOR}{self._target_column}"
        )
        return first.model.all().filter(
            **{first.model.__primary_key__: fk_value, lookup: value}
        )

    def apply(self, query: QuerySet[M], caller: Caller[U] | None) -> QuerySet[M]:
        """AND the mandatory row scope onto ``query`` for ``caller``."""
        if not isinstance(query, QuerySet) or query.model is not self.model:
            got = getattr(
                getattr(query, "model", None), "__name__", type(query).__name__
            )
            raise RegistrationError(
                f"RowScope({self.model.__name__}, {self.column!r}) expected a "
                f"{self.model.__name__} QuerySet, got {got}"
            )
        value = self.value_for(caller)
        if self._hops:
            return query.with_subfilters((self._subquery(value),))
        return query.filter(**{self.column: value})

    def for_caller(self, caller: Caller[U] | None) -> QuerySet[M]:
        """Return ``model.all()`` filtered by this scope for ``caller``."""
        return self.apply(self.model.all(), caller)


def owned_by[M: Model](
    model: type[M],
    column: str,
    *,
    claim: str | None = None,
    key: UserAttr | Callable[[Any], Any] | None = None,
) -> RowScope[M, Any]:
    """The rows of ``model`` whose ``column`` (or forward relation path, up to
    two hops, such as ``"remote__user_id"``) holds the calling principal.

    A preset that picks the :class:`RowScope` constructor and adds no
    enforcement of its own. By default the owner is ``Caller.id``
    (:meth:`RowScope.by_caller`); ``claim="uid"`` uses a verified claim
    (:meth:`RowScope.by_claim`); ``key=from_user("id")`` uses an attribute of
    ``Caller.user`` (:meth:`RowScope.by`), for an owner column that references
    the application's user. Pass it to ``crud(scope=...)``, to ``links=`` or to
    a handwritten action through ``for_caller``."""
    if claim is not None and key is not None:
        raise RegistrationError("owned_by takes claim= or key=, not both")
    if key is not None:
        return RowScope.by(model, column, key)
    if claim is not None:
        return RowScope.by_claim(model, column, claim)
    if isinstance(model, type) and issubclass(model, Model) and not model.__abstract__:
        _, _, _, field_type = _resolve_scope_path(model, column)
        if field_type.kind in SCOPE_COLUMN_KINDS and field_type.kind != "str":
            raise RegistrationError(
                f"owned_by({model.__name__}, {column!r}): a Caller.id is text, "
                f"but the column is {field_type.kind}; for a column that "
                'references your user model pass key=from_user("id") with '
                "Access(user=lookup_user(...))"
            )
    return RowScope.by_caller(model, column)


OWNER_ATTRS = ("owner_column", "owner_claim", "owner_key")


class OwnedMixin(API):
    """Rows owned by the caller: a mixin that states the row scope of a
    ``@crud`` class by attributes instead of ``crud(scope=...)``.

    ``owner_column`` names the column (or forward relation path); ``owner_claim``
    or ``owner_key`` pick the owner as :func:`owned_by` does. The scope is the
    one ``owned_by`` builds, so reads, writes and deletes follow the single
    :class:`RowScope` implementation; the mixin adds no hook. A project mixin
    that sets these attributes shares its convention between resources, and a
    class overrides them by declaring them again. ``crud(scope=...)`` next to
    this mixin is a ``RegistrationError``: a resource has one scope.
    """

    owner_column: ClassVar[str]
    owner_claim: ClassVar[str | None] = None
    owner_key: ClassVar[UserAttr | Callable[[Any], Any] | None] = None

    if typing.TYPE_CHECKING:
        # supplied by the generated CRUD class; declared for type checkers
        async def scoped_rows(self, principal: Any = None) -> QuerySet[Any]: ...

        async def scoped_row(self, item_id: Any, principal: Any = None) -> Any: ...

    @classmethod
    def owner_scope(cls, model: type[Model]) -> RowScope[Any, Any]:
        column = getattr(cls, "owner_column", None)
        if not isinstance(column, str) or not column:
            raise RegistrationError(
                f"{cls.__name__}: OwnedMixin needs owner_column = '<column>'"
            )
        return owned_by(model, column, claim=cls.owner_claim, key=cls.owner_key)


class TenantMixin(OwnedMixin):
    """Rows of the caller's tenant: :class:`OwnedMixin` whose owner is a verified
    claim, ``tenant`` by default, compared with ``owner_column`` (``tenant_id``
    by default). It is the same row scope, so reads, writes and deletes of other
    tenants answer 404; redeclare ``owner_column`` or ``owner_claim`` to name
    another column or claim."""

    owner_column: ClassVar[str] = "tenant_id"
    owner_claim: ClassVar[str | None] = "tenant"


@dataclasses.dataclass(frozen=True, slots=True)
class AuditEvent:
    """One mutation: its ``action`` (``create``, ``update``, ``delete`` or
    ``restore``), the ``model`` name, the row ``key``, the ``actor`` (the
    caller's id) and the ``phase`` it is reported in: ``in_transaction`` (it
    rolls back with the write) or ``after_commit`` (the write is durable)."""

    action: str
    model: str
    key: Any
    actor: str | None
    phase: str


class AuditMixin(API):
    """Mutation audit for a ``@crud`` class, with the transaction semantics in
    the method name.

    ``audit`` runs inside the write's transaction after the write: if it raises,
    the write rolls back, so use it for records that must exist with the data.
    ``audit_after_commit`` runs once the transaction commits and cannot undo
    it: use it for notifications; a failure is logged. Neither runs when the
    write fails. Both default to doing nothing; override the one you need.
    """

    async def audit(self, event: AuditEvent) -> None:
        """Called inside the transaction; raising rolls the write back."""

    async def audit_after_commit(self, event: AuditEvent) -> None:
        """Called after the commit; the write is already durable."""


async def record_audit(self: Any, action: str, item: Any, principal: Any) -> None:
    if not isinstance(self, AuditMixin):
        return
    model = cast(Any, self).resource.model
    key = getattr(item, model.__primary_key__)
    actor = getattr(principal, "id", None)
    await self.audit(AuditEvent(action, model.__name__, key, actor, "in_transaction"))
    after = AuditEvent(action, model.__name__, key, actor, "after_commit")
    current_database().after_commit(lambda: self.audit_after_commit(after))


def audit_providers(cls: type) -> dict[str, type] | None:
    """The class that supplies ``audit`` and ``audit_after_commit`` (the mixin
    itself when the method is not overridden), or None without the mixin."""
    if not issubclass(cls, AuditMixin):
        return None
    return {
        name: next(c for c in cls.__mro__ if name in vars(c))
        for name in ("audit", "audit_after_commit")
    }


class SoftDeleteMixin(API):
    """Restore for a soft-delete model: a mixin that adds the ``restore`` action
    (``POST /{item_id}/restore``) to a ``@crud`` class.

    The model (``@db.soft_delete()``) already hides deleted rows and the
    generated ``delete`` marks them. ``restore`` reads the deleted rows of
    ``get_queryset`` narrowed by the row scope and the ``owner=`` column, so a
    row outside them answers 404, then calls ``arestore()`` in the route's
    transaction and answers the ``read`` schema through ``to_schema``. It needs
    the ``update`` access (restoring is a change); a class that declares its own
    ``restore`` replaces it. A model that is not a soft-delete model is a
    ``RegistrationError``.
    """


def check_restore_access(config: _CrudConfig) -> None:
    """``restore`` is a write under the ``update`` access, whether or not the
    resource generates an update action."""
    if config.access_for("update") is not None:
        return
    name = config.model.__name__
    if config.public_reason_for("update") is None and not config.public_writes:
        raise RegistrationError(
            f"{name}: restore needs an update access (CrudAccess(update=...)) "
            "or public_writes=True"
        )
    if config.assigned():
        raise RegistrationError(f"{name}: owner/assign need an access policy")


def check_soft_delete(cls: type, config: _CrudConfig) -> None:
    if not issubclass(cls, SoftDeleteMixin):
        return
    if config.model.__soft_delete__ is None:
        raise RegistrationError(
            f"{cls.__name__}: SoftDeleteMixin needs a soft-delete model; "
            f"{config.model.__name__} is not declared with @db.soft_delete()"
        )


def apply_ownership(config: _CrudConfig, cls: type) -> _CrudConfig:
    """``config`` with the row scope an :class:`OwnedMixin` base declares."""
    if not issubclass(cls, OwnedMixin):
        return config
    check_declaration_conflicts(cls, OWNER_ATTRS, "owner attribute")
    if config.row_scope is not None:
        raise RegistrationError(
            f"{cls.__name__}: crud(scope=...) and OwnedMixin both set the row "
            "scope; keep one"
        )
    return dataclasses.replace(config, row_scope=cls.owner_scope(config.model))


def owner_providers(cls: type) -> dict[str, type]:
    """The class that supplies each owner attribute of an ``OwnedMixin`` class."""
    if not issubclass(cls, OwnedMixin):
        return {}
    found: dict[str, type] = {}
    for attr in OWNER_ATTRS:
        declared = hook_declarations(cls, attr)  # type: ignore[arg-type]
        if declared:
            found[attr] = declared[0]
    return found


HOOK_CALLER_INDEX: dict[str, int] = {
    "get_queryset": 0,
    "filter_queryset": 2,
    "written_queryset": 0,
    "store": 1,
    "change": 3,
    "remove": 2,
}
HOOK_ACTIONS: dict[str, tuple[str, ...]] = {
    "get_queryset": ("list", "retrieve", "update", "delete"),
    "filter_queryset": ("list",),
    "written_queryset": ("create", "update"),
    "store": ("create",),
    "change": ("update",),
    "remove": ("delete",),
}


def _type_name(annotation: Any) -> str:
    return str(getattr(annotation, "__name__", annotation))


def _caller_annotation_info(annotation: Any) -> tuple[bool, bool, Any]:
    """Return ``(is_caller, accepts_none, user_type)`` for a hook annotation."""
    if annotation is Caller:
        return True, False, Any
    if typing.get_origin(annotation) is Caller:
        args = typing.get_args(annotation)
        return True, False, args[0] if args else Any
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        args = typing.get_args(annotation)
        has_none = type(None) in args
        non_none = [arg for arg in args if arg is not type(None)]
        if len(non_none) == 1 and (
            non_none[0] is Caller or typing.get_origin(non_none[0]) is Caller
        ):
            caller_args = typing.get_args(non_none[0])
            return True, has_none, caller_args[0] if caller_args else Any
    return False, True, Any


def _auth_user_type(auth: BaseAuth[Any]) -> Any:
    """Resolve the concrete user type ``T`` from a parameterized ``BaseAuth[T]``."""
    for cls in type(auth).__mro__:
        for base in getattr(cls, "__orig_bases__", ()):
            origin = typing.get_origin(base)
            if isinstance(origin, type) and issubclass(origin, BaseAuth):
                args = typing.get_args(base)
                if args and not isinstance(args[0], typing.TypeVar):
                    return args[0]
    return Any


def _concrete_types(annotation: Any) -> tuple[type, ...] | None:
    """Return concrete ``type`` members for assignability checks, or ``None``."""
    if annotation in (Any, object) or isinstance(annotation, typing.TypeVar):
        return None
    if isinstance(annotation, type):
        return (annotation,)
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        args = typing.get_args(annotation)
        if args and all(isinstance(arg, type) and arg is not object for arg in args):
            return tuple(args)
    return None


def _user_type_compatible(provided: Any, expected: Any) -> bool:
    prov = _concrete_types(provided)
    exp = _concrete_types(expected)
    if prov is None or exp is None:
        return True
    return all(any(issubclass(p, e) for e in exp) for p in prov)


def _check_hook_actions(
    cls_name: str,
    hook_name: str,
    config: _CrudConfig,
    active: list[str],
    accepts_none: bool,
    user_type: Any,
) -> None:
    if not accepts_none:
        public = [action for action in active if config.access_for(action) is None]
        if public:
            actions_text = ", ".join(public)
            raise RegistrationError(
                f"{cls_name}.{hook_name} requires a non-None Caller, "
                f"but generated action(s) {actions_text} are public — "
                "add access=... or annotate the parameter as Caller[...] | None"
            )
    for action in active:
        policy = config.access_for(action)
        if policy is None:
            continue
        auth_type = access_user_type(policy)
        if not _user_type_compatible(auth_type, user_type):
            raise RegistrationError(
                f"{cls_name}.{hook_name} expects Caller[{_type_name(user_type)}], "
                f"but action {action!r} authenticates Caller[{_type_name(auth_type)}]"
            )


def _hook_caller_param(
    cls: type[CrudBase], hook_name: str, param_index: int
) -> tuple[inspect.Parameter, Any] | None:
    hook = getattr(cls, hook_name)
    if hook is getattr(CrudBase, hook_name):
        return None
    params = list(signature_of(hook).parameters.values())
    if not isinstance(inspect.getattr_static(cls, hook_name), staticmethod):
        params = params[1:]
    if param_index >= len(params) or params[param_index].kind in (
        inspect.Parameter.VAR_POSITIONAL,
        inspect.Parameter.VAR_KEYWORD,
    ):
        return None
    param = params[param_index]
    try:
        hints = hints_of(hook)
    except (NameError, TypeError):
        return None
    return (param, hints[param.name]) if param.name in hints else None


def _check_hook_caller(
    cls: type[CrudBase], config: _CrudConfig, hook_name: str, param_index: int
) -> None:
    found = _hook_caller_param(cls, hook_name, param_index)
    if found is None:
        return
    param, annotation = found
    is_caller, accepts_none, user_type = _caller_annotation_info(annotation)
    if not is_caller:
        return
    accepts_none = accepts_none or param.default is None
    active = [
        action
        for action in HOOK_ACTIONS[hook_name]
        if action not in config.omit and enabled(config, action)
    ]
    _check_hook_actions(
        cls.__name__, hook_name, config, active, accepts_none, user_type
    )


def hook_declarations(cls: type[CrudBase], name: str) -> list[type]:
    """The classes of ``cls``'s MRO that declare hook ``name``, winner first."""
    return [
        base
        for base in cls.__mro__
        if name in vars(base) and not issubclass(CrudBase, base)
    ]


def hook_providers(cls: type[CrudBase]) -> dict[str, type | None]:
    """The class that supplies each hook (``None``: Hinoki's default)."""
    found: dict[str, type | None] = {}
    for name in HOOKS:
        declared = hook_declarations(cls, name)
        found[name] = declared[0] if declared else None
    return found


def check_declaration_conflicts(cls: type, names: Sequence[str], kind: str) -> None:
    """Two unrelated bases declaring one name would leave the winner to the MRO;
    the decorated class must then declare the name itself."""
    for name in names:
        declared = hook_declarations(cls, name)
        if not declared:
            continue
        winner = declared[0]
        rivals = [base for base in declared[1:] if not issubclass(winner, base)]
        if rivals:
            listed = ", ".join(base.__qualname__ for base in (winner, *rivals))
            raise RegistrationError(
                f"{cls.__name__}: {kind} {name!r} is declared by {listed}; declare "
                f"{name!r} on {cls.__name__} (call super() to keep one of them)"
            )


def check_hook_conflicts(cls: type[CrudBase]) -> None:
    check_declaration_conflicts(cls, HOOKS, "hook")


HOOK_ARGUMENTS: dict[str, tuple[str, ...]] = {
    "get_queryset": ("principal",),
    "filter_queryset": ("query", "params", "principal"),
    "written_queryset": ("principal",),
    "link_queryset": ("relation", "principal"),
    "resolve_fields": ("item", "fields", "principal"),
    "to_schema": ("item",),
    "store": ("values", "principal"),
    "change": ("item", "scoped", "values", "principal"),
    "remove": ("item", "scoped", "principal"),
}


def _hook_is_called(config: _CrudConfig, name: str) -> bool:
    """A method with a hook's name is one only when an action calls it;
    ``get_queryset`` is also what ``scoped_rows`` calls for handwritten ones."""
    if name == "get_queryset":
        return True
    if name == "link_queryset":
        return bool(config.links)
    actions = HOOK_ACTIONS.get(name, ("list", "retrieve", "create", "update"))
    return any(
        action not in config.omit and enabled(config, action) for action in actions
    )


def check_hook_signatures(cls: type[CrudBase], config: _CrudConfig) -> None:
    """An overridden hook must accept the positional arguments Hinoki passes."""
    for name, arguments in HOOK_ARGUMENTS.items():
        declared = inspect.getattr_static(cls, name)
        if declared is inspect.getattr_static(CrudBase, name):
            continue
        if not _hook_is_called(config, name):
            continue
        # What ``self.name`` gives: functions bind, other callables do not.
        bind = getattr(type(declared), "__get__", None)
        hook = declared if bind is None else bind(declared, object(), cls)
        try:
            signature = called_signature(hook)
        except (TypeError, ValueError):
            continue  # a callable that states no signature
        try:
            signature.bind(*arguments)
        except TypeError:
            raise RegistrationError(
                f"{cls.__name__}.{name} is called as {name}({', '.join(arguments)}), "
                "which its signature does not accept"
            ) from None


def check_hook_callers(cls: type[CrudBase], config: _CrudConfig) -> None:
    """Validate overridden hook ``Caller`` annotations against generated actions."""
    for hook_name, param_index in HOOK_CALLER_INDEX.items():
        _check_hook_caller(cls, config, hook_name, param_index)


_PACKAGE_PREFIXES = (
    os.path.dirname(os.path.abspath(__file__)) + os.sep,
    types.__file__,
)


def _user_stacklevel() -> int:
    """Stack level of the first frame outside the hinoki package.

    Warnings are attributed to user code, so per-module filters and ``-W error``
    tracebacks point at the declaration. ``types.new_class`` is skipped too: it
    sits between ``crud(...)`` and the class creation. Computed by hand because
    ``skip_file_prefixes`` mishandles several prefixes on Python 3.13.
    """
    level = 1
    frame: types.FrameType | None = sys._getframe(1)
    while frame is not None and frame.f_code.co_filename.startswith(_PACKAGE_PREFIXES):
        frame = frame.f_back
        level += 1
    return level


def _declaration_site() -> str:
    """``file:line`` of the nearest frame outside the hinoki package."""
    frame: types.FrameType | None = sys._getframe(1)
    while frame is not None and frame.f_code.co_filename.startswith(_PACKAGE_PREFIXES):
        frame = frame.f_back
    return "" if frame is None else f"{frame.f_code.co_filename}:{frame.f_lineno}"


def warn_unscoped_owner_reads(cls: type[CrudBase], config: _CrudConfig) -> None:
    """Warn when ``owner=`` guards writes but nothing scopes the generated reads."""
    reads = {"list", "retrieve"} - config.omit
    if (
        not config.owner
        or not reads
        or config.row_scope is not None
        or cls.get_queryset is not CrudBase.get_queryset
    ):
        return
    warnings.warn(
        f"{config.model.__name__}: owner={config.owner!r} constrains writes only; "
        f"{' and '.join(sorted(reads))} return every owner's rows. Scope reads in "
        "a get_queryset override (class form), or omit=... the read actions; "
        "overriding get_queryset also silences this warning",
        UserWarning,
        stacklevel=_user_stacklevel(),
    )


@dataclasses.dataclass(frozen=True, kw_only=True)
class _CrudConfig:
    """Validated snapshot of a ``crud(...)`` declaration."""

    model: type[Model]
    read: type[Schema]
    # Where ``crud(...)`` was written: rules report generated actions there.
    declared_at: str = ""
    detail: type[Schema] | None = None
    create: type[Schema] | None = None
    update: type[Schema] | None = None
    deletable: bool = False
    access: Access | None = None
    read_access: Access | None = None
    public_writes: bool = False
    owner: str = ""
    identity_key: Callable[[Any], Any] = attrgetter("id")
    assign: Mapping[str, Callable[[Any], Any]] = dataclasses.field(default_factory=dict)
    pagination: Pagination = PageNumberPagination()  # noqa: RUF009
    filters: type[FilterSet] | None = None
    item_filters: type[FilterSet] | None = None
    actions: Mapping[str, Access | None] | None = None
    public_reasons: Mapping[str, str | None] = dataclasses.field(default_factory=dict)
    omit: frozenset[str] = frozenset()
    cors: Cors | None = None
    schema_shown: Mapping[str, bool] = dataclasses.field(default_factory=dict)
    tags: tuple[str, ...] = ()
    deprecated: bool | date = False
    item_name: str = "item_id"
    update_method: Literal["PATCH", "PUT"] = "PATCH"
    operation_ids: Mapping[str, str] = dataclasses.field(default_factory=dict)
    stable_order: bool = True
    lock_item: bool = False
    row_scope: RowScope[Any, Any] | None = None
    links: Mapping[str, Callable[[Any], QuerySet[Any]]] = dataclasses.field(
        default_factory=dict
    )
    link_scopes: Mapping[str, RowScope[Any, Any]] = dataclasses.field(
        default_factory=dict
    )
    errors: CrudErrors | None = None
    input_errors: InputErrors | None = None
    access_stated: frozenset[str] = frozenset()
    inherited_access: frozenset[str] = frozenset()

    @functools.cached_property
    def deferred_update(self) -> bool:
        """Whether the generated update checks its body after the row lookup."""
        return self.input_errors is not None and bool(self.input_errors.defer)

    @functools.cached_property
    def link_ids(self) -> dict[str, LinkEnd]:
        """The many-to-many relations the model declares, by their ids field."""
        return {
            side.ids_name: side
            for side in self.model.__links__.values()
            if side.forward and side.ids_name
        }

    @functools.cached_property
    def read_links(self) -> tuple[str, ...]:
        return tuple(self.link_ids.keys() & self.read.specs().keys())

    def link_fields(self, schema: type[Schema] | None) -> list[LinkEnd]:
        """The relations whose ids field ``schema`` carries."""
        if schema is None:
            return []
        return [side for name, side in self.link_ids.items() if name in schema.specs()]

    @functools.cached_property
    def retrieve_schema(self) -> type[Schema]:
        return self.detail or self.read

    def documentation(self, action: str) -> dict[str, Any]:
        """The OpenAPI options of one generated action."""
        doc: dict[str, Any] = {
            "include_in_schema": self.schema_shown.get(action, True),
            "tags": self.tags,
            "deprecated": self.deprecated,
        }
        if action in self.operation_ids:
            doc["operation_id"] = self.operation_ids[action]
        return doc

    def access_for(self, action: str) -> Access | None:
        """The policy of one generated action: its own entry when ``crud(...)``
        declared per-action access, else the write or read policy."""
        if self.actions is not None:
            return self.actions[action]
        return self.access if action in WRITE_ACTIONS else self.read_access

    def public_reason_for(self, action: str) -> str | None:
        """The ``Public(reason)`` for ``action``, if it was declared public."""
        return self.public_reasons.get(action)

    def access_explicit_for(self, action: str) -> bool:
        """Whether ``action`` has an explicit policy or ``Public(reason)`` of
        its own (not inherited from the class default)."""
        return action not in self.inherited_access and (
            self.access_for(action) is not None
            or self.public_reason_for(action) is not None
        )

    def unprotected_writes(self) -> bool:
        return any(self.access_for(a) is None for a in self.writes() or ["create"])

    def undeclared_public_writes(self) -> bool:
        return any(
            self.access_for(a) is None and self.public_reason_for(a) is None
            for a in self.writes() or ["create"]
        )

    def is_protected(self) -> bool:
        """Whether any generated CRUD action declares an ``Access`` policy."""
        return any(
            self.access_for(action) is not None
            for action in ACTIONS
            if action not in self.omit and enabled(self, action)
        )

    def assigned(self) -> dict[str, Callable[[Any], Any]]:
        extra = {self.owner: self.identity_key} if self.owner else {}
        return {**self.assign, **extra}

    def server_columns(self) -> set[str]:
        cols = set(self.assigned())
        if self.row_scope is not None and not self.row_scope.is_relation_path:
            cols.add(self.row_scope.column)
        return cols

    def assign_values(self, principal: Any) -> dict[str, Any]:
        assigned_values: dict[str, Any] = {}
        if self.row_scope is not None:
            scope_value = self.row_scope.value_for(principal)
            if not self.row_scope.is_relation_path:
                assigned_values[self.row_scope.column] = scope_value
        for column, derive in self.assigned().items():
            assigned_values[column] = (
                self.owner_of(principal)
                if column == self.owner
                else derive(principal.user)
            )
        return assigned_values

    def writes(self) -> list[str]:
        found = ["create"] if self.create and "create" not in self.omit else []
        found += ["update"] if self.update and "update" not in self.omit else []
        found += ["delete"] if self.deletable and "delete" not in self.omit else []
        return found

    def check(
        self,
        *,
        custom_output: bool = False,
        custom_links: bool = False,
        custom_fields: bool = False,
    ) -> None:
        """Fail at class creation, not on the first request."""
        name = self.model.__name__
        columns = set(self.model.__columns__)
        if self.model.__abstract__:
            raise RegistrationError(
                f"{name} is abstract and has no table; generate CRUD for a model "
                "that subclasses it"
            )
        if self.writes() and self.undeclared_public_writes() and not self.public_writes:
            raise RegistrationError(
                f"{name}: write actions need access=... (or public_writes=True)"
            )
        if self.assigned() and self.unprotected_writes():
            raise RegistrationError(f"{name}: owner/assign need an access policy")
        for column in self.assigned():
            if column not in columns:
                raise RegistrationError(f"{name} has no column {column!r} to assign")
        self.check_sealed_assignments()
        self.check_row_scope(columns)
        self.check_schemas(
            columns, custom_output=custom_output, custom_fields=custom_fields
        )
        self.check_links(custom=custom_links)
        self.check_filters()

    def check_row_scope(self, columns: set[str]) -> None:
        if self.row_scope is None:
            return
        name = self.model.__name__
        scope = self.row_scope
        if scope.model is not self.model:
            raise RegistrationError(
                f"{name}: scope= belongs to {scope.model.__name__}, not {name}"
            )
        if not scope.is_relation_path and (
            scope.column not in columns or scope.column == self.model.__primary_key__
        ):
            raise RegistrationError(
                f"{name}: scope= column {scope.column!r} must be a "
                "non-primary-key column"
            )
        active = [
            action
            for action in ACTIONS
            if action not in self.omit and enabled(self, action)
        ]
        if any(self.access_for(action) is None for action in active):
            raise RegistrationError(
                f"{name}: scope= needs an access policy on every active action"
            )
        if not scope.is_relation_path and self.owner and scope.column == self.owner:
            raise RegistrationError(
                f"{name}: scope= column {scope.column!r} cannot also be owner="
            )
        if not scope.is_relation_path and scope.column in self.assign:
            raise RegistrationError(
                f"{name}: assign= cannot set scope column {scope.column!r}"
            )

    def check_links(self, *, custom: bool) -> None:
        """Every ids field needs a scope for its targets, or the CRUD would let
        a caller link rows it cannot see."""
        name = self.model.__name__
        declared = {side.declared for side in self.link_ids.values()}
        configured = set(self.links) | set(self.link_scopes)
        unknown = sorted(configured - declared)
        if unknown:
            raise RegistrationError(
                f"{name}: links= names {unknown}, which are not many_to_many "
                "relations of the model"
            )
        for schema, output in (
            (self.read, True),
            (self.detail, True),
            (self.create if "create" not in self.omit else None, False),
            (self.update if "update" not in self.omit else None, False),
        ):
            if schema is None:
                continue
            for side in self.link_fields(schema):
                self.check_link_field(schema, side, custom=custom, output=output)

    def check_link_field(
        self, schema: type[Schema], side: LinkEnd, *, custom: bool, output: bool
    ) -> None:
        name = self.model.__name__
        configured = set(self.links) | set(self.link_scopes)
        if side.declared not in configured and not custom:
            raise RegistrationError(
                f"crud({name}): {side.ids_name} needs links="
                f'{{"{side.declared}": ...}}; use all_rows({side.target.__name__}) '
                f"to allow every {side.target.__name__}"
            )
        ftype = schema.specs()[side.ids_name].ftype
        self.check_link_scope(side)
        key = side.target.__field_types__[side.target.__primary_key__]
        if (
            ftype.collection != "set"
            or ftype.item is None
            or (ftype.item.kind != key.kind)
        ):
            raise RegistrationError(
                f"{name}: {schema.__name__}.{side.ids_name} must be a set of "
                f"{side.target.__name__} keys"
            )
        bound = ftype.info.max_length
        if not output and (bound is None or bound > side.max_items):
            raise RegistrationError(
                f"{name}: {schema.__name__}.{side.ids_name} needs "
                f"Field(max_length=...) of at most {side.max_items}"
            )

    def check_link_scope(self, side: LinkEnd) -> None:
        """An ``own_rows`` or ``RowScope`` entry names a target column and needs
        access on every active action."""
        row_scope = self.link_scopes.get(side.declared)
        if row_scope is not None:
            self._check_row_link_scope(side, row_scope)
            return
        scope = self.links.get(side.declared)
        if isinstance(scope, OwnedRows):
            self._check_owned_link_scope(side, scope)

    def _check_owned_link_scope(self, side: LinkEnd, scope: OwnedRows[Any]) -> None:
        name = self.model.__name__
        kind = side.target.__field_types__.get(scope.column)
        target = side.target
        if scope.column in target.__encrypted_columns__ | target.__hashed_columns__:
            raise RegistrationError(
                f"crud({name}): own_rows names the encrypted or hash column "
                f"{scope.column!r}"
            )
        if scope.model is not side.target or kind is None or kind.kind != "str":
            raise RegistrationError(
                f"crud({name}): own_rows({scope.model.__name__}, {scope.column!r}) "
                f"must name a text column of {side.target.__name__}"
            )
        if self._unprotected_link_actions():
            raise RegistrationError(
                f"crud({name}): own_rows needs access= on every action"
            )

    def _check_row_link_scope(self, side: LinkEnd, scope: RowScope[Any, Any]) -> None:
        name = self.model.__name__
        if scope.model is not side.target:
            raise RegistrationError(
                f"crud({name}): links[{side.declared!r}] RowScope belongs to "
                f"{scope.model.__name__}, not {side.target.__name__}"
            )
        if self._unprotected_link_actions():
            raise RegistrationError(
                f"crud({name}): RowScope in links= needs access= on every action"
            )

    def _unprotected_link_actions(self) -> bool:
        used = ["list", "retrieve"]
        used += [a for a, s in (("create", self.create), ("update", self.update)) if s]
        return any(self.access_for(a) is None for a in used if a not in self.omit)

    def check_filters(self) -> None:
        if not self.stable_order and isinstance(self.pagination, CursorPagination):
            raise RegistrationError(
                f"{self.model.__name__}: stable_order=False cannot be used with "
                "CursorPagination, which needs an order"
            )
        if self.filters is None:
            return
        if "list" in self.omit:
            raise RegistrationError(
                f"{self.model.__name__}: filters=... apply to the list action, "
                "which is omitted"
            )
        by_cursor = isinstance(self.pagination, CursorPagination)
        self.filters.check(self.model, cursor=by_cursor, reserved=self.pagination.names)

    def check_sealed_assignments(self) -> None:
        """Sealed text cannot be compared with a caller, and a hash follows its
        source: neither is the server's to assign."""
        name = self.model.__name__
        if self.owner in self.model.__encrypted_columns__:
            raise RegistrationError(
                f"{name}: owner= column {self.owner!r} is encrypted and cannot be "
                "compared with a caller"
            )
        hashed = sorted(set(self.assigned()) & set(self.model.__hashed_columns__))
        if hashed:
            raise RegistrationError(
                f"{name}: owner=/assign= cannot set the hash columns {hashed}"
            )

    def check_schemas(
        self,
        columns: set[str],
        *,
        custom_output: bool,
        custom_fields: bool = False,
    ) -> None:
        if self.read.__derived_model__ not in (None, self.model):
            raise RegistrationError(
                f"{self.model.__name__}: read_schema is derived from "
                f"{self.read.__derived_model__.__name__}"
            )
        names = columns | set(self.link_ids)
        if self.detail is not None:
            self.check_derived_model("detail", self.detail)
            if not custom_output:
                self.check_names(
                    "detail", self.detail, names, allow_default=custom_fields
                )
        if self.create is not None and "create" not in self.omit:
            self.check_derived_model("create", self.create)
            self.check_input("create", self.create, names)
            self.check_required(self.create)
        if self.update is not None and "update" not in self.omit:
            self.check_derived_model("update", self.update)
            self.check_input("update", self.update, names)
            self.check_patch(self.update)
        if not custom_output:
            self.check_names("read", self.read, names, allow_default=custom_fields)

    def check_derived_model(self, label: str, schema: type[Schema]) -> None:
        if schema.__derived_model__ not in (None, self.model):
            raise RegistrationError(
                f"{self.model.__name__}: {label}_schema is derived from "
                f"{schema.__derived_model__.__name__}"
            )

    def check_names(
        self,
        label: str,
        schema: type[Schema],
        columns: set[str],
        *,
        allow_default: bool = False,
    ) -> None:
        checked = {
            name
            for name, spec in schema.specs().items()
            if not (allow_default and not spec.required)
        }
        unknown = checked - columns
        if unknown:
            raise RegistrationError(
                f"{self.model.__name__}: {label} schema has fields the model "
                f"does not: {sorted(unknown)}"
            )

    def check_input(self, label: str, schema: type[Schema], columns: set[str]) -> None:
        self.check_names(label, schema, columns)
        self.check_nullable(label, schema)
        derived = self.server_columns() | set(self.model.__hashed_columns__)
        sent = set(schema.specs()) & derived
        if sent:
            raise RegistrationError(
                f"{self.model.__name__}: {label} schema accepts {sorted(sent)}, "
                "which the server assigns"
            )

    def check_patch(self, update: type[Schema]) -> None:
        """PATCH touches only what was sent: every field defaults to UNSET and
        the primary key is not changeable."""
        key = self.model.__primary_key__
        if key in update.specs():
            raise RegistrationError(
                f"{self.model.__name__}: the update schema must not contain {key!r}"
            )
        loud = [
            item.name
            for item in dataclasses.fields(update)  # type: ignore[arg-type]
            if item.default is not UNSET
        ]
        if loud:
            raise RegistrationError(
                f"{self.model.__name__}: update schema fields {loud} must default "
                "to UNSET, or an absent field would overwrite the column"
            )

    def check_nullable(self, label: str, schema: type[Schema]) -> None:
        hints = typing.get_type_hints(self.model)
        for name, spec in schema.specs().items():
            optional = type(None) in typing.get_args(hints.get(name))
            column = self.model.__field_types__.get(name)
            if column is not None and column.kind == "jsonvalue":
                continue  # ``None`` is a JSON value: SQL NULL or JSON null
            if spec.ftype.nullable and not optional:
                raise RegistrationError(
                    f"{self.model.__name__}: {label} field {name!r} accepts null "
                    "but the column does not"
                )

    def check_required(self, create: type[Schema]) -> None:
        sent = {
            item.name
            for item in dataclasses.fields(create)  # type: ignore[arg-type]
            if item.name in create.specs() and item.default is not UNSET
        }
        covered = sent | self.server_columns()
        missing = [
            f.name
            for f in dataclasses.fields(self.model)  # type: ignore[arg-type]
            if f.default is dataclasses.MISSING
            and f.default_factory is dataclasses.MISSING
            and f.name not in covered
        ]
        if missing:
            hint = ""
            if self.model.__primary_key__ in missing:
                pk_name = self.model.__primary_key__
                hint = (
                    f"; Hinoki does not auto-increment primary keys — give "
                    f"{pk_name!r} a Python default such as `id: UUID = uuid_pk()` "
                    "(or `uuid_pk(version=7)`, `UUIDModel`, or "
                    "`pk(default_factory=...)`), or supply it in `create`/`assign`"
                )
            raise RegistrationError(
                f"{self.model.__name__}: no way to set required columns {missing}{hint}"
            )

    def values(self, data: Schema) -> dict[str, Any]:
        found = {name: getattr(data, name) for name in type(data).specs()}
        # Copied: a hook may change them, and a deadlocked write runs again.
        return {
            name: detached(value)
            for name, value in found.items()
            if value is not UNSET and name not in self.link_ids
        }

    def owner_of(self, principal: Any) -> Any:
        """The caller's owner value; a caller without one may change nothing,
        or ``None`` would match every ownerless row."""
        value = (
            principal.id
            if self.identity_key is caller_id
            else self.identity_key(principal.user)
        )
        if value is None:
            raise Forbidden("You cannot change this item.")
        return value

    def scope(self, key: Any, principal: Any) -> QuerySet[Any]:
        """The rows a change may touch: the base query, the primary key and the
        owner, all in the UPDATE/DELETE itself, so a row that was hidden or
        changed hands meanwhile is untouched."""
        scoped = self.model.all().filter(**{self.model.__primary_key__: key})
        if self.owner:
            scoped = scoped.filter(**{self.owner: self.owner_of(principal)})
        return scoped

    async def fetch(self, key: Any) -> Any:
        return await self.model.aget(**{self.model.__primary_key__: key})

    async def written(self, key: Any) -> Any:
        """Read back a row the caller just wrote. It may now be outside the
        base query (archived, unpublished); the writer still sees the result."""
        try:
            return await self.fetch(key)
        except self.model.NotFound:
            return await self.model.aget(**{self.model.__primary_key__: key})

    async def guard(self, key: Any, principal: Any) -> None:
        """404 for a row outside the base query (or missing), 403 when somebody
        else owns it. Rows the base query hides look the same as missing ones."""
        row = await self.fetch(key)
        if self.owner and getattr(row, self.owner) != self.owner_of(principal):
            raise Forbidden("You cannot change this item.")


def check_filter_dialect_support(
    model: type[Model], filters: FilterSet, dialect: str
) -> None:
    """SQLite keeps a Decimal column as text: only equality (and ``.null``)
    filters compare it, and it cannot order a list. A client filter or
    ``ordering`` that needs more fails with a named 422 ``unsupported``
    detail instead of a database error at compile time."""
    if dialect != "sqlite":
        return
    for column, op, _ in filters.conditions:
        if op not in TEXT_DECIMAL_OPERATORS and column_kind(model, column) == "decimal":
            raise ValidationError(
                [ErrorDetail(column, "unsupported", "not supported on SQLite")]
            )
    for name in filters.order:
        column = name.removeprefix("-")
        if column_kind(model, column) == "decimal":
            raise ValidationError(
                [
                    ErrorDetail(
                        "ordering", "unsupported", "ordering is not supported on SQLite"
                    )
                ]
            )


def _scoped_query(self: Any, query: Any, principal: Any, *, hook: str) -> Any:
    """Validate hook ``QuerySet`` model and enforce ``resource.row_scope``."""
    row_scope = self.resource.row_scope
    if row_scope is None:
        return query
    if not isinstance(query, QuerySet) or query.model is not self.resource.model:
        raise RegistrationError(
            f"{type(self).__name__}.{hook} must return a "
            f"{self.resource.model.__name__} QuerySet"
        )
    return row_scope.apply(query, principal)


async def narrowed(
    self: CrudBase,
    query: QuerySet[Any],
    filters: FilterSet | None,
    principal: Any,
    *,
    stable: bool = True,
) -> QuerySet[Any]:
    """What the client asked for, on top of ``get_queryset``: its filters (ANDed,
    never wider), then ``filter_queryset``, then its ordering."""
    if filters is None:
        return query
    check_filter_dialect_support(
        self.resource.model, filters, current_database().dialect
    )
    narrower = await self.call_hook(
        "filter_queryset", filters.apply(query), filters, principal
    )
    narrower = _scoped_query(self, narrower, principal, hook="filter_queryset")
    return filters.arrange(narrower, stable=self.resource.stable_order and stable)


async def paginate(self: CrudBase, query: QuerySet[Any], page: PageParams) -> Page[Any]:
    """One page of ``query``; ``stable=False`` is passed only when asked for, so a
    queryset that overrides ``apaginate`` keeps its signature."""
    if self.resource.stable_order and page.stable:
        return await query.apaginate(page)
    return await query.apaginate(page, stable=False)


def check_crud_bases(cls: type, generated: Sequence[str]) -> None:
    """A ``crud(...)`` class derives from ``API`` or from plain ``API`` subclasses
    that hold shared helpers and routes: never a generated resource, and no base
    may declare an action ``crud(...)`` generates."""
    for base in cls.__bases__:
        if not (isinstance(base, type) and issubclass(base, API)):
            raise RegistrationError(
                f"{cls.__name__}: a crud(...) class derives from API classes, "
                f"not {base.__name__}"
            )
        if issubclass(base, CrudBase):
            raise RegistrationError(
                f"{cls.__name__}: base {base.__name__} is a crud(...) resource; "
                "two generated resources cannot share a class"
            )
        clash = sorted(n for n in generated if n in dir(base))
        if clash:
            raise RegistrationError(
                f"{cls.__name__}: base {base.__name__} declares {clash}, "
                "which crud(...) generates; omit=... the action or rename it"
            )


def chosen_fields(self: CrudBase, filters: Any) -> tuple[str, ...] | None:
    """The ``?fields=`` the client sent, checked against the allowlist of the
    action's FilterSet (the public schema, or the names ``crud(fields=...)``
    listed); a name outside it is a 422 that does not echo the value."""
    selected: tuple[str, ...] | None = getattr(filters, "selected", None)
    if not selected:
        return None
    select = type(filters).select
    allowed = select.names if select is not None else ()
    if any(name not in allowed for name in selected):
        raise ValidationError(
            [
                ErrorDetail(
                    "fields",
                    "choice",
                    "fields takes names of the public schema: " + ", ".join(allowed),
                )
            ]
        )
    return selected


def _wire_dict(item: Any) -> dict[str, Any]:
    """Field values of ``item`` by wire name, keeping native values for the
    negotiated renderer (falling back to ``encode`` when ``dump`` is custom)."""
    if not isinstance(item, Schema) or type(item).dump is not Schema.dump:
        encoded = encode(item)
        return encoded if isinstance(encoded, dict) else {}
    out: dict[str, Any] = {}
    for attr, spec in schema_fields(type(item)).items():
        value = getattr(item, attr)
        if value is not UNSET:
            out[spec.wire_name] = value
    for attr, cspec in schema_computed_fields(type(item)).items():
        out[cspec.wire_name] = getattr(item, attr)
    return out


def project_item(
    item: Any,
    names: tuple[str, ...],
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    data = _wire_dict(item)
    selected = {key: value for key, value in data.items() if key in names}
    if extra:
        selected |= {key: value for key, value in extra.items() if key in names}
    return selected


def project_page(
    page: Any,
    names: tuple[str, ...],
    extras: Sequence[Mapping[str, Any]] | None = None,
) -> SparseResult:
    pairs = (
        zip(page.items, extras, strict=True)
        if extras is not None
        else ((item, None) for item in page.items)
    )
    projected_items = [project_item(item, names, extra) for item, extra in pairs]
    envelope = getattr(page, "envelope", None)
    if isinstance(envelope, type) and issubclass(envelope, ItemsPage):
        return SparseResult({"items": projected_items, "count": page.total})
    return SparseResult(dataclasses.replace(page, items=projected_items).wire_form())


async def _resolve_item_fields(
    self: CrudBase,
    row: Any,
    names: tuple[str, ...],
    principal: Any,
) -> Mapping[str, Any]:
    if not names or type(self).resolve_fields is CrudBase.resolve_fields:
        return {}
    return cast(
        "Mapping[str, Any]",
        await self.call_hook("resolve_fields", row, frozenset(names), principal),
    )


async def _resolve_list_fields(
    self: CrudBase,
    rows: list[Any],
    names: tuple[str, ...],
    principal: Any,
) -> list[Mapping[str, Any]] | None:
    if not names or type(self).resolve_fields is CrudBase.resolve_fields:
        return None
    wanted = frozenset(names)
    if inspect.iscoroutinefunction(self.resolve_fields):
        return list(
            await asyncio.gather(
                *(
                    self.call_hook("resolve_fields", row, wanted, principal)
                    for row in rows
                )
            )
        )
    return [
        await self.call_hook("resolve_fields", row, wanted, principal) for row in rows
    ]


async def list_rows(
    self: CrudBase,
    request: Request,
    page: PageParams,
    filters: FilterSet | None = None,
    principal: Any = None,
    _row_plan: RowWireSelection | None = None,
) -> Any:
    names = chosen_fields(self, filters)
    if names:
        _row_plan = None
    base = _scoped_query(
        self,
        await self.call_hook("get_queryset", principal),
        principal,
        hook="get_queryset",
    )
    query = await narrowed(self, base, filters, principal, stable=page.stable)
    effective_stable = self.resource.stable_order and page.stable
    if not query.order and effective_stable:
        query = query.order_by(self.resource.model.__primary_key__)
    query = await with_links(self, query, principal)
    envelope = (
        self.resource.pagination.envelope
        if isinstance(self.resource.pagination, PageNumberPagination)
        else None
    )
    if (
        envelope is None
        and not page.overflow
        and _row_plan is not None
        and _row_plan.armed_for(self)
        and _row_plan.valid_query(base)
    ):
        return await wire_list_rows(self, query, page, _row_plan)
    return await python_list_rows(self, query, page, names, principal)


async def python_list_rows(
    self: CrudBase,
    query: QuerySet[Any],
    page: PageParams,
    names: tuple[str, ...] | None = None,
    principal: Any = None,
) -> Any:
    result = await paginate(self, query, page)
    items = await schema_items(self, result.items)
    envelope = (
        self.resource.pagination.envelope
        if isinstance(self.resource.pagination, PageNumberPagination)
        else None
    )
    found = Page(list(items), result.page, result.page_size, result.total, envelope)
    if not names:
        return found
    extras = await _resolve_list_fields(self, result.items, names, principal)
    return project_page(found, names, extras)


async def list_offset_rows(
    self: CrudBase,
    request: Request,
    page: OffsetParams,
    filters: FilterSet | None = None,
    principal: Any = None,
    _row_plan: RowWireSelection | None = None,
) -> Any:
    names = chosen_fields(self, filters)
    base = _scoped_query(
        self,
        await self.call_hook("get_queryset", principal),
        principal,
        hook="get_queryset",
    )
    query = await narrowed(self, base, filters, principal, stable=page.stable)
    effective_stable = self.resource.stable_order and page.stable
    if not query.order and effective_stable:
        query = query.order_by(self.resource.model.__primary_key__)
    query = await with_links(self, query, principal)
    envelope = (
        self.resource.pagination.envelope
        if isinstance(self.resource.pagination, LimitOffsetPagination)
        else None
    )
    result = await query.apaginate_offset(
        page, envelope=envelope, stable=effective_stable
    )
    items = await schema_items(self, result.items)
    found = OffsetPage(list(items), result.limit, result.offset, result.total, envelope)
    if not names:
        return found
    extras = await _resolve_list_fields(self, result.items, names, principal)
    return project_page(found, names, extras)


async def wire_list_rows(
    self: CrudBase,
    query: QuerySet[Any],
    page: PageParams,
    selection: RowWireSelection,
) -> Any:
    window = query.limit(page.page_size).offset(page.offset)
    expected_order = query.order
    if not selection.valid_window(
        window,
        order=expected_order,
        limit=page.page_size,
        offset=page.offset,
    ):
        result = await paginate(self, query, page)
        items = await schema_items(self, result.items)
        return Page(list(items), result.page, result.page_size, result.total)
    total = await query.acount()
    database = current_database()
    sql, params = window.compile(dialect=database.dialect)
    fetched = await database._fetch_page_wire(
        sql, params, selection.plan, page.page, page.page_size, total
    )
    if isinstance(fetched, bytes):
        return Response(200, fetched, content_type="application/json")
    models = await window._hydrate(fetched)
    items = await schema_items(self, models)
    return Page(list(items), page.page, page.page_size, total)


async def list_cursor_rows(
    self: CrudBase,
    request: Request,
    page: CursorParams,
    filters: FilterSet | None = None,
    principal: Any = None,
    _row_plan: RowWireSelection | None = None,
) -> Any:
    """The keyset list: the same ``get_queryset`` (ownership, tenant) as the
    offset list, the client's filters on top of it, and the cursor bound to
    those filters and to the ordering."""
    names = chosen_fields(self, filters)
    if names:
        _row_plan = None
    base = _scoped_query(
        self,
        await self.call_hook("get_queryset", principal),
        principal,
        hook="get_queryset",
    )
    query = await narrowed(self, base, filters, principal)
    query = await with_links(self, query, principal)
    cursor = prepare(query, page, b"" if filters is None else filters.scope)
    if (
        _row_plan is not None
        and _row_plan.armed_for(self)
        and _row_plan.valid_query(base)
        and _row_plan.valid_window(
            cursor.walk, order=cursor.walk.order, limit=page.limit + 1, offset=None
        )
    ):
        return await wire_cursor_rows(self, cursor, _row_plan)
    result = await fetch_request(cursor)
    items = await schema_items(self, result.items)
    found = CursorPage(list(items), result.next, result.previous, result.page_size)
    if not names:
        return found
    extras = await _resolve_list_fields(self, result.items, names, principal)
    return project_page(found, names, extras)


async def wire_cursor_rows(
    self: CrudBase, cursor: CursorRequest, selection: RowWireSelection
) -> Any:
    database = current_database()
    sql, params = cursor.compile(database.dialect)
    fetched = await database._fetch_cursor_wire(
        sql,
        params,
        selection.plan,
        cursor.codec,
        cursor.keys,
        cursor.limit,
        cursor.mode,
    )
    if isinstance(fetched, bytes):
        return Response(200, fetched, content_type="application/json")
    rows, more = fetched
    models = await cursor.walk._hydrate(rows)
    after, before = cursor.links(models, more)
    items = await schema_items(self, models)
    return CursorPage(list(items), after, before, cursor.limit)


async def schema_items(self: CrudBase, rows: list[Any]) -> list[Any]:
    if inspect.iscoroutinefunction(self.to_schema):
        items = await asyncio.gather(
            *(self.call_hook("to_schema", row) for row in rows)
        )
    else:
        items = [await self.call_hook("to_schema", row) for row in rows]
    return list(items)


def _scoped_link_query(self: Any, side: LinkEnd, query: Any, principal: Any) -> Any:
    """Validate link hook ``QuerySet`` model and enforce declared ``RowScope``."""
    row_scope = self.resource.link_scopes.get(side.declared)
    if row_scope is None:
        return query
    if not isinstance(query, QuerySet) or query.model is not side.target:
        raise RegistrationError(
            f"{type(self).__name__}.link_queryset({side.declared!r}) must return a "
            f"{side.target.__name__} QuerySet"
        )
    if (
        not isinstance(self, CrudBase)
        or type(self).link_queryset is not CrudBase.link_queryset
    ):
        return row_scope.apply(query, principal)
    return query


async def with_links(
    self: CrudBase,
    query: QuerySet[Any],
    principal: Any,
    schema: type[Schema] | None = None,
) -> QuerySet[Any]:
    """Load the links the read schema shows, limited to the targets the caller
    may see; the serializer then reads them without I/O."""
    sides = self.resource.link_fields(schema or self.resource.read)
    if not sides:
        return query
    scopes = {
        side.declared: _scoped_link_query(
            self,
            side,
            await self.call_hook("link_queryset", side.declared, principal),
            principal,
        )
        for side in sides
    }
    return query.prefetch_related(**scopes)


async def write_links(
    self: CrudBase,
    row: Any,
    schema: type[Schema] | None,
    data: Any,
    principal: Any,
    owner_within: QuerySet[Any] | None = None,
) -> None:
    """Replace the links the request sent. Targets outside the caller's scope
    are refused like missing ones; links the caller cannot see stay as they
    are. ``owner_within`` is re-checked once the owner row is locked: a row that
    left it meanwhile is refused. The route's transaction rolls everything back
    on an error."""
    for side in self.resource.link_fields(schema):
        ids = getattr(data, side.ids_name)
        if ids is UNSET:
            continue
        scope = _scoped_link_query(
            self,
            side,
            await self.call_hook("link_queryset", side.declared, principal),
            principal,
        )
        try:
            await getattr(row, side.declared).write(
                "set", tuple(ids), scope, owner_within
            )
        except OwnerOutOfScope:
            key = getattr(row, self.resource.model.__primary_key__)
            raise await self.refuse(key, principal) from None


def _check_key_range(model: type[Model], item_id: Any) -> None:
    """An integer outside the signed 64-bit column range cannot match any row."""
    if (
        model.__field_types__[model.__primary_key__].kind == "int"
        and type(item_id) is int
        and not -(2**63) <= item_id < 2**63
    ):
        raise model.NotFound(f"{model.__name__} not found")


async def retrieve_row(
    self: CrudBase,
    request: Request,
    item_id: Any,
    principal: Any = None,
    filters: Any = None,
) -> Any:
    names = chosen_fields(self, filters)
    resource = self.resource
    query = _scoped_query(
        self,
        await self.call_hook("get_queryset", principal),
        principal,
        hook="get_queryset",
    )
    _check_key_range(resource.model, item_id)
    query = await with_links(self, query, principal, resource.retrieve_schema)
    item = await query.filter(**{resource.model.__primary_key__: item_id}).aget()
    if resource.detail is not None and type(self).to_schema is CrudBase.to_schema:
        shown = self._serialize_schema(item, resource.detail)
    else:
        shown = await self.call_hook("to_schema", item)
    if not names:
        return shown
    extra = await _resolve_item_fields(self, item, names, principal)
    return SparseResult(project_item(shown, names, extra))


async def _check_scope_target(
    scope: RowScope[Any, Any], fk_value: Any, principal: Any
) -> None:
    """Reject a relation-path foreign key outside ``scope`` with the same 422
    ``unknown_reference`` shape as a missing target."""
    if not await scope.target_in_scope(fk_value, principal):
        fk_col = cast(str, scope.fk_column)
        raise ValidationError(
            [ErrorDetail(fk_col, "unknown_reference", "does not exist")]
        )


async def create_row(
    self: CrudBase, request: Request, data: Any, principal: Any = None
) -> Any:
    resource = self.resource
    values = resource.values(data)
    assigned_values = resource.assign_values(principal)
    values.update(assigned_values)
    row_scope = resource.row_scope
    if row_scope is not None and row_scope.is_relation_path:
        fk_col = cast(str, row_scope.fk_column)
        if fk_col in values or type(self).store is CrudBase.store:
            await _check_scope_target(row_scope, values.get(fk_col), principal)
    if (
        locking_exclusively()
        and row_scope is not None
        and row_scope.is_relation_path
        and row_scope.fk_column in values
    ):
        # Inserting the row share-locks its parent: take the parent for writing
        # first, or two retries deadlock again.
        await row_scope.target_in_scope(values[row_scope.fk_column], principal)
    created = await self.call_hook("store", values, principal)
    self.check_written(created)
    if any(getattr(created, key) != value for key, value in assigned_values.items()):
        raise RegistrationError("store changed a server-assigned field")
    if row_scope is not None and row_scope.is_relation_path:
        fk_col = cast(str, row_scope.fk_column)
        if not await row_scope.target_in_scope(getattr(created, fk_col), principal):
            raise RegistrationError("store created a row outside scope")
    await write_links(self, created, resource.create, data, principal)
    key = getattr(created, created.__primary_key__)
    item = await self.reload_written(key, principal)
    if any(getattr(item, name) != value for name, value in assigned_values.items()):
        raise RegistrationError("store changed a server-assigned field")
    await record_audit(self, "create", item, principal)
    return await self.call_hook("to_schema", item)


def _check_assigned(item: Any, before: dict[str, Any]) -> None:
    """Refuse a ``change`` hook that rewrote a server-assigned column."""
    if all(getattr(item, name) == value for name, value in before.items()):
        return
    # Another request may have changed it while this one waited for the row:
    # read it afresh before blaming the hook.
    if may_run_again():
        raise StaleRow("a server-assigned column changed during the write")
    raise RegistrationError("change changed a server-assigned field")


def _checks_after(resource: _CrudConfig) -> bool:
    """MySQL and MariaDB with a relation-path scope: the first attempt leaves the
    row unlocked, so that a hook may lock a parent first, and the scope is
    checked again after the write. A rerun locks the row before the hook."""
    scope = resource.row_scope
    if scope is None or not scope.is_relation_path or resource.lock_item:
        return False
    return current_database().dialect in NO_RETURNING and not locking_exclusively()


async def _check_parent_kept(resource: _CrudConfig, item: Any, principal: Any) -> None:
    """``NotFound`` when the parent of ``item`` is no longer in the scope."""
    scope = cast(RowScope[Any, Any], resource.row_scope)
    parent = getattr(item, cast(str, scope.fk_column))
    if not await scope.target_in_scope(parent, principal):
        raise resource.model.NotFound(f"{resource.model.__name__} not found")


async def _share_parent(resource: _CrudConfig, target: QuerySet[Any]) -> None:
    """MySQL and MariaDB, before a write Hinoki makes itself: lock the parent in
    share mode ahead of the row. The write locks it anyway, after the row, which
    deadlocks with code that locks a parent and then its rows."""
    scope = resource.row_scope
    if scope is None or not scope.is_relation_path:
        return
    dialect = current_database().dialect
    if dialect not in NO_RETURNING:
        return
    # A refused write locks nothing: the row may be another's.
    try:
        held = await target.aget()
    except resource.model.NotFound:
        return
    column = cast(str, scope.fk_column)
    parent = scope.parent_model
    query = (
        parent.concrete()
        .all()
        .filter(**{parent.__primary_key__: getattr(held, column)})
    )
    # A rerun takes it for writing: a model hook may have to update the parent.
    lock = "exclusive" if locking_exclusively() else "share"
    sql, params = query.compile_current(dialect, lock)
    await current_database().afetch(sql, *params)


async def _locked_item(
    target: QuerySet[Any], item_id: Any, *, hold: bool, defer: bool
) -> tuple[QuerySet[Any], Any]:
    """The query to write ``item_id`` through and the row itself. Where the
    write has to lock the row, it is read as committed after that wait."""
    scoped = await target.lock_for_write(item_id, hold=hold, defer=defer)
    if target.locks_row(hold=hold, defer=defer):
        return scoped, await target.aget_current()
    return scoped, await target.aget()


async def _lock_parents(
    resource: _CrudConfig,
    target: QuerySet[Any],
    item_id: Any,
    data: Any,
    principal: Any,
) -> None:
    """MySQL and MariaDB, before a row that moves between parents is locked for
    writing: lock the row, then both parents in key order, so two opposite moves
    queue instead of deadlocking. A write that will be refused is checked with
    plain reads and locks nothing."""
    scope = resource.row_scope
    dialect = current_database().dialect
    if scope is None or not scope.is_relation_path or dialect not in NO_RETURNING:
        return
    try:
        values = resource.values(data.value() if isinstance(data, Deferred) else data)
    except (ValidationError, APIError):
        return  # answered after the row lookup, as every deferred check is
    column = cast(str, scope.fk_column)
    # A write that will be refused locks nothing here: it may be another's row.
    if values.get(column) is None or not (
        await target.aexists() and await scope.target_visible(values[column], principal)
    ):
        return
    model = resource.model
    query = model.concrete().all().filter(**{model.__primary_key__: item_id})
    rows = await query.for_update()
    if not rows:
        return
    parent = scope.parent_model
    keys = [getattr(rows[0], column), values[column]]
    await locked_keys(parent, [(parent.__primary_key__, "in", keys)], dialect)


async def update_row(
    self: CrudBase, request: Request, item_id: Any, data: Any, principal: Any = None
) -> Any:
    resource = self.resource
    query = _scoped_query(
        self,
        await self.call_hook("get_queryset", principal),
        principal,
        hook="get_queryset",
    )
    _check_key_range(resource.model, item_id)
    target = query.filter(**{resource.model.__primary_key__: item_id})
    if locking_exclusively():
        await _lock_parents(resource, target, item_id, data, principal)
    if not self.overrides("change"):
        await _share_parent(resource, target)
    scoped, visible = await _locked_item(
        target, item_id, hold=resource.lock_item, defer=_checks_after(resource)
    )
    if resource.owner and getattr(visible, resource.owner) != resource.owner_of(
        principal
    ):
        raise Forbidden("You cannot change this item.")
    data = data.value() if isinstance(data, Deferred) else data
    values = resource.values(data)
    row_scope = resource.row_scope
    if row_scope is not None and row_scope.is_relation_path:
        fk_col = cast(str, row_scope.fk_column)
        if fk_col in values:
            await _check_scope_target(row_scope, values[fk_col], principal)
    if resource.owner:
        scoped = scoped.filter(**{resource.owner: resource.owner_of(principal)})
    item = visible
    assigned_before = {name: getattr(item, name) for name in resource.server_columns()}
    updated = await self.call_hook("change", item, scoped, values, principal)
    self.check_written(updated)
    if getattr(updated, resource.model.__primary_key__) != item_id:
        raise RegistrationError("change returned a different item")
    _check_assigned(updated, assigned_before)
    await write_links(self, updated, resource.update, data, principal, scoped)
    persisted = await self.reload_written(
        item_id, principal, locked=target.locks_row(hold=resource.lock_item)
    )
    self.check_written(persisted)
    _check_assigned(persisted, assigned_before)
    await record_audit(self, "update", persisted, principal)
    return await self.call_hook("to_schema", persisted)


async def delete_row(
    self: CrudBase, request: Request, item_id: Any, principal: Any = None
) -> None:
    resource = self.resource
    query = _scoped_query(
        self,
        await self.call_hook("get_queryset", principal),
        principal,
        hook="get_queryset",
    )
    _check_key_range(resource.model, item_id)
    target = query.filter(**{resource.model.__primary_key__: item_id})
    defer = _checks_after(resource)
    if not self.overrides("remove"):
        await _share_parent(resource, target)
    scoped, visible = await _locked_item(
        target, item_id, hold=resource.lock_item, defer=defer
    )
    if resource.owner and getattr(visible, resource.owner) != resource.owner_of(
        principal
    ):
        raise Forbidden("You cannot change this item.")
    if resource.owner:
        scoped = scoped.filter(**{resource.owner: resource.owner_of(principal)})
    item = visible
    removed = await self.call_hook("remove", item, scoped, principal)
    if not removed:
        if defer:  # the row was not locked: its parent may have left the scope
            await _check_parent_kept(resource, item, principal)
        raise await self.refuse(item_id, principal)
    await record_audit(self, "delete", item, principal)


def specialize(
    template: Callable[..., Any],
    hints: dict[str, Any],
    name: str,
    item_name: str = "item_id",
) -> Callable[..., Any]:
    """Copy ``template`` with concrete annotations, so binding and OpenAPI see
    this resource's schemas. Parameters without a hint are left out of the
    signature (the template accepts them as optional)."""
    if item_name != "item_id" and item_name in hints:
        return _specialize_renamed(template, hints, name, item_name)
    copy = types.FunctionType(
        template.__code__,
        template.__globals__,
        name,
        template.__defaults__,
        template.__closure__,
    )
    copy.__qualname__ = name
    copy.__annotations__ = hints
    signature = inspect.signature(template)
    parameters = [
        p.replace(annotation=hints.get(p.name, p.annotation))
        for p in signature.parameters.values()
        if p.name in hints or p.name == "self"
    ]
    copy.__signature__ = signature.replace(  # type: ignore[attr-defined]
        parameters=parameters, return_annotation=hints.get("return")
    )
    return copy


def _specialize_renamed(
    template: Callable[..., Any],
    hints: dict[str, Any],
    name: str,
    item_name: str,
) -> Callable[..., Any]:
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        if item_name in kwargs:
            kwargs["item_id"] = kwargs.pop(item_name)
        return await template(*args, **kwargs)

    wrapped.__name__ = name
    wrapped.__qualname__ = name
    wrapped.__annotations__ = hints
    signature = inspect.signature(template)
    parameters: list[inspect.Parameter] = []
    for p in signature.parameters.values():
        if p.name == "item_id":
            parameters.append(p.replace(name=item_name, annotation=hints[item_name]))
        elif p.name in hints or p.name == "self":
            parameters.append(p.replace(annotation=hints.get(p.name, p.annotation)))
    wrapped.__signature__ = signature.replace(  # type: ignore[attr-defined]
        parameters=parameters, return_annotation=hints.get("return")
    )
    return wrapped


def _missing_handwritten_access(
    cls: type[CrudBase], name: str, member: object
) -> str | None:
    if getattr(member, GENERATED, False):
        return None
    route = route_of(member)
    if route is not None and not route.access_explicit:
        return (
            f"{cls.__name__}.{name}: handwritten action on a protected @crud "
            "resource must declare access=... (or access=None to make it public)"
        )
    ws = websocket_of(member)
    if ws is not None and not ws.access_explicit:
        return (
            f"{cls.__name__}.{name}: handwritten WebSocket action on a protected "
            "@crud resource must declare access=... (or access=None to make it public)"
        )
    return None


def check_handwritten_access(cls: type[CrudBase], config: _CrudConfig) -> None:
    """Require explicit ``access=`` on handwritten actions of a protected @crud."""
    if not config.is_protected() or cls.__action_defaults__.access is not None:
        return  # a class access=... default covers the handwritten actions
    for name in cls.member_names():
        message = _missing_handwritten_access(
            cls, name, inspect.getattr_static(cls, name)
        )
        if message is not None:
            raise RegistrationError(message)


class CrudBase(API):
    """The API class that ``crud(...)`` generates; it is not declared directly."""

    model: ClassVar[type[Model]]
    resource: ClassVar[_CrudConfig]

    def __init_subclass__(
        cls,
        path: str | None = None,
        resource: _CrudConfig | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init_subclass__(path=path, **kwargs)
        config = resource or next(
            (
                vars(base)["resource"]
                for base in cls.__mro__[1:]
                if "resource" in vars(base)
            ),
            None,
        )
        if config is None:
            return
        config = apply_class_access(config, cls.__action_defaults__.access)
        custom_output = cls.to_schema is not CrudBase.to_schema
        custom_fields = cls.resolve_fields is not CrudBase.resolve_fields
        config.check(
            custom_output=custom_output,
            custom_links=cls.link_queryset is not CrudBase.link_queryset,
            custom_fields=custom_fields,
        )
        check_hook_conflicts(cls)
        check_hook_signatures(cls, config)
        check_hook_callers(cls, config)
        warn_unscoped_owner_reads(cls, config)
        cls.resource = config
        cls.model = config.model
        generated = generate(config)
        for name in ACTIONS:
            existing = inspect.getattr_static(cls, name, None)
            if not getattr(existing, GENERATED, False) and existing is not None:
                continue  # handwritten: keep it
            # Inherited generated actions belong to the parent's resource (its
            # access, schemas and owner); a resource that does not declare them
            # must not keep them running against the new one.
            setattr(cls, name, generated.get(name))
        check_soft_delete(cls, config)
        if issubclass(cls, SoftDeleteMixin):
            existing = inspect.getattr_static(cls, "restore", None)
            if existing is None or getattr(existing, GENERATED, False):
                check_restore_access(config)
                cls.restore = restore_route(config)  # type: ignore[attr-defined]
                setattr(cls.restore, DECLARED_AT, config.declared_at)  # type: ignore[attr-defined]
                setattr(cls.restore, REPEATABLE, cls.restore)  # type: ignore[attr-defined]
        check_handwritten_access(cls, config)

    @classmethod
    def mount(cls, route: Route) -> Route:
        """Generated actions keep the ``crud(...)`` options; class defaults reach
        only the handwritten ones, except ``access=`` (already resolved onto
        actions that stated none) and ``renderers=`` which ``crud(...)`` does
        not declare."""
        if getattr(route.handler, GENERATED, False):
            placed = cls.place(route)
            inherited = list(placed.inherited)
            action = route.handler.__name__
            access_action = "update" if action == "restore" else action
            if (
                access_action in cls.resource.inherited_access
                and "access" not in inherited
            ):
                inherited.append("access")
            changes: dict[str, Any] = {}
            renderers = cls.__action_defaults__.renderers
            if not isinstance(renderers, Unset) and "renderers" not in placed.explicit:
                changes["renderers"] = renderers
                inherited.append("renderers")
            if tuple(inherited) != placed.inherited or changes:
                changes["inherited"] = tuple(inherited)
                return dataclasses.replace(placed, **changes)
            return placed
        return super().mount(route)

    @classmethod
    def routes(cls) -> list[Route]:
        if hasattr(cls, "resource"):
            check_handwritten_access(cls, cls.resource)
        return super().routes()

    @classmethod
    def websockets(cls) -> list[WebSocketRoute]:
        if hasattr(cls, "resource"):
            check_handwritten_access(cls, cls.resource)
        return super().websockets()

    def get_queryset(
        self,
        principal: Caller[Any] | None,  # noqa: ARG002
    ) -> QuerySet[Any] | Awaitable[QuerySet[Any]]:
        """Build the visible query; public routes receive ``None``."""
        return self.resource.model.all()

    def filter_queryset(
        self,
        query: QuerySet[Any],
        params: Any,  # noqa: ARG002
        principal: Caller[Any] | None,  # noqa: ARG002
    ) -> QuerySet[Any] | Awaitable[QuerySet[Any]]:
        """Narrow the list further, after the client's filters; ``params`` is the
        ``FilterSet`` instance declared by ``crud(filters=...)``."""
        return query

    def written_queryset(
        self,
        principal: Caller[Any] | None,  # noqa: ARG002
    ) -> QuerySet[Any] | Awaitable[QuerySet[Any]]:
        """Build a query for reading back a successful write."""
        return self.resource.model.all()

    def scoped_query(
        self, query: Any, principal: Caller[Any] | None, *, hook: str
    ) -> QuerySet[Any]:
        """Verify hook return model and enforce ``resource.row_scope``."""
        return cast(QuerySet[Any], _scoped_query(self, query, principal, hook=hook))

    async def reload_written(
        self, item_id: Any, principal: Any, *, locked: bool = False
    ) -> Any:
        """Read back a write through ``written_queryset``; as committed now
        when the row was ``locked`` after a possible wait."""
        key = self.resource.model.__primary_key__
        query = _scoped_query(
            self,
            await self.call_hook("written_queryset", principal),
            principal,
            hook="written_queryset",
        )
        query = (await with_links(self, query, principal)).filter(**{key: item_id})
        if locked:
            return await query.aget_current()
        return await query.aget()

    def link_queryset(
        self,
        relation: str,
        principal: Caller[Any] | None,
    ) -> QuerySet[Any] | Awaitable[QuerySet[Any]]:
        """The targets of ``relation`` the caller may link and see: the
        ``links=`` entry applied to the caller's user (``None`` on a public
        route)."""
        row_scope = self.resource.link_scopes.get(relation)
        if row_scope is not None:
            return row_scope.for_caller(principal)
        scope = self.resource.links[relation]
        if isinstance(scope, OwnedRows):
            if principal is None or principal.id is None:
                raise Forbidden("You cannot change this item.")
            return scope(principal.id)
        user = None if principal is None else principal.user
        return scope(user)

    def _serialize_schema(self, item: Any, schema: type[Schema]) -> Schema:
        link_names = {side.ids_name for side in self.resource.link_fields(schema)}
        values = {
            name: getattr(item, name)
            for name, spec in schema.specs().items()
            if spec.required or hasattr(item, name)
        }
        for name in link_names:
            values[name] = set(values[name])
        try:
            return schema(**values)
        except ValidationError as error:
            # The row came from the database, not from the client: a server fault.
            problems = ", ".join(f"{d.path} ({d.code})" for d in error.details)
            raise RuntimeError(
                f"a stored {self.resource.model.__name__} row does not satisfy "
                f"{schema.__name__}: {problems}"
            ) from None

    def to_schema(self, item: Any) -> Schema | Awaitable[Schema]:
        return self._serialize_schema(item, self.resource.read)

    def resolve_fields(
        self,
        item: Any,  # noqa: ARG002
        fields: frozenset[str],  # noqa: ARG002
        principal: Any,  # noqa: ARG002
    ) -> Mapping[str, Any] | Awaitable[Mapping[str, Any]]:
        """Hook for computed or protected ``?fields=`` values, run only when
        ``?fields=`` is requested."""
        return {}

    def check_written(self, item: Any) -> None:
        if not isinstance(item, self.resource.model):
            raise RegistrationError(
                f"CRUD hook must return {self.resource.model.__name__}, got "
                f"{type(item).__name__}"
            )

    async def refuse(self, item_id: Any, principal: Any) -> Forbidden:
        """Preserve hidden-row 404s and owner-change 403s after a race."""
        resource = self.resource
        query = _scoped_query(
            self,
            await self.call_hook("get_queryset", principal),
            principal,
            hook="get_queryset",
        )
        item = await query.filter(**{resource.model.__primary_key__: item_id}).aget()
        if resource.owner and getattr(item, resource.owner) != resource.owner_of(
            principal
        ):
            return Forbidden("You cannot change this item.")
        return Forbidden("The item could not be changed.")

    def store(
        self,
        values: dict[str, Any],
        principal: Any,  # noqa: ARG002
    ) -> Model | Awaitable[Model]:
        return self.resource.model.acreate(**values)

    def change(
        self, item: Any, scoped: QuerySet[Any], values: dict[str, Any], principal: Any
    ) -> Any | Awaitable[Any]:
        return self.apply_change(item, scoped, values, principal)

    async def apply_change(
        self, item: Any, scoped: QuerySet[Any], values: dict[str, Any], principal: Any
    ) -> Any:
        if item.has_save_effects():
            # Hooks and events run, and the UPDATE carries the scope, so a row
            # that left it since it was read is refused, as on the unhooked path.
            try:
                return await item.aupdate_within(scoped, **values)
            except item.NotFound:
                raise await self.refuse(
                    getattr(item, item.__primary_key__), principal
                ) from None
        if values and not await scoped.aupdate(values):
            raise await self.refuse(getattr(item, item.__primary_key__), principal)
        return item

    def remove(
        self,
        item: Any,  # noqa: ARG002
        scoped: QuerySet[Any],
        principal: Any,  # noqa: ARG002
    ) -> bool | Awaitable[bool]:
        return self.apply_removal(scoped)

    async def apply_removal(self, scoped: QuerySet[Any]) -> bool:
        return bool(await scoped.adelete())

    async def scoped_rows(self, principal: Any = None) -> Any:
        """The rows a handwritten action may touch: ``get_queryset`` narrowed by
        the row scope, like the generated detail. Pass it to
        ``row.aupdate_within(rows, ...)`` to write inside the same boundary."""
        return _scoped_query(
            self,
            await self.call_hook("get_queryset", principal),
            principal,
            hook="get_queryset",
        )

    async def scoped_row(self, item_id: Any, principal: Any = None) -> Any:
        """One row of ``scoped_rows``; a missing id and another owner's row are
        the same 404."""
        rows = await self.scoped_rows(principal)
        _check_key_range(self.resource.model, item_id)
        return await rows.filter(
            **{self.resource.model.__primary_key__: item_id}
        ).aget()

    def overrides(self, name: str) -> bool:
        """Whether this resource replaces the hook ``name``."""
        return getattr(type(self), name) is not getattr(CrudBase, name)

    async def call_hook(self, name: str, *arguments: Any) -> Any:
        """Run overrides as async, or on the bounded executor when sync."""
        if not self.overrides(name):
            return await self.call_default_hook(name, *arguments)
        return await self.call_custom_hook(name, *arguments)

    async def call_default_hook(self, name: str, *arguments: Any) -> Any:
        result = getattr(self, name)(*arguments)
        if name not in {
            "get_queryset",
            "filter_queryset",
            "written_queryset",
            "link_queryset",
        } and inspect.isawaitable(result):
            return await result
        return result

    async def call_custom_hook(self, name: str, *arguments: Any) -> Any:
        hook = getattr(self, name)
        if inspect.iscoroutinefunction(hook):
            return await hook(*arguments)
        runner = hook_runner()
        if runner is None:
            raise RuntimeError("a sync CRUD hook needs a running Hinoki request")
        result = await runner(hook, *arguments)
        if inspect.isawaitable(result) and not isinstance(result, QuerySet):
            return await result
        return result


def detached(value: Any) -> Any:
    """A copy of a mutable input value; an immutable one is returned as it is."""
    if isinstance(value, list | dict | set | Schema):
        return copy.deepcopy(value)
    return value


def item_type(model: type[Model]) -> Any:
    return typing.get_type_hints(model)[model.__primary_key__]


def declare(
    template: Callable[..., Any],
    name: str,
    hints: dict[str, Any],
    route: tuple[str, str, Options],
    item_name: str = "item_id",
) -> Callable[..., Any]:
    method, path, options = route
    function = RouteDeclaration(method, path, options)(
        specialize(template, hints, name, item_name)
    )
    setattr(function, GENERATED, True)
    return function


def check_cursor_order(resource: _CrudConfig) -> None:
    """Fail at registration when the model's own ordering cannot carry a cursor;
    a custom ``get_queryset`` ordering is still checked on each request."""
    try:
        cursor_order(resource.model.all())
    except FieldError as exc:
        raise RegistrationError(
            f"{resource.model.__name__}: list cannot use CursorPagination: {exc}"
        ) from exc


def _list_shape(resource: _CrudConfig) -> tuple[Any, Any, Callable[..., Any]]:
    if isinstance(resource.pagination, CursorPagination):
        check_cursor_order(resource)
        return CursorPage, CursorParams, list_cursor_rows
    if isinstance(resource.pagination, LimitOffsetPagination):
        return OffsetPage, OffsetParams, list_offset_rows
    return Page, PageParams, list_rows


def read_routes(resource: _CrudConfig, key: Any) -> dict[str, Callable[..., Any]]:
    page_cls, params_cls, template = _list_shape(resource)
    page = page_cls[resource.read]
    item_path = f"/{{{resource.item_name}}}"
    listed = Options(
        access=resource.access_for("list"),
        access_explicit=resource.access_explicit_for("list"),
        public_reason=resource.public_reason_for("list"),
        cors=resource.cors,
        **resource.documentation("list"),
    )
    listing = dataclasses.replace(listed, pagination=resource.pagination)
    shown = Options(
        access=resource.access_for("retrieve"),
        access_explicit=resource.access_explicit_for("retrieve"),
        public_reason=resource.public_reason_for("retrieve"),
        cors=resource.cors,
        errors=declared_errors(resource.errors, "retrieve"),
        **resource.documentation("retrieve"),
    )
    return {
        "list": declare(
            template,
            "list",
            {
                "request": Request,
                "page": params_cls,
                **({"filters": resource.filters} if resource.filters else {}),
                **caller_hint(resource, "list"),
                "return": page,
            },
            ("GET", "/", listing),
        ),
        "retrieve": declare(
            retrieve_row,
            "retrieve",
            {
                "request": Request,
                resource.item_name: key,
                **({"filters": resource.item_filters} if resource.item_filters else {}),
                **caller_hint(resource, "retrieve"),
                "return": resource.retrieve_schema,
            },
            ("GET", item_path, shown),
            resource.item_name,
        ),
    }


def caller_hint(resource: _CrudConfig, action: str) -> dict[str, Any]:
    return {"principal": Caller[Any]} if resource.access_for(action) else {}


def write_routes(resource: _CrudConfig, key: Any) -> dict[str, Callable[..., Any]]:
    def writes(action: str, status: int | None = None) -> Options:
        options = Options(
            access=resource.access_for(action),
            access_explicit=resource.access_explicit_for(action),
            public_reason=resource.public_reason_for(action),
            atomic=True,
            cors=resource.cors,
            errors=declared_errors(resource.errors, action),
            validation_mapped=maps_validation_class(resource.errors, action),
            input_errors=resource.input_errors,
            **resource.documentation(action),
        )
        return dataclasses.replace(options, status=status) if status else options

    item_path = f"/{{{resource.item_name}}}"
    found: dict[str, Callable[..., Any]] = {}
    if resource.create:
        hints = {"request": Request, "data": resource.create}
        hints |= caller_hint(resource, "create") | {"return": resource.read}
        route = ("POST", "/", writes("create", 201))
        found["create"] = declare(create_row, "create", hints, route)
    if resource.update:
        body = (
            cast(Any, Deferred)[resource.update]
            if resource.deferred_update
            else resource.update
        )
        hints = {"request": Request, resource.item_name: key, "data": body}
        hints |= caller_hint(resource, "update") | {"return": resource.read}
        found["update"] = declare(
            update_row,
            "update",
            hints,
            (resource.update_method, item_path, writes("update")),
            resource.item_name,
        )
    if resource.deletable:
        hints = {"request": Request, resource.item_name: key}
        hints |= caller_hint(resource, "delete") | {"return": type(None)}
        route = ("DELETE", item_path, writes("delete", 204))
        found["delete"] = declare(
            delete_row, "delete", hints, route, resource.item_name
        )
    return found


async def restore_row(
    self: CrudBase, request: Request, item_id: Any, principal: Any = None
) -> Any:
    resource = self.resource
    key = {resource.model.__primary_key__: item_id}
    _check_key_range(resource.model, item_id)
    query = _scoped_query(
        self,
        await self.call_hook("get_queryset", principal),
        principal,
        hook="get_queryset",
    )
    scoped = query.deleted_instead().filter(**key)
    if resource.owner:
        scoped = scoped.filter(**{resource.owner: resource.owner_of(principal)})
    if not await scoped.aexists():  # refused before anything locks it
        raise resource.model.NotFound(f"{resource.model.__name__} not found")
    # Lock the row alone (a scope may join, which not every database can lock),
    # so it cannot change hands between the scoped read and the write.
    await resource.model.with_deleted().filter(**key).for_update().afirst()
    scoped = await scoped.lock_for_write(item_id, hold=True)
    row = await scoped.aget_current()
    restored = await row.arestore()
    await record_audit(self, "restore", restored, principal)
    return await self.call_hook("to_schema", restored)


def restore_route(resource: _CrudConfig) -> Callable[..., Any]:
    key = item_type(resource.model)
    options = Options(
        access=resource.access_for("update"),
        access_explicit=resource.access_explicit_for("update"),
        public_reason=resource.public_reason_for("update"),
        atomic=True,
        cors=resource.cors,
        errors=declared_errors(resource.errors, "update"),
        validation_mapped=maps_validation_class(resource.errors, "update"),
        **resource.documentation("update"),
    )
    hints = {"request": Request, resource.item_name: key}
    hints |= caller_hint(resource, "update") | {"return": resource.read}
    route = ("POST", f"/{{{resource.item_name}}}/restore", options)
    return declare(restore_row, "restore", hints, route, resource.item_name)


def generate(resource: _CrudConfig) -> dict[str, Callable[..., Any]]:
    """The generated actions of ``resource``, by name."""
    key = item_type(resource.model)
    found = {**read_routes(resource, key), **write_routes(resource, key)}
    for action in found.values():
        setattr(action, DECLARED_AT, resource.declared_at)
        setattr(action, REPEATABLE, action)
    return {name: route for name, route in found.items() if name not in resource.omit}


@dataclasses.dataclass(frozen=True, kw_only=True)
class CrudAccess:
    """Per-action access for ``crud(access=...)``.

    An action without its own entry uses ``default``; ``None`` means public.
    """

    default: Access | Public | None = None
    list: Access | Public | Unset | None = UNSET
    retrieve: Access | Public | Unset | None = UNSET
    create: Access | Public | Unset | None = UNSET
    update: Access | Public | Unset | None = UNSET
    delete: Access | Public | Unset | None = UNSET

    def _raw(self) -> dict[str, Access | Public | None]:
        found = {name: getattr(self, name) for name in ACTIONS}
        return {
            name: self.default if isinstance(value, Unset) else value
            for name, value in found.items()
        }

    def resolve(self) -> dict[str, Access | None]:
        return {
            name: None if isinstance(value, Public) else value
            for name, value in self._raw().items()
        }

    def resolve_reasons(self) -> dict[str, str | None]:
        return {
            name: value.reason if isinstance(value, Public) else None
            for name, value in self._raw().items()
        }


CrudErrorKind = Literal["duplicate", "validation", "not_found", "reference"]

# The generated actions on which each kind of failure can happen.
ERROR_KIND_ACTIONS: dict[str, tuple[str, ...]] = {
    "duplicate": ("create", "update"),
    "validation": ("create", "update"),
    "not_found": ("retrieve", "update", "delete"),
    "reference": ("create", "update", "delete"),
}
VALIDATION_STATUS = 422
MIN_MAPPED_STATUS, MAX_MAPPED_STATUS = 400, 499


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class CrudFailure:
    """A failure of a generated CRUD action, handed to a ``CrudErrors`` function.

    ``constraint`` is the database's constraint name on PostgreSQL and ``None`` on
    SQLite and MySQL. It is for the function to branch on, never for the answer.
    ``error`` is the original exception.
    """

    kind: CrudErrorKind
    action: CrudAction
    model: type[Model]
    constraint: str | None
    error: Exception


ErrorChoice = type[APIError] | Callable[[CrudFailure], APIError | None]


@dataclasses.dataclass(frozen=True, kw_only=True)
class CrudErrors:
    """The answers one ``crud(...)`` resource gives to constraint failures.

    A field left out keeps today's answer. Each takes an ``APIError`` subclass
    (built with no arguments: its status, code and message are the answer) or a
    synchronous function ``(CrudFailure) -> APIError | None``, where ``None`` keeps
    the default answer.

    - ``duplicate``: a ``UniqueViolation`` on create or update (default
      ``409 unique_conflict``).
    - ``validation``: any ``ValidationError`` of create or update, including body and
      path binding and the model and link errors (default ``422 validation_error``).
      A class is built with the problems as ``details``.
    - ``not_found``: this model's ``NotFound`` on retrieve, update or delete
      (default ``404 not_found``).
    - ``reference``: a ``ForeignKeyViolation`` on create or update, or a
      ``ForeignKeyViolation`` or ``ProtectedError`` on delete.

    ``declares`` lists the classes the functions may return, so the OpenAPI
    document, MCP and ``strict_errors`` know them. Answers are 4xx only and never
    commit. A resource's mapping wins over ``app.error_handler(...)``.
    """

    duplicate: ErrorChoice | None = None
    validation: ErrorChoice | None = None
    not_found: ErrorChoice | None = None
    reference: ErrorChoice | None = None
    declares: tuple[type[APIError], ...] = ()


def answer_problem(answer: object) -> str | None:
    """Why ``answer`` cannot be a mapped CRUD answer, or ``None`` when it can."""
    if not isinstance(answer, APIError):
        return "is not an APIError"
    status = answer.status
    if (
        isinstance(status, bool)
        or not isinstance(status, int)
        or not MIN_MAPPED_STATUS <= status <= MAX_MAPPED_STATUS
    ):
        return "does not have a 4xx status"
    if answer.commit:
        return "commits (commit=True)"
    return None


def check_answer_class(kind: str, cls: type[APIError]) -> None:
    label = f"crud(...) errors={kind}= {cls.__name__}"
    if kind == "validation" and cls.details_schema is not None:
        raise RegistrationError(
            f"{label} has a details_schema, but the problems are its details; "
            "give a class without one or a function"
        )
    try:
        sample = cls(details=[]) if kind == "validation" else cls()
    except Exception as exc:
        raise RegistrationError(
            f"{label} cannot be built without arguments "
            f"({type(exc).__name__}); give a function instead"
        ) from None
    if (problem := answer_problem(sample)) is not None:
        raise RegistrationError(f"{label} {problem}")
    if kind != "validation" and sample.status == VALIDATION_STATUS:
        raise RegistrationError(
            f"{label} answers 422, which is the validation answer; "
            "give it another 4xx status"
        )


def check_error_choice(kind: str, choice: object) -> None:
    if isinstance(choice, type):
        if not issubclass(choice, APIError):
            raise RegistrationError(
                f"crud(...) errors={kind}= takes an APIError subclass or a function"
            )
        check_answer_class(kind, choice)
        return
    call = getattr(choice, "__call__", None)  # noqa: B004 - also a callable object
    if not callable(choice):
        raise RegistrationError(
            f"crud(...) errors={kind}= takes an APIError subclass or a function"
        )
    if inspect.iscoroutinefunction(choice) or inspect.iscoroutinefunction(call):
        raise RegistrationError(
            f"crud(...) errors={kind}= takes a synchronous function, not a coroutine"
        )


def check_crud_input_errors(
    value: object, errors: CrudErrors | None, active: set[str]
) -> InputErrors | None:
    """The ``input_errors=`` of ``crud(...)``, refused when it would compete
    with ``errors=CrudErrors(validation=...)`` or has no action to answer for."""
    if value is None:
        return None
    if not isinstance(value, InputErrors):
        raise RegistrationError("crud(...) input_errors= takes errors.InputErrors(...)")
    if not active.intersection(ERROR_KIND_ACTIONS["validation"]):
        raise RegistrationError(
            "crud(...) input_errors= needs a generated create or update action"
        )
    if errors is not None and errors.validation is not None:
        raise RegistrationError(
            "crud(...) input_errors= and errors=CrudErrors(validation=...) both "
            "answer invalid input; keep one"
        )
    if value.defer and "update" not in active:
        raise RegistrationError(
            "crud(...) input_errors=InputErrors(defer=...) needs a generated update"
        )
    return check_input_errors(value)


def check_crud_errors(errors: object, active: set[str]) -> CrudErrors | None:
    """The ``errors=`` of ``crud(...)``, refused at declaration when it cannot work."""
    if errors is None:
        return None
    if not isinstance(errors, CrudErrors):
        raise RegistrationError(
            "crud(...) errors= takes CrudErrors(...), not a tuple of classes: "
            "the route decorators' errors=(...) only documents answers"
        )
    for kind, actions in ERROR_KIND_ACTIONS.items():
        choice = getattr(errors, kind)
        if choice is None:
            continue
        if not active.intersection(actions):
            raise RegistrationError(
                f"crud(...) errors={kind}= needs a generated "
                f"{' or '.join(actions)} action"
            )
        check_error_choice(kind, choice)
    declares = errors.declares
    if not isinstance(declares, tuple) or not all(
        isinstance(item, type) and issubclass(item, APIError) for item in declares
    ):
        raise RegistrationError(
            "crud(...) errors.declares= takes a tuple of APIError subclasses"
        )
    if not isinstance(errors.validation, type) and any(
        getattr(item, "status", None) == VALIDATION_STATUS for item in declares
    ):
        raise RegistrationError(
            "crud(...) errors.declares= holds a 422 class, which would replace "
            "the documented validation answer that stays possible: map "
            "validation= to a class, or use another status"
        )
    return errors


def declared_errors(
    errors: CrudErrors | None, action: str
) -> tuple[type[APIError], ...]:
    """The classes the OpenAPI document, MCP and ``strict_errors`` list for
    ``action``: the classes given directly where their kind applies, and
    ``declares`` where a function applies."""
    if errors is None:
        return ()
    found: list[type[APIError]] = []
    function_applies = False
    for kind, actions in ERROR_KIND_ACTIONS.items():
        choice = getattr(errors, kind)
        if action not in actions or choice is None:
            continue
        if isinstance(choice, type):
            found.append(choice)
        else:
            function_applies = True
    if function_applies:
        found.extend(errors.declares)
    return tuple(dict.fromkeys(found))


def maps_validation_class(errors: CrudErrors | None, action: str) -> bool:
    """Whether a class answers every validation failure of ``action``."""
    return (
        errors is not None
        and action in ERROR_KIND_ACTIONS["validation"]
        and isinstance(errors.validation, type)
    )


def enabled(config: _CrudConfig, action: str) -> bool:
    """Whether ``config`` generates ``action`` (reads always, writes by schema)."""
    return {
        "create": config.create is not None,
        "update": config.update is not None,
        "delete": config.deletable,
    }.get(action, True)


def rebind_class_cells(old: type, new: type) -> None:
    """Point zero-argument ``super()`` and ``__class__`` in the methods at the
    class that was built, not the decorated one that is discarded."""
    for value in vars(old).values():
        parts = (
            (value.fget, value.fset, value.fdel)
            if isinstance(value, property)
            else (value,)
        )
        for part in parts:
            function = getattr(part, "__func__", part)
            for cell in getattr(function, "__closure__", None) or ():
                with contextlib.suppress(ValueError):  # an empty cell
                    if cell.cell_contents is old:
                        cell.cell_contents = new


class CrudDeclaration:
    """What ``crud(...)`` returns: include it for plain CRUD, or apply it to a
    class that adds hooks and handwritten actions."""

    def __init__(
        self, config: _CrudConfig, path: str, module: str = __name__, name: str = ""
    ) -> None:
        self.config = config
        self.path = path
        prefix, _, short = name.rpartition(".")
        self.module = prefix or module
        self.name = short or f"{config.model.__name__}Crud"
        self.named = bool(name)
        self.generated = [
            name
            for name in ACTIONS
            if name not in config.omit and enabled(config, name)
        ]
        self.built: type[CrudBase] | None = None
        self.bases: tuple[type[API], ...] = ()

    def api(self) -> type[CrudBase]:
        """The generated API class (built once), named after the module that
        declared it (or ``name=``) so rules scoped to that module see its actions."""
        if self.built is None:
            self.built = self.build(self.name, {"__module__": self.module})
        return self.built

    def __call__[T: API](self, cls: type[T]) -> type[T]:
        if self.named:
            raise RegistrationError(
                f"{cls.__name__}: name= is for the function form; "
                "the decorated class keeps its own name"
            )
        check_crud_bases(cls, self.generated)
        names = set(vars(cls))
        both = sorted(names & set(self.generated))
        if both:
            raise RegistrationError(
                f"{cls.__name__}: {both} are both generated and handwritten; "
                "omit=... the generated action or rename the handwritten one"
            )
        extra = sorted(names & set(INTERNAL_HOOKS))
        if extra:
            raise RegistrationError(
                f"{cls.__name__}: {extra} are internal helpers, not hooks; "
                f"the hooks are {', '.join(HOOKS)}"
            )
        self.config = apply_ownership(self.config, cls)
        skip = {"__dict__", "__weakref__"}
        self.bases = cast(tuple[type[API], ...], cls.__bases__)
        built = self.build(
            cls.__name__, {k: v for k, v in vars(cls).items() if k not in skip}
        )
        rebind_class_cells(cls, built)
        return cast(type[T], built)

    def build(self, name: str, namespace: dict[str, Any]) -> type[CrudBase]:
        bases = tuple(base for base in self.bases if base is not API)
        # the rebuilt class states again the defaults the original class stated
        kept = namespace.pop("__action_defaults__", ActionDefaults()).stated()
        return cast(
            type[CrudBase],
            types.new_class(
                name,
                (*bases, CrudBase),
                {"path": self.path, "resource": self.config, **kept},
                lambda body: body.update(namespace),
            ),
        )


RESERVED_ITEM_NAMES = frozenset(
    {"self", "request", "data", "principal", "page", "filters"}
)


def check_update_method(method: str) -> Literal["PATCH", "PUT"]:
    if method not in ("PATCH", "PUT"):
        raise RegistrationError(
            f"crud(...) update_method must be 'PATCH' or 'PUT', got {method!r}"
        )
    return cast(Literal["PATCH", "PUT"], method)


def check_item_name(item_name: str) -> str:
    if (
        not isinstance(item_name, str)
        or not item_name.isidentifier()
        or item_name in RESERVED_ITEM_NAMES
    ):
        raise RegistrationError(f"crud(...) invalid item_name={item_name!r}")
    return item_name


def check_operation_ids(operation_ids: Mapping[str, str] | None) -> dict[str, str]:
    if operation_ids is None:
        return {}
    unknown = sorted(set(operation_ids) - set(ACTIONS))
    if unknown:
        raise RegistrationError(
            f"crud(...) operation_ids= keys must be from {list(ACTIONS)}, not {unknown}"
        )
    result: dict[str, str] = {}
    for action, op_id in operation_ids.items():
        if not isinstance(op_id, str) or not op_id:
            raise RegistrationError(
                f"crud(...) operation_ids[{action!r}] must be a non-empty string"
            )
        result[action] = op_id
    return result


def resolve_crud_access(
    access: Access | CrudAccess | Public | None,
) -> tuple[dict[str, Access | None], dict[str, str | None], frozenset[str]]:
    """Per-action policy, ``Public`` reason, and explicitly stated action maps
    for ``crud(...)``."""
    if isinstance(access, CrudAccess):
        stated = (
            frozenset(ACTIONS)
            if access.default is not None
            else frozenset(
                name for name in ACTIONS if not isinstance(getattr(access, name), Unset)
            )
        )
        return access.resolve(), access.resolve_reasons(), stated
    if isinstance(access, Public):
        return (
            dict.fromkeys(ACTIONS, None),
            dict.fromkeys(ACTIONS, access.reason),
            frozenset(ACTIONS),
        )
    stated = frozenset(ACTIONS) if access is not None else frozenset()
    return dict.fromkeys(ACTIONS, access), dict.fromkeys(ACTIONS, None), stated


def apply_class_access(
    config: _CrudConfig, class_access: Access | Unset | None
) -> _CrudConfig:
    """Let generated actions with no policy of their own inherit the class
    ``access=`` default, leaving explicit policies, ``Public(...)`` and
    explicit ``CrudAccess(action=None)`` untouched."""
    if isinstance(class_access, Unset) or class_access is None:
        return config
    inherited = frozenset(
        action for action in ACTIONS if action not in config.access_stated
    )
    if not inherited:
        return config
    actions = {
        action: (class_access if action in inherited else config.access_for(action))
        for action in ACTIONS
    }
    return dataclasses.replace(
        config,
        access=actions["create"],
        read_access=actions["list"],
        actions=actions,
        inherited_access=inherited,
    )


def public_names(schema: type[Any]) -> tuple[str, ...]:
    """The wire names a schema shows, computed fields included."""
    names = [spec.wire_name for spec in schema_fields(schema).values()]
    names += [spec.wire_name for spec in schema_computed_fields(schema).values()]
    return tuple(names)


def selection_filters(
    model: type[Model],
    read: type[Any],
    detail: type[Any] | None,
    filters: type[FilterSet] | None,
    fields: bool | Sequence[str],
    pagination: Pagination,
) -> tuple[type[FilterSet] | None, type[FilterSet] | None]:
    """The list and detail ``FilterSet`` that carry ``?fields=``: the declared
    filters plus a ``Select`` over the public schema (or the names given)."""
    if not fields:
        return filters, None
    envelope = getattr(pagination, "envelope", None)
    if envelope is not None and not (
        isinstance(envelope, type) and issubclass(envelope, ItemsPage)
    ):
        raise RegistrationError(
            f"{model.__name__}: fields=... cannot be combined with a custom "
            "pagination envelope"
        )
    if isinstance(fields, str):
        raise RegistrationError("crud(...) fields= takes True or a sequence of names")

    def build(schema: type[Any], base: type[FilterSet] | None) -> type[FilterSet]:
        shown = public_names(schema)
        wanted = tuple(fields) if isinstance(fields, Sequence) else shown
        unknown = [name for name in wanted if name not in shown]
        if unknown:
            raise RegistrationError(
                f"{model.__name__}: fields={unknown} are not in the public schema "
                f"{schema.__name__}"
            )
        members: dict[str, Any] = {
            "select": Select(*wanted),
            "__module__": model.__module__,
        }
        if base is None:
            members["extra"] = "ignore"
        return type(f"{model.__name__}Select", (base or FilterSet,), members)

    return build(read, filters), build(detail or read, None)


def crud(  # noqa: PLR0913 - each keyword is an independent CRUD option
    model: type[Model],
    *,
    path: str,
    read: type[Schema],
    detail: type[Schema] | None = None,
    create: type[Schema] | None = None,
    update: type[Schema] | None = None,
    delete: bool = False,
    access: Access | CrudAccess | Public | None = None,
    public_writes: bool = False,
    owner: str = "",
    identity_key: Callable[[Any], Any] = attrgetter("id"),
    assign: Mapping[str, Callable[[Any], Any]] | None = None,
    pagination: Pagination = PageNumberPagination(),  # noqa: B008
    filters: type[FilterSet] | None = None,
    omit: Sequence[CrudAction | Crud] = (),
    name: str | None = None,
    cors: Cors | None = None,
    include_in_schema: bool | Mapping[str, bool] = True,
    tags: Sequence[str] = (),
    deprecated: bool | date = False,
    scope: RowScope[Any, Any] | None = None,
    links: Mapping[str, Callable[[Any], QuerySet[Any]] | RowScope[Any, Any]]
    | None = None,
    item_name: str = "item_id",
    update_method: Literal["PATCH", "PUT"] = "PATCH",
    operation_ids: Mapping[str, str] | None = None,
    stable_order: bool = True,
    errors: CrudErrors | None = None,
    input_errors: InputErrors | None = None,
    fields: bool | Sequence[str] = False,
    lock_item: bool = False,
) -> CrudDeclaration:
    """Declare generated CRUD for ``model``.

    ``app.include(crud(...))`` mounts the generated actions; ``@crud(...)`` on a
    class adds the hooks (``get_queryset``, ``to_schema``, ``written_queryset``,
    ``store``, ``change``, ``remove``) and handwritten actions.
    A single ``Access`` protects every action; ``CrudAccess`` sets them apart.
    ``name=`` names the generated class (``"ArchiveCrud"``) or its module and
    class (``"notes.apps.archive.ArchiveCrud"``) that rules and MCP patterns match.
    ``cors=http.Cors(...)`` gives every generated action that CORS policy instead
    of the application's. ``filters=`` takes a ``FilterSet`` subclass: the list then
    accepts the filters, ordering and search it declares.
    ``omit=`` drops any generated action (``"list"``, ``"retrieve"``,
    ``"create"``, ``"update"``, ``"delete"``) so it can be omitted or
    handwritten instead.
    ``include_in_schema=False`` leaves every generated action out of the OpenAPI
    document; ``include_in_schema={"delete": False}`` leaves out
    only the named actions. ``tags`` and ``deprecated`` apply to every action.
    Left-out actions are still served and protected by their access.
    ``links={"tags": all_rows(Tag)}`` scopes the targets a many-to-many ids field
    (``tag_ids``) may link and show: a function of the caller's user that returns
    a ``QuerySet`` of the target. Every ids field needs an entry.
    ``lock_item=True`` locks the row before ``change`` and ``remove`` read it, so
    they decide from the row as it is; code that locks a parent of the row must
    then lock the row first.
    ``stable_order=False`` stops the list from appending the primary key to its
    order, so an unordered query reaches the database unordered (``CursorPagination``
    needs an order and refuses it); pages are then not stable under writes.
    ``errors=CrudErrors(...)`` gives this resource its own answers to duplicate,
    validation, not-found and foreign-key failures.
    ``input_errors=InputErrors(...)`` answers invalid input of the generated
    create and update like the route decorators do. With ``defer=`` the update
    checks those constraints after the access policy and the row lookup, so a
    missing user, a foreign row or an unknown id answers before them.
    ``fields=True`` lets the list and the detail take ``?fields=id,title`` and answer
    only those fields of the public schema; ``fields=("id", "title")`` narrows the
    allowlist. Names outside it are a 422, so a request never shows a field the
    schema leaves out. Combines with ``ItemsPage`` envelopes, and pairs with the
    ``resolve_fields(self, item, fields, principal)`` hook for on-demand or
    protected fields. Not combined with opaque callable pagination envelopes.
    """
    if isinstance(omit, str | bytes):
        raise RegistrationError(
            "crud(...) omit= takes a sequence of action names, not a string"
        )
    omitted = [str(action) for action in omit]
    unknown = sorted(set(omitted) - set(ACTIONS))
    if unknown:
        raise RegistrationError(
            f"crud(...) omit= takes action names from {list(ACTIONS)}, not {unknown}"
        )
    if name is not None:
        check_name(name)
    if filters is not None and not (
        isinstance(filters, type) and issubclass(filters, FilterSet)
    ):
        raise RegistrationError("crud(...) filters= takes a FilterSet subclass")
    if scope is not None and not isinstance(scope, RowScope):
        raise RegistrationError("crud(...) scope= takes a RowScope")
    try:
        check_tags(tags)
        check_deprecated(deprecated)
        shown = schema_visibility(include_in_schema)
    except ValueError as exc:
        raise RegistrationError(f"crud(...) {exc}") from exc
    actions, public_reasons, access_stated = resolve_crud_access(access)
    callable_links = {
        key: value
        for key, value in (links or {}).items()
        if not isinstance(value, RowScope)
    }
    row_link_scopes = {
        key: value
        for key, value in (links or {}).items()
        if isinstance(value, RowScope)
    }
    filters, item_filters = selection_filters(
        model, read, detail, filters, fields, pagination
    )
    checked_item_name = check_item_name(item_name)
    checked_op_ids = check_operation_ids(operation_ids)
    active = {
        action
        for action in ACTIONS
        if action not in omitted
        and {"create": create, "update": update, "delete": delete}.get(action, True)
    }
    checked_errors = check_crud_errors(errors, active)
    checked_inputs = check_crud_input_errors(input_errors, checked_errors, active)
    effective_stable = stable_order and getattr(pagination, "stable", True)
    config = _CrudConfig(
        declared_at=_declaration_site(),
        model=model,
        read=read,
        detail=detail,
        create=create,
        update=update,
        deletable=delete,
        access=actions["create"],
        read_access=actions["list"],
        public_writes=public_writes,
        owner=owner,
        identity_key=identity_key,
        assign=assign or {},
        pagination=pagination,
        filters=filters,
        item_filters=item_filters,
        actions=actions,
        public_reasons=public_reasons,
        omit=frozenset(omitted),
        cors=cors,
        schema_shown=shown,
        tags=check_tags(tags),
        deprecated=deprecated,
        row_scope=scope,
        links=callable_links,
        link_scopes=row_link_scopes,
        item_name=checked_item_name,
        update_method=check_update_method(update_method),
        operation_ids=checked_op_ids,
        stable_order=effective_stable,
        lock_item=lock_item,
        errors=checked_errors,
        input_errors=checked_inputs,
        access_stated=access_stated,
    )
    return CrudDeclaration(config, path, declaring_module(), name or "")


@dataclasses.dataclass(frozen=True, slots=True)
class AllRows[T: Model]:
    """A ``links=`` entry that lets the caller link every row of ``model``."""

    model: type[T]

    def __call__(self, user: object) -> QuerySet[T]:  # noqa: ARG002 - the scope ignores the caller
        return self.model.all()


@dataclasses.dataclass(frozen=True, slots=True)
class OwnedRows[T: Model]:
    """A ``links=`` entry that lets the caller link and see the rows of
    ``model`` whose ``column`` holds the caller's id."""

    model: type[T]
    column: str

    def __call__(self, owner: object) -> QuerySet[T]:
        return self.model.filter(**{self.column: owner})


def all_rows[T: Model](model: type[T]) -> Callable[[object], QuerySet[T]]:
    """A ``links=`` entry that lets the caller link every row of ``model``: the
    explicit choice for targets that are not private to anyone."""
    return AllRows(model)


def own_rows[T: Model](model: type[T], column: str) -> Callable[[object], QuerySet[T]]:
    """A ``links=`` entry that lets the caller link and see only the rows of
    ``model`` whose text ``column`` holds the caller's id (``Caller.id``). It
    needs access on every action, and generated CRUD keeps it on the native
    lane."""
    return OwnedRows(model, column)


def schema_visibility(value: bool | Mapping[str, bool]) -> dict[str, bool]:
    """``include_in_schema`` of ``crud(...)`` as one flag per generated action."""
    if isinstance(value, Mapping):
        unknown = sorted(set(value) - set(ACTIONS))
        if unknown:
            raise ValueError(f"include_in_schema= names unknown actions {unknown}")
        return {a: check_flag("include_in_schema", value.get(a, True)) for a in ACTIONS}
    return dict.fromkeys(ACTIONS, check_flag("include_in_schema", value))


def check_name(name: str) -> None:
    if not all(part.isidentifier() for part in name.split(".")):
        raise RegistrationError(
            f"crud(...) name={name!r} must be a class name or module.Class"
        )


def declaring_module() -> str:
    """The module that declared the ``crud(...)`` value: the caller's module, or,
    when the caller is a helper function run from a module's top level, that
    module (one hop, so a shared factory names actions after the feature)."""
    frame = inspect.currentframe()
    caller = frame.f_back.f_back if frame and frame.f_back else None
    if caller is None:
        return __name__  # pragma: no cover - a frame always has a caller here
    outer = caller.f_back
    if (
        caller.f_code.co_name != "<module>"
        and outer is not None
        and outer.f_code.co_name == "<module>"
    ):
        caller = outer
    return str(caller.f_globals.get("__name__", __name__))
