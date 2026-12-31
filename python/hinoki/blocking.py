"""Calling async code from a sync handler.

Sync handlers run in the executor's threads. ``run_sync`` hands a coroutine to
the worker's event loop (where the database pool lives), keeping the caller's
context, and blocks that thread until it finishes. It refuses to run on the
event loop itself, where blocking would freeze the whole worker.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import types
import weakref
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from typing import Any

from hinoki import context
from hinoki.runtime.endings import HandlerAborted, handler_error

__all__ = [
    "run_sync",
]

_CO_COROUTINE = inspect.CO_COROUTINE
_ASYNC_HOOK_CACHE: weakref.WeakKeyDictionary[object, bool] = weakref.WeakKeyDictionary()


def is_coroutine_hook(hook: Callable[..., Any]) -> bool:
    """Cached check for whether ``hook`` is a coroutine function."""
    if isinstance(hook, (types.FunctionType, types.MethodType)):
        if hook.__code__.co_flags & _CO_COROUTINE:
            return True
        target: object = hook.__func__ if isinstance(hook, types.MethodType) else hook
    else:
        target = hook
    try:
        cached = _ASYNC_HOOK_CACHE.get(target)
    except TypeError:
        return inspect.iscoroutinefunction(hook)
    if cached is not None:
        return cached
    result = inspect.iscoroutinefunction(hook)
    with contextlib.suppress(TypeError):
        _ASYNC_HOOK_CACHE[target] = result
    return result


def refuse_event_loop(target: object = None) -> None:
    """Raise when called on the event loop, where a blocking call would stall
    the whole worker. ``target``, the ``a...`` coroutine or function behind the
    call, names it in the error."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError(_event_loop_message(target))


def _blocking_twin(target: object) -> tuple[str, str] | None:
    """The blocking and async names behind ``target``. Only a public ``a...``
    method tells them."""
    qualified = getattr(target, "__qualname__", "")
    owner, _, method = qualified.rpartition(".")
    if not owner or not method.startswith("a") or "<locals>" in qualified:
        return None
    if owner.startswith("_"):  # the private namespaced view of a cache
        owner = owner.removeprefix("_Namespaced")
    return f"`{owner}.{method[1:]}`", f"`{owner}.{method}`"


def _event_loop_message(target: object) -> str:
    twin = _blocking_twin(target)
    if twin is None:
        return (
            "a blocking Hinoki method was called on the event loop; use its "
            "async form instead"
        )
    return f"{twin[0]} was called on the event loop; await {twin[1]} instead"


def _no_context_message(target: object) -> str:
    twin = _blocking_twin(target)
    called, instead = twin or ("a blocking Hinoki method", None)
    advice = f"await {instead}" if instead else "use its async form"
    return (
        f"{called} needs a Hinoki sync context (a sync handler, hook, command or "
        f"`with app.blocking():`); in async code {advice}"
    )


def _wait[T](future: Future[T]) -> T:
    """Wait for ``future``; an interrupt of the waiting thread cancels it. The
    caller sees a ``SystemExit`` of the coroutine, as from a plain call."""
    try:
        return future.result()
    except HandlerAborted as aborted:
        ended = aborted.__cause__ or aborted
    except BaseException:
        future.cancel()  # does nothing once the coroutine has ended
        raise
    raise ended


async def _submitted[T](coroutine: Coroutine[Any, Any, T]) -> T:
    """``coroutine`` as the task the loop runs: asyncio lets a ``SystemExit``
    that leaves any task end the event loop, so it crosses as an error."""
    try:
        return await coroutine
    except SystemExit as exc:
        raise handler_error(exc) from exc


async def _borrowing[T](coroutine: Coroutine[Any, Any, T]) -> T:
    context.borrower.set(asyncio.current_task())
    return await coroutine


def run_sync[T](coroutine: Coroutine[Any, Any, T]) -> T:
    """Run ``coroutine`` on the worker's loop and wait for its result. What it
    raises is raised here."""
    try:
        refuse_event_loop(coroutine)
    except RuntimeError:
        coroutine.close()
        raise
    loop = context.event_loop.get()
    if loop is None:
        coroutine.close()
        raise RuntimeError(_no_context_message(coroutine))
    handoff = context.handed_off.get()
    if handoff is not None and handoff.closed:
        coroutine.close()
        raise RuntimeError("the request ended; blocking calls are refused")
    if context.lends_transaction.get():
        coroutine = _borrowing(coroutine)
    future = asyncio.run_coroutine_threadsafe(_submitted(coroutine), loop)
    if handoff is None:
        return _wait(future)
    if not handoff.add(future):
        future.cancel()
        raise RuntimeError("the request ended; blocking calls are refused")
    try:
        return _wait(future)
    finally:
        handoff.discard(future)


def hook_runner() -> Any:
    """Where a plain ``def`` framework hook runs. Inside a transaction it is a
    thread of ``Database.framework_threads``, one for each connection: the
    transaction may hold row locks that every handler thread is waiting for."""
    # Imported here: hinoki.db, which the ORM loads, imports this module.
    from hinoki.orm.context import database_var  # noqa: PLC0415

    runner = context.sync_runner.get()
    database = database_var.get(None)
    if runner is None or database is None or database.active() is None:
        return runner

    async def held(hook: Callable[..., Any], *arguments: Any) -> Any:
        return await database.framework_threads.run(functools.partial(hook, *arguments))

    return held


async def call_hook(hook: Callable[..., Any], *arguments: Any) -> Any:
    """Call a framework hook that may be written ``async def`` or plain ``def``.

    Async hooks are awaited on the event loop. A plain ``def`` hook runs on the
    bounded sync executor (so blocking work and the sync model methods are safe
    in it) and counts toward the same queue limit as sync handlers. Inside a
    transaction it runs on ``Database.framework_threads`` (``hook_runner``)."""
    if is_coroutine_hook(hook):
        return await hook(*arguments)
    runner = hook_runner()
    if runner is None:
        raise RuntimeError("a sync hook can only run inside a request served by Hinoki")
    result = await runner(hook, *arguments)
    if inspect.isawaitable(result):  # a sync wrapper that returned a coroutine
        return await result
    return result
