"""Make a worker's resources the current ones outside a request."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from hinoki import context
from hinoki.cache import Cache, cache_var
from hinoki.db import Database
from hinoki.events import EventBus, events_var
from hinoki.mail import Mailer, mailer_var
from hinoki.modules import ModuleContext
from hinoki.orm.context import database_var


@contextmanager
def bound_services(
    ctx: ModuleContext,
    runner: Callable[..., Any],
    events: EventBus | None = None,
) -> Iterator[None]:
    """Bind what models, caches, mail, events and sync framework hooks look up,
    as the request pipeline does. A resource the modules did not provide keeps
    whatever the caller had bound."""
    values: tuple[tuple[ContextVar[Any], object], ...] = (
        (database_var, ctx.find(Database)),
        (mailer_var, ctx.find(Mailer)),
        (cache_var, ctx.find(Cache)),
        (events_var, events),
        (context.sync_runner, runner),
    )
    tokens = [(var, var.set(value)) for var, value in values if value is not None]
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)
