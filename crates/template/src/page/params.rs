//! Parameter inference for template-only components (design §4.4).
//!
//! A parameter is a name the template reads as the first segment of a path
//! that is not a loop variable: in `{{ … }}`, in an `if`/`elif` test, as a
//! `for` source, or forwarded to another component (`{% use X a=p.b /%}`, or
//! a bare `{% use X p /%}`). Reads inside a component body or a section count
//! too: sections render in the caller's scope.
//!
//! A parameter is optional when every read of it is guarded, required
//! otherwise. A read of `p` is guarded inside a branch whose test is `p` or
//! a path that starts with `p` (`{% if user.name %}` guards `user`), with
//! every block nested in that branch; in every branch after `{% if not p %}`
//! (its `elif`s and its `else`, which run only when `p` is true); and in a
//! test itself, since a test only reads truthiness and a path through `None`
//! is `None`. A read in the `else` of `{% if p %}` is not guarded, nor is a
//! read in a `for` body outside such a branch.

use std::collections::{BTreeMap, BTreeSet};

use crate::error::Pos;
use crate::page::error::{Code, Issue, Issues};
use crate::page::lexer::TestKind;
use crate::page::parser::{Attr, Body, Branch, Given, Node, Read, Slot};

/// How many unguarded reads a parameter keeps for messages.
const MAX_WITNESSES: usize = 4;

/// What the template does with one parameter.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Param {
    /// Read at least once outside any guard on it.
    pub required: bool,
    /// The first read.
    pub at: Pos,
    /// The first unguarded reads, for "read outside any {% if %} at …".
    pub unguarded: Vec<Pos>,
    /// The first place the template puts the value itself outside text (in
    /// an attribute, a comment or a title), where a block of html may not go.
    pub outside_text: Option<Pos>,
}

/// The parameters of a template, and the guards around each of its `use`
/// tags (keyed by the tag's position), which forwarding through
/// `{% use parent %}` needs.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Inferred {
    pub params: BTreeMap<String, Param>,
    pub use_guards: BTreeMap<Pos, BTreeSet<String>>,
}

/// Walks a template once, with the names guarded where it stands.
#[derive(Default)]
struct Walk {
    out: Inferred,
}

type Guards = BTreeSet<String>;

impl Walk {
    /// A read of a path: `test` for an `if`/`elif` test, which is guarded
    /// by itself; `placed` for a value the template puts in its output.
    fn read(&mut self, read: &Read, guards: &Guards, test: bool, placed: bool) {
        if read.local {
            return;
        }
        let name = &read.path.segments[0];
        let param = self.out.params.entry(name.clone()).or_insert(Param {
            required: false,
            at: read.at,
            unguarded: Vec::new(),
            outside_text: None,
        });
        if !test && !guards.contains(name) {
            param.required = true;
            if param.unguarded.len() < MAX_WITNESSES {
                param.unguarded.push(read.at);
            }
        }
        // Only the value itself can be a block; a field of it is not.
        let whole = read.path.segments.len() == 1;
        let outside = matches!(read.slot, Some(Slot::Escaped | Slot::Url(_)));
        if placed && whole && outside && param.outside_text.is_none() {
            param.outside_text = Some(read.at);
        }
    }

    fn nodes(&mut self, nodes: &[Node], guards: &Guards) {
        for node in nodes {
            self.node(node, guards);
        }
    }

    fn node(&mut self, node: &Node, guards: &Guards) {
        match node {
            Node::Text(_) => {}
            Node::Output(read) => self.read(read, guards, false, true),
            Node::If { branches, .. } => self.branches(branches, guards),
            Node::For {
                iter, body, empty, ..
            } => {
                self.read(iter, guards, false, false);
                self.nodes(body, guards);
                if let Some((_, nodes)) = empty {
                    self.nodes(nodes, guards);
                }
            }
            Node::Use {
                attrs, body, at, ..
            } => self.used(attrs, body.as_ref(), *at, guards),
        }
    }

    /// Each branch is guarded by its own test, unless negated, and by every
    /// negated test before it.
    fn branches(&mut self, branches: &[Branch], guards: &Guards) {
        let mut after_not = guards.clone();
        for branch in branches {
            let mut inside = after_not.clone();
            if let Some(test) = &branch.test {
                self.read(test, guards, true, false);
                if !test.local {
                    let name = test.path.segments[0].clone();
                    let guards_after = match branch.kind {
                        TestKind::Truthy => branch.negated,
                        TestKind::IsNone => !branch.negated,
                    };
                    match guards_after {
                        true => after_not.insert(name),
                        false => inside.insert(name),
                    };
                }
            }
            self.nodes(&branch.nodes, &inside);
        }
    }

    fn used(&mut self, attrs: &[Attr], body: Option<&Body>, at: Pos, guards: &Guards) {
        self.out.use_guards.insert(at, guards.clone());
        for attr in attrs {
            if let Given::Read(read) = &attr.value {
                self.read(read, guards, false, false);
            }
        }
        if let Some(body) = body {
            self.nodes(&body.children, guards);
            for section in &body.sections {
                self.nodes(&section.nodes, guards);
            }
        }
    }
}

/// Infers the parameters of a checked template (its values' slots set).
pub fn infer(nodes: &[Node]) -> Inferred {
    let mut walk = Walk::default();
    walk.nodes(nodes, &Guards::new());
    walk.out
}

fn shadowed(var: &str, iter: &Read, at: Pos) -> Issue {
    let message = format!(
        "{{% for {var} in {} %}}: the loop variable {var} has the name of a parameter of this \
         component; choose another name",
        iter.path.text()
    );
    Issue::new(Code::ShadowedName, Some(at), message)
}

/// Refuses a loop variable that has the name of a parameter (or of a
/// section the component places, which is one): inside the loop the name
/// would mean the loop's value, elsewhere the parameter. A loop variable may
/// hide an outer loop's (the innermost wins, O13).
pub fn loop_names(nodes: &[Node], inferred: &Inferred, issues: &mut Issues) {
    for node in nodes {
        if let Node::For { var, iter, at, .. } = node {
            if inferred.params.contains_key(var) {
                issues.push(shadowed(var, iter, *at));
            }
        }
        for inner in node.inner() {
            loop_names(inner, inferred, issues);
        }
    }
}
