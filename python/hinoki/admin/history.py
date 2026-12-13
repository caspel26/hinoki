"""Automatic model audit helpers for ``Admin(audit_models=True)``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from hinoki.admin.actions import AuditEntry
from hinoki.admin.forms import fields_for
from hinoki.settings import is_secret_hint
from hinoki.utils import utc_now

if TYPE_CHECKING:
    from hinoki.admin.modeladmin import ModelAdmin
    from hinoki.admin.site import Site

_MAX_ACTION = 120
_MAX_ACTOR = 200
_MAX_TARGET_TYPE = 80
_MAX_TARGET_ID = 128
_MAX_SUMMARY = 500


def secret_field_names(entry: ModelAdmin[Any]) -> frozenset[str]:
    """Column and extra field names whose names and values must stay out of audits."""
    hidden = set(entry.exclude)
    for column in fields_for(entry.model, creating=True):
        if is_secret_hint(column.python_type):
            hidden.add(column.name)
    for extra in entry.extras():
        if extra.kind == "password":
            hidden.add(extra.name)
    return frozenset(hidden)


def changed_field_names(
    entry: ModelAdmin[Any],
    values: Mapping[str, Any],
    original: Mapping[str, Any] | None = None,
    links: Mapping[str, frozenset[str]] | None = None,
) -> tuple[str, ...]:
    """Changed non-secret field names (never values) for add or change audits."""
    hidden = secret_field_names(entry)
    names: list[str] = []
    for name, value in values.items():
        if name in hidden:
            continue
        if original is None or value != original.get(name):
            names.append(name)
    for name, keys in (links or {}).items():
        if name in hidden or name in names:
            continue
        if original is None or keys != original.get(name):
            names.append(name)
    return tuple(names)


def audit_summary(operation: str, fields: Sequence[str] = ()) -> str:
    """Format changed field names into a single summary capped at 500 characters."""
    if not fields:
        return operation[:_MAX_SUMMARY]
    joined = ", ".join(fields)
    if len(joined) <= _MAX_SUMMARY:
        return joined
    return joined[: _MAX_SUMMARY - 3] + "..."


async def record_model_audit(
    site: Site,
    entry: ModelAdmin[Any],
    model_slug: str,
    operation: str,
    row: Any,
    fields: Sequence[str] = (),
) -> None:
    """Emit one ``AuditEntry`` to ``site.admin.audit`` when ``audit_models`` is on."""
    if (
        not getattr(site.admin, "audit_models", False)
        or getattr(site.admin, "audit", None) is None
    ):
        return
    assert site.admin.audit is not None  # noqa: S101 - checked above
    pk_name = entry.model.__primary_key__
    actor = str(site.principal.id)[:_MAX_ACTOR] or "anonymous"
    target_id = str(getattr(row, pk_name))[:_MAX_TARGET_ID]
    record = AuditEntry(
        action=f"{model_slug}.{operation}"[:_MAX_ACTION],
        actor=actor,
        target_type=model_slug[:_MAX_TARGET_TYPE],
        target_id=target_id,
        summary=audit_summary(operation, fields),
        occurred_at=utc_now(),
    )
    await site.admin.audit(record)
