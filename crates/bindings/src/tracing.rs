//! PyO3 bindings for W3C Trace Context (`traceparent` / `tracestate`).

use kiso::trace::{
    format_traceparent, new_span_id, new_trace_id, parse_traceparent, sanitize_tracestate,
    TraceContext,
};
use pyo3::prelude::*;

#[pyfunction]
#[pyo3(signature = (traceparent=None, tracestate=None))]
pub fn resolve_trace_context(
    traceparent: Option<&str>,
    tracestate: Option<&str>,
) -> (String, String, Option<String>, u8, Option<String>) {
    let ctx = TraceContext::from_headers(traceparent, tracestate);
    (
        ctx.trace_id,
        ctx.span_id,
        ctx.parent_span_id,
        ctx.flags,
        ctx.tracestate,
    )
}

#[pyfunction]
#[pyo3(name = "parse_traceparent")]
pub fn py_parse_traceparent(header: &str) -> Option<(String, String, u8)> {
    parse_traceparent(header)
}

#[pyfunction]
#[pyo3(name = "sanitize_tracestate", signature = (header=None))]
pub fn py_sanitize_tracestate(header: Option<&str>) -> Option<String> {
    sanitize_tracestate(header)
}

#[pyfunction]
#[pyo3(name = "new_trace_id")]
pub fn py_new_trace_id() -> String {
    new_trace_id()
}

#[pyfunction]
#[pyo3(name = "new_span_id")]
pub fn py_new_span_id() -> String {
    new_span_id()
}

#[pyfunction]
#[pyo3(name = "format_traceparent")]
pub fn py_format_traceparent(trace_id: &str, span_id: &str, flags: u8) -> String {
    format_traceparent(trace_id, span_id, flags)
}
