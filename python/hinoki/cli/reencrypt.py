"""``hinoki db reencrypt``: move stored values to the first keys.

Starts the application's modules, so the database and its key rings come from
its settings, and runs ``areencrypt()`` for every model with encrypted columns.
``on_startup`` and ``on_shutdown`` do not run.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence

from hinoki.app import Hinoki
from hinoki.cli.check import build_app
from hinoki.cli.mailqueue import started
from hinoki.cli.shell import _target_and_models
from hinoki.db import Database
from hinoki.orm import Model
from hinoki.orm.migrations import models_of


def add_arguments(
    actions: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    sub = actions.add_parser(
        "reencrypt",
        help="move encrypted columns and lookup hashes to the first keys",
        description="Rewrite every row that is not on the first encryption or "
        "hash key, and fill missing hashes. Run it until every model says 0.",
    )
    sub.add_argument("target", nargs="?", help="module:app (default: project app)")
    sub.add_argument(
        "--models", action="append", help="model module; repeat to select more"
    )
    sub.add_argument("--batch-size", type=int, default=500)


def _label(model: type[Model]) -> str:
    return f"{model.__name__} ({model.__table__})"


async def _move(app: Hinoki, models: Sequence[type[Model]], batch_size: int) -> int:
    async with started(app, hooks=False) as ctx:
        if ctx.find(Database) is None:
            print("error: the application installs no database", file=sys.stderr)
            return 2
        status = 0
        for model in models:
            try:
                moved = await model.areencrypt(batch_size=batch_size)
            except Exception as error:  # the other models are still moved
                print(f"error: {_label(model)}: {error}", file=sys.stderr)
                status = 1
            else:
                print(f"{_label(model)}: {moved} row(s) moved")
        return status


def _encrypted_models(modules: Sequence[str]) -> list[type[Model]]:
    """The models of ``modules`` with encrypted columns, each once. Unlike the
    shell's namespace, two apps may give a model the same name."""
    found: dict[type[Model], None] = {}
    for module in modules:
        try:
            models = models_of(module)
        except Exception as error:
            raise ValueError(f"cannot load model module {module!r}: {error}") from None
        found.update(dict.fromkeys(m for m in models if m.__encrypted_columns__))
    return list(found)


def _load(args: argparse.Namespace) -> tuple[Hinoki, list[type[Model]]]:
    """The application and its models with encrypted columns."""
    if args.batch_size < 1:
        raise ValueError("--batch-size must be at least 1")
    target, modules = _target_and_models(args.target, args.models)
    if not modules:
        raise ValueError("pass --models outside a project")
    models = _encrypted_models(modules)
    return build_app(target), models


def run(args: argparse.Namespace) -> int:
    try:
        app, models = _load(args)
        if not models:
            print("no model has encrypted columns")
            return 0
        return asyncio.run(_move(app, models, args.batch_size))
    except KeyboardInterrupt:
        print("cancelled; run it again to go on", file=sys.stderr)
    except Exception as error:
        print(f"error: {error}", file=sys.stderr)
    return 2
