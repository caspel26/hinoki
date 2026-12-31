"""One admin request: urls, navigation, page chrome and the shared helpers."""

from __future__ import annotations

import dataclasses
import typing
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, cast
from urllib.parse import quote, unquote, urlencode, urlsplit, urlunsplit

from hinoki.admin.components import initials
from hinoki.admin.csrf import cookie_header
from hinoki.admin.modeladmin import ModelAdmin, OutOfScope
from hinoki.admin.outcomes import OUTCOME_PREFIX, render_outcome
from hinoki.admin.parts import TONES, Refusal, Tone
from hinoki.admin.templates import Raw
from hinoki.admin.users.auth import EVERYTHING
from hinoki.admin.users.service import ACTIONS
from hinoki.auth import Caller
from hinoki.db import (
    CheckViolation,
    DatabaseError,
    Deadlock,
    ForeignKeyViolation,
    NotNullViolation,
    UniqueViolation,
)
from hinoki.errors import (
    CascadeTooLarge,
    ModelValidationError,
    NotFound,
    ProtectedError,
)
from hinoki.http.request import Request
from hinoki.http.response import Response
from hinoki.orm import Model, QuerySet, current_database
from hinoki.orm.queryset import NO_RETURNING, SubQuery
from hinoki.runtime.binding import to_int
from hinoki.ui.contexts import Crumb, NavLink
from hinoki.ui.fragments import icon_name
from hinoki.ui.templates import escape

if typing.TYPE_CHECKING:
    from hinoki.admin.actions import ActionSpec
    from hinoki.admin.core import Admin
    from hinoki.admin.modeladmin import ModelAdmin
    from hinoki.admin.pages import PageSpec

CSP = "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
SECURITY_HEADERS = (
    ("content-security-policy", CSP),
    ("x-content-type-options", "nosniff"),
    ("cache-control", "no-store"),
    ("referrer-policy", "same-origin"),
)
NOTICES = {
    "created": "Created.",
    "saved": "Saved.",
    "deleted": "Deleted.",
    "restored": "Restored.",
    "hard-deleted": "Permanently deleted.",
    "password": "Password changed.",
}
MAX_PAGE = 1_000_000
MAX_QUERY = 200
MAX_RETURN_TO = 2000
FILTER_PARAM = "f."
MAX_FILTERS = 8  # filter values one list request may carry
MAX_FILTER_VALUE = 200  # characters of one filter value
MAX_FILTER_NAME = 128  # characters of a ``field.operator`` parameter name
INT_MIN, INT_MAX = -(2**63), 2**63 - 1
OPTION_LIMIT = 200
RECENT = 5
SEARCH_HITS = 5
DASHBOARD_STATS = 6
ACTION_NOTICE_PARTS = 3
ACTION_NOTICE_COUNT_PARTS = 5


def split_tone(done: str) -> tuple[str, Tone]:
    """``done`` without the tone a ``Redirect`` appended, and that tone."""
    code, _, last = done.rpartition(":")
    if code.count(":") == ACTION_NOTICE_PARTS - 1 and last in TONES:
        return code, Tone(last)
    return done, Tone.OK


@dataclasses.dataclass(frozen=True, slots=True)
class ListState:
    """The list's query string: search, page, tab, sort, filters (``f.<field>.<op>``
    as ``(field.op, value)``, blank values dropped and one more than
    ``MAX_FILTERS`` kept so that the list can refuse them), the done notice and
    the admin page a bulk action returns to."""

    q: str = ""
    page: int = 1
    view: int = 0
    sort: str = ""
    direction: str = "asc"
    done: str = ""
    deleted: bool = False
    return_to: str = ""
    filters: tuple[tuple[str, str], ...] = ()

    @classmethod
    def from_request(cls, request: Request, base: str = "") -> ListState:
        """The state of ``request``; a ``return_to`` outside the admin at
        ``base`` is dropped."""
        get = request.GET
        back = get.get("return_to", "")[:MAX_RETURN_TO]
        return cls(
            q=get.get("q", "").replace("\x00", "")[:MAX_QUERY],
            page=number(get.get("page", "1"), 1, MAX_PAGE),
            view=number(get.get("view", "0"), 0, 50),
            sort=get.get("sort", "")[:64],
            direction="desc" if get.get("dir") == "desc" else "asc",
            done=get.get("done", ""),
            deleted=get.get("deleted") == "1",
            return_to=(safe_admin_path(base, back) or "") if back else "",
            filters=filters_of(request),
        )

    def query(self, **changes: Any) -> dict[str, str]:
        """Non-default parameters as strings, with ``changes`` applied."""
        state = dataclasses.replace(self, **changes)
        found = {
            "q": state.q,
            "page": str(state.page) if state.page != 1 else "",
            "view": str(state.view) if state.view else "",
            "sort": state.sort,
            "dir": state.direction if state.sort and state.direction == "desc" else "",
            "done": state.done,
            "deleted": "1" if state.deleted else "",
            "return_to": state.return_to,
        }
        found.update({f"{FILTER_PARAM}{name}": v for name, v in state.filters})
        return {k: v for k, v in found.items() if v}


def filters_of(request: Request) -> tuple[tuple[str, str], ...]:
    """The non-blank ``f.<field>.<op>`` values of ``request``, at most one more
    than ``MAX_FILTERS``, each cut one character past its limit."""
    found: list[tuple[str, str]] = []
    for name in request.GET:
        if not name.startswith(FILTER_PARAM):
            continue
        for value in request.GET.getlist(name):
            if value and len(found) <= MAX_FILTERS:
                found.append(
                    (
                        name[len(FILTER_PARAM) :][: MAX_FILTER_NAME + 1],
                        value[: MAX_FILTER_VALUE + 1],
                    )
                )
    return tuple(found)


def admin_url(
    base: str, parts: Sequence[str], query: Mapping[str, str], slash: bool
) -> str:
    path = "/".join([base, *[quote(p, safe="") for p in parts]]) or "/"
    if slash and not path.endswith("/"):
        path += "/"
    found = {k: v for k, v in query.items() if v}
    return path + ("?" + urlencode(found) if found else "")


def _has_unsafe_segment(path: str) -> bool:
    for seg in path.split("/"):
        decoded = unquote(seg)
        if decoded in {".", ".."} or "/" in decoded or "\\" in decoded:
            return True
    return False


_MIN_SAFE_ORD = 0x21
_DEL_ORD = 0x7F


def safe_admin_path(base: str, target: str) -> str | None:
    """Return ``target`` if it is a safe relative admin path, else ``None``."""
    invalid_raw = (
        not isinstance(target, str)
        or not target
        or any(ord(ch) < _MIN_SAFE_ORD or ord(ch) >= _DEL_ORD for ch in target)
        or "\\" in target
        or target.startswith("//")
    )
    if invalid_raw:
        return None
    split = urlsplit(target)
    path = split.path
    bad_split = (
        bool(split.scheme or split.netloc or split.fragment)
        or not path.startswith("/")
        or _has_unsafe_segment(path)
    )
    if bad_split or (base and path != base and not path.startswith(base + "/")):
        return None
    return urlunsplit(("", "", path, split.query, ""))


def number(raw: str, low: int, high: int) -> int:
    try:
        value = to_int(raw)
    except ValueError:
        return low
    return max(low, min(high, value))


def principal_name(principal: Caller[Any]) -> str:
    return principal.id


class Site:
    """One request: who is asking, which token to embed, how to answer."""

    def __init__(self, admin: Admin, request: Request, principal: Caller[Any]) -> None:
        self.admin = admin
        self.request = request
        self.principal = principal
        self.parts = admin.parts
        self.state = ListState.from_request(request, admin.base)
        self.token, self.fresh = admin.csrf.issue(request, principal.id)

    # -- urls ---------------------------------------------------------------

    def url(self, *parts: str, **query: str) -> str:
        """The admin URL of ``parts`` (quoted), ending in ``/`` when the admin
        has ``trailing_slash=True``, with the non-empty ``query`` values."""
        return admin_url(self.admin.base, parts, query, self.admin.trailing_slash)

    def asset(self, name: str) -> str:
        v = self.admin.digests[name]
        return admin_url(self.admin.base, ("static", name), {"v": v}, slash=False)

    def entry(self, slug: str) -> ModelAdmin[Any] | None:
        found = self.admin.models.get(slug)
        return found if found and found.can(self.principal, "view") else None

    # -- rows for custom pages and actions ------------------------------------

    def registered[M: Model](
        self, model: type[M], slug: str | None = None
    ) -> ModelAdmin[M]:
        """The one ``ModelAdmin`` registered for exactly ``model`` (and ``slug``)."""
        return find_registration(self.admin.models, model, slug)[1]

    async def scoped_row[M: Model](
        self,
        model: type[M],
        key: object,
        action: str,
        slug: str | None,
        narrow: Callable[[QuerySet[M]], QuerySet[M]] | None = None,
    ) -> M:
        """The row ``key`` if the caller may ``action`` it, as the model pages
        decide it; otherwise ``NotFound``, whatever the reason."""
        entry = self.registered(model, slug)
        needed = row_permission(entry, self.principal, action)
        value = parse_key(entry, str(key))
        if value is None:
            raise NotFound("Not found.")
        query = narrowed(entry.active_scope(self.principal), narrow)
        row = await query.filter(**{model.__primary_key__: value}).afirst()
        if row is None or not allows(entry, self.principal, row, needed):
            raise NotFound("Not found.")
        return row

    async def scoped_rows[M: Model](
        self,
        model: type[M],
        narrow: Callable[[QuerySet[M]], QuerySet[M]] | None,
        action: str,
        slug: str | None,
    ) -> list[M]:
        """The scope's rows (``narrow``ed) that the caller may ``action``."""
        entry = self.registered(model, slug)
        needed = row_permission(entry, self.principal, action)
        query = narrowed(entry.active_scope(self.principal), narrow)
        return [
            row for row in await query if allows(entry, self.principal, row, needed)
        ]

    # -- pieces of the page -------------------------------------------------

    async def nav_links(self, active: str) -> tuple[NavLink, ...]:
        """The navigation as data: the overview, each model the caller may
        view, then the custom pages they may open (see ``page_links``)."""
        links = [NavLink(self.url(), "Overview", "house", active == "", None, "")]
        for slug, entry in self.admin.models.items():
            if not entry.can(self.principal, "view"):
                continue
            count = (
                await entry.visible_count(
                    self.principal, entry.queryset(self.principal)
                )
                if entry.show_count
                else None
            )
            links.append(
                NavLink(
                    self.url(slug),
                    entry.plural(),
                    icon_name(entry.icon),
                    slug == active,
                    count,
                    "",
                )
            )
        return (*links, *self.page_links(active))

    def nav_markup(self, links: Sequence[NavLink]) -> Raw:
        """The built-in links of ``links``, with a heading before each group."""
        items: list[str] = []
        group = ""
        for link in links:
            if link.group != group:
                group = link.group
                items.append(
                    self.admin.templates.component("AdminNavGroup", label=group)
                )
            items.append(
                self.parts.nav_item(
                    link.href, link.label, link.icon, link.count, link.current
                )
            )
        return Raw("\n".join(items))

    def has_permission(self, permission: str) -> bool:
        """Whether the caller holds ``permission``. For a registered model grant
        ``<slug>:<action>``, this delegates to ``ModelAdmin.can`` so custom
        ``can()`` narrowing applies everywhere, and enforces ``principal.permissions``
        under ``Admin(access=...)`` as well."""
        slug, _, action = permission.rpartition(":")
        entry = self.admin.models.get(slug)
        held = self.principal.permissions
        if entry is not None and action:
            if action not in ACTIONS:
                return False
            if (
                self.admin.users is None
                and EVERYTHING not in held
                and permission not in held
            ):
                return False
            return entry.can(self.principal, action)
        return EVERYTHING in held or permission in held

    def has_permissions(self, needed: str | Sequence[str]) -> bool:
        if isinstance(needed, str):
            return self.has_permission(needed)
        return all(self.has_permission(perm) for perm in needed)

    def may_open(self, spec: PageSpec) -> bool:
        """Whether the caller may open a custom page: the grant ``<slug>:view`` (or
        the page's own ``permissions``) with the admin's own users; with
        ``Admin(access=...)`` anyone admitted, unless the page names permissions."""
        if spec.permissions is None:
            if self.admin.users is None:
                return True
            return self.has_permission(f"{spec.root}:view")
        return self.has_permissions(spec.permissions)

    def may_open_action(self, spec: ActionSpec) -> bool:
        """Whether the caller may invoke an ``@site.action``."""
        if spec.permissions is None:
            return self.admin.users is None
        return self.has_permissions(spec.permissions)

    def page_links(self, active: str) -> list[NavLink]:
        """The top-level pages the caller may open: those without a group first,
        then each group, in the order of the group's first page."""
        groups: dict[str, list[NavLink]] = {"": []}
        for spec in self.admin.pages.values():
            if not spec.nested and self.may_open(spec):
                group = spec.nav_group or ""
                groups.setdefault(group, []).append(
                    NavLink(
                        self.url(spec.root),
                        spec.title,
                        icon_name(spec.icon),
                        spec.root == active,
                        None,
                        group,
                    )
                )
        return [link for links in groups.values() for link in links]

    def extra_links(self) -> tuple[NavLink, ...]:
        return tuple(
            NavLink(link.href, link.label, icon_name(link.icon), False, None, "")
            for link in self.admin.links
        )

    def user_card(self) -> Raw:
        name = principal_name(self.principal)
        links = {"password": "", "logout": "", "csrf": "", "logout_url": ""}
        if self.admin.users is not None:
            links.update(
                password=self.admin.href("/password"),
                logout=self.admin.href("/logout"),
                csrf=self.token,
            )
        else:
            links["logout_url"] = self.admin.logout_url
        action = self.admin.templates.component("AdminUserActions", **links)
        return self.admin.templates.render(
            "usercard",
            avatar=self.admin.templates.component(
                "AdminUserAvatar", initials=initials(name)
            ),
            name=name,
            role=self.admin.role(self.principal),
            action=action,
        )

    def topbar(self, crumbs: list[tuple[str, str]], query: str = "") -> Raw:
        t = self.admin.templates
        items = tuple(Crumb(label=label, href=href) for label, href in crumbs)
        return t.render(
            "topbar",
            crumbs=t.component("AdminCrumbs", items=items),
            search_action=self.url("search"),
            query=query,
            actions=t.component("AdminThemeToggle"),
        )

    def header(self, title: str, subtitle: str = "", actions: Raw = Raw("")) -> Raw:  # noqa: B008
        return self.admin.templates.render(
            "pageheader", title=title, subtitle=subtitle, actions=actions
        )

    async def page(  # noqa: PLR0913 - one value per part of the page
        self,
        title: str,
        content: Raw,
        *,
        crumbs: list[tuple[str, str]] | None = None,
        header: Raw | None = None,
        drawer: Raw = Raw(""),  # noqa: B008
        notice: Raw = Raw(""),  # noqa: B008
        active: str = "",
        status: int = 200,
        query: str = "",
    ) -> Response:
        admin = self.admin
        t = admin.templates
        crumb_list = crumbs or [(admin.workspace, self.url()), (title, "")]
        nav_items = await self.nav_links(active)
        extra_items = self.extra_links()
        brand: dict[str, object] = {
            "home": self.url(),
            "site": admin.site,
            "logo": admin.logo_mark,
            "user": self.user_card(),
            "nav_items": nav_items,
            "extra_items": extra_items,
        }
        sidebar = t.render(
            "sidebar",
            tagline=admin.tagline,
            nav=self.nav_markup(nav_items),
            extra=self.nav_markup(extra_items),
            **brand,
        )
        shell = t.render(
            "shell",
            **brand,
            edit=admin.theme.edit,
            layout=admin.theme.layout,
            list_style=admin.theme.list_style,
            sidebar=sidebar,
            topbar=self.topbar(crumb_list, query),
            header=header if header is not None else self.header(title),
            notice=notice,
            content=content,
            drawer=drawer,
        )
        script = self.asset("admin.js")
        html = t.render(
            "page",
            theme=admin.theme.name,
            title=title,
            site=admin.site,
            stylesheet=self.asset("admin.css"),
            script=script,
            scripts=Raw(f'<script src="{escape(script)}"></script>\n'),
            sprite=t.sprite,
            shell=shell,
        )
        headers = list(SECURITY_HEADERS)
        if self.fresh:
            headers.append(
                cookie_header(
                    self.request,
                    self.token,
                    admin.base,
                    secure=admin.secure_cookies,
                    name=admin.csrf.cookie,
                )
            )
        return Response(status, html, headers, "text/html; charset=utf-8")

    async def problem(self, status: int, text: str) -> Response:
        return await self.page(
            str(status), Raw(""), status=status, notice=self.parts.notice("error", text)
        )

    def csrf_ok(self) -> bool:
        return self.admin.csrf.valid(self.request, self.principal.id)

    def done_notice(self) -> Raw:
        if self.state.done.startswith(OUTCOME_PREFIX):
            return self.outcome_notice(self.state.done[len(OUTCOME_PREFIX) :])
        code, tone = split_tone(self.state.done)
        text = (
            NOTICES.get(self.state.done)
            or self.action_done_notice()
            or self.page_done_notice(code)
            or self.custom_action_done_notice(code)
        )
        return self.parts.toned_notice(tone, text) if text else Raw("")

    def outcome_notice(self, outcome_id: str) -> Raw:
        """The outcome an action left for this account; nothing once it expired
        or when it belongs to another account."""
        found = self.admin.outcomes.get(outcome_id, self.principal.id)
        if found is None:
            return Raw("")
        return self.parts.toned_notice(found.tone, render_outcome(found))

    def page_done_notice(self, done: str) -> str:
        """The text of ``?done=page:<key>:<code>``, only when the page exists, the
        caller may open it and it declares the code."""
        parts = done.split(":")
        if len(parts) != ACTION_NOTICE_PARTS or parts[0] != "page":
            return ""
        spec = self.admin.pages.get(parts[1])
        if spec is None or not self.may_open(spec):
            return ""
        return spec.notices.get(parts[2], "")

    def custom_action_done_notice(self, done: str) -> str:
        """The text of ``?done=act:<key>:<code>``, only when the action exists,
        the caller may invoke it and it declares the code."""
        parts = done.split(":")
        if len(parts) != ACTION_NOTICE_PARTS or parts[0] != "act":
            return ""
        spec = self.admin.actions.get(parts[1])
        if spec is None or not self.may_open_action(spec):
            return ""
        return spec.notices.get(parts[2], "")

    def action_done_notice(self) -> str:
        """The confirmed bulk action message, after checking model visibility."""
        parts = self.state.done.split(":")
        if len(parts) not in (ACTION_NOTICE_PARTS, 4, 5) or parts[0] != "action":
            return ""
        entry = self.admin.models.get(parts[1])
        if entry is None or not entry.can(self.principal, "view"):
            return ""
        special = {
            "restore": ("restored", "change"),
            "hard-delete": ("hard-deleted", "delete"),
        }
        if len(parts) == ACTION_NOTICE_PARTS and parts[2] in special:
            notice, permission = special[parts[2]]
            if not entry.can(self.principal, permission):
                return ""
            return NOTICES[notice]
        action = next(
            (
                candidate
                for candidate in entry.bulk_actions
                if candidate.name == parts[2]
            ),
            None,
        )
        if action is None or not entry.can(self.principal, action.name):
            return ""
        if len(parts) == ACTION_NOTICE_PARTS:
            return f"{action.label} completed."
        template = action.notices.get(parts[3])
        if template is None:
            return f"{action.label} completed."
        if len(parts) == ACTION_NOTICE_COUNT_PARTS:
            return (
                template.replace("{count}", parts[4])
                if parts[4].isdigit()
                else f"{action.label} completed."
            )
        return template


# -- list pages --------------------------------------------------------------


REFUSALS = (
    UniqueViolation,
    ForeignKeyViolation,
    ProtectedError,
    CascadeTooLarge,
    Refusal,
    OutOfScope,
    ModelValidationError,
    NotNullViolation,
    CheckViolation,
    DatabaseError,
)


def refusal_message(error: BaseException) -> str:
    """The message a form shows for a refused write (one of ``REFUSALS``)."""
    if isinstance(error, UniqueViolation):
        return "That value is already in use."
    if isinstance(error, ForeignKeyViolation | ProtectedError | CascadeTooLarge):
        return "That refers to, or is used by, another row."
    if isinstance(error, Refusal):
        return str(error)
    if isinstance(error, OutOfScope):
        return "That change would move the row out of the rows you may manage."
    if isinstance(error, ModelValidationError):
        return "; ".join(f"{item.path}: {item.message}" for item in error.details)
    return "The database rejected these values."


async def guarded(operation: Awaitable[Any]) -> str:
    """Run a write in its own savepoint so a refused statement rolls back alone;
    returns a message for the form, or ``""`` on success."""
    try:
        async with current_database().atomic():
            await operation
    except Deadlock:
        raise  # MySQL rolled the whole transaction back: no form to go back to
    except REFUSALS as error:
        return refusal_message(error)
    return ""


KEY_TYPES: dict[type[Any], Any] = {}


def key_type(model: type[Any]) -> Any:
    """The primary key's annotation; resolved once per model, not per request."""
    kind = KEY_TYPES.get(model)
    if kind is None:
        kind = KEY_TYPES[model] = typing.get_type_hints(model)[model.__primary_key__]
    return kind


def parse_key(entry: ModelAdmin[Any], raw: str) -> Any:
    """The primary key from its URL text, or ``None`` when it cannot be one."""
    kind = key_type(entry.model)
    if "\x00" in raw:
        return None  # PostgreSQL cannot store or compare NUL: not a key
    try:
        if kind is int:
            value = to_int(raw)
            return value if INT_MIN <= value <= INT_MAX else None
        if kind is str:
            return raw
        return kind(raw)
    except (ValueError, TypeError):
        return None


def allows(
    entry: ModelAdmin[Any], principal: Caller[Any], row: Any, action: str
) -> bool:
    """The row check every admin page applies: live, viewable, and ``action``
    allowed."""
    return (
        row is not None
        and not row.is_deleted
        and entry.can(principal, "view", row)
        and (action == "view" or entry.can(principal, action, row))
    )


def find_registration[M: Model](
    models: Mapping[str, ModelAdmin[Any]], model: type[M], slug: str | None
) -> tuple[str, ModelAdmin[M]]:
    """The slug and ``ModelAdmin`` of the one registration of exactly ``model``
    (under ``slug``, when given); ``LookupError`` for none or several."""
    found = {
        name: entry
        for name, entry in models.items()
        if entry.model is model and (slug is None or name == slug)
    }
    if len(found) != 1:
        where = f" under the slug {slug!r}" if slug is not None else ""
        problem = (
            f"is registered as {', '.join(map(repr, found))}: pass slug="
            if found
            else f"is not registered in this admin{where}"
        )
        raise LookupError(f"admin: {model.__name__} {problem}")
    name, entry = next(iter(found.items()))
    return name, cast("ModelAdmin[M]", entry)


def narrowed[M: Model](
    scope: QuerySet[M], narrow: Callable[[QuerySet[M]], QuerySet[M]] | None
) -> QuerySet[M]:
    """``scope`` after ``narrow``, which may only add to it."""
    if narrow is None:
        return scope
    query = narrow(private_copy(scope))
    check_narrowed(scope, query)
    return query


def row_permission(entry: ModelAdmin[Any], principal: Caller[Any], action: str) -> str:
    """The permission a row must grant for ``action``, after the model-level checks
    the model pages make; ``NotFound`` when the model refuses. A bulk action also
    needs the model's permission, and ``restore`` and ``hard-delete`` need
    ``change`` and ``delete``, as on the list."""
    if not entry.can(principal, "view"):
        raise NotFound("Not found.")
    if action in {"view", "add", "change", "delete"}:
        return action
    needed = {"restore": "change", "hard-delete": "delete"}.get(action, action)
    if not entry.can(principal, needed):
        raise NotFound("Not found.")
    return needed


def private_copy(scope: QuerySet[Any]) -> QuerySet[Any]:
    """``scope`` with its own filter values, so that code which changes a query in
    place cannot change the scope it is checked against."""
    query = scope.derive(filters=copy_conditions(scope.filters))
    if scope.subfilters:  # only a LinkedQuerySet has them, as its own attribute
        cast("Any", query).subfilters = copy_conditions(scope.subfilters)
    return query


def copy_conditions(value: Any) -> Any:
    """A copy of every list, tuple and subquery of a query's conditions. The
    values in them are shared: some, such as a JSON parameter, cannot be copied
    and are only equal to themselves."""
    if isinstance(value, list):
        return [copy_conditions(item) for item in value]
    if isinstance(value, tuple):
        return tuple(copy_conditions(item) for item in value)
    if isinstance(value, SubQuery):
        return dataclasses.replace(
            value,
            joins=copy_conditions(value.joins),
            filters=copy_conditions(value.filters),
            checks=copy_conditions(value.checks),
            subfilters=copy_conditions(value.subfilters),
        )
    return value


def check_narrowed(scope: QuerySet[Any], query: object) -> None:
    """``narrow`` may only add to the scope: same model, and the scope's filters
    and subfilters still first. A query built afresh, such as ``Post.all()``, is a
    ``TypeError``, never a widening."""
    if not (
        isinstance(query, QuerySet)
        and query.model is scope.model
        and query.filters[: len(scope.filters)] == scope.filters
        and query.subfilters[: len(scope.subfilters)] == scope.subfilters
    ):
        raise TypeError(
            "admin: narrow must return the query it was given, narrowed with "
            "filter(), exclude(), order_by(), limit() and the like"
        )


def row_lock(table: str, dialect: str) -> str:
    """The ``FOR UPDATE`` clause the database understands, if any."""
    if dialect == "sqlite":
        return ""
    if dialect in {"mysql", "mariadb"}:
        return " FOR UPDATE"
    return f' FOR UPDATE OF "{table}"'


def locked_sql(query: QuerySet[Any], dialect: str) -> tuple[str, list[Any]]:
    """``query`` compiled to lock the rows it returns."""
    if dialect in NO_RETURNING:
        return query.compile_current(dialect)
    sql, params = query.compile(dialect=dialect)
    return sql + row_lock(query.model.__table__, dialect), params


async def find_row(site: Site, entry: ModelAdmin[Any], raw: str) -> Any:
    key = parse_key(entry, raw)
    if key is None:
        return None
    query = entry.queryset(site.principal).filter(**{entry.model.__primary_key__: key})
    return await query.afirst()


# -- views -------------------------------------------------------------------
