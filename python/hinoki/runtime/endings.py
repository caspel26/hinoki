"""Application code that ends with something other than an ``Exception``.

``sys.exit()`` (``argparse`` calls it for a bad value), a ``CancelledError`` the
code raised itself (it awaited a task somebody cancelled) and a library's own
``BaseException`` pass every ``except Exception``. Left alone, the first ends the
event loop and the others leave the request unanswered. ``handler_error`` turns
them into an ordinary error where a request's errors are translated, outside the
transaction, which has rolled back by then.
"""

from __future__ import annotations

import asyncio


class HandlerAborted(RuntimeError):
    """Application code ended with a ``BaseException``, which is the cause."""


def cancel_requested() -> bool:
    """Whether somebody asked for the current task to be cancelled (a deadline,
    a shutdown). A coroutine Rust drives has no task: its driver reports why it
    ended, so the native lane does not ask here."""
    try:
        task = asyncio.current_task()
    except RuntimeError:  # not on an event loop's thread
        return False
    return task is not None and task.cancelling() > 0


def handler_error(exc: BaseException, *, cancelled: bool | None = None) -> Exception:
    """``exc`` as the error to answer the request with. It is raised again when
    it is not the application's failure: the interpreter's ``KeyboardInterrupt``
    and ``GeneratorExit``, and a cancellation that was asked for. ``cancelled``
    says whether it was; by default the current task is asked."""
    if isinstance(exc, Exception):
        return exc
    if isinstance(exc, KeyboardInterrupt | GeneratorExit):
        raise exc
    if isinstance(exc, asyncio.CancelledError) and (
        cancel_requested() if cancelled is None else cancelled
    ):
        raise exc
    error = HandlerAborted(f"the application's code raised {type(exc).__name__}")
    error.__cause__ = exc
    return error
