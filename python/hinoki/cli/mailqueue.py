"""``hinoki mail worker`` and ``hinoki mail queue``: run the email queue's
delivery worker and inspect or requeue its messages. Both start the
application's module lifespan (the database and the mailer), so they need the
settings of a real deployment; ``worker`` is the explicit, separate process that
delivers, and nothing starts it from a web worker."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict

from hinoki import jsontext
from hinoki.app import Hinoki
from hinoki.cli.check import build_app
from hinoki.db import Database
from hinoki.mail import EmailModule, Mailer
from hinoki.mailqueue import EmailQueue, EmailQueueWorker
from hinoki.modules import ModuleContext
from hinoki.orm.context import database_var
from hinoki.runtime.executor import SyncExecutor
from hinoki.runtime.lifespan import Lifespan

ACTIONS = ("worker", "queue")


def add_arguments(
    actions: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    worker = actions.add_parser(
        "worker", help="deliver the queued email until stopped (SIGTERM drains)"
    )
    worker.add_argument("--concurrency", type=int, default=4)
    worker.add_argument("--poll-interval", type=float, default=0.25)
    worker.add_argument("--send-timeout", type=float, default=90.0)
    worker.add_argument("--shutdown-timeout", type=float, default=30.0)
    queue = actions.add_parser("queue", help="inspect and requeue queued email")
    steps = queue.add_subparsers(dest="queue_action", required=True)
    stats = steps.add_parser("stats", help="count messages by state")
    dead = steps.add_parser("dead", help="list dead messages")
    dead.add_argument("--limit", type=int, default=100)
    requeue = steps.add_parser("requeue", help="give a dead message new attempts")
    requeue.add_argument("mail_id")
    for sub in (stats, dead, requeue):
        sub.add_argument("--format", choices=["text", "json"], default="text")
    for sub in (worker, stats, dead, requeue):
        sub.add_argument(
            "target",
            nargs="?",
            help="module:app, or a factory returning the app (default: project app)",
        )


@asynccontextmanager
async def started(app: Hinoki, *, hooks: bool = True) -> AsyncIterator[ModuleContext]:
    """The application's modules, started; ``hooks`` runs its ``on_startup`` and
    ``on_shutdown`` too."""
    executor = SyncExecutor(workers=1)
    executor.start()
    ctx = ModuleContext()
    lifespan = Lifespan(
        app.modules,
        ctx,
        executor,
        app.runtime,
        on_startup=app.on_startup if hooks else (),
        on_shutdown=app.on_shutdown if hooks else (),
    )
    await lifespan.startup()
    database = ctx.find(Database)
    token = database_var.set(database) if database is not None else None
    try:
        yield ctx
    finally:
        if token is not None:
            database_var.reset(token)
        await lifespan.shutdown()
        executor.close()


def queue_of(app: Hinoki, ctx: ModuleContext) -> EmailQueue:
    found = ctx.find(EmailQueue)
    if found is not None:
        return found
    for module in app.modules:
        if isinstance(module, EmailModule):
            return EmailQueue(module.settings)
    return EmailQueue()


async def run_worker(app: Hinoki, ctx: ModuleContext, args: argparse.Namespace) -> int:
    worker = EmailQueueWorker(
        queue_of(app, ctx),
        ctx.get(Mailer),
        concurrency=args.concurrency,
        poll_interval=args.poll_interval,
        send_timeout=args.send_timeout,
        shutdown_timeout=args.shutdown_timeout,
    )
    await worker.run()
    return 0


async def run_queue(app: Hinoki, ctx: ModuleContext, args: argparse.Namespace) -> int:
    queue = queue_of(app, ctx)
    failed = False
    if args.queue_action == "stats":
        document: object = await queue.astats()
        text = "\n".join(f"{key}: {value}" for key, value in document.items())  # type: ignore[attr-defined]
    elif args.queue_action == "dead":
        mails = await queue.adead(args.limit)
        document = {"dead": [asdict(item) for item in mails]}
        text = "\n".join(
            f"{item.id}  attempts={item.attempt}  possibly_sent={item.possibly_sent}"
            f"  {item.last_error}"
            for item in mails
        )
    else:
        requeued = await queue.arequeue(args.mail_id)
        document = {"requeued": requeued}
        text = "requeued" if requeued else "no dead message with that id"
        failed = not requeued
    print(jsontext.dumps(document, indent=2) if args.format == "json" else text)
    return 1 if failed else 0


def run(args: argparse.Namespace) -> int:
    action: Callable[[Hinoki, ModuleContext, argparse.Namespace], Awaitable[int]] = (
        run_worker if args.mail_action == "worker" else run_queue
    )

    async def main() -> int:
        app = build_app(args.target)
        async with started(app) as ctx:
            return await action(app, ctx, args)

    try:
        return asyncio.run(main())
    except KeyboardInterrupt:
        return 0
    except Exception as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
