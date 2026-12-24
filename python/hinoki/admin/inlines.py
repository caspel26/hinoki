"""Child rows edited inside their parent's form (``ModelAdmin.inlines``).

Every read and write goes through the admin registered for the child model, so
its ``queryset``, ``can``, ``check`` and ``save`` apply. Row keys come back from
the browser: one is accepted only if that scope returns it for this parent. The
foreign key to the parent is set here, never read from the form.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import Any

from hinoki.admin.formpages import (
    check_references,
    current_values,
    form_fields,
    option_lists,
)
from hinoki.admin.forms import FormField, Typed, collect, render_field
from hinoki.admin.history import changed_field_names, record_model_audit
from hinoki.admin.linkfields import lock_unviewable, save_row
from hinoki.admin.modeladmin import Inline, ModelAdmin, OutOfScope, inline_key
from hinoki.admin.parts import Refusal
from hinoki.admin.site import Site, parse_key, row_lock
from hinoki.admin.templates import Raw, escape
from hinoki.db import stored_rows
from hinoki.orm import QuerySet, current_database

BLANK_ROWS = 3
"""Empty rows offered for new children."""

GONE = "A related row is no longer available. Reload and try again."
NOT_ALLOWED = "You may not make that change to a related row."


@dataclasses.dataclass(slots=True)
class RowForm:
    """One child row as the form shows it; ``row`` is ``None`` for a new one."""

    index: int
    row: Any
    fields: list[FormField]
    values: dict[str, Any]
    errors: dict[str, str] = dataclasses.field(default_factory=dict)
    changes: dict[str, Any] = dataclasses.field(default_factory=dict)
    can_delete: bool = False
    delete: bool = False


@dataclasses.dataclass(slots=True)
class InlineForm:
    inline: Inline
    child: ModelAdmin[Any]
    column: str
    slug: str
    prefix: str
    rows: list[RowForm] = dataclasses.field(default_factory=list)
    more: bool = False
    # Related rows offered in the selects, loaded once for all the rows.
    choices: dict[type[Any], list[Any]] = dataclasses.field(default_factory=dict)


def inline_form(
    site: Site, entry: ModelAdmin[Any], position: int, inline: Inline
) -> InlineForm | None:
    for slug, child in site.admin.models.items():
        if child.model is inline.model and child.can(site.principal, "view"):
            column = inline_key(entry.model, inline)
            return InlineForm(inline, child, column, slug, f"inline{position}-")
    return None


def row_fields(
    site: Site, form: InlineForm, *, creating: bool, editable: bool = True
) -> list[FormField]:
    """The child's form fields that the inline names, in its order. A key that
    must be typed is offered on a new row."""
    child = form.child
    found = {f.name: f for f in form_fields(child, creating=creating)}
    names = list(form.inline.fields)
    key = child.model.__primary_key__
    if creating and key in found:
        names.insert(0, key)
    fields = [found[n] for n in names if n in found and n != form.column]
    if not editable:
        fields = [dataclasses.replace(f, shown_only=True) for f in fields]
    return lock_unviewable(site, child, fields)


def scope(site: Site, form: InlineForm, parent: Any) -> QuerySet[Any]:
    key = getattr(parent, parent.__primary_key__)
    return form.child.active_scope(site.principal).filter(**{form.column: key})


async def existing_row(site: Site, form: InlineForm, index: int, row: Any) -> RowForm:
    editable = not form.inline.readonly and form.child.can(
        site.principal, "change", row
    )
    fields = row_fields(site, form, creating=False, editable=editable)
    values = await current_values(form.child, row, fields)
    can_delete = not form.inline.readonly and form.child.can(
        site.principal, "delete", row
    )
    return RowForm(index, row, fields, values, can_delete=can_delete)


def blank_row(site: Site, form: InlineForm, index: int) -> RowForm:
    """An empty new row. Only checkboxes start at their default: a prefilled
    input would make an untouched row look filled in."""
    fields = row_fields(site, form, creating=True)
    defaults = {
        item.name: item.default for item in dataclasses.fields(form.child.model)
    }
    values = {f.name: blank_value(f, defaults.get(f.name)) for f in fields}
    return RowForm(index, None, fields, values)


def blank_value(field: FormField, default: Any) -> Any:
    if is_check(field):
        return default is True
    return Typed("")  # without it a JSON input would show, and post, "null"


def is_check(field: FormField) -> bool:
    return field.kind == "checkbox"


def with_blanks(site: Site, form: InlineForm) -> None:
    """Fill the form up with empty rows, when the caller may add any."""
    if form.inline.readonly or not form.child.can(site.principal, "add"):
        return
    used = {each.index for each in form.rows}
    free = [i for i in range(form.inline.limit) if i not in used]
    shown = sum(1 for each in form.rows if each.row is None)
    for index in free[: max(BLANK_ROWS - shown, 0)]:
        form.rows.append(blank_row(site, form, index))


async def _load_inline_rows(site: Site, form: InlineForm, parent: Any) -> None:
    key = form.inline.model.__primary_key__
    query = scope(site, form, parent).order_by(*(form.child.ordering or (key,)))
    limit = form.inline.limit
    rows = await query.limit(limit + 1)
    form.more = len(rows) > limit
    for row in rows[:limit]:
        if form.child.can(site.principal, "view", row):
            index = len(form.rows)
            form.rows.append(await existing_row(site, form, index, row))


async def load_inlines(
    site: Site, entry: ModelAdmin[Any], parent: Any
) -> list[InlineForm]:
    """The inlines as a page first shows them; ``parent`` is ``None`` on the add
    page."""
    found = []
    for position, inline in enumerate(entry.inlines):
        if parent is None and inline.readonly:
            continue
        form = inline_form(site, entry, position, inline)
        if form is None:
            continue
        if parent is not None:
            await _load_inline_rows(site, form, parent)
        found.append(form)
    return found


def posted_indexes(inline: Inline, prefix: str, post: Mapping[str, str]) -> list[int]:
    """The row numbers the request sent; numbers past the limit are never read."""
    names = (*inline.fields, inline.model.__primary_key__, "key", "delete")
    return [
        i
        for i in range(inline.limit)
        if any(f"{prefix}{i}-{name}" in post for name in names)
    ]


async def locked_rows(
    site: Site, form: InlineForm, parent: Any, keys: list[Any]
) -> dict[Any, Any]:
    """The posted children that really are this parent's and in scope, locked
    until the request's transaction ends."""
    if parent is None or not keys:
        return {}
    model = form.child.model
    query = scope(site, form, parent).filter(**{f"{model.__primary_key__}__in": keys})
    database = current_database()
    sql, params = query.compile(dialect=database.dialect)
    sql += row_lock(model.__table__, database.dialect)
    rows = [query.build(raw) for raw in await stored_rows(database, sql, params)]
    await query.load(rows)
    return {
        getattr(row, model.__primary_key__): row
        for row in rows
        if form.child.can(site.principal, "view", row)
    }


def row_post(
    fields: list[FormField], prefix: str, post: Mapping[str, str]
) -> dict[str, str]:
    return {
        f.name: post[f"{prefix}{f.name}"] for f in fields if f"{prefix}{f.name}" in post
    }


def shown_values(row: RowForm, sent: Mapping[str, str]) -> dict[str, Any]:
    """What a form shown again holds: the posted text, and the stored value of a
    field that cannot be posted."""
    values: dict[str, Any] = {}
    for field in row.fields:
        if field.shown_only:
            values[field.name] = row.values.get(field.name)
        elif is_check(field):
            values[field.name] = field.name in sent
        elif field.name in sent:
            text = sent[field.name]
            values[field.name] = Typed(text) if field.kind == "json" else text
    return values


def touched(row: RowForm, sent: Mapping[str, str]) -> bool:
    return any(
        (f.name in sent) != bool(row.values.get(f.name))
        if is_check(f)
        else sent.get(f.name, "").strip() != ""
        for f in row.fields
        if not f.shown_only
    )


async def validate_row(
    site: Site, form: InlineForm, row: RowForm, sent: Mapping[str, str], parent: Any
) -> None:
    original = None if row.row is None else row.values
    changes, errors = collect(row.fields, sent, original, site.admin.timezone)
    row.values = shown_values(row, sent)
    errors = errors or await check_references(site, row.fields, changes)
    if not errors and parent is not None and (changes or row.row is None):
        if row.row is None:
            changes[form.column] = getattr(parent, parent.__primary_key__)
        errors = await form.child.check(changes, site.principal, row.row)
    row.errors, row.changes = errors, changes


async def parse_existing(
    site: Site,
    form: InlineForm,
    index: int,
    row: Any,
    post: Mapping[str, str],
    parent: Any,
) -> tuple[RowForm, str]:
    prefix = f"{form.prefix}{index}-"
    shown = await existing_row(site, form, index, row)
    if f"{prefix}delete" in post:
        shown.delete = True
        return shown, "" if shown.can_delete else NOT_ALLOWED
    if form.child.can(site.principal, "change", row):
        sent = row_post(shown.fields, prefix, post)
        await validate_row(site, form, shown, sent, parent)
    return shown, ""


async def parse_form(
    site: Site, form: InlineForm, post: Mapping[str, str], parent: Any
) -> str:
    """Read one inline's posted rows into ``form``; returns why the request is
    refused, or ``""``."""
    indexes = posted_indexes(form.inline, form.prefix, post)
    keys = {}
    for index in indexes:
        raw = post.get(f"{form.prefix}{index}-key")
        if raw is not None:
            keys[index] = parse_key(form.child, raw)
    wanted = [key for key in keys.values() if key is not None]
    if len(set(wanted)) != len(keys):
        return GONE  # a key that cannot be one, or the same row sent twice
    stored = await locked_rows(site, form, parent, wanted)
    if any(key not in stored for key in wanted):
        return GONE
    for index in indexes:
        if index in keys:
            row, refused = await parse_existing(
                site, form, index, stored[keys[index]], post, parent
            )
            form.rows.append(row)
        else:
            refused = await parse_new(site, form, index, post, parent)
        if refused:
            return refused
    return ""


async def parse_new(
    site: Site, form: InlineForm, index: int, post: Mapping[str, str], parent: Any
) -> str:
    row = blank_row(site, form, index)
    sent = row_post(row.fields, f"{form.prefix}{index}-", post)
    if not touched(row, sent):
        return ""
    if not form.child.can(site.principal, "add"):
        return NOT_ALLOWED
    await validate_row(site, form, row, sent, parent)
    form.rows.append(row)
    return ""


async def parse_inlines(
    site: Site, entry: ModelAdmin[Any], parent: Any, post: Mapping[str, str]
) -> tuple[list[InlineForm], str]:
    """The inlines as submitted, with each row's errors and changes, and the
    reason to refuse the whole request, if any."""
    found = []
    refused = ""
    for position, inline in enumerate(entry.inlines):
        form = inline_form(site, entry, position, inline)
        if form is None or inline.readonly:
            if posted_indexes(inline, f"inline{position}-", post):
                refused = NOT_ALLOWED
            continue
        refused = await parse_form(site, form, post, parent) or refused
        found.append(form)
    if refused:
        return await load_inlines(site, entry, parent), refused
    return found, ""


def invalid(forms: list[InlineForm]) -> bool:
    return any(row.errors for form in forms for row in form.rows)


async def save_inlines(
    site: Site, forms: list[InlineForm], parent: Any, *, created: bool
) -> None:
    """Write the children of ``parent``. Run it in the savepoint that saved the
    parent; ``created`` says its new rows have not been checked yet, for lack of
    a parent key."""
    key = getattr(parent, parent.__primary_key__)
    for form in forms:
        try:
            await save_rows(site, form, key, created=created)
        except form.child.model.NotFound:
            raise OutOfScope from None


async def save_rows(
    site: Site, form: InlineForm, parent_key: Any, *, created: bool
) -> None:
    """Deletions first, so a unique value they held is free again."""
    for row in [r for r in form.rows if r.delete]:
        await form.child.remove(row.row, site.principal)
        await record_model_audit(site, form.child, form.slug, "delete", row.row)
    for row in [r for r in form.rows if not r.delete]:
        if row.row is None:
            await add_child(site, form, row, parent_key, created=created)
        elif row.changes:
            fields = changed_field_names(form.child, row.changes)
            saved = await form.child.save(row.changes, site.principal, row.row)
            await record_model_audit(
                site, form.child, form.slug, "change", saved, fields
            )


async def add_child(
    site: Site, form: InlineForm, row: RowForm, parent_key: Any, *, created: bool
) -> None:
    values = {**row.changes, form.column: parent_key}
    if created:
        row.errors = await form.child.check(values, site.principal, None)
        if row.errors:
            raise Refusal("Please correct the highlighted fields.")
    fields = changed_field_names(form.child, values)
    saved = await form.child.save(values, site.principal, None)
    # ``assign`` or an overridden ``save`` must not move it to another parent.
    if getattr(saved, form.column) != parent_key:
        raise OutOfScope
    await record_model_audit(site, form.child, form.slug, "add", saved, fields)


async def save_with_inlines(
    site: Site,
    entry: ModelAdmin[Any],
    values: dict[str, Any],
    links: Mapping[str, frozenset[str]],
    row: Any,
    forms: list[InlineForm],
) -> None:
    """The parent, then its children: one refusal rolls everything back."""
    saved = await save_row(site, entry, values, links, row)
    await save_inlines(site, forms, saved, created=row is None)


async def render_row(site: Site, form: InlineForm, row: RowForm, number: int) -> str:
    prefix = f"{form.prefix}{row.index}-"
    # An untouched new row must not stop the browser from sending the form.
    fields = [
        dataclasses.replace(f, required=f.required and row.row is not None)
        for f in row.fields
    ]
    fields, options = await option_lists(site, fields, loaded=form.choices)
    inputs = "".join(
        render_field(
            site.admin.templates,
            dataclasses.replace(f, name=f"{prefix}{f.name}"),
            row.values.get(f.name),
            row.errors.get(f.name),
            options.get(f.name),
            site.admin.timezone,
        )
        for f in fields
    )
    other = "".join(
        f'<p class="hn-error">{escape(message)}</p>'
        for name, message in row.errors.items()
        if name not in {f.name for f in fields}
    )
    hidden, delete = "", ""
    label = f"New {form.child.model.__name__.lower()}"
    if row.row is not None:
        key = getattr(row.row, form.child.model.__primary_key__)
        if not form.inline.readonly:
            hidden = (
                f'<input type="hidden" name="{prefix}key" value="{escape(str(key))}">'
            )
        label = form.child.title_for(site.principal, row.row)
    if row.can_delete:
        checked = " checked" if row.delete else ""
        delete = (
            f'<label class="hn-inline-delete"><input type="checkbox" '
            f'name="{prefix}delete"{checked}> Delete</label>'
        )
    return (
        f'<div class="hn-inline-row" role="group" aria-label="{escape(label)} '
        f'({number})">{hidden}{other}{inputs}{delete}</div>'
    )


async def render_inlines(site: Site, forms: list[InlineForm]) -> Raw:
    """Each inline's rows, followed by empty ones for new children. The empty
    rows are added here, after any saving: they are never written."""
    blocks = []
    for form in forms:
        with_blanks(site, form)
        rows = [
            await render_row(site, form, row, number)
            for number, row in enumerate(sorted(form.rows, key=lambda r: r.index), 1)
        ]
        if form.more:
            limit = form.inline.limit
            rows.append(
                f'<p class="hn-help">Only the first {limit} are shown here.</p>'
            )
        if not rows:
            continue
        blocks.append(
            site.admin.templates.render(
                "fieldset",
                title=form.child.plural(),
                open=Raw(" open"),
                fields=Raw("".join(rows)),
            )
        )
    return Raw("".join(blocks))
