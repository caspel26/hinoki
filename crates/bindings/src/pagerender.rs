//! Rendering of `core.PageTemplate` (design §4.6, §9.4).
//!
//! - **Scopes.** A component sees only its parameters and its loop items.
//!   Sections and `children` are rendered in the caller's scope into html
//!   blocks; a block is true when it holds a non-blank character.
//! - **Path plans.** A path through `None` is `None`. A dict is read with
//!   `PyDict_GetItem`, a `MappingProxyType` by key; any other value must be a
//!   record (a dataclass or a `Schema`) whose type has neither `__getattr__`
//!   nor its own `__getattribute__`, and its field is read through the slot
//!   descriptor or the instance `__dict__`. A property, a method or another
//!   descriptor is refused, and so is a name that is no field. The plan of
//!   each (type, field) is found once and cached. An ORM `_ProjectedItem` is
//!   recognized by exact type and materialized with `_ensure()` before any
//!   field is read; a `_ProjectedList` is materialized the same way before it
//!   is looped over (both from rows already in memory, without a query).
//! - **Limits.** A `for` loops over a list or a tuple. Looping again over a
//!   sequence already looped in the same render costs its length against a
//!   budget of `MAX_REPEATED_ITERATIONS`. Every buffer (the page and each
//!   section or body) is capped at `MAX_OUTPUT_BYTES`.

use std::borrow::Cow;
use std::collections::HashSet;
use std::rc::Rc;

use hinoki_template::escape::escape_html_into;
use hinoki_template::page::error::suggest;
use hinoki_template::page::lexer::TestKind;
use hinoki_template::page::url_or_invalid;
use hinoki_template::Pos;
use pyo3::exceptions::{PyAttributeError, PyKeyError};
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{
    PyBool, PyDict, PyFloat, PyInt, PyList, PyMappingProxy, PyString, PyTuple, PyType,
};

use crate::pagetemplate::{
    template_error, template_error_as, Arg, Comp, Conv, ForOp, Inner, LegacyPlan, LegacyValue,
    LoopField, Op, Place, Plan, Root, Test, UseOp,
};
use crate::pytypes::{projected_item_class, projected_list_class, secret_class};

/// The largest rendered page, and the largest section or body.
pub const MAX_OUTPUT_BYTES: usize = 64 * 1024 * 1024;

/// How many items one render may loop over again, in sequences it already
/// looped over.
pub const MAX_REPEATED_ITERATIONS: usize = 100_000;

/// The most (type, field) plans kept; the cache starts over when full.
const MAX_FIELD_PLANS: usize = 4096;

static VALUE_TEXT: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static UNSAFE_URLS: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static MEMBER_DESCRIPTOR: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static OBJECT_GETATTRIBUTE: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

const COMPUTE: &str = "compute it in Python and pass it as a field";

/// How a field of a record type is read, found once per (type, field).
pub(crate) struct FieldPlan {
    // Kept so the type, whose address keys the plan, stays alive.
    _ty: Py<PyType>,
    how: How,
}

enum How {
    Slot(Py<PyAny>),
    Dict,
    Refused(String),
}

/// A value while rendering.
#[derive(Clone)]
enum Val<'py> {
    None,
    Py(Bound<'py, PyAny>),
    Block(Rc<str>),
}

struct Frame<'py> {
    item: Val<'py>,
    index: usize,
    len: usize,
}

struct Scope<'py> {
    params: Vec<Val<'py>>,
    frames: Vec<Frame<'py>>,
}

/// Why a render stops: a Python error, or a problem of a template.
enum Fail {
    Py(PyErr),
    /// A `TemplateError` with this message and no position.
    Plain(String),
    At {
        comp: usize,
        code: &'static str,
        at: Option<Pos>,
        message: String,
    },
}

impl How {
    fn copy(&self, py: Python<'_>) -> How {
        match self {
            How::Slot(descriptor) => How::Slot(descriptor.clone_ref(py)),
            How::Dict => How::Dict,
            How::Refused(why) => How::Refused(why.clone()),
        }
    }
}

impl From<pyo3::CastError<'_, '_>> for Fail {
    fn from(error: pyo3::CastError<'_, '_>) -> Self {
        Fail::Py(error.into())
    }
}

impl From<PyErr> for Fail {
    fn from(error: PyErr) -> Self {
        Fail::Py(error)
    }
}

type Done<T = ()> = Result<T, Fail>;

struct State<'t, 'py> {
    py: Python<'py>,
    inner: &'t Inner,
    block_type: &'t Bound<'py, PyType>,
    timezone: &'t Bound<'py, PyAny>,
    looped: HashSet<usize>,
    held: Vec<Bound<'py, PyAny>>,
    repeated: usize,
    replaced: Vec<String>,
}

/// The component `name` resolves to from the top level.
pub(crate) fn resolve(py: Python<'_>, inner: &Inner, name: &str) -> PyResult<usize> {
    if let Some(&comp) = inner.top.get(name) {
        return Ok(comp);
    }
    let hint = suggest(name, inner.top.keys().map(String::as_str))
        .map(|found| format!("; did you mean {found}?"))
        .unwrap_or_default();
    let message = format!("no component named {name}{hint}");
    Err(template_error(
        py,
        vec![(
            name.to_owned(),
            "unknown_component".to_owned(),
            None,
            None,
            message,
        )],
        false,
    ))
}

pub(crate) fn render(
    py: Python<'_>,
    inner: &Inner,
    name: &str,
    values: &Bound<'_, PyDict>,
    block_type: &Bound<'_, PyType>,
    timezone: &Bound<'_, PyAny>,
) -> PyResult<(String, Vec<String>)> {
    let comp = resolve(py, inner, name)?;
    run(
        py,
        inner,
        comp,
        top_scope(comp, inner, values),
        block_type,
        timezone,
    )
}

/// Renders `comp` as `render` does, as an instance of `result`, reporting
/// each replaced address to Python.
pub(crate) fn html<'py>(
    py: Python<'py>,
    inner: &Inner,
    comp: usize,
    values: &Bound<'py, PyDict>,
    block_type: &Bound<'py, PyType>,
    timezone: &Bound<'py, PyAny>,
    result: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let scope = top_scope(comp, inner, values);
    let (html, replaced) = run(py, inner, comp, scope, block_type, timezone)?;
    finished(py, html, replaced, result)
}

/// Renders the component of a legacy plan from the legacy values.
pub(crate) fn legacy<'py>(
    py: Python<'py>,
    inner: &Inner,
    plan: &LegacyPlan,
    values: &Bound<'py, PyDict>,
    raw: &Bound<'py, PyType>,
    timezone: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let scope = legacy_scope(inner, plan, values, raw);
    let (html, replaced) = run(py, inner, plan.comp, scope, raw, timezone)?;
    finished(py, html, replaced, raw.as_any())
}

fn finished<'py>(
    py: Python<'py>,
    html: String,
    replaced: Vec<String>,
    result: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    if !replaced.is_empty() {
        UNSAFE_URLS
            .import(py, "hinoki.ui.templates", "unsafe_urls")?
            .call1((replaced,))?;
    }
    result.call1((html,))
}

fn run<'py>(
    py: Python<'py>,
    inner: &Inner,
    comp: usize,
    scope: Done<Scope<'py>>,
    block_type: &Bound<'py, PyType>,
    timezone: &Bound<'py, PyAny>,
) -> PyResult<(String, Vec<String>)> {
    let mut state = State {
        py,
        inner,
        block_type,
        timezone,
        looped: HashSet::new(),
        held: Vec::new(),
        repeated: 0,
        replaced: Vec::new(),
    };
    let mut out = String::with_capacity(inner.comps[comp].hint);
    let result = scope.and_then(|scope| state.ops(comp, &inner.comps[comp].ops, &scope, &mut out));
    match result {
        Ok(()) => Ok((out, state.replaced)),
        Err(Fail::Py(error)) => Err(error),
        Err(Fail::Plain(message)) => Err(template_error_as(py, message, Vec::new(), false)),
        Err(Fail::At {
            comp,
            code,
            at,
            message,
        }) => Err(located(py, &inner.comps[comp], code, at, message)),
    }
}

/// The scope of a legacy plan: every value converted as its kind says, in
/// the plan's order; a value the component does not take is an unknown
/// parameter, unless it is only given for a theme's version.
fn legacy_scope<'py>(
    inner: &Inner,
    plan: &LegacyPlan,
    values: &Bound<'py, PyDict>,
    raw: &Bound<'py, PyType>,
) -> Done<Scope<'py>> {
    let py = values.py();
    let mut found = Vec::with_capacity(plan.values.len());
    for each in &plan.values {
        let key = each.key.bind(py);
        let Some(value) = values.get_item(key)? else {
            if each.optional {
                continue;
            }
            let message = format!("{}: no value for '{key}'", plan.legacy);
            return Err(Fail::Plain(message));
        };
        found.push((each, legacy_value(plan, each, value, raw)?));
    }
    let spec = &inner.comps[plan.comp];
    let mut params = vec![Val::None; spec.params.len()];
    for (each, value) in found {
        match each.param {
            Some(index) => params[index] = Val::Py(value),
            None if each.optional => {}
            None => {
                let message = unknown(spec, &each.name);
                return Err(fail(plan.comp, "unknown_parameter", None, message));
            }
        }
    }
    given_scope(plan.comp, spec, params)
}

fn legacy_value<'py>(
    plan: &LegacyPlan,
    each: &LegacyValue,
    value: Bound<'py, PyAny>,
    raw: &Bound<'py, PyType>,
) -> Done<Bound<'py, PyAny>> {
    match each.conv {
        Conv::Text if value.is_exact_instance_of::<PyString>() => Ok(value),
        Conv::Text => Ok(value.str()?.into_any()),
        Conv::Block if !is_block_value(&value, raw) => Err(Fail::Plain(format!(
            "{}: '{}' is raw but not a Raw value",
            plan.legacy, each.name
        ))),
        Conv::Block | Conv::Data => Ok(value),
        Conv::Flag => Ok(PyBool::new(value.py(), value.is_truthy()?)
            .to_owned()
            .into_any()),
    }
}

fn located(py: Python<'_>, comp: &Comp, code: &str, at: Option<Pos>, message: String) -> PyErr {
    let shown = match at {
        Some(at) => format!("{} ({}:{}:{})", comp.name, comp.file, at.line, at.column),
        None => format!("{} ({})", comp.name, comp.file),
    };
    let problem = (
        comp.file.clone(),
        code.to_owned(),
        at.map(|at| at.line),
        at.map(|at| at.column),
        message.clone(),
    );
    template_error_as(py, format!("{shown}: {message}"), vec![problem], false)
}

fn fail(comp: usize, code: &'static str, at: Option<Pos>, message: String) -> Fail {
    Fail::At {
        comp,
        code,
        at,
        message,
    }
}

/// The scope of the component rendered from Python: every value names a
/// parameter, and every required parameter is given.
fn top_scope<'py>(comp: usize, inner: &Inner, values: &Bound<'py, PyDict>) -> Done<Scope<'py>> {
    let spec = &inner.comps[comp];
    let mut params = vec![Val::None; spec.params.len()];
    for (key, value) in values.iter() {
        let index = param_index(comp, spec, &key)?;
        params[index] = Val::Py(value);
    }
    given_scope(comp, spec, params)
}

/// The index of the parameter `key` names: by identity first (a keyword
/// argument is interned), else by its text.
fn param_index(comp: usize, spec: &Comp, key: &Bound<'_, PyAny>) -> Done<usize> {
    if let Some(index) = spec.keys.iter().position(|known| known.is(key)) {
        return Ok(index);
    }
    let key = key.cast::<PyString>()?.to_str()?;
    spec.params
        .iter()
        .position(|p| p == key)
        .ok_or_else(|| fail(comp, "unknown_parameter", None, unknown(spec, key)))
}

/// The scope of `params` once every required parameter is checked as given.
fn given_scope<'py>(comp: usize, spec: &Comp, params: Vec<Val<'py>>) -> Done<Scope<'py>> {
    let missing: Vec<&str> = spec
        .params
        .iter()
        .zip(&spec.required)
        .zip(&params)
        .filter(|((_, required), value)| **required && matches!(value, Val::None))
        .map(|((name, _), _)| name.as_str())
        .collect();
    if !missing.is_empty() {
        let message = format!("{} needs {}", spec.name, missing.join(", "));
        return Err(fail(comp, "missing_parameter", None, message));
    }
    Ok(Scope {
        params,
        frames: Vec::new(),
    })
}

fn unknown(spec: &Comp, key: &str) -> String {
    let params = spec.params.join(", ");
    match suggest(key, spec.params.iter().map(String::as_str)) {
        Some(found) => format!(
            "{} has no parameter {key}; did you mean {found}? Its parameters are {params}",
            spec.name
        ),
        None => format!(
            "{} has no parameter {key}; its parameters are {params}",
            spec.name
        ),
    }
}

fn blank(text: &str) -> bool {
    text.chars().all(char::is_whitespace)
}

impl<'py> State<'_, 'py> {
    fn ops(&mut self, comp: usize, ops: &[Op], scope: &Scope<'py>, out: &mut String) -> Done {
        for op in ops {
            match op {
                Op::Text(text) => self.push(comp, out, text)?,
                Op::Value(plan, place) => self.value(comp, plan, place, scope, out)?,
                Op::If(branches) => self.branch(comp, branches, scope, out)?,
                Op::For(op) => self.each(comp, op, scope, out)?,
                Op::Use(op) => self.call(comp, op, scope, out)?,
            }
        }
        Ok(())
    }

    fn push(&self, comp: usize, out: &mut String, text: &str) -> Done {
        out.push_str(text);
        self.capped(comp, out)
    }

    fn capped(&self, comp: usize, out: &str) -> Done {
        if out.len() > MAX_OUTPUT_BYTES {
            let message = "the rendered page exceeds 64 MiB".to_owned();
            return Err(fail(comp, "output_too_large", None, message));
        }
        Ok(())
    }

    fn is_block(&self, value: &Val<'py>) -> bool {
        match value {
            Val::Block(_) => true,
            Val::Py(value) => is_block_value(value, self.block_type),
            Val::None => false,
        }
    }

    fn value(
        &mut self,
        comp: usize,
        plan: &Plan,
        place: &Place,
        scope: &Scope<'py>,
        out: &mut String,
    ) -> Done {
        let value = self.eval(comp, plan, scope)?;
        if self.is_block(&value) {
            return self.place_block(comp, plan, place, &value, out);
        }
        let text = self.text_of(comp, plan, &value)?;
        match place {
            Place::Url(address) => {
                let shown = url_or_invalid(address, &text);
                if shown != &*text {
                    let name = &self.inner.comps[comp].name;
                    self.replaced.push(format!("{name}.{}", plan.text));
                }
                escape_html_into(out, shown);
            }
            Place::Text | Place::Escaped => escape_html_into(out, &text),
        }
        self.capped(comp, out)
    }

    fn place_block(
        &self,
        comp: usize,
        plan: &Plan,
        place: &Place,
        value: &Val<'py>,
        out: &mut String,
    ) -> Done {
        if !matches!(place, Place::Text) {
            let message = format!(
                "{} holds a block (html), which cannot go in an attribute",
                plan.text
            );
            return Err(fail(comp, "block_in_attribute", Some(plan.at), message));
        }
        match value {
            Val::Block(html) => self.push(comp, out, html),
            Val::Py(value) => self.push(comp, out, value.cast::<PyString>()?.to_str()?),
            Val::None => Ok(()),
        }
    }

    /// The text of a value before escaping, as `ui` components show it.
    fn text_of<'v>(&self, comp: usize, plan: &Plan, value: &'v Val<'py>) -> Done<Cow<'v, str>> {
        let Val::Py(value) = value else {
            return Ok(Cow::Borrowed(""));
        };
        if value.is_none() {
            return Ok(Cow::Borrowed(""));
        }
        if let Ok(text) = value.cast_exact::<PyString>() {
            return Ok(Cow::Borrowed(text.to_str()?));
        }
        if value.is_exact_instance_of::<PyBool>() {
            let flag = value.is_truthy()?;
            return Ok(Cow::Borrowed(if flag { "true" } else { "false" }));
        }
        if value.is_exact_instance_of::<PyInt>() || value.is_exact_instance_of::<PyFloat>() {
            return Ok(Cow::Owned(value.str()?.to_str()?.to_owned()));
        }
        if value.is_instance(secret_class(self.py)?)? {
            let message = format!(
                "{} is a Secret: a template never shows a secret value",
                plan.text
            );
            return Err(fail(comp, "secret_value", Some(plan.at), message));
        }
        let text = VALUE_TEXT.import(self.py, "hinoki.ui.components", "value_text")?;
        Ok(Cow::Owned(text.call1((value, self.timezone))?.extract()?))
    }

    fn eval(&self, comp: usize, plan: &Plan, scope: &Scope<'py>) -> Done<Val<'py>> {
        let mut value = match plan.root {
            Root::Param(index) => scope.params.get(index).cloned().unwrap_or(Val::None),
            Root::Item(depth) => scope.frames[depth].item.clone(),
            Root::Loop(depth, field) => return Ok(self.loop_field(&scope.frames[depth], field)),
        };
        for segment in &plan.rest {
            value = match value {
                Val::None => return Ok(Val::None),
                Val::Block(_) => return Err(self.not_record(comp, plan, "a block (html)")),
                Val::Py(found) if found.is_none() => return Ok(Val::None),
                Val::Py(found) => self.field(comp, plan, &found, segment.bind(self.py))?,
            };
        }
        Ok(value)
    }

    fn loop_field(&self, frame: &Frame<'py>, field: LoopField) -> Val<'py> {
        let py = self.py;
        let value = match field {
            LoopField::Index => PyInt::new(py, frame.index + 1).into_any(),
            LoopField::First => PyBool::new(py, frame.index == 0).to_owned().into_any(),
            LoopField::Last => PyBool::new(py, frame.index + 1 == frame.len)
                .to_owned()
                .into_any(),
        };
        Val::Py(value)
    }

    fn not_record(&self, comp: usize, plan: &Plan, what: &str) -> Fail {
        let message = format!(
            "{}: a value read with a dotted path is a record (a Schema, a dataclass or a dict), \
             not {what}",
            plan.text
        );
        fail(comp, "not_a_record", Some(plan.at), message)
    }

    fn field(
        &self,
        comp: usize,
        plan: &Plan,
        value: &Bound<'py, PyAny>,
        segment: &Bound<'py, PyString>,
    ) -> Done<Val<'py>> {
        let value = self.materialized(value)?;
        let missing = || {
            let message = format!("{}: no such key or field {segment}", plan.text);
            fail(comp, "missing_key", Some(plan.at), message)
        };
        if let Ok(dict) = value.cast::<PyDict>() {
            return dict.get_item(segment)?.map(Val::Py).ok_or_else(missing);
        }
        if let Ok(proxy) = value.cast::<PyMappingProxy>() {
            return match proxy.as_any().get_item(segment) {
                Ok(found) => Ok(Val::Py(found)),
                Err(error) if error.is_instance_of::<PyKeyError>(self.py) => Err(missing()),
                Err(error) => Err(error.into()),
            };
        }
        if is_container(&value) {
            let what = value.get_type().name()?.to_string();
            return Err(self.not_record(comp, plan, &what));
        }
        match self.how(&value, segment)? {
            How::Slot(descriptor) => {
                match descriptor
                    .bind(self.py)
                    .call_method1("__get__", (&value, value.get_type()))
                {
                    Ok(found) => Ok(Val::Py(found)),
                    Err(error) if error.is_instance_of::<PyAttributeError>(self.py) => {
                        Err(missing())
                    }
                    Err(error) => Err(error.into()),
                }
            }
            How::Dict => {
                let dict = value.getattr(pyo3::intern!(self.py, "__dict__"))?;
                let dict = dict.cast::<PyDict>().map_err(PyErr::from)?;
                dict.get_item(segment)?.map(Val::Py).ok_or_else(missing)
            }
            How::Refused(why) => Err(fail(
                comp,
                "refused_record",
                Some(plan.at),
                format!("{}: {why}", plan.text),
            )),
        }
    }

    /// An ORM projection item, materialized from its rows in memory.
    fn materialized(&self, value: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        if value.get_type().is(projected_item_class(self.py)?) {
            return value.call_method0(pyo3::intern!(self.py, "_ensure"));
        }
        Ok(value.clone())
    }

    /// The cached plan of a field, found without holding the cache's lock
    /// across a Python call (which may release the GIL), and with nothing
    /// dropped under the lock.
    fn how(&self, value: &Bound<'py, PyAny>, segment: &Bound<'py, PyString>) -> PyResult<How> {
        let ty = value.get_type();
        let key = (ty.as_ptr() as usize, segment.as_ptr() as usize);
        if let Some(plan) = self.fields().get(&key) {
            return Ok(plan.how.copy(self.py));
        }
        let how = field_how(self.py, &ty, segment)?;
        let plan = FieldPlan {
            _ty: ty.unbind(),
            how: how.copy(self.py),
        };
        let dropped = {
            let mut cache = self.fields();
            let full = cache.len() >= MAX_FIELD_PLANS;
            let old = if full {
                std::mem::take(&mut *cache)
            } else {
                Default::default()
            };
            let lost = cache.insert(key, plan);
            (old, lost)
        };
        drop(dropped);
        Ok(how)
    }

    fn fields(
        &self,
    ) -> std::sync::MutexGuard<'_, std::collections::HashMap<(usize, usize), FieldPlan>> {
        self.inner
            .fields
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }

    fn truthy(&self, comp: usize, test: &Test, scope: &Scope<'py>) -> Done<bool> {
        let value = self.eval(comp, &test.plan, scope)?;
        let matched = match test.kind {
            TestKind::Truthy => match &value {
                Val::None => false,
                Val::Block(html) => !blank(html),
                Val::Py(found) if self.is_block(&value) => {
                    !blank(found.cast::<PyString>()?.to_str()?)
                }
                Val::Py(found) => found.is_truthy()?,
            },
            TestKind::IsNone => match &value {
                Val::None => true,
                Val::Block(_) => false,
                Val::Py(found) => found.is_none(),
            },
        };
        Ok(matched != test.negated)
    }

    fn branch(
        &mut self,
        comp: usize,
        branches: &[(Option<Test>, Vec<Op>)],
        scope: &Scope<'py>,
        out: &mut String,
    ) -> Done {
        for (test, ops) in branches {
            let taken = match test {
                Some(test) => self.truthy(comp, test, scope)?,
                None => true,
            };
            if taken {
                return self.ops(comp, ops, scope, out);
            }
        }
        Ok(())
    }

    /// The items a `for` loops over, charged against the re-iteration budget.
    fn sequence(
        &mut self,
        comp: usize,
        op: &ForOp,
        value: Val<'py>,
    ) -> Done<Vec<Bound<'py, PyAny>>> {
        let found = match value {
            Val::None => return Ok(Vec::new()),
            Val::Py(found) if !found.is_none() => found,
            Val::Py(_) => return Ok(Vec::new()),
            Val::Block(_) => return Err(self.not_sequence(comp, op, "a block (html)")),
        };
        if found.get_type().is(projected_list_class(self.py)?) {
            found.call_method0(pyo3::intern!(self.py, "_ensure"))?;
        }
        let items: Vec<Bound<'py, PyAny>> = if let Ok(list) = found.cast::<PyList>() {
            list.iter().collect()
        } else if let Ok(tuple) = found.cast::<PyTuple>() {
            tuple.iter().collect()
        } else {
            let what = found.get_type().name()?.to_string();
            return Err(self.not_sequence(comp, op, &what));
        };
        if !self.looped.insert(found.as_ptr() as usize) {
            self.repeated = self.repeated.saturating_add(items.len());
            if self.repeated > MAX_REPEATED_ITERATIONS {
                let message = format!(
                    "more than {MAX_REPEATED_ITERATIONS} repeated loop iterations in one render \
                     (a loop over a list already looped)"
                );
                return Err(fail(
                    comp,
                    "too_many_iterations",
                    Some(op.source.at),
                    message,
                ));
            }
        } else {
            // Kept so its address is not reused by another sequence.
            self.held.push(found);
        }
        Ok(items)
    }

    fn not_sequence(&self, comp: usize, op: &ForOp, what: &str) -> Fail {
        let message = format!(
            "{{% for {} in {} %}}: {} is {what}, not a list; loop over a list or a tuple",
            op.var, op.source.text, op.source.text
        );
        fail(comp, "not_a_sequence", Some(op.source.at), message)
    }

    fn each(&mut self, comp: usize, op: &ForOp, scope: &Scope<'py>, out: &mut String) -> Done {
        let value = self.eval(comp, &op.source, scope)?;
        let items = self.sequence(comp, op, value)?;
        if items.is_empty() {
            return self.ops(comp, &op.empty, scope, out);
        }
        let len = items.len();
        let mut inner = Scope {
            params: scope.params.clone(),
            frames: Vec::with_capacity(scope.frames.len() + 1),
        };
        inner.frames.extend(scope.frames.iter().map(|frame| Frame {
            item: frame.item.clone(),
            index: frame.index,
            len: frame.len,
        }));
        inner.frames.push(Frame {
            item: Val::None,
            index: 0,
            len,
        });
        for (index, item) in items.into_iter().enumerate() {
            if let Some(frame) = inner.frames.last_mut() {
                frame.item = Val::Py(item);
                frame.index = index;
            }
            self.ops(comp, &op.body, &inner, out)?;
        }
        Ok(())
    }

    fn arg(&self, comp: usize, arg: &Arg, scope: &Scope<'py>) -> Done<Val<'py>> {
        match arg {
            Arg::Plan(plan) => self.eval(comp, plan, scope),
            Arg::Const(value) => Ok(Val::Py(value.bind(self.py).clone())),
        }
    }

    fn block(&mut self, comp: usize, ops: &[Op], scope: &Scope<'py>) -> Done<Val<'py>> {
        let mut html = String::new();
        self.ops(comp, ops, scope, &mut html)?;
        Ok(Val::Block(Rc::from(html)))
    }

    fn call(&mut self, comp: usize, op: &UseOp, scope: &Scope<'py>, out: &mut String) -> Done {
        let callee = &self.inner.comps[op.callee];
        let mut params = vec![Val::None; callee.params.len()];
        for &(index, own) in &op.forwarded {
            params[index] = scope.params.get(own).cloned().unwrap_or(Val::None);
        }
        for (index, arg) in &op.args {
            params[*index] = self.arg(comp, arg, scope)?;
        }
        if let Some((index, ops)) = &op.children {
            params[*index] = self.block(comp, ops, scope)?;
        }
        for (index, ops) in &op.sections {
            params[*index] = self.block(comp, ops, scope)?;
        }
        let inner = Scope {
            params,
            frames: Vec::new(),
        };
        self.ops(op.callee, &callee.ops, &inner, out)
    }
}

/// Whether `value` is html: its type is `block_type` or a subclass. The type
/// itself is read, never a `__class__` the value claims.
fn is_block_value(value: &Bound<'_, PyAny>, block_type: &Bound<'_, PyType>) -> bool {
    let ty = value.get_type();
    ty.is(block_type) || ty.is_subclass(block_type).unwrap_or(false)
}

/// A scalar or a sequence, which has no fields to read.
fn is_container(value: &Bound<'_, PyAny>) -> bool {
    value.is_instance_of::<PyString>()
        || value.is_instance_of::<PyInt>()
        || value.is_instance_of::<PyFloat>()
        || value.is_instance_of::<PyList>()
        || value.is_instance_of::<PyTuple>()
}

/// How `segment` of a record of type `ty` is read, or why it is refused.
fn field_how(
    py: Python<'_>,
    ty: &Bound<'_, PyType>,
    segment: &Bound<'_, PyString>,
) -> PyResult<How> {
    let name = ty.name()?.to_string();
    let object_getattribute = OBJECT_GETATTRIBUTE
        .get_or_try_init(py, || {
            Ok::<_, PyErr>(
                py.import("builtins")?
                    .getattr("object")?
                    .getattr("__getattribute__")?
                    .unbind(),
            )
        })?
        .bind(py);
    if ty.hasattr("__getattr__")? || !ty.getattr("__getattribute__")?.is(object_getattribute) {
        return Ok(How::Refused(format!(
            "{name} defines __getattr__ or __getattribute__, so reading it runs its code; {COMPUTE}"
        )));
    }
    let Some(fields) = ty.getattr_opt("__dataclass_fields__")? else {
        return Ok(How::Refused(format!(
            "{name} is not a record: a value read with a dotted path is a Schema, a dataclass \
             or a dict"
        )));
    };
    let found = static_lookup(ty, segment)?;
    if !fields.contains(segment)? {
        return Ok(match found {
            Some(_) => How::Refused(format!("{segment} of {name} is not a field; {COMPUTE}")),
            None => How::Refused(format!("{name} has no field {segment}")),
        });
    }
    let Some(found) = found else {
        return Ok(How::Dict);
    };
    let member = MEMBER_DESCRIPTOR.import(py, "types", "MemberDescriptorType")?;
    if found.get_type().is(member) {
        return Ok(How::Slot(found.unbind()));
    }
    if found.get_type().hasattr("__get__")? {
        return Ok(How::Refused(format!(
            "{segment} of {name} is computed by a property or a descriptor; {COMPUTE}"
        )));
    }
    Ok(How::Dict)
}

/// `segment` as the type's own namespaces hold it, without running code.
fn static_lookup<'py>(
    ty: &Bound<'py, PyType>,
    segment: &Bound<'py, PyString>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let mro = ty.getattr("__mro__")?;
    for klass in mro.cast::<PyTuple>().map_err(PyErr::from)?.iter() {
        let namespace = klass.getattr("__dict__")?;
        if let Ok(found) = namespace.get_item(segment) {
            return Ok(Some(found));
        }
    }
    Ok(None)
}
