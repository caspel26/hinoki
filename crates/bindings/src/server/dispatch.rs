//! Fast Rust-side drain and direct dispatch for unguarded native JSON routes.
//!
//! Avoids allocating a Python `list` or wrapping `PreparedRequest` in a Python
//! object when a direct route finishes synchronously on its first coroutine
//! step. Routes that suspend, raise, return a non-plain value, or are not in
//! the direct table fall back to Python without losing semantics or
//! `ContextVar` isolation.

use std::sync::atomic::{AtomicBool, Ordering};

use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString};

use super::prepared::PreparedRequest;
use crate::driver::{advance, Resume, Step};

struct DirectEntry {
    handler: Py<PyAny>,
    status: u16,
    fused_check: AtomicBool,
    plain_json: bool,
    context_free: bool,
}

/// Table of zero-arg direct native routes eligible for single-call Rust
/// drain + dispatch, built once at worker startup.
#[pyclass(name = "_DirectDispatch", module = "hinoki.core", frozen)]
pub struct DirectDispatch {
    entries: Vec<Option<DirectEntry>>,
    native_context: Py<PyAny>,
    on_checked: Py<PyAny>,
    on_suspend: Py<PyAny>,
    on_error: Py<PyAny>,
    fallback: Py<PyAny>,
}

#[pymethods]
impl DirectDispatch {
    /// Build a dispatch table from `(action, handler, status, fused_check,
    /// plain_json, context_free)` tuples and the Python fallback callbacks.
    #[new]
    fn new(
        routes: Vec<(u32, Py<PyAny>, u16, bool, bool, bool)>,
        native_context: Py<PyAny>,
        on_checked: Py<PyAny>,
        on_suspend: Py<PyAny>,
        on_error: Py<PyAny>,
        fallback: Py<PyAny>,
    ) -> Self {
        let max_action = routes
            .iter()
            .map(|(action, ..)| *action as usize)
            .max()
            .map_or(0, |m| m + 1);
        let mut entries: Vec<Option<DirectEntry>> = (0..max_action).map(|_| None).collect();
        for (action, handler, status, fused_check, plain_json, context_free) in routes {
            entries[action as usize] = Some(DirectEntry {
                handler,
                status,
                fused_check: AtomicBool::new(fused_check),
                plain_json,
                context_free,
            });
        }
        Self {
            entries,
            native_context,
            on_checked,
            on_suspend,
            on_error,
            fallback,
        }
    }
}

enum RespondOutcome {
    Sent,
    Checked { disable_fused: bool },
}

fn is_plain_json_value(value: &Bound<'_, PyAny>) -> bool {
    value.is_exact_instance_of::<PyDict>()
        || value.is_exact_instance_of::<PyList>()
        || value.is_exact_instance_of::<PyString>()
        || value.is_exact_instance_of::<PyInt>()
        || value.is_exact_instance_of::<PyFloat>()
        || value.is_exact_instance_of::<PyBool>()
}

fn try_respond_direct(
    request: &PreparedRequest,
    entry: &DirectEntry,
    value: &Bound<'_, PyAny>,
) -> RespondOutcome {
    if entry.fused_check.load(Ordering::Relaxed) && value.is_exact_instance_of::<PyList>() {
        return match request.respond_final_json(entry.status, None, value, true) {
            Ok(_) => RespondOutcome::Sent,
            Err(_) => {
                entry.fused_check.store(false, Ordering::Relaxed);
                RespondOutcome::Checked {
                    disable_fused: true,
                }
            }
        };
    }
    if entry.plain_json
        && is_plain_json_value(value)
        && request
            .respond_final_json(entry.status, None, value, false)
            .is_ok()
    {
        return RespondOutcome::Sent;
    }
    RespondOutcome::Checked {
        disable_fused: false,
    }
}

fn can_fast_dispatch(request: &PreparedRequest) -> Option<usize> {
    if !request.native_handler
        || request.native_error.is_some()
        || request.id_ignored
        || !request.native_args.is_empty()
        || request.method.as_str() == "WS"
    {
        return None;
    }
    request.action.map(|a| a as usize)
}

fn call_fallback(py: Python<'_>, dispatch: &DirectDispatch, request: PreparedRequest) {
    let Ok(py_req) = Py::new(py, request) else {
        return;
    };
    if let Err(err) = dispatch.fallback.call1(py, (py_req,)) {
        err.print(py);
    }
}

fn report_error(
    py: Python<'_>,
    dispatch: &DirectDispatch,
    request: PreparedRequest,
    action: usize,
    ctx: Option<Py<PyAny>>,
    err: PyErr,
) {
    let Ok(py_req) = Py::new(py, request) else {
        return;
    };
    let exc = err.into_value(py);
    if let Err(call_err) = dispatch.on_error.call1(py, (py_req, action, ctx, exc)) {
        call_err.print(py);
    }
}

struct StepState<'py> {
    request: PreparedRequest,
    action: usize,
    coro: Bound<'py, PyAny>,
    ctx: Option<Py<PyAny>>,
}

fn finish_step(
    py: Python<'_>,
    dispatch: &DirectDispatch,
    entry: &DirectEntry,
    state: StepState<'_>,
    step: Step,
) {
    let StepState {
        request,
        action,
        coro,
        ctx,
    } = state;
    match step {
        Step::Done(value) => match try_respond_direct(&request, entry, value.bind(py)) {
            RespondOutcome::Sent => {}
            RespondOutcome::Checked { disable_fused } => {
                let Ok(py_req) = Py::new(py, request) else {
                    return;
                };
                if let Err(err) = dispatch
                    .on_checked
                    .call1(py, (py_req, action, ctx, value, disable_fused))
                {
                    err.print(py);
                }
            }
        },
        Step::Wait(wait) => {
            let Ok(py_req) = Py::new(py, request) else {
                return;
            };
            if let Err(err) = dispatch
                .on_suspend
                .call1(py, (py_req, action, coro.unbind(), 1u8, wait, ctx))
            {
                err.print(py);
            }
        }
        Step::Foreign(yielded) => {
            let Ok(py_req) = Py::new(py, request) else {
                return;
            };
            if let Err(err) = dispatch
                .on_suspend
                .call1(py, (py_req, action, coro.unbind(), 2u8, yielded, ctx))
            {
                err.print(py);
            }
        }
    }
}

pub(super) fn dispatch_one(py: Python<'_>, dispatch: &DirectDispatch, request: PreparedRequest) {
    let Some(action) = can_fast_dispatch(&request) else {
        call_fallback(py, dispatch, request);
        return;
    };
    let Some(entry) = dispatch.entries.get(action).and_then(Option::as_ref) else {
        call_fallback(py, dispatch, request);
        return;
    };
    let coro = match entry.handler.bind(py).call0() {
        Ok(coro) => coro,
        Err(err) => {
            report_error(py, dispatch, request, action, None, err);
            return;
        }
    };
    let ctx = if entry.context_free {
        None
    } else {
        match dispatch
            .native_context
            .call1(py, (request.request_id_str(),))
        {
            Ok(ctx) => Some(ctx),
            Err(err) => {
                let _ = coro.call_method0("close");
                report_error(py, dispatch, request, action, None, err);
                return;
            }
        }
    };
    let ctx_bound = ctx.as_ref().map(|c| c.bind(py));
    match advance(py, &coro, ctx_bound, Resume::Value(py.None())) {
        Ok(step) => finish_step(
            py,
            dispatch,
            entry,
            StepState {
                request,
                action,
                coro,
                ctx,
            },
            step,
        ),
        Err(err) => report_error(py, dispatch, request, action, ctx, err),
    }
}
