//! Completion of native awaitables on the asyncio loop thread.
//!
//! A database call runs on the shared Tokio runtime and never touches Python:
//! its outcome is pushed, as plain Rust data plus a conversion closure, onto a
//! per-loop queue. One byte written to a socket pair wakes the loop, whose
//! reader callback converts the outcomes and resolves the asyncio futures
//! directly. The futures live in a slab that only the loop thread touches, so no
//! Python object is created, held or dropped on a Tokio thread.
//!
//! A loop without `add_reader` (for example the Windows proactor loop) uses
//! `pyo3_async_runtimes` unchanged: the fast path is an optimization, never a
//! requirement.

use std::cell::RefCell;
use std::collections::HashMap;
use std::future::Future;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use hinoki_orm::{DbError, ErrorKind};
use kiso::queue::Push;
use kiso::Queue;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;

use crate::db::db_error;
use crate::handoff::Abort;
use crate::wake::{WakeReceiver, WakeSender};

static GET_RUNNING_LOOP: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

fn running_loop<'py>(py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
    let getter = GET_RUNNING_LOOP.get_or_try_init(py, || {
        Ok::<_, PyErr>(py.import("asyncio")?.getattr("get_running_loop")?.unbind())
    })?;
    getter.bind(py).call0()
}

/// Completions resolved per callback before yielding back to the loop.
const BATCH: usize = 256;

/// Builds the Python result on the loop thread, from data produced off it.
type Convert = Box<dyn FnOnce(Python<'_>) -> PyResult<Py<PyAny>> + Send>;

struct Completion {
    id: u64,
    convert: Convert,
}

/// The part shared with Tokio tasks: Rust data only. It owns both ends of the
/// wake descriptor, so a late write never meets a closed peer (no SIGPIPE).
struct Shared {
    queue: Queue<Completion>,
    writer: WakeSender,
    reader: WakeReceiver,
}

impl Shared {
    fn push(&self, completion: Completion) {
        // The queue is unbounded: a result must never be refused, and the
        // number of pending calls is already bounded by callers and pool.
        if let Ok(Push::Wake) = self.queue.push(completion) {
            self.writer.ring();
        }
    }

    fn clear_wake(&self) {
        let _ = self.reader.clear();
    }
}

struct Pending {
    future: Py<PyAny>,
    abort: Arc<Abort>,
}

/// One per asyncio loop. Its slab is only touched on that loop's thread; the
/// mutex is never contended and exists so the type is `Send` for `#[pyclass]`.
struct Completer {
    event_loop: Py<PyAny>,
    shared: Arc<Shared>,
    slab: Mutex<HashMap<u64, Pending>>,
    next_id: AtomicU64,
}

impl Completer {
    fn take(&self, id: u64) -> Option<Pending> {
        self.slab
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .remove(&id)
    }
}

enum Entry {
    Ready(Arc<Completer>),
    /// This loop has no `add_reader`: use the library path.
    Unsupported(Py<PyAny>),
}

thread_local! {
    /// The loops that made database calls on this thread. Closed loops are
    /// dropped at the next call.
    static LOOPS: RefCell<Vec<Entry>> = const { RefCell::new(Vec::new()) };
}

/// Runs on the loop thread when the wake descriptor becomes readable.
#[pyclass(module = "hinoki.core")]
struct Drain {
    completer: Arc<Completer>,
    scratch: Mutex<Vec<Completion>>,
}

#[pymethods]
impl Drain {
    fn __call__(slf: &Bound<'_, Self>) -> PyResult<()> {
        let py = slf.py();
        let completer = slf.borrow().completer.clone();
        completer.shared.clear_wake();
        let mut batch = {
            let this = slf.borrow();
            let mut guard = this.scratch.lock().unwrap_or_else(|e| e.into_inner());
            std::mem::take(&mut *guard)
        };
        let count = completer.shared.queue.drain_into(BATCH, &mut batch);
        for completion in batch.drain(..) {
            resolve(py, &completer, completion);
        }
        {
            let this = slf.borrow();
            let mut guard = this.scratch.lock().unwrap_or_else(|e| e.into_inner());
            if guard.capacity() < batch.capacity() {
                *guard = batch;
            }
        }
        if count == BATCH {
            // Items may remain and the wake descriptor is already drained.
            completer
                .event_loop
                .bind(py)
                .call_method1(pyo3::intern!(py, "call_soon"), (slf,))?;
        }
        Ok(())
    }
}

/// Cancels the Tokio task when its asyncio future is cancelled.
#[pyclass(module = "hinoki.core")]
struct Cancel {
    id: u64,
    completer: Arc<Completer>,
}

#[pymethods]
impl Cancel {
    fn __call__(&self, _future: &Bound<'_, PyAny>) {
        if let Some(pending) = self.completer.take(self.id) {
            pending.abort.abort();
        }
    }
}

fn resolve(py: Python<'_>, completer: &Completer, completion: Completion) {
    // No entry: the future was cancelled and its result is dropped here.
    let Some(pending) = completer.take(completion.id) else {
        return;
    };
    let future = pending.future.bind(py);
    if !matches!(
        future
            .call_method0(pyo3::intern!(py, "done"))
            .and_then(|d| d.is_truthy()),
        Ok(false)
    ) {
        return;
    }
    let outcome = match (completion.convert)(py) {
        Ok(value) => future.call_method1(pyo3::intern!(py, "set_result"), (value,)),
        Err(err) => future.call_method1(pyo3::intern!(py, "set_exception"), (err.into_value(py),)),
    };
    if let Err(err) = outcome {
        err.print(py);
    }
}

/// Pushes an error if the task ends without a result and was not cancelled
/// (a panic unwinding through the task).
struct Guard<P>
where
    P: FnOnce(Python<'_>) -> PyErr + Send + 'static,
{
    shared: Arc<Shared>,
    id: u64,
    abort: Arc<Abort>,
    sent: bool,
    panicked: Option<P>,
}

impl<P> Drop for Guard<P>
where
    P: FnOnce(Python<'_>) -> PyErr + Send + 'static,
{
    fn drop(&mut self) {
        if self.sent || self.abort.is_aborted() {
            return;
        }
        if let Some(panicked) = self.panicked.take() {
            let convert: Convert = Box::new(move |py| Err(panicked(py)));
            self.shared.push(Completion {
                id: self.id,
                convert,
            });
        }
    }
}

fn new_entry(py: Python<'_>, event_loop: &Bound<'_, PyAny>) -> PyResult<Entry> {
    let (reader, writer) = crate::wake::pair()?;
    let fd = reader.as_raw_fd();
    let completer = Arc::new(Completer {
        event_loop: event_loop.clone().unbind(),
        shared: Arc::new(Shared {
            queue: Queue::new(usize::MAX),
            writer,
            reader,
        }),
        slab: Mutex::new(HashMap::new()),
        next_id: AtomicU64::new(0),
    });
    let drain = Bound::new(
        py,
        Drain {
            completer: completer.clone(),
            scratch: Mutex::new(Vec::new()),
        },
    )?;
    if event_loop
        .call_method1(pyo3::intern!(py, "add_reader"), (fd, drain))
        .is_err()
    {
        return Ok(Entry::Unsupported(event_loop.clone().unbind()));
    }
    Ok(Entry::Ready(completer))
}

fn is_closed(py: Python<'_>, event_loop: &Py<PyAny>) -> bool {
    event_loop
        .bind(py)
        .call_method0(pyo3::intern!(py, "is_closed"))
        .and_then(|c| c.is_truthy())
        .unwrap_or(true)
}

fn entry_for_fast(py: Python<'_>, event_loop: &Bound<'_, PyAny>) -> Option<Option<Arc<Completer>>> {
    LOOPS.with(|l| {
        let loops = l.borrow();
        if loops.len() != 1 {
            return None;
        }
        match &loops[0] {
            Entry::Ready(c) if c.event_loop.bind(py).is(event_loop) => Some(Some(c.clone())),
            Entry::Unsupported(u) if u.bind(py).is(event_loop) => Some(None),
            _ => None,
        }
    })
}

/// The entry of the running loop; entries of closed loops are dropped here,
/// with the GIL held.
fn entry_for(py: Python<'_>, event_loop: &Bound<'_, PyAny>) -> PyResult<Option<Arc<Completer>>> {
    // Fast path: the running loop is already the sole entry (cannot be closed).
    if let Some(known) = entry_for_fast(py, event_loop) {
        return Ok(known);
    }
    let mut loops = LOOPS.with(|l| std::mem::take(&mut *l.borrow_mut()));
    loops.retain(|entry| match entry {
        Entry::Ready(c) => c.event_loop.bind(py).is(event_loop) || !is_closed(py, &c.event_loop),
        Entry::Unsupported(l) => l.bind(py).is(event_loop) || !is_closed(py, l),
    });
    let found = loops.iter().find_map(|entry| match entry {
        Entry::Ready(c) if c.event_loop.bind(py).is(event_loop) => Some(Some(c.clone())),
        Entry::Unsupported(l) if l.bind(py).is(event_loop) => Some(None),
        _ => None,
    });
    let result = match found {
        Some(known) => Ok(known),
        None => new_entry(py, event_loop).map(|entry| {
            let known = match &entry {
                Entry::Ready(c) => Some(c.clone()),
                Entry::Unsupported(_) => None,
            };
            loops.push(entry);
            known
        }),
    };
    LOOPS.with(|l| *l.borrow_mut() = loops);
    result
}

/// Run `fut` on the shared runtime and return an asyncio future for it.
/// `convert` turns its success value into a Python object on the loop thread.
pub fn submit<F, T, C>(py: Python<'_>, fut: F, convert: C) -> PyResult<Bound<'_, PyAny>>
where
    F: Future<Output = Result<T, DbError>> + Send + 'static,
    T: Send + 'static,
    C: FnOnce(Python<'_>, T) -> PyResult<Py<PyAny>> + Send + 'static,
{
    let fail = |py: Python<'_>, e: DbError| db_error(py, &e);
    let panicked = |py: Python<'_>| {
        let err = DbError::new(ErrorKind::Other, "the native database task failed");
        db_error(py, &err)
    };
    submit_with(py, fut, convert, (fail, panicked))
}

/// [`submit`] for any error type: `fail` builds the Python exception of an
/// error, `panicked` the one of a task that ended without a result. Both run on
/// the loop thread.
pub fn submit_with<'py, F, T, E, C, X, P>(
    py: Python<'py>,
    fut: F,
    convert: C,
    (fail, panicked): (X, P),
) -> PyResult<Bound<'py, PyAny>>
where
    F: Future<Output = Result<T, E>> + Send + 'static,
    T: Send + 'static,
    E: Send + 'static,
    C: FnOnce(Python<'_>, T) -> PyResult<Py<PyAny>> + Send + 'static,
    X: FnOnce(Python<'_>, E) -> PyErr + Send + 'static,
    P: Fn(Python<'_>) -> PyErr + Send + Sync + 'static,
{
    if crate::driver::driving() {
        // A Rust-driven coroutine has no loop: hand it the work itself.
        let wait = crate::driver::NativeWait::new(fut, convert, fail);
        return Ok(Bound::new(py, wait)?.into_any());
    }
    let event_loop = running_loop(py)?;
    let Some(completer) = entry_for(py, &event_loop)? else {
        return pyo3_async_runtimes::tokio::future_into_py(py, async move {
            match fut.await {
                Ok(value) => Python::attach(|py| convert(py, value)),
                Err(e) => Python::attach(|py| Err(fail(py, e))),
            }
        });
    };
    let future = event_loop.call_method0(pyo3::intern!(py, "create_future"))?;
    let id = completer.next_id.fetch_add(1, Ordering::Relaxed);
    let shared = completer.shared.clone();
    let abort = Arc::new(Abort::default());
    let task_abort = Arc::clone(&abort);
    let task = async move {
        let mut guard = Guard {
            shared: shared.clone(),
            id,
            abort: task_abort,
            sent: false,
            panicked: Some(panicked),
        };
        let convert: Convert = match fut.await {
            Ok(value) => Box::new(move |py| convert(py, value)),
            Err(e) => Box::new(move |py| Err(fail(py, e))),
        };
        guard.sent = true;
        shared.push(Completion { id, convert });
    };
    crate::handoff::spawn_with_abort(task, Arc::clone(&abort));
    completer
        .slab
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .insert(
            id,
            Pending {
                future: future.clone().unbind(),
                abort,
            },
        );
    future.call_method1(
        pyo3::intern!(py, "add_done_callback"),
        (Cancel { id, completer },),
    )?;
    Ok(future)
}
