//! Call sites checked against the parameters of the component they use
//! (design §4.3, §4.4, §9.4).
//!
//! - **What a component takes.** Its inferred parameters, and through every
//!   `{% use parent %}` the parameters of the version below that the tag
//!   does not give: `use parent` forwards everything the overriding component
//!   received. A forwarded parameter stays required when it is required below
//!   and the `use parent` is not guarded by a test on it.
//! - **Call sites.** A value the component has no parameter for, a required
//!   parameter not given, a section (or a body, `children`) it does not read.
//!   `use parent` gives what it does not write itself by forwarding, so it is
//!   only checked for unknown names.
//! - **Blocks.** A section, a body and `children` are blocks of html, which
//!   go only in text. A parameter is placed outside text when the template
//!   puts it in an attribute, a comment or a title, or forwards it whole to a
//!   parameter of another component placed outside text (explicitly, or
//!   through `use parent`). Computed callees first, this follows every call
//!   edge to any depth, and a block given to such a parameter is refused at
//!   the call site that gives it, naming the placement and the chain.
//! - **Composed tree.** Each component's template counted once per use (a
//!   section once per instance, not per placement) is at most
//!   `MAX_COMPOSED_TREE_NODES` nodes for every page.

use std::collections::{BTreeMap, HashMap};

use crate::error::Pos;
use crate::page::compose::{Component, MAX_COMPOSED_TREE_NODES};
use crate::page::error::{suggest, Code, Issue, Issues};
use crate::page::parser::{Attr, Body, Given, Node};
use crate::page::usetag::Target;

/// How many reads a missing parameter's message names.
const MAX_READS: usize = 4;

/// Where a parameter ends up outside text: the placing component, the
/// position and the forwards after the first one (`C.y`, `D.z`).
#[derive(Clone, Debug)]
struct Outside {
    component: usize,
    at: Pos,
    via: Vec<String>,
}

/// One parameter a component takes, as its callers see it.
#[derive(Clone, Debug, Default)]
struct Taken {
    required: bool,
    reads: Vec<(usize, Pos)>,
    outside: Option<Outside>,
}

type Takes = BTreeMap<String, Taken>;

/// A callee and what it takes.
type Below<'a> = (usize, &'a Takes);

/// The resolved call graph the checks read: each use tag, by its component
/// and position, resolves to a component and whether it is `use parent`.
pub(crate) struct Resolved<'a> {
    pub components: &'a [Component],
    pub sites: HashMap<(usize, Pos), (usize, bool)>,
}

/// A use tag of a template, wherever it sits.
struct Use<'a> {
    target: &'a Target,
    attrs: &'a [Attr],
    body: Option<&'a Body>,
    at: Pos,
}

impl Use<'_> {
    fn shown(&self) -> String {
        let close = if self.body.is_none() { "/%}" } else { "%}" };
        format!("{{% use {} {close}", self.target.text())
    }

    /// Whether the body holds more than blanks outside its sections.
    fn children(&self) -> bool {
        self.body.is_some_and(Body::gives_children)
    }

    fn gives(&self, name: &str) -> bool {
        self.attrs.iter().any(|attr| attr.name == name)
            || (name == "children" && self.children())
            || self
                .body
                .is_some_and(|body| body.sections.iter().any(|s| s.name == name))
    }
}

fn uses<'a>(nodes: &'a [Node], out: &mut Vec<Use<'a>>) {
    for node in nodes {
        if let Node::Use {
            target,
            attrs,
            body,
            at,
        } = node
        {
            out.push(Use {
                target,
                attrs,
                body: body.as_ref(),
                at: *at,
            });
        }
        for inner in node.inner() {
            uses(inner, out);
        }
    }
}

/// `a`, `a and b`, `a, b and c`.
fn joined(items: &[String]) -> String {
    match items.split_last() {
        None => String::new(),
        Some((last, [])) => last.clone(),
        Some((last, rest)) => format!("{} and {last}", rest.join(", ")),
    }
}

/// The parameters as messages list them: `count (optional), href`.
fn listed(takes: &Takes) -> String {
    if takes.is_empty() {
        return "It has no parameters".to_owned();
    }
    let names: Vec<String> = takes
        .iter()
        .map(|(name, taken)| match taken.required {
            true => name.clone(),
            false => format!("{name} (optional)"),
        })
        .collect();
    format!("Its parameters are {}", names.join(", "))
}

impl Resolved<'_> {
    fn file(&self, component: usize) -> &str {
        &self.components[component].template.name
    }

    fn name(&self, component: usize) -> &str {
        &self.components[component].name
    }

    fn uses_of(&self, component: usize) -> Vec<Use<'_>> {
        let mut out = Vec::new();
        uses(&self.components[component].template.nodes, &mut out);
        out
    }

    fn place(&self, outside: &Outside) -> String {
        let at = outside.at;
        format!("{}:{}:{}", self.file(outside.component), at.line, at.column)
    }

    /// The reads as `file:l:c and l:c`, the file written when it changes.
    fn reads(&self, reads: &[(usize, Pos)]) -> String {
        let mut last = None;
        let items: Vec<String> = reads
            .iter()
            .map(|&(component, at)| {
                let file = self.file(component);
                let text = match last == Some(file) {
                    true => format!("{}:{}", at.line, at.column),
                    false => format!("{file}:{}:{}", at.line, at.column),
                };
                last = Some(file);
                text
            })
            .collect();
        joined(&items)
    }

    /// The component's own parameters.
    fn own(&self, component: usize) -> Takes {
        let inferred = &self.components[component].template.inferred;
        inferred
            .params
            .iter()
            .map(|(name, param)| {
                let first = param.unguarded.first().copied().unwrap_or(param.at);
                let taken = Taken {
                    required: param.required,
                    reads: vec![(component, first)],
                    outside: param.outside_text.map(|at| Outside {
                        component,
                        at,
                        via: Vec::new(),
                    }),
                };
                (name.clone(), taken)
            })
            .collect()
    }

    /// What `use parent` forwards: what the version below takes and the tag
    /// does not give, required unless guarded there.
    fn inherit(&self, takes: &mut Takes, site: &Use<'_>, guards: &[&String], below: Below<'_>) {
        let parent = self.name(below.0);
        for (name, taken) in below.1 {
            if site.gives(name) {
                continue;
            }
            let entry = takes.entry(name.clone()).or_insert_with(|| Taken {
                reads: taken.reads.clone(),
                ..Taken::default()
            });
            let required = taken.required && !guards.contains(&name);
            if required && !entry.required {
                // Name the read that makes it required.
                entry.reads = taken.reads.clone();
            }
            entry.required |= required;
            if entry.outside.is_none() {
                entry.outside = taken.outside.clone().map(|mut outside| {
                    outside
                        .via
                        .insert(0, format!("{parent}.{name} (use parent)"));
                    outside
                });
            }
        }
    }

    /// A value forwarded whole (`{% use X a=p /%}`) is placed outside text
    /// when `X` places `a` outside text.
    fn forward(&self, takes: &mut Takes, site: &Use<'_>, callee: usize, below: &Takes) {
        for attr in site.attrs {
            let Given::Read(read) = &attr.value else {
                continue;
            };
            let name = &read.path.segments[0];
            let whole = !read.local && read.path.segments.len() == 1 && name != "children";
            let Some(outside) = below.get(&attr.name).and_then(|t| t.outside.as_ref()) else {
                continue;
            };
            let Some(entry) = takes.get_mut(name).filter(|t| whole && t.outside.is_none()) else {
                continue;
            };
            let mut outside = outside.clone();
            outside
                .via
                .insert(0, format!("{}.{}", self.name(callee), attr.name));
            entry.outside = Some(outside);
        }
    }

    /// What every component takes, callees first (`order`).
    fn takes(&self, order: &[usize]) -> Vec<Takes> {
        let mut all = vec![Takes::new(); self.components.len()];
        for &component in order {
            let mut takes = self.own(component);
            let guards = &self.components[component].template.inferred.use_guards;
            for site in self.uses_of(component) {
                let Some(&(callee, parent)) = self.sites.get(&(component, site.at)) else {
                    continue;
                };
                if parent {
                    let around: Vec<&String> = guards
                        .get(&site.at)
                        .map(|g| g.iter().collect())
                        .unwrap_or_default();
                    self.inherit(&mut takes, &site, &around, (callee, &all[callee]));
                }
                self.forward(&mut takes, &site, callee, &all[callee]);
            }
            all[component] = takes;
        }
        all
    }
}

/// The checks of one call site.
struct Site<'a, 'b> {
    resolved: &'a Resolved<'b>,
    site: &'a Use<'a>,
    callee: usize,
    takes: &'a Takes,
    issues: &'a mut Issues,
}

impl Site<'_, '_> {
    fn issue(&mut self, code: Code, at: Pos, message: String) {
        self.issues.push(Issue::new(code, Some(at), message));
    }

    fn unknown(&mut self, name: &str) {
        let hint = suggest(name, self.takes.keys().map(String::as_str))
            .map(|found| format!(" did you mean {found}?"))
            .unwrap_or_default();
        let message = format!(
            "{}: {} has no parameter {name};{hint} {}",
            self.site.shown(),
            self.resolved.name(self.callee),
            listed(self.takes)
        );
        self.issue(Code::UnknownParameter, self.site.at, message);
    }

    fn unknown_section(&mut self, name: &str, at: Pos) {
        let callee = self.resolved.name(self.callee);
        let message = if name == "children" {
            format!(
                "{}: {callee} does not place children; {}",
                self.site.shown(),
                listed(self.takes)
            )
        } else {
            let hint = suggest(name, self.takes.keys().map(String::as_str))
                .map(|found| format!(" did you mean {found}?"))
                .unwrap_or_default();
            format!(
                "{{% section {name} %}}: {callee} has no section {name};{hint} {}",
                listed(self.takes)
            )
        };
        self.issue(Code::UnknownSection, at, message);
    }

    fn names(&mut self) {
        let site = self.site;
        for attr in site.attrs {
            if !self.takes.contains_key(&attr.name) {
                self.unknown(&attr.name);
            }
        }
        if site.children() && !self.takes.contains_key("children") {
            self.unknown_section("children", site.at);
        }
        for section in site.body.iter().flat_map(|body| &body.sections) {
            if !self.takes.contains_key(&section.name) {
                self.unknown_section(&section.name, section.at);
            }
        }
    }

    fn missing(&mut self) {
        let missing: Vec<(&String, &Taken)> = self
            .takes
            .iter()
            .filter(|(name, taken)| taken.required && !self.site.gives(name))
            .collect();
        if missing.is_empty() {
            return;
        }
        let names: Vec<String> = missing.iter().map(|(name, _)| (*name).clone()).collect();
        let reads: Vec<(usize, Pos)> = missing
            .iter()
            .flat_map(|(_, taken)| taken.reads.first().copied())
            .take(MAX_READS)
            .collect();
        let message = format!(
            "{}: {} needs {} (read outside any {{% if %}} at {})",
            self.site.shown(),
            self.resolved.name(self.callee),
            joined(&names),
            self.resolved.reads(&reads)
        );
        self.issue(Code::MissingParameter, self.site.at, message);
    }

    fn block(&mut self, name: &str, given: &str, at: Pos, shown: &str) {
        let Some(outside) = self.takes.get(name).and_then(|t| t.outside.clone()) else {
            return;
        };
        let callee = self.resolved.name(self.callee);
        let placed = if given == name {
            format!("{callee} places it outside text")
        } else {
            format!("{callee} places {name} outside text")
        };
        let mut place = self.resolved.place(&outside);
        if !outside.via.is_empty() {
            let mut chain = vec![format!("{callee}.{name}")];
            chain.extend(outside.via);
            place = format!("{place}, through {}", chain.join(" -> "));
        }
        let message = format!("{shown}: {given} is a block (html), but {placed} ({place})");
        self.issue(Code::BlockNotInText, at, message);
    }

    fn blocks(&mut self) {
        let site = self.site;
        let shown = site.shown();
        if site.children() {
            self.block("children", "children", site.at, &shown);
        }
        for section in site.body.iter().flat_map(|body| &body.sections) {
            let tag = format!("{{% section {} %}}", section.name);
            self.block(&section.name, &section.name, section.at, &tag);
        }
        for attr in site.attrs {
            let Given::Read(read) = &attr.value else {
                continue;
            };
            if !read.local && read.path.segments == ["children"] {
                self.block(&attr.name, "children", site.at, &shown);
            }
        }
    }
}

fn check_typed_blocks(
    resolved: &Resolved<'_>,
    component: usize,
    takes: &Takes,
    issues: &mut Issues,
) {
    for name in &resolved.components[component].template.block_parameters {
        let Some(taken) = takes.get(name) else {
            continue;
        };
        let Some(outside) = &taken.outside else {
            continue;
        };
        let place = resolved.place(outside);
        let message = format!("{name} holds a block (html) and is placed outside text ({place})");
        let at = taken.reads.first().map(|(_, at)| *at);
        issues.push(Issue::new(Code::BlockNotInText, at, message));
    }
}

/// Checks every call site of the components in `order` (callees first),
/// and returns what each component takes, by name.
pub(crate) fn check(
    resolved: &Resolved<'_>,
    order: &[usize],
    issues: &mut BTreeMap<usize, Issues>,
) -> Vec<BTreeMap<String, bool>> {
    let takes = resolved.takes(order);
    for &component in order {
        check_typed_blocks(
            resolved,
            component,
            &takes[component],
            issues.entry(component).or_default(),
        );
        for site in resolved.uses_of(component) {
            let Some(&(callee, parent)) = resolved.sites.get(&(component, site.at)) else {
                continue;
            };
            let mut check = Site {
                resolved,
                site: &site,
                callee,
                takes: &takes[callee],
                issues: issues.entry(component).or_default(),
            };
            check.names();
            if !parent {
                check.missing();
            }
            check.blocks();
        }
    }
    issues.retain(|_, found| !found.is_empty());
    takes
        .iter()
        .map(|takes| {
            takes
                .iter()
                .map(|(name, taken)| (name.clone(), taken.required))
                .collect()
        })
        .collect()
}

/// The nodes of a template as the composed tree counts them: every value,
/// text run, block, use and section.
fn count(nodes: &[Node]) -> u64 {
    nodes
        .iter()
        .map(|node| {
            let sections = match node {
                Node::Use {
                    body: Some(body), ..
                } => body.sections.len() as u64,
                _ => 0,
            };
            node.inner()
                .iter()
                .fold(1 + sections, |sum, inner| sum.saturating_add(count(inner)))
        })
        .fold(0, u64::saturating_add)
}

impl Resolved<'_> {
    /// The composed size of a component, and its largest use: the callee,
    /// how many times it is used, and the first use.
    fn composed(&self, component: usize, sizes: &[u64]) -> (u64, Option<(usize, u64, Pos)>) {
        let mut total = count(&self.components[component].template.nodes);
        let mut by_callee: BTreeMap<usize, (u64, Pos)> = BTreeMap::new();
        for site in self.uses_of(component) {
            if let Some(&(callee, _)) = self.sites.get(&(component, site.at)) {
                total = total.saturating_add(sizes[callee]);
                by_callee.entry(callee).or_insert((0, site.at)).0 += 1;
            }
        }
        let largest = by_callee
            .into_iter()
            .max_by_key(|(callee, (uses, _))| sizes[*callee].saturating_mul(*uses))
            .map(|(callee, (uses, at))| (callee, uses, at));
        (total, largest)
    }
}

/// Refuses a page whose composed tree is over `MAX_COMPOSED_TREE_NODES`.
pub(crate) fn tree_sizes(
    resolved: &Resolved<'_>,
    order: &[usize],
    issues: &mut BTreeMap<usize, Issues>,
) {
    let mut sizes = vec![0u64; resolved.components.len()];
    for &component in order {
        let (size, largest) = resolved.composed(component, &sizes);
        sizes[component] = size;
        if size <= MAX_COMPOSED_TREE_NODES {
            continue;
        }
        let mut message = format!(
            "the page {} is composed of more than {MAX_COMPOSED_TREE_NODES} nodes, each \
             component's template counted once per use",
            resolved.name(component)
        );
        let at = largest.map(|(callee, uses, at)| {
            message.push_str(&format!(
                ": {} ({} nodes) is used {uses} times",
                resolved.name(callee),
                sizes[callee]
            ));
            at
        });
        let issue = Issue::new(Code::TooManyComposedNodes, at, message);
        issues.entry(component).or_default().push(issue);
    }
}
