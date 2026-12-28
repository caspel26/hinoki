"""``hinoki db``: ``introspect`` (here) and ``reencrypt``.

``introspect`` is read-only: it runs ``SELECT`` statements only, never creates a
table (not even the migration ledger) and prints the same source for the same
schema.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from hinoki.cli import reencrypt
from hinoki.cli.migrations import (
    URL_VARIABLE,
    DatabaseResolutionError,
    manifest_for,
    migration_database,
    redacted_url,
)
from hinoki.db import Database, DatabaseError
from hinoki.errors import MigrationError
from hinoki.orm.introspect import Live, ReadOnlySqlite, build_live, read_schema
from hinoki.orm.modelsource import render_models
from hinoki.project import ProjectError

SQLITE_PREFIX = "sqlite://"


def add_arguments(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    group = commands.add_parser(
        "db",
        help="introspect a database into models, or move rows to new keys",
        description="Tools for the data of an application's database.",
    )
    actions = group.add_subparsers(dest="action", required=True)
    intro = actions.add_parser(
        "introspect",
        help="print model source for the tables of a live database",
        description="Read tables, keys, indexes and foreign keys and print Hinoki "
        "models. Nothing is written to the database.",
    )
    intro.add_argument(
        "--database",
        help=f"connection URL (default: {URL_VARIABLE}, the app's database "
        "setting, then local SQLite)",
    )
    intro.add_argument("--tables", help="comma-separated table names (default: all)")
    intro.add_argument("--schema", default="public", help="PostgreSQL schema")
    intro.add_argument("--output", help="write the source to this file")
    reencrypt.add_arguments(actions)


async def introspect(
    url: str, tables: set[str] | None, schema: str, *, strict: bool = True
) -> Live:
    """The live schema behind ``url``; a missing SQLite file is an error, not a
    new empty database."""
    if url.startswith(SQLITE_PREFIX):
        location = url.removeprefix(SQLITE_PREFIX).partition("?")[0]
        if location not in {"", ":memory:"} and not Path(location).is_file():
            raise MigrationError(f"SQLite database not found: {location}")
    if url.startswith(SQLITE_PREFIX):
        reader: ReadOnlySqlite | Database = ReadOnlySqlite(
            url.removeprefix(SQLITE_PREFIX).partition("?")[0]
        )
    else:
        reader = await Database.connect(url)
    try:
        raw = await read_schema(reader, schema, tables)
    finally:
        reader.close()
    missing = sorted((tables or set()) - set(raw.tables) - skipped_names(raw.skipped))
    if missing and strict:
        raise MigrationError(f"no such table: {', '.join(missing)}")
    return build_live(raw, tables)


def skipped_names(skipped: list[str]) -> set[str]:
    return {entry.partition(":")[0] for entry in skipped}


def run(args: argparse.Namespace) -> int:
    return reencrypt.run(args) if args.action == "reencrypt" else _introspect(args)


def _introspect(args: argparse.Namespace) -> int:
    try:
        manifest = manifest_for(_with_app(args))
        target = migration_database(args, manifest)
        tables = (
            {name.strip() for name in args.tables.split(",") if name.strip()}
            if args.tables
            else None
        )
        live = asyncio.run(introspect(target.url, tables, args.schema))
    except (ProjectError, DatabaseResolutionError, MigrationError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except DatabaseError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    source = render_models(live, redacted_url(target.url))
    if args.output:
        try:
            Path(args.output).write_text(source, encoding="utf-8")
        except OSError as error:
            print(f"error: cannot write {args.output}: {error}", file=sys.stderr)
            return 2
        print(f"wrote {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(source)
    for entry in live.skipped:
        print(f"skipped {entry}", file=sys.stderr)
    return 0


def _with_app(args: argparse.Namespace) -> argparse.Namespace:
    """``manifest_for`` reads ``app`` and ``dir``; this command has neither."""
    values = {**vars(args), "app": None, "dir": None}
    return argparse.Namespace(**values)
