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
from hinoki.errors import CascadeTooLarge, ProtectedError
from hinoki.orm.context import current_database
from hinoki.orm.queryset import IN_CHUNK, NO_RETURNING, QuerySet
from hinoki.orm.relations import (
    CASCADE_ROWS_CEILING,
    OnDelete,
    valid_cascade_bound,
)

if TYPE_CHECKING:
    from hinoki.orm.model import Model

MAX_CASCADE_ROWS = 10_000
"""Most rows one python-enforced delete may remove or null, unless the model
sets ``__max_cascade_rows__`` or the call passes ``max_cascade_rows``."""
MAX_CASCADE_DEPTH = 8
"""Deepest chain of python-enforced cascades one delete may follow."""

__all__ = [
    "MAX_CASCADE_DEPTH",
    "MAX_CASCADE_ROWS",
    "CascadeTooLarge",
    "Plan",
    "ProtectedError",
    "cascade_delete",
    "collect",
    "keys_where",
    "run_step",
]


@dataclasses.dataclass(slots=True)
class Plan:
    """What a cascade does, in the order it must run: children before parents."""

    steps: list[tuple[str, type[Model], str, list[Any]]] = dataclasses.field(
        default_factory=list
    )
    restrictions: list[tuple[type[Model], type[Model], str, list[Any]]] = (
        dataclasses.field(default_factory=list)
    )
    seen: dict[type[Model], set[Any]] = dataclasses.field(default_factory=dict)
    rows: int = 0
    limit: int = dataclasses.field(default_factory=lambda: MAX_CASCADE_ROWS)

    def take(self, model: type[Model], keys: list[Any]) -> list[Any]:
        """The ``keys`` not planned for deletion yet, counted against the bound."""
        known = self.seen.setdefault(model, set())
        fresh = [key for key in keys if key not in known]
        known.update(fresh)
        self.charge(len(fresh))
        return fresh

    def charge(self, rows: int) -> None:
        self.rows += rows
        if self.rows > self.limit:
            raise CascadeTooLarge(
                f"a python on_delete cascade may touch at most {self.limit} rows"
            )


def lock_clause(dialect: str) -> str:
    """``FOR UPDATE`` where the backend supports row locks on ``SELECT``."""
    return " FOR UPDATE" if dialect != "sqlite" else ""


def row_bound(model: type[Model], asked: int | None) -> int:
    """The bound of one delete: the call's, else the model's, else the default."""
    limit = model.__max_cascade_rows__ if asked is None else asked
    if limit is None:
        return MAX_CASCADE_ROWS
    if not valid_cascade_bound(limit):
        raise ValueError(f"max_cascade_rows must be 1-{CASCADE_ROWS_CEILING}")
    return limit


async def keys_where(
    model: type[Model], column: str, values: list[Any], limit: int | None = None
) -> list[Any]:
    """Primary keys of the ``model`` rows whose ``column`` is one of ``values``,
    at most ``limit + 1`` of them per batch."""
    key = model.__primary_key__
    database = current_database()
    suffix = lock_clause(database.dialect)
    found: list[Any] = []
    for start in range(0, len(values), IN_CHUNK):
        sql, params = core.compile_query(
            "select",
            model.__table__,
            columns=[key],
            filters=[(column, "in", values[start : start + IN_CHUNK])],
            order=[(key, False)],
            limit=(MAX_CASCADE_ROWS if limit is None else limit) + 1,
            dialect=database.dialect,
        )
        found.extend(row[key] for row in await database.afetch(sql + suffix, *params))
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
        found = await keys_where(ref.model, ref.column, keys, plan.limit)
        if not found:
            continue
        if ref.rule == OnDelete.PROTECT.value:
            refuse(model, ref.model, ref.column)
        if ref.rule in (OnDelete.RESTRICT.value, OnDelete.NO_ACTION.value):
            plan.restrictions.append((model, ref.model, ref.column, found))
            continue
        if ref.rule == OnDelete.SET_NULL.value:
            plan.charge(len(found))
            plan.steps.append(("null", ref.model, ref.column, found))
            continue
        fresh = plan.take(ref.model, found)
        if fresh:
            await collect(plan, ref.model, fresh, depth + 1)
            plan.steps.append(("delete", ref.model, "", fresh))


def refuse(parent: type[Model], child: type[Model], column: str) -> None:
    raise ProtectedError(
        f"cannot delete {parent.__name__}: {child.__name__}.{column} "
        "still references it"
    )


def check_restrictions(plan: Plan) -> None:
    """Refuse ``RESTRICT`` / ``NO_ACTION`` referrers unless every restricting row
    is itself deleted by this cascade."""
    for parent, child, column, found in plan.restrictions:
        deleted = plan.seen.get(child, set())
        if any(key not in deleted for key in found):
            refuse(parent, child, column)


def ordered_steps(
    steps: list[tuple[str, type[Model], str, list[Any]]],
) -> list[tuple[str, type[Model], str, list[Any]]]:
    """Run ``null`` updates first, then ``delete`` steps with referrers before
    their parents so database ``NO ACTION`` constraints see children gone first."""
    nulls = [step for step in steps if step[0] == "null"]
    deletes = [step for step in steps if step[0] == "delete"]
    delete_models = {step[1] for step in deletes}
    placed: set[type[Model]] = set()
    ordered: list[tuple[str, type[Model], str, list[Any]]] = []

    def place(model: type[Model], visiting: set[type[Model]]) -> None:
        if model in placed or model in visiting:
            return
        visiting.add(model)
        for ref in model.__referrers__:
            if ref.model in delete_models and ref.model is not model:
                place(ref.model, visiting)
        visiting.remove(model)
        placed.add(model)
        ordered.extend(step for step in deletes if step[1] is model)

    for step in deletes:
        place(step[1], set())
    return [*nulls, *ordered]


async def run_step(
    kind: str, model: type[Model], column: str, keys: list[Any], *, hard: bool = False
) -> None:
    key = model.__primary_key__
    for start in range(0, len(keys), IN_CHUNK):
        chunk = keys[start : start + IN_CHUNK]
        qs = QuerySet(model).filter(**{f"{key}__in": chunk})
        if kind == "null":
            await qs.aupdate({column: None}, returning=False)
        else:
            await (qs.hard_delete_rows() if hard else qs.delete_rows())


async def delete_root_keys(model: type[Model], roots: list[Any], *, hard: bool) -> int:
    """Delete the collected ``roots`` by primary key."""
    key = model.__primary_key__
    deleted = 0
    for start in range(0, len(roots), IN_CHUNK):
        chunk = roots[start : start + IN_CHUNK]
        qs = QuerySet(model).filter(**{f"{key}__in": chunk})
        deleted += await (qs.hard_delete_rows() if hard else qs.delete_rows())
    return deleted


async def cascade_delete(
    query: QuerySet[Any], *, hard: bool = False, max_rows: int | None = None
) -> int:
    """Delete the rows ``query`` selects after applying the python-enforced
    ``on_delete`` rules of the models that reference them."""
    database = current_database()
    if database.active() is None:
        raise core.DatabaseError(
            "python on_delete needs atomic: delete inside `async with db.atomic()` "
            "or an atomic route"
        )
    model = query.model
    key = model.__primary_key__
    limit = row_bound(model, max_rows)
    # MySQL and MariaDB: unlocked subqueries would read the old snapshot.
    current = database.dialect in NO_RETURNING
    sql, params = core.compile_query(
        "select",
        model.__table__,
        columns=[key],
        filters=list(query.filters),
        subfilters=[sub.raw() for sub in query.subfilters] or None,
        order=[(key, False)],
        limit=limit + 1,
        dialect=database.dialect,
        lock="current" if current else None,
    )
    suffix = "" if current else lock_clause(database.dialect)
    rows = await database.afetch(sql + suffix, *params)
    roots = [row[key] for row in rows]
    if not roots:
        return 0
    plan = Plan(limit=limit)
    plan.take(model, roots)
    await collect(plan, model, roots)
    check_restrictions(plan)
    async with database.atomic(shared=True):
        for step in ordered_steps(plan.steps):
            await run_step(*step, hard=hard)
        return await delete_root_keys(model, roots, hard=hard)
