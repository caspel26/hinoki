"""End-to-end W3C Trace Context propagation across HTTP, ORM, and HTTPClient."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID, uuid4

from hinoki import Hinoki, Public, http
from hinoki.db import Database, DatabaseModule
from hinoki.http.clients import FakeReply, HTTPClient
from hinoki.orm import Model, field
from hinoki.runtime.kiso import KisoWorker
from hinoki.runtime.nativelane import lane_refusal
from hinoki.testing import ASGIClient
from hinoki.tracing import (
    MemorySpanExporter,
    Span,
    TraceContext,
    TracingModule,
    current_trace,
    start_span,
    use_trace,
)


class TracedItem(Model, table="traced_items"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    note: str


class SlowExporter:
    async def export(self, spans: Sequence[Span]) -> None:
        del spans
        await asyncio.sleep(5.0)


def test_w3c_traceparent_validation_and_tracestate_bounds() -> None:
    valid_tp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    ctx = TraceContext.from_headers(valid_tp, "congo=t61rcWkgMzE")
    assert ctx.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert ctx.parent_span_id == "00f067aa0ba902b7"
    assert ctx.span_id != "00f067aa0ba902b7"
    assert ctx.tracestate == "congo=t61rcWkgMzE"
    assert ctx.is_sampled

    for bad in (
        None,
        "",
        "bad",
        "ff-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        "00-00000000000000000000000000000000-00f067aa0ba902b7-01",
        "00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01",
        "00-4BF92F3577B34DA6A3CE929D0E0E4736-00f067aa0ba902b7-01",
    ):
        fresh = TraceContext.from_headers(bad, "bad\r\ninjection=1")
        assert fresh.parent_span_id is None
        assert fresh.tracestate is None
        assert len(fresh.trace_id) == 32
        assert len(fresh.span_id) == 16


async def test_end_to_end_trace_propagation_across_http_orm_and_client(
    tmp_path: Path,
) -> None:
    exporter = MemorySpanExporter()
    tracing = TracingModule(exporter, flush_interval=0.05)
    db_path = tmp_path / "trace.db"
    fake_client = HTTPClient.fake(
        {("GET", "https://downstream.test/check"): FakeReply(body=b'{"ok":true}')}
    )

    @http.get("/work", access=Public("test tracing endpoint"))
    async def work() -> dict[str, object]:
        active = current_trace()
        assert active is not None
        await TracedItem.acreate(note="private-payload")
        await fake_client.aget("https://downstream.test/check")
        return {"trace_id": active.trace_id}

    app = Hinoki(modules=[DatabaseModule(f"sqlite://{db_path}"), tracing])
    app.include(work)
    async with ASGIClient(app) as client:
        db = app.modules[0]
        assert isinstance(db, DatabaseModule)
        raw_db = await Database.connect(f"sqlite://{db_path}")
        try:
            await raw_db.aexecute(
                'CREATE TABLE IF NOT EXISTS "traced_items" '
                '("id" TEXT PRIMARY KEY, "note" TEXT NOT NULL)'
            )
        finally:
            raw_db.close()

        inbound = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        res = await client.get(
            "/work",
            headers={"traceparent": inbound, "tracestate": "vendor=1"},
        )
        assert res.status == 200
        assert res.body["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
        await tracing.aflush()

    await fake_client.aclose()

    assert len(fake_client.calls) == 1
    out_headers = dict(fake_client.calls[0].headers)
    assert "traceparent" in out_headers
    assert out_headers["traceparent"].startswith("00-4bf92f3577b34da6a3ce929d0e0e4736-")
    assert out_headers.get("tracestate") == "vendor=1"

    kinds = {span.kind for span in exporter.spans}
    assert {"server", "db", "client"} <= kinds

    db_spans = [s for s in exporter.spans if s.kind == "db"]
    assert db_spans
    for span in db_spans:
        assert span.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
        assert "private-payload" not in repr(span.attributes)
        assert span.attributes["db.system"] == "sqlite"


async def test_tracing_module_drops_on_overflow_and_bounds_export_timeout() -> None:
    exporter = MemorySpanExporter()
    mod = TracingModule(exporter, max_queue_size=2, batch_size=2, flush_interval=10.0)
    app = Hinoki(modules=[mod])
    async with ASGIClient(app):
        ctx = TraceContext.from_headers()
        with mod.capture(), use_trace(ctx):
            for idx in range(5):
                with start_span(f"op-{idx}"):
                    pass
    assert mod.dropped_count == 3
    assert len(exporter.spans) == 2

    slow_mod = TracingModule(SlowExporter(), export_timeout=0.05, flush_interval=10.0)
    slow_app = Hinoki(modules=[slow_mod])
    async with ASGIClient(slow_app):
        with (
            slow_mod.capture(),
            use_trace(TraceContext.from_headers()),
            start_span("slow"),
        ):
            pass


async def test_lazy_tracing_without_module_propagates_and_isolates() -> None:
    observed: list[tuple[str | None, str | None]] = []

    @http.get("/lazy", access=Public("test lazy tracing"))
    async def lazy_ep() -> dict[str, str | None]:
        trace = current_trace()
        observed.append(
            (
                trace.trace_id if trace is not None else None,
                trace.parent_span_id if trace is not None else None,
            )
        )
        return {"trace_id": trace.trace_id if trace is not None else None}

    @http.get("/suppressed", access=Public("test suppressed tracing"))
    async def suppressed_ep() -> dict[str, bool]:
        with use_trace(None):
            assert current_trace() is None
        assert current_trace() is not None
        return {"ok": True}

    app = Hinoki(include=[lazy_ep, suppressed_ep])
    async with ASGIClient(app) as client:
        inbound = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        r1 = await client.get(
            "/lazy",
            headers={"traceparent": inbound, "tracestate": "vendor=1"},
        )
        assert r1.status == 200
        assert r1.body["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"

        # Next request on the same task must not inherit the previous trace.
        r2 = await client.get("/lazy")
        assert r2.status == 200
        assert r2.body["trace_id"] != "4bf92f3577b34da6a3ce929d0e0e4736"

        r3 = await client.get("/suppressed")
        assert r3.status == 200

    assert observed[0] == ("4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7")
    assert observed[1][1] is None
    assert current_trace() is None


async def test_tracing_keeps_routes_off_the_native_paths() -> None:
    @http.get("/plain", access=Public("a probe route"))
    async def plain() -> dict[str, int]:
        return {}

    app = Hinoki(modules=[TracingModule(MemorySpanExporter())], include=[plain])
    pipeline = app.asgi().pipeline
    binding = pipeline.bindings[0]
    assert pipeline.has_tracing()
    assert lane_refusal(binding, tracing=True) == "tracing is enabled"
    worker = KisoWorker(app, "127.0.0.1", 0)
    await worker.start()
    try:
        assert worker.lane is None
    finally:
        await worker.stop()
