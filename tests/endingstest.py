"""Telling the application's own ``BaseException`` from one that must go on, and
a lifespan or a WSGI loop that outlives what ended a task."""

import asyncio
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from hinoki import Hinoki
from hinoki.errors import ErrorRegistry
from hinoki.runtime.endings import (
    HandlerAborted,
    cancel_requested,
    handler_error,
    isolated_error,
    unwinding,
)
from hinoki.runtime.pipeline import Pipeline
from hinoki.wsgi import WSGIAdapter, WSGIStartupError, run_loop
from tests.runtime.kisounitcoveragetest import _worker


def test_an_exception_is_kept_and_an_exit_is_wrapped() -> None:
    known, leaving = ValueError("x"), SystemExit(2)
    assert handler_error(known) is known
    wrapped = handler_error(leaving)
    assert isinstance(wrapped, HandlerAborted) and wrapped.__cause__ is leaving
    assert not cancel_requested()  # no loop runs here


@pytest.mark.parametrize("kind", [KeyboardInterrupt, GeneratorExit])
def test_what_belongs_to_the_interpreter_is_raised_again(
    kind: type[BaseException],
) -> None:
    with pytest.raises(kind):
        handler_error(kind())


async def test_only_a_requested_cancellation_is_raised_again() -> None:
    own = asyncio.CancelledError()
    assert handler_error(own).__cause__ is own
    with pytest.raises(asyncio.CancelledError):
        handler_error(own, cancelled=True)

    async def cancelled() -> Exception:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError as exc:
            return handler_error(exc)
        raise AssertionError("unreachable")

    task = asyncio.ensure_future(cancelled())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_an_error_handler_that_exits_counts_as_not_handled() -> None:
    registry = ErrorRegistry()

    async def leave(_error: Exception) -> Any:
        raise SystemExit(2)

    registry.handle(LookupError)(leave)
    assert await registry.translate(LookupError()) is None


async def test_an_error_handler_that_cancels_itself_after_a_deadline_is_a_500() -> None:
    """Only the handler's own unwinding was cancelled, not what answers for it."""
    app = Hinoki()

    @app.error_handler(LookupError)
    async def leave(_error: LookupError) -> Any:
        raise asyncio.CancelledError

    async def cleanup() -> Any:
        raise LookupError

    answer = await Pipeline(app)._unwind("r1", cleanup(), "deadline")
    assert answer.status == 500


async def test_a_lifespan_task_that_ends_without_an_answer_is_reported() -> None:
    worker = _worker()

    async def adapter(_scope: Any, receive: Any, _send: Any) -> None:
        await receive()
        raise RuntimeError("broke")

    worker.adapter = adapter
    answer = await asyncio.wait_for(worker._lifespan("startup"), 5)
    assert answer["type"] == "lifespan.ended" and "broke" in answer["message"]


async def test_a_shutdown_after_the_lifespan_task_was_cancelled_is_served() -> None:
    worker = _worker()
    seen: list[str] = []

    async def adapter(_scope: Any, receive: Any, send: Any) -> None:
        while True:
            event = (await receive())["type"]
            seen.append(event)
            await send({"type": f"{event}.complete"})
            if event == "lifespan.shutdown":
                return

    worker.adapter = adapter
    await worker._lifespan("startup")
    task = worker._lifespan_task
    assert task is not None
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    answer = await asyncio.wait_for(worker._lifespan("shutdown"), 5)
    await worker._finish_lifespan()
    assert answer["type"] == "lifespan.shutdown.complete"
    assert seen == ["lifespan.startup", "lifespan.shutdown"]


def test_a_wsgi_application_whose_lifespan_ends_does_not_start() -> None:
    async def app(_scope: Any, receive: Any, _send: Any) -> None:
        await receive()

    adapter = WSGIAdapter(app)
    with pytest.raises(WSGIStartupError, match="the lifespan task ended"):
        adapter.start()


def test_the_wsgi_loop_goes_on_after_an_exit() -> None:
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=run_loop, args=(loop,), daemon=True)
    thread.start()

    async def leave(error: BaseException) -> None:
        raise error

    for error in (SystemExit(3), KeyboardInterrupt()):
        with pytest.raises(type(error)):
            asyncio.run_coroutine_threadsafe(leave(error), loop).result(timeout=5)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)
    assert not thread.is_alive()
    loop.close()


@pytest.mark.parametrize("error", [SystemExit(3), KeyboardInterrupt()])
async def test_a_request_that_cannot_start_is_answered(error: BaseException) -> None:
    """The drain is a callback of the loop: an exit there would end the worker."""
    worker = _worker()
    answered: list[Any] = []

    def leave(_request: Any) -> None:
        raise error

    worker._spawn, worker._fail = leave, answered.append
    request = SimpleNamespace(request_id="r1")
    if isinstance(error, SystemExit):
        worker._spawn_safe(request)
    else:
        with pytest.raises(KeyboardInterrupt):
            worker._spawn_safe(request)
    assert answered == [request]


async def test_an_isolated_failure_keeps_a_cancellation_of_the_native_driver() -> None:
    own = asyncio.CancelledError()
    assert isolated_error(own).__cause__ is own
    token = unwinding.set(True)
    try:
        with pytest.raises(asyncio.CancelledError):
            isolated_error(own)
    finally:
        unwinding.reset(token)


def test_without_a_task_an_isolated_cancellation_is_raised_again() -> None:
    with pytest.raises(asyncio.CancelledError):
        isolated_error(asyncio.CancelledError())
    assert isinstance(isolated_error(SystemExit(3)), HandlerAborted)
