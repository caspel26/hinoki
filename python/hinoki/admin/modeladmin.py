"""The per-model admin hooks: ``ModelAdmin`` and ``OutOfScope``."""

from __future__ import annotations

import inspect
import re
import typing
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import MISSING, dataclass, fields
from dataclasses import field as dataclass_field
from typing import TYPE_CHECKING, Any, ClassVar

from hinoki.admin.confirm import Confirmation, ConfirmContext, ConfirmText
from hinoki.admin.forms import TEXT_KINDS, fields_for, json_shape
from hinoki.admin.parts import Badge, Extra, Fieldset, Filter, Refusal, Stat, Tab
from hinoki.auth import Caller
from hinoki.errors import Forbidden, RegistrationError
from hinoki.orm import Model, QuerySet
from hinoki.orm.queryset import OPERATORS, SEPARATOR
from hinoki.orm.relations import Relation
from hinoki.resources import RowScope

if TYPE_CHECKING:
    # pages imports this module
    from hinoki.admin.listfilters import FilterSpec
    from hinoki.admin.pages import ActionButton
    from hinoki.http.request import Request

_ACTION_NAME = re.compile(r"[a-z][a-z0-9-]{0,47}\Z")
_NOTICE_CODE = re.compile(r"[a-z0-9-]+")
# The names the permission model uses; a bulk action cannot take one.
RESERVED_ACTIONS = frozenset(
    {"view", "add", "change", "delete", "restore", "hard-delete"}
)
_MAX_ACTION_LABEL = 80
_MAX_ACTION_CONFIRMATION = 240
# Most rows read to decide, with ``can``, which a list counts and pages over.
ROW_SCAN_LIMIT = 5000
# Where a listed row holds the values of its ``relation__column`` columns.
RELATED_VALUES = "hinoki_admin_related"


@dataclass(frozen=True, slots=True)
class BulkAction[M: Model]:
    """A confirmed action for selected rows in a model's admin list."""

    name: str
    label: str
    confirm: ConfirmText[M]
    handler: Callable[[tuple[M, ...], Caller[Any]], Awaitable[str | None]]
    notices: Mapping[str, str] = dataclass_field(default_factory=dict)


MAX_INLINE_LIMIT = 50


@dataclass(frozen=True, slots=True)
class Inline:
    """Child rows edited or viewed on their parent's page: ``fields`` of
    ``model``, whose foreign key ``fk`` points at the parent. ``fk`` is needed
    only when ``model`` has several such keys. Set ``readonly=True`` to show
    child rows without edit inputs, blank add rows or delete checkboxes, and
    ``limit`` (1 to 50) to cap how many rows are shown."""

    model: type[Model]
    fields: tuple[str, ...]
    fk: str = ""
    readonly: bool = False
    limit: int = MAX_INLINE_LIMIT


def parent_keys(parent: type[Model], child: type[Model]) -> list[str]:
    """The columns of ``child`` that are foreign keys to ``parent``."""
    return [
        relation.column
        for relation in child.__relations__.values()
        if relation.forward and relation.model is parent
    ]


def inline_key(parent: type[Model], inline: Inline) -> str:
    return inline.fk or parent_keys(parent, inline.model)[0]


def inline_problem(parent: type[Model], inline: Inline) -> str:
    """Why ``inline`` cannot be edited under ``parent``, or ``""``."""
    name = inline.model.__name__
    found = parent_keys(parent, inline.model)
    problem = ""
    if inline.fk and inline.fk not in found:
        problem = f"{name}.{inline.fk} is not a foreign key to {parent.__name__}"
    elif not inline.fk and len(found) != 1:
        problem = f"{name} needs exactly one foreign key to {parent.__name__}, or fk="
    elif not inline.fields:
        problem = f"{name} names no fields"
    elif (
        not isinstance(inline.limit, int)
        or isinstance(inline.limit, bool)
        or not 1 <= inline.limit <= MAX_INLINE_LIMIT
    ):
        problem = f"{name} limit must be 1 to {MAX_INLINE_LIMIT}"
    if problem:
        return problem
    fixed = {inline_key(parent, inline), inline.model.__primary_key__}
    wrong = sorted(set(inline.fields) - (set(inline.model.__columns__) - fixed))
    return f"{name} cannot edit {wrong}" if wrong else ""


ACTION_MARK = "__admin_action__"


def action[F: Callable[..., Any]](
    label: str = "",
    *,
    confirm: ConfirmText[Any] = "",
    notices: Mapping[str, str] = {},
) -> Callable[[F], F]:
    """Declare a bulk action on a ``ModelAdmin`` method.

        @action(confirm="Publish the selected posts?")
        async def publish(self, rows, principal): ...

    ``confirm`` may also be a function of a ``ConfirmContext`` that returns a
    ``Confirmation`` built from the selected rows.

    The name is the function's (``_`` becomes ``-``) and the permission checked
    by ``ModelAdmin.can``; the label defaults to "Publish selected".
    """

    def mark(function: F) -> F:
        setattr(function, ACTION_MARK, (label, confirm, dict(notices)))
        return function

    return mark


class OutOfScope(Exception):
    """A write would leave the rows the principal is allowed to see."""


class ModelAdmin[M: Model]:
    """How one model appears in the admin. Subclass and override what you need.

    * ``queryset`` scopes every list, lookup, update and delete (it is part of
      the SQL statement); ``can`` gates ``view``, ``add``, ``change`` and
      ``delete`` for a model or a row. Row visibility belongs in ``queryset``.
    * ``save`` and ``remove`` are the single places that write, so an
      application can run a domain command there instead of writing around its
      rules. ``assign`` columns are set by the server on creation and are not
      form fields; ``readonly`` columns are shown but never accepted;
      ``exclude`` columns are neither shown nor accepted.
    * After a default write the row must still be inside ``queryset``;
      otherwise the write is rolled back.
    """

    model: type[M]
    slug: ClassVar[str] = ""
    label: ClassVar[str] = ""
    icon: ClassVar[str] = "file-text"
    columns: ClassVar[tuple[str, ...]] = ()
    search: ClassVar[tuple[str, ...]] = ()
    ordering: ClassVar[tuple[str, ...]] = ()
    sort_fields: ClassVar[Mapping[str, str]] = {}
    exclude: ClassVar[tuple[str, ...]] = ()
    # Columns ``display_for`` hides from some callers: no search, sort or filter.
    masked: ClassVar[tuple[str, ...]] = ()
    readonly: ClassVar[tuple[str, ...]] = ()
    blank: ClassVar[tuple[str, ...]] = ()  # text columns that may be saved empty
    autocomplete_fields: ClassVar[tuple[str, ...]] = ()
    inlines: ClassVar[Sequence[Inline]] = ()
    json_fields: ClassVar[tuple[str, ...]] = ()  # JSON columns edited as text
    assign: ClassVar[Mapping[str, Callable[[Any], Any]]] = {}
    badges: ClassVar[Mapping[str, Mapping[Any, Badge | tuple[Any, ...]]]] = {}
    tabs: ClassVar[tuple[Tab | str, ...]] = ()
    filters: ClassVar[tuple[Filter | str, ...]] = ()
    fieldsets: ClassVar[tuple[Fieldset, ...] | Mapping[str, tuple[str, ...]]] = ()
    modified_field: ClassVar[str] = ""
    modified_label: ClassVar[str] = "Last modified"
    per_page: ClassVar[int | None] = None  # the site's ``per_page`` when unset
    show_count: ClassVar[bool | None] = None  # the site's ``show_count`` when unset
    bulk_delete: ClassVar[bool] = True  # offered where ``can(principal, "delete")``
    allow_hard_delete: ClassVar[bool] = False
    export: ClassVar[bool] = False
    bulk_actions: ClassVar[tuple[BulkAction[Any], ...]] = ()
    extra_fields: ClassVar[tuple[Extra, ...]] = ()
    scope: ClassVar[RowScope[Any, Any] | None] = None
    site: Any = None  # the Admin this model admin is registered in

    def __init_subclass__(cls, model: type[M] | None = None, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        generic = generic_model(cls)
        if model is not None and generic is not None and model is not generic:
            raise RegistrationError(
                f"{cls.__name__}: model={model.__name__} contradicts "
                f"ModelAdmin[{generic.__name__}]"
            )
        chosen = model or generic
        if chosen is not None:
            cls.model = chosen  # type: ignore[assignment]

    def __init__(self) -> None:
        declared = tuple(
            BulkAction(
                name.replace("_", "-"),
                label or f"{name.replace('_', ' ').capitalize()} selected",
                confirm or f"{name.replace('_', ' ').capitalize()} the selected rows?",
                getattr(self, name),
                notices,
            )
            for name, (label, confirm, notices) in declared_actions(type(self)).items()
        )
        declared_here = type(self).bulk_actions
        if declared or isinstance(declared_here, tuple):
            self.bulk_actions = (*declared_here, *declared)  # type: ignore[misc]
        self.tab_list: tuple[Tab, ...] = ()  # set by ``normalize`` at registration
        self.fieldset_list: tuple[Fieldset, ...] = ()
        self.filter_specs: tuple[FilterSpec, ...] = ()  # set by ``validate_config``

    def extras(self) -> tuple[Extra, ...]:
        """The form fields that are not columns (``extra_fields`` by default)."""
        return self.extra_fields

    async def extra_initial(self, row: M) -> dict[str, Any]:
        """What the extra fields show for ``row`` on the edit form."""
        return {}

    def queryset(self, principal: Caller[Any]) -> QuerySet[M]:
        query = self.model.all()
        if self.scope is not None:
            return self.scope.apply(query, principal)
        return query

    def active_scope(self, principal: Caller[Any]) -> QuerySet[M]:
        """The override's active scope, narrowed to rows not soft-deleted."""
        query = self.queryset(principal)
        column = self.model.__soft_delete__
        if column is not None:
            query = query.filter(**{f"{column}__isnull": True})
        return query

    def deleted_queryset(self, principal: Caller[Any]) -> QuerySet[M]:
        """Soft-deleted rows within ``queryset``'s scope.

        The implicit live-row filter is dropped and every other filter kept, so
        tenant and ownership scoping carries over. Override to customise.
        """
        column = self.model.__soft_delete__
        if column is None:
            return self.model.only_deleted()
        return self.queryset(principal).deleted_instead()

    def deleted_scope(self, principal: Caller[Any]) -> QuerySet[M]:
        """The override's scope, narrowed to soft-deleted rows unconditionally."""
        column = self.model.__soft_delete__
        if column is None:
            raise RegistrationError("deleted_scope requires a soft-delete model")
        return self.deleted_queryset(principal).filter(**{f"{column}__isnull": False})

    def can(self, principal: Caller[Any], action: str, row: M | None = None) -> bool:
        if self.scope is not None:
            try:
                expected = self.scope.value_for(principal)
            except Forbidden:
                return False
            if (
                row is not None
                and not self.scope.is_relation_path
                and getattr(row, self.scope.column, None) != expected
            ):
                return False
        return True

    def checks_rows(self) -> bool:
        """``can`` is overridden, so which rows a caller may view is decided in
        Python, after the query: counts then cannot come from SQL alone."""
        return type(self).can is not ModelAdmin.can

    async def visible_rows(self, principal: Caller[Any], query: QuerySet[M]) -> list[M]:
        """The rows of ``query`` that ``can(principal, "view", row)`` allows, out of
        the first ``ROW_SCAN_LIMIT`` in the query's stable order."""
        rows = await query.stably_ordered().limit(ROW_SCAN_LIMIT)
        return [row for row in rows if self.can(principal, "view", row)]

    async def visible_count(self, principal: Caller[Any], query: QuerySet[M]) -> int:
        """How many rows of ``query`` ``principal`` may view: a SQL count, or when
        ``can`` is overridden the viewable rows among the first ``ROW_SCAN_LIMIT``,
        so a hidden row is never counted."""
        if not self.checks_rows():
            return await query.acount()
        return len(await self.visible_rows(principal, query))

    def buttons(self, principal: Caller[Any], row: M) -> Sequence[ActionButton]:
        """Buttons on a row's edit page, each a ``POST`` to an ``@site.action``.
        A button checks no permission: return it only to callers who may use
        it."""
        return ()

    def title_of(self, row: M) -> str:
        """A row's name: the first listed column that holds text, as ``display``
        shows it."""
        return self.first_text(row, lambda column: self.display(row, column))

    def title_for(self, principal: Caller[Any], row: M) -> str:
        """The name ``principal`` sees for a row: ``title_of`` when the class
        overrides it, else the first listed column that holds text as
        ``display_for`` shows it."""
        if type(self).title_of is not ModelAdmin.title_of:
            return self.title_of(row)
        return self.first_text(
            row, lambda column: self.display_for(principal, row, column)
        )

    def first_text(self, row: M, shown: Callable[[str], Any]) -> str:
        """The first listed column whose stored value and shown value make a text
        title. A cell shown as ``""`` or ``None`` is skipped; one shown as a
        component, such as a ``Badge``, gives its stored text."""
        for column in self.shown_columns():
            stored = getattr(row, column, None)
            value = shown(column)
            if value is not None and not isinstance(value, str):
                value = stored
            if isinstance(value, str) and value:
                return value
        return f"{type(row).__name__} {getattr(row, self.model.__primary_key__)}"

    def display(self, row: M, column: str) -> Any:
        """The value shown in a list column (return a ``Badge`` or ``Avatar`` for
        richer cells)."""
        if "__" in column:  # a relation column; absent until a list loads it
            return row.__dict__.get(RELATED_VALUES, {}).get(column)
        value = getattr(row, column)
        mapping = self.badges.get(column)
        if mapping is not None and value in mapping:
            return mapping[value]
        return value

    def display_for(self, principal: Caller[Any], row: M, column: str) -> Any:
        """``display`` for one caller: override it to show a value only to those
        who may see it. It covers list cells, badges and row titles, not the
        edit form (``exclude`` keeps a column off it)."""
        return self.display(row, column)

    async def stats(self, principal: Caller[Any]) -> list[Stat]:
        total = await self.visible_count(principal, self.active_scope(principal))
        return [Stat(self.plural(), total, self.icon)]

    async def dashboard_stats(
        self, principal: Caller[Any], request: Request
    ) -> list[Stat]:
        """Dashboard ``Stat`` cards for this model; defaults to ``stats(principal)``."""
        return await self.stats(principal)

    async def check(
        self, values: dict[str, Any], principal: Caller[Any], row: M | None
    ) -> dict[str, str]:
        """Cross-field validation hook: return ``{field: message}`` to refuse."""
        return {}

    async def save(
        self, values: dict[str, Any], principal: Caller[Any], row: M | None = None
    ) -> M:
        key = self.model.__primary_key__
        if row is None:
            made = {**values, **{c: f(principal) for c, f in self.assign.items()}}
            refuse_missing(self.model, made)
            created = await self.model.acreate(**made)
            await self.ensure_visible(created, principal)
            return created
        if not values:
            return row
        scope = self.active_scope(principal).filter(**{key: getattr(row, key)})
        if row.has_save_effects():
            saved = await row.aupdate_within(scope, **values)
            await self.ensure_visible(saved, principal)
            return saved
        async with scope.locked_for_write(getattr(row, key)) as writable:
            found = await writable.aupdate(values)
        if not found:
            raise self.model.NotFound(f"{self.model.__name__} not found")
        await self.ensure_visible(found[0], principal)
        return found[0]

    async def remove(self, row: M, principal: Caller[Any]) -> None:
        key = self.model.__primary_key__
        scope = self.active_scope(principal).filter(**{key: getattr(row, key)})
        async with scope.locked_for_write(getattr(row, key)) as writable:
            gone = await writable.adelete()
        if not gone:
            raise self.model.NotFound(f"{self.model.__name__} not found")

    def delete_confirmation(
        self, context: ConfirmContext[M], /
    ) -> Confirmation | Awaitable[Confirmation | None] | None:
        """The title and text of the page that confirms a delete of
        ``context.rows``: the row of a delete page, or the rows selected for a
        bulk delete. ``None`` (the default) keeps the built-in text."""
        return None

    async def ensure_visible(self, row: M, principal: Caller[Any]) -> None:
        key = self.model.__primary_key__
        query = self.active_scope(principal).filter(**{key: getattr(row, key)})
        if not await query.aexists():
            raise OutOfScope

    def plural(self) -> str:
        return self.label or self.model.__plural__ or f"{self.model.__name__}s"

    def shown_columns(self) -> tuple[str, ...]:
        """The list columns: ``columns``, else the first six that are not
        ``exclude``d (an excluded column is never displayed or sortable)."""
        if self.columns:
            return tuple(c for c in self.columns if c not in self.exclude)
        visible = [c for c in self.model.__columns__ if c not in self.exclude]
        return tuple(visible[:6])

    def default_search(self) -> tuple[str, ...]:
        """The first three shown text columns that are not ``masked``: what a
        search box is expected to look in, without ever reaching a column the
        list does not show."""
        kinds = self.model.__field_types__
        return tuple(
            name
            for name in self.shown_columns()
            if name in kinds
            and kinds[name].kind == "str"
            and name not in self.masked
            and name not in self.model.__encrypted_columns__
            and name not in self.model.__hashed_columns__
        )[:3]

    def skipped(self) -> frozenset[str]:
        return frozenset(self.exclude) | frozenset(self.assign)

    def normalize(self, slug: str) -> None:
        """Fill the defaults the model implies and expand the short forms of
        ``badges``, ``tabs`` and ``fieldsets``."""
        if not self.search:
            self.search = self.default_search()  # type: ignore[misc]
        if not self.modified_field and self.model.__updated_at__:
            self.modified_field = self.model.__updated_at__  # type: ignore[misc]
        managed = tuple(
            column
            for column in (
                self.model.__soft_delete__,
                *(track.changed_at for track in self.model.__status_tracks__),
                *self.model.__hashed_columns__,
            )
            if column is not None and column not in self.exclude
        )
        self.readonly = tuple(dict.fromkeys((*self.readonly, *managed)))  # type: ignore[misc]
        badges = {
            column: {
                value: item if isinstance(item, Badge) else Badge(*item)
                for value, item in mapping.items()
            }
            for column, mapping in self.badges.items()
        }
        self.badges = badges  # type: ignore[misc]
        tabs: list[Tab] = []
        for item in self.tabs:
            tabs.extend(
                tabs_from(slug, item, badges) if isinstance(item, str) else [item]
            )
        self.tab_list = tuple(tabs)
        declared = self.fieldsets
        self.fieldset_list = (
            tuple(Fieldset(title, tuple(fields)) for title, fields in declared.items())
            if isinstance(declared, Mapping)
            else tuple(declared)
        )

    def _validate_scope(self) -> None:
        if self.scope is None:
            return
        if not isinstance(self.scope, RowScope):
            raise RegistrationError(f"{type(self).__name__}.scope must be a RowScope")
        if self.scope.model is not self.model:
            raise RegistrationError(
                f"{type(self).__name__}.scope belongs to "
                f"{self.scope.model.__name__}, not {self.model.__name__}"
            )

    def validate_config(self, slug: str) -> None:
        self.normalize(slug)
        self._validate_scope()
        names = set(self.model.__columns__)
        link_ids = {
            side.ids_name
            for side in getattr(self.model, "__links__", {}).values()
            if side.forward
        }
        for label, used in (
            ("columns", self.columns),
            ("search", self.search),
            ("ordering", [o.lstrip("-") for o in self.ordering]),
            ("exclude", [n for n in self.exclude if n not in link_ids]),
            ("readonly", [n for n in self.readonly if n not in link_ids]),
            ("assign", self.assign),
            ("badges", self.badges),
            ("modified_field", [self.modified_field] if self.modified_field else []),
        ):
            unknown = sorted(set(used) - names)
            if label in ("columns", "search", "ordering"):
                unknown = [n for n in unknown if not self._relation_path(n, label)]
            if unknown:
                raise RegistrationError(
                    f"admin {slug!r}: {label} names unknown columns {unknown}"
                )
        hashed = sorted(set(self.assign) & set(self.model.__hashed_columns__))
        if hashed:
            raise RegistrationError(
                f"admin {slug!r}: assign cannot set the hash columns {hashed}"
            )
        hidden = sorted(set(self.search) & set(self.exclude))
        if hidden:
            raise RegistrationError(
                f"admin {slug!r}: search names excluded columns {hidden}"
            )
        self._validate_bulk_actions(slug)
        self._validate_field_options(slug)
        self._validate_autocomplete_fields(slug)
        self._validate_sort_fields(slug)
        self._validate_masked(slug)
        self._validate_encrypted(slug)
        self._validate_inlines(slug)
        self._validate_tab_filters()
        # listfilters imports this module
        from hinoki.admin.listfilters import resolve_filters  # noqa: PLC0415

        self.filter_specs = resolve_filters(self, slug)
        for fieldset in self.fieldset_list:
            unknown = sorted(set(fieldset.fields) - names - link_ids)
            if unknown:
                raise RegistrationError(
                    f"admin {slug!r}: fieldset {fieldset.title!r} names {unknown}"
                )

    def _relation_path(self, name: str, option: str) -> bool:
        """``name`` is a relation column ``option`` can use: search needs text,
        and an excluded key must not be followed."""
        found = relation_column(self.model, name)
        if found is None or found[0].column in self.exclude:
            return False
        relation, column = found
        return (
            option != "search" or relation.model.__field_types__[column].kind == "str"
        )

    def _validate_inlines(self, slug: str) -> None:
        for inline in self.inlines:
            if problem := inline_problem(self.model, inline):
                raise RegistrationError(f"admin {slug!r}: inlines: {problem}")

    def _validate_autocomplete_fields(self, slug: str) -> None:
        if not self.autocomplete_fields:
            return
        fk_columns = {
            rel.column for rel in self.model.__relations__.values() if rel.forward
        }
        for name in self.autocomplete_fields:
            if name not in fk_columns:
                raise RegistrationError(
                    f"admin {slug!r}: autocomplete_fields names {name!r}, "
                    "which is not a foreign key"
                )

    def validate_autocomplete_targets(
        self, slug: str, models: Mapping[str, ModelAdmin[Any]]
    ) -> None:
        if not self.autocomplete_fields:
            return
        fk_targets = {
            rel.column: rel.model
            for rel in self.model.__relations__.values()
            if rel.forward
        }
        for name in self.autocomplete_fields:
            target = fk_targets[name]
            related = next((e for e in models.values() if e.model is target), None)
            if related is None:
                raise RegistrationError(
                    f"admin {slug!r}: autocomplete_fields {name!r} targets "
                    f"unregistered model {target.__name__}"
                )
            if not related.search:
                raise RegistrationError(
                    f"admin {slug!r}: autocomplete_fields {name!r} target "
                    f"{target.__name__} has no search fields"
                )

    def validate_filter_targets(
        self, slug: str, models: Mapping[str, ModelAdmin[Any]]
    ) -> None:
        """Every relation filter names a registered model that shows its column."""
        # listfilters imports this module
        from hinoki.admin.listfilters import check_targets  # noqa: PLC0415

        check_targets(self, slug, models)

    def _validate_tab_filters(self) -> None:
        for tab in self.tab_list:
            for column in tab.filters:
                relation = "__".join(column.split("__")[:2])
                if not self._relation_path(relation, "filter"):
                    self.model.check_field(column.partition("__")[0])

    def _validate_sort_fields(self, slug: str) -> None:
        if not self.sort_fields:
            return
        shown = set(self.shown_columns())
        own = set(self.model.__columns__)
        for column, target in self.sort_fields.items():
            if column not in shown:
                raise RegistrationError(
                    f"admin {slug!r}: sort_fields names {column!r}, "
                    "which is not a shown column"
                )
            if target not in own and not self._relation_path(target, "sort"):
                raise RegistrationError(
                    f"admin {slug!r}: sort_fields[{column!r}] targets "
                    f"unknown column {target!r}"
                )

    def _tab_columns(self) -> list[str]:
        """The columns the tab filters compare with a value."""
        compared = []
        for tab in self.tab_list:
            for key in tab.filters:
                name, _, op = key.rpartition(SEPARATOR)
                if not name or op not in OPERATORS:
                    name, op = key, "eq"
                if op != "isnull":
                    compared.append(name)
        return compared

    def _validate_encrypted(self, slug: str) -> None:
        """An encrypted column has nothing the database can search or order by."""
        for label, used in (
            ("search", self.search),
            ("ordering", [o.lstrip("-") for o in self.ordering]),
            ("sort_fields", self.sort_fields.values()),
            ("tabs", self._tab_columns()),
        ):
            sealed = sorted(n for n in used if is_encrypted_path(self.model, n))
            if sealed:
                raise RegistrationError(
                    f"admin {slug!r}: {label} names encrypted columns {sealed}"
                )

    def _validate_masked(self, slug: str) -> None:
        """A ``masked`` column must not be reachable by its real value."""
        unknown = sorted(set(self.masked) - set(self.model.__columns__))
        if unknown:
            raise RegistrationError(
                f"admin {slug!r}: masked names unknown columns {unknown}"
            )
        filtered = [
            item if isinstance(item, str) else getattr(item, "field", "")
            for item in self.filters
        ]
        for label, used in (
            ("search", self.search),
            ("sort_fields", (*self.sort_fields, *self.sort_fields.values())),
            ("filters", filtered),
        ):
            exposed = sorted(set(self.masked) & set(used))
            if exposed:
                raise RegistrationError(
                    f"admin {slug!r}: {label} names masked columns {exposed}; "
                    "remove them from one of the two"
                )

    def _validate_field_options(self, slug: str) -> None:
        columns = {f.name: f for f in fields_for(self.model, creating=True)}
        for name in self.blank:
            field = columns.get(name)
            if field is None or field.kind not in TEXT_KINDS or field.nullable:
                raise RegistrationError(
                    f"admin {slug!r}: blank takes text columns that are not "
                    f"nullable, not {name!r}"
                )
        for name in self.json_fields:
            field = columns.get(name)
            if field is None or json_shape(field.python_type) is None:
                raise RegistrationError(
                    f"admin {slug!r}: json_fields takes JsonValue, dict or list "
                    f"columns, not {name!r}"
                )

    def _validate_bulk_actions(self, slug: str) -> None:
        if not isinstance(self.bulk_actions, tuple):
            raise RegistrationError(f"admin {slug!r}: bulk_actions must be a tuple")
        action_names: set[str] = set()
        for action in self.bulk_actions:
            if not isinstance(action, BulkAction):
                raise RegistrationError(
                    f"admin {slug!r}: bulk_actions must contain BulkAction values"
                )
            _validate_bulk_action(action, slug, action_names)


def relation_column(model: type[Model], name: str) -> tuple[Relation, str] | None:
    """The forward relation and its target's column that ``relation__column``
    names, one level deep."""
    head, separator, column = name.partition("__")
    relation = model.__relations__.get(head) if separator else None
    if relation is None or not relation.forward:
        return None
    if column not in relation.model.__columns__:
        return None
    return relation, column


def is_encrypted_path(model: type[Model], name: str) -> bool:
    """Whether ``column`` or ``relation__column`` is encrypted."""
    found = relation_column(model, name)
    model, column = (model, name) if found is None else (found[0].model, found[1])
    return column in model.__encrypted_columns__


def refuse_missing(model: type[Model], values: Mapping[str, Any]) -> None:
    """Refuse a new row that lacks a required column, such as a foreign key the
    form shows read-only: the model could not be built from these values."""
    missing = [
        item.name
        for item in fields(model)  # type: ignore[arg-type]
        if item.init
        and item.default is MISSING
        and item.default_factory is MISSING
        and item.name not in values
    ]
    if missing:
        raise Refusal(f"Cannot create: no value for {', '.join(missing)}.")


def generic_model(cls: type) -> type[Model] | None:
    """The model a class names as ``ModelAdmin[Model]``, if it does."""
    for base in getattr(cls, "__orig_bases__", ()):
        arguments = typing.get_args(base)
        if typing.get_origin(base) is ModelAdmin and arguments:
            found = arguments[0]
            if isinstance(found, type) and issubclass(found, Model):
                return found
    return None


def declared_actions(cls: type) -> dict[str, tuple[str, str, dict[str, str]]]:
    """The methods marked with ``@action``, in definition order, base classes first."""
    found: dict[str, tuple[str, str, dict[str, str]]] = {}
    for klass in reversed(cls.__mro__):
        for name, value in vars(klass).items():
            if hasattr(value, ACTION_MARK):
                found[name] = getattr(value, ACTION_MARK)
    return found


def tabs_from(
    slug: str, column: str, badges: Mapping[str, Mapping[Any, Badge]]
) -> list[Tab]:
    """One tab for each value that ``badges`` names for ``column``."""
    mapping = badges.get(column)
    if not mapping:
        raise RegistrationError(
            f"admin {slug!r}: tabs names {column!r}, which has no entry in badges"
        )
    return [Tab(badge.label, {column: value}) for value, badge in mapping.items()]


def _validate_bulk_action(action: BulkAction[Any], slug: str, names: set[str]) -> None:
    if (
        not isinstance(action.name, str)
        or not _ACTION_NAME.fullmatch(action.name)
        or action.name in RESERVED_ACTIONS
    ):
        raise RegistrationError(
            f"admin {slug!r}: invalid or reserved bulk action name {action.name!r}"
        )
    if action.name in names:
        raise RegistrationError(
            f"admin {slug!r}: duplicate bulk action {action.name!r}"
        )
    names.add(action.name)
    if (
        not isinstance(action.label, str)
        or not action.label.strip()
        or len(action.label) > _MAX_ACTION_LABEL
    ):
        raise RegistrationError(
            f"admin {slug!r}: bulk action {action.name!r} label must contain "
            f"1 to {_MAX_ACTION_LABEL} characters"
        )
    if not callable(action.confirm) and (
        not isinstance(action.confirm, str)
        or not action.confirm.strip()
        or len(action.confirm) > _MAX_ACTION_CONFIRMATION
    ):
        raise RegistrationError(
            f"admin {slug!r}: bulk action {action.name!r} confirmation must "
            f"contain 1 to {_MAX_ACTION_CONFIRMATION} characters"
        )
    if not callable(action.handler):
        raise RegistrationError(
            f"admin {slug!r}: bulk action {action.name!r} handler must be "
            "an async callable"
        )
    async_call = inspect.iscoroutinefunction(
        getattr(type(action.handler), "__call__", None)  # noqa: B004 - detect async callable instances
    )
    if not inspect.iscoroutinefunction(action.handler) and not async_call:
        raise RegistrationError(
            f"admin {slug!r}: bulk action {action.name!r} handler must be "
            "an async callable"
        )
    _validate_bulk_notices(action, slug)


def _validate_bulk_notices(action: BulkAction[Any], slug: str) -> None:
    if not isinstance(action.notices, Mapping):
        raise RegistrationError(
            f"admin {slug!r}: bulk action {action.name!r} notices must be a mapping"
        )
    for code, text in action.notices.items():
        if not _NOTICE_CODE.fullmatch(code) or not isinstance(text, str) or not text:
            raise RegistrationError(
                f"admin {slug!r}: bulk action {action.name!r} notice {code!r} "
                "needs a code of [a-z0-9-] and non-empty text"
            )
