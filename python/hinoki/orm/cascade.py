"""Python-side ``on_delete`` for schemas adopted from another framework.

``foreign_key(..., enforce="python")`` leaves the rule out of the database (the
migration declares ``NO ACTION``); ``QuerySet.adelete`` and ``ahard_delete`` of the
referenced model apply it here, inside the caller's transaction. The whole
cascade is collected first, so a ``RESTRICT`` or an oversized cascade refuses
before a row is written.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

from hinoki import core
from hinoki.errors import ModelError
from hinoki.orm.context import current_database
from hinoki.orm.queryset import IN_CHUNK, QuerySet, write_transaction
from hinoki.orm.relations import OnDelete

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from hinoki.orm.model import Model

MAX_CASCADE_ROWS = 10_000
"""Most rows one python-enforced delete may remove or null."""
MAX_CASCADE_DEPTH = 8
"""Deepest chain of python-enforced cascades one delete may follow."""


class ProtectedError(ModelError):
    """A row still references the one being deleted through a ``RESTRICT`` or
    ``NO_ACTION`` python-enforced foreign key. Nothing was deleted."""


class CascadeTooLarge(ModelError):
    """A python-enforced delete would touch more than ``MAX_CASCADE_ROWS`` rows or
    follow more than ``MAX_CASCADE_DEPTH`` levels. Nothing was deleted."""


@dataclasses.dataclass(slots=True)
class Plan:
    """What a cascade does, in the order it must run: children before parents."""

    steps: list[tuple[str, type[Model], str, list[Any]]] = dataclasses.field(
        default_factory=list
    )
    seen: dict[type[Model], set[Any]] = dataclasses.field(default_factory=dict)
    rows: int = 0

    def take(self, model: type[Model], keys: list[Any]) -> list[Any]:
        """The ``keys`` not planned for deletion yet, counted against the bound."""
        known = self.seen.setdefault(model, set())
        fresh = [key for key in keys if key not in known]
        known.update(fresh)
        self.charge(len(fresh))
        return fresh

    def charge(self, rows: int) -> None:
        self.rows += rows
        if self.rows > MAX_CASCADE_ROWS:
            raise CascadeTooLarge(
                f"a python on_delete cascade may touch at most {MAX_CASCADE_ROWS} rows"
            )


async def keys_where(model: type[Model], column: str, values: list[Any]) -> list[Any]:
    """Primary keys of the ``model`` rows whose ``column`` is one of ``values``."""
    key = model.__primary_key__
    database = current_database()
    found: list[Any] = []
    for start in range(0, len(values), IN_CHUNK):
        sql, params = core.compile_query(
            "select",
            model.__table__,
            columns=[key],
            filters=[(column, "in", values[start : start + IN_CHUNK])],
            limit=MAX_CASCADE_ROWS + 1,
            dialect=database.dialect,
        )
        found.extend(row[key] for row in await database.fetch(sql, *params))
    return found


async def collect(
    plan: Plan, model: type[Model], keys: list[Any], depth: int = 0
) -> None:
    """Add to ``plan`` what deleting ``keys`` of ``model`` does to its referrers."""
    if depth > MAX_CASCADE_DEPTH:
        raise CascadeTooLarge(
            f"a python on_delete cascade may follow at most {MAX_CASCADE_DEPTH} levels"
        )
    for ref in model.__referrers__:
        found = await keys_where(ref.model, ref.column, keys)
        if not found:
            continue
        if ref.rule in (OnDelete.RESTRICT.value, OnDelete.NO_ACTION.value):
            raise ProtectedError(
                f"cannot delete {model.__name__}: {ref.model.__name__}.{ref.column} "
                "still references it"
            )
        if ref.rule == OnDelete.SET_NULL.value:
            plan.charge(len(found))
            plan.steps.append(("null", ref.model, ref.column, found))
            continue
        fresh = plan.take(ref.model, found)
        if fresh:
            await collect(plan, ref.model, fresh, depth + 1)
            plan.steps.append(("delete", ref.model, "", fresh))


async def run_step(kind: str, model: type[Model], column: str, keys: list[Any]) -> None:
    for start in range(0, len(keys), IN_CHUNK):
        chunk = keys[start : start + IN_CHUNK]
        if kind == "null":
            await (
                QuerySet(model)
                .filter(**{f"{column}__in": chunk})
                .aupdate({column: None}, returning=False)
            )
        else:
            key = model.__primary_key__
            await QuerySet(model).filter(**{f"{key}__in": chunk}).delete_rows()


async def cascade_delete(
    query: QuerySet[Any], delete_root: Callable[[], Awaitable[int]]
) -> int:
    """``delete_root`` (the delete ``query`` stands for) after applying the
    python-enforced ``on_delete`` rules of the models that reference its rows."""
    database = current_database()
    if database.active() is None:
        raise core.DatabaseError(
            "python on_delete needs atomic: delete inside `async with db.atomic()` "
            "or an atomic route"
        )
    model = query.model
    key = model.__primary_key__
    sql, params = core.compile_query(
        "select",
        model.__table__,
        columns=[key],
        filters=list(query.filters),
        limit=MAX_CASCADE_ROWS + 1,
        dialect=database.dialect,
    )
    roots = [row[key] for row in await database.fetch(sql, *params)]
    plan = Plan()
    plan.take(model, roots)
    await collect(plan, model, roots)
    async with write_transaction(database):
        for step in plan.steps:
            await run_step(*step)
        return await delete_root()
