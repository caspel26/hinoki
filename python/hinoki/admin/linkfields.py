"""Many-to-many fields of the admin forms: a bounded multi-select.

The choices are the rows of the target's admin, narrowed by its ``queryset``;
a caller who may not view the target sees the field read-only, without a count.
Choices and the search are bounded, and a write replaces only the links inside
that scope."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping, Sequence
from itertools import batched
from typing import Any, cast

from hinoki import core
from hinoki.admin.forms import LINK_REFUSAL, FormField, label_of
from hinoki.admin.lists import search as find
from hinoki.admin.modeladmin import ModelAdmin, OutOfScope
from hinoki.admin.parts import Refusal
from hinoki.admin.site import OPTION_LIMIT, Site
from hinoki.errors import ModelValidationError
from hinoki.orm import QuerySet
from hinoki.orm.links import LinkSide

SEARCH_PARAM = "link_q_"
SEARCH_LENGTH = 100
KEY_DIGITS = 19  # of the longest signed 64-bit integer
KEYS_PER_QUERY = 10_000  # below every driver's parameter limit


def side_of(entry: ModelAdmin[Any], name: str) -> LinkSide:
    """The forward relation whose ids field is ``name``."""
    return cast(
        LinkSide,
        next(
            side
            for side in entry.model.__links__.values()
            if side.forward and side.ids_name == name
        ),
    )


def link_form_fields(entry: ModelAdmin[Any]) -> list[FormField]:
    """One field per forward many-to-many relation the admin does not exclude."""
    skipped = entry.skipped()
    return [
        FormField(
            side.ids_name,
            label_of(side.declared),
            "links",
            False,
            False,
            True,
            side.max_items,
            set,
            virtual=True,
            shown_only=side.ids_name in entry.readonly,
        )
        for side in entry.model.__links__.values()
        if side.forward and side.ids_name and side.ids_name not in skipped
    ]


def target_admin(site: Site, side: LinkSide) -> ModelAdmin[Any] | None:
    """The target's admin, when the caller may view it: its rows are never
    listed or linked otherwise."""
    related = next(
        (e for e in site.admin.models.values() if e.model is side.target), None
    )
    if related is None or not related.can(site.principal, "view"):
        return None
    return related


def lock_unviewable(
    site: Site, entry: ModelAdmin[Any], fields: list[FormField]
) -> list[FormField]:
    """Fields whose related target the caller cannot view are read-only."""

    def unviewable(field: FormField) -> bool:
        if field.kind == "links":
            return target_admin(site, side_of(entry, field.name)) is None
        target = field.references
        if target is None:
            return False
        related = next(
            (admin for admin in site.admin.models.values() if admin.model is target),
            None,
        )
        return related is None or not related.can(site.principal, "view")

    return [
        dataclasses.replace(field, shown_only=True) if unviewable(field) else field
        for field in fields
    ]


def scope_of(site: Site, side: LinkSide) -> QuerySet[Any] | None:
    related = target_admin(site, side)
    return None if related is None else related.queryset(site.principal)


def valid_keys(side: LinkSide, raw: Iterable[str]) -> list[Any]:
    """The keys that parse as the target's primary key; the rest are dropped."""
    key_kind = side.target.__field_types__[side.target.__primary_key__].kind
    posted = [_integer(value) for value in raw] if key_kind == "int" else list(raw)
    result = core.coerce_link_keys(side.spec(), posted, True)
    keys = result[1] if len(result) > 1 else None
    return list(keys) if result[0] == "ok" and isinstance(keys, list) else []


def _integer(raw: str) -> int | str:
    """A posted integer key as a number; other text stays as it is, and is
    refused by the key coercion."""
    digits = raw.removeprefix("-")
    # Longer than any 64-bit key: left as text, which the key coercion refuses.
    number = len(digits) <= KEY_DIGITS and digits.isascii() and digits.isdigit()
    return int(raw) if number else raw


async def viewable(
    site: Site, related: ModelAdmin[Any], query: QuerySet[Any], limit: int
) -> list[Any]:
    """At most ``limit`` rows of ``query`` that the caller may view: an admin
    that overrides ``can`` decides row by row."""
    if not related.checks_rows():
        return list(await query.limit(limit))
    return (await related.visible_rows(site.principal, query))[:limit]


async def load_links(
    site: Site,
    entry: ModelAdmin[Any],
    row: Any,
    fields: list[FormField],
    values: dict[str, Any],
) -> None:
    """Put each field's linked keys, inside the caller's scope, in ``values``."""
    for field in fields:
        if field.kind != "links":
            continue
        side = side_of(entry, field.name)
        related = target_admin(site, side)
        found = (
            []
            if related is None
            else await viewable(
                site,
                related,
                getattr(row, side.declared).query(
                    within=related.queryset(site.principal)
                ),
                side.max_items,
            )
        )
        key = side.target.__primary_key__
        values[field.name] = frozenset(str(getattr(item, key)) for item in found)


def choice_search(site: Site, param: str) -> str:
    return site.request.GET.get(param, "").replace("\x00", "")[:SEARCH_LENGTH]


def narrow_note(param: str, more: bool) -> str:
    if not more:
        return ""
    return (
        f"Showing {OPTION_LIMIT} choices of more; narrow them with "
        f"?{param}=text in the address."
    )


async def viewable_keys(
    site: Site,
    related: ModelAdmin[Any],
    scope: Any,
    name: str,
    keys: Sequence[Any],
) -> list[Any]:
    """The rows of ``keys`` the caller may view, asked in bounded statements: a
    large relation holds more keys than a driver takes parameters."""
    rows: list[Any] = []
    for part in batched(keys, KEYS_PER_QUERY):
        query = scope.filter(**{f"{name}__in": list(part)})
        rows += await viewable(site, related, query, len(part))
    return rows


async def bounded_choices(
    site: Site,
    related: ModelAdmin[Any],
    target: type[Any],
    chosen_keys: Sequence[Any],
    search: str,
    *,
    max_chosen: int | None = None,
    fallback_keys: Sequence[Any] = (),
) -> tuple[list[tuple[str, str]], bool]:
    """The chosen rows first, then at most ``OPTION_LIMIT`` others (matching
    ``search`` when given); the flag says there were more."""
    scope = related.queryset(site.principal)
    key = target.__primary_key__
    rows = await viewable_keys(site, related, scope, key, chosen_keys)
    rows = rows[: max_chosen or len(rows)]
    query = scope
    if search and related.search:
        query = await find(related, scope, search, site.principal)
    elif search:
        query = scope.filter(**{f"{key}__in": fallback_keys[:KEYS_PER_QUERY]})
    ordered = query.order_by(*(related.ordering or (key,)))
    more = await viewable(site, related, ordered, OPTION_LIMIT + 1)
    shown = {getattr(item, key): item for item in [*rows, *more[:OPTION_LIMIT]]}
    options = [
        (str(k), related.title_for(site.principal, item)) for k, item in shown.items()
    ]
    return options, len(more) > OPTION_LIMIT


async def choices_of(
    site: Site,
    related: ModelAdmin[Any],
    side: LinkSide,
    selected: Iterable[str],
    search: str,
) -> tuple[list[tuple[str, str]], bool]:
    """The chosen rows first, then at most ``OPTION_LIMIT`` others (matching
    ``search`` when given); the flag says there were more."""
    chosen = valid_keys(side, selected)
    fallback = valid_keys(side, [search]) if search and not related.search else ()
    return await bounded_choices(
        site,
        related,
        side.target,
        chosen,
        search,
        max_chosen=side.max_items,
        fallback_keys=fallback,
    )


async def link_lists(
    site: Site,
    entry: ModelAdmin[Any],
    fields: list[FormField],
    values: Mapping[str, Any],
) -> tuple[list[FormField], dict[str, list[tuple[str, str]]]]:
    """The options of every many-to-many field, or a read-only field (no count,
    which would leak rows outside the scope) when the caller may not view the
    target."""
    lists: dict[str, list[tuple[str, str]]] = {}
    updated = []
    for field in fields:
        if field.kind != "links":
            updated.append(field)
            continue
        side = side_of(entry, field.name)
        related = target_admin(site, side)
        if related is None:
            note = f"You may not view {side.target.__name__} rows."
            updated.append(dataclasses.replace(field, shown_only=True, note=note))
            continue
        search = choice_search(site, SEARCH_PARAM + field.name)
        selected = values.get(field.name) or ()
        lists[field.name], more = await choices_of(
            site, related, side, selected, search
        )
        note = narrow_note(f"{SEARCH_PARAM}{field.name}", more)
        updated.append(dataclasses.replace(field, note=note))
    return updated, lists


def take_links(
    fields: list[FormField], values: dict[str, Any]
) -> dict[str, frozenset[str]]:
    """Remove the many-to-many values from ``values``: they are not columns."""
    taken: dict[str, frozenset[str]] = {}
    for field in fields:
        if field.kind == "links" and field.name in values:
            taken[field.name] = values.pop(field.name)
    return taken


async def link_keys(
    site: Site, side: LinkSide, row: Any, posted: frozenset[str]
) -> list[Any]:
    """The keys to write: the posted ones, each a row the caller may view, plus
    the linked rows the caller may not view, which a save must not drop."""
    related = target_admin(site, side)
    keys = valid_keys(side, posted)
    if related is None or len(keys) != len(posted):
        raise Refusal(LINK_REFUSAL)
    if not related.checks_rows():
        return sorted(keys)
    name = side.target.__primary_key__
    scope = related.queryset(site.principal)
    chosen = await viewable_keys(site, related, scope, name, list(keys))
    if len(chosen) != len(keys):
        raise Refusal(LINK_REFUSAL)
    linked = await getattr(row, side.declared).query(within=scope).limit(side.max_items)
    hidden = [
        getattr(item, name)
        for item in linked
        if not related.can(site.principal, "view", item)
    ]
    return sorted({*keys, *hidden})


async def save_row(
    site: Site,
    entry: ModelAdmin[Any],
    values: dict[str, Any],
    links: Mapping[str, frozenset[str]],
    row: Any,
) -> Any:
    """Save the row, then replace the links inside the caller's scope. Run it
    in the form's savepoint: a refused link rolls the row back too."""
    saved = await entry.save(values, site.principal, row)
    key = getattr(saved, saved.__primary_key__)
    # The write locks the owner row, then re-checks it is still visible.
    owner = entry.queryset(site.principal).filter(**{saved.__primary_key__: key})
    for name, keys in links.items():
        side = side_of(entry, name)
        scope = scope_of(site, side)
        if scope is None:
            raise Refusal(LINK_REFUSAL)
        wanted = await link_keys(site, side, saved, keys)
        try:
            await getattr(saved, side.declared).write("set", wanted, scope, owner)
        except ModelValidationError:
            raise Refusal(LINK_REFUSAL) from None
        except saved.NotFound:
            raise OutOfScope from None
    return saved
