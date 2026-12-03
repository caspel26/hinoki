# Customize the admin

A `ModelAdmin` states only what the model does not already say. Class attributes shape the list and the form; methods change behaviour; templates and themes change the look.

```python
# blog/apps/blog/adminsite.py
from typing import Any

from hinoki import Caller
from hinoki.admin import Admin, ModelAdmin, Tone, action

from .models import Post

site = Admin(site="Blog Studio", per_page=8)


@site.admin(Post)
class PostAdmin(ModelAdmin[Post]):
    columns = ("title", "published", "author_id", "created_at")
    search = ("title", "slug")
    readonly = ("created_at",)
    badges = {"published": {True: ("Published", Tone.OK), False: ("Draft", Tone.WARN)}}
    tabs = ("published",)  # one tab per badge: Published | Draft
    fieldsets = {"Organization": ("author_id", "published")}

    @action(confirm="Publish the selected posts?")
    async def publish(self, posts: tuple[Post, ...], principal: Caller[Any]) -> None:
        await Post.filter(id__in=[p.id for p in posts]).aupdate({"published": True})
```

## Register a model

`@site.admin(Post)` registers a `ModelAdmin` class for a model. `site.register(...)` takes a model class, which gets the default admin, or a `ModelAdmin` class that names its model with `model=`. The slug in the URL is the table name with dashes (`blog-posts`), or the class attribute `slug = "posts"`.

## Shape the list and the form

| Attribute | Effect | Default |
| --- | --- | --- |
| `columns` | Columns of the list | The model's fields |
| `search` | Columns the search box looks in | The first three text columns the list shows |
| `readonly`, `exclude` | Shown but not editable; never shown | `()` |
| `badges` | Value → `Badge(label, tone, icon)` or `(label, tone[, icon])` | Plain text |
| `tabs` | One tab per badge of the named column | None |
| `fieldsets` | `Fieldset`s, or a dict of title → field names | One group |
| `per_page`, `show_count` | Page size; row count in the sidebar | The site's `Admin(per_page=20, show_count=False)` |
| `bulk_delete` | Offer bulk delete where `can(principal, "delete")` allows | `True` |
| `allow_hard_delete` | Offer physical deletion in the Deleted view | `False` |

`Tone` (`NEUTRAL`, `ACCENT`, `OK`, `WARN`, `DANGER`, `INFO`) is the color role of badges, stats and events. Without configuration the label and plural come from the model, the order from `@db.ordered_by` and the "last modified" line from its `@db.timestamps()` column.

Search matches a row when any `search` column contains the typed text, compared case-insensitively as text (a number or date matches its printed form). Naming an `exclude`d column in `search` is refused at registration, because which rows match would reveal its value.

Form inputs follow the column type: text, number, checkbox, UUID, datetime, `date`, `time` (without a UTC offset), `Decimal` (finite values only) and `Enum` (a select of member names). Another type is shown read-only. A time or decimal that is retyped but means the stored value (`09:30` for `09:30:00`, `12.5` for `12.50`) is not saved again.

Datetime fields use the app's `settings.timezone` (UTC without built-in settings): stored instants are shown there and edited `datetime-local` values are read there, then saved as UTC-aware datetimes. A time that does not exist or occurs twice during a daylight-saving change is refused for correction.

### Soft-deleted models

For a model using `@db.soft_delete()` or `SoftDeleteModel`, the admin's Active
list and default `queryset(principal)` contain live rows. When `tabs` is unset,
the list shows Active and Deleted views; `?deleted=1` selects the latter. With custom `tabs` the Deleted view is a last tab after them. The
default `deleted_queryset(principal)` is `self.model.only_deleted()`. Override
it to add tenant or ownership filters; the admin always narrows it to rows with
a delete timestamp, and uses that same scope for restore and hard-delete.

The `deleted_at` and every tracked `changed_at` column are automatically
readonly unless excluded. Deleting a row uses soft deletion. Deleted rows
cannot be edited or deleted through the regular row form before restoration.
The Deleted view offers restore to users allowed to `change` each row. Physical
purging is hidden and refused unless the model admin opts in with
`allow_hard_delete = True`; each selected row must also pass `can(principal,
"delete", row)`.

## Override behaviour

Each method below is called by the framework; override what you need and call `super()` for the rest.

```python
# blog/apps/blog/adminsite.py
from typing import Any

from hinoki import Caller
from hinoki.admin import Avatar, ModelAdmin, Refusal
from hinoki.orm import QuerySet

from .models import Post


@site.admin(Post)  # the site created above
class PostAdmin(ModelAdmin[Post]):
    def queryset(
        self, principal: Caller[Any]
    ) -> QuerySet[Post]:  # rows this caller sees, in every statement
        return Post.filter(author_id=principal.user.id).select_related("author")

    def can(
        self, principal: Caller[Any], action: str, row: Post | None = None
    ) -> bool:  # narrows a grant, never widens it
        if action == "delete" and row is not None and row.published:
            return False
        return super().can(principal, action, row)

    def display(
        self, row: Post, column: str
    ) -> Any:  # a list cell: text, a Badge or an Avatar
        if column == "author_id":
            return Avatar(row.author.name)
        return super().display(row, column)

    async def check(
        self, values: dict[str, Any], principal: Caller[Any], row: Post | None
    ) -> dict[str, str]:  # {field: message} refuses
        if values.get("published") and not (values.get("title") or (row and row.title)):
            return {"title": "A published post needs a title."}
        return {}

    async def remove(self, row: Post, principal: Caller[Any]) -> None:
        if row.published:
            raise Refusal("Unpublish the post first.")  # shown on the page
        await super().remove(row, principal)
```

* `queryset(principal)` decides which rows a caller sees; counts and pages come from it. `can(principal, "view", row)` then trims the fetched page, so a page may hold fewer rows than `per_page`.
* The default save applies that queryset to the database update, including on models with save hooks. For example, a queryset filtered by `owner_id=principal.id` confines updates to rows still owned by that caller when the write runs.
* `save(values, principal, row=None)` and `remove(row, principal)` are the only places that write; run a domain operation there instead of a raw write. `Refusal` raised in either rolls the write back and shows its message.
* `stats(principal)` returns the dashboard `Stat`s for the model.
* Mass assignment, excluded columns and out-of-scope rows are refused by the framework.

## Add fields that are not columns

`extra_fields` (or an `extras()` method, when the choices depend on what is registered) adds form fields that are not columns:

* `Extra("password", "Password", "password")`: a masked input, never filled in again.
* `Extra("tags", "Tags", "choices", choices=(("a", "A"), ("b", "B")))`: checkboxes; the value is a `frozenset` of the checked ones.

They reach `check` and `save` next to the columns, so `save` takes them out before writing the row; `extra_initial(row)` returns what the edit form shows. The Users section is built this way (`hinoki.admin.users.useradmin`).

### Many-to-many fields

A model's [`many_to_many`](https://hinoki.caspel.dev/dev/relations.md#many-to-many) field appears in its add and edit forms as a multi-select named after its ids field (`<field>_ids`, or its `ids_name`) when the target model is registered with the same admin and the signed-in user may view it. The options are what that target's admin lists for the user (its `queryset`), at most 200, with the linked rows first. Saving replaces only the links to rows the user can see; links to rows outside that scope are kept. A key that is unknown, hidden from the user or longer than 200 characters is refused with one message (`Some choices are not available.`) and nothing is saved, so a hidden row cannot be told from a missing one. More than the field's `max_items` selections is refused the same way.

When the options are truncated the form says so; narrow them with `?link_q_<ids_name>=text` on the form URL (the text is cut at 100 characters and matched against the target admin's `search` columns, or its primary key). A target that is not registered or not viewable leaves the field read-only: the form shows no count and ignores any posted value. A name in `readonly` shows the links without changing them. The row and its links are written in the request's transaction, so a refused link rolls the row back too.

## Add a bulk action

Mark an async method with `@action`. The list shows the button once rows are selected:

```python
# blog/apps/blog/adminsite.py
from typing import Any

from hinoki import Caller
from hinoki.admin import ModelAdmin, action

from .models import Post


@site.admin(Post)
class PostAdmin(ModelAdmin[Post]):
    @action(confirm="Publish the selected posts?")
    async def publish(self, posts: tuple[Post, ...], principal: Caller[Any]) -> None:
        ids = [post.id for post in posts]
        await Post.filter(id__in=ids).aupdate({"published": True})
```

* The action name is the method name with `_` written as `-`; the label defaults to "Publish selected". `view`, `add`, `change` and `delete` are reserved.
* The name is also the permission checked by `can(principal, name, row)`. Every selected row is checked against the queryset and `can` before confirmation and again before execution; one denied row refuses the whole action.
* The action runs in the admin's write transaction with the selected rows locked, on at most 200 distinct rows (more answer `400`). A failure rolls everything back; success redirects to the list with a notice.
* Handlers still apply their own domain conditions to writes that involve related records or external state.

## Add a page

`@site.page` adds a page of your own inside the admin: a support lookup, a report, a one-field action. It inherits the sign-in, the permission check, the CSRF check, the security headers, the layout, the theme and the sidebar, so it looks and behaves like the model pages.

```python
from typing import Annotated

from hinoki import Field, Schema
from hinoki.admin import Badge, Form, Page, PageRequest, Section, Table

from .models import Post


class Finder(Schema):
    word: Annotated[str, Field(min_length=2, max_length=40)]


@site.page(
    "/post-finder",
    title="Post finder",
    nav_group="Content",
    icon="search",
    form=Finder,
)
async def post_finder(page: PageRequest[Finder]) -> Page:
    found: list[Post] = []
    if page.data is not None:
        found = await Post.filter(title__contains=page.data.word).limit(10)
    rows = [
        [post.title, Badge("Published" if post.published else "Draft")]
        for post in found
    ]
    return Page(
        Form(submit="Search"),
        Section("Matches", Table(("Title", "State"), rows, empty="No post matches.")),
        subtitle="Find posts by a word in the title.",
    )
```

The page is served at `<admin>/post-finder`, listed in the sidebar under **Content** after the models, and its form is validated by the `Schema` before the handler runs. Declare pages before the admin is included.

`site.page(path, *, title, nav_group=None, icon="file-text", permission=None, form=None, notices=None, atomic=True)` decorates an `async` function and returns it unchanged:

* `path` is one segment such as `"/post-finder"`. It cannot be a reserved word (`static`, `search`, `login`, `logout`, `password`) or the slug of a model or another page.
* `nav_group` is a sidebar heading; pages without one come first, then each group in the order of its first page. `icon` is a built-in icon name; an unknown name falls back to `file-text`.
* `form` is a `Schema` class. It enables `POST` on the same path; without it the page is GET-only and a `POST` is answered `405`.
* `notices` maps a code (`[a-z0-9-]+`) to the text shown after `Redirect(notice=code)`.
* `atomic=True` runs the `POST` handler, and the building of its answer, in a transaction savepoint. Pass `atomic=False` for a page that writes no database rows: nothing is rolled back for it.
* A field of the form cannot be named `csrf`, which the form posts itself: it is a `RegistrationError` when the page is declared (give the field an alias).

### What a handler receives and returns

The handler takes a `PageRequest` and returns a `Page` or a `Redirect`. It never returns HTML: every string in a block is escaped, a `Raw` string included.

| `PageRequest` | Meaning |
| --- | --- |
| `request`, `principal` | The admin request and the signed-in `Caller`, as in other admin views. |
| `data` | The validated form on a `POST` that passed validation; `None` on a `GET` and when the page is shown again after errors. Write only under `if page.data is not None`. |
| `errors` | Field name to message when the page is shown again; `""` is a message for the whole form. |
| `path`, `url(**query)` | This page's URL, with an optional query string. |

| Block | Shows |
| --- | --- |
| `Page(*blocks, subtitle="")` | The page header, then the blocks in order. |
| `Section(title, *blocks)` | A titled card. Sections do not nest (`TypeError`). |
| `Text(text)`, `Notice(text, kind="info")` | A paragraph; a message box (`"info"`, `"ok"` or `"error"`). |
| `Table(columns, rows, empty=..., caption="")` | A plain table. A cell is text, a number, a date, `None`, a `Badge`, `Avatar` or `Link` (an address that is not a same-site path or `http(s)` is shown as text). A row of another length is a `ValueError`. |
| `Stats(*stats)` | Stat cards from `Stat`. |
| `Form(submit="Save", initial=None)` | The `form=` schema as a form; `initial` maps field names to the values a `GET` shows. At most one per page. |

`Redirect(notice=None, query=None)` answers `303` back to the same page, with `?done=page:<slug>:<code>`; the notice text is looked up in `notices`, so a URL can never carry text of its own.

### The form

Fields come from the `Schema`: `str` is a text input (a textarea above 200 characters or with no `max_length`), `Secret` a password input that is never filled in again, `int` and `float` a number, `Decimal`, `bool` a checkbox, `date`, `UUID`, and an `Enum` a select. Any other type (`datetime`, `list`, a nested `Schema`, ...) is a `RegistrationError` when the page is declared. Only the declared fields are read from the post; the `csrf` field and extra keys never reach the schema.

| Request | Answer |
| --- | --- |
| `GET` | `200`, or `303` if the handler returns a `Redirect`. |
| `POST` with a missing or invalid CSRF token | `403` "The form expired or is invalid. Reload and try again."; the handler is not called. |
| `POST` that fails validation | `422`; the handler is called with `data=None` and `errors` to show the page again, with the submitted values (never a `Secret`). |
| `POST` that passes | The handler runs with `data`; its `Page` is `200`, its `Redirect` `303`. |
| The handler raises `FormError({"field": "message"})` | Its writes are rolled back (unless `atomic=False`); `422` with the messages on the form. A name that is not a field goes to the form-level message. |
| The handler raises `Refusal("message")`, or a database write it made is refused (a unique, foreign-key, not-null or check violation) | Its writes are rolled back (unless `atomic=False`); `409` with the message on the form, worded as in the model forms. |

`FormError` and `Refusal` belong to a submission. Raised on a `GET`, or when the page is shown again, they are a bug in the handler: a logged `RuntimeError` and a `500`. Return a `Notice(..., kind="error")` to show a message on a `GET`. A handler that returns anything but a `Page` or `Redirect`, a `Form` on a page with no `form=`, or two forms is a logged `TypeError` and a `500`; so is a `Redirect` to a notice the page did not declare. On a `POST` these are found before the savepoint ends, so the handler's writes are rolled back too.

### Who may open a page

* With the admin's own users, a page needs the grant `<slug>:view`. The Users editor lists it as "`<title>`: open" after the model permissions. `permission="posts:change"` reuses another grant instead: an action on a registered model, or the `view` of a page that has its own grant. Anything else is a `RegistrationError` when the admin is built. A superuser opens every page.
* With `Admin(access=...)` there are no grants: any caller the policy admits opens a page, unless `permission="support"` names a permission the `Caller` must hold (or `"*"`).
* A caller who may not open a page gets the same `404` "No such model." as for an unknown address on `GET`, and on `POST` of a page with a form (the CSRF check never runs); the page is left out of the sidebar, and a `?done=page:...` notice is not shown. One difference remains: a `POST` to an unknown address, or to a page without a form, is answered `405`, so a `POST` can tell a page that has a form from one that does not. Signing in is unchanged.

A download is not a page, because a page answers HTML only. Declare an ordinary route behind the admin's access policy:

```python
@http.get("/admin-exports/orders.csv", access=site.access)
async def export_orders() -> http.Response: ...
```

## Replace the HTML or the stylesheet

`Admin(templates="admin_ui")` reads `admin_ui/components/NAME.html` before the built-in component of the same name (`shell`, `sidebar`, `table`, `form`, `field`, `auth` for the sign-in page, ...) and appends `admin_ui/admin.css` after the theme. Copy the built-in component from the package as a starting point; keep its `{{ value }}` (escaped) and `{{{ raw }}}` placeholders.

```css
/* admin_ui/admin.css */
.hn-auth-card { border-radius: 0; }
.hn-nav-item[aria-current="page"] { font-weight: 800; }
```

## Choose or build a theme

Four built-in styles, each with light and dark modes; the system preference picks the initial mode and the toggle overrides it. Pick one with `Admin(theme="bento")`.

| Style | Navigation | List | Edit | Look |
| --- | --- | --- | --- | --- |
| **Studio** (default) | Sidebar | Cards with a table | Drawer beside the list | Soft violet, rounded |
| **Console** | Top bar | Dense monospaced grid | Drawer | Neon cyan and teal, square |
| **Paper** | Quiet text index, centred column | Document rows | Own page | Serif type, terracotta |
| **Bento** | Icon rail (bottom tab bar on phones) | Grid of cards | Own page | Ink outlines, offset shadows, yellow accent |

=== "Studio"

    ![Studio, light](https://hinoki.caspel.dev/dev/screenshots/admin-studio-list-light.png)
    ![Studio, dark](https://hinoki.caspel.dev/dev/screenshots/admin-studio-list-dark.png)

=== "Console"

    ![Console, light](https://hinoki.caspel.dev/dev/screenshots/admin-console-list-light.png)
    ![Console, dark](https://hinoki.caspel.dev/dev/screenshots/admin-console-list-dark.png)

=== "Paper"

    ![Paper, light](https://hinoki.caspel.dev/dev/screenshots/admin-paper-list-light.png)
    ![Paper, dark](https://hinoki.caspel.dev/dev/screenshots/admin-paper-list-dark.png)

=== "Bento"

    ![Bento, light](https://hinoki.caspel.dev/dev/screenshots/admin-bento-list-light.png)
    ![Bento, dark](https://hinoki.caspel.dev/dev/screenshots/admin-bento-list-dark.png)
    ![Bento edit form in dark mode](https://hinoki.caspel.dev/dev/screenshots/admin-bento-edit-dark.png)
    ![Bento on a phone: the rail becomes a bottom tab bar](https://hinoki.caspel.dev/dev/screenshots/admin-bento-phone-light.png)

A `Theme` is a set of `--hn-*` design tokens for both schemes, plus `edit` (`"drawer"`, `"page"`), `layout` (`"sidebar"`, `"topbar"`, `"index"`, `"rail"`) and `list_style` (`"table"`, `"rows"`, `"cards"`). Start from a built-in one:

```python
# blog/apps/blog/adminsite.py
import dataclasses

from hinoki.admin import THEMES, Admin

studio = THEMES["studio"]
forest = dataclasses.replace(
    studio,
    name="forest",
    label="Forest",
    light={**studio.light, "accent": "#1f6f50", "accent-hover": "#17543c"},
    dark={**studio.dark, "accent": "#5cc79b", "accent-hover": "#7ad6b0"},
    layout="topbar",
    extra_css=".hn-brand-text strong { letter-spacing: .04em; }",
)
site = Admin(theme=forest)
```

`extra_css` is appended after the tokens; `default_mode="dark"` starts dark until the user switches. The text and surface colour pairs of the built-in themes are tested against WCAG AA contrast. Bento was checked in Chromium and Firefox at 1440, 390, 360 and 320 px; WebKit was not run.

## Errors and edge cases

All of these fail when the `Admin` is created or the model registered, not on a request:

| Mistake | Error |
| --- | --- |
| A `ModelAdmin` naming a different model than the one registered | `RegistrationError` |
| `search` naming an `exclude`d column | `RegistrationError` |
| A bulk action named `view`, `add`, `change` or `delete` | `RegistrationError` |
| A page with a path that is not one slug, a reserved or duplicate slug (also of a model), a sync handler, a `form` that is not a `Schema` or has an unsupported field type, a bad `notices` code, a `permission` no grant can hold, or one declared after the admin is included | `RegistrationError` |
| A template file that is not a component, an unknown placeholder, `{{ }}` changed to `{{{ }}}`, or a `form`, `table`, `confirm` or `auth` override without `{{ csrf }}` | `TemplateError` |
| A theme with a missing token, unknown layout or bad name | `ValueError` from the `Theme`, before any page is served |

## See also

* [Add an admin](https://hinoki.caspel.dev/dev/admin.md)
* [Define models](https://hinoki.caspel.dev/dev/models.md)
* [Admin API reference](https://hinoki.caspel.dev/dev/reference/admin.md)
