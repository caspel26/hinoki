"""``hinoki worker [TARGET]``: run background jobs sharing the app lifespan."""

from __future__ import annotations

import argparse
import asyncio
import sys
from typing import Any

from hinoki.app import Hinoki
from hinoki.db import Database
from hinoki.jobs import DatabaseJobBackend, JobBackend, JobRegistry, JobWorker
from hinoki.modules import ModuleContext
from hinoki.orm.context import database_var
from hinoki.runtime.executor import SyncExecutor
from hinoki.runtime.lifespan import Lifespan
from hinoki.target import load_target as import_target


def add_arguments(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    worker = commands.add_parser(
        "worker",
        help="run the persistent job worker",
        description="Run background jobs with the application's Module lifespan.",
    )
    worker.add_argument(
        "target",
        nargs="?",
        metavar="TARGET",
        help="application target module:name (defaults to hinoki.toml)",
    )
    worker.add_argument(
        "--queues",
        default="default",
        help="comma-separated queue names to poll (default: default)",
    )
    worker.add_argument(
        "--concurrency",
        type=int,
        default=8,
        help="maximum concurrent jobs per worker (default: 8)",
    )
    worker.add_argument(
        "--poll-interval",
        type=float,
        default=0.25,
        help="seconds between empty queue polls (default: 0.25)",
    )
    worker.add_argument(
        "--shutdown-timeout",
        type=float,
        default=15.0,
        help="seconds to wait for in-flight jobs on stop (default: 15.0)",
    )


def _parse_queues(raw: str) -> tuple[str, ...]:
    queues = tuple(part.strip() for part in raw.split(",") if part.strip())
    if not queues:
        raise ValueError("--queues must name at least one queue")
    return queues


async def _serve_worker(app: Hinoki, args: argparse.Namespace) -> None:
    queues = _parse_queues(args.queues)
    if args.concurrency < 1:
        raise ValueError("--concurrency must be >= 1")
    executor = SyncExecutor(workers=args.concurrency)
    executor.start()
    ctx = ModuleContext()
    lifespan = Lifespan(
        app.modules,
        ctx,
        executor,
        app.runtime,
        on_startup=app.on_startup,
        on_shutdown=app.on_shutdown,
    )
    await lifespan.startup()
    db = ctx.find(Database)
    db_token = database_var.set(db) if db is not None else None
    try:
        backend = ctx.find(JobBackend) or DatabaseJobBackend()  # type: ignore[type-abstract]
        registry = ctx.find(JobRegistry) or JobRegistry()
        worker = JobWorker(
            backend,
            registry,
            queues=queues,
            concurrency=args.concurrency,
            poll_interval=args.poll_interval,
            shutdown_timeout=args.shutdown_timeout,
            lookup=ctx.get,
            executor=executor,
        )
        await worker.run()
    finally:
        if db_token is not None:
            database_var.reset(db_token)
        await lifespan.shutdown()
        executor.close()


def run_worker(args: argparse.Namespace) -> int:
    try:
        loaded: Any = import_target(args.target)
        if not isinstance(loaded, Hinoki):
            raise TypeError(f"target {args.target!r} is not a Hinoki application")
        asyncio.run(_serve_worker(loaded, args))
    except (KeyboardInterrupt, SystemExit):
        return 0
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0
