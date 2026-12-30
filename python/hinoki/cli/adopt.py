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
from hinoki.orm import Model
from hinoki.orm.drift import ADOPT_REMEDY, differences, unusable_columns, unused_columns
from hinoki.project import ProjectError, ProjectManifest
from hinoki.rules import Diagnostic, MatchLiveSchema, Status, where
from hinoki.utils import utc_today
from hinoki.waivers import NAME, WaiverError, apply_waivers, load_waivers, read_waivers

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
    adopt.add_argument("--waivers", help=f"waiver file (default: project {NAME})")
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


def check_adopt_drift(
    diagnostics: list[Diagnostic], path: str | None, root: Path
) -> list[Diagnostic]:
    try:
        waivers = read_waivers(path) if path is not None else load_waivers(root / NAME)
    except WaiverError as error:
        raise MigrationError(str(error)) from error
    checked = apply_waivers(diagnostics, waivers, utc_today())
    missing = [
        finding.message for finding in checked if finding.status == Status.VIOLATED
    ]
    if missing:
        raise MigrationError(
            "the database lacks what the models need:\n  " + "\n  ".join(missing)
        )
    return [finding for finding in checked if finding.status == Status.WAIVED]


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
    rule = MatchLiveSchema()
    diagnostics = [
        rule.diagnostic(
            found.message,
            where(found.model),
            subject=found.subject if found.name else "",
        )
        for found in differences(models, live, ADOPT_REMEDY)
    ]
    waived = check_adopt_drift(diagnostics, args.waivers, manifest.root)
    result = plan_project(args, manifest, dialect=dialect, baseline=True)
    report(args, manifest, sorted(result.state["tables"]), result.path)
    for finding in waived:
        print(f"waived: {finding.message}: {finding.waiver}", file=sys.stderr)
    for name in unchecked_constraints(models):
        print(f"note: check constraint {name} is not compared", file=sys.stderr)
    for extra in unused_columns(models, live):
        print(f"note: live column {extra} is not used by the models", file=sys.stderr)
    for extra in unusable_columns(models, live):
        print(f"note: live column {extra}; it is left to the database", file=sys.stderr)
    return 0


def unchecked_constraints(models: list[type[Model]]) -> list[str]:
    """``table.name`` of every ``@db.check``: the live schema read holds no
    check constraints, so the baseline records them unverified."""
    return [f"{m.__table__}.{rule[0]}" for m in models for rule in m.__checks__]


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
