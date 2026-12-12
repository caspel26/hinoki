//! `core.PageTemplate`: the page components of one renderer, compiled under
//! their profile, composed through their levels and rendered from Python
//! values (design §4, §9, §13).
//!
//! The levels are given top first (the override directory, the theme, its
//! parent themes, the app templates, the built-ins), each with the kind that
//! decides its profile and its component sources. Every source is compiled
//! with `compile_as` under its profile, then the whole set is composed: every
//! use resolves, no cycle, the depth and size limits, the call sites. Each
//! use site is resolved here once, so a render never looks a name up.
//!
//! Rendering (`pagerender`) walks the compiled tree in Rust and reads values
//! from the Python objects through path plans; the boundary is crossed for
//! every value read and for the scalar text of values that are not `str`,
//! `int`, `float`, `bool` or `None`.

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::Mutex;

use hinoki_template::page::parser::{Body, Given, Node, Read, Slot};
use hinoki_template::page::{
    compile_as, compose, Composition, Kind, Loader, PageError, PageTemplate as Compiled, Profile,
};
use hinoki_template::Pos;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBool, PyDict, PyInt, PyString, PyType};

use crate::pagerender::{self, FieldPlan};

static TEMPLATE_ERROR: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

/// One problem as Python reads it: template, code, line, column, message.
pub(crate) type ProblemTuple = (String, String, Option<u32>, Option<u32>, String);

/// The first segment of a path: a parameter of the component, the item of
/// an enclosing loop (by depth), or a field of `loop`.
#[derive(Clone, Copy, Debug)]
pub(crate) enum Root {
    Param(usize),
    Item(usize),
    Loop(usize, LoopField),
}

#[derive(Clone, Copy, Debug)]
pub(crate) enum LoopField {
    Index,
    First,
    Last,
}

/// A path compiled for rendering: its root and the rest of its segments as
/// interned Python strings, with its text and position for messages.
pub(crate) struct Plan {
    pub root: Root,
    pub rest: Vec<Py<PyString>>,
    pub text: String,
    pub at: Pos,
}

/// Where a value goes, and how it is escaped (`Slot`).
pub(crate) enum Place {
    Text,
    Escaped,
    Url(hinoki_template::context::Address),
}

pub(crate) enum Arg {
    Plan(Plan),
    Const(Py<PyAny>),
}

pub(crate) struct UseOp {
    pub callee: usize,
    pub args: Vec<(usize, Arg)>,
    /// `use parent`: the callee's parameter and the caller's it copies.
    pub forwarded: Vec<(usize, usize)>,
    pub children: Option<(usize, Vec<Op>)>,
    pub sections: Vec<(usize, Vec<Op>)>,
}

pub(crate) struct ForOp {
    pub var: String,
    pub source: Plan,
    pub body: Vec<Op>,
    pub empty: Vec<Op>,
}

pub(crate) struct Test {
    pub plan: Plan,
    pub negated: bool,
}

pub(crate) enum Op {
    Text(String),
    Value(Plan, Place),
    If(Vec<(Option<Test>, Vec<Op>)>),
    For(Box<ForOp>),
    Use(Box<UseOp>),
}

/// A component at one level, ready to render.
pub(crate) struct Comp {
    pub name: String,
    pub file: String,
    pub params: Vec<String>,
    pub required: Vec<bool>,
    pub ops: Vec<Op>,
}

/// Everything a render reads: the components, the component each name
/// resolves to from the top, and the cache of record field plans.
pub(crate) struct Inner {
    pub comps: Vec<Comp>,
    pub top: HashMap<String, usize>,
    pub fields: Mutex<HashMap<(usize, usize), FieldPlan>>,
}

/// The sources of one composition: every template compiled under its
/// profile, listed level by level.
struct Sources {
    labels: Vec<String>,
    compiled: BTreeMap<(String, usize), Result<Compiled, PageError>>,
    listed: Vec<(String, usize)>,
}

impl Loader for Sources {
    fn levels(&self) -> Vec<String> {
        self.labels.clone()
    }

    fn listed(&self) -> Vec<(String, usize)> {
        self.listed.clone()
    }

    fn load(&self, name: &str, level: usize) -> Result<Option<Compiled>, PageError> {
        self.compiled
            .get(&(name.to_owned(), level))
            .cloned()
            .transpose()
    }
}

/// A level as Python gives it: label, kind and `(name, file, source)`.
type LevelArg = (String, String, Vec<(String, String, String)>);

fn profile_of(kind: &str, name: &str) -> PyResult<Profile> {
    match kind {
        "component" => Ok(Profile::component()),
        "override" => Ok(Profile::of(Kind::Override, name)),
        "theme" => Ok(Profile::of(Kind::Theme, name)),
        _ => Err(PyValueError::new_err(format!(
            "unknown kind {kind:?} of a level; the kinds are component, override, theme"
        ))),
    }
}

impl Sources {
    fn new(levels: Vec<LevelArg>) -> PyResult<Self> {
        if levels.is_empty() {
            return Err(PyValueError::new_err(
                "a PageTemplate needs at least one level",
            ));
        }
        let mut sources = Self {
            labels: Vec::with_capacity(levels.len()),
            compiled: BTreeMap::new(),
            listed: Vec::new(),
        };
        for (level, (label, kind, files)) in levels.into_iter().enumerate() {
            for (name, file, source) in files {
                let profile = profile_of(&kind, &name)?;
                let key = (name, level);
                if sources.compiled.contains_key(&key) {
                    return Err(PyValueError::new_err(format!(
                        "component {} is given twice in level {label}",
                        key.0
                    )));
                }
                sources.listed.push(key.clone());
                sources
                    .compiled
                    .insert(key, compile_as(&file, &source, &profile));
            }
            profile_of(&kind, "")?;
            sources.labels.push(label);
        }
        Ok(sources)
    }

    /// Composes the sources, or the problems of every template.
    fn compose(&self) -> Result<Composition, Vec<PageError>> {
        let broken: Vec<PageError> = self
            .compiled
            .values()
            .filter_map(|compiled| compiled.as_ref().err().cloned())
            .collect();
        if !broken.is_empty() {
            return Err(broken);
        }
        compose(self)
    }
}

/// The `TemplateError` for the problems of several templates: the message
/// is the first problem, `problems` lists them all.
pub(crate) fn template_error(
    py: Python<'_>,
    problems: Vec<ProblemTuple>,
    truncated: bool,
) -> PyErr {
    let message = message_of(&problems, truncated);
    template_error_as(py, message, problems, truncated)
}

/// The `TemplateError` with `message` and the problems it stands for.
pub(crate) fn template_error_as(
    py: Python<'_>,
    message: String,
    problems: Vec<ProblemTuple>,
    truncated: bool,
) -> PyErr {
    let build = || -> PyResult<PyErr> {
        let class = TEMPLATE_ERROR.import(py, "hinoki.ui.templates", "TemplateError")?;
        let kwargs = PyDict::new(py);
        kwargs.set_item("problems", problems)?;
        kwargs.set_item("truncated", truncated)?;
        Ok(PyErr::from_value(class.call((message,), Some(&kwargs))?))
    };
    build().unwrap_or_else(|failure| failure)
}

fn message_of(problems: &[ProblemTuple], truncated: bool) -> String {
    let Some(((file, _, line, column, message), rest)) = problems.split_first() else {
        return String::new();
    };
    let located = match line.zip(*column) {
        Some((line, column)) => format!("{file}:{line}:{column}: {message}"),
        None => format!("{file}: {message}"),
    };
    match (rest.len(), truncated) {
        (0, false) => located,
        (_, true) => format!("{located} (and more problems)"),
        (1, false) => format!("{located} (and 1 more problem)"),
        (more, false) => format!("{located} (and {more} more problems)"),
    }
}

fn page_errors(py: Python<'_>, errors: Vec<PageError>) -> PyErr {
    let truncated = errors.iter().any(|error| error.truncated);
    let problems = errors
        .into_iter()
        .flat_map(|error| {
            let template = error.template;
            error.problems.into_iter().map(move |issue| {
                (
                    template.clone(),
                    issue.code.as_str().to_owned(),
                    issue.at.map(|at| at.line),
                    issue.at.map(|at| at.column),
                    issue.message,
                )
            })
        })
        .collect();
    template_error(py, problems, truncated)
}

type Key = (String, usize);
type SiteKey = (Key, u32, u32);

/// What each component takes: its own parameters and, through each `use
/// parent`, what the version below takes that the tag does not give,
/// required there unless the `use parent` is guarded by a test on it
/// (the rule of `hinoki_template::page::calls`).
struct Takes<'a> {
    templates: &'a BTreeMap<Key, Compiled>,
    parents: HashMap<Key, Vec<(Pos, Key, Vec<String>)>>,
    done: HashMap<Key, BTreeMap<String, bool>>,
}

impl Takes<'_> {
    fn of(&mut self, key: &Key) -> BTreeMap<String, bool> {
        if let Some(found) = self.done.get(key) {
            return found.clone();
        }
        let template = &self.templates[key];
        let mut takes: BTreeMap<String, bool> = template
            .inferred
            .params
            .iter()
            .map(|(name, param)| (name.clone(), param.required))
            .collect();
        for (at, callee, forwarded) in self.parents.get(key).cloned().unwrap_or_default() {
            let below = self.of(&callee);
            let guards = template.inferred.use_guards.get(&at);
            for name in forwarded {
                let guarded = guards.is_some_and(|g: &BTreeSet<String>| g.contains(&name));
                let required = below.get(&name).copied().unwrap_or(false) && !guarded;
                *takes.entry(name).or_insert(false) |= required;
            }
        }
        self.done.insert(key.clone(), takes.clone());
        takes
    }
}

/// Builds the render tree of one component.
struct Builder<'a, 'py> {
    py: Python<'py>,
    key: &'a Key,
    params: &'a [String],
    all_params: &'a [Vec<String>],
    sites: &'a HashMap<SiteKey, (usize, Vec<String>)>,
    loops: Vec<String>,
}

fn position(names: &[String], name: &str) -> Option<usize> {
    names.iter().position(|known| known == name)
}

impl<'py> Builder<'_, 'py> {
    fn plan(&self, read: &Read) -> Plan {
        let segments = &read.path.segments;
        let first = segments[0].as_str();
        let depth = self.loops.iter().rposition(|var| var == first);
        let (root, skip) = match (read.local, depth) {
            (true, Some(depth)) => (Root::Item(depth), 1),
            (true, None) => (self.loop_root(segments), segments.len()),
            (false, _) => (
                Root::Param(position(self.params, first).unwrap_or(usize::MAX)),
                1,
            ),
        };
        Plan {
            root,
            rest: segments[skip.min(segments.len())..]
                .iter()
                .map(|segment| PyString::intern(self.py, segment).unbind())
                .collect(),
            text: read.path.text(),
            at: read.at,
        }
    }

    fn loop_root(&self, segments: &[String]) -> Root {
        let depth = self.loops.len().saturating_sub(1);
        let field = match segments.get(1).map(String::as_str) {
            Some("first") => LoopField::First,
            Some("last") => LoopField::Last,
            _ => LoopField::Index,
        };
        Root::Loop(depth, field)
    }

    fn nodes(&mut self, nodes: &[Node]) -> Vec<Op> {
        nodes.iter().map(|node| self.node(node)).collect()
    }

    fn node(&mut self, node: &Node) -> Op {
        match node {
            Node::Text(text) => Op::Text(text.clone()),
            Node::Output(read) => Op::Value(self.plan(read), place_of(read.slot.as_ref())),
            Node::If { branches, .. } => Op::If(
                branches
                    .iter()
                    .map(|branch| {
                        let test = branch.test.as_ref().map(|read| Test {
                            plan: self.plan(read),
                            negated: branch.negated,
                        });
                        (test, self.nodes(&branch.nodes))
                    })
                    .collect(),
            ),
            Node::For {
                var,
                iter,
                body,
                empty,
                ..
            } => self.for_op(var, iter, body, empty.as_ref().map(|(_, nodes)| nodes)),
            Node::Use {
                attrs, body, at, ..
            } => self.use_op(attrs, body.as_ref(), *at),
        }
    }

    fn for_op(&mut self, var: &str, iter: &Read, body: &[Node], empty: Option<&Vec<Node>>) -> Op {
        let source = self.plan(iter);
        self.loops.push(var.to_owned());
        let body = self.nodes(body);
        self.loops.pop();
        let empty = empty.map(|nodes| self.nodes(nodes)).unwrap_or_default();
        Op::For(Box::new(ForOp {
            var: var.to_owned(),
            source,
            body,
            empty,
        }))
    }

    fn constant(&self, given: &Given) -> Option<Py<PyAny>> {
        let py = self.py;
        match given {
            Given::Read(_) => None,
            Given::Text(text) => Some(PyString::new(py, text).into_any().unbind()),
            Given::Bool(flag) => Some(PyBool::new(py, *flag).to_owned().into_any().unbind()),
            Given::Int(number) => Some(PyInt::new(py, *number).into_any().unbind()),
        }
    }

    fn use_op(
        &mut self,
        attrs: &[hinoki_template::page::parser::Attr],
        body: Option<&Body>,
        at: Pos,
    ) -> Op {
        let site = (self.key.clone(), at.line, at.column);
        let Some((callee, forwarded)) = self.sites.get(&site) else {
            return Op::Text(String::new());
        };
        let callee_params = &self.all_params[*callee];
        let mut op = UseOp {
            callee: *callee,
            args: Vec::new(),
            forwarded: forwarded
                .iter()
                .filter_map(|name| {
                    Some((position(callee_params, name)?, position(self.params, name)?))
                })
                .collect(),
            children: None,
            sections: Vec::new(),
        };
        for attr in attrs {
            let Some(index) = position(callee_params, &attr.name) else {
                continue;
            };
            let arg = match (&attr.value, self.constant(&attr.value)) {
                (Given::Read(read), _) => Arg::Plan(self.plan(read)),
                (_, Some(value)) => Arg::Const(value),
                (_, None) => continue,
            };
            op.args.push((index, arg));
        }
        if let Some(body) = body {
            self.body(&mut op, callee_params, body);
        }
        Op::Use(Box::new(op))
    }

    fn body(&mut self, op: &mut UseOp, callee_params: &[String], body: &Body) {
        if body.gives_children() {
            if let Some(index) = position(callee_params, "children") {
                op.children = Some((index, self.nodes(&body.children)));
            }
        }
        for section in &body.sections {
            if let Some(index) = position(callee_params, &section.name) {
                let ops = self.nodes(&section.nodes);
                op.sections.push((index, ops));
            }
        }
    }
}

fn place_of(slot: Option<&Slot>) -> Place {
    match slot {
        Some(Slot::Url(address)) => Place::Url(address.clone()),
        Some(Slot::Escaped) => Place::Escaped,
        Some(Slot::Text) | None => Place::Text,
    }
}

/// The resolved use sites, keyed by their component and position, and the
/// `use parent` edges with what they forward.
type Edges = (
    HashMap<SiteKey, (Key, Vec<String>)>,
    HashMap<Key, Vec<(Pos, Key, Vec<String>)>>,
);

fn edges(composition: &Composition) -> Edges {
    let mut sites = HashMap::new();
    let mut parents: HashMap<Key, Vec<(Pos, Key, Vec<String>)>> = HashMap::new();
    for call in &composition.calls {
        let key = (call.caller.clone(), call.at.line, call.at.column);
        sites.insert(key, (call.callee.clone(), call.forwarded.clone()));
        if call.caller.0 == call.callee.0 && call.callee.1 > call.caller.1 {
            parents.entry(call.caller.clone()).or_default().push((
                call.at,
                call.callee.clone(),
                call.forwarded.clone(),
            ));
        }
    }
    (sites, parents)
}

fn build(py: Python<'_>, templates: &BTreeMap<Key, Compiled>, composition: &Composition) -> Inner {
    let (sites, parents) = edges(composition);
    let keys: Vec<Key> = templates.keys().cloned().collect();
    let index: HashMap<&Key, usize> = keys.iter().enumerate().map(|(i, k)| (k, i)).collect();
    let sites: HashMap<SiteKey, (usize, Vec<String>)> = sites
        .into_iter()
        .filter_map(|(site, (callee, forwarded))| Some((site, (*index.get(&callee)?, forwarded))))
        .collect();
    let mut takes = Takes {
        templates,
        parents,
        done: HashMap::new(),
    };
    let taken: Vec<BTreeMap<String, bool>> = keys.iter().map(|key| takes.of(key)).collect();
    let all_params: Vec<Vec<String>> = taken.iter().map(|t| t.keys().cloned().collect()).collect();
    let comps = keys
        .iter()
        .enumerate()
        .map(|(i, key)| {
            let mut builder = Builder {
                py,
                key,
                params: &all_params[i],
                all_params: &all_params,
                sites: &sites,
                loops: Vec::new(),
            };
            let template = &templates[key];
            Comp {
                name: key.0.clone(),
                file: template.name.clone(),
                params: all_params[i].clone(),
                required: taken[i].values().copied().collect(),
                ops: builder.nodes(&template.nodes),
            }
        })
        .collect();
    let mut top = HashMap::new();
    for (i, key) in keys.iter().enumerate() {
        let best = top.entry(key.0.clone()).or_insert(i);
        if keys[*best].1 > key.1 {
            *best = i;
        }
    }
    Inner {
        comps,
        top,
        fields: Mutex::new(HashMap::new()),
    }
}

/// A use site as `calls()` lists it: caller, its level, line, column,
/// callee, its level, and the names `use parent` forwards.
type CallTuple = (String, usize, u32, u32, String, usize, Vec<String>);

/// The page components of one renderer, checked when built.
#[pyclass(name = "PageTemplate", module = "hinoki.core", frozen)]
pub struct PageTemplate {
    inner: Inner,
    calls: Vec<CallTuple>,
}

#[pymethods]
impl PageTemplate {
    /// Compiles every source under the profile of its level's kind and
    /// composes them; raises `hinoki.ui.TemplateError` listing every
    /// problem, and `ValueError` for a malformed set of levels.
    #[new]
    fn new(py: Python<'_>, levels: Vec<LevelArg>) -> PyResult<Self> {
        let sources = Sources::new(levels)?;
        let composition = sources
            .compose()
            .map_err(|errors| page_errors(py, errors))?;
        let templates: BTreeMap<Key, Compiled> = sources
            .compiled
            .into_iter()
            .filter_map(|(key, compiled)| Some((key, compiled.ok()?)))
            .collect();
        let calls = composition
            .calls
            .iter()
            .map(|call| {
                (
                    call.caller.0.clone(),
                    call.caller.1,
                    call.at.line,
                    call.at.column,
                    call.callee.0.clone(),
                    call.callee.1,
                    call.forwarded.clone(),
                )
            })
            .collect();
        Ok(Self {
            inner: build(py, &templates, &composition),
            calls,
        })
    }

    /// Every resolved use site.
    fn calls(&self) -> Vec<CallTuple> {
        self.calls.clone()
    }

    /// The parameters of the component `name` resolves to from the top, as
    /// `(name, required)`; an unknown name raises `TemplateError`.
    fn parameters(&self, py: Python<'_>, name: &str) -> PyResult<Vec<(String, bool)>> {
        let comp = pagerender::resolve(py, &self.inner, name)?;
        let comp = &self.inner.comps[comp];
        Ok(comp
            .params
            .iter()
            .cloned()
            .zip(comp.required.iter().copied())
            .collect())
    }

    /// Renders the component `name` with `values`: instances of
    /// `block_type` (a `str` subclass) are html placed in text; datetimes
    /// are shown in `timezone`. Returns the html and the names of the address
    /// values replaced by `about:invalid`.
    fn render(
        &self,
        py: Python<'_>,
        name: &str,
        values: &Bound<'_, PyDict>,
        block_type: &Bound<'_, PyType>,
        timezone: &Bound<'_, PyAny>,
    ) -> PyResult<(String, Vec<String>)> {
        pagerender::render(py, &self.inner, name, values, block_type, timezone)
    }
}
