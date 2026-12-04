"""``hinoki check --live``: read the live database for ``HNK-DB-003`` and 004.

Opt-in because it opens a database; plain ``check`` never does. This module
only reads the live schema of the tables the project's models name and hands it
to the rule (``rules.MatchLiveSchema``), so a drift is reported, waived and
listed like any other rule. The same read serves ``HNK-DB-004``
(``rules.MatchLiveDefaults``), which ``--live`` never enables by itself: the
project lists it. Live columns the models do not use are returned by
``orm.drift.unused_columns`` and never fail the check: an adopted table
legitimately has them.
"""

from __future__ import annotations

import argparse
import asyncio

from hinoki.cli.db import introspect
from hinoki.cli.migrations import manifest_for, migration_database
from hinoki.db import DatabaseError
from hinoki.errors import MigrationError
from hinoki.orm.introspect import Live
from hinoki.project import ProjectError
from hinoki.rules import MatchLiveSchema, Project, RuleSet, project_models


def with_live_rule(rules: RuleSet) -> RuleSet:
    """``--live`` enables ``HNK-DB-003`` when the rule set does not list it."""
    if any(rule.id == MatchLiveSchema.id for rule in rules.rules):
        return rules
    return RuleSet(*rules.rules, MatchLiveSchema())


def read_live(args: argparse.Namespace, project: Project) -> Live | None:
    """The live schema of the project's tables, or ``None`` without a model."""
    models = project_models(project)
    if not models:
        return None
    try:
        target = migration_database(args, manifest_for(_no_app(args)))
        tables = {model.__table__ for model in models}
        return asyncio.run(introspect(target.url, tables, "public", strict=False))
    except (ProjectError, MigrationError, DatabaseError) as error:
        raise ValueError(str(error)) from None


def _no_app(args: argparse.Namespace) -> argparse.Namespace:
    return argparse.Namespace(**{**vars(args), "app": None, "dir": None})
