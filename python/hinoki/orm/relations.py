"""Relation metadata and the descriptor that reads loaded relations.

A relation is never fetched by attribute access: the descriptor returns what
``select_related`` / ``prefetch_related`` stored on the instance and raises
``RelationNotLoaded`` otherwise.
"""

from __future__ import annotations

import dataclasses
import enum
from typing import TYPE_CHECKING, Any, Protocol, Self, overload

from hinoki.errors import RelationNotLoaded

if TYPE_CHECKING:
    from hinoki.orm import Model, QuerySet
    from hinoki.orm.queryset import SubQuery


class OnDelete(enum.Enum):
    """What the database does with the rows that reference a deleted row."""

    RESTRICT = "restrict"
    """Refuse the delete while referencing rows exist."""
    CASCADE = "cascade"
    """Delete the referencing rows too."""
    SET_NULL = "set_null"
    """Set the column to NULL; the field must be annotated ``| None``."""
    NO_ACTION = "no_action"
    """Like ``RESTRICT``, checked by the database at the end of the statement."""
    PROTECT = "protect"
    """Refuse the delete while any row references it, even a row the same delete
    would remove. Only with ``enforce="python"``: SQL has no such rule."""


@dataclasses.dataclass(frozen=True, slots=True)
class Referrer:
    """A python-enforced foreign key seen from the model it references: deleting a
    row of that model applies ``rule`` to the rows of ``model`` whose ``column``
    holds its key."""

    model: type[Model]
    column: str
    rule: str


# The SQL keyword for each rule, by the value stored in the migration state.
ON_DELETE = {
    "restrict": "RESTRICT",
    "cascade": "CASCADE",
    "set_null": "SET NULL",
    "no_action": "NO ACTION",
}
ALIAS_PREFIX = "rel_"
CASCADE_ROWS_CEILING = 1_000_000
"""Highest cascade bound a model or a call may ask for."""


def valid_cascade_bound(limit: object) -> bool:
    return type(limit) is int and 1 <= limit <= CASCADE_ROWS_CEILING


STORE = "hinoki_related"


@dataclasses.dataclass(frozen=True, slots=True)
class Relation:
    """One side of a foreign key.

    Forward (``forward=True``): ``model`` is the referenced model and ``column``
    the local foreign-key column. Reverse: ``model`` is the model that holds
    ``column``, pointing back at the owner.
    """

    name: str
    model: type[Model]
    column: str
    forward: bool
    one_to_one: bool = False


class LinkEnd(Protocol):
    """One end of a many-to-many relation, as the query layer uses it."""

    @property
    def name(self) -> str: ...

    @property
    def source(self) -> type[Model]: ...

    @property
    def target(self) -> type[Model]: ...

    @property
    def bridge(self) -> type[Model]: ...

    @property
    def forward(self) -> bool: ...

    @property
    def max_items(self) -> int: ...

    @property
    def ids_name(self) -> str: ...

    @property
    def declared(self) -> str: ...

    def subquery(self, items: list[tuple[str, Any]]) -> SubQuery: ...

    def check_within(self, query: QuerySet[Any]) -> None: ...

    async def prefetch(
        self, instances: list[Any], within: QuerySet[Any] | None
    ) -> None: ...


@dataclasses.dataclass(frozen=True, slots=True)
class Hidden:
    """A loaded forward relation whose row is soft-deleted: it reads as
    ``None`` while the foreign key still holds ``key``."""

    key: Any


def forward_value(model: type[Model], key: Any, found: Any) -> Any:
    """What a loaded forward relation stores: ``found``, or ``Hidden`` when a
    soft-deleting target was not found although the foreign key names one."""
    if found is None and key is not None and model.__soft_delete__ is not None:
        return Hidden(key)
    return found


class Related[T]:
    """Class attribute that serves a loaded relation from the instance.

    The framework installs it for every relation. To have the type checker
    know the attribute, declare it on the model without a value::

        writer: ClassVar[Related[Writer]]
        articles: ClassVar[Related[list[Article]]]
    """

    def __init__(self, name: str, relation: Relation) -> None:
        self.name = name
        self.forward = relation.forward
        self.column = relation.column
        self.key = relation.model.__primary_key__

    @overload
    def __get__(self, instance: None, owner: type | None = None) -> Self: ...

    @overload
    def __get__(self, instance: object, owner: type | None = None) -> T: ...

    def __get__(self, instance: Any, owner: type | None = None) -> Any:
        if instance is None:
            return self
        loaded = instance.__dict__.get(STORE, {})
        if self.name not in loaded:
            how = "select_related" if self.forward else "prefetch_related"
            raise RelationNotLoaded(
                f"{type(instance).__name__}.{self.name} was not loaded: "
                f"query with .{how}({self.name!r})"
            )
        value = loaded[self.name]
        if self.forward and self.stale(instance, value):
            raise RelationNotLoaded(
                f"{type(instance).__name__}.{self.name} was loaded for another "
                f"{self.column}: query again with .select_related({self.name!r})"
            )
        return None if isinstance(value, Hidden) else value

    def stale(self, instance: Any, value: Any) -> bool:
        """The foreign key changed after the relation was loaded."""
        current = getattr(instance, self.column)
        if isinstance(value, Hidden):
            return bool(value.key != current)
        if value is None:
            return current is not None
        return bool(getattr(value, self.key) != current)

    def __set__(self, instance: Any, value: Any) -> None:
        hint = f"; assign {self.column} instead" if self.forward else ""
        raise AttributeError(f"{self.name} is read-only{hint}")


def store(instance: Any, name: str, value: Any) -> None:
    instance.__dict__.setdefault(STORE, {})[name] = value
