"""``relation__column`` in ``ModelAdmin.columns`` and ``search``.

A related row is read through the admin registered for its model: its
``queryset``, ``can``, ``exclude`` and ``display_for``. A plain join would show
rows that admin hides, and would let a search reveal what they contain.
"""

from __future__ import annotations

from typing import Any

from hinoki.admin.modeladmin import RELATED_VALUES, ModelAdmin, relation_column
from hinoki.auth import Caller
from hinoki.orm.relations import Relation

RELATED_MATCHES = 1000
"""Most related rows one search follows back to the listed model."""


def related_admin(
    entry: ModelAdmin[Any], principal: Caller[Any], relation: Relation
) -> ModelAdmin[Any] | None:
    """The admin that shows ``relation``'s model to ``principal``, if any."""
    registered: dict[str, ModelAdmin[Any]] = entry.site.models
    found = next(
        (each for each in registered.values() if each.model is relation.model), None
    )
    if found is None or not found.can(principal, "view"):
        return None
    return found


async def load_related(
    entry: ModelAdmin[Any], principal: Caller[Any], rows: list[Any]
) -> None:
    """Give each of ``rows`` the values of its relation columns, one query per
    relation. A value the caller may not see is left out."""
    wanted: dict[str, tuple[Relation, list[tuple[str, str]]]] = {}
    for name in entry.shown_columns():
        found = relation_column(entry.model, name)
        if found is not None:
            relation, column = found
            wanted.setdefault(relation.name, (relation, []))[1].append((name, column))
    for relation, columns in wanted.values():
        await load_relation(entry, principal, rows, relation, columns)


async def load_relation(
    entry: ModelAdmin[Any],
    principal: Caller[Any],
    rows: list[Any],
    relation: Relation,
    columns: list[tuple[str, str]],
) -> None:
    target = related_admin(entry, principal, relation)
    keys = {getattr(row, relation.column) for row in rows} - {None}
    if target is None or not keys:
        return
    key = relation.model.__primary_key__
    query = target.active_scope(principal).filter(**{f"{key}__in": list(keys)})
    visible = {
        getattr(each, key): each
        for each in await query
        if target.can(principal, "view", each)
    }
    shown = [pair for pair in columns if pair[1] not in target.exclude]
    for row in rows:
        related = visible.get(getattr(row, relation.column))
        if related is None:
            continue
        values = row.__dict__.setdefault(RELATED_VALUES, {})
        for name, column in shown:
            values[name] = target.display_for(principal, related, column)


async def related_keys(
    entry: ModelAdmin[Any],
    principal: Caller[Any],
    relation: Relation,
    column: str,
    text: str,
) -> list[Any]:
    """Keys of the related rows the caller may see whose ``column`` contains
    ``text``, both as stored and as shown to them: a masked value never matches."""
    target = related_admin(entry, principal, relation)
    if target is None or column in target.exclude:
        return []
    key = relation.model.__primary_key__
    query = target.active_scope(principal).filter(**{f"{column}__contains": text})
    found = await query.order_by(key).limit(RELATED_MATCHES)
    wanted = text.casefold()
    return [
        getattr(each, key)
        for each in found
        if target.can(principal, "view", each)
        and wanted in str(target.display_for(principal, each, column)).casefold()
    ]
