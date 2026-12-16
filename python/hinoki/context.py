"""Request-scoped context. Set per request by the runtime, copied to threads."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from concurrent.futures import Future
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # Type only: the runtime package imports this module.
    from hinoki.runtime.security import RouteAnswer
    from hinoki.tracing import Span, TraceContext

request_id: ContextVar[str | None] = ContextVar("hinoki_request_id", default=None)
request_meta: ContextVar[tuple[str, str, str | None, str]] = ContextVar(
    "hinoki_request_meta", default=("", "", None, "")
)

# The event loop a sync handler's thread may hand coroutines back to.
event_loop: ContextVar[asyncio.AbstractEventLoop | None] = ContextVar(
    "hinoki_event_loop", default=None
)


class Handoff:
    """Coroutines a sync handler handed to the loop (see hinoki.blocking).

    The executor closes it when the call is cancelled: pending work is cancelled
    and later hand-offs from the abandoned thread are refused, so it cannot keep
    using the pool after the request ended."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.futures: set[Future[Any]] = set()
        self.closed = False

    def add(self, future: Future[Any]) -> bool:
        with self.lock:
            if self.closed:
                return False
            self.futures.add(future)
            return True

    def discard(self, future: Future[Any]) -> None:
        with self.lock:
            self.futures.discard(future)

    def close(self) -> None:
        with self.lock:
            self.closed = True
            pending = list(self.futures)
            self.futures.clear()
        for future in pending:
            future.cancel()


handed_off: ContextVar[Handoff | None] = ContextVar("hinoki_handed_off", default=None)


# True while a thread's hand-offs may act for the task waiting on it (a write
# waiting for a ``def`` model hook, or a blocked sync update with expressions);
# False in a hook of a task that may not nest in the open transaction, which no
# later lending overrides; None otherwise.
lends_transaction: ContextVar[bool | None] = ContextVar(
    "hinoki_lends_transaction", default=None
)

# The task a lent transaction was handed to. It may open savepoints in it; tasks
# it spawns are other tasks and may not.
borrower: ContextVar[object] = ContextVar("hinoki_borrower", default=None)


# Headers an API class asks to have on every answer under its routes, including
# the errors the framework builds (401, 403, 404, 500). Set once the route is known.
route_headers: ContextVar[tuple[tuple[str, str], ...]] = ContextVar(
    "hinoki_route_headers", default=()
)


# The ``RateLimit-*`` headers of an admitted request, set by a built-in limiter
# created with ``headers=True``. Kept apart from ``route_headers`` because they
# change with every request and must not enter the cached header shapes.
rate_limit_headers: ContextVar[tuple[tuple[str, str], ...]] = ContextVar(
    "hinoki_rate_limit_headers", default=()
)


# The CORS policy of the matched route, when it declares its own (``cors=``).
# Set once the route is known; ``None`` means the application's policy applies.
route_cors: ContextVar[Any] = ContextVar("hinoki_route_cors", default=None)

# The header opt-outs of the matched route (``security_headers=False``,
# ``request_id=False``). Set once the route is known; ``None`` means the
# application's headers apply.
route_answer: ContextVar[RouteAnswer | None] = ContextVar(
    "hinoki_route_answer", default=None
)

# Runs a sync callable on the worker's bounded executor (set per request); lets
# framework hooks written with plain ``def`` (auth providers, ...) do blocking
# work and sync model calls without stalling the event loop.
sync_runner: ContextVar[Any] = ContextVar("hinoki_sync_runner", default=None)

# Set in an executor thread, with ``event_loop``: runs a sync callable on other
# threads than the pool of that thread, which may be blocked waiting for it.
nested_runner: ContextVar[Any] = ContextVar("hinoki_nested_runner", default=None)

# Active W3C Trace Context for the current request, task, or job.
trace_context: ContextVar[TraceContext | None] = ContextVar(
    "hinoki_trace_context", default=None
)

# Set by ``use_trace(None)`` so ``current_trace()`` does not lazily create one.
trace_suppressed: ContextVar[bool] = ContextVar(
    "hinoki_trace_suppressed", default=False
)

# Optional non-blocking span sink registered by TracingModule.
span_recorder: ContextVar[Callable[[Span], None] | None] = ContextVar(
    "hinoki_span_recorder", default=None
)
