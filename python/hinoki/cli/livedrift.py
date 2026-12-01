"""``hinoki check --live``: compare the models with the live database.

Opt-in because it opens a database; plain ``check`` never does. Reports rule
``HNK-DB-003`` (models match the live schema) for every difference the models
need: a missing table or column, a different type, nullability, key, foreign
key or index. Live columns and indexes the models do not use are returned
separately and never fail the check: an adopted table legitimately has them.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from typing import Any

from hinoki.cli.db import introspect
from hinoki.cli.migrations import manifest_for, migration_database
from hinoki.db import DatabaseError
from hinoki.errors import MigrationError
from hinoki.orm.introspect import Live
from hinoki.orm.migrations import State, family, state_of
from hinoki.project import ProjectError
from hinoki.rules import (
    Diagnostic,
    Phase,
    Severity,
    declared_models,
    where,
)

RULE_ID = "HNK-DB-003"
EXPLANATION = (
    "The models say how the tables look; a live database that differs makes "
    "queries fail at run time instead of at review."
)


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
    model: State, live: State
) -> tuple[list[tuple[str, str]], list[str]]:
    """``(column or index, message)`` differences and unused live things."""
    differences: list[tuple[str, str]] = []
    for name, column in model["columns"].items():
        if name not in live["columns"]:
            differences.append((name, "is missing in the database"))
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
    extras = [name for name in live["columns"] if name not in model["columns"]]
    return differences, extras


def drift(models: list[Any], live: Live) -> tuple[list[Diagnostic], list[str]]:
    """Diagnostics for what the models need, and ``table.column`` extras."""
    wanted: State = state_of(models)["tables"]
    diagnostics: list[Diagnostic] = []
    extras: list[str] = []
    for model in models:
        table = model.__table__
        subject = f"{model.__module__}.{model.__qualname__}"
        found = live.state["tables"].get(table)
        if found is None:
            diagnostics.append(
                _diagnostic(
                    model,
                    subject,
                    f"table {table!r} is missing in the database",
                )
            )
            continue
        differences, unused = table_differences(wanted[table], found)
        extras.extend(f"{table}.{name}" for name in unused)
        diagnostics.extend(
            _diagnostic(model, f"{subject}.{name}", f"{table}.{name} {message}")
            for name, message in differences
        )
    return diagnostics, sorted(extras)


def _diagnostic(model: Any, subject: str, message: str) -> Diagnostic:
    return Diagnostic(
        RULE_ID,
        Severity.ERROR,
        Phase.STARTUP,
        message,
        where(model),
        EXPLANATION,
        subject=subject,
        fix="change the model or migrate the database so both agree",
    )


def current_models(models: list[Any]) -> list[Any]:
    """Drop a class its module no longer holds (a reloaded module leaves the
    old classes registered, claiming the same tables)."""
    tables = [model.__table__ for model in models]
    return [
        model
        for model in models
        if tables.count(model.__table__) == 1
        or getattr(sys.modules.get(model.__module__), model.__name__, None) is model
    ]


def live_drift(
    args: argparse.Namespace, packages: tuple[str, ...]
) -> tuple[list[Diagnostic], list[str]]:
    """Run the drift check for the project's models against ``--database``."""
    models = [
        model
        for model in current_models(declared_models("*"))
        if any(
            model.__module__ == package or model.__module__.startswith(f"{package}.")
            for package in packages
        )
    ]
    if not models:
        return [], []
    try:
        target = migration_database(args, manifest_for(_no_app(args)))
        tables = {model.__table__ for model in models}
        live = asyncio.run(introspect(target.url, tables, "public", strict=False))
        return drift(models, live)
    except (ProjectError, MigrationError, DatabaseError) as error:
        raise ValueError(str(error)) from None


def _no_app(args: argparse.Namespace) -> argparse.Namespace:
    return argparse.Namespace(**{**vars(args), "app": None, "dir": None})
