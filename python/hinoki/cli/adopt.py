"""``hinoki migrations adopt``: record a live schema as the baseline migration.

Reads the database (``SELECT`` only, a read-only SQLite handle, never the
migration ledger) to confirm it has what the app's models need, then writes a
first migration whose state is the models' state and whose SQL is empty. No
table is created, altered or locked; ``migrations apply`` later records the
baseline in the ledger like any other migration.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
from pathlib import Path
from typing import Any

from hinoki.cli.db import introspect
from hinoki.cli.migrations import (
    database_dialect,
    manifest_for,
    migration_database,
    plan_project,
)
from hinoki.errors import MigrationError
from hinoki.orm.drift import ADOPT_REMEDY, differences, unusable_columns, unused_columns
from hinoki.project import ProjectError, ProjectManifest

SUPPORTED = {"postgres", "sqlite"}


def add_arguments(
    actions: argparse._SubParsersAction[argparse.ArgumentParser],
    database_help: str,
) -> None:
    adopt = actions.add_parser(
        "adopt",
        help="record an existing database as the baseline migration of an app",
        description="Write a first migration with the models' state and no SQL, "
        "so `plan` stops proposing to create tables that already exist. The "
        "database is only read.",
    )
    adopt.add_argument("app_name", nargs="?", help="project app to adopt")
    adopt.add_argument("--app", help="project app to adopt (same as the argument)")
    adopt.add_argument("--database", help=database_help)
    adopt.add_argument("--schema", default="public", help="PostgreSQL schema")
    adopt.add_argument("--name", help="migration slug (default: adopted)")
    adopt.add_argument(
        "--dry-run", action="store_true", help="print the baseline, write nothing"
    )


def with_bridges(models: list[Any]) -> list[Any]:
    """The models and the bridge models generated for their many-to-many fields."""
    return list(
        dict.fromkeys(
            found for model in models for found in (model, *model.__bridges__)
        )
    )


def run_adopt(args: argparse.Namespace) -> int:
    """Check the live database against the app's models, then write the baseline."""
    manifest = manifest_for(args)
    if manifest is None:
        raise ProjectError("adopt needs a project with a hinoki.toml")
    target = migration_database(args, manifest)
    dialect = database_dialect(target.url)
    if dialect not in SUPPORTED:
        raise MigrationError(
            "adopt reads PostgreSQL and SQLite databases; MySQL and MariaDB "
            "are not supported"
        )
    models = with_bridges(manifest.all_models()[manifest.app(args.app).name])
    live = asyncio.run(
        introspect(
            target.url, {model.__table__ for model in models}, args.schema, strict=False
        )
    )
    missing = differences(models, live, ADOPT_REMEDY)
    if missing:
        raise MigrationError(
            "the database lacks what the models need:\n  "
            + "\n  ".join(found.message for found in missing)
        )
    result = plan_project(args, manifest, dialect=dialect, baseline=True)
    report(args, manifest, sorted(result.state["tables"]), result.path)
    for extra in unused_columns(models, live):
        print(f"note: live column {extra} is not used by the models", file=sys.stderr)
    for extra in unusable_columns(models, live):
        print(f"note: live column {extra}; it is left to the database", file=sys.stderr)
    return 0


def report(
    args: argparse.Namespace,
    manifest: ProjectManifest,
    tables: list[str],
    path: Any,
) -> None:
    app = manifest.app(args.app).name
    if path is None:
        path = (
            manifest.migration_directories()[app] / f"0001-{args.name or 'adopted'}.sql"
        )
    verb = "would write" if args.dry_run else "wrote"
    with contextlib.suppress(ValueError):  # outside the working directory
        path = Path(path).relative_to(Path.cwd())
    print(f"{verb} the baseline of {app}: {path}")
    print(f"  adopted tables: {', '.join(tables)}")
    print("  no SQL runs; `hinoki migrations apply` records it in the ledger")
