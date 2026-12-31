"""The admin's route handlers and the route table."""

from __future__ import annotations

import csv
import hashlib
import io
import typing
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

from hinoki.admin.actions import build_redirect_location
from hinoki.admin.authviews import AUTH_VIEW_FUNCTIONS
from hinoki.admin.components import icon_name
from hinoki.admin.confirm import (
    CONFIRM_ROWS,
    Confirmation,
    ConfirmContext,
    Problem,
    resolve,
)
from hinoki.admin.csrf import (
    CONFIRM_EXPIRED,
    CONFIRM_INVALID,
    csrf_nonce,
)
from hinoki.admin.csrf import (
    CONFIRM_FIELD as CONFIRMED_FIELD,
)
from hinoki.admin.csrf import (
    FIELD as CSRF_FIELD,
)
from hinoki.admin.exports import (
    StreamDownload,
    spreadsheet_text,
    stream_download_response,
)
from hinoki.admin.formpages import (
    FormView,
    check_references,
    current_values,
    form_fields,
    form_response,
    initial_values,
    submitted,
)
from hinoki.admin.forms import (
    collect,
)
from hinoki.admin.history import (
    changed_field_names,
    record_model_audit,
    secret_field_names,
)
from hinoki.admin.inlines import (
    InlineForm,
    invalid,
    load_inlines,
    parse_inlines,
    render_inlines,
    save_inlines,
)
from hinoki.admin.linkfields import load_links, lock_unviewable, save_row, take_links
from hinoki.admin.lists import (
    list_page,
    listed,
    table_head,
    table_rows,
)
from hinoki.admin.lists import search as find
from hinoki.admin.mfaviews import MFA_VIEW_FUNCTIONS
from hinoki.admin.modeladmin import BulkAction, ModelAdmin
from hinoki.admin.parts import Avatar, Badge, Event, Fieldset, Link, Stat, Tab, Tone
from hinoki.admin.protect import protected_dependents, protected_page
from hinoki.admin.relatedcolumns import load_related
from hinoki.admin.site import (
    MAX_QUERY,
    OPTION_LIMIT,
    RECENT,
    SEARCH_HITS,
    ListState,
    Site,
    allows,
    find_row,
    guarded,
    locked_sql,
    parse_key,
    safe_admin_path,
)
from hinoki.admin.templates import Raw, escape
from hinoki.api import API
from hinoki.auth import Caller
from hinoki.db import Database, stored_rows
from hinoki.http.request import Request
from hinoki.http.response import Response
from hinoki.orm.context import current_database, use_database
from hinoki.ui.theme_sources import asset_answer

if typing.TYPE_CHECKING:
    from hinoki.admin.core import Admin
    from hinoki.admin.modeladmin import ModelAdmin


async def stylesheet(self: API, request: Request) -> Response:  # noqa: ARG001
    admin: Admin = self.admin  # type: ignore[attr-defined]
    return Response(
        200,
        admin.templates.stylesheet(),
        [
            ("cache-control", "public, max-age=31536000, immutable"),
            ("x-content-type-options", "nosniff"),
        ],
        "text/css; charset=utf-8",
    )


async def script(self: API, request: Request) -> Response:  # noqa: ARG001
    admin: Admin = self.admin  # type: ignore[attr-defined]
    return Response(
        200,
        admin.templates.script(),
        [
            ("cache-control", "public, max-age=31536000, immutable"),
            ("x-content-type-options", "nosniff"),
        ],
        "text/javascript; charset=utf-8",
    )


async def theme_asset(self: API, request: Request, path: str) -> Response:
    """A file of a directory theme's ``assets/``: ``<theme>/<file>``."""
    admin: Admin = self.admin  # type: ignore[attr-defined]
    return await asset_answer(admin.theme, request, path)


async def index(self: API, request: Request, principal: Caller[Any]) -> Response:
    site = Site(self.admin, request, principal)  # type: ignore[attr-defined]
    admin = site.admin
    stats: list[Stat] = []
    for each in admin.models.values():
        if each.can(principal, "view"):
            stats.extend(await each.dashboard_stats(principal, request))
    cards = Raw("".join(admin.parts.stat(s) for s in stats[: admin.dashboard_stats]))
    blocks = [admin.templates.render("stats", cards=cards)] if stats else []
    slugs = admin.dashboard or tuple(list(admin.models)[:1])
    for slug in slugs:
        entry = site.entry(slug)
        if entry is None:
            continue
        recent = await listed(entry, entry.queryset(principal), ListState(), principal)
        rows = await recent.limit(RECENT)
        await load_related(entry, principal, rows)
        table = admin.templates.render(
            "table",
            bulk_action=site.url(slug, "bulk"),
            csrf=site.token,
            bulkbar=Raw(""),
            caption=f"{entry.plural()} table",
            head=table_head(site, slug, entry, False),
            rows=table_rows(site, slug, entry, rows, bulk=False),
        )
        link = Raw(f'<a class="hn-btn" href="{escape(site.url(slug))}">View all</a>')
        blocks.append(
            admin.parts.panel(
                f"hn-recent-{slug}", f"Recent {entry.plural().lower()}", table, link
            )
        )
    if admin.activity is not None:
        events = await admin.activity(principal)
        if events:
            items = Raw(
                "".join(
                    admin.templates.render(
                        "event",
                        text=e.text,
                        when=e.when,
                        icon=icon_name(e.icon, "pencil"),
                        tone=e.tone if e.tone in {"ok", "warn", "danger"} else "accent",
                    )
                    for e in events
                )
            )
            blocks.append(
                admin.parts.panel(
                    "hn-activity",
                    "Recent activity",
                    admin.templates.render("activity", items=items),
                )
            )
    return await site.page(
        "Overview",
        Raw("".join(blocks)),
        header=site.header("Overview", f"Welcome to {admin.site}."),
        active="",
        notice=site.done_notice(),
    )


async def search(self: API, request: Request, principal: Caller[Any]) -> Response:
    site = Site(self.admin, request, principal)  # type: ignore[attr-defined]
    text = request.GET.get("q", "").replace("\x00", "")[:MAX_QUERY].strip()
    groups = []
    if text:
        for slug, entry in site.admin.models.items():
            if not entry.search or not entry.can(principal, "view"):
                continue
            query = await find(entry, entry.queryset(principal), text, principal)
            rows = await query.limit(SEARCH_HITS)
            links = "".join(
                f'<li><a href="{escape(site.url(slug, str(getattr(r, entry.model.__primary_key__))))}">{escape(entry.title_for(principal, r))}</a></li>'
                for r in rows
                if entry.can(principal, "view", r) and entry.can(principal, "change", r)
            )
            if links:
                groups.append(f"<h3>{escape(entry.plural())}</h3><ul>{links}</ul>")
    body = (
        Raw("".join(groups))
        if groups
        else site.admin.templates.render(
            "empty", message="No results." if text else "Type something to search."
        )
    )
    panel = site.parts.panel(
        "hn-results", "Results", Raw(f'<div class="hn-results">{body}</div>')
    )
    return await site.page(
        "Search",
        panel,
        crumbs=[(site.admin.workspace, site.url()), ("Search", "")],
        header=site.header("Search", text and f"Matches for “{text}”."),
        query=text,
    )


async def listing(
    self: API, request: Request, principal: Caller[Any], model: str
) -> Response:
    site = Site(self.admin, request, principal)  # type: ignore[attr-defined]
    entry = site.entry(model)
    if entry is None:
        return await site.problem(404, "No such model.")
    return await list_page(site, model, entry)


EXPORT_CHUNK = 500


def _export_cell(value: Any) -> Any:
    if isinstance(value, Badge):
        return value.label
    if isinstance(value, Avatar):
        return value.name
    if isinstance(value, Link):
        return value.label
    return value


def _csv_chunk(
    entry: ModelAdmin[Any],
    principal: Caller[Any],
    columns: list[str],
    rows: list[Any],
) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    for row in rows:
        writer.writerow(
            [
                spreadsheet_text(_export_cell(entry.display_for(principal, row, col)))
                for col in columns
            ]
        )
    return buf.getvalue().encode("utf-8")


async def _export_chunks(
    entry: ModelAdmin[Any],
    principal: Caller[Any],
    columns: list[str],
    database: Database,
) -> AsyncIterator[bytes]:
    head_buf = io.StringIO()
    csv.writer(head_buf).writerow(columns)
    yield head_buf.getvalue().encode("utf-8")
    pk = entry.model.__primary_key__
    scope = entry.active_scope(principal)
    last_key: Any = None
    while True:
        page_query = scope.order_by(pk)
        if last_key is not None:
            page_query = page_query.filter(**{f"{pk}__gt": last_key})
        with use_database(database):
            batch = await page_query.limit(EXPORT_CHUNK)
            if not batch:
                break
            await load_related(entry, principal, batch)
        visible = [row for row in batch if entry.can(principal, "view", row)]
        if visible:
            yield _csv_chunk(entry, principal, columns, visible)
        last_key = getattr(batch[-1], pk)
        if len(batch) < EXPORT_CHUNK:
            break


async def export_csv(
    self: API, request: Request, principal: Caller[Any], model: str
) -> Response:
    site = Site(self.admin, request, principal)  # type: ignore[attr-defined]
    entry = site.entry(model)
    if entry is None or not entry.export or not entry.can(principal, "view"):
        return await site.problem(404, "No such model.")
    hidden = secret_field_names(entry)
    columns = [col for col in entry.shown_columns() if col not in hidden]
    database = current_database()
    return stream_download_response(
        site,
        StreamDownload(
            _export_chunks(entry, principal, columns, database),
            f"{model}.csv",
            "text/csv; charset=utf-8",
        ),
    )


async def add_form(
    self: API, request: Request, principal: Caller[Any], model: str
) -> Response:
    site = Site(self.admin, request, principal)  # type: ignore[attr-defined]
    entry = site.entry(model)
    if entry is None or not entry.can(principal, "add"):
        return await site.problem(404, "No such model.")
    fields = form_fields(entry, creating=True)
    values = initial_values(entry, fields)
    view = FormView(model, entry, None, fields, values)
    view.inlines = await render_inlines(site, await load_inlines(site, entry, None))
    return await form_response(site, view)


async def save_and_audit(  # noqa: PLR0913, PLR0917 - internal view helper
    site: Site,
    entry: ModelAdmin[Any],
    model: str,
    operation: str,
    values: dict[str, Any],
    links: dict[str, frozenset[str]],
    row: Any,
    forms: list[InlineForm],
    fields: tuple[str, ...],
) -> None:
    saved = await save_row(site, entry, values, links, row)
    await save_inlines(site, forms, saved, created=row is None)
    await record_model_audit(site, entry, model, operation, saved, fields)


async def add_submit(
    self: API, request: Request, principal: Caller[Any], model: str
) -> Response:
    site = Site(self.admin, request, principal)  # type: ignore[attr-defined]
    entry = site.entry(model)
    if entry is None or not entry.can(principal, "add"):
        return await site.problem(404, "No such model.")
    if not site.csrf_ok():
        return await site.problem(
            403, "The form expired or is invalid. Reload and try again."
        )
    fields = lock_unviewable(site, entry, form_fields(entry, creating=True))
    values, errors = collect(fields, request.POST, zone=site.admin.timezone)
    links = take_links(fields, values)
    errors = errors or await check_references(site, fields, values)
    errors = errors or await entry.check(values, principal, None)
    forms, message = await parse_inlines(site, entry, None, request.POST)
    blocked = bool(errors or message) or invalid(forms)
    if not blocked:
        added_fields = changed_field_names(entry, values, None, links)
        write = save_and_audit(
            site, entry, model, "add", values, links, None, forms, added_fields
        )
        message = await guarded(write)
    if blocked or message:
        view = FormView(
            model, entry, None, fields, submitted(request, fields), errors, message, 422
        )
        view.inlines = await render_inlines(site, forms)
        return await form_response(site, view)
    return Response(
        303, headers=[("location", site.url(model, **site.state.query(done="created")))]
    )


async def open_row(
    site: Site, model: str, key: str, action: str
) -> tuple[ModelAdmin[Any] | None, Any]:
    entry = site.entry(model)
    row = await find_row(site, entry, key) if entry else None
    allowed = entry is not None and allows(entry, site.principal, row, action)
    return (entry, row) if allowed else (None, None)


async def edit_form(
    self: API, request: Request, principal: Caller[Any], model: str, key: str
) -> Response:
    site = Site(self.admin, request, principal)  # type: ignore[attr-defined]
    entry, row = await open_row(site, model, key, "change")
    if entry is None:
        return await site.problem(404, "Not found.")
    fields = form_fields(entry, creating=False)
    values = await current_values(entry, row, fields)
    await load_links(site, entry, row, fields, values)
    view = FormView(model, entry, row, fields, values)
    view.inlines = await render_inlines(site, await load_inlines(site, entry, row))
    return await form_response(site, view)


async def edit_submit(
    self: API, request: Request, principal: Caller[Any], model: str, key: str
) -> Response:
    site = Site(self.admin, request, principal)  # type: ignore[attr-defined]
    entry, row = await open_row(site, model, key, "change")
    if entry is None:
        return await site.problem(404, "Not found.")
    if not site.csrf_ok():
        return await site.problem(
            403, "The form expired or is invalid. Reload and try again."
        )
    fields = lock_unviewable(site, entry, form_fields(entry, creating=False))
    original = await current_values(entry, row, fields)
    await load_links(site, entry, row, fields, original)
    values, errors = collect(fields, request.POST, original, site.admin.timezone)
    links = take_links(fields, values)
    errors = errors or await check_references(site, fields, values)
    errors = errors or await entry.check(values, principal, row)
    forms, message = await parse_inlines(site, entry, row, request.POST)
    blocked = bool(errors or message) or invalid(forms)
    if not blocked:
        changed_fields = changed_field_names(entry, values, original, links)
        write = save_and_audit(
            site, entry, model, "change", values, links, row, forms, changed_fields
        )
        message = await guarded(write)
    if blocked or message:
        view = FormView(
            model, entry, row, fields, submitted(request, fields), errors, message, 422
        )
        view.inlines = await render_inlines(site, forms)
        return await form_response(site, view)
    return Response(
        303, headers=[("location", site.url(model, **site.state.query(done="saved")))]
    )


async def _physical_delete_blocked(
    site: Site,
    model: str,
    entry: ModelAdmin[Any],
    rows: Sequence[Any],
    *,
    cancel: str,
    crumbs: list[tuple[str, str]] | None = None,
) -> Response | None:
    """Return a 409 refusal page when protected/restricted dependents block
    physical deletion of ``rows``, else ``None``."""
    dependents = await protected_dependents(site, entry, rows)
    if not dependents:
        return None
    return await protected_page(
        site, model, entry, dependents, cancel=cancel, crumbs=crumbs
    )


async def delete_confirm_page(
    site: Site,
    entry: ModelAdmin[Any],
    model: str,
    key: str,
    row: Any,
    *,
    expired: bool = False,
) -> Response:
    cancel = site.url(model, **site.state.query(done=""))
    crumbs = [
        (site.admin.workspace, site.url()),
        (entry.plural(), site.url(model)),
        ("Delete", ""),
    ]
    if entry.model.__soft_delete__ is None:
        blocked = await _physical_delete_blocked(
            site, model, entry, (row,), cancel=cancel, crumbs=crumbs
        )
        if blocked is not None:
            return blocked
    purpose = f"delete\x00{model}\x00{key}"
    token = site.admin.csrf.confirm_token(
        site.principal.id, csrf_nonce(site.token), purpose
    )
    title = "Delete"
    message = f"Delete {entry.title_for(site.principal, row)}? This cannot be undone."
    context = ConfirmContext(
        site.principal, "delete", rows=(row,), keys=(key,), _site=site
    )
    dynamic = await resolve(entry.delete_confirmation, context, optional=True)
    if isinstance(dynamic, tuple):
        return await site.problem(*dynamic)
    if dynamic is not None:
        title, message = dynamic.title, dynamic.body
    content = site.admin.templates.render(
        "confirm",
        action=site.url(model, key, "delete", **site.state.query(done="")),
        csrf=site.token,
        hidden=Raw(
            f'<input type="hidden" name="{CONFIRMED_FIELD}" value="{escape(token)}">'
        ),
        message=message,
        button_class="hn-btn hn-danger",
        button_label="Delete",
        cancel=cancel,
    )
    notice = site.parts.toned_notice(Tone.WARN, CONFIRM_EXPIRED) if expired else Raw("")
    return await site.page(
        title,
        content,
        crumbs=crumbs,
        notice=notice,
        active=model,
    )


HISTORY_LIMIT = 50


async def history_page(
    self: API, request: Request, principal: Caller[Any], model: str, key: str
) -> Response:
    site = Site(self.admin, request, principal)  # type: ignore[attr-defined]
    source = site.admin.history
    entry, row = await open_row(site, model, key, "view")
    if entry is None or source is None:
        return await site.problem(404, "Not found.")
    pk = str(getattr(row, entry.model.__primary_key__))
    found = await source(model, pk, HISTORY_LIMIT)
    zone = site.admin.timezone
    lines = "".join(
        f"<tr><td>{escape(item.occurred_at.astimezone(zone).strftime('%Y-%m-%d %H:%M'))}"
        f"</td><td>{escape(item.actor)}</td><td>{escape(item.action)}</td>"
        f"<td>{escape(item.summary)}</td></tr>"
        for item in list(found)[:HISTORY_LIMIT]
    )
    content = Raw(
        '<table class="hn-table"><caption class="hn-visually-hidden">Changes to this row, newest '
        'first</caption><thead><tr><th scope="col">When</th><th scope="col">Who</th>'
        '<th scope="col">Action</th><th scope="col">Summary</th></tr></thead>'
        f"<tbody>{lines or '<tr><td colspan=4>No changes recorded.</td></tr>'}"
        "</tbody></table>"
    )
    title = entry.title_for(site.principal, row)
    return await site.page(
        "History",
        content,
        crumbs=[
            (site.admin.workspace, site.url()),
            (entry.plural(), site.url(model)),
            (title, site.url(model, key)),
            ("History", ""),
        ],
        active=model,
    )


async def delete_form(
    self: API, request: Request, principal: Caller[Any], model: str, key: str
) -> Response:
    site = Site(self.admin, request, principal)  # type: ignore[attr-defined]
    entry, row = await open_row(site, model, key, "delete")
    if entry is None:
        return await site.problem(404, "Not found.")
    return await delete_confirm_page(site, entry, model, key, row)


async def delete_submit(
    self: API, request: Request, principal: Caller[Any], model: str, key: str
) -> Response:
    site = Site(self.admin, request, principal)  # type: ignore[attr-defined]
    entry, row = await open_row(site, model, key, "delete")
    if entry is None:
        return await site.problem(404, "Not found.")
    if not site.csrf_ok():
        return await site.problem(
            403, "The form expired or is invalid. Reload and try again."
        )
    if CONFIRMED_FIELD not in request.POST:
        return await delete_confirm_page(site, entry, model, key, row)
    nonce = csrf_nonce(request.POST.get(CSRF_FIELD, ""))
    status = site.admin.csrf.confirm_check(
        request.POST[CONFIRMED_FIELD],
        site.principal.id,
        nonce,
        f"delete\x00{model}\x00{key}",
    )
    if status == "invalid":
        return await site.problem(403, CONFIRM_INVALID)
    if status == "expired":
        return await delete_confirm_page(site, entry, model, key, row, expired=True)
    if entry.model.__soft_delete__ is None:
        blocked = await _physical_delete_blocked(
            site,
            model,
            entry,
            (row,),
            cancel=site.url(model, **site.state.query(done="")),
        )
        if blocked is not None:
            return blocked

    async def delete_and_audit() -> None:
        await entry.remove(row, principal)
        await record_model_audit(site, entry, model, "delete", row)

    message = await guarded(delete_and_audit())
    if message:
        return await site.problem(409, message)
    return Response(
        303, headers=[("location", site.url(model, **site.state.query(done="deleted")))]
    )


async def remove_all(
    entry: ModelAdmin[Any],
    rows: list[Any],
    principal: Caller[Any],
    site: Site | None = None,
    model: str = "",
) -> None:
    """All deletions in one savepoint: either every row goes or none does."""
    for row in rows:
        await entry.remove(row, principal)
        if site is not None:
            await record_model_audit(site, entry, model, "delete", row)


def bulk_keys(
    entry: ModelAdmin[Any], chosen: list[str], action: str | None
) -> list[Any] | None:
    keys = []
    seen: set[object] = set()
    for raw in chosen:
        key = parse_key(entry, raw)
        if key is None:
            if action is not None:
                return None
            continue
        if key in seen:
            return None
        seen.add(key)
        keys.append(key)
    return keys


def authorize_bulk_rows(
    entry: ModelAdmin[Any],
    principal: Caller[Any],
    keys: list[Any],
    found: list[Any],
    action: str | None,
) -> list[Any] | None:
    key_name = entry.model.__primary_key__
    by_key = {getattr(row, key_name): row for row in found}
    rows = []
    for key in keys:
        row = by_key.get(key)
        if row is None:
            if action is not None:
                return None
            continue
        permission = action or "delete"
        permission = {"restore": "change", "hard-delete": "delete"}.get(
            permission, permission
        )
        allowed = entry.can(principal, "view", row) and entry.can(
            principal, permission, row
        )
        if not allowed:
            if action is not None:
                return None
            continue
        rows.append(row)
    return rows


async def bulk_rows(
    site: Site,
    entry: ModelAdmin[Any],
    chosen: list[str],
    action: str | None,
) -> list[Any] | None:
    """Resolve selected rows, failing custom actions closed on any denied row."""
    keys = bulk_keys(entry, chosen, action)
    if keys is None:
        return None
    if not keys:
        return []
    key_name = entry.model.__primary_key__
    state = getattr(site, "state", None)
    deleted_view = bool(getattr(state, "deleted", False))
    base = (
        entry.deleted_scope(site.principal)
        if action in {"restore", "hard-delete"}
        or (deleted_view and entry.model.__soft_delete__ is not None)
        else entry.active_scope(site.principal)
    )
    query = base.filter(**{f"{key_name}__in": keys})
    database = current_database()
    # Custom callbacks can write by ID. Lock the scoped rows through the
    # callback's transaction so ownership and row permissions cannot change
    # between this check and the callback's writes. SQLite has no row locks:
    # its writer transaction already serialises.
    sql, params = locked_sql(query, database.dialect)
    raw_rows = await stored_rows(database, sql, params)
    found = [query.build(row) for row in raw_rows]
    await query.load(found)
    return authorize_bulk_rows(entry, site.principal, keys, found, action)


def authorized_bulk_action(
    entry: ModelAdmin[Any],
    principal: Caller[Any],
    name: str,
) -> tuple[bool, BulkAction[Any] | None] | None:
    if name == "delete":
        return (
            (True, None) if entry.bulk_delete and entry.can(principal, name) else None
        )
    if name == "restore":
        if entry.model.__soft_delete__ is None or not entry.can(principal, "change"):
            return None
        return False, None
    if name == "hard-delete":
        if (
            entry.model.__soft_delete__ is None
            or not entry.allow_hard_delete
            or not entry.can(principal, "delete")
        ):
            return None
        return False, None
    action = next((item for item in entry.bulk_actions if item.name == name), None)
    if action is None or not entry.can(principal, action.name):
        return None
    return False, action


def bulk_purpose(
    model: str, selected_action: str, deleted_view: bool, ids: Sequence[str]
) -> str:
    digest = hashlib.sha256("\x00".join(sorted(ids)).encode()).hexdigest()
    return f"bulk\x00{model}\x00{selected_action}\x00{int(deleted_view)}\x00{digest}"


_BULK_BUILTIN = {
    "restore": ("Restore selected rows?", "Restore selected", "hn-btn hn-primary"),
    "hard-delete": (
        "Permanently delete selected rows?",
        "Hard-delete selected",
        "hn-btn hn-danger",
    ),
}


def bulk_texts(
    entry: ModelAdmin[Any],
    count: int,
    selected_action: str,
    action: BulkAction[Any] | None,
) -> tuple[str, str, str, str]:
    """The fixed title, message, button label and button class of a bulk
    confirmation."""
    builtin = _BULK_BUILTIN.get(selected_action)
    if builtin is not None:
        question, label, tone = builtin
        return label, f"{question} ({count} selected)", label, tone
    if action is None:
        message = (
            f"Delete {count} selected {entry.plural().lower()}? This cannot be undone."
        )
        return "Delete selected", message, "Delete", "hn-btn hn-danger"
    text = action.confirm if isinstance(action.confirm, str) else ""
    message = f"{text} ({count} selected)"
    return action.label, message, action.label, "hn-btn hn-primary"


async def bulk_dynamic_text(
    site: Site,
    entry: ModelAdmin[Any],
    rows: list[Any],
    ids: list[str],
    selected_action: str,
    action: BulkAction[Any] | None,
) -> Confirmation | Problem | None:
    """The text a ``confirm`` function or ``delete_confirmation`` builds for the
    selected rows, ``None`` for a fixed text, or the refusal to show."""
    if selected_action in _BULK_BUILTIN:
        return None
    context = ConfirmContext(
        site.principal,
        selected_action,
        rows=tuple(rows[:CONFIRM_ROWS]),
        keys=tuple(ids[:CONFIRM_ROWS]),
        _site=site,
    )
    if action is None:
        return await resolve(entry.delete_confirmation, context, optional=True)
    if isinstance(action.confirm, str):
        return None
    return await resolve(action.confirm, context)


def _bulk_return_to(site: Site) -> str:
    raw = site.request.POST.get("return_to", "")
    return safe_admin_path(site.admin.base, raw) or ""


def _is_physical_bulk_delete(
    entry: ModelAdmin[Any],
    selected_action: str,
    action: BulkAction[Any] | None,
) -> bool:
    return selected_action == "hard-delete" or (
        action is None
        and selected_action == "delete"
        and entry.model.__soft_delete__ is None
    )


async def bulk_confirmation(
    site: Site,
    model: str,
    entry: ModelAdmin[Any],
    rows: list[Any],
    selected_action: str,
    action: BulkAction[Any] | None,
    *,
    expired: bool = False,
) -> Response:
    back = _bulk_return_to(site)
    cancel = back or site.url(model, **site.state.query(done=""))
    if _is_physical_bulk_delete(entry, selected_action, action):
        blocked = await _physical_delete_blocked(
            site, model, entry, rows, cancel=cancel
        )
        if blocked is not None:
            return blocked
    pk_name = entry.model.__primary_key__
    ids = [str(getattr(row, pk_name)) for row in rows]
    deleted_view = bool(getattr(getattr(site, "state", None), "deleted", False))
    resolved_purpose = bulk_purpose(model, selected_action, deleted_view, ids)
    token = site.admin.csrf.confirm_token(
        site.principal.id, csrf_nonce(site.token), resolved_purpose
    )
    return_input = (
        f'<input type="hidden" name="return_to" value="{escape(back)}">' if back else ""
    )
    hidden = Raw(
        f'<input type="hidden" name="{CONFIRMED_FIELD}" value="{escape(token)}">'
        f'<input type="hidden" name="action" value="{escape(selected_action)}">'
        + return_input
        + "".join(
            f'<input type="hidden" name="ids" value="{escape(item)}">' for item in ids
        )
    )
    title, message, button_label, button_class = bulk_texts(
        entry, len(rows), selected_action, action
    )
    dynamic = await bulk_dynamic_text(site, entry, rows, ids, selected_action, action)
    if isinstance(dynamic, tuple):
        return await site.problem(*dynamic)
    if dynamic is not None:
        title, message = dynamic.title, dynamic.body
    content = site.admin.templates.render(
        "confirm",
        action=site.url(model, "bulk", **site.state.query(done="")),
        csrf=site.token,
        hidden=hidden,
        message=message,
        button_class=button_class,
        button_label=button_label,
        cancel=cancel,
    )
    notice = site.parts.toned_notice(Tone.WARN, CONFIRM_EXPIRED) if expired else Raw("")
    return await site.page(title, content, notice=notice, active=model)


async def run_bulk_action(  # noqa: PLR0913, PLR0917 - preserves monkeypatch signature
    entry: ModelAdmin[Any],
    rows: list[Any],
    principal: Caller[Any],
    action: BulkAction[Any] | None,
    selected_action: str,
    notice_out: list[str | None] | None = None,
    site: Site | None = None,
    model: str = "",
) -> str:
    if selected_action in {"restore", "hard-delete"}:
        return await guarded(
            lifecycle_bulk_write(entry, rows, principal, selected_action, site, model)
        )
    if action is None:
        return await guarded(remove_all(entry, rows, principal, site, model))

    async def invoke() -> None:
        result = await action.handler(tuple(rows), principal)
        if site is not None:
            for row in rows:
                await record_model_audit(site, entry, model, action.name, row)
        if notice_out is not None and isinstance(result, str):
            notice_out.append(result)

    return await guarded(invoke())


async def lifecycle_bulk_write(
    entry: ModelAdmin[Any],
    rows: list[Any],
    principal: Caller[Any],
    selected_action: str,
    site: Site | None = None,
    model: str = "",
) -> None:
    """Apply one built-in action to deleted rows within the caller's scope."""
    key = entry.model.__primary_key__
    scope = entry.deleted_scope(principal)
    for row in rows:
        query = scope.filter(**{key: getattr(row, key)})
        try:
            async with query.locked_for_write(getattr(row, key)) as writable:
                if selected_action == "restore":
                    await writable.arestore()
                else:
                    await writable.ahard_delete()
        except entry.model.NotFound:
            continue  # it left the scope since it was listed
        if site is not None:
            await record_model_audit(site, entry, model, selected_action, row)


async def bulk(
    self: API, request: Request, principal: Caller[Any], model: str
) -> Response:
    site = Site(self.admin, request, principal)  # type: ignore[attr-defined]
    entry = site.entry(model)
    if entry is None:
        return await site.problem(404, "No such model.")
    selected_action = request.POST.get("action", "delete")
    deleted_view = bool(getattr(getattr(site, "state", None), "deleted", False))
    resolved = (
        None
        if deleted_view and selected_action not in {"restore", "hard-delete"}
        else authorized_bulk_action(entry, principal, selected_action)
    )
    if resolved is None:
        return await site.problem(404, "No such action.")
    is_delete, action = resolved
    if not site.csrf_ok():
        return await site.problem(
            403, "The form expired or is invalid. Reload and try again."
        )
    chosen = request.POST.getlist("ids")
    if len(chosen) > OPTION_LIMIT or len(set(chosen)) != len(chosen):
        return await site.problem(400, "Select up to 200 distinct rows.")
    return await finish_bulk(
        site, entry, model, chosen, selected_action, action, is_delete
    )


async def _check_bulk_confirm(
    site: Site,
    model: str,
    entry: ModelAdmin[Any],
    rows: list[Any],
    selected_action: str,
    action: BulkAction[Any] | None,
) -> Response | None:
    pk_name = entry.model.__primary_key__
    deleted_view = bool(getattr(getattr(site, "state", None), "deleted", False))
    purpose = bulk_purpose(
        model,
        selected_action,
        deleted_view,
        [str(getattr(row, pk_name)) for row in rows],
    )
    if CONFIRMED_FIELD not in site.request.POST:
        return await bulk_confirmation(
            site, model, entry, rows, selected_action, action
        )
    nonce = csrf_nonce(site.request.POST.get(CSRF_FIELD, ""))
    status = site.admin.csrf.confirm_check(
        site.request.POST[CONFIRMED_FIELD], site.principal.id, nonce, purpose
    )
    if status == "invalid":
        return await site.problem(403, CONFIRM_INVALID)
    if status == "expired":
        return await bulk_confirmation(
            site, model, entry, rows, selected_action, action, expired=True
        )
    return None


def _bulk_done_code(
    model: str,
    selected_action: str,
    action: BulkAction[Any] | None,
    notice_out: list[str | None],
    count: int,
) -> str:
    if selected_action in {"restore", "hard-delete"}:
        return f"action:{model}:{selected_action}"
    if action is None:
        return "deleted"
    if notice_out and notice_out[0] in action.notices:
        return f"action:{model}:{action.name}:{notice_out[0]}:{count}"
    return f"action:{model}:{action.name}"


async def finish_bulk(
    site: Site,
    entry: ModelAdmin[Any],
    model: str,
    chosen: list[str],
    selected_action: str,
    action: BulkAction[Any] | None,
    is_delete: bool,
) -> Response:
    """Resolve, confirm and run one permission-checked bulk action."""
    rows = await bulk_rows(site, entry, chosen, None if is_delete else selected_action)
    if rows is None:
        return await site.problem(404, "One or more selected rows are unavailable.")
    back = _bulk_return_to(site)
    if not rows:
        return Response(
            303, headers=[("location", back or site.url(model, **site.state.query()))]
        )
    confirm_reply = await _check_bulk_confirm(
        site, model, entry, rows, selected_action, action
    )
    if confirm_reply is not None:
        return confirm_reply
    if _is_physical_bulk_delete(entry, selected_action, action):
        cancel = back or site.url(model, **site.state.query(done=""))
        blocked = await _physical_delete_blocked(
            site, model, entry, rows, cancel=cancel
        )
        if blocked is not None:
            return blocked
    notice_out: list[str | None] = []
    failed = await run_bulk_action(
        entry, rows, site.principal, action, selected_action, notice_out, site, model
    )
    if failed:
        return await site.problem(409, failed)
    done = _bulk_done_code(model, selected_action, action, notice_out, len(rows))
    location = (
        build_redirect_location(site.admin.base, back, done=done)
        if back
        else site.url(model, **site.state.query(done=done))
    )
    return Response(303, headers=[("location", location)])


VIEWS: dict[str, Callable[..., Any]] = {
    **AUTH_VIEW_FUNCTIONS,
    **MFA_VIEW_FUNCTIONS,
    "stylesheet": stylesheet,
    "script": script,
    "theme_asset": theme_asset,
    "index": index,
    "search": search,
    "listing": listing,
    "export_csv": export_csv,
    "add_form": add_form,
    "add_submit": add_submit,
    "edit_form": edit_form,
    "history_page": history_page,
    "edit_submit": edit_submit,
    "delete_form": delete_form,
    "delete_submit": delete_submit,
    "bulk": bulk,
}
ASSETS = frozenset({"stylesheet", "script", "theme_asset"})
# The second-factor pages name no access policy: a password-only sign-in has no
# ``AdminSession``, and each view resolves the session it serves itself.
MFA_PAGES = frozenset({"mfa_form", "mfa_challenge_form"})
MFA_SUBMITS = frozenset(
    {
        "mfa_enroll",
        "mfa_confirm",
        "mfa_done",
        "mfa_disable",
        "mfa_challenge_submit",
        "mfa_recover_submit",
        "mfa_logout",
    }
)
AUTH_VIEWS = (
    frozenset(
        {"login_form", "login_submit", "logout", "password_form", "password_submit"}
    )
    | MFA_PAGES
    | MFA_SUBMITS
)
PUBLIC_VIEWS = ASSETS | {"login_form", "login_submit"} | MFA_PAGES | MFA_SUBMITS
# They verify a password (tens of milliseconds of hashing) or a one-time code: they
# hold no database connection meanwhile, open their own short transactions, and are
# rate limited.
HASHING_VIEWS = frozenset({"login_submit", "password_submit"}) | MFA_SUBMITS
ROUTES: list[tuple[str, str, str, bool]] = [
    ("stylesheet", "GET", "/static/admin.css", False),
    ("script", "GET", "/static/admin.js", False),
    ("theme_asset", "GET", "/static/assets/{*path}", False),
    ("login_form", "GET", "/login", False),
    ("login_submit", "POST", "/login", True),
    ("logout", "POST", "/logout", True),
    ("password_form", "GET", "/password", False),
    ("password_submit", "POST", "/password", True),
    ("mfa_form", "GET", "/mfa", False),
    ("mfa_enroll", "POST", "/mfa/enroll", True),
    ("mfa_confirm", "POST", "/mfa/confirm", True),
    ("mfa_done", "POST", "/mfa/done", True),
    ("mfa_disable", "POST", "/mfa/disable", True),
    ("mfa_challenge_form", "GET", "/mfa/challenge", False),
    ("mfa_challenge_submit", "POST", "/mfa/challenge", True),
    ("mfa_recover_submit", "POST", "/mfa/recover", True),
    ("mfa_logout", "POST", "/mfa/logout", True),
    ("index", "GET", "/", False),
    ("search", "GET", "/search", False),
    ("listing", "GET", "/{model}", False),
    ("export_csv", "GET", "/{model}/export.csv", False),
    ("add_form", "GET", "/{model}/add", False),
    ("add_submit", "POST", "/{model}/add", True),
    ("bulk", "POST", "/{model}/bulk", True),
    ("edit_form", "GET", "/{model}/{key}", False),
    ("edit_submit", "POST", "/{model}/{key}", True),
    ("history_page", "GET", "/{model}/{key}/history", False),
    ("delete_form", "GET", "/{model}/{key}/delete", False),
    ("delete_submit", "POST", "/{model}/{key}/delete", True),
]

__all__ = [
    "Admin",
    "Avatar",
    "Badge",
    "Event",
    "Fieldset",
    "Link",
    "ModelAdmin",
    "Stat",
    "Tab",
]
