"""``app.blocking()``: blocking calls in scripts and other synchronous code."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from hinoki import context
from hinoki.runtime.loopthread import LoopThread
from hinoki.runtime.services import bound_services

if TYPE_CHECKING:  # the application imports this module
    from hinoki.app import Hinoki

log = logging.getLogger("hinoki.runtime")


def _refuse_nested_use() -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError(
            "app.blocking() cannot be used on a running event loop; "
            "await the a... methods there"
        )
    if context.event_loop.get() is not None:
        raise RuntimeError("this thread already has a Hinoki sync context")


@contextmanager
def _sync_context(loop: asyncio.AbstractEventLoop) -> Iterator[None]:
    """Let this thread hand coroutines to ``loop`` until the block ends."""
    handoff = context.Handoff()
    loop_token = context.event_loop.set(loop)
    handoff_token = context.handed_off.set(handoff)
    try:
        yield
    finally:
        handoff.close()
        context.handed_off.reset(handoff_token)
        context.event_loop.reset(loop_token)


@contextmanager
def blocking_session(app: Hinoki) -> Iterator[None]:
    """Open ``app``'s modules on a private loop for the calling thread."""
    _refuse_nested_use()
    runtime = LoopThread(app, label="blocking session", log=log, events=app.events)
    runtime.start()
    try:
        with (
            _sync_context(runtime.loop),
            bound_services(runtime.context, runtime.executor.run, app.events),
        ):
            yield
    except BaseException as error:
        try:
            runtime.close()
        except Exception as shutdown_error:
            error.add_note(str(shutdown_error))
        raise
    runtime.close()
