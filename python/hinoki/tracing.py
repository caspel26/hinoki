"""End-to-end W3C Trace Context propagation and bounded span export."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal, Protocol

from hinoki import context, core
from hinoki.modules import Module, ModuleContext

__all__ = [
    "MemorySpanExporter",
    "Span",
    "SpanExporter",
    "TraceContext",
    "TracingModule",
    "current_trace",
    "record_span",
    "start_span",
    "use_trace",
]

log = logging.getLogger("hinoki.tracing")

SpanKind = Literal["server", "client", "db", "internal", "job"]
SpanStatus = Literal["ok", "error"]
AttributeValue = str | int | float | bool


@dataclass(frozen=True, slots=True)
class TraceContext:
    """Validated W3C Trace Context (``traceparent`` and optional ``tracestate``)."""

    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    flags: int = 1
    tracestate: str | None = None

    @classmethod
    def from_headers(
        cls,
        traceparent: str | None = None,
        tracestate: str | None = None,
    ) -> TraceContext:
        """Parse and validate inbound W3C headers in Rust, generating fresh IDs
        when ``traceparent`` is missing or malformed."""
        trace_id, span_id, parent_span_id, flags, clean_state = (
            core.resolve_trace_context(traceparent, tracestate)
        )
        return cls(
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=parent_span_id,
            flags=flags,
            tracestate=clean_state,
        )

    def child_span(self) -> TraceContext:
        """Create a child context sharing ``trace_id`` and ``tracestate``."""
        return TraceContext(
            trace_id=self.trace_id,
            span_id=core.new_span_id(),
            parent_span_id=self.span_id,
            flags=self.flags,
            tracestate=self.tracestate,
        )

    @property
    def traceparent(self) -> str:
        return core.format_traceparent(self.trace_id, self.span_id, self.flags)

    @property
    def is_sampled(self) -> bool:
        return (self.flags & 0x01) != 0


@dataclass(frozen=True, slots=True)
class Span:
    """A completed unit of work recorded during request or job execution."""

    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    kind: SpanKind
    start_ns: int
    end_ns: int
    status: SpanStatus = "ok"
    attributes: Mapping[str, AttributeValue] = field(default_factory=dict)

    @property
    def duration_ms(self) -> float:
        return (self.end_ns - self.start_ns) / 1_000_000.0


class SpanExporter(Protocol):
    """Destination for batches of completed spans."""

    async def export(self, spans: Sequence[Span]) -> None: ...


class MemorySpanExporter:
    """In-memory span exporter for tests and local inspection."""

    def __init__(self, *, max_spans: int = 10_000) -> None:
        self.max_spans = max_spans
        self.spans: list[Span] = []

    async def export(self, spans: Sequence[Span]) -> None:
        for span in spans:
            if len(self.spans) >= self.max_spans:
                self.spans.pop(0)
            self.spans.append(span)

    def clear(self) -> None:
        self.spans.clear()


def current_trace() -> TraceContext | None:
    """The active W3C ``TraceContext`` for this task or request, if any."""
    active = context.trace_context.get()
    if active is not None:
        return active
    if context.request_id.get() is not None and not context.trace_suppressed.get():
        active = TraceContext.from_headers()
        context.trace_context.set(active)
        return active
    return None


@contextlib.contextmanager
def use_trace(trace: TraceContext | None) -> Iterator[TraceContext | None]:
    """Bind ``trace`` as the active ``TraceContext`` for the current block."""
    suppressed_token = context.trace_suppressed.set(True) if trace is None else None
    token = context.trace_context.set(trace)
    try:
        yield trace
    finally:
        context.trace_context.reset(token)
        if suppressed_token is not None:
            context.trace_suppressed.reset(suppressed_token)


def record_span(span: Span) -> None:
    """Enqueue ``span`` to the active recorder without blocking."""
    recorder = context.span_recorder.get()
    if recorder is not None:
        recorder(span)


@contextlib.contextmanager
def start_span(
    name: str,
    *,
    kind: SpanKind = "internal",
    attributes: Mapping[str, AttributeValue] | None = None,
) -> Iterator[TraceContext]:
    """Create a child span under the current trace (or a fresh root trace) and
    record its duration on exit."""
    parent = current_trace()
    child = parent.child_span() if parent is not None else TraceContext.from_headers()
    start_ns = time.monotonic_ns()
    status: SpanStatus = "ok"
    token = context.trace_context.set(child)
    try:
        yield child
    except BaseException:
        status = "error"
        raise
    finally:
        context.trace_context.reset(token)
        end_ns = time.monotonic_ns()
        record_span(
            Span(
                trace_id=child.trace_id,
                span_id=child.span_id,
                parent_span_id=child.parent_span_id,
                name=name,
                kind=kind,
                start_ns=start_ns,
                end_ns=end_ns,
                status=status,
                attributes=dict(attributes) if attributes else {},
            )
        )


class TracingModule(Module):
    """Owns a bounded async span buffer and periodic exporter task."""

    name = "tracing"

    def __init__(
        self,
        exporter: SpanExporter,
        *,
        max_queue_size: int = 4096,
        batch_size: int = 128,
        flush_interval: float = 0.5,
        export_timeout: float = 2.0,
    ) -> None:
        if max_queue_size < 1 or batch_size < 1:
            raise ValueError("max_queue_size and batch_size must be at least 1")
        if flush_interval <= 0 or export_timeout <= 0:
            raise ValueError("flush_interval and export_timeout must be positive")
        self.exporter = exporter
        self.max_queue_size = max_queue_size
        self.batch_size = batch_size
        self.flush_interval = flush_interval
        self.export_timeout = export_timeout
        self.dropped_count = 0
        self._queue: asyncio.Queue[Span] | None = None
        self._stop: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None

    def record(self, span: Span) -> None:
        if self._queue is None:
            return
        try:
            self._queue.put_nowait(span)
        except asyncio.QueueFull:
            self.dropped_count += 1

    @contextlib.contextmanager
    def capture(self) -> Iterator[None]:
        """Bind this module as the active span recorder for the current block."""
        token = context.span_recorder.set(self.record)
        try:
            yield
        finally:
            context.span_recorder.reset(token)

    async def on_startup(self, app_context: ModuleContext) -> None:
        del app_context
        self._queue = asyncio.Queue(maxsize=self.max_queue_size)
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._flush_loop())

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        ctx.provide(TracingModule, self)
        await self.on_startup(ctx)
        try:
            yield
        finally:
            await self.on_shutdown(ctx)

    async def on_shutdown(self, app_context: ModuleContext) -> None:
        del app_context
        if self._stop is not None:
            self._stop.set()
        if self._task is not None:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(self._task, timeout=self.export_timeout)
            self._task = None
        await self.aflush()
        self._queue = None

    async def aflush(self) -> None:
        """Drain all queued spans and send them to the exporter."""
        if self._queue is None:
            return
        while not self._queue.empty():
            batch = self._drain_batch()
            if batch:
                await self._export_batch(batch)

    def _drain_batch(self) -> list[Span]:
        if self._queue is None:
            return []
        batch: list[Span] = []
        while len(batch) < self.batch_size and not self._queue.empty():
            batch.append(self._queue.get_nowait())
        return batch

    async def _export_batch(self, batch: list[Span]) -> None:
        try:
            await asyncio.wait_for(
                self.exporter.export(batch), timeout=self.export_timeout
            )
        except Exception:
            log.warning("span export failed or timed out", exc_info=True)

    async def _flush_loop(self) -> None:
        stop = self._stop
        if stop is None:
            return
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self.flush_interval)
            await self.aflush()
