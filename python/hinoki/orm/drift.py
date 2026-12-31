"""Compare the models with a live schema read by ``orm.introspect``.

Pure comparison over the migration-state shape: it opens no database. The
``HNK-DB-003`` rule reports every difference a model needs; the live columns a
model does not use are returned apart, because an adopted table legitimately
has them. ``default_findings`` is the ``HNK-DB-004`` comparison: who supplies a
value the model writes on every insert.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Iterator
from typing import Any

from hinoki.orm.introspect import GENERATED_BY_DATABASE, PARTIAL_INDEX_NOTE, Live
from hinoki.orm.migrations import State, family, state_of
from hinoki.orm.model import field_name_problem
from hinoki.sourcenames import visible


@dataclasses.dataclass(frozen=True, slots=True)
class Difference:
    """One thing a model needs and the database does not have."""

    model: Any
    name: str  # the column or index, empty for the table itself
    message: str

    @property
    def subject(self) -> str:
        model = f"{self.model.__module__}.{self.model.__qualname__}"
        return f"{model}.{self.name}" if self.name else model


_REMEDY = (
    "plan and apply a migration that creates it (hinoki migrations plan), or "
    "remove the declaration ({}) if the database should not have it"
)
# `migrations adopt` records no migration for the app yet, so `migrations plan`
# would create the whole table: it gets its own tail.
ADOPT_REMEDY = (
    "remove the declaration ({}) so adopt can run, then restore it and run "
    "hinoki migrations plan and apply, or create it in the database first"
)
PARTIAL_NOTE = (
    " (the table has partial or expression indexes that check --live does not compare)"
)


def _same_type(model_type: str, live_type: str, dialect: str) -> bool:
    """Whether the live type holds what the model type does. On SQLite a text
    column is accepted for a ``timestamptz`` field: SQLite has no timestamp type,
    so a legacy ``text`` column is how such a value is stored, and the models read
    it as UTC (see ``Model`` datetime fields)."""
    if dialect == "sqlite" and model_type == "numeric":
        return family(live_type) == "text"
    if dialect == "sqlite" and model_type == "jsonb" and family(live_type) == "text":
        return True
    if family(model_type) == family(live_type):
        # Sealed and long text does not fit a bounded column.
        return not (model_type == "longtext" and live_type.startswith("varchar"))
    return dialect == "sqlite" and model_type == "timestamptz" and live_type == "text"


def column_differences(
    model_column: State,
    live_column: State,
    remedy: str = _REMEDY,
    dialect: str = "",
) -> list[str]:
    """What the live column lacks or does differently, in words."""
    found: list[str] = []
    if not _same_type(model_column["type"], live_column["type"], dialect):
        found.append(
            f"type is {live_column['type']}, models say {model_column['type']}"
        )
        if dialect == "sqlite" and model_column["type"] == "numeric":
            found[-1] += " (Decimal requires SQLite TEXT affinity for exact storage)"
    if model_column["nullable"] != live_column["nullable"]:
        found.append(
            "is nullable in the database"
            if live_column["nullable"]
            else "is NOT NULL in the database but nullable in the models"
        )
    if model_column["primary_key"] != live_column["primary_key"]:
        found.append("primary key differs")
    if model_column["unique"] and not (
        live_column["unique"] or live_column["primary_key"]
    ):
        found.append(
            "has no unique constraint in the database: "
            + remedy.format("field(unique=True)")
        )
    if model_column["references"] != live_column["references"]:
        found.append(
            f"foreign key is {live_column['references']}, "
            f"models say {model_column['references']}"
        )
    return found


def _column_findings(
    model: State,
    live: State,
    unreadable: dict[str, str],
    remedy: str,
    dialect: str,
) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for name, column in model["columns"].items():
        if name in live["columns"]:
            found.extend(
                (name, text)
                for text in column_differences(
                    column, live["columns"][name], remedy, dialect
                )
            )
        elif name in unreadable:
            found.append(
                (
                    name,
                    f"exists with database type {visible(unreadable[name])}, which "
                    f"check --live cannot compare (models say {column['type']})",
                )
            )
        else:
            found.append((name, "is missing in the database"))
    return found


def _declared_by(key: str, group: list[str]) -> str:
    """The declarations that can produce this model index or unique group."""
    if key == "unique":
        return "@db.unique"
    return "@db.indexed or field(index=True)" if len(group) == 1 else "@db.indexed"


def _group_findings(
    model: State, live: State, note: str, remedy: str
) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    # A single-column unique index and the primary key are stored as column
    # flags: they also serve a plain one-column index.
    single = {
        (name,)
        for name, column in live["columns"].items()
        if column["unique"] or column["primary_key"]
    }
    for key, label in (("unique", "unique group"), ("indexes", "index")):
        have = {tuple(group) for group in live[key]}
        if key == "indexes":
            have |= {tuple(group) for group in live["unique"]} | single
        found.extend(
            (
                ", ".join(group),
                f"{label} ({', '.join(group)}) is declared on the model but "
                "missing in the database: "
                f"{remedy.format(_declared_by(key, group))}{note}",
            )
            for group in model[key]
            if tuple(group) not in have
        )
    return found


def table_differences(
    model: State,
    live: State,
    unreadable: dict[str, str] | None = None,
    partial: bool = False,
    remedy: str = _REMEDY,
    dialect: str = "",
) -> list[tuple[str, str]]:
    """``(column or index, message)`` for what the live table lacks.

        ``unreadable`` maps the live columns whose type has no state type to their
        SQL type: such a column exists, so it is never reported as missing.
        ``partial`` says the table has partial or expression indexes that were
        skipped: the index messages then say so. ``remedy`` is the message tail, with
    one ``{}`` for the declaration to remove.
    """
    found = _column_findings(model, live, unreadable or {}, remedy, dialect)
    found.extend(_group_findings(model, live, PARTIAL_NOTE if partial else "", remedy))
    return found


def differences(
    models: list[Any], live: Live, remedy: str = _REMEDY
) -> list[Difference]:
    """Every difference the ``models`` need, table by table."""
    wanted: State = state_of(models)["tables"]
    found: list[Difference] = []
    for model in models:
        table = model.__table__
        present = live.state["tables"].get(table)
        if present is None:
            found.append(
                Difference(model, "", f"table {table!r} is missing in the database")
            )
            continue
        found.extend(
            Difference(model, name, f"{table}.{name} {message}")
            for name, message in table_differences(
                wanted[table],
                present,
                live.unsupported.get(table),
                PARTIAL_INDEX_NOTE in live.notes.get(table, ()),
                remedy,
                live.dialect,
            )
        )
    return found


GENERATED_WHY = "generated by the database"


def _database_generated(live: Live, table: str) -> set[str]:
    """The columns of ``table`` the database fills and refuses a value for."""
    return {
        name
        for name, how in live.generated.get(table, {}).items()
        if how in GENERATED_BY_DATABASE
    }


def unused_columns(models: list[Any], live: Live) -> list[str]:
    """``table.column`` of the live columns the models do not use, sorted."""
    wanted: State = state_of(models)["tables"]
    extras: list[str] = []
    for model in models:
        table = model.__table__
        present = live.state["tables"].get(table)
        if present is not None:
            extras.extend(
                visible(f"{table}.{name}")
                for name in present["columns"]
                if name not in wanted[table]["columns"]
                and not field_name_problem(name)
                and name not in _database_generated(live, table)
            )
    return sorted(extras)


def unusable_columns(models: list[Any], live: Live) -> list[str]:
    """``table.column cannot be a model field (why)`` for each live column whose
    name no model can declare (the model rule, not the stricter source rule),
    sorted. They are left to the database, never a violation."""
    wanted: State = state_of(models)["tables"]
    notes: list[str] = []
    for table in {model.__table__ for model in models}:
        declared = wanted[table]["columns"]
        generated = _database_generated(live, table)
        for name in live.names.get(table, {}).keys() | generated:
            why = field_name_problem(name) or (
                GENERATED_WHY if name in generated else ""
            )
            if why and name not in declared:
                notes.append(visible(f"{table}.{name} cannot be a model field ({why})"))
    return sorted(notes)


IDENTITY_BY_DEFAULT = "generated by default as identity"
# ``DEFAULT NULL`` is no default: SQLite reports ``NULL``, PostgreSQL keeps a
# cast such as ``NULL::character varying``.
NULL_DEFAULT = re.compile(r"\(*\s*null\s*\)*\s*(::.*)?", re.IGNORECASE | re.DOTALL)
KEY_TYPES = frozenset({"uuid", "bigint"})  # the primary keys row 4 names


@dataclasses.dataclass(frozen=True, slots=True)
class _Column:
    """One model column next to the live column of the same name."""

    model: Any
    table: str
    name: str
    live_default: str | None
    generated: str | None
    nullable: bool
    state_type: str
    app_default: bool  # the field has default= or default_factory=
    default_none: bool  # the field says default=None

    @property
    def label(self) -> str:
        return f"{self.table}.{self.name}"

    @property
    def database_default(self) -> str | None:
        """The text of the database default, or ``None`` when it has none."""
        if self.live_default is not None and not NULL_DEFAULT.fullmatch(
            self.live_default.strip()
        ):
            return visible(self.live_default)
        return IDENTITY_BY_DEFAULT if self.generated == "identity by default" else None

    @property
    def key(self) -> bool:
        return bool(self.name == self.model.__primary_key__)

    @property
    def managed(self) -> bool:
        """The model's ``updated_at`` or a status track's ``changed_at``."""
        return self.name == self.model.__updated_at__ or any(
            track.changed_at == self.name for track in self.model.__status_tracks__
        )


def _generated_finding(column: _Column) -> str | None:
    if column.generated in GENERATED_BY_DATABASE:
        return (
            f"{column.label} is generated by the database and refuses the value "
            "Hinoki writes on every insert; this table cannot be written through "
            "the model"
        )
    return None


def _unused_default_finding(column: _Column) -> str | None:
    if column.app_default or column.database_default is None:
        return None
    return (
        f"{column.label} has database default {column.database_default}, which "
        "Hinoki never uses (it writes every column): declare default_factory=... "
        f"on the field, or pass {column.name} on every create"
    )


def _null_over_default_finding(column: _Column) -> str | None:
    if not (column.default_none and column.nullable) or not column.database_default:
        return None
    return (
        f"{column.label}: Hinoki writes NULL where the database default "
        f"{column.database_default} applied; declare the default on the field"
    )


def _required_finding(column: _Column) -> str | None:
    """A key or managed timestamp with no default anywhere: every create must
    pass it. A text key is usually natural, so only uuid and bigint keys count."""
    if column.app_default or column.nullable or column.generated is not None:
        return None
    if column.database_default is not None:
        return None
    if not (column.managed or (column.key and column.state_type in KEY_TYPES)):
        return None
    return (
        f"{column.label} has no default in the database or the model: every "
        f"create must pass {column.name}; declare pk(default_factory=...) / "
        "field(default_factory=utc_now)"
    )


def _sequence_finding(column: _Column) -> str | None:
    """An application default on a key the database numbers: Hinoki's ids do
    not advance the sequence, so other writers collide later."""
    sequence = "nextval(" in (column.live_default or "").lower()
    if not (column.app_default and column.key and column.state_type == "bigint"):
        return None
    if not (sequence or column.generated == "identity by default"):
        return None
    return (
        f"{column.label} has an application default and the database default "
        f"{column.database_default}: the database sequence is never advanced by "
        "Hinoki inserts; other writers to this table can collide"
    )


_ROWS: tuple[Callable[[_Column], str | None], ...] = (
    _generated_finding,
    _unused_default_finding,
    _null_over_default_finding,
    _required_finding,
    _sequence_finding,
)


def _columns(model: Any, live: Live) -> Iterator[_Column]:
    table = model.__table__
    state = live.state["tables"].get(table)
    if state is None:
        return
    defaults = live.defaults.get(table, {})
    generated = live.generated.get(table, {})
    for field in dataclasses.fields(model):
        known = state["columns"].get(field.name)
        if known is None and field.name not in defaults | generated:
            continue
        yield _Column(
            model,
            table,
            field.name,
            defaults.get(field.name),
            generated.get(field.name),
            known["nullable"] if known else True,
            known["type"] if known else "",
            field.default is not dataclasses.MISSING
            or field.default_factory is not dataclasses.MISSING,
            field.default is None,
        )


def default_findings(models: list[Any], live: Live) -> list[Difference]:
    """Where the database fills a value Hinoki writes anyway, or nobody does.

    Hinoki sends every column on every insert, so a database default is never
    used. Read from the dataclass fields (``default`` / ``default_factory``),
    not from the migration state, which holds neither.
    """
    return [
        Difference(model, column.name, message)
        for model in models
        for column in _columns(model, live)
        if (message := _first(column)) is not None
    ]


def _first(column: _Column) -> str | None:
    """The first row that applies to ``column``: one finding per column, the
    generated-column refusal before the others."""
    return next((message for row in _ROWS if (message := row(column))), None)
