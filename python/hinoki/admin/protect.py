"""PROTECT- and RESTRICT-aware delete checks for ``hinoki.admin``.

Before showing a delete confirmation (or running a physical delete), inspect
``OnDelete.PROTECT`` and ``OnDelete.RESTRICT`` foreign keys pointing at the
target model. When dependent rows exist, render a clear 409 page instead of
failing with a generic database error. Dependents the caller may not view
still block deletion without revealing their model names, counts or titles.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import Any

from hinoki.admin.modeladmin import ModelAdmin
from hinoki.admin.site import Site
from hinoki.admin.templates import Raw, escape
from hinoki.http.response import Response
from hinoki.orm.model import MARK, FieldMeta, Model
from hinoki.orm.relations import OnDelete

PROTECT_LIST_LIMIT = 20
"""Most dependent rows listed per related model on a refusal page."""
_BLOCKING_RULES = frozenset(
    {OnDelete.PROTECT.value, OnDelete.RESTRICT.value, OnDelete.NO_ACTION.value}
)


@dataclasses.dataclass(frozen=True, slots=True)
class DependentGroup:
    """One related model's blocking rows for a refused delete."""

    label: str
    total: int
    items: tuple[tuple[str, str], ...]
    viewable: bool


def blocking_referrers(model: type[Model]) -> tuple[tuple[type[Model], str], ...]:
    """``(child_model, fk_column)`` pairs whose ``on_delete`` blocks physical
    deletion of ``model`` (``PROTECT`` or ``RESTRICT``)."""
    seen: set[tuple[type[Model], str]] = set()
    found: list[tuple[type[Model], str]] = []
    for ref in model.__referrers__:
        if ref.rule in _BLOCKING_RULES:
            pair = (ref.model, ref.column)
            if pair not in seen:
                seen.add(pair)
                found.append(pair)
    for relation in model.__relations__.values():
        if relation.forward:
            continue
        pair = (relation.model, relation.column)
        if pair in seen:
            continue
        if _column_on_delete(relation.model, relation.column) in _BLOCKING_RULES:
            seen.add(pair)
            found.append(pair)
    return tuple(found)


def _column_on_delete(model: type[Model], column: str) -> str:
    if not dataclasses.is_dataclass(model):
        return ""
    for item in dataclasses.fields(model):
        if item.name == column:
            meta: FieldMeta = item.metadata.get(MARK, FieldMeta())
            return meta.on_delete
    return ""


def _registered_entry(
    site: Site, model: type[Model]
) -> tuple[str, ModelAdmin[Any]] | None:
    for slug, entry in site.admin.models.items():
        if entry.model is model:
            return slug, entry
    return None


async def _dependent_group(
    site: Site, child: type[Model], column: str, keys: list[Any]
) -> DependentGroup | None:
    base = child.with_deleted() if child.__soft_delete__ is not None else child.all()
    total = await base.filter(**{f"{column}__in": keys}).acount()
    if total == 0:
        return None
    registered = _registered_entry(site, child)
    if registered is None:
        return DependentGroup("", 0, (), viewable=False)
    slug, target = registered
    if not target.can(site.principal, "view"):
        return DependentGroup("", 0, (), viewable=False)
    scoped = target.active_scope(site.principal).filter(**{f"{column}__in": keys})
    if target.checks_rows():
        rows = await target.visible_rows(site.principal, scoped)
        visible, found = len(rows), rows[:PROTECT_LIST_LIMIT]
    else:
        visible = await scoped.acount()
        found = await scoped.stably_ordered().limit(PROTECT_LIST_LIMIT)
    pk_name = child.__primary_key__
    items: list[tuple[str, str]] = []
    for row in found:
        if not target.can(site.principal, "view", row):
            continue
        title = target.title_for(site.principal, row)
        href = (
            site.url(slug, str(getattr(row, pk_name)))
            if target.can(site.principal, "change", row)
            else ""
        )
        items.append((title, href))
    return DependentGroup(target.plural(), visible, tuple(items), viewable=True)


async def protected_dependents(
    site: Site, entry: ModelAdmin[Any], rows: Sequence[Any]
) -> list[DependentGroup]:
    """Protected or restricted dependent groups blocking physical deletion of
    ``rows``."""
    referrers = blocking_referrers(entry.model)
    if not referrers or not rows:
        return []
    pk_name = entry.model.__primary_key__
    keys = [getattr(row, pk_name) for row in rows]
    groups: list[DependentGroup] = []
    for child, column in referrers:
        group = await _dependent_group(site, child, column, keys)
        if group is not None:
            groups.append(group)
    return groups


def _render_group(group: DependentGroup) -> str:
    if not group.viewable:
        return (
            '<p class="hn-confirm-message">'
            "Other protected related records still reference this item.</p>"
        )
    if not group.items:
        heading = f"<h3>{escape(group.label)}</h3>"
        return heading + "<p>Protected records exist outside your visible scope.</p>"
    heading = f"<h3>{escape(group.label)} ({group.total})</h3>"
    lines = "".join(
        f'<li><a href="{escape(href)}">{escape(title)}</a></li>'
        if href
        else f"<li>{escape(title)}</li>"
        for title, href in group.items
    )
    remaining = group.total - len(group.items)
    more = f'<p class="hn-help">And {remaining} more.</p>' if remaining > 0 else ""
    return f"{heading}<ul>{lines}</ul>{more}"


async def protected_page(
    site: Site,
    model: str,
    entry: ModelAdmin[Any],
    groups: Sequence[DependentGroup],
    *,
    cancel: str,
    crumbs: list[tuple[str, str]] | None = None,
) -> Response:
    """Render a 409 refusal page listing protected dependents with no delete
    form."""
    sections = "".join(_render_group(group) for group in groups)
    content = Raw(
        '<div class="hn-card hn-confirm">'
        '<p class="hn-confirm-message">Delete or reassign these related '
        "records first.</p>"
        f"{sections}"
        f'<p class="hn-actions"><a class="hn-btn" href="{escape(cancel)}">Back</a></p>'
        "</div>"
    )
    notice = site.parts.notice(
        "error",
        "Cannot delete because protected related records still reference it.",
    )
    page_crumbs = crumbs or [
        (site.admin.workspace, site.url()),
        (entry.plural(), site.url(model)),
        ("Cannot delete", ""),
    ]
    return await site.page(
        "Cannot delete",
        content,
        crumbs=page_crumbs,
        notice=notice,
        active=model,
        status=409,
    )
