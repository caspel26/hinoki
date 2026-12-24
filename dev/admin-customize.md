# Customize the admin

A `ModelAdmin` states only what the model does not already say. Class attributes shape the list and the form; methods change behaviour; templates and themes change the look.

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
# blog/apps/blog/adminsite.py
from typing import Any

from hinoki import Caller, admin

from .models import Post

site = admin.Admin(site="Blog Studio", per_page=8)


@site.admin(Post)
class PostAdmin(admin.ModelAdmin[Post]):
    slug = "posts"
    columns = ("title", "published", "author_id", "created_at")
    search = ("title", "slug")
    readonly = ("created_at",)
    badges = {
        "published": {
            True: ("Published", admin.Tone.OK),
            False: ("Draft", admin.Tone.WARN),
        }
    }
    tabs = ("published",)  # one tab per badge: Published | Draft
    fieldsets = {"Organization": ("author_id", "published")}

    @admin.action(confirm="Publish the selected posts?")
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
| `filters` | Column names or `Filter(field, ops=(), label="")`, also `relation__column`; the list gets a filter form ([details](https://hinoki.caspel.dev/dev/admin-customize.md#filter-the-list-by-column)) | None |
| `fieldsets` | `Fieldset`s, or a dict of title → field names | One group |
| `per_page`, `show_count` | Page size (1–500 rows); row count in the sidebar | The site's `Admin(per_page=20, show_count=False)` |
| `bulk_delete` | Offer bulk delete where `can(principal, "delete")` allows | `True` |
| `allow_hard_delete` | Offer physical deletion in the Deleted view | `False` |
| `export` | Add an `Export CSV` toolbar link (`GET /{model}/export.csv`, guarded by `view`, streaming `active_scope` in key-paged chunks with secret/excluded columns omitted and cells passed through `display_for` and `spreadsheet_text`) | `False` |

Use an integer from 1 through 500 for `Admin(per_page=...)` and
`ModelAdmin.per_page`. For example, `admin.Admin(per_page=50)` sets the
default for every registered model. Set `per_page = 100` on a model's
`ModelAdmin` to change that model's page size. Invalid site values raise
`ValueError` when the site is created, and invalid model values raise
`RegistrationError` when the model admin is registered.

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

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
# blog/apps/blog/adminsite.py
from typing import Any

from hinoki import Caller, admin
from hinoki.orm import QuerySet

from .models import Post


@site.admin(Post)  # the site created above
class PostAdmin(admin.ModelAdmin[Post]):
    slug = "posts"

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
            return admin.Avatar(row.author.name)
        return super().display(row, column)

    async def check(
        self, values: dict[str, Any], principal: Caller[Any], row: Post | None
    ) -> dict[str, str]:  # {field: message} refuses
        if values.get("published") and not (values.get("title") or (row and row.title)):
            return {"title": "A published post needs a title."}
        return {}

    async def remove(self, row: Post, principal: Caller[Any]) -> None:
        if row.published:
            raise admin.Refusal("Unpublish the post first.")  # shown on the page
        await super().remove(row, principal)
```

* `scope = RowScope.by(...)` (or `by_claim` / `by_caller`) applies a declarative `RowScope` automatically in `queryset(principal)` and enforces it in `can(principal, action, row)` (including item actions). `queryset(principal)` decides which rows a caller sees; counts and pages come from it. `can(principal, "view", row)` then trims the fetched page, so a page may hold fewer rows than `per_page`.
* The default save applies that queryset to the database update, including on models with save hooks. For example, a queryset filtered by `owner_id=principal.id` confines updates to rows still owned by that caller when the write runs.
* `save(values, principal, row=None)` and `remove(row, principal)` are the only places that write; run a domain operation there instead of a raw write. `Refusal` raised in either rolls the write back and shows its message.
* `stats(principal)` and `dashboard_stats(principal, request)` return the dashboard `Stat`s for the model (`dashboard_stats` defaults to `await self.stats(principal)` so existing `stats(principal)` overrides continue to work).
* `display_for(principal, row, column)` is `display` for one caller; override it to show a value only to those who may see it (below). A row's title, in checkboxes, search results, delete confirmations and relation lists, is its first listed column that holds text, as shown to the caller; override `title_of(row)` to build it yourself, or `title_for(principal, row)` when it depends on the caller.
* Mass assignment, excluded columns and out-of-scope rows are refused by the framework.

To mask a value by permission:

<!-- doctest: skip reason="fragment: admin is defined outside this block" -->
```python
# blog/admin.py (continued)
from hinoki.admin.users import AdminUser


class StaffAdmin(admin.ModelAdmin[AdminUser]):
    columns = ("username",)

    def display_for(self, principal: Caller[Any], row: AdminUser, column: str) -> Any:
        if column == "username" and not principal.user.is_superuser:
            return row.username[:1] + "***"
        return super().display_for(principal, row, column)
```

`display_for` changes what is shown, not what a search, a sort or a filter reads: with only the override, a caller can still find and order rows by the stored value. List each such column in `masked`:

```python
masked = ("email",)
```

A `masked` column is left out of the default search and has no sort link. Naming it in `search`, `sort_fields` or `filters`, in this admin or through a relation from another one, stops startup with a `RegistrationError`. `ordering` and `tabs` are fixed by your code, so they may still use it.

`display_for` covers list cells, badges and titles. The edit form still holds the stored value, so also refuse `change` in `can`, or `exclude` the column, for a value the caller must never read.

## Show and search a related column

Name `relation__column` in `columns` or `search` to read through a foreign key:

<!-- doctest: skip reason="fragment: admin is defined outside this block" -->
```python
class ResellerAdmin(admin.ModelAdmin[Reseller]):
    columns = ("name",)


class OrganizationAdmin(admin.ModelAdmin[Organization]):
    columns = ("name", "reseller__name")
    search = ("name", "reseller__name")
```

The related row is read through the admin registered for its model, so that admin must be registered. Its `queryset`, `can(principal, "view", row)`, `exclude` and `display_for` apply: a row the caller may not see leaves the cell empty and never matches a search. A search matches only when the text is in both the stored value and the value `display_for` shows, so a masked value cannot be searched for.

* One forward relation per name: `reseller__name`, not reverse or many-to-many relations and not `reseller__owner__name`. `search` takes text columns only.
* A relation column is sortable only through `sort_fields`, which maps it to an own column (`sort_fields = {"reseller__name": "reseller_id"}`) or to a column of the related row (`{"reseller__name": "reseller__name"}`, a LEFT JOIN: rows with no related row sort as empty instead of dropping out). `ordering` takes the same `relation__column` names. The sort uses the stored value, not what `display_for` shows, so do not sort by a column whose values the caller may not see (list it in `masked` on its admin). A `Tab` filter may also cross a forward relation (`Tab("Ada", {"reseller__name__contains": "Ada"})`).
* `autocomplete_fields = ("reseller_id",)` keeps a foreign key as a `<select>` when more than 200 target rows are visible, showing the chosen row plus up to 200 matches narrowed with `?q_<field>=text` (the target model must be registered and declare `search`; an unviewable target stays read-only).
* Autocomplete and link searches remove NUL characters just like list search. For example, `?q_reseller_id=A%00da` searches for `Ada`.
* A relation whose key column is in `exclude` is refused.
* A search looks at the first 1000 related rows that match, per relation column, before `can` and `display_for` are applied. Past that, results can be missing.

## Filter the list by column

`filters` takes column names or `Filter(field, ops=(), label="")`; the guide is [Filter a list](https://hinoki.caspel.dev/dev/admin.md#filter-a-list). A request names a filter as `f.<field>.<operator>=<value>`.

| Column type | Operators it can offer | Offered when `ops` is unset |
| --- | --- | --- |
| Text | `eq`, `ne`, `contains` (case-insensitive), `in`, `isnull` | `eq`, `contains` |
| Integer, float, `Decimal`, `date`, `time`, datetime | `eq`, `ne`, `gt`, `gte`, `lt`, `lte`, `in`, `isnull` | `eq`, `gte`, `lte` |
| Boolean | `eq` (`true`/`false`, `1`/`0`, `yes`/`no`, `on`/`off`), `isnull` | `eq` |
| UUID, `Enum` (member names) | `eq`, `ne`, `in`, `isnull` | `eq` |

The admin omits sort links for `JsonValue` columns and, on SQLite, for `Decimal` columns. It ignores a requested sort on these columns. SQLite stores decimals as text, so a filter such as `?f.price.eq=1.50` compares the stored spelling. Range operators such as `gte` are hidden and return `400` if requested directly.

`in` takes comma-separated values and `isnull` takes `true` or `false`; `isnull` needs a nullable column. JSON, bytes and other types cannot be filtered. Datetimes without an offset are read as UTC.

* `relation__column` is one forward relation deep, as in [related columns](https://hinoki.caspel.dev/dev/admin-customize.md#show-and-search-a-related-column). The related rows are found through the registered admin of that model (its `queryset`, `can` and `exclude`): a related row the caller cannot view never matches. The filter then keeps the listed rows whose key is among up to 1000 matches; more than that is a `400` asking to narrow the filter. When that admin overrides `can`, only its first 5000 rows in stable order are read.
* Filters are added to the caller's scope, with search and tabs; they never widen it. Totals, page numbers and counts follow the same rule: with `can` overridden they count the viewable rows among the first 5000 of the scope.
* Declaring an `exclude`d or secret column, an unknown column, an operator the type does not support or a relation whose model has no registered admin showing the column is a `RegistrationError`.
* A request with an undeclared field or operator, a value that does not parse, more than 8 values, a value over 200 characters, more than 20 `in` values or a repeated `field.operator` is a `400`; a relation filter on a model the caller may not view is a `403`.
* `Export CSV` does not take the list's filters.

## Save empty text, edit JSON, add buttons to a row

<!-- doctest: skip reason="fragment: admin is defined outside this block" -->
```python
# blog/admin.py (continued)
class ArticleAdmin(admin.ModelAdmin[Article]):
    blank = ("summary",)  # a `str` column that may be saved as ""
    json_fields = ("settings",)  # a `dict`, `list` or `JsonValue` column

    def buttons(self, principal: Caller[Any], row: Article) -> list[admin.ActionButton]:
        if not principal.user.is_superuser:
            return []
        url = f"{self.site.base}/articles/{row.id}/archive"
        return [admin.ActionButton("Archive", url, admin.Tone.DANGER)]
```

* A required text column refuses an empty input unless `blank` names it. `blank` takes `str` columns that are not `| None`; those already save empty input as `NULL`.
* A column in `json_fields` is edited in a text area as indented JSON, up to 100,000 characters. Text that is not JSON, or is not an object for a `dict` column or an array for a `list` column, is refused. Only that outer shape is checked: check what is inside in `check()`. Without `json_fields` such a column is read-only.
* `buttons(principal, row)` puts `POST` buttons on the row's edit page, each for an [`@site.action`](https://hinoki.caspel.dev/dev/admin-customize.md#add-a-mutating-action) that declares its own `permission`. The button checks none, so return it only to callers who may use it.

## Add fields that are not columns

`extra_fields` (or an `extras()` method, when the choices depend on what is registered) adds form fields that are not columns:

* `Extra("password", "Password", "password")`: a masked input, never filled in again.
* `Extra("tags", "Tags", "choices", choices=(("a", "A"), ("b", "B")))`: checkboxes; the value is a `frozenset` of the checked ones.

They reach `check` and `save` next to the columns, so `save` takes them out before writing the row; `extra_initial(row)` returns what the edit form shows. The Users section is built this way (`hinoki.admin.users.useradmin`).

### Many-to-many fields

A model's [`many_to_many`](https://hinoki.caspel.dev/dev/relations.md#many-to-many) field appears in its add and edit forms as a multi-select named after its ids field (`<field>_ids`, or its `ids_name`) when the target model is registered with the same admin and the signed-in user may view it. The options are what that target's admin lists for the user (its `queryset`, then `can(principal, "view", row)`), at most 200, with the linked rows first. Saving replaces only the links to rows the user can see; links to rows outside that scope, or refused by `can`, are kept. Foreign-key selects follow the same rule, and saving a key of a row the user may not view is refused. A key that is unknown, hidden from the user or longer than 200 characters is refused with one message (`Some choices are not available.`) and nothing is saved, so a hidden row cannot be told from a missing one. More than the field's `max_items` selections is refused the same way.

When the options are truncated the form says so; narrow them with `?link_q_<ids_name>=text` on the form URL (the text is cut at 100 characters and matched against the target admin's `search` columns, or its primary key). A target that is not registered or not viewable leaves the field read-only: the form shows no count and ignores any posted value. A name in `readonly` shows the links without changing them. The row and its links are written in the request's transaction, so a refused link rolls the row back too.

## Add a bulk action

Mark an async method with `@action`. The list shows the button once rows are selected:

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
# blog/apps/blog/adminsite.py
from typing import Any

from hinoki import Caller, admin

from .models import Post


@site.admin(Post)
class PostAdmin(admin.ModelAdmin[Post]):
    slug = "posts"

    @admin.action(confirm="Publish the selected posts?")
    async def publish(self, posts: tuple[Post, ...], principal: Caller[Any]) -> None:
        ids = [post.id for post in posts]
        await Post.filter(id__in=ids).aupdate({"published": True})
```

* The action name is the method name with `_` written as `-`; the label defaults to "Publish selected". `view`, `add`, `change` and `delete` are reserved.
* The name is also the permission checked by `can(principal, name, row)`. Every selected row is checked against the queryset and `can` before confirmation and again before execution; one denied row refuses the whole action.
* The action runs in the admin's write transaction with the selected rows locked, on at most 200 distinct rows (more answer `400`). A failure rolls everything back; success redirects to the list with a notice. Pass `notices={"code": "Message for {count} rows."}` to `@admin.action` and return `"code"` from the handler to show a declared notice (with `{count}` filled with the selected row count); returning `None` or an undeclared code shows the default completion notice without putting free text in the URL.
* Handlers still apply their own domain conditions to writes that involve related records or external state.

### Build the confirmation from the rows

`confirm=` on `@admin.action` (and on `BulkAction`) also takes a function of an `admin.ConfirmContext` that returns an `admin.Confirmation(title, body)`, sync or async. Override `delete_confirmation(context)` the same way for the delete page and for a bulk delete; returning `None` keeps the built-in text:

<!-- doctest: skip reason="fragment: admin is defined outside this block" -->
```python
# blog/apps/blog/adminsite.py (continued)
def publish_text(context: admin.ConfirmContext[Post]) -> admin.Confirmation:
    titles = ", ".join(post.title for post in context.rows[:5])
    return admin.Confirmation(f"Publish {context.count} posts", f"Publish {titles}?")


@site.admin(Post)
class PostAdmin(admin.ModelAdmin[Post]):
    slug = "posts"

    @admin.action(confirm=publish_text)
    async def publish(self, posts: tuple[Post, ...], principal: Caller[Any]) -> None:
        ids = [post.id for post in posts]
        await Post.filter(id__in=ids).aupdate({"published": True})

    def delete_confirmation(
        self, context: admin.ConfirmContext[Post]
    ) -> admin.Confirmation:
        return admin.Confirmation("Delete", f"Delete {context.count} posts for good?")
```

* `context.principal` is the caller, `context.action` the action name (`delete` for deletes), `context.rows` the selected rows (or the row to delete) and `context.keys` their primary keys as text, `context.count` their number. The rows are the ones the action will run on: already limited to `queryset` and `can`, so a row the caller may not see is never passed, and at most 200 of them (the bulk selection limit).
* The title (up to 200 characters) and body (up to 2,000) are plain text; the admin escapes both. Anything else is a `ValueError`.
* The function runs only when the confirmation page is shown, inside a savepoint. The signed `_confirmed` token binds what it binds for a fixed text (caller, CSRF nonce, action and the exact selection), so changing the selection after confirming still answers `403`; the text is never read back from the `POST`.
* An exception in the function is logged and answered with `409` and "This confirmation could not be prepared.", without details; `Refusal("...")` answers `409` with its own message, and `NotFound` answers `404`. A function that returns something other than a `Confirmation` is refused the same way. The restore and hard-delete confirmations keep their fixed text.
* **Where the user lands after confirming**: a bulk action redirects back to the model's list URL with its current filter/page query and `?done=...`. When a request posts a safe relative `return_to` path inside the mounted admin (for example `return_to="/admin/posts?q=draft"`), the confirmation page keeps `return_to` in a hidden field, uses it for the **Cancel** link, and redirects there with `?done=...` merged after confirming; external URLs, protocol-relative URLs and paths outside the admin fall back to the model list. A list opened with `?return_to=` posts it with its selection, so the same applies to rows selected there; see [Select rows and return to a page](https://hinoki.caspel.dev/dev/admin-customize.md#select-rows-and-return-to-a-page).

### Protected and restricted deletes

Before showing a delete confirmation or running a physical delete (single-row delete, bulk delete on a non-soft-delete model, or bulk `hard-delete`), the admin checks every `OnDelete.PROTECT` and `OnDelete.RESTRICT` foreign key referencing the model. When dependent rows exist, the admin answers `409` with a refusal page and a **Back** link (no delete form or `_confirmed` token) instead of failing with a database error:

* For related models that are registered and viewable by the caller (`can(principal, "view")`), the page lists the dependent model's plural label, count, and up to 20 visible dependent rows (linked when editable).
* Dependent rows outside the caller's `queryset` or on models the caller may not view still block deletion, without revealing hidden model names, counts or titles.
* Soft-deleting a `@db.soft_delete()` row does not remove the row physically and is unaffected; `hard-delete` performs the check.

## Add a page

`@site.page` adds a page of your own inside the admin: a support lookup, a report, a one-field action. It inherits the sign-in, the permission check, the CSRF check, the security headers, the layout, the theme and the sidebar, so it looks and behaves like the model pages.

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
from collections.abc import Sequence
from typing import Annotated

from hinoki import Field, Schema, admin

from .models import Post

MATCHES = 10


def results(
    columns: Sequence[str],
    rows: Sequence[Sequence[object]],
    *,
    empty: str,
    limit: int,
) -> admin.Section:
    """A block function: the results card of a lookup page."""
    return admin.Section(
        "Matches",
        admin.Table(columns, rows, empty=empty),
        admin.Text(f"At most {limit} results are shown."),
    )


class Finder(Schema):
    word: Annotated[str, Field(min_length=2, max_length=40)]


@site.page(
    "/post-finder",
    title="Post finder",
    nav_group="Content",
    icon="search",
    permission="posts:view",
    form=Finder,
)
async def post_finder(page: admin.PageRequest[Finder]) -> admin.Page:
    found: list[Post] = []
    if page.data is not None:
        word = page.data.word
        # The rows PostAdmin shows this caller, narrowed to the search.
        found = await page.rows(
            Post, lambda posts: posts.filter(title__contains=word).limit(MATCHES)
        )
    rows = [
        [
            admin.Link(post.title, page.admin_url("post-finder", str(post.id))),
            admin.Badge("Published", admin.Tone.OK)
            if post.published
            else admin.Badge("Draft", admin.Tone.WARN),
        ]
        for post in found
    ]
    return admin.Page(
        admin.Form(submit="Search"),
        results(("Title", "State"), rows, empty="No post matches.", limit=MATCHES),
        subtitle="Find posts by a word in the title.",
    )
```

`results` is an ordinary function that returns a block. [Reuse blocks across pages](https://hinoki.caspel.dev/dev/admin-customize.md#reuse-blocks-across-pages) explains the pattern and declares the page each title links to.

`page.rows(Post, ...)` reads through the `ModelAdmin` registered for `Post`, so the caller finds only what the posts list would show them. A query you write yourself (`Post.filter(...)`) is not scoped: see [Read rows on a page](https://hinoki.caspel.dev/dev/admin-customize.md#read-rows-on-a-page).

The page is served at `<admin>/post-finder`, listed in the sidebar under **Content** after the models, and its form is validated by the `Schema` before the handler runs. Declare pages before the admin is included.

`site.page(path, *, title, nav_group=None, icon="file-text", permission=None, form=None, notices=None, atomic=True)` decorates an `async` function and returns it unchanged:

* `path` starts with a root segment such as `"/post-finder"`, and may also declare nested segments and typed parameters (`UUID`, `int`, or `str`), such as `"/teams-support/{team_id}"`. The root segment cannot be a reserved word (`static`, `search`, `login`, `logout`, `password`) or the slug of a model or `@site.action`.
* `nav_group` is a sidebar heading for top-level pages; nested pages cannot set `nav_group` and do not appear in the sidebar. Pages without a group come first, then each group in the order of its first page. `icon` is a built-in icon name; an unknown name falls back to `file-text`.
* `permission` may be a single grant string (such as `"teams:view"`) or a sequence of grants (such as `("metric-ratings:view", "metric-operations:view")`), all of which the caller must hold. Nested pages must declare `permission=` when using the admin's own users.
* `form` is a `Schema` class. It enables `POST` on the same path; without it the page is GET-only and a `POST` is answered `405`.
* `notices` maps a code (`[a-z0-9-]+`) to the text shown after `Redirect(notice=code)`.
* `atomic=True` runs the `POST` handler, and the building of its answer, in a transaction savepoint. Pass `atomic=False` for a page that writes no database rows: nothing is rolled back for it.
* A field of the form cannot be named `csrf`, which the form posts itself: it is a `RegistrationError` when the page is declared (give the field an alias).

### What a handler receives and returns

The handler takes a `PageRequest` (followed by any typed path parameters declared in `path`) and returns a `Page`, a `Redirect`, or a `Download`. It never returns HTML: every string in a block is escaped, a `Raw` string included.

| `PageRequest` | Meaning |
| --- | --- |
| `request`, `principal` | The admin request and the signed-in `Caller`, as in other admin views. |
| `data` | The validated form on a `POST` that passed validation; `None` on a `GET` and when the page is shown again after errors. Write only under `if page.data is not None`. |
| `errors` | Field name to message when the page is shown again; `""` is a message for the whole form. |
| `path`, `url(**query)` | This page's concrete URL, with an optional query string. |
| `admin_url(*parts, **query)` | Builds a URL under the mounted admin prefix. |
| `can(permission)` | Checks whether the caller holds a permission or sequence of permissions (respecting `ModelAdmin.can`). |
| `await row(Model, key, action="view", slug=None, narrow=None)` | One row the caller may view (and `action`), or a `404`. See [Read rows on a page](https://hinoki.caspel.dev/dev/admin-customize.md#read-rows-on-a-page). |
| `await rows(Model, narrow=None, action="view", slug=None)` | The rows the caller may view (and `action`). |
| `button(label, handler, tone=Tone.NEUTRAL, **params)` | An `ActionButton` for an `@site.action`, returning to this page. See [Add a mutating action](https://hinoki.caspel.dev/dev/admin-customize.md#add-a-mutating-action). |

`admin.Block` is the base class of every block, and the type of any one block.

| Block | Shows |
| --- | --- |
| `Page(*blocks, subtitle="")` | The page header, then the blocks in order. |
| `Section(title, *blocks)` | A titled card. Sections do not nest (`TypeError`). |
| `Text(text)`, `Notice(text, kind="info")` | A paragraph; a message box (`"info"`, `"ok"` or `"error"`). |
| `Table(columns, rows, empty=..., caption="")` | A plain table. A cell is text, a number, a date, `None`, a `Badge`, `Avatar`, `Link` (an address that is not a same-site path or `http(s)` is shown as text), a `ui.Component` or `ActionButton`. A row of another length is a `ValueError`. |
| `Details(fields, empty=...)` | One record's labelled values, from a mapping of label to value; a value is any `Table` cell. Put it in a `Section` for a titled card. |
| `Stats(*stats)` | Stat cards from `Stat`. With `href=` (a same-site path or `http(s)` address; any other is ignored) the whole card is a link. |
| `Chart(kind, labels, series, title="", empty=...)` | A bar or line chart. See [Charts](https://hinoki.caspel.dev/dev/admin-customize.md#charts). |
| `Link(label, href)` | A link as a block of its own, placed in a page or a `Section`. An address that is not a same-site path or `http(s)` is shown as text. |
| A [`ui.Component`](https://hinoki.caspel.dev/dev/ui-components.md) | A block you define, from a checked template. See [Use components in admin pages](https://hinoki.caspel.dev/dev/admin-customize.md#use-components-in-admin-pages). |
| `Form(submit="Save", initial=None, cancel="")` | The `form=` schema as a form; `initial` maps field names to the values a `GET` shows, and `cancel` sets a safe admin path for the cancel link (empty keeps the form's URL). At most one per page. |
| `ActionButton(label, action, tone=Tone.NEUTRAL, return_to="", confirm="")` | A CSRF-protected POST button targeting an `@site.action` path inside the admin (unsafe paths render as plain text). |

`Redirect(notice=None, query=None, to=None, tone=None, outcome=None)` answers `303` back to the same page (or to `to=`, which must be a safe relative path inside the admin), with `?done=...`; the notice text is looked up in `notices`, so a URL can never carry text of its own. The notice is green; `tone=Tone.WARN` (or any other `Tone`) colours it differently.

### Charts

<!-- doctest: skip reason="fragment: site is defined outside this block" -->
```python
@site.page("/ratings-per-day", title="Ratings per day", permission="ratings:view")
async def ratings_per_day(page: admin.PageRequest[None]) -> admin.Page:
    newest = await (
        Rating.all()
        .group_by(TruncDay("created_at"))
        .order_by("-created_at__day")
        .limit(30)
        .aaggregate(Count())
    )
    rows = newest[::-1]  # the last 30 days that have ratings, oldest first
    return admin.Page(
        admin.Stats(admin.Stat("Users", 42, href=page.admin_url("users"))),
        admin.Chart(
            "bar",
            [row["created_at__day"] for row in rows],
            {"Ratings": [row["count"] for row in rows]},
            title="Ratings per day",
        ),
    )
```

`kind` is `"bar"` or `"line"`. `series` maps a name to one number per label:
one to four series, at most 100 labels, finite numbers up to 1e300 only (a missing value is
yours to fill, usually with `0`). Anything else raises `ValueError` or
`TypeError` when the chart is built. The value axis always includes zero.

The server draws the chart as SVG, without scripts. Pointing at a column shows
its values, and **Show data** under the chart opens the same numbers as a table.
With two or more series a legend names the colours.

[Typed aggregations](https://hinoki.caspel.dev/dev/queries-aggregations.md#typed-aggregations-and-group_by) covers
`TruncDay` and `Count`. A query like this one reads every row: filter it to what
the caller may see.

### Local-day stats and charts

To bucket by the days and hours of one zone, pass `tz=` to `TruncDay` or
`TruncHour`. [Group by local day or hour](https://hinoki.caspel.dev/dev/queries-aggregations.md#group-by-local-day-or-hour)
lists the buckets across DST changes and the backends that support a zone.
The card below is a sparkline of the last 14 local days in Rome, and the page
plots the last 24 local hours. Both read the rows of one scope function, so
neither counts a row the caller may not see:

<!-- doctest: skip reason="fragment: Order is defined outside this block" -->
```python
from typing import Any
from zoneinfo import ZoneInfo

from hinoki import Caller, admin
from hinoki.orm import Count, QuerySet, TruncDay, TruncHour

ROME = ZoneInfo("Europe/Rome")


def orders_for(principal: Caller[Any]) -> QuerySet[Order]:
    """The orders the caller may see; filter it to their rows."""
    return Order.all()


@site.admin(Order)
class OrderAdmin(admin.ModelAdmin[Order]):
    def queryset(self, principal: Caller[Any]) -> QuerySet[Order]:
        return orders_for(principal)

    async def stats(self, principal: Caller[Any]) -> list[admin.Stat]:
        newest = await (
            self.queryset(principal)
            .group_by(TruncDay("created_at", tz=ROME))
            .order_by("-created_at__day")
            .limit(14)
            .aaggregate(Count())
        )
        counts = [row["count"] for row in newest[::-1]]  # oldest first
        return [admin.Stat("Orders, 14 days", sum(counts), series=tuple(counts))]


@site.page("/orders-per-hour", title="Orders per hour", permission="orders:view")
async def orders_per_hour(page: admin.PageRequest[None]) -> admin.Page:
    newest = await (
        orders_for(page.principal)
        .group_by(TruncHour("created_at", tz=ROME))
        .order_by("-created_at__hour")
        .limit(24)
        .aaggregate(Count())
    )
    rows = newest[::-1]  # the last 24 hours that have orders, oldest first
    return admin.Page(
        admin.Chart(
            "bar",
            [row["created_at__hour"].strftime("%Y-%m-%d %H:00") for row in rows],
            {"Orders": [row["count"] for row in rows]},
            title="Orders per local hour (Europe/Rome)",
        ),
    )
```

### Read rows on a page

`page.row` and `page.rows` read the way the model pages do. They start from the registered `ModelAdmin.queryset` for the caller, leave out soft-deleted rows, and ask `can` (with the admin's own users, that includes the model grants).

<!-- doctest: skip reason="fragment: page is defined outside this block" -->
```python
post = await page.row(Post, post_id)  # a Post, or a 404
drafts = await page.rows(Post, lambda posts: posts.filter(published=False).limit(20))
```

* `row` answers the same `404` "Not found." whether the row is missing, malformed, outside the caller's scope, soft-deleted or refused by `can`. Pass an action to require it too: `await page.row(Post, post_id, "change")`. By deliberate `0.1.0` design, `page.row` (and `action.row`) always requires the `view` grant even when another action such as `"change"` is passed, so custom pages and actions cannot read or mutate rows that the built-in edit page hides.
* `rows` takes a function that receives the scoped query and returns it narrowed with `filter()`, `exclude()`, `order_by()`, `limit()`, `select_related()` and the like. Returning any other query, such as `Post.all()`, is a `TypeError` and a `500`. A caller who may not view the model gets a `404`. Rows that `can` refuses are dropped after the query, so a `limit()` can return fewer.
* `row` takes the same function as `narrow=`: `await page.row(Post, post_id, narrow=lambda posts: posts.select_related("author"))`. A row it filters out is a `404`.
* Relations are loaded by `ModelAdmin.queryset` or by `narrow`; reading one that was not loaded is an error, never a hidden query.
* A model registered twice needs `slug="..."` to say which registration to use. An unregistered model is a `LookupError` and a `500`.

### Reuse blocks across pages

A block function is a plain, typed function that takes values and returns blocks. There is nothing to register. Return one block when you can, usually a `Section` or a `Table`, as `results` above does. This second block function shows one record, on the page the finder links to. (A [`ui.Component`](https://hinoki.caspel.dev/dev/ui-components.md) is something else: a block with a checked template, below.)

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
from uuid import UUID

from hinoki import admin

from .models import Post


def post_card(post: Post) -> admin.Section:
    """A block function: one post's labelled values."""
    return admin.Section(
        "Post",
        admin.Details(
            {
                "Title": post.title,
                "Author": admin.Avatar(post.author.name),
                "Created": post.created_at,
            }
        ),
    )


@site.page("/post-finder/{post_id}", title="Post", permission="posts:view")
async def post_detail(page: admin.PageRequest[None], post_id: UUID) -> admin.Page:
    post = await page.row(Post, post_id)
    return admin.Page(post_card(post))
```

`post.author` is readable because `PostAdmin.queryset` loads it with `select_related("author")`. Prefer `Details` to a two-column `Table` for one record: a screen reader reads each label with its value.

A block function that needs several sibling blocks returns `tuple[admin.Block, ...]`, and the caller unpacks it with `*`. An empty tuple shows nothing:

```python
from collections.abc import Sequence

from hinoki import admin


def actions(
    buttons: Sequence[admin.ActionButton], note: str
) -> tuple[admin.Block, ...]:
    """The buttons the caller may use, then a warning; nothing when there are none."""
    if not buttons:
        return ()
    return (admin.Section("Actions", *buttons), admin.Text(note))
```

A handler places it as `admin.Page(post_card(post), *actions(buttons, note))`. Each button targets an `@site.action` ([Add a mutating action](https://hinoki.caspel.dev/dev/admin-customize.md#add-a-mutating-action)). `*` works inside `Section(title, ...)` too, when the tuple holds no `Section`.

Keep block functions free of the request:

* Pass plain values: text, numbers, dates, rows, `(label, href)` pairs, ready-made `ActionButton`s. Do not pass the `PageRequest`, the request, the caller or the site.
* Check permissions in the handler (`page.can(...)`, `page.row(...)`) and pass only what the caller may see or use.
* Build every URL in the handler (`page.admin_url`, `page.url`, `page.path`) and pass it in.
* Run no query and no other I/O: a block function is not `async` and keeps no state.
* Return blocks, never HTML. Text is escaped as when the handler writes the blocks itself.
* Leave CSRF to `ActionButton` and `Form`, and auditing to the `@site.action`.

These mistakes are a logged `TypeError` and a `500`, and on a `POST` the handler's writes are rolled back (unless `atomic=False`):

| Mistake | Note |
| --- | --- |
| A block function's `Section` is placed inside a `Section` | A type checker does not catch it, because `Block` includes `Section`. |
| Two block functions each return a `Form`, or a page without `form=` gets one | Let the handler place the `Form`. |
| A block function returns something that is not a block, such as a `str` | A type checker reports it when the result is unpacked into `Page` or `Section`. |

A block function can also be a class, when you want to subclass it and change one part. It is plain Python, with no base class to inherit:

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
from collections.abc import Mapping

from hinoki import admin

from .models import Post


class PostCard:
    title = "Post"

    def fields(self, post: Post) -> Mapping[str, object]:
        return {"Title": post.title, "Created": post.created_at}

    def __call__(self, post: Post) -> admin.Section:
        return admin.Section(self.title, admin.Details(self.fields(post)))


class DraftCard(PostCard):
    title = "Draft"

    def fields(self, post: Post) -> Mapping[str, object]:
        return {**super().fields(post), "Slug": post.slug}


# in a handler: admin.Page(DraftCard()(post))
```

### Use components in admin pages

A [`ui.Component`](https://hinoki.caspel.dev/dev/ui-components.md) is a block, so it goes wherever a block does on an admin page: directly in a `Page` or a `Section`, in a `Table` cell and as a `Details` value. Define it as described in [Build your own components](https://hinoki.caspel.dev/dev/ui-components.md) and register it with the `components` key of its app in `hinoki.toml`; the admin renders it with the same checked template a ui page uses.

```python
# blog/components.py
from hinoki import ui


class Meter(ui.Component):
    template = '<span class="meter">{{ label }}: <b>{{ value }}</b>%</span>'
    label: str
    value: int
```

<!-- doctest: skip reason="imports blog, a module of the reader's own project or an optional dependency" -->
```python
# blog/apps/blog/adminsite.py (continued)
from blog.components import Meter


@site.page("/usage", title="Usage")
async def usage(page: admin.PageRequest[None]) -> admin.Page:
    return admin.Page(
        admin.Section("Disk", Meter(label="Used", value=40)),
        admin.Link("Storage settings", page.admin_url("settings")),
    )
```

The page shows `<span class="meter">Used: <b>40</b>%</span>` and a link under the section. The admin's `Content-Security-Policy` is unchanged, which is why a component cannot hold a `<script>`, a `<style>`, a `style=` attribute or an `on*=` handler. A slot holds `hinoki.ui` blocks and components; an `ActionButton`, a `Form` or an `ActionForm` in a slot is a logged error and a `500`.

### A detail page as a class

A page that shows one row needs no handler. Decorate a `DetailPage` subclass with `@site.detail(Model)` and say which fields to show; Hinoki reads the row with [`page.row`](https://hinoki.caspel.dev/dev/admin-customize.md#read-rows-on-a-page) and builds the page.

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
from collections.abc import Mapping, Sequence

from hinoki import admin
from hinoki.orm import QuerySet

from .models import Post


@site.detail(Post)  # Post is already registered
class PostPage(admin.DetailPage[Post]):
    title = "Post"

    def narrow(self, posts: QuerySet[Post], /) -> QuerySet[Post]:
        return posts.select_related("author")

    def fields(self, post: Post, /) -> Mapping[str, object]:
        return {"Title": post.title, "Author": admin.Avatar(post.author.name)}

    def subtitle(self, post: Post, /) -> str:
        return post.title

    async def blocks(
        self, page: admin.PageRequest[None], post: Post, /
    ) -> Sequence[admin.Block]:
        return (admin.Section("Body", admin.Text(post.body)),)
```

The page is at `<admin>/posts-detail/<id>` (the registration's slug, then `-detail`). Link to it with `page.admin_url(PostPage.root, str(post.id))`. It is not listed in the sidebar and has no grant of its own: with the admin's own users it needs the model's `view` grant, and with `Admin(access=...)` the model's `can` decides. Every row the caller may not view is a `404`.

| Method | Default | Does |
| --- | --- | --- |
| `fields(row)` | required | The labels and values of the **Details** card. |
| `narrow(rows)` | the query unchanged | Adds `select_related`, `prefetch_related` or filters to the row's query. |
| `subtitle(row)` | empty | Text under the title. |
| `async blocks(page, row)` | none | Blocks after the card: related tables (`page.rows`), buttons (`page.button`). |
| `async render(page, row)` | card, then `blocks` | The whole `Page`; override it for another layout. |

`fields`, `narrow` and `subtitle` are not `async` and do no I/O. Hinoki creates the class with no arguments on every request, so keep nothing on `self`. Subclasses inherit the methods, and `super()` works; each class serves one page. A model registered twice needs `@site.detail(Post, slug="drafts")`. For another URL or a form, write a page function with `page.row`.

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

`FormError` and `Refusal` belong to a submission. Raised on a `GET`, or when the page is shown again, they are a bug in the handler: a logged `RuntimeError` and a `500`. Return a `Notice(..., kind="error")` to show a message on a `GET`. A handler that returns anything but a `Page`, `Redirect`, or `Download`, a `Form` on a page with no `form=`, or two forms is a logged `TypeError` and a `500`; so is a `Redirect` to a notice the page did not declare. On a `POST` these are found before the savepoint ends, so the handler's writes are rolled back too.

### Who may open a page

* With the admin's own users, a top-level page without `permission=` needs the grant `<slug>:view`. The Users editor lists it as "`<title>`: open" after the model permissions. `permission="posts:change"` or `permission=("metric-ratings:view", "metric-operations:view")` reuses existing grants instead: an action on a registered model (checked through `ModelAdmin.can`), or the `view` of a top-level page that has its own grant. Anything else is a `RegistrationError` when the admin is built. A superuser opens every page.
* With `Admin(access=...)` there are no grants: any caller the policy admits opens a page, unless `permission=...` names one or more permissions the `Caller` must hold (or `"*"`).
* A caller who may not open a page gets the same `404` "No such model." as for an unknown address on `GET`, and on `POST` of a page with a form (the CSRF check never runs); the page is left out of the sidebar, and a `?done=page:...` notice is not shown. Note that a `POST` to a nested GET-only page (or a `GET` to a nested `@site.action`) whose shape overlaps a `ModelAdmin` path may answer `404` rather than `405`. Signing in is unchanged.

## Add a mutating action

`@site.action` declares a POST-only mutation on a top-level or nested path, with separate permissions, CSRF protection, typed path parameters, an optional `form=` schema, an atomic transaction, and transactional audit logging via `Admin(audit=...)`.

<!-- doctest: skip reason="fragment: Team is defined outside this block" -->
```python
from uuid import UUID

from hinoki import admin
from hinoki.errors import NotFound


async def write_audit(entry: admin.AuditEntry) -> None:
    await AdminAuditLog.acreate(
        action=entry.action,
        actor=entry.actor,
        target_type=entry.target_type,
        target_id=entry.target_id,
        summary=entry.summary,
        occurred_at=entry.occurred_at,
    )


site = admin.Admin(audit=write_audit)
site.register(Team, slug="teams")  # page.row reads through this registration


@site.page(
    "/teams-support/{team_id}",
    title="Team detail",
    permission="teams:view",
    atomic=False,
)
async def team_detail(page: admin.PageRequest[None], team_id: UUID) -> admin.Page:
    team = await page.row(Team, team_id)
    memberships = await TeamMember.filter(team_id=team.id).limit(50)
    rows = [
        [
            str(m.account_id),
            page.button(
                "Remove",
                remove_member,
                team_id=team.id,
                account_id=m.account_id,
                tone=admin.Tone.DANGER,
            )
            if page.can("teams:change")
            else "Read-only",
        ]
        for m in memberships
    ]
    return admin.Page(admin.Section(team.name, admin.Table(("Account", ""), rows)))


@site.action(
    "/teams-support/{team_id}/members/{account_id}/remove",
    permission="teams:change",
    notices={"removed": "Member removed from team."},
    audit="team.remove-member",
)
async def remove_member(
    action: admin.ActionRequest[None], team_id: UUID, account_id: UUID
) -> admin.Redirect:
    team = await action.row(Team, team_id, "change")
    deleted = await TeamMember.filter(team_id=team.id, account_id=account_id).adelete()
    if not deleted:
        raise NotFound("Membership not found for this team.")
    action.audit(
        target_type="team",
        target_id=str(team_id),
        summary=f"Removed account {account_id} from team {team_id}",
        metadata={"account_id": str(account_id)},
    )
    dest = action.return_to(action.admin_url("teams-support", str(team_id)))
    return admin.Redirect(to=dest, notice="removed")
```

* **Buttons**: `page.button(label, handler, **params)` builds an `ActionButton` for the handler's path, filled with its path parameters, that returns to the current page. Where the handler is not in scope, pass the path it was registered with: `page.button("Remove", "/teams-support/{team_id}/members/{account_id}/remove", team_id=team.id, account_id=account_id)`. `return_to="/admin/teams-support"` returns elsewhere, and `return_to=""` sends none, so `action.return_to(fallback)` takes the fallback. It checks no permission, so show it only to callers who may use it; the action checks its own `permission` on every `POST`. A function or path that is not an action of this admin, or a function that serves several paths, is a `LookupError`; a missing, unknown or malformed parameter is a `TypeError`. A path parameter named `tone`, `return_to` or `confirm` cannot be passed this way; use `ActionButton`.
* **Permissions & CSRF**: The permission check runs before CSRF, parameter binding, and form parsing; an unauthorized `POST` receives `404` without touching the handler or the audit sink. A missing or invalid CSRF token receives `403`.
* **Object scope**: `await action.row(Team, team_id, "change")` reads the target through the registered admin, as [`page.row`](https://hinoki.caspel.dev/dev/admin-customize.md#read-rows-on-a-page) does, and answers `404` otherwise. `narrow=` adds to the query, as in `page.row`. The read takes no lock, so write by key, or lock the row until the transaction ends with `narrow=lambda teams: teams.for_update()` in an action that keeps the default `atomic=True`. Lookups of your own (such as `TeamMember.filter(team_id=team.id, account_id=account_id)`) enforce relationship and tenant boundaries on the database write itself. Raise `NotFound` or `OutOfScope` for `404`, `FormError` for `422`, or `Refusal` for `409`.
* **Transactional audit**: When `audit="..."` is declared, the handler must call `action.audit(target_type=..., target_id=..., summary=..., metadata=...)` (otherwise the transaction rolls back with `500`). The `Admin(audit=...)` sink runs inside the same `atomic()` savepoint before commit, so any failure or `Refusal` rolls back both the domain write and the audit entry. `AuditEntry.metadata` accepts only scalar values (`str`, `int`, `float`, `bool`, `None`) and rejects `Secret` or nested structures.
* **Automatic model audit (`Admin(audit_models=False)`)**: Pass `Admin(audit=..., audit_models=True)` to emit an `AuditEntry` inside the view savepoint after every built-in model add, change, delete, bulk delete, bulk restore/hard-delete, or bulk `@action` (one entry per affected row, including children saved through an inline); passing `audit_models=True` without `audit=` raises `RegistrationError`. Off by default so applications with custom `ModelAdmin` auditing do not duplicate entries. Summaries record only changed non-secret, non-excluded field names (never values), capped at 500 characters. For a History page, see [Show a row's history](https://hinoki.caspel.dev/dev/admin-customize.md#show-a-rows-history).
* **Confirmation**: `@site.action(..., confirm="Revoke this voucher?")` enforces confirmation on the server: any `POST` without a signed `_confirmed` token (bound to the caller, CSRF nonce, action, and concrete path, valid for 10 minutes) answers `200` with the declared question instead of running the handler, and a tampered or mismatched token answers `403`. `_label` and `_tone` on `ActionButton` remain cosmetic. For actions without `form=` or file parameters, the signed token is valid for its 10-minute lifetime, so confirmed handlers should be idempotent. When `confirm=` is combined with `form=` or file parameters, validated form data and temporary uploads are staged server-side behind a single-use token (double submits answer `409`), and **Cancel** discards the staged upload and returns to `return_to`. `confirm=` also takes a function of an `admin.ConfirmContext` that returns an `admin.Confirmation(title, body, blocks=..., submit=..., tone=..., can_confirm=...)`, run inside a rolled-back savepoint: `context.params` holds typed path parameters, `context.data` and `context.files` hold the validated form and uploads, `await context.row(Model, key)` and `await context.scoped_rows(Model, ...)` read scoped rows (`404` when out of scope), and `blocks=` renders read-only `hinoki.ui` preview blocks (`Stats`, `Table`, `Details`, `Section`, `Text`, `Notice`, `Chart`). `ActionButton(confirm=)` stays text, built by the page that shows the button. `page.button("Revoke", revoke, key=voucher.id, confirm="Revoke this voucher?")` on an action without `confirm=` keeps client-driven confirmation that only catches slips, not a caller posting directly.
* **Open-redirect protection**: `Redirect(to=...)` and `action.return_to(fallback)` only accept relative paths inside the mounted admin prefix; external URLs, protocol-relative URLs, and path traversal are rejected.

### Confirm an action and return with `return_to`

Combine a dynamic `confirm=` callback with `page.button(..., return_to=...)` and `action.return_to(fallback)` so the confirmation page names the exact record, the **Cancel** link returns to `return_to`, and confirming lands back on `return_to` with the action's notice:

<!-- doctest: skip reason="fragment: site and purge are defined in earlier admin examples" -->
```python
@site.page("/dashboard", title="Dashboard")
async def dashboard(page: admin.PageRequest[None]) -> admin.Page:
    return admin.Page(
        page.button(
            "Purge item",
            purge,
            key=1,
            tone=admin.Tone.DANGER,
            return_to=page.admin_url("dashboard", tab="done"),
        )
    )


async def confirm_purge(
    context: admin.ConfirmContext[Item],
) -> admin.Confirmation:
    row = await context.row(Item, context.params["key"])
    return admin.Confirmation(f"Purge {row.name}", f"Permanently purge {row.name}?")


@site.action(
    "/items/{key}/purge",
    confirm=confirm_purge,
    notices={"purged": "Item purged."},
)
async def purge(action: admin.ActionRequest[None], key: int) -> admin.Redirect:
    row = await action.row(Item, key, "delete")
    await row.adelete()
    dest = action.return_to(action.admin_url("dashboard"))
    return admin.Redirect(to=dest, notice="purged")
```

The first `POST` without `_confirmed` runs `confirm_purge`, renders the confirmation page (`200`) with a signed `_confirmed` token and a hidden `return_to` input (safe admin paths only), and sets **Cancel** to `return_to` (or the admin root if `return_to` was omitted or unsafe). Submitting that form verifies the signed token and runs `purge`, which redirects (`303`) to `dest` with `?done=...` merged into its query string.

### Select rows and return to a page

A custom page that needs the caller to pick several rows links to the model's list with `return_to=` set to itself. The list keeps `return_to` in its search, filter, sort and page links, shows a **Back** link to it and posts it with the selection, so a bulk action and its [confirmation built from the rows](https://hinoki.caspel.dev/dev/admin-customize.md#build-the-confirmation-from-the-rows) both lead back to the page:

<!-- doctest: skip reason="fragment: site and Finder are defined outside this block" -->

```python
# blog/apps/blog/adminsite.py (continued)
@site.page("/post-finder", title="Post finder", form=Finder)
async def post_finder(page: admin.PageRequest[Finder]) -> admin.Page:
    back_here = page.admin_url("posts", return_to=page.path)
    return admin.Page(
        admin.Form(submit="Search"),
        admin.Link("Publish several posts", back_here),
    )
```

* The link opens `/admin/posts?return_to=%2Fadmin%2Fpost-finder`. The editor filters, selects rows and runs **Publish**; the confirmation page names the selected posts and its **Cancel** link returns to `/admin/post-finder`. Confirming runs the action on the selected rows (at most 200, within `queryset` and `can`) and redirects (`303`) to `/admin/post-finder?done=...`, and the custom page shows the action's completion notice.
* `return_to` is accepted only as a relative path inside the mounted admin, up to 2,000 characters. An external URL, a protocol-relative URL, a path outside the admin or a longer value is dropped, and the list behaves as if it had none.
* Built-in bulk deletes, restores and hard deletes follow the same path. The [Blog example](https://github.com/caspel26/hinoki/blob/main/examples/blog/blog/apps/blog/adminsite.py) wires this flow from its post finder.

## Show a row's history

`Admin(history=read)` adds a **History** link to each row's edit page and a page at `/<model>/<key>/history`. `read` is an `async` function `(target_type, target_id, limit)` returning the newest [`AuditEntry`](https://hinoki.caspel.dev/dev/admin-customize.md#add-a-mutating-action) records of that row first, from wherever your `audit=` sink stores them. Hinoki shows the time, actor, action and summary of at most 50 entries, escaped. The page needs the `view` grant on the row and answers `404` otherwise, or when no `history=` is set:

<!-- doctest: skip reason="fragment: admin is defined outside this block" -->
```python
async def read_history(
    target_type: str, target_id: str, limit: int
) -> list[admin.AuditEntry]:
    rows = (
        await AuditLog.filter(target_type=target_type, target_id=target_id)
        .order_by("-id")
        .limit(limit)
    )
    return [
        admin.AuditEntry(
            action=r.action,
            actor=r.actor,
            target_type=r.target_type,
            target_id=r.target_id,
            summary=r.summary,
            occurred_at=r.at,
        )
        for r in rows
    ]


site = admin.Admin(audit=write_audit, audit_models=True, history=read_history)
```

Hinoki stores nothing itself: a sink that keeps no records has no history to show.

## Several forms on one page

A page declares one `form=` of its own. `page.action_form` adds more, each posting to an `@site.action` that declares `form=`:

<!-- doctest: skip reason="fragment: Schema is defined outside this block" -->
```python
class ChangePlan(Schema):
    plan_id: Annotated[UUID, admin.Choices(load_plans)]


@site.page("/users-support/{user_id}", title="User", permission="users:view")
async def user_page(page: admin.PageRequest[None], user_id: UUID) -> admin.Page:
    return admin.Page(
        page.action_form(change_plan, ChangePlan, submit="Change", user_id=user_id)
    )


@site.action(
    "/users-support/{user_id}/plan", form=ChangePlan, permission="users:change"
)
async def change_plan(
    action: admin.ActionRequest[ChangePlan], user_id: UUID
) -> admin.Redirect:
    await set_plan(user_id, action.data.plan_id)
    return admin.Redirect(to=action.return_to(action.admin_url("users-support")))
```

`action_form(handler, schema=None, *, submit="Save", initial=None, return_to=None, **params)` takes the handler or its path, like `button`. Leave `schema` out for an action that only [takes files](https://hinoki.caspel.dev/dev/admin-customize.md#upload-a-file); passing a schema the action does not declare is a `TypeError`. Permission, CSRF, the transaction and auditing are the action's own, and a caller who may not run the action does not see its form. A form schema cannot use the field names `csrf`, `_confirm`, `_confirmed`, `_form`, `_label` or `_tone`. Input that does not validate, or a `FormError` from the handler, shows the form again with what was typed.

### Choices from a loader

`admin.Choices(loader)` turns a `str`, `int` or `UUID` field of a form schema into a select. `async loader(principal)` returns `(value, label)` pairs:

<!-- doctest: skip reason="fragment: Caller is defined outside this block" -->
```python
async def load_plans(principal: Caller[Any]) -> list[tuple[UUID, str]]:
    return [(plan.id, plan.name) for plan in await Plan.filter(active=True)]
```

The loader runs each time the form is shown and again when it is submitted: a value it does not return for that caller is refused. It may return at most 500 pairs; more is an error. It works in page forms and action forms.

## Upload a file

An action takes a file as a parameter of its handler, annotated `Annotated[UploadedFile, admin.File(...)]`. The parameter's name is the name of the form field:

<!-- doctest: skip reason="fragment: site is defined outside this block" -->
```python
from typing import Annotated

from hinoki import admin
from hinoki.http import UploadedFile

site.register(Voucher, slug="vouchers")  # the "vouchers:..." permissions are its grants


@site.page("/vouchers-support", title="Vouchers", permission="vouchers:view")
async def vouchers(page: admin.PageRequest[None]) -> admin.Page:
    return admin.Page(page.action_form(import_vouchers, submit="Import"))


@site.action(
    "/vouchers-support/import",
    permission="vouchers:add",
    notices={"imported": "Vouchers imported."},
)
async def import_vouchers(
    action: admin.ActionRequest[None],
    file: Annotated[UploadedFile, admin.File(max_bytes=500_000, accept=(".csv",))],
) -> admin.Redirect:
    try:
        text = file.content.decode("utf-8")
    except UnicodeDecodeError:
        raise admin.FormError({"file": "The file is not UTF-8 text."}) from None
    await create_vouchers(text.splitlines())
    return admin.Redirect(to=action.admin_url("vouchers-support"), notice="imported")
```

* **Optional**: `Annotated[UploadedFile, admin.File()] | None = None` lets the form be sent without a file; the handler then receives `None`.
* **With other fields**: declare them in `form=` and pass the schema as usual, `page.action_form(handler, Schema)`. A file cannot be a field of that schema, and a page's own `form=` takes no files.
* **Limits**: `max_bytes` (1 MiB unless you set it) is checked for each file, and an oversize one is an error on its field. The whole request is also bounded by [`execution.max_body_bytes`](https://hinoki.caspel.dev/dev/settings.md), 1 MiB by default, which answers `413`: raise it for larger files. The file is held in memory.
* **File type**: `accept=(".csv", ".tsv")` checks the end of the file name, ignoring case. It says nothing about the content, so validate what you read. `file.filename` and `file.content_type` are whatever the client sent: never use the name as a path.
* **One file per field**: two files under one name are refused.
* **Access**: permission and CSRF are checked first, as for any action. A form shown again after an error asks for the file again.
* **Buttons**: a button, with or without `confirm=`, sends no file, so use `page.action_form` for an action whose file is required. A button without `confirm=` pointing at an `@site.action(..., confirm=...)` still opens the server confirmation page first.
* **Custom templates**: a `form.html` of your own needs `{{{ enctype }}}` inside its `<form>` tag, as the built-in one has; the admin refuses to start without it when an action takes a file.

### Preview and confirm an upload

Combine `form=`, `UploadedFile` parameters, and `confirm=` on one `@site.action` to validate input, render a read-only preview from `context.data` and `context.files`, and stage the upload server-side until the caller confirms or cancels:

<!-- doctest: skip reason="fragment: site and ImportForm are defined outside this block" -->
```python
async def preview_import(context: admin.ConfirmContext[Any]) -> admin.Confirmation:
    file = context.files["file"]
    lines = file.content.decode("utf-8").splitlines() if file is not None else []
    return admin.Confirmation(
        title=f"Import into {context.data.campaign}",
        body=f"Ready to import {len(lines)} lines?",
        blocks=(admin.Stats(admin.Stat("Rows", len(lines), tone=admin.Tone.OK)),),
        submit="Confirm import",
        tone=admin.Tone.ACCENT,
        can_confirm=bool(lines),
    )


@site.action(
    "/vouchers-support/import",
    permission="vouchers:add",
    form=ImportForm,
    confirm=preview_import,
    notices={"imported": "Vouchers imported."},
)
async def import_vouchers(
    action: admin.ActionRequest[ImportForm],
    file: Annotated[UploadedFile, admin.File(max_bytes=500_000, accept=(".csv",))],
) -> admin.Redirect:
    assert action.data is not None
    await create_vouchers(
        action.data.campaign, file.content.decode("utf-8").splitlines()
    )
    return admin.Redirect(
        to=action.return_to(action.admin_url("vouchers-support")),
        notice="imported",
    )
```

The preview callback runs inside a rolled-back savepoint so it cannot persist domain writes or audit entries; confirming consumes the single-use `_stage` + `_confirmed` token and deletes temporary upload files whether the action succeeds, fails, or is cancelled.

### Preview on one worker, confirm on another

By default the staged form and files live in the memory and the private temporary directory of the worker that served the preview, so the confirmation must reach the same worker. `Admin(stage_dir="/var/lib/app/admin-stage")` stages in a directory every worker can read and write instead (a volume shared by the workers of one host or pod; the directory is created with mode `0700`, never serve it). The `admin.stage_dir`, `admin.stage_max_entries` and `admin.stage_max_bytes` settings (`APP_ADMIN__STAGE_DIR` and so on) do the same for an `Admin` that gives no `stage_dir=`, so a deployment chooses it without code. `stage_max_entries` (default `128`) and `stage_max_bytes` (default 32 MiB) bound it; when a new staging would exceed them the oldest entries are removed, and the limits are soft across processes by what is being staged at that moment.

* The claim is one atomic `rename`, so of two concurrent submits (or the same token on two workers) exactly one runs the action and the other answers `409`.
* The entry stores the posted form text, not the instance: the confirming worker validates it again and checks the loaded selects against what the signed-in account may choose now. The account, the action and the concrete path are bound to the entry, the token is signed for them, and the confirming request passes the same permission and CSRF checks as any other.
* An entry lives for the confirmation token's ten minutes. Expired entries, **Cancel**, a confirmed or failed run and leftovers of a crashed worker (after an hour) are all deleted with their files.

### Show what an action did after the redirect

`Redirect(outcome=admin.ActionOutcome(summary, counts, issues))` keeps a typed result for the page the redirect lands on and sends only an opaque `?done=outcome:<id>`:

<!-- doctest: skip reason="fragment: action is the handler's ActionRequest" -->
```python
return admin.Redirect(
    to=action.return_to(action.admin_url("vouchers")),
    outcome=admin.ActionOutcome(
        "Imported 2 vouchers for Autumn.",
        {"Imported": 2, "Duplicates": 1, "Invalid": 2},
        (admin.RowIssue(5, "VCH-BAD-01: Discount must be positive"),),
    ),
)
```

The destination page (the list with its `status=` and `page=` kept in `to`) shows the summary, the counts and a table of the row problems, in the warning colour when there are problems. Only the account that ran the action sees it, for an hour, on any worker when `stage_dir` is set; the result is held in memory per worker otherwise. At most 200 issues are kept and `omitted` counts the rest; texts are escaped. `outcome` and `notice` are exclusive, and a page `Redirect` accepts it too. The runnable example is `examples/admin_vouchers_import.py`.

## Export files (`Download`)

A `GET` (or `POST`) page can return `Download(content, filename, media_type="text/csv; charset=utf-8")` to serve an attachment behind the same admin session, multi-permission checks, and security headers:

<!-- doctest: skip reason="fragment: site is defined outside this block" -->
```python
import csv
import io

from hinoki import admin


@site.page(
    "/reports-summary/export",
    title="Export reports",
    permission=("metric-ratings:view", "metric-operations:view"),
    atomic=False,
)
async def export_reports(page: admin.PageRequest[None]) -> admin.Download:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["metric", "count"])
    writer.writerow(["ratings", await MetricRating.all().acount()])
    writer.writerow(["operations", await MetricOperation.all().acount()])
    return admin.Download(
        content=buf.getvalue(),
        filename="metrics-report.csv",
        media_type="text/csv; charset=utf-8",
    )
```

`Download` rejects active media types (`text/html`, `image/svg+xml`, `application/javascript`, `application/xml`), unsafe filenames (quotes, slashes, `..`, control characters), and custom headers; every download is sent with `Content-Disposition: attachment; filename="..."` and the admin's `SECURITY_HEADERS`.

For larger exports, return `admin.StreamDownload(chunks, filename, media_type="text/csv; charset=utf-8")` where `chunks` is an `AsyncIterable[bytes | str]`; it applies the same filename, media-type and security-header checks and streams via `Stream`. Use `admin.spreadsheet_text(value)` to prefix values starting with `=`, `+`, `-`, `@`, tab, carriage return or their full-width forms with `'`.

## Edit child rows on the parent's page (inlines)

`inlines` puts a model's child rows inside its form, saved in the same transaction:

<!-- doctest: skip reason="fragment: admin is defined outside this block" -->
```python
class MembershipAdmin(admin.ModelAdmin[Membership]):
    columns = ("role",)


class OrganizationAdmin(admin.ModelAdmin[Organization]):
    inlines = (admin.Inline(Membership, fields=("user_id", "role")),)
```

The page lists the organization's memberships, with three empty rows to add more and a delete box on each. A row left empty is ignored.

The child model needs its own registered admin, and everything goes through it:

* its `queryset` decides which rows appear and can be saved;
* `can(principal, "view" | "add" | "change" | "delete", row)` decides what is shown, editable or deletable;
* its `check` and `save` run for each row, and `assign`, `readonly` and `exclude` apply.

The foreign key to the parent is set by the admin and is never read from the form; a row that `assign` or `save` would put under another parent is refused. On the add page, `check` runs for the new rows once the parent has its key, still in the same transaction. Pass `fk="column"` when the child has several foreign keys to the parent:

<!-- doctest: skip reason="fragment: admin is defined outside this block" -->
```python
admin.Inline(Review, fields=("body",), fk="author_id")
```

With `limit=2`, the form processes only row indexes `0` and `1`. When `audit_models=True`, adding a child registered as `members` records `members.add` with the new child's key in the parent's savepoint.

One invalid or refused row saves nothing, the parent included. An inline shows and saves at most 50 rows (`limit=50`, configurable from `1` to `50`); edit the others on the child model's own list. Pass `readonly=True` to view child rows on the parent's edit page without edit inputs, blank add rows, delete checkboxes or hidden row keys (forged inline fields on a `POST` are refused, and a read-only inline is omitted on the add page):

<!-- doctest: skip reason="fragment: AccessLog is a child model defined in the project" -->
```python
admin.Inline(AccessLog, fields=("ip_address", "created_at"), readonly=True, limit=10)
```

Inlines do not nest, and `fields` takes the child's own columns, without its primary key or many-to-many fields.

## Replace the HTML or the stylesheet

`Admin(templates="admin_ui")` reads `admin_ui/components/NAME.html` in place of the built-in component it names, and appends `admin_ui/admin.css` after the theme. `NAME` is one of the file names below (`shell`, `sidebar`, `table`, `form`, `field`, `auth` for the sign-in page, ...). An override is plain HTML with placeholders and no logic: `{{ value }}` is escaped, and `{{{ value }}}` places HTML the admin has already rendered. It may leave out any value except `csrf`, and may use only the values its component is given:

| File | Component | Values |
| --- | --- | --- |
| `activity.html` | `Activity` | `{{{ items }}}` |
| `auth.html` | `AdminAuth` | `{{ theme }}`, `{{ title }}`, `{{ site }}`, `{{ stylesheet }}`, `{{{ sprite }}}`, `{{{ logo }}}`, `{{{ notice }}}`, `{{ action }}`, `{{ csrf }}`, `{{{ fields }}}`, `{{ submit }}`, `{{{ links }}}` |
| `avatar.html` | `Avatar` | `{{ initials }}`, `{{{ name }}}` |
| `badge.html` | `Badge` | `{{ tone }}`, `{{ icon }}`, `{{ label }}` |
| `card.html` | `Panel` | `{{ ident }}`, `{{ title }}`, `{{{ tools }}}`, `{{{ body }}}` |
| `cards.html` | `Cards` | `{{{ items }}}` |
| `confirm.html` | `AdminConfirm` | `{{ action }}`, `{{ csrf }}`, `{{{ hidden }}}`, `{{ message }}`, `{{ button_class }}`, `{{ button_label }}`, `{{ cancel }}` |
| `datatable.html` | `DataTable` | `{{ caption }}`, `{{{ head }}}`, `{{{ rows }}}` |
| `drawer.html` | `AdminDrawer` | `{{ close }}`, `{{ title }}`, `{{{ badge }}}`, `{{{ actions }}}`, `{{{ form }}}` |
| `empty.html` | `Empty` | `{{ message }}` |
| `event.html` | `Event` | `{{ tone }}`, `{{ icon }}`, `{{ text }}`, `{{ when }}` |
| `field.html` | `AdminField` | `{{ name }}`, `{{ label }}`, `{{{ control }}}`, `{{{ help }}}` |
| `fieldset.html` | `AdminFieldset` | `{{{ open }}}`, `{{ title }}`, `{{{ fields }}}` |
| `form.html` | `AdminForm` | `{{ action }}`, `{{{ enctype }}}`, `{{ csrf }}`, `{{{ summary }}}`, `{{{ fields }}}`, `{{{ meta }}}`, `{{{ delete }}}`, `{{ cancel }}`, `{{ submit }}` |
| `navitem.html` | `AdminNavItem` | `{{ href }}`, `{{{ current }}}`, `{{ icon }}`, `{{ label }}`, `{{{ count }}}` |
| `notice.html` | `Notice` | `{{ tone }}`, `{{ role }}`, `{{ icon }}`, `{{ message }}` |
| `page.html` | `AdminPage` | `{{ theme }}`, `{{ title }}`, `{{ site }}`, `{{ stylesheet }}`, `{{ script }}`, `{{{ sprite }}}`, `{{{ shell }}}` |
| `pageheader.html` | `PageHeader` | `{{ title }}`, `{{ subtitle }}`, `{{{ actions }}}` |
| `pagination.html` | `AdminPagination` | `{{ summary }}`, `{{{ pages }}}` |
| `search.html` | `AdminSearch` | `{{ action }}`, `{{{ hidden }}}`, `{{ query }}`, `{{ placeholder }}` |
| `shell.html` | `AdminShell` | `{{ edit }}`, `{{ layout }}`, `{{ list_style }}`, `{{{ sidebar }}}`, `{{{ topbar }}}`, `{{{ header }}}`, `{{{ notice }}}`, `{{{ content }}}`, `{{{ drawer }}}` |
| `sidebar.html` | `AdminSidebar` | `{{ home }}`, `{{{ logo }}}`, `{{ site }}`, `{{ tagline }}`, `{{{ nav }}}`, `{{{ extra }}}`, `{{{ user }}}` |
| `statcard.html` | `StatCard` | `{{ tone }}`, `{{ icon }}`, `{{ label }}`, `{{ value }}`, `{{{ spark }}}` |
| `stats.html` | `Stats` | `{{{ cards }}}` |
| `tab.html` | `AdminTab` | `{{ href }}`, `{{{ current }}}`, `{{ label }}` |
| `table.html` | `AdminTable` | `{{ bulk_action }}`, `{{ csrf }}`, `{{{ bulkbar }}}`, `{{ caption }}`, `{{{ head }}}`, `{{{ rows }}}` |
| `toolbar.html` | `AdminToolbar` | `{{{ tabs }}}`, `{{{ search }}}`, `{{{ actions }}}` |
| `topbar.html` | `AdminTopbar` | `{{{ crumbs }}}`, `{{ search_action }}`, `{{ query }}`, `{{{ actions }}}` |
| `usercard.html` | `AdminUserCard` | `{{{ avatar }}}`, `{{ name }}`, `{{ role }}`, `{{{ action }}}` |

```html
<!-- admin_ui/components/navitem.html -->
<a class="hn-nav-item" href="{{ href }}"{{{ current }}}><span class="hn-nav-label">{{ label }}</span>{{{ count }}}</a>
```

The built-in components are templates in the package, `hinoki/ui/assets/components/<Component>.html`; read them for the markup and the `hn-*` classes to keep, but write an override in the syntax above, under the file name from the table. The built-in components check every address they place (a link's `href`, a form's `action`): a value that is not `http`, `https`, `mailto`, `tel` or a relative address is replaced by `about:invalid`, with a warning on the `hinoki.ui` logger.

The bulk action bar that `{{{ bulkbar }}}` places in `table.html` carries the `hidden` attribute; `admin.js` removes it while rows are selected. `base.css` hides every `[hidden]` element with `display: none !important`, so an `admin.css` rule cannot show a hidden element by mistake.

```css
/* admin_ui/admin.css */
.hn-auth-card { border-radius: 0; }
.hn-nav-item[aria-current="page"] { font-weight: 800; }
```

The override files are checked when the `Admin` is created. Hinoki reads the built-in components, the stylesheet and the JavaScript when the application starts, not when the `Admin` is created, and derives each asset's URL version from those bytes. Restart the app after editing `admin_ui/admin.css` to serve the new stylesheet under its new URL.

### Style components in the admin

A component names classes; it cannot carry CSS. Put the rules in `admin_ui/admin.css`, which `Admin(templates="admin_ui")` appends after the theme:

```css
/* admin_ui/admin.css */
.meter b { color: #166534; }
```

Write the rules in that file. An `@import` there does nothing: the file is appended after the theme's own rules, and a browser ignores an `@import` that follows other rules, so a stylesheet you also serve with [`http.Static`](https://hinoki.caspel.dev/dev/static-files.md) cannot be pulled in that way. A ui page, by contrast, lists its stylesheets in `stylesheets=`.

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

from hinoki import admin

studio = admin.THEMES["studio"]
forest = dataclasses.replace(
    studio,
    name="forest",
    label="Forest",
    light={**studio.light, "accent": "#1f6f50", "accent-hover": "#17543c"},
    dark={**studio.dark, "accent": "#5cc79b", "accent-hover": "#7ad6b0"},
    layout="topbar",
    extra_css=".hn-brand-text strong { letter-spacing: .04em; }",
)
site = admin.Admin(theme=forest)
```

A [theme directory](https://hinoki.caspel.dev/dev/themes.md) holds the tokens, CSS, assets and components of a theme without Python: `Admin(theme="themes/ledger")` reads it when the application starts, and `Admin(theme="ledger")` uses an [installed theme](https://hinoki.caspel.dev/dev/themes.md#installed-themes). Its components replace the admin's built-in ones of the same name.

`extra_css` is appended after the tokens; `default_mode="dark"` starts dark until the user switches. The text and surface colour pairs of the built-in themes are tested against WCAG AA contrast. Bento was checked in Chromium and Firefox at 1440, 390, 360 and 320 px; WebKit was not run.

## Errors and edge cases

All of these fail when the `Admin` is created or the model registered, not on a request:

| Mistake | Error |
| --- | --- |
| A `ModelAdmin` naming a different model than the one registered | `RegistrationError` |
| `search` naming an `exclude`d column | `RegistrationError` |
| A `filters` entry that is unknown, excluded, secret, declared twice, has an operator its type lacks or follows a relation without a registered admin | `RegistrationError` |
| A bulk action named `view`, `add`, `change` or `delete` | `RegistrationError` |
| A page or action with a bad path root, a reserved or duplicate slug/route shape (also of a model), a nested page with `nav_group=`, a nested page or action missing `permission=` with admin users, an audited action with `atomic=False` or without `Admin(audit=...)`, a missing or unsupported path parameter annotation (`UUID`, `int`, `str`), a sync handler, a `form` that is not a `Schema` or has an unsupported field type, a bad `notices` code, a `permission` no grant can hold, or one declared after the admin is included | `RegistrationError` |
| A template file that is not a component, an unknown placeholder, `{{ }}` changed to `{{{ }}}`, or a `form`, `table`, `confirm` or `auth` override without `{{ csrf }}` | `TemplateError` |
| A theme with a missing token, unknown layout or bad name | `ValueError` from the `Theme`, before any page is served |
| A theme directory that is missing or breaks a [theme rule](https://hinoki.caspel.dev/dev/themes.md#limits-and-checks) | `RegistrationError` when the application starts |
| `@site.detail` for a model that is not registered (or registered twice without `slug=`), on a class that is not a `DetailPage` of that model, has no `fields`, makes the wrong method `async`, needs constructor arguments, is already a detail page, or whose address is taken | `RegistrationError` |

These are found while a request is served, as a logged error and a `500`:

| Mistake | Error |
| --- | --- |
| `row` or `rows` for a model that is not registered, or registered twice without `slug=` | `LookupError` |
| A `narrow` that returns another query than the one it was given | `TypeError` |
| `button` for a function that is not an action, or that serves several paths | `LookupError` |
| `button` with a missing, unknown or malformed path parameter | `TypeError` |
| A `Details` label that is not text | `TypeError` |

## See also

* [Add an admin](https://hinoki.caspel.dev/dev/admin.md)
* [Define models](https://hinoki.caspel.dev/dev/models.md)
* [Admin API reference](https://hinoki.caspel.dev/dev/reference/admin.md)
