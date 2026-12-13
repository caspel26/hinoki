//! Composition of page components (design §4.6, §6.4, §9.4).
//!
//! Every `use` names its component literally, so the whole call graph is
//! known when a worker starts, and is checked once:
//!
//! - **Resolution.** A `Loader` gives component templates by (name, level);
//!   level 0 is the top of the chain (the override directory), the last
//!   level the built-ins. `{% use X %}` resolves `X` at the first level that
//!   has it; `{% use parent %}` in the file of `X` at level `n` resolves `X`
//!   at the first level below `n`. Each (name, level) is loaded at most
//!   once, and at most `MAX_COMPONENTS` are. A name nothing resolves, and a
//!   `use parent` with nothing below, are problems at the tag; they do not
//!   stop the checks below, which cover every component outside a cycle.
//! - **Cycles.** The graph is keyed on (name, level), so a theme `Panel`
//!   that uses its parent, which uses `Panel` again, is a cycle; it is
//!   refused with the chain.
//! - **Forwarding.** `use parent` forwards every value and section the
//!   overriding component received, except those its tag gives itself.
//! - **Depth.** Components nest at most `MAX_DEPTH` (16) levels deep, counted
//!   as rendered: a component used inside a section body renders inside the
//!   component that places the section, so it counts below that one.
//! - **Size.** The expanded size of every component as a page is at most
//!   `MAX_COMPOSED_NODES`. A section placed `k` times counts `k` times, through
//!   every level, so `{{ children }}{{ children }}` nested 20 times is caught
//!   here. A placement inside a `for` counts once (the length is data); the
//!   output cap bounds it when rendering.
//!
//! Size and depth are computed bottom-up, without recursion over the call
//! graph, as an affine form per component: a constant plus, for each name the
//! component places, a factor applied to what the caller binds to that name
//! (sums and products for size, maxima and sums for depth).

use std::collections::{BTreeMap, BTreeSet, HashMap};

use crate::error::Pos;
use crate::limits::MAX_DEPTH;
use crate::page::calls::{self, Resolved};
use crate::page::error::{suggest, Code, Issue, Issues, PageError};
use crate::page::parser::{Attr, Body, Given, Node};
use crate::page::usetag::Target;
use crate::page::PageTemplate;

/// The most nodes a composed page may expand to.
pub const MAX_COMPOSED_NODES: u64 = 1_000_000;

/// The most nodes the composed tree of a page may hold, each component's
/// template counted once per use, a section once per instance (design §9.4,
/// "100,000 per composed tree", apart from the expanded size above).
pub const MAX_COMPOSED_TREE_NODES: u64 = 100_000;

/// The most use sites a message's chain keeps.
const MAX_CHAIN: usize = 64;

/// The most components one composition loads.
pub const MAX_COMPONENTS: usize = 10_000;

/// Where component templates come from: levels, top first (the app
/// override directory, the theme, its parent themes, the app templates, the
/// built-ins), each holding templates by component name. The bindings
/// implement it over directories; `Library` over templates in memory.
pub trait Loader {
    /// The levels, top first, as messages name them.
    fn levels(&self) -> Vec<String>;
    /// Every component a level holds, each checked even when nothing uses it.
    fn listed(&self) -> Vec<(String, usize)>;
    /// The compiled template of `name` at `level`; `Ok(None)` when the
    /// level has no such component, `Err` when it has one that does not
    /// compile.
    fn load(&self, name: &str, level: usize) -> Result<Option<PageTemplate>, PageError>;
}

/// Composes every component the loader lists, and every component they
/// reach: resolves each use through the levels (loading each (name, level)
/// at most once), refuses cycles, checks depth, sizes and call sites. A name
/// that resolves nothing is reported, and the rest is checked all the same.
/// The problems are grouped by the template that holds them.
pub fn compose(loader: &dyn Loader) -> Result<Composition, Vec<PageError>> {
    let mut composer = Composer::new(loader);
    for (name, level) in loader.listed() {
        composer.entry(&name, level);
    }
    composer.compose()
}

/// A component and the template found for it at one level of the chain.
#[derive(Clone, Debug)]
pub struct Component {
    pub name: String,
    pub level: usize,
    pub template: PageTemplate,
}

/// A use site resolved: the component whose template holds it, where, the
/// component it renders and, for `use parent`, the names it forwards.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Call {
    pub caller: (String, usize),
    pub at: Pos,
    pub callee: (String, usize),
    pub forwarded: Vec<String>,
}

/// The checked call graph: every call, the expanded size and the depth of
/// every component rendered as a page, and what every component takes: its
/// parameters and, through each `use parent`, those of the version below
/// that the tag does not give, each with whether a caller must give it.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Composition {
    pub calls: Vec<Call>,
    pub sizes: BTreeMap<(String, usize), u64>,
    pub depths: BTreeMap<(String, usize), u64>,
    pub takes: BTreeMap<(String, usize), BTreeMap<String, bool>>,
}

/// Component templates in memory, by name and level: a `Loader` that lists
/// every template it holds, in the order they were added.
#[derive(Clone, Debug, Default)]
pub struct Library {
    labels: Vec<String>,
    templates: BTreeMap<(String, usize), PageTemplate>,
    listed: Vec<(String, usize)>,
}

/// What a (name, level) holds once asked for.
#[derive(Clone, Copy, Debug)]
enum Entry {
    Found(usize),
    Missing,
    /// It exists and does not compile, or it was not loaded: past
    /// `MAX_COMPONENTS`.
    Unusable,
}

/// The components of one composition, loaded from a `Loader` on demand.
struct Composer<'a> {
    loader: &'a dyn Loader,
    labels: Vec<String>,
    components: Vec<Component>,
    index: BTreeMap<(String, usize), Entry>,
    known: BTreeSet<String>,
    broken: Vec<PageError>,
    overflow: bool,
}

/// A resolved use site.
struct Site {
    caller: usize,
    at: Pos,
    callee: usize,
    parent: bool,
}

#[derive(Default)]
struct Graph {
    sites: Vec<Site>,
    by_tag: HashMap<(usize, u32, u32), usize>,
    callees: Vec<BTreeSet<usize>>,
}

impl Graph {
    fn add(&mut self, caller: usize, at: Pos, callee: usize, parent: bool) {
        self.by_tag
            .insert((caller, at.line, at.column), self.sites.len());
        self.sites.push(Site {
            caller,
            at,
            callee,
            parent,
        });
        if self.callees.len() <= caller {
            self.callees.resize(caller + 1, BTreeSet::new());
        }
        self.callees[caller].insert(callee);
    }
}

/// A count and the use sites that lead to it, outermost first.
#[derive(Clone, Debug, Default)]
struct Val {
    n: u64,
    chain: Vec<usize>,
}

impl Val {
    fn of(n: u64) -> Self {
        Self {
            n,
            chain: Vec::new(),
        }
    }
}

/// A constant plus, per placed name, a factor on what the name is bound to.
#[derive(Clone, Debug, Default)]
struct Form {
    a: Val,
    m: BTreeMap<String, Val>,
}

/// How sizes or depths combine.
trait Measure {
    /// What one plain node counts.
    const NODE: u64;
    /// The factor of a name placed once.
    const ONE: u64;
    fn add(a: u64, b: u64) -> u64;
    fn mul(a: u64, b: u64) -> u64;
    /// What a component frame adds around its form.
    fn frame(form: Form, site: usize) -> Form;
}

struct Size;
struct Depth;

fn prepend(val: &mut Val, site: usize) {
    val.chain.insert(0, site);
    val.chain.truncate(MAX_CHAIN);
}

impl Measure for Size {
    const NODE: u64 = 1;
    const ONE: u64 = 1;
    fn add(a: u64, b: u64) -> u64 {
        a.saturating_add(b)
    }
    fn mul(a: u64, b: u64) -> u64 {
        a.saturating_mul(b)
    }
    /// The use node itself.
    fn frame(mut form: Form, site: usize) -> Form {
        form.a.n = form.a.n.saturating_add(1);
        prepend(&mut form.a, site);
        form.m.values_mut().for_each(|val| prepend(val, site));
        form
    }
}

impl Measure for Depth {
    const NODE: u64 = 0;
    const ONE: u64 = 0;
    fn add(a: u64, b: u64) -> u64 {
        a.max(b)
    }
    fn mul(a: u64, b: u64) -> u64 {
        a.saturating_add(b)
    }
    /// Everything inside a component, its sections included, is one level
    /// deeper.
    fn frame(mut form: Form, site: usize) -> Form {
        for val in std::iter::once(&mut form.a).chain(form.m.values_mut()) {
            val.n = val.n.saturating_add(1);
            prepend(val, site);
        }
        form
    }
}

fn add<M: Measure>(x: Val, y: Val) -> Val {
    let n = M::add(x.n, y.n);
    let chain = if y.n > x.n { y.chain } else { x.chain };
    Val { n, chain }
}

fn mul<M: Measure>(x: &Val, y: &Val) -> Val {
    let mut chain = x.chain.clone();
    chain.extend(&y.chain);
    chain.truncate(MAX_CHAIN);
    Val {
        n: M::mul(x.n, y.n),
        chain,
    }
}

impl Form {
    fn value(a: Val) -> Self {
        Self {
            a,
            m: BTreeMap::new(),
        }
    }

    fn constant<M: Measure>() -> Self {
        Self::value(Val::of(M::NODE))
    }

    fn placement<M: Measure>(name: &str) -> Self {
        let mut form = Self::value(Val::of(0));
        form.m.insert(name.to_owned(), Val::of(M::ONE));
        form
    }

    fn plus<M: Measure>(mut self, other: Form) -> Self {
        self.a = add::<M>(std::mem::take(&mut self.a), other.a);
        for (name, val) in other.m {
            let mine = self.m.remove(&name);
            let sum = match mine {
                Some(mine) => add::<M>(mine, val),
                None => val,
            };
            self.m.insert(name, sum);
        }
        self
    }

    fn scale<M: Measure>(&self, k: &Val) -> Self {
        Self {
            a: mul::<M>(k, &self.a),
            m: self
                .m
                .iter()
                .map(|(name, val)| (name.clone(), mul::<M>(k, val)))
                .collect(),
        }
    }

    /// The form as a page: every placed name holds one plain value.
    fn total<M: Measure>(&self) -> Val {
        let node = Val::of(M::NODE);
        self.m
            .values()
            .fold(self.a.clone(), |sum, k| add::<M>(sum, mul::<M>(k, &node)))
    }
}

/// The use tags of a tree, in every block and body.
fn use_sites<'a>(nodes: &'a [Node], out: &mut Vec<(&'a Target, Pos, bool)>) {
    for node in nodes {
        match node {
            Node::If { branches, .. } => branches.iter().for_each(|b| use_sites(&b.nodes, out)),
            Node::For { body, empty, .. } => {
                use_sites(body, out);
                empty.iter().for_each(|(_, nodes)| use_sites(nodes, out));
            }
            Node::Use {
                target, body, at, ..
            } => {
                out.push((target, *at, body.is_none()));
                body.iter().for_each(|body| body_sites(body, out));
            }
            Node::Text(_) | Node::Output(_) => {}
        }
    }
}

fn body_sites<'a>(body: &'a Body, out: &mut Vec<(&'a Target, Pos, bool)>) {
    use_sites(&body.children, out);
    for section in &body.sections {
        use_sites(&section.nodes, out);
    }
}

/// The names a use site gives: its attributes, `children` for a body that
/// holds more than blanks, and
/// its sections.
fn given_names<'a>(attrs: &'a [Attr], body: Option<&'a Body>) -> BTreeSet<&'a str> {
    let mut names: BTreeSet<&str> = attrs.iter().map(|attr| attr.name.as_str()).collect();
    if let Some(body) = body {
        if body.gives_children() {
            names.insert("children");
        }
        names.extend(body.sections.iter().map(|s| s.name.as_str()));
    }
    names
}

/// Computes the form of one component's template, from the forms of the
/// components it uses.
struct Walker<'a, M: Measure> {
    graph: &'a Graph,
    forms: &'a [Form],
    caller: usize,
    measure: std::marker::PhantomData<M>,
}

impl<M: Measure> Walker<'_, M> {
    fn nodes(&self, nodes: &[Node]) -> Form {
        nodes.iter().fold(Form::default(), |form, node| {
            form.plus::<M>(self.node(node))
        })
    }

    fn node(&self, node: &Node) -> Form {
        match node {
            Node::Text(_) => Form::constant::<M>(),
            Node::Output(read) if read.local => Form::constant::<M>(),
            Node::Output(read) => Form::placement::<M>(&read.path.segments[0]),
            Node::If { branches, .. } => branches.iter().fold(Form::constant::<M>(), |form, b| {
                form.plus::<M>(self.nodes(&b.nodes))
            }),
            Node::For { body, empty, .. } => {
                let form = Form::constant::<M>().plus::<M>(self.nodes(body));
                match empty {
                    Some((_, nodes)) => form.plus::<M>(self.nodes(nodes)),
                    None => form,
                }
            }
            Node::Use {
                attrs, body, at, ..
            } => self.used(attrs, body.as_ref(), *at),
        }
    }

    /// What each name of the callee is bound to at a use site.
    fn bindings(&self, attrs: &[Attr], body: Option<&Body>) -> BTreeMap<String, Form> {
        let mut bound = BTreeMap::new();
        for attr in attrs {
            let form = match &attr.value {
                Given::Read(read) if !read.local => Form::placement::<M>(&read.path.segments[0]),
                _ => Form::constant::<M>(),
            };
            bound.insert(attr.name.clone(), form);
        }
        if let Some(body) = body {
            if body.gives_children() {
                bound.insert("children".to_owned(), self.nodes(&body.children));
            }
            for section in &body.sections {
                bound.insert(section.name.clone(), self.nodes(&section.nodes));
            }
        }
        bound
    }

    fn used(&self, attrs: &[Attr], body: Option<&Body>, at: Pos) -> Form {
        let key = (self.caller, at.line, at.column);
        let Some(&id) = self.graph.by_tag.get(&key) else {
            return Form::constant::<M>();
        };
        let site = &self.graph.sites[id];
        let callee = &self.forms[site.callee];
        let bound = self.bindings(attrs, body);
        let mut form = Form::value(callee.a.clone());
        for (name, k) in &callee.m {
            let term = match bound.get(name) {
                Some(given) => given.scale::<M>(k),
                // `use parent` forwards what the overriding component got.
                None if site.parent => Form::placement::<M>(name).scale::<M>(k),
                None => Form::value(mul::<M>(k, &Val::of(M::NODE))),
            };
            form = form.plus::<M>(term);
        }
        M::frame(form, id)
    }
}

impl Library {
    /// An empty library whose levels are named by `labels`, top first (for
    /// example the app override directory, the theme, its parent themes, the
    /// app templates and the built-ins).
    pub fn new(labels: Vec<String>) -> Self {
        Self {
            labels,
            ..Self::default()
        }
    }

    /// Adds the template of `name` at `level`. False, and nothing added, when
    /// the level does not exist or already has a template of that name.
    pub fn add(&mut self, name: &str, level: usize, template: PageTemplate) -> bool {
        let key = (name.to_owned(), level);
        if level >= self.labels.len() || self.templates.contains_key(&key) {
            return false;
        }
        self.listed.push(key.clone());
        self.templates.insert(key, template);
        true
    }

    /// Composes every template of the library (`compose`).
    pub fn compose(&self) -> Result<Composition, Vec<PageError>> {
        compose(self)
    }
}

impl Loader for Library {
    fn levels(&self) -> Vec<String> {
        self.labels.clone()
    }

    fn listed(&self) -> Vec<(String, usize)> {
        self.listed.clone()
    }

    fn load(&self, name: &str, level: usize) -> Result<Option<PageTemplate>, PageError> {
        Ok(self.templates.get(&(name.to_owned(), level)).cloned())
    }
}

impl<'a> Composer<'a> {
    fn new(loader: &'a dyn Loader) -> Self {
        let known = loader.listed().into_iter().map(|(name, _)| name).collect();
        Self {
            loader,
            labels: loader.levels(),
            components: Vec::new(),
            index: BTreeMap::new(),
            known,
            broken: Vec::new(),
            overflow: false,
        }
    }

    /// What `name` at `level` holds, loading it the first time.
    fn entry(&mut self, name: &str, level: usize) -> Entry {
        let key = (name.to_owned(), level);
        if let Some(&entry) = self.index.get(&key) {
            return entry;
        }
        let entry = self.load(name, level);
        self.index.insert(key, entry);
        entry
    }

    fn load(&mut self, name: &str, level: usize) -> Entry {
        if self.components.len() >= MAX_COMPONENTS {
            self.overflow = true;
            return Entry::Unusable;
        }
        match self.loader.load(name, level) {
            Ok(None) => Entry::Missing,
            Ok(Some(template)) => {
                self.known.insert(name.to_owned());
                self.components.push(Component {
                    name: name.to_owned(),
                    level,
                    template,
                });
                Entry::Found(self.components.len() - 1)
            }
            Err(error) => {
                self.broken.push(error);
                Entry::Unusable
            }
        }
    }

    /// The component `name` at the first level from `from` down that has
    /// it: `Ok(None)` when none has it, `Err(())` when the first that has it
    /// is unusable (already reported).
    fn resolve(&mut self, name: &str, from: usize) -> Result<Option<usize>, ()> {
        for level in from..self.labels.len() {
            match self.entry(name, level) {
                Entry::Found(index) => return Ok(Some(index)),
                Entry::Missing => continue,
                Entry::Unusable => return Err(()),
            }
        }
        Ok(None)
    }

    fn key(&self, index: usize) -> (String, usize) {
        let component = &self.components[index];
        (component.name.clone(), component.level)
    }

    fn label(&self, index: usize) -> String {
        let component = &self.components[index];
        format!("{}@{}", component.name, self.labels[component.level])
    }

    fn unresolved(&self, caller: usize, target: &Target, bodiless: bool) -> String {
        let component = &self.components[caller];
        let Target::Name(name) = target else {
            return format!(
                "{{% use parent %}} at the last level: no component {} below the {} one",
                component.name, self.labels[component.level]
            );
        };
        let hint = suggest(name, self.known.iter().map(String::as_str))
            .map(|found| format!(" did you mean {found}?"))
            .unwrap_or_default();
        let close = if bodiless { "/%}" } else { "%}" };
        format!(
            "{{% use {name} {close}: no component named {name};{hint} (looked in {})",
            self.labels.join(", ")
        )
    }

    /// The use sites of a component, owned, since resolving loads more.
    fn sites_of(&self, caller: usize) -> Vec<(Target, Pos, bool)> {
        let mut sites = Vec::new();
        use_sites(&self.components[caller].template.nodes, &mut sites);
        sites
            .into_iter()
            .map(|(target, at, bodiless)| (target.clone(), at, bodiless))
            .collect()
    }

    /// Resolves every use site, loading what they reach; a site that
    /// resolves nothing is a problem.
    fn graph(&mut self, issues: &mut BTreeMap<usize, Issues>) -> Graph {
        let mut graph = Graph::default();
        let mut caller = 0;
        while caller < self.components.len() {
            for (target, at, bodiless) in self.sites_of(caller) {
                let (name, from) = {
                    let component = &self.components[caller];
                    match &target {
                        Target::Name(name) => (name.clone(), 0),
                        Target::Parent => (component.name.clone(), component.level + 1),
                    }
                };
                let callee = match self.resolve(&name, from) {
                    Ok(Some(callee)) => callee,
                    Ok(None) => {
                        let code = match target {
                            Target::Name(_) => Code::UnknownComponent,
                            Target::Parent => Code::NoParent,
                        };
                        let message = self.unresolved(caller, &target, bodiless);
                        let issue = Issue::new(code, Some(at), message);
                        issues.entry(caller).or_default().push(issue);
                        continue;
                    }
                    Err(()) => continue,
                };
                graph.add(caller, at, callee, matches!(target, Target::Parent));
            }
            caller += 1;
        }
        graph.callees.resize(self.components.len(), BTreeSet::new());
        graph
    }

    /// The components in an order where each comes after those it uses, and
    /// those left over, which use a cycle or are in one.
    fn order(&self, graph: &Graph) -> (Vec<usize>, BTreeSet<usize>) {
        let count = self.components.len();
        let mut pending: Vec<usize> = graph.callees.iter().map(BTreeSet::len).collect();
        let mut callers = vec![Vec::new(); count];
        for (caller, callees) in graph.callees.iter().enumerate() {
            callees
                .iter()
                .for_each(|&callee| callers[callee].push(caller));
        }
        let mut ready: Vec<usize> = (0..count).filter(|&i| pending[i] == 0).collect();
        let mut order = Vec::with_capacity(count);
        while let Some(done) = ready.pop() {
            order.push(done);
            for &caller in &callers[done] {
                pending[caller] -= 1;
                if pending[caller] == 0 {
                    ready.push(caller);
                }
            }
        }
        let left = (0..count).filter(|&i| pending[i] > 0).collect();
        (order, left)
    }

    /// A cycle reached from `start` through the components left over.
    fn cycle(graph: &Graph, start: usize, left: &BTreeSet<usize>) -> Option<Vec<usize>> {
        let mut path = vec![start];
        loop {
            let last = *path.last()?;
            let next = graph.callees[last].iter().find(|c| left.contains(c))?;
            if let Some(found) = path.iter().position(|seen| seen == next) {
                return Some(path.split_off(found));
            }
            path.push(*next);
        }
    }

    /// The message of a cycle, from its first component in level order, with
    /// levels shown when it crosses levels or goes through `use parent`.
    fn cycle_issue(&self, graph: &Graph, mut cycle: Vec<usize>) -> (usize, Issue) {
        let first = (0..cycle.len())
            .min_by_key(|&i| self.key(cycle[i]).1 * self.components.len() + cycle[i])
            .unwrap_or(0);
        cycle.rotate_left(first);
        let edge = |from: usize, to: usize| {
            graph
                .sites
                .iter()
                .find(|site| site.caller == from && site.callee == to)
        };
        let levelled = cycle
            .iter()
            .any(|&c| self.components[c].level != self.components[cycle[0]].level);
        // A `use parent` edge goes down a level, so a cycle through one
        // always crosses levels; the component it reaches is marked.
        let mut names = vec![self.cycle_name(cycle[0], levelled)];
        for i in 1..=cycle.len() {
            let (from, to) = (cycle[i - 1], cycle[i % cycle.len()]);
            let mut name = self.cycle_name(to, levelled);
            if edge(from, to).is_some_and(|site| site.parent) {
                name.push_str(" (use parent)");
            }
            names.push(name);
        }
        let at = edge(cycle[0], cycle[1 % cycle.len()]).map(|site| site.at);
        let message = format!("component cycle: {}", names.join(" -> "));
        (cycle[0], Issue::new(Code::ComponentCycle, at, message))
    }

    fn cycle_name(&self, component: usize, levelled: bool) -> String {
        if levelled {
            self.label(component)
        } else {
            self.components[component].name.clone()
        }
    }

    fn cycles(
        &self,
        graph: &Graph,
        mut left: BTreeSet<usize>,
        issues: &mut BTreeMap<usize, Issues>,
    ) {
        while let Some(&start) = left.first() {
            let Some(cycle) = Self::cycle(graph, start, &left) else {
                left.remove(&start);
                continue;
            };
            cycle.iter().for_each(|c| {
                left.remove(c);
            });
            let (owner, issue) = self.cycle_issue(graph, cycle);
            issues.entry(owner).or_default().push(issue);
        }
    }

    fn forms<M: Measure>(&self, graph: &Graph, order: &[usize]) -> Vec<Form> {
        let mut forms = vec![Form::default(); self.components.len()];
        for &caller in order {
            let walker: Walker<'_, M> = Walker {
                graph,
                forms: &forms,
                caller,
                measure: std::marker::PhantomData,
            };
            let form = walker.nodes(&self.components[caller].template.nodes);
            forms[caller] = form;
        }
        forms
    }

    /// The names each `use parent` forwards: every parameter the version
    /// below takes that the tag does not give (design §4.3).
    fn calls(&self, graph: &Graph, takes: &[BTreeMap<String, bool>]) -> Vec<Call> {
        let mut given: HashMap<(usize, u32, u32), BTreeSet<String>> = HashMap::new();
        for (caller, component) in self.components.iter().enumerate() {
            collect_given(&component.template.nodes, caller, &mut given);
        }
        graph
            .sites
            .iter()
            .map(|site| {
                let key = (site.caller, site.at.line, site.at.column);
                let names = given.get(&key);
                let forwarded = match site.parent {
                    true => takes[site.callee]
                        .keys()
                        .filter(|name| names.is_none_or(|n| !n.contains(*name)))
                        .cloned()
                        .collect(),
                    false => Vec::new(),
                };
                Call {
                    caller: self.key(site.caller),
                    at: site.at,
                    callee: self.key(site.callee),
                    forwarded,
                }
            })
            .collect()
    }

    /// The chain of a witness, as component names from the page down.
    fn chain_names(&self, page: usize, chain: &[usize], graph: &Graph) -> String {
        let mut names = vec![self.components[page].name.clone()];
        names.extend(
            chain
                .iter()
                .map(|&id| self.components[graph.sites[id].callee].name.clone()),
        );
        if names.len() > 10 {
            let tail = names.split_off(names.len() - 4);
            names.truncate(4);
            names.push("...".to_owned());
            names.extend(tail);
        }
        names.join(" -> ")
    }

    fn site_text(&self, graph: &Graph, id: usize) -> String {
        let site = &graph.sites[id];
        let file = &self.components[site.caller].template.name;
        format!("{file}:{}:{}", site.at.line, site.at.column)
    }

    /// Why a page expands too much: the component of the chain that repeats
    /// most, how many times it places its most placed name, and the first
    /// and last use sites.
    fn size_message(&self, page: usize, witness: &Val, graph: &Graph, sizes: &[Form]) -> String {
        let head = format!(
            "the page {} expands to more than {MAX_COMPOSED_NODES} nodes",
            self.components[page].name
        );
        let mut counts: BTreeMap<usize, usize> = BTreeMap::new();
        for &id in &witness.chain {
            *counts.entry(graph.sites[id].callee).or_default() += 1;
        }
        let Some((&hot, &levels)) = counts.iter().max_by_key(|(_, n)| **n) else {
            return head;
        };
        let placed = sizes[hot].m.iter().max_by_key(|(_, k)| k.n);
        let what = match placed {
            Some((name, k)) if k.n > 1 => format!(
                "{} places {name} {} times, nested {levels} levels",
                self.components[hot].name, k.n
            ),
            _ => self.chain_names(page, &witness.chain, graph),
        };
        let (first, last) = (witness.chain[0], witness.chain[witness.chain.len() - 1]);
        format!(
            "{head}: {what} ({} ... {})",
            self.site_text(graph, first),
            self.site_text(graph, last)
        )
    }

    fn limits(
        &self,
        graph: &Graph,
        order: &[usize],
        issues: &mut BTreeMap<usize, Issues>,
    ) -> Composition {
        let sizes = self.forms::<Size>(graph, order);
        let depths = self.forms::<Depth>(graph, order);
        let resolved = Resolved {
            components: &self.components,
            sites: graph
                .sites
                .iter()
                .map(|site| ((site.caller, site.at), (site.callee, site.parent)))
                .collect(),
        };
        let takes = calls::check(&resolved, order, issues);
        calls::tree_sizes(&resolved, order, issues);
        let mut composition = Composition {
            calls: self.calls(graph, &takes),
            ..Composition::default()
        };
        for &page in order {
            let size = sizes[page].total::<Size>();
            let depth = depths[page].total::<Depth>();
            let at = |val: &Val| val.chain.first().map(|&id| graph.sites[id].at);
            if size.n > MAX_COMPOSED_NODES {
                let message = self.size_message(page, &size, graph, &sizes);
                let issue = Issue::new(Code::TooManyExpandedNodes, at(&size), message);
                issues.entry(page).or_default().push(issue);
            }
            if depth.n > MAX_DEPTH as u64 {
                let message = format!(
                    "components are nested more than {MAX_DEPTH} levels: {}",
                    self.chain_names(page, &depth.chain, graph)
                );
                let issue = Issue::new(Code::ComponentsTooDeep, at(&depth), message);
                issues.entry(page).or_default().push(issue);
            }
            composition.sizes.insert(self.key(page), size.n);
            composition.depths.insert(self.key(page), depth.n);
            composition
                .takes
                .insert(self.key(page), takes[page].clone());
        }
        composition
    }

    fn errors(&mut self, issues: BTreeMap<usize, Issues>) -> Vec<PageError> {
        let mut errors = std::mem::take(&mut self.broken);
        errors.extend(issues.into_iter().filter_map(|(component, issues)| {
            issues
                .finish(&self.components[component].template.name)
                .err()
        }));
        errors
    }

    /// Resolves every use, refuses cycles, and checks the depth, the sizes
    /// and the call sites of every component outside a cycle. A name that
    /// resolves nothing does not stop the other checks.
    fn compose(mut self) -> Result<Composition, Vec<PageError>> {
        let mut issues = BTreeMap::new();
        let graph = self.graph(&mut issues);
        if self.overflow {
            let message = format!(
                "more than {MAX_COMPONENTS} components are reached from the listed ones; a page \
                 is composed of fewer"
            );
            let issue = Issue::new(Code::TooManyComponents, None, message);
            issues.entry(0).or_default().push(issue);
        }
        let (order, left) = self.order(&graph);
        if !left.is_empty() {
            self.cycles(&graph, left, &mut issues);
        }
        let composition = self.limits(&graph, &order, &mut issues);
        if issues.is_empty() && self.broken.is_empty() {
            return Ok(composition);
        }
        Err(self.errors(issues))
    }
}

/// The names each use site gives, keyed like `Graph::by_tag`.
fn collect_given(
    nodes: &[Node],
    caller: usize,
    out: &mut HashMap<(usize, u32, u32), BTreeSet<String>>,
) {
    for node in nodes {
        match node {
            Node::If { branches, .. } => branches
                .iter()
                .for_each(|b| collect_given(&b.nodes, caller, out)),
            Node::For { body, empty, .. } => {
                collect_given(body, caller, out);
                empty
                    .iter()
                    .for_each(|(_, nodes)| collect_given(nodes, caller, out));
            }
            Node::Use {
                attrs, body, at, ..
            } => {
                let names = given_names(attrs, body.as_ref());
                out.insert(
                    (caller, at.line, at.column),
                    names.into_iter().map(str::to_owned).collect(),
                );
                if let Some(body) = body {
                    collect_given(&body.children, caller, out);
                    body.sections
                        .iter()
                        .for_each(|s| collect_given(&s.nodes, caller, out));
                }
            }
            Node::Text(_) | Node::Output(_) => {}
        }
    }
}
