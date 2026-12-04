"""Compare the models with a live schema read by ``orm.introspect``.

Pure comparison over the migration-state shape: it opens no database. The
``HNK-DB-003`` rule reports every difference a model needs; the live columns a
model does not use are returned apart, because an adopted table legitimately
has them.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from hinoki.orm.introspect import PARTIAL_INDEX_NOTE, Live
from hinoki.orm.migrations import State, family, state_of
from hinoki.orm.model import field_name_problem
from hinoki.sourcenames import visible


@dataclasses.dataclass(frozen=True, slots=True)
class Difference:
    """One thing a model needs and the database does not have."""

    model: Any
    name: str  # the column or index, empty for the table itself
    message: str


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


def column_differences(
    model_column: State, live_column: State, remedy: str = _REMEDY
) -> list[str]:
    """What the live column lacks or does differently, in words."""
    found: list[str] = []
    if family(model_column["type"]) != family(live_column["type"]):
        found.append(
            f"type is {live_column['type']}, models say {model_column['type']}"
        )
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
    model: State, live: State, unreadable: dict[str, str], remedy: str
) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for name, column in model["columns"].items():
        if name in live["columns"]:
            found.extend(
                (name, text)
                for text in column_differences(column, live["columns"][name], remedy)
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
) -> list[tuple[str, str]]:
    """``(column or index, message)`` for what the live table lacks.

        ``unreadable`` maps the live columns whose type has no state type to their
        SQL type: such a column exists, so it is never reported as missing.
        ``partial`` says the table has partial or expression indexes that were
        skipped: the index messages then say so. ``remedy`` is the message tail, with
    one ``{}`` for the declaration to remove.
    """
    found = _column_findings(model, live, unreadable or {}, remedy)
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
            )
        )
    return found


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
                if name not in wanted[table]["columns"] and not field_name_problem(name)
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
        for name in live.names.get(table, {}):
            why = field_name_problem(name)
            if why and name not in declared:
                notes.append(visible(f"{table}.{name} cannot be a model field ({why})"))
    return sorted(notes)
