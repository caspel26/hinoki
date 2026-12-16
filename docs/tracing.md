---
status: implemented
related:
  - http-clients.md
  - kiso.md
  - modules.md
---

# W3C tracing

Hinoki propagates W3C Trace Context (`traceparent` and optional `tracestate`)
end to end across Kiso, the request pipeline, ORM queries and outbound
`HTTPClient` calls.

## Inbound parsing and validation

The Rust core validates inbound `traceparent` headers strictly: version `ff`,
uppercase hex, invalid lengths and all-zero `trace_id` or `span_id` values are
rejected. When `traceparent` is absent or invalid, Hinoki generates a fresh
CSPRNG `trace_id` and `span_id` and drops untrusted `tracestate` values.

Kiso includes `trace_id` and `span_id` in JSON access log entries when a trace
context is resolved.

Without a `TracingModule`, a request resolves its trace context only when
something asks for it: `current_trace()` creates one on first use (from the
inbound `traceparent` where the request path reads it, otherwise fresh) and
`use_trace(None)` keeps `current_trace()` at `None` inside its block. A request
that never asks pays nothing for tracing.

On Kiso, a route served entirely by the native lane does not hand request
headers to Python, so without a `TracingModule` its `current_trace()` is a fresh
context, not the inbound `traceparent`. Kiso's access log still records the
inbound trace. Attach a `TracingModule` when handlers must continue the caller's
trace.

## Exporting spans with `TracingModule`

Attach `TracingModule` with a `SpanExporter` (such as `MemorySpanExporter` for
tests) to buffer completed spans without blocking request handling:

```python
from hinoki import Hinoki, Public, http
from hinoki.http.clients import HTTPClient
from hinoki.tracing import MemorySpanExporter, TracingModule, current_trace

exporter = MemorySpanExporter()
tracing = TracingModule(
    exporter,
    max_queue_size=4096,
    batch_size=128,
    flush_interval=0.5,
    export_timeout=2.0,
)


@http.get("/ping", access=Public("liveness probe"))
async def ping() -> dict[str, str]:
    trace = current_trace()
    return {"trace_id": trace.trace_id if trace else ""}


app = Hinoki(include=[ping], modules=[tracing])
```

* **Server spans**: recorded by the request pipeline with method, route, status
  and request ID.
* **Database spans**: recorded for ORM and `Database` queries with dialect and
  SQL operation (`SELECT`, `INSERT`, `UPDATE`, `DELETE`) — parameter values and
  secrets are never recorded.
* **Client spans**: `HTTPClient` creates a child span and injects `traceparent`
  (and `tracestate`) onto outbound requests unless already set by the caller.
* **Bounded export**: when the in-memory queue is full, new spans are dropped
  and counted in `tracing.dropped_count` instead of stalling requests.
