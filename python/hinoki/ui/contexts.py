"""The published contexts of the built-in components: contract 1.

Every built-in admin and ui template is a component file,
``hinoki/ui/assets/components/<Name>.html``, and each one has a frozen context
class here that names what it reads:

* a ``str`` field is text, escaped where it is placed;
* an ``Html`` field is html Hinoki already rendered, placed in text only;
* a ``bool`` field is a flag the template tests with ``{% if %}``;
* any other field is data the template reads with dotted paths and loops.

These classes are the single source of the names and kinds of each built-in
component. ``SHAPES`` lists them by component name, and ``LEGACY`` maps the
file names of the templates they replace (``navitem``, ``form``, ...) to the
component names, which the legacy override reader uses. A component with no
legacy file name renders markup the admin used to build in Python; it is
``inline``: the final newline of its file is not part of its output.

Contract 1 keeps every name a built-in template read before it, and its kind,
except four html values that sat inside a tag: they became flags
(``Flag``), and the legacy reader turns each back into the markup the old
override expects.
"""

from __future__ import annotations

import dataclasses
import typing
from collections.abc import Mapping
from typing import ClassVar, Final, NewType

CONTRACT: Final = 1
"""The version of the published contexts and markup of the built-in components."""

Html = NewType("Html", str)
"""Html Hinoki already rendered (a ``hinoki.ui.templates.Raw`` string)."""


@dataclasses.dataclass(frozen=True, slots=True)
class Flag:
    """A flag that replaced an html value placed inside a tag: ``legacy`` is the
    old name, and ``markup`` what the old value held when the flag is true."""

    name: str
    legacy: str
    markup: str


@dataclasses.dataclass(frozen=True, slots=True)
class Shape:
    """The names one built-in component reads, by kind, in template order;
    ``data`` holds the records, sequences and flags that are not text, html
    or a removed in-tag value."""

    name: str
    legacy: str
    names: tuple[str, ...]
    text: tuple[str, ...]
    blocks: tuple[str, ...]
    flags: tuple[Flag, ...]
    inline: bool
    data: tuple[str, ...] = ()
    theme_only: tuple[str, ...] = ()


class Context:
    """The base of the context classes: ``legacy`` is the file name of the
    template the component replaces (none for an ``inline`` component),
    ``flags`` the four removed in-tag values, and ``theme_only`` the names
    given for a theme's version that the built-in component does not read."""

    legacy: ClassVar[str] = ""
    flags: ClassVar[tuple[Flag, ...]] = ()
    inline: ClassVar[bool] = False
    theme_only: ClassVar[tuple[str, ...]] = ()


CURRENT = (Flag("is_current", "current", ' aria-current="page"'),)

# -- document components -------------------------------------------------------


@dataclasses.dataclass(frozen=True, kw_only=True)
class Document(Context):
    """The document skeleton surrounding content and optional sections."""

    lang: str
    theme: str
    title: str
    site: str
    admin: bool
    stylesheet: str
    scripts: Html
    sprite: Html
    head: Html
    children: Html
    footer: Html
    body_scripts: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminPage(Context):
    """The admin's html document around the shell."""

    legacy = "page"
    inline = True
    theme: str
    title: str
    site: str
    stylesheet: str
    scripts: Html
    sprite: Html
    shell: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminAuth(Context):
    """The admin's sign-in document."""

    legacy = "auth"
    theme: str
    title: str
    site: str
    stylesheet: str
    scripts: Html
    sprite: Html
    logo: Html
    notice: Html
    action: str
    csrf: str
    fields: Html
    submit: str
    links: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class UiDocument(Context):
    """The html document of a ``ui.Page``."""

    legacy = "document"
    inline = True
    lang: str
    theme: str
    title: str
    site: str
    stylesheet: str
    links: Html
    scripts: Html
    sprite: Html
    header: Html
    content: Html


# -- the admin's frame ---------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class NavLink:
    """One link of the admin's navigation, as data for a theme that draws its
    own: the icon name, whether it is the current page, the row count (when
    the model shows one) and the heading of its group (empty for none)."""

    href: str
    label: str
    icon: str
    current: bool
    count: int | None
    group: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminShell(Context):
    """The admin's frame: sidebar, top bar, main column and drawer. The
    brand, the navigation and the user card are given too, for a shell that
    places them without the sidebar."""

    legacy = "shell"
    theme_only = ("home", "logo", "site", "user", "nav_items", "extra_items")
    edit: str
    layout: str
    list_style: str
    sidebar: Html
    topbar: Html
    header: Html
    notice: Html
    content: Html
    drawer: Html
    home: str
    logo: Html
    site: str
    user: Html
    nav_items: tuple[NavLink, ...]
    extra_items: tuple[NavLink, ...]


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminSidebar(Context):
    """The brand, the navigation and the user card; ``nav`` and ``extra``
    are the rendered links of ``nav_items`` and ``extra_items``."""

    legacy = "sidebar"
    theme_only = ("nav_items", "extra_items")
    home: str
    logo: Html
    site: str
    tagline: str
    nav: Html
    extra: Html
    user: Html
    nav_items: tuple[NavLink, ...]
    extra_items: tuple[NavLink, ...]


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminTopbar(Context):
    """The breadcrumbs, the global search and the top bar's actions."""

    legacy = "topbar"
    crumbs: Html
    search_action: str
    query: str
    actions: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminNavItem(Context):
    """One navigation link."""

    legacy = "navitem"
    flags = CURRENT
    href: str
    is_current: bool
    icon: str
    label: str
    count: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminTab(Context):
    """One tab of a list."""

    legacy = "tab"
    flags = CURRENT
    href: str
    is_current: bool
    label: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminToolbar(Context):
    """The tabs, search and actions above a list."""

    legacy = "toolbar"
    tabs: Html
    search: Html
    actions: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminUserCard(Context):
    """The signed-in user, with the sign-out action."""

    legacy = "usercard"
    avatar: Html
    name: str
    role: str
    action: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class PageHeader(Context):
    """A page's title, subtitle and actions."""

    legacy = "pageheader"
    title: str
    subtitle: str
    actions: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class Notice(Context):
    """A message with a tone."""

    legacy = "notice"
    tone: str
    role: str
    icon: str
    message: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminDrawer(Context):
    """The side panel that edits a row."""

    legacy = "drawer"
    close: str
    title: str
    badge: Html
    actions: Html
    form: Html


@dataclasses.dataclass(frozen=True, slots=True)
class Crumb:
    """One breadcrumb: its label and, unless it is the current page, its link."""

    label: str
    href: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminCrumbs(Context):
    """The breadcrumbs of the top bar: every item but the last is a link."""

    inline = True
    items: tuple[Crumb, ...]


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminThemeToggle(Context):
    """The button that switches the light and dark colour schemes."""

    inline = True


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminUserAvatar(Context):
    """The signed-in user's initials."""

    inline = True
    initials: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminNavGroup(Context):
    """The heading of a group of custom pages in the navigation."""

    inline = True
    label: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminSignOut(Context):
    """The sign-out form of the user card, which posts the csrf value."""

    inline = True
    action: str
    csrf: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminUserActions(Context):
    """The user card's actions: with the admin's own users, change password
    (``password``) and sign out (``logout``); else a sign-out link
    (``logout_url``), if any."""

    inline = True
    password: str
    logout: str
    csrf: str
    logout_url: str


# -- forms ---------------------------------------------------------------------


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminForm(Context):
    """An edit form that posts the csrf value."""

    legacy = "form"
    flags = (Flag("multipart", "enctype", ' enctype="multipart/form-data"'),)
    action: str
    multipart: bool
    csrf: str
    summary: Html
    fields: Html
    meta: Html
    delete: Html
    cancel: str
    submit: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminField(Context):
    """A label, its control and its help."""

    legacy = "field"
    name: str
    label: str
    control: Html
    help: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminFieldset(Context):
    """A group of fields that folds."""

    legacy = "fieldset"
    flags = (Flag("is_open", "open", " open"),)
    is_open: bool
    title: str
    fields: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminConfirm(Context):
    """A confirmation form that posts the csrf value."""

    legacy = "confirm"
    action: str
    csrf: str
    hidden: Html
    message: str
    button_class: str
    button_label: str
    cancel: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminSearch(Context):
    """A list's search form (a get form, with no csrf value)."""

    legacy = "search"
    action: str
    hidden: Html
    query: str
    placeholder: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminTable(Context):
    """A list's table inside the bulk-action form."""

    legacy = "table"
    bulk_action: str
    csrf: str
    bulkbar: Html
    caption: str
    head: Html
    rows: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminPagination(Context):
    """The page links under a list."""

    legacy = "pagination"
    summary: str
    pages: Html


# -- shared by admin and ui pages ----------------------------------------------


@dataclasses.dataclass(frozen=True, kw_only=True)
class Panel(Context):
    """A titled section with tools."""

    legacy = "card"
    ident: str
    title: str
    tools: Html
    body: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class Cards(Context):
    """A list of cards."""

    legacy = "cards"
    items: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class DataTable(Context):
    """A read-only table."""

    legacy = "datatable"
    caption: str
    head: Html
    rows: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class Empty(Context):
    """The message of an empty list or table."""

    legacy = "empty"
    message: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class Stats(Context):
    """A row of stat cards."""

    legacy = "stats"
    cards: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class StatCard(Context):
    """One figure with a label and a sparkline."""

    legacy = "statcard"
    tone: str
    icon: str
    label: str
    value: str
    spark: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class Badge(Context):
    """A short label with a tone and an icon."""

    legacy = "badge"
    tone: str
    icon: str
    label: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class Avatar(Context):
    """Initials next to a name."""

    legacy = "avatar"
    initials: str
    name: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class Activity(Context):
    """A list of events."""

    legacy = "activity"
    items: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class Event(Context):
    """One event of an activity list."""

    legacy = "event"
    tone: str
    icon: str
    text: str
    when: str


# -- tables, details, links and stats --------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class Detail:
    """One label and its value, html Hinoki already rendered."""

    label: str
    value: Html


@dataclasses.dataclass(frozen=True, slots=True)
class Heading:
    """A column heading of an admin list: a link that sorts by it (``href``),
    and its sort direction when the list is sorted by it."""

    label: str
    href: str
    sort: str


@dataclasses.dataclass(frozen=True, slots=True)
class Row:
    """A row of an admin list: its key and title for the select box, the link
    of its first cell (when it may be edited), and its cells."""

    open: bool
    key: str
    title: str
    href: str
    cells: tuple[Html, ...]


@dataclasses.dataclass(frozen=True, kw_only=True)
class TableHead(Context):
    """The column headings of a read-only table; an empty name is the actions
    column."""

    inline = True
    columns: tuple[str, ...]


@dataclasses.dataclass(frozen=True, kw_only=True)
class TableRows(Context):
    """The rows of a read-only table, each a tuple of html cells."""

    inline = True
    rows: tuple[tuple[Html, ...], ...]


@dataclasses.dataclass(frozen=True, kw_only=True)
class Details(Context):
    """Labels and values, as a description list."""

    inline = True
    fields: tuple[Detail, ...]


@dataclasses.dataclass(frozen=True, kw_only=True)
class RowLink(Context):
    """A link in a cell; ``external`` adds ``rel="noopener noreferrer"``."""

    inline = True
    href: str
    label: str
    external: bool


@dataclasses.dataclass(frozen=True, kw_only=True)
class PageLink(Context):
    """A link as a block of its own."""

    inline = True
    link: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class PageText(Context):
    """A paragraph of text."""

    inline = True
    text: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class StatLink(Context):
    """A stat card that links somewhere."""

    inline = True
    href: str
    external: bool
    card: Html


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminTableHead(Context):
    """The headings of an admin list, after the select-all box."""

    inline = True
    select_all: bool
    columns: tuple[Heading, ...]


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminTableRows(Context):
    """The rows of an admin list, one per line, or the ``nothing`` message in
    a cell ``span`` columns wide."""

    inline = True
    rows: tuple[Row, ...]
    select: bool
    span: int
    nothing: Html


@dataclasses.dataclass(frozen=True, slots=True)
class BulkAction:
    """A bulk action of an admin list: the value it posts and its label."""

    name: str
    label: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class AdminBulkBar(Context):
    """The bar of an admin list's bulk actions, shown while rows are
    selected: delete, then each bulk action."""

    inline = True
    delete: bool
    actions: tuple[BulkAction, ...]


CONTEXTS: Final[tuple[type[Context], ...]] = (
    Document,
    AdminPage,
    AdminAuth,
    UiDocument,
    AdminShell,
    AdminSidebar,
    AdminTopbar,
    AdminNavItem,
    AdminTab,
    AdminToolbar,
    AdminUserCard,
    PageHeader,
    Notice,
    AdminDrawer,
    AdminCrumbs,
    AdminThemeToggle,
    AdminUserAvatar,
    AdminNavGroup,
    AdminSignOut,
    AdminUserActions,
    AdminForm,
    AdminField,
    AdminFieldset,
    AdminConfirm,
    AdminSearch,
    AdminTable,
    AdminPagination,
    Panel,
    Cards,
    DataTable,
    Empty,
    Stats,
    StatCard,
    Badge,
    Avatar,
    Activity,
    Event,
    TableHead,
    TableRows,
    Details,
    RowLink,
    PageLink,
    PageText,
    StatLink,
    AdminTableHead,
    AdminTableRows,
    AdminBulkBar,
)
"""Every context class of contract 1."""


def shape(context: type[Context]) -> Shape:
    """The names a context class declares, by kind."""
    hints = typing.get_type_hints(context)
    names = tuple(field.name for field in dataclasses.fields(context))  # type: ignore[arg-type]
    text = tuple(name for name in names if hints[name] is str)
    blocks = tuple(name for name in names if hints[name] is Html)
    flags = {flag.name for flag in context.flags}
    return Shape(
        name=context.__name__,
        legacy=context.legacy,
        names=names,
        text=text,
        blocks=blocks,
        flags=context.flags,
        inline=context.inline,
        data=tuple(n for n in names if n not in {*text, *blocks, *flags}),
        theme_only=context.theme_only,
    )


SHAPES: Final[Mapping[str, Shape]] = {
    context.__name__: shape(context) for context in CONTEXTS
}
"""The shape of every built-in component, by component name."""

LEGACY: Final[Mapping[str, str]] = {
    each.legacy: name for name, each in SHAPES.items() if each.legacy
}
"""The component name of every legacy template file name."""


def legacy_placeholders(name: str) -> set[tuple[str, bool]]:
    """The ``(name, is_raw)`` placeholders the legacy template ``name`` had: a
    text value is plain, an html value and a removed in-tag value are raw."""
    each = SHAPES[LEGACY[name]]
    found = {(text, False) for text in each.text if text not in each.theme_only}
    found |= {(block, True) for block in each.blocks if block not in each.theme_only}
    if name == "page":
        found.remove(("scripts", True))
        found.add(("script", False))
    elif name == "auth":
        found.remove(("scripts", True))
    elif name == "document":
        found.remove(("site", False))  # its title already ends with the site
    return found | {(flag.legacy, True) for flag in each.flags}


__all__ = [
    "CONTEXTS",
    "CONTRACT",
    "LEGACY",
    "BulkAction",
    "Crumb",
    "Detail",
    "Heading",
    "Row",
    "SHAPES",
    "Context",
    "Flag",
    "Html",
    "Shape",
    "legacy_placeholders",
] + [context.__name__ for context in CONTEXTS]
