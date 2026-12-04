"""Compare the models with a live schema read by ``orm.introspect``.

Pure comparison over the migration-state shape: it opens no database. The
``HNK-DB-003`` rule reports every difference a model needs; the live columns a
model does not use are returned apart, because an adopted table legitimately
has them.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from hinoki.orm.introspect import Live
from hinoki.orm.migrations import State, family, state_of
from hinoki.orm.model import field_name_problem
from hinoki.sourcenames import visible


@dataclasses.dataclass(frozen=True, slots=True)
class Difference:
    """One thing a model needs and the database does not have."""

    model: Any
    name: str  # the column or index, empty for the table itself
    message: str


def column_differences(model_column: State, live_column: State) -> list[str]:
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
        found.append("has no unique constraint in the database")
    if model_column["references"] != live_column["references"]:
        found.append(
            f"foreign key is {live_column['references']}, "
            f"models say {model_column['references']}"
        )
    return found


def table_differences(
    model: State, live: State, unreadable: dict[str, str] | None = None
) -> list[tuple[str, str]]:
    """``(column or index, message)`` for what the live table lacks.

    ``unreadable`` maps the live columns whose type has no state type to their
    SQL type: such a column exists, so it is never reported as missing.
    """
    differences: list[tuple[str, str]] = []
    for name, column in model["columns"].items():
        if name not in live["columns"]:
            sql_type = (unreadable or {}).get(name)
            differences.append(
                (name, "is missing in the database")
                if sql_type is None
                else (
                    name,
                    f"exists with database type {visible(sql_type)}, which "
                    f"check --live cannot compare (models say {column['type']})",
                )
            )
            continue
        differences.extend(
            (name, text) for text in column_differences(column, live["columns"][name])
        )
    for key, label in (("unique", "unique group"), ("indexes", "index")):
        have = {tuple(group) for group in live[key]}
        # An index a unique group or key already provides is not missing.
        if key == "indexes":
            have |= {tuple(group) for group in live["unique"]}
        differences.extend(
            (", ".join(group), f"{label} ({', '.join(group)}) is missing")
            for group in model[key]
            if tuple(group) not in have
        )
    return differences


def differences(models: list[Any], live: Live) -> list[Difference]:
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
                wanted[table], present, live.unsupported.get(table)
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
