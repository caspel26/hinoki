"""Custom admin pages: ``@site.page("/path", title=...)``.

A page handler is an ``async`` function that receives a ``PageRequest`` and
returns content blocks (``Page``, ``Section``, ``Table``, ...) or a ``Redirect``.
It never returns HTML: every string in a block is escaped. The page sits behind
the admin's own sign-in and access policy, a per-user grant, the admin's security
headers and, on its form, the CSRF check, inside the admin shell and navigation.
"""

from __future__ import annotations

import dataclasses
import enum
import itertools
import types
from collections.abc import (
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from typing import Any
from urllib.parse import quote, urlencode
from uuid import UUID

from hinoki.admin.actions import (
    CONFIRM_FIELD,
    EXPIRED,
    FORM_FIELD,
    LABEL_FIELD,
    TONE_FIELD,
    ActionHandler,
    ActionSpec,
    Download,
    FormError,
    ParsedPath,
    Redirect,
    action_path,
    attach_path_signature,
    bind_path_params,
    build_redirect_location,
    check_handler_params,
    check_notices,
    check_permissions,
    done_code,
    download_response,
    fields_for_schema,
    is_async,
    load_choices,
    normalize_permissions,
    read_checked_form,
    render_concrete_path,
    safe_admin_path,
    schema_defaults,
)
from hinoki.admin.actions import read_form as read_schema_form
from hinoki.admin.charts import Chart, chart_html
from hinoki.admin.components import icon_name, plain_text
from hinoki.admin.forms import FormField, render_field
from hinoki.admin.modeladmin import OutOfScope
from hinoki.admin.parts import (
    SAFE_HREF,
    Avatar,
    Badge,
    Link,
    Refusal,
    Stat,
    Tone,
)
from hinoki.admin.site import REFUSALS, Site, refusal_message
from hinoki.admin.templates import Raw, escape
from hinoki.admin.uploads import upload_fields
from hinoki.api import API
from hinoki.auth import Caller
from hinoki.errors import NotFound, RegistrationError
from hinoki.http.request import Request
from hinoki.http.response import Response
from hinoki.orm import Model, QuerySet, current_database
from hinoki.schema import Schema

NOTICE_KINDS = ("info", "ok", "error")

type Cell = Any
type Handler = Callable[..., Awaitable[Page | Redirect | Download]]


# -- content blocks ----------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class Text:
    """A paragraph."""

    text: str


@dataclasses.dataclass(frozen=True, slots=True)
class Notice:
    """A message box; ``kind`` is ``"info"``, ``"ok"`` or ``"error"``."""

    text: str
    kind: str = "info"

    def __post_init__(self) -> None:
        if self.kind not in NOTICE_KINDS:
            raise ValueError(
                f"Notice kind must be one of {NOTICE_KINDS}, not {self.kind!r}"
            )


@dataclasses.dataclass(frozen=True, slots=True)
class Table:
    """A plain read-only table. A cell is text, a number, a date, ``None``, a
    ``Badge``, ``Avatar`` or ``Link``; anything else is shown as escaped text.
    ``caption`` names the table for assistive technology (default: the title of
    its section or page)."""

    columns: Sequence[str]
    rows: Sequence[Sequence[Cell]]
    empty: str = "Nothing to show."
    caption: str = ""

    def __post_init__(self) -> None:
        rows = tuple(tuple(row) for row in self.rows)
        for row in rows:
            if len(row) != len(self.columns):
                raise ValueError(
                    f"a Table row has {len(row)} cells for {len(self.columns)} columns"
                )
        object.__setattr__(self, "columns", tuple(self.columns))
        object.__setattr__(self, "rows", rows)


@dataclasses.dataclass(frozen=True, slots=True)
class Details:
    """A record's labelled values, one per line: ``Details({"Title": post.title})``.
    A value is any ``Table`` cell (text, number, date, ``None``, ``Badge``,
    ``Avatar``, ``Link``, ``ActionButton``); labels and values are escaped.
    Place it in a ``Section`` for a titled card."""

    fields: Mapping[str, Cell]
    empty: str = "Nothing to show."

    def __post_init__(self) -> None:
        fields = dict(self.fields)
        for label in fields:
            if not isinstance(label, str):
                raise TypeError(
                    f"a Details label must be text, not {type(label).__name__}"
                )
        object.__setattr__(self, "fields", types.MappingProxyType(fields))


class Stats:
    """A row of stat cards."""

    __slots__ = ("stats",)

    def __init__(self, *stats: Stat) -> None:
        self.stats = stats


@dataclasses.dataclass(frozen=True, slots=True)
class Form:
    """The page's ``form=`` schema as a form. ``initial`` maps field names to the
    values shown on a GET. A page holds at most one."""

    submit: str = "Save"
    initial: Mapping[str, Any] = dataclasses.field(default_factory=dict)


class Section:
    """A titled card holding other blocks; sections do not nest."""

    __slots__ = ("blocks", "title")

    def __init__(self, title: str, *blocks: Block) -> None:
        for block in blocks:
            if isinstance(block, Section):
                raise TypeError("a Section cannot contain a Section")
        self.title = title
        self.blocks = blocks


@dataclasses.dataclass(frozen=True, slots=True)
class ActionButton:
    """A POST button targeting an ``@site.action`` inside the admin, with CSRF.
    May appear in a ``Table`` cell or as a block on a page or section. With
    ``confirm`` the action runs only after a page that asks that question."""

    label: str
    action: str
    tone: Tone | str = Tone.NEUTRAL
    return_to: str = ""
    confirm: str = ""


@dataclasses.dataclass(frozen=True, slots=True)
class ActionForm:
    """A form that posts to one ``@site.action``; build it with
    ``page.action_form``. A page may hold several."""

    key: str
    action: str
    submit: str = "Save"
    initial: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    return_to: str = ""


# The public type of what Page and Section hold, and of a component's blocks.
type Block = (
    Section
    | Text
    | Notice
    | Table
    | Details
    | Stats
    | Chart
    | Form
    | ActionButton
    | ActionForm
)


class Page:
    """What a handler returns to show a page: blocks under the page header."""

    __slots__ = ("blocks", "subtitle")

    def __init__(self, *blocks: Block, subtitle: str = "") -> None:
        self.blocks = blocks
        self.subtitle = subtitle


def button_action(
    label: str, actions: Iterable[ActionSpec], handler: ActionHandler | str
) -> ActionSpec:
    """The one action ``handler`` names, as a function or as a registered path."""
    if isinstance(handler, str):
        name = repr(handler)
        found = [spec for spec in actions if spec.path == handler]
    else:
        name = getattr(handler, "__name__", type(handler).__name__)
        found = [spec for spec in actions if spec.handler is handler]
    if len(found) == 1:
        return found[0]
    problem = (
        "serves several paths; pass the path of the one you mean"
        if found
        else "is not an @site.action of this admin"
    )
    raise LookupError(f"admin: button({label!r}): {name} {problem}")


@dataclasses.dataclass(frozen=True, slots=True)
class PageRequest[S]:
    """What a page handler receives.

    ``data`` is the validated form on a POST that passed validation; it is ``None``
    on a GET and when the page is shown again after errors, so a handler that
    writes only under ``if page.data is not None`` never writes twice. ``errors``
    maps a field name to its message (``""`` is a message for the whole form).
    ``path`` is this page's URL."""

    request: Request
    principal: Caller[Any]
    data: S | None = None
    errors: Mapping[str, str] = dataclasses.field(default_factory=dict)
    path: str = ""
    _site: Site | None = dataclasses.field(default=None, repr=False, compare=False)

    def url(self, **query: str) -> str:
        """This page's URL with a query string (empty values are left out)."""
        found = {k: v for k, v in query.items() if v}
        if not found:
            return self.path
        return self.path + "?" + urlencode(found)

    def admin_url(self, *parts: str, **query: str) -> str:
        """Build a URL under the mounted admin prefix."""
        if self._site is None:
            path = "/" + "/".join(quote(p, safe="") for p in parts)
            found = {k: v for k, v in query.items() if v}
            return path + ("?" + urlencode(found) if found else "")
        return self._site.url(*parts, **query)

    def can(self, permission: str | Sequence[str]) -> bool:
        """Check whether the caller holds ``permission`` (all if a sequence)."""
        if self._site is None:
            return False
        return self._site.has_permissions(permission)

    def button(
        self,
        label: str,
        handler: ActionHandler | str,
        /,
        *,
        tone: Tone | str = Tone.NEUTRAL,
        return_to: str | None = None,
        confirm: str = "",
        **params: UUID | int | str,
    ) -> ActionButton:
        """A POST button for an ``@site.action``, named by its ``handler`` or by the
        path it was registered with, filled with its path ``params``. It returns to
        this page, or to ``return_to``; ``return_to=""`` sends none, leaving the
        action's own redirect. It checks no permission: show it only to callers who
        may use it. An unknown action is a ``LookupError``; a missing, unknown or
        malformed parameter is a ``TypeError``."""
        if self._site is None:
            raise RuntimeError("button() needs a request served by the admin")
        admin = self._site.admin
        spec = button_action(label, admin.actions.values(), handler)
        path = action_path(admin.base, spec, params)
        back = self.path if return_to is None else return_to
        return ActionButton(label, path, tone, return_to=back, confirm=confirm)

    def action_form(
        self,
        handler: ActionHandler | str,
        form: type[Schema] | None = None,
        /,
        *,
        submit: str = "Save",
        initial: Mapping[str, Any] | None = None,
        return_to: str | None = None,
        **params: UUID | int | str,
    ) -> ActionForm:
        """A form for an ``@site.action`` declared with ``form=`` or taking files,
        filled with its path ``params``. Pass the action's ``form`` schema, or none
        when it only takes files. Like ``button``, it checks no permission and
        returns to this page unless ``return_to`` says otherwise."""
        if self._site is None:
            raise RuntimeError("action_form() needs a request served by the admin")
        admin = self._site.admin
        spec = button_action(submit, admin.actions.values(), handler)
        if spec.form is None and form is None and not spec.files:
            raise TypeError(f"admin action {spec.path} takes no form and no file")
        if spec.form is not form:
            declared = "no form" if spec.form is None else f"form={spec.form.__name__}"
            wanted = "no form" if form is None else form.__name__
            raise TypeError(
                f"admin action {spec.path} declares {declared}, not {wanted}"
            )
        back = self.path if return_to is None else return_to
        path = action_path(admin.base, spec, params)
        return ActionForm(spec.key, path, submit, initial or {}, back)

    async def row[M: Model](
        self,
        model: type[M],
        key: object,
        action: str = "view",
        *,
        slug: str | None = None,
        narrow: Callable[[QuerySet[M]], QuerySet[M]] | None = None,
    ) -> M:
        """The row of ``model`` with primary key ``key``, read as the model pages
        read it: through the registered ``ModelAdmin``'s ``queryset``, without
        soft-deleted rows, and only if ``can`` allows the model's ``view``, the
        row's ``view`` and ``action``. Every miss raises ``NotFound`` (a ``404``).
        ``slug`` picks one of several registrations of ``model``; ``narrow`` adds
        to the query, as in ``rows``."""
        if self._site is None:
            raise NotFound("Not found.")
        return await self._site.scoped_row(model, key, action, slug, narrow)

    async def rows[M: Model](
        self,
        model: type[M],
        narrow: Callable[[QuerySet[M]], QuerySet[M]] | None = None,
        *,
        action: str = "view",
        slug: str | None = None,
    ) -> list[M]:
        """The rows of ``model`` the caller may ``view`` (and ``action``), from the
        registered ``ModelAdmin``'s ``queryset`` without soft-deleted rows.
        ``narrow`` receives that query and returns it with more ``filter()``,
        ``order_by()`` or ``limit()``; any other query is a ``TypeError``. A caller
        who may not view the model gets ``NotFound``. Rows are dropped after the
        query, so a ``limit()`` can return fewer."""
        if self._site is None:
            raise NotFound("Not found.")
        return await self._site.scoped_rows(model, narrow, action, slug)


# -- registration ------------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class PageSpec:
    """One registered page."""

    key: str
    path: str
    root: str
    segments: tuple[str, ...]
    params: tuple[str, ...]
    param_types: tuple[tuple[str, type[Any]], ...]
    shape: tuple[str, ...]
    nested: bool
    title: str
    nav_group: str | None
    icon: str
    permissions: tuple[str, ...] | None
    form: type[Schema] | None
    notices: Mapping[str, str]
    atomic: bool
    handler: Handler
    fields: tuple[FormField, ...]
    defaults: Mapping[str, Any]


def build_spec(  # noqa: PLR0913 - one value per option of the decorator
    parsed: ParsedPath,
    handler: Handler,
    *,
    title: str,
    nav_group: str | None,
    icon: str,
    permission: str | Sequence[str] | None,
    form: type[Schema] | None,
    notices: Mapping[str, str] | None,
    atomic: bool,
) -> PageSpec:
    """Check one page's options and build its form fields."""
    refuse = f"admin: page {parsed.template} "
    if not isinstance(title, str) or not title.strip():
        raise RegistrationError(refuse + "needs a title")
    if not is_async(handler):
        raise RegistrationError(refuse + "handler must be an async callable")
    if parsed.nested and nav_group is not None:
        raise RegistrationError(refuse + "nested pages cannot have a nav_group")
    if nav_group is not None and (not isinstance(nav_group, str) or not nav_group):
        raise RegistrationError(refuse + "nav_group must be non-empty text")
    perms = normalize_permissions(permission, refuse)
    if not isinstance(atomic, bool):
        raise RegistrationError(refuse + "atomic must be True or False")
    declared = check_notices(refuse, notices)
    if form is not None and not (isinstance(form, type) and issubclass(form, Schema)):
        raise RegistrationError(refuse + "form must be a Schema class")
    fields = fields_for_schema(refuse, form) if form is not None else ()
    defaults = schema_defaults(form)
    param_types = check_handler_params(handler, parsed.params, refuse)
    return PageSpec(
        key=parsed.key,
        path=parsed.template,
        root=parsed.root,
        segments=parsed.segments,
        params=parsed.params,
        param_types=param_types,
        shape=parsed.shape,
        nested=parsed.nested,
        title=title,
        nav_group=nav_group,
        icon=icon_name(icon),
        permissions=perms,
        form=form,
        notices=declared,
        atomic=atomic,
        handler=handler,
        fields=fields,
        defaults=defaults,
    )


def check_permission(
    spec: PageSpec, models: Mapping[str, Any], pages: Mapping[str, PageSpec]
) -> None:
    """With the admin's own users, nested pages must name explicit permissions and
    every named permission must match a registered model or top-level page."""
    refuse = f"admin: page {spec.path} "
    if spec.nested and spec.permissions is None:
        raise RegistrationError(
            refuse + "is nested and must declare permission= when using admin users"
        )
    check_permissions(spec.permissions, refuse, models, pages)


# -- reading the form --------------------------------------------------------


def read_form(spec: PageSpec, request: Request) -> tuple[Any, dict[str, str]]:
    """``(instance, {})`` for a valid submission, else ``(None, errors)``."""
    assert spec.form is not None  # noqa: S101 - a form page has its schema
    return read_schema_form(spec.form, spec.fields, request)


def merge_unknown(spec: PageSpec, errors: Mapping[str, str]) -> dict[str, str]:
    """A message for a field the form does not have moves to the form level."""
    names = {field.name for field in spec.fields}
    merged: dict[str, str] = {}
    for name, message in errors.items():
        key = name if name in names else ""
        merged[key] = f"{merged[key]} {message}" if key in merged else message
    return merged


def submitted(spec: PageSpec | ActionSpec, request: Request) -> dict[str, Any]:
    """The posted values, shown again; a password is never put back."""
    shown: dict[str, Any] = {}
    for field in spec.fields:
        if field.kind == "password":
            continue
        shown[field.name] = (
            field.name in request.POST
            if field.kind == "checkbox"
            else request.POST.get(field.name, "")
        )
    return shown


def initial_values(
    spec: PageSpec | ActionSpec, initial: Mapping[str, Any]
) -> dict[str, Any]:
    """What a GET shows: ``initial``, else the schema's default; an enum member is
    shown by its value, as it is posted."""
    names = {field.name for field in spec.fields}
    defaults = schema_defaults(spec.form)
    return {
        name: value.value if isinstance(value, enum.Enum) else value
        for name, value in {**defaults, **initial}.items()
        if name in names
    }


# -- rendering ---------------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class View:
    """What one render needs; ``values`` is ``None`` before any submission."""

    site: Site
    spec: PageSpec
    values: Mapping[str, Any] | None
    errors: Mapping[str, str]
    path: str = ""
    label: str = ""
    nested: bool = False
    ids: Iterator[int] = dataclasses.field(default_factory=itertools.count)
    # Fields with their loaded choices: "" for the page's form, else an action key.
    loaded: Mapping[str, tuple[FormField, ...]] = dataclasses.field(
        default_factory=dict
    )


def page_cell(view: View, value: Cell) -> Raw:
    """A cell. ``Raw`` is not special: it is escaped like any text."""
    parts = view.site.parts
    rendered: Raw | None = None
    if isinstance(value, Badge):
        rendered = parts.badge(value)
    elif isinstance(value, Avatar):
        rendered = parts.avatar(value.name)
    elif isinstance(value, Link):
        rendered = link_html(value)
    elif isinstance(value, ActionButton):
        rendered = render_action_button(view, value)
    if rendered is not None:
        return rendered
    return escape(
        plain_text(str(value) if isinstance(value, Raw) else value, parts.timezone)
    )


def action_button_class(tone: Tone | str) -> str:
    if tone == Tone.DANGER:
        return "hn-btn hn-danger"
    if tone == Tone.ACCENT:
        return "hn-btn hn-primary"
    return "hn-btn"


def render_action_button(view: View, button: ActionButton) -> Raw:
    return action_button_html(view.site, button)


def action_button_html(site: Site, button: ActionButton) -> Raw:
    """Render a CSRF-protected POST button targeting an admin action."""
    base = site.admin.base
    action = safe_admin_path(base, button.action)
    if action is None:
        return escape(button.label)
    hidden_return = ""
    if button.return_to:
        safe_return = safe_admin_path(base, button.return_to)
        if safe_return is not None:
            hidden_return = (
                f'<input type="hidden" name="return_to" value="{escape(safe_return)}">'
            )
    asked = ""
    if button.confirm:
        asked = "".join(
            f'<input type="hidden" name="{name}" value="{escape(value)}">'
            for name, value in (
                (CONFIRM_FIELD, button.confirm),
                (LABEL_FIELD, button.label),
                (TONE_FIELD, str(button.tone)),
            )
        )
    btn_class = action_button_class(button.tone)
    return Raw(
        f'<form method="post" action="{escape(action)}" class="hn-inline-form">'
        f'<input type="hidden" name="csrf" value="{escape(site.token)}">'
        f"{hidden_return}{asked}"
        f'<button class="{btn_class}" type="submit">{escape(button.label)}</button>'
        "</form>"
    )


def link_html(link: Link) -> Raw:
    """A link; an address that is not a same-site path or http(s) is shown as text."""
    if not SAFE_HREF.fullmatch(link.href):
        return escape(link.label)
    rel = "" if link.href.startswith("/") else ' rel="noopener noreferrer"'
    href, label = escape(link.href), escape(link.label)
    return Raw(f'<a class="hn-rowlink" href="{href}"{rel}>{label}</a>')


def render_table(view: View, table: Table) -> Raw:
    templates = view.site.admin.templates
    if not table.rows:
        return templates.render("empty", message=table.empty)
    head = "".join(
        f'<th scope="col">{escape(name)}</th>'
        if name
        else '<th scope="col"><span class="hn-visually-hidden">Actions</span></th>'
        for name in table.columns
    )
    body = "".join(
        "<tr>" + "".join(f"<td>{page_cell(view, cell)}</td>" for cell in row) + "</tr>"
        for row in table.rows
    )
    return templates.render(
        "datatable",
        caption=table.caption or view.label,
        head=Raw(head),
        rows=Raw(body),
    )


def render_details(view: View, block: Details) -> Raw:
    if not block.fields:
        return view.site.admin.templates.render("empty", message=block.empty)
    pairs = "".join(
        f"<dt>{escape(label)}</dt><dd>{page_cell(view, value)}</dd>"
        for label, value in block.fields.items()
    )
    return Raw(f'<dl class="hn-details">{pairs}</dl>')


def render_inputs(
    site: Site,
    fields: tuple[FormField, ...],
    values: Mapping[str, Any],
    errors: Mapping[str, str],
) -> str:
    return "".join(
        render_field(
            site.admin.templates,
            field,
            values.get(field.name),
            errors.get(field.name),
            field.choices if field.select else None,
            site.admin.timezone,
        )
        for field in fields
    )


def error_notice(site: Site, errors: Mapping[str, str]) -> Raw:
    if not errors:
        return Raw("")
    return site.parts.notice("error", errors.get("") or "Check the highlighted fields.")


def render_form(view: View, block: Form) -> Raw:
    site, spec = view.site, view.spec
    values = (
        view.values if view.values is not None else initial_values(spec, block.initial)
    )
    fields = view.loaded.get("", spec.fields)
    form_action = view.path or site.url(spec.root)
    form = site.admin.templates.render(
        "form",
        action=form_action,
        enctype=Raw(""),
        csrf=site.token,
        summary=error_notice(site, view.errors),
        fields=Raw(render_inputs(site, fields, values, view.errors)),
        meta=Raw(""),
        delete=Raw(""),
        cancel=form_action,
        submit=block.submit,
    )
    return (
        form if view.nested else Raw(f'<div class="hn-card hn-page-form">{form}</div>')
    )


def action_form_html(
    site: Site,
    block: ActionForm,
    fields: tuple[FormField, ...],
    values: Mapping[str, Any],
    errors: Mapping[str, str],
) -> Raw:
    hidden = f'<input type="hidden" name="{FORM_FIELD}" value="{escape(block.submit)}">'
    back = safe_admin_path(site.admin.base, block.return_to)
    if back is not None:
        hidden += f'<input type="hidden" name="return_to" value="{escape(back)}">'
    uploads = any(field.kind == "file" for field in fields)
    return site.admin.templates.render(
        "form",
        action=block.action,
        enctype=Raw(' enctype="multipart/form-data"' if uploads else ""),
        csrf=site.token,
        summary=error_notice(site, errors),
        fields=Raw(hidden + render_inputs(site, fields, values, errors)),
        meta=Raw(""),
        delete=Raw(""),
        cancel=back or site.url(),
        submit=block.submit,
    )


def render_action_form(view: View, block: ActionForm) -> Raw:
    spec = form_action_spec(view, block)
    if not view.site.may_open_action(spec):
        return Raw("")
    prefix = f"{next(view.ids)}-"
    fields = tuple(
        dataclasses.replace(field, id_prefix=prefix)
        for field in (*view.loaded[block.key], *upload_fields(spec.files))
    )
    values = initial_values(spec, block.initial)
    form = action_form_html(view.site, block, fields, values, {})
    return (
        form if view.nested else Raw(f'<div class="hn-card hn-page-form">{form}</div>')
    )


def form_action_spec(view: View, block: ActionForm) -> ActionSpec:
    spec = view.site.admin.actions.get(block.key)
    if spec is None:
        raise TypeError(
            f"admin page {view.spec.path}: ActionForm names no action "
            f"{block.key!r}; build it with page.action_form()"
        )
    return spec


async def refused_action_form(
    site: Site, spec: ActionSpec, path: str, errors: Mapping[str, str]
) -> Response:
    """A refused ``action_form`` submission, shown again with what was typed."""
    posted = site.request.POST
    block = ActionForm(
        spec.key,
        path,
        posted.get(FORM_FIELD, "") or "Save",
        return_to=posted.get("return_to", ""),
    )
    # A browser cannot fill a file input again, so say that it is empty.
    files = tuple(
        dataclasses.replace(field, note="Choose the file again.")
        for field in upload_fields(spec.files)
    )
    fields = (*await load_choices(spec.fields, site.principal), *files)
    known = {field.name for field in fields}
    placed = {name: text for name, text in errors.items() if name in known}
    other = " ".join(text for name, text in errors.items() if name not in known)
    if other:
        placed[""] = other
    form = action_form_html(site, block, fields, submitted(spec, site.request), placed)
    return await site.page(
        "Check the form",
        Raw(f'<div class="hn-card hn-page-form">{form}</div>'),
        active=spec.root,
        status=422,
    )


def blocks_in(blocks: Sequence[object]) -> Iterator[object]:
    """Every block, with those inside sections."""
    for block in blocks:
        yield block
        if isinstance(block, Section):
            yield from block.blocks


async def load_page_choices(
    view: View, blocks: Sequence[object]
) -> dict[str, tuple[FormField, ...]]:
    """The loaded fields of every form on the page."""
    principal = view.site.principal
    found = {}
    for block in blocks_in(blocks):
        if isinstance(block, Form):
            found[""] = await load_choices(view.spec.fields, principal)
        elif isinstance(block, ActionForm):
            spec = form_action_spec(view, block)
            if view.site.may_open_action(spec):
                found[block.key] = await load_choices(spec.fields, principal)
    return found


def render_section(view: View, section: Section) -> Raw:
    inner = dataclasses.replace(view, label=section.title, nested=True)
    ident = f"hn-section-{next(view.ids)}"  # one counter per render: ids never repeat
    return view.site.parts.panel(
        ident, section.title, render_blocks(inner, section.blocks)
    )


def render_text(view: View, block: Text) -> Raw:  # noqa: ARG001
    return Raw(f'<p class="hn-page-text">{escape(block.text)}</p>')


def render_notice(view: View, block: Notice) -> Raw:
    return view.site.parts.notice(block.kind, block.text)


def render_stats(view: View, block: Stats) -> Raw:
    cards = Raw("".join(view.site.parts.stat(each) for each in block.stats))
    return view.site.admin.templates.render("stats", cards=cards)


def render_chart(_view: View, block: Chart) -> Raw:
    return chart_html(block)


RENDERERS: dict[type, Callable[[Any, Any], Raw]] = {
    Section: render_section,
    Text: render_text,
    Notice: render_notice,
    Table: render_table,
    Details: render_details,
    Stats: render_stats,
    Chart: render_chart,
    Form: render_form,
    ActionButton: render_action_button,
    ActionForm: render_action_form,
}


def render_block(view: View, block: object) -> Raw:
    render = RENDERERS.get(type(block))
    if render is None:
        raise TypeError(
            f"admin page {view.spec.path}: {type(block).__name__} is not a block"
        )
    return render(view, block)


def render_blocks(view: View, blocks: Sequence[object]) -> Raw:
    return Raw("".join(render_block(view, block) for block in blocks))


def count_forms(blocks: Sequence[object]) -> int:
    return sum(
        count_forms(block.blocks)
        if isinstance(block, Section)
        else isinstance(block, Form)
        for block in blocks
    )


async def show(
    view: View,
    page: Page,
    status: int,
    notice: Raw = Raw(""),  # noqa: B008
) -> Response:
    spec, site = view.spec, view.site
    forms = count_forms(page.blocks)
    if forms > 1 or (forms and spec.form is None):
        raise TypeError(
            f"admin page {spec.path}: a page holds at most one Form, "
            "and only when it declares form="
        )
    loaded = await load_page_choices(view, page.blocks)
    view = dataclasses.replace(view, label=spec.title, loaded=loaded)
    return await site.page(
        spec.title,
        render_blocks(view, page.blocks),
        crumbs=[(site.admin.workspace, site.url()), (spec.title, "")],
        header=site.header(spec.title, page.subtitle),
        notice=notice,
        active=spec.root,
        status=status,
    )


def redirect(
    site: Site, spec: PageSpec, target: Redirect, concrete_path: str
) -> Response:
    done = ""
    if target.notice is not None:
        if target.notice not in spec.notices:
            raise ValueError(
                f"admin page {spec.path}: Redirect(notice={target.notice!r}) is not "
                "declared in the page's notices="
            )
        done = done_code("page", spec.key, target.notice, target.tone)
    destination = target.to if target.to is not None else concrete_path
    location = build_redirect_location(
        site.admin.base, destination, query=target.query, done=done
    )
    return Response(303, headers=[("location", location)])


async def answer(
    view: View,
    result: object,
    status: int,
    notice: Raw = Raw(""),  # noqa: B008
) -> Response:
    if isinstance(result, Download):
        return download_response(view.site, result)
    if isinstance(result, Redirect):
        return redirect(
            view.site,
            view.spec,
            result,
            view.path or view.site.url(view.spec.root),
        )
    if isinstance(result, Page):
        return await show(view, result, status, notice)
    raise TypeError(
        f"admin page {view.spec.path} returned {type(result).__name__}; "
        "return Page(...), Redirect(...), or Download(...)"
    )


# -- the request -------------------------------------------------------------


def request_for(
    site: Site,
    concrete_path: str,
    data: Any = None,
    errors: Mapping[str, str] | None = None,
) -> PageRequest[Any]:
    return PageRequest(
        site.request,
        site.principal,
        data,
        errors or {},
        concrete_path,
        _site=site,
    )


async def render_call(
    spec: PageSpec, page: PageRequest[Any], bound: Mapping[str, Any]
) -> object:
    """Call the handler to show the page: no form was accepted, so a refusal here
    is a bug in the handler, not an outcome."""
    try:
        return await spec.handler(page, **bound)
    except (FormError, Refusal) as exc:
        raise RuntimeError(
            f"admin page {spec.path} raised {type(exc).__name__} while rendering; "
            "raise it only when page.data is set"
        ) from exc


async def write_call(
    view: View, page: PageRequest[Any], bound: Mapping[str, Any]
) -> Response:
    """Call the handler with the validated form and build its answer, in a savepoint
    unless the page opted out: a refusal, or a result that cannot be shown, rolls
    the handler's writes back."""

    async def run() -> Response:
        return await answer(view, await view.spec.handler(page, **bound), 200)

    if view.spec.atomic:
        async with current_database().atomic():
            return await run()
    return await run()


async def serve_get(
    site: Site, spec: PageSpec, bound: Mapping[str, Any], concrete_path: str
) -> Response:
    view = View(site, spec, None, {}, path=concrete_path)
    try:
        result = await render_call(spec, request_for(site, concrete_path), bound)
    except (NotFound, OutOfScope) as exc:
        return await site.problem(404, str(exc) or "Not found.")
    return await answer(view, result, 200, site.done_notice())


async def refuse_form(
    site: Site,
    spec: PageSpec,
    values: Mapping[str, Any],
    errors: Mapping[str, str],
    status: int,
    bound: Mapping[str, Any],
    concrete_path: str,
) -> Response:
    view = View(site, spec, values, errors, path=concrete_path)
    try:
        result = await render_call(
            spec, request_for(site, concrete_path, None, errors), bound
        )
    except (NotFound, OutOfScope) as exc:
        return await site.problem(404, str(exc) or "Not found.")
    return await answer(view, result, status)


async def serve_post(
    site: Site, spec: PageSpec, bound: Mapping[str, Any], concrete_path: str
) -> Response:
    assert spec.form is not None  # noqa: S101 - a form page has its schema
    data, errors = await read_checked_form(spec.form, spec.fields, site)
    values = submitted(spec, site.request)
    if errors:
        return await refuse_form(site, spec, values, errors, 422, bound, concrete_path)
    page = request_for(site, concrete_path, data)
    status = 422
    refused_errors: Mapping[str, str] = {}
    try:
        return await write_call(
            View(site, spec, values, {}, path=concrete_path), page, bound
        )
    except (NotFound, OutOfScope) as exc:
        return await site.problem(404, str(exc) or "Not found.")
    except FormError as exc:
        refused_errors = merge_unknown(spec, exc.errors)
    except REFUSALS as exc:  # a Refusal, or the database refusing the write
        status = 409
        refused_errors = {"": refusal_message(exc)}
    return await refuse_form(
        site, spec, values, refused_errors, status, bound, concrete_path
    )


async def serve_page(
    site: Site,
    spec: PageSpec,
    raw_params: Mapping[str, str],
    *,
    submit: bool,
) -> Response:
    """The whole flow of one page request, after the admin's access policy."""
    problem: tuple[int, str] | None = None
    bound: dict[str, Any] | None = None
    if not site.may_open(spec):
        problem = (404, "No such model.")  # as for an unknown slug
    elif submit and not site.csrf_ok():
        problem = (403, EXPIRED)
    else:
        bound = bind_path_params(spec.param_types, raw_params)
        if bound is None:
            problem = (404, "Not found.")
    if problem is not None:
        return await site.problem(*problem)
    assert bound is not None  # noqa: S101
    concrete_path = render_concrete_path(site.admin.base, spec.segments, raw_params)
    if submit:
        return await serve_post(site, spec, bound, concrete_path)
    return await serve_get(site, spec, bound, concrete_path)


def page_view(
    key: str, param_names: tuple[str, ...], *, submit: bool
) -> Callable[..., Awaitable[Response]]:
    """The route handler of one page, as the admin's other views are written."""

    async def view(
        self: API,
        request: Request,
        principal: Caller[Any],
        **raw_params: str,
    ) -> Response:
        admin = self.admin  # type: ignore[attr-defined]
        return await serve_page(
            Site(admin, request, principal),
            admin.pages[key],
            raw_params,
            submit=submit,
        )

    return attach_path_signature(view, param_names)


__all__ = [
    "ActionButton",
    "Block",
    "Chart",
    "Details",
    "Download",
    "Form",
    "FormError",
    "Notice",
    "Page",
    "PageRequest",
    "Redirect",
    "Section",
    "Stats",
    "Table",
    "Text",
]
