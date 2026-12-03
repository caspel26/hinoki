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
import inspect
import itertools
import re
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from typing import Any
from urllib.parse import urlencode

from hinoki.admin.components import icon_name, plain_text
from hinoki.admin.csrf import FIELD as CSRF_FIELD
from hinoki.admin.forms import TEXT_KINDS, FormField, label_of, render_field
from hinoki.admin.parts import Avatar, Badge, Link, Refusal, Stat
from hinoki.admin.site import REFUSALS, Site, refusal_message
from hinoki.admin.templates import Raw, escape
from hinoki.admin.users.service import ACTIONS
from hinoki.api import API
from hinoki.auth import Caller
from hinoki.errors import RegistrationError, ValidationError
from hinoki.http.request import Request
from hinoki.http.response import Response
from hinoki.orm import current_database
from hinoki.schema import Schema
from hinoki.schema.spec import FieldSpec

EXPIRED = "The form expired or is invalid. Reload and try again."
MAX_SLUG = 80  # the width of ``AdminGrant.model``, where a page's grant is stored
MAX_TEXT_INPUT = 200  # a longer ``str`` field becomes a textarea
NOTICE_CODE = re.compile(r"[a-z0-9-]+")
SAFE_HREF = re.compile(r"(?:/(?![/\\])|https?://)[^\x00-\x20\x7f]*")
NOTICE_KINDS = ("info", "ok", "error")
SCHEMA_KINDS = {
    "int": "number",
    "float": "number",
    "decimal": "decimal",
    "bool": "checkbox",
    "date": "date",
    "uuid": "uuid",
    "secret": "password",
}

type Cell = Any
type Handler = Callable[[PageRequest[Any]], Awaitable[Page | Redirect]]


class FormError(Exception):
    """Raised by a page handler to refuse a submitted form with one message per
    field (``""`` is a message for the whole form). The handler's writes are rolled
    back (unless the page declares ``atomic=False``) and the page is shown again
    with status ``422``."""

    def __init__(self, errors: Mapping[str, str]) -> None:
        super().__init__("; ".join(errors.values()))
        self.errors = dict(errors)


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


type Block = Section | Text | Notice | Table | Stats | Form


class Page:
    """What a handler returns to show a page: blocks under the page header."""

    __slots__ = ("blocks", "subtitle")

    def __init__(self, *blocks: Block, subtitle: str = "") -> None:
        self.blocks = blocks
        self.subtitle = subtitle


@dataclasses.dataclass(frozen=True, slots=True)
class Redirect:
    """Answer ``303`` back to the same page, optionally with a notice declared in
    the page's ``notices=`` and extra query parameters."""

    notice: str | None = None
    query: Mapping[str, str] | None = None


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

    def url(self, **query: str) -> str:
        """This page's URL with a query string (empty values are left out)."""
        found = {k: v for k, v in query.items() if v}
        if not found:
            return self.path
        return self.path + "?" + urlencode(found)


# -- registration ------------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class PageSpec:
    """One registered page."""

    slug: str
    title: str
    nav_group: str | None
    icon: str
    permission: str | None
    form: type[Schema] | None
    notices: Mapping[str, str]
    atomic: bool
    handler: Handler
    fields: tuple[FormField, ...]
    defaults: Mapping[str, Any]


def build_spec(  # noqa: PLR0913 - one value per option of the decorator
    slug: str,
    handler: Handler,
    *,
    title: str,
    nav_group: str | None,
    icon: str,
    permission: str | None,
    form: type[Schema] | None,
    notices: Mapping[str, str] | None,
    atomic: bool,
) -> PageSpec:
    """Check one page's options and build its form fields."""
    refuse = f"admin: page {slug} "
    if not isinstance(title, str) or not title.strip():
        raise RegistrationError(refuse + "needs a title")
    if len(slug) > MAX_SLUG:
        raise RegistrationError(refuse + f"slug is longer than {MAX_SLUG} characters")
    if not is_async(handler):
        raise RegistrationError(refuse + "handler must be an async callable")
    if nav_group is not None and (not isinstance(nav_group, str) or not nav_group):
        raise RegistrationError(refuse + "nav_group must be non-empty text")
    if permission is not None and (not isinstance(permission, str) or not permission):
        raise RegistrationError(refuse + "permission must be non-empty text")
    if not isinstance(atomic, bool):
        raise RegistrationError(refuse + "atomic must be True or False")
    declared = check_notices(refuse, notices)
    if form is not None and not (isinstance(form, type) and issubclass(form, Schema)):
        raise RegistrationError(refuse + "form must be a Schema class")
    fields = fields_for_schema(slug, form) if form is not None else ()
    defaults = schema_defaults(form)
    return PageSpec(
        slug, title, nav_group, icon_name(icon), permission, form, declared,
        atomic, handler, fields, defaults,
    )  # fmt: skip


def is_async(handler: object) -> bool:
    call = getattr(type(handler), "__call__", None)  # noqa: B004 - async callable instances
    return inspect.iscoroutinefunction(handler) or inspect.iscoroutinefunction(call)


def check_notices(refuse: str, notices: Mapping[str, str] | None) -> dict[str, str]:
    declared = dict(notices or {})
    for code, text in declared.items():
        if not NOTICE_CODE.fullmatch(code) or not isinstance(text, str) or not text:
            raise RegistrationError(
                refuse + f"notice {code!r} needs a code of [a-z0-9-] and non-empty text"
            )
    return declared


def fields_for_schema(slug: str, form: type[Schema]) -> tuple[FormField, ...]:
    """The form fields of a ``Schema``; a type no admin control exists for is
    refused now, not when the page is first opened."""
    for spec in form.specs().values():
        if spec.wire_name == CSRF_FIELD:
            raise RegistrationError(
                f"admin: page {slug}: field {spec.name!r} is named {CSRF_FIELD!r}, "
                "which the form posts itself; give it another name or an alias"
            )
    return tuple(field_for(slug, spec) for spec in form.specs().values())


def schema_defaults(form: type[Schema] | None) -> dict[str, Any]:
    """The plain defaults of a schema by wire name; a ``default_factory`` is not run
    just to show a form."""
    if form is None:
        return {}
    wire = {name: spec.wire_name for name, spec in form.specs().items()}
    return {
        wire[item.name]: item.default
        for item in dataclasses.fields(form)  # type: ignore[arg-type]
        if item.default is not dataclasses.MISSING and item.name in wire
    }


def field_for(slug: str, spec: FieldSpec) -> FormField:
    ftype = spec.ftype
    choices: tuple[tuple[str, str], ...] = ()
    select = False
    if ftype.enum_class is not None:
        kind, select = "text", True
        choices = tuple((str(m.value), m.name) for m in ftype.enum_class)
    elif ftype.kind == "str":
        limit = ftype.info.max_length
        kind = "text" if limit is not None and limit <= MAX_TEXT_INPUT else "textarea"
    elif ftype.kind in SCHEMA_KINDS:
        kind = SCHEMA_KINDS[ftype.kind]
    else:
        raise RegistrationError(
            f"admin: page {slug}: field {spec.name!r} has a type admin page forms "
            f"do not support ({ftype.kind})"
        )
    return FormField(
        spec.wire_name,
        label_of(spec.wire_name),
        kind,
        spec.required,
        ftype.nullable,
        not spec.required,
        ftype.info.max_length,
        str,
        select=select,
        choices=choices,
    )


def check_permission(
    spec: PageSpec, models: Mapping[str, Any], pages: Mapping[str, PageSpec]
) -> None:
    """With the admin's own users, a ``permission=`` must name a grant the Users
    editor can hand out: an action on a model, or the ``view`` of a page that holds
    its own grant."""
    if spec.permission is None:
        return
    slug, _, action = spec.permission.rpartition(":")
    if slug in models:
        held = action in ACTIONS
    else:
        target = pages.get(slug)
        held = target is not None and target.permission is None and action == "view"
    if not held:
        raise RegistrationError(
            f"admin: page {spec.slug} needs permission {spec.permission!r}, "
            "which no grant can hold"
        )


# -- reading the form --------------------------------------------------------


def form_input(spec: PageSpec, request: Request) -> dict[str, list[str]]:
    """The declared fields' posted text; an empty optional or non-text input counts
    as not given, so the schema default or its ``required`` error applies."""
    data: dict[str, list[str]] = {}
    for field in spec.fields:
        if field.kind == "checkbox":
            data[field.name] = ["true" if field.name in request.POST else "false"]
            continue
        values = request.POST.getlist(field.name)
        blank = values == [""] and (field.nullable or field.kind not in TEXT_KINDS)
        if values and not blank:
            data[field.name] = values
    return data


def read_form(spec: PageSpec, request: Request) -> tuple[Any, dict[str, str]]:
    """``(instance, {})`` for a valid submission, else ``(None, errors)``. Only the
    declared fields are read, so ``csrf`` and extra keys never reach the schema."""
    assert spec.form is not None  # noqa: S101 - a form page has its schema
    try:
        return spec.form.validate_text(form_input(spec, request)), {}
    except ValidationError as exc:
        names = {field.name for field in spec.fields}
        errors: dict[str, str] = {}
        for detail in exc.details:
            root = detail.path.split(".")[0]
            errors.setdefault(root if root in names else "", detail.message)
        return None, errors


def merge_unknown(spec: PageSpec, errors: Mapping[str, str]) -> dict[str, str]:
    """A message for a field the form does not have moves to the form level."""
    names = {field.name for field in spec.fields}
    merged: dict[str, str] = {}
    for name, message in errors.items():
        key = name if name in names else ""
        merged[key] = f"{merged[key]} {message}" if key in merged else message
    return merged


def submitted(spec: PageSpec, request: Request) -> dict[str, Any]:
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


def initial_values(spec: PageSpec, initial: Mapping[str, Any]) -> dict[str, Any]:
    """What a GET shows: ``initial``, else the schema's default; an enum member is
    shown by its value, as it is posted."""
    names = {field.name for field in spec.fields}
    return {
        name: value.value if isinstance(value, enum.Enum) else value
        for name, value in {**spec.defaults, **initial}.items()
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
    label: str = ""
    nested: bool = False
    ids: Iterator[int] = dataclasses.field(default_factory=itertools.count)


def page_cell(view: View, value: Cell) -> Raw:
    """A cell. ``Raw`` is not special: it is escaped like any text."""
    parts = view.site.parts
    if isinstance(value, Badge):
        return parts.badge(value)
    if isinstance(value, Avatar):
        return parts.avatar(value.name)
    if isinstance(value, Link):
        return link_html(value)
    return escape(
        plain_text(str(value) if isinstance(value, Raw) else value, parts.timezone)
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


def render_form(view: View, block: Form) -> Raw:
    site, spec = view.site, view.spec
    templates = site.admin.templates
    values = (
        view.values if view.values is not None else initial_values(spec, block.initial)
    )
    fields = "".join(
        render_field(
            templates,
            field,
            values.get(field.name),
            view.errors.get(field.name),
            field.choices or None,
            site.admin.timezone,
        )
        for field in spec.fields
    )
    summary = Raw("")
    if view.errors:
        summary = site.parts.notice(
            "error", view.errors.get("") or "Check the highlighted fields."
        )
    form = templates.render(
        "form",
        action=site.url(spec.slug),
        csrf=site.token,
        summary=summary,
        fields=Raw(fields),
        meta=Raw(""),
        delete=Raw(""),
        cancel=site.url(spec.slug),
        submit=block.submit,
    )
    return (
        form if view.nested else Raw(f'<div class="hn-card hn-page-form">{form}</div>')
    )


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


RENDERERS: dict[type, Callable[[Any, Any], Raw]] = {
    Section: render_section,
    Text: render_text,
    Notice: render_notice,
    Table: render_table,
    Stats: render_stats,
    Form: render_form,
}


def render_block(view: View, block: object) -> Raw:
    render = RENDERERS.get(type(block))
    if render is None:
        raise TypeError(
            f"admin page {view.spec.slug}: {type(block).__name__} is not a block"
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
            f"admin page {spec.slug}: a page holds at most one Form, "
            "and only when it declares form="
        )
    view = dataclasses.replace(view, label=spec.title)
    return await site.page(
        spec.title,
        render_blocks(view, page.blocks),
        crumbs=[(site.admin.workspace, site.url()), (spec.title, "")],
        header=site.header(spec.title, page.subtitle),
        notice=notice,
        active=spec.slug,
        status=status,
    )


def redirect(site: Site, spec: PageSpec, target: Redirect) -> Response:
    query = dict(target.query or {})
    if target.notice is not None:
        if target.notice not in spec.notices:
            raise ValueError(
                f"admin page {spec.slug}: Redirect(notice={target.notice!r}) is not "
                "declared in the page's notices="
            )
        query["done"] = f"page:{spec.slug}:{target.notice}"
    return Response(303, headers=[("location", site.url(spec.slug, **query))])


async def answer(
    view: View,
    result: object,
    status: int,
    notice: Raw = Raw(""),  # noqa: B008
) -> Response:
    if isinstance(result, Redirect):
        return redirect(view.site, view.spec, result)
    if isinstance(result, Page):
        return await show(view, result, status, notice)
    raise TypeError(
        f"admin page {view.spec.slug} returned {type(result).__name__}; "
        "return Page(...) or Redirect(...)"
    )


# -- the request -------------------------------------------------------------


def request_for(
    site: Site,
    spec: PageSpec,
    data: Any = None,
    errors: Mapping[str, str] | None = None,
) -> PageRequest[Any]:
    return PageRequest(
        site.request, site.principal, data, errors or {}, site.url(spec.slug)
    )


async def render_call(spec: PageSpec, page: PageRequest[Any]) -> object:
    """Call the handler to show the page: no form was accepted, so a refusal here
    is a bug in the handler, not an outcome."""
    try:
        return await spec.handler(page)
    except (FormError, Refusal) as exc:
        raise RuntimeError(
            f"admin page {spec.slug} raised {type(exc).__name__} while rendering; "
            "raise it only when page.data is set"
        ) from exc


async def write_call(view: View, page: PageRequest[Any]) -> Response:
    """Call the handler with the validated form and build its answer, in a savepoint
    unless the page opted out: a refusal, or a result that cannot be shown, rolls
    the handler's writes back."""

    async def run() -> Response:
        return await answer(view, await view.spec.handler(page), 200)

    if view.spec.atomic:
        async with current_database().atomic():
            return await run()
    return await run()


async def serve_get(site: Site, spec: PageSpec) -> Response:
    view = View(site, spec, None, {})
    result = await render_call(spec, request_for(site, spec))
    return await answer(view, result, 200, site.done_notice())


async def refuse_form(
    site: Site,
    spec: PageSpec,
    values: Mapping[str, Any],
    errors: Mapping[str, str],
    status: int,
) -> Response:
    view = View(site, spec, values, errors)
    result = await render_call(spec, request_for(site, spec, None, errors))
    return await answer(view, result, status)


async def serve_post(site: Site, spec: PageSpec) -> Response:
    data, errors = read_form(spec, site.request)
    values = submitted(spec, site.request)
    if errors:
        return await refuse_form(site, spec, values, errors, 422)
    page = request_for(site, spec, data)
    try:
        return await write_call(View(site, spec, values, {}), page)
    except FormError as exc:
        return await refuse_form(
            site, spec, values, merge_unknown(spec, exc.errors), 422
        )
    except REFUSALS as exc:  # a Refusal, or the database refusing the write
        return await refuse_form(site, spec, values, {"": refusal_message(exc)}, 409)


async def serve_page(site: Site, spec: PageSpec, *, submit: bool) -> Response:
    """The whole flow of one page request, after the admin's access policy."""
    if not site.may_open(spec):
        return await site.problem(404, "No such model.")  # as for an unknown slug
    if not submit:
        return await serve_get(site, spec)
    if not site.csrf_ok():
        return await site.problem(403, EXPIRED)
    return await serve_post(site, spec)


def page_view(slug: str, *, submit: bool) -> Callable[..., Awaitable[Response]]:
    """The route handler of one page, as the admin's other views are written."""

    async def view(self: API, request: Request, principal: Caller[Any]) -> Response:
        admin = self.admin  # type: ignore[attr-defined]
        return await serve_page(
            Site(admin, request, principal), admin.pages[slug], submit=submit
        )

    return view


__all__ = [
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
