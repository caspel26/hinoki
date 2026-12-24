//! Builds the page node tree from tokens with an explicit stack of open
//! blocks, so nesting never recurses. A misplaced tag is a problem and is
//! dropped, and reading goes on, so one run reports every misplaced tag (up
//! to `MAX_PROBLEMS`).
//!
//! Scopes: a value whose path starts with the variable of an enclosing `for`,
//! or with `loop` inside one, is local; the innermost loop of that name wins
//! (O13). Anything else is a name the template is given.

use crate::context::Address;
use crate::error::Pos;
use crate::lexer::Path;
use crate::limits::{MAX_DEPTH, MAX_NODES};
use crate::page::error::{Code, Issue, Issues};
use crate::page::lexer::{Tag, Test, TestKind, Token};
use crate::page::usetag::{ArgValue, Target, UseTag};

/// Where a value sits in the html, as the html check (`check`) finds it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Slot {
    /// In text, between tags: escaped, and a block of html may go there.
    Text,
    /// In a quoted attribute that is not an address, a comment, or the text
    /// of a `<title>` or `<textarea>`: escaped.
    Escaped,
    /// In a quoted address attribute: escaped, and checked with the literal
    /// text around it when it is rendered (`Address::allows`).
    Url(Address),
}

/// A path read by a value, a test or a loop, and whether it starts with a
/// loop variable (or `loop`) rather than a name the template is given.
/// `slot` is where a value sits once the html check ran; tests and loop
/// sources place nothing and keep `None`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Read {
    pub path: Path,
    pub at: Pos,
    pub local: bool,
    pub slot: Option<Slot>,
}

/// One branch of an `if`: its test (`None` for `else`), its test kind,
/// whether the test is negated, its nodes and the position of the tag that
/// opens it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Branch {
    pub test: Option<Read>,
    pub kind: TestKind,
    pub negated: bool,
    pub nodes: Vec<Node>,
    pub at: Pos,
}

/// A value given to a component on its `use` tag.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Given {
    Read(Read),
    Text(String),
    Bool(bool),
    Int(i64),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Attr {
    pub name: String,
    pub value: Given,
}

/// A `{% section name %}` of a component body. `after` is how many nodes of
/// the body's children come before it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Section {
    pub name: String,
    pub nodes: Vec<Node>,
    pub at: Pos,
    pub end: Pos,
    pub after: usize,
}

/// The body of a `use`: `children` (everything outside a section) and the
/// named sections; `end` is the `enduse`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Body {
    pub children: Vec<Node>,
    pub sections: Vec<Section>,
    pub end: Pos,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Node {
    Text(String),
    Output(Read),
    /// `if` with its `elif` and `else` branches; `end` is the `endif`.
    If {
        branches: Vec<Branch>,
        end: Pos,
    },
    /// `for` with its `empty` branch; `end` is the `endfor`.
    For {
        var: String,
        iter: Read,
        body: Vec<Node>,
        empty: Option<(Pos, Vec<Node>)>,
        at: Pos,
        end: Pos,
    },
    /// A component: `body` is `None` for `{% use X /%}`.
    Use {
        target: Target,
        attrs: Vec<Attr>,
        body: Option<Body>,
        at: Pos,
    },
}

impl Body {
    /// Whether the body gives `children`: it holds more than blanks outside
    /// its sections.
    pub fn gives_children(&self) -> bool {
        self.children
            .iter()
            .any(|node| !matches!(node, Node::Text(text) if text.trim().is_empty()))
    }
}

impl Node {
    /// The node lists nested in this node, in source order: the branches of
    /// an `if`, the body and `empty` branch of a `for`, the children and
    /// sections of a `use` body.
    pub fn inner(&self) -> Vec<&[Node]> {
        match self {
            Node::Text(_) | Node::Output(_) => Vec::new(),
            Node::If { branches, .. } => branches.iter().map(|b| b.nodes.as_slice()).collect(),
            Node::For { body, empty, .. } => std::iter::once(body.as_slice())
                .chain(empty.iter().map(|(_, nodes)| nodes.as_slice()))
                .collect(),
            Node::Use { body, .. } => body
                .iter()
                .flat_map(|body| {
                    std::iter::once(body.children.as_slice())
                        .chain(body.sections.iter().map(|s| s.nodes.as_slice()))
                })
                .collect(),
        }
    }
}

enum Open {
    If {
        done: Vec<Branch>,
        test: Option<Read>,
        kind: TestKind,
        negated: bool,
        at: Pos,
    },
    For {
        var: String,
        iter: Read,
        body: Option<Vec<Node>>,
        empty_at: Option<Pos>,
    },
    Use {
        target: Target,
        attrs: Vec<Attr>,
        sections: Vec<Section>,
    },
    Section {
        name: String,
        after: usize,
        // Given twice, or not directly in a body: reported, then dropped.
        dropped: bool,
    },
}

struct Frame {
    open: Open,
    at: Pos,
    nodes: Vec<Node>,
}

impl Frame {
    fn shown(&self) -> String {
        match &self.open {
            Open::If { .. } => "{% if %}".to_owned(),
            Open::For { .. } => "{% for %}".to_owned(),
            Open::Use { target, .. } => format!("{{% use {} %}}", target.text()),
            Open::Section { name, .. } => format!("{{% section {name} %}}"),
        }
    }

    fn closer(&self) -> &'static str {
        match self.open {
            Open::If { .. } => "{% endif %}",
            Open::For { .. } => "{% endfor %}",
            Open::Use { .. } => "{% enduse %}, or end the tag with /%} if it has no body",
            Open::Section { .. } => "{% endsection %}",
        }
    }
}

struct Parser {
    root: Vec<Node>,
    stack: Vec<Frame>,
    issues: Issues,
    nodes: usize,
}

impl Parser {
    fn issue(&mut self, code: Code, at: Pos, message: impl Into<String>) {
        self.issues.push(Issue::new(code, Some(at), message));
    }

    fn current(&mut self) -> &mut Vec<Node> {
        match self.stack.last_mut() {
            Some(frame) => &mut frame.nodes,
            None => &mut self.root,
        }
    }

    /// Counts a node; false once the template holds too many.
    fn charge(&mut self, at: Option<Pos>) -> bool {
        self.nodes += 1;
        if self.nodes <= MAX_NODES {
            return true;
        }
        self.issues.push(Issue::new(
            Code::TooManyNodes,
            at,
            format!("a template holds at most {MAX_NODES} tags, values and text runs"),
        ));
        false
    }

    /// Whether `name` is the variable of an enclosing `for`.
    fn in_loop(&self, name: &str) -> bool {
        self.stack
            .iter()
            .any(|frame| matches!(&frame.open, Open::For { var, body: None, .. } if var == name))
    }

    fn looping(&self) -> bool {
        self.stack
            .iter()
            .any(|frame| matches!(frame.open, Open::For { body: None, .. }))
    }

    fn read(&mut self, path: Path, at: Pos) -> Read {
        let first = path.segments[0].as_str();
        let local = if first == "loop" {
            if !self.looping() {
                self.issue(
                    Code::InvalidLoop,
                    at,
                    format!("{}: loop is only defined inside {{% for %}}", path.text()),
                );
            }
            true
        } else {
            self.in_loop(first)
        };
        Read {
            path,
            at,
            local,
            slot: None,
        }
    }

    fn open(&mut self, open: Open, at: Pos) {
        if self.stack.len() == MAX_DEPTH {
            self.issue(
                Code::TooDeep,
                at,
                format!("blocks are nested more than {MAX_DEPTH} levels"),
            );
        }
        self.stack.push(Frame {
            open,
            at,
            nodes: Vec::new(),
        });
    }

    /// A tag that does not fit the open block: what it closes, if anything.
    fn misplaced(&mut self, tag: &Tag, at: Pos) {
        let message = match self.stack.last() {
            Some(frame) => format!(
                "{} closes nothing; the open block is {} from line {}",
                tag.shown(),
                frame.shown(),
                frame.at.line
            ),
            None => format!("{} closes nothing; no block is open", tag.shown()),
        };
        self.issue(Code::UnexpectedTag, at, message);
    }

    fn open_if(&mut self, test: Test, at: Pos) {
        let read = self.read(test.path, at);
        let open = Open::If {
            done: Vec::new(),
            test: Some(read),
            kind: test.kind,
            negated: test.negated,
            at,
        };
        self.open(open, at);
    }

    /// `elif` (with a test) or `else` (without): ends the branch in progress.
    fn next_branch(&mut self, tag: &Tag, test: Option<Test>, at: Pos) {
        let read = test.as_ref().map(|t| self.read(t.path.clone(), at));
        let Some(frame) = self.stack.last_mut() else {
            return self.misplaced(tag, at);
        };
        let Open::If {
            done,
            test: current,
            kind,
            negated,
            at: branch_at,
        } = &mut frame.open
        else {
            return self.misplaced(tag, at);
        };
        // Only the `else` branch has no test.
        if current.is_none() {
            let message = format!(
                "{} after {{% else %}}; the {{% else %}} branch comes last",
                tag.shown()
            );
            return self.issue(Code::UnexpectedTag, at, message);
        }
        done.push(Branch {
            test: current.take(),
            kind: *kind,
            negated: *negated,
            nodes: std::mem::take(&mut frame.nodes),
            at: *branch_at,
        });
        *current = read;
        *kind = test.as_ref().map_or(TestKind::Truthy, |t| t.kind);
        *negated = test.is_some_and(|t| t.negated);
        *branch_at = at;
    }

    fn close_if(&mut self, tag: &Tag, at: Pos) {
        if !matches!(
            self.stack.last(),
            Some(Frame {
                open: Open::If { .. },
                ..
            })
        ) {
            return self.misplaced(tag, at);
        }
        let Some(Frame {
            open:
                Open::If {
                    mut done,
                    test,
                    kind,
                    negated,
                    at: branch_at,
                },
            nodes,
            ..
        }) = self.stack.pop()
        else {
            return;
        };
        done.push(Branch {
            test,
            kind,
            negated,
            nodes,
            at: branch_at,
        });
        let node = Node::If {
            branches: done,
            end: at,
        };
        self.current().push(node);
    }

    fn open_for(&mut self, var: String, iter: Path, at: Pos) {
        // The source is read in the scope around the loop.
        let iter = self.read(iter, at);
        if iter.path.segments[0] == "loop" {
            self.issue(
                Code::InvalidLoop,
                at,
                format!("{}: loop is not a list", iter.path.text()),
            );
        }
        let open = Open::For {
            var,
            iter,
            body: None,
            empty_at: None,
        };
        self.open(open, at);
    }

    fn empty(&mut self, tag: &Tag, at: Pos) {
        let Some(frame) = self.stack.last_mut() else {
            return self.misplaced(tag, at);
        };
        match &mut frame.open {
            Open::For {
                body: body @ None,
                empty_at,
                ..
            } => {
                *body = Some(std::mem::take(&mut frame.nodes));
                *empty_at = Some(at);
            }
            Open::For { .. } => {
                self.issue(
                    Code::UnexpectedTag,
                    at,
                    "{% empty %} is given twice in one {% for %}",
                );
            }
            _ => self.misplaced(tag, at),
        }
    }

    fn close_for(&mut self, tag: &Tag, at: Pos) {
        if !matches!(
            self.stack.last(),
            Some(Frame {
                open: Open::For { .. },
                ..
            })
        ) {
            return self.misplaced(tag, at);
        }
        let Some(Frame {
            open:
                Open::For {
                    var,
                    iter,
                    body,
                    empty_at,
                },
            nodes,
            at: open_at,
        }) = self.stack.pop()
        else {
            return;
        };
        let (body, empty) = match (body, empty_at) {
            (Some(body), Some(empty_at)) => (body, Some((empty_at, nodes))),
            _ => (nodes, None),
        };
        let node = Node::For {
            var,
            iter,
            body,
            empty,
            at: open_at,
            end: at,
        };
        self.current().push(node);
    }

    fn given(&mut self, value: ArgValue, at: Pos) -> Given {
        match value {
            ArgValue::Path(path) => Given::Read(self.read(path, at)),
            ArgValue::Text(text) => Given::Text(text),
            ArgValue::Bool(value) => Given::Bool(value),
            ArgValue::Int(value) => Given::Int(value),
        }
    }

    fn open_use(&mut self, tag: UseTag, at: Pos) {
        let attrs = tag
            .args
            .into_iter()
            .map(|arg| Attr {
                name: arg.name,
                value: self.given(arg.value, at),
            })
            .collect();
        let target = tag.target;
        if tag.bodiless {
            let node = Node::Use {
                target,
                attrs,
                body: None,
                at,
            };
            return self.current().push(node);
        }
        let sections = Vec::new();
        self.open(
            Open::Use {
                target,
                attrs,
                sections,
            },
            at,
        );
    }

    /// A section opens directly in a `use` body, once per name.
    fn open_section(&mut self, name: String, at: Pos) {
        let problem = match self.stack.last() {
            Some(Frame {
                open: Open::Use { sections, .. },
                ..
            }) => sections
                .iter()
                .any(|s| s.name == name)
                .then(|| format!("{{% section {name} %}} is given twice in this {{% use %}}")),
            Some(_) => Some(format!(
                "{{% section {name} %}} sits directly in a {{% use %}} body, outside any \
                 other block"
            )),
            None => Some(format!(
                "{{% section {name} %}} is outside any {{% use %}} body"
            )),
        };
        let dropped = problem.is_some();
        if let Some(message) = problem {
            let code = if message.contains("twice") {
                Code::DuplicateName
            } else {
                Code::UnexpectedTag
            };
            self.issue(code, at, message);
        }
        let after = self.stack.last().map_or(0, |frame| frame.nodes.len());
        self.open(
            Open::Section {
                name,
                after,
                dropped,
            },
            at,
        );
    }

    fn close_section(&mut self, tag: &Tag, at: Pos) {
        if !matches!(
            self.stack.last(),
            Some(Frame {
                open: Open::Section { .. },
                ..
            })
        ) {
            return self.misplaced(tag, at);
        }
        let Some(Frame {
            open:
                Open::Section {
                    name,
                    after,
                    dropped,
                },
            nodes,
            at: open_at,
        }) = self.stack.pop()
        else {
            return;
        };
        if let Some(Frame {
            open: Open::Use { sections, .. },
            ..
        }) = self.stack.last_mut().filter(|_| !dropped)
        {
            sections.push(Section {
                name,
                nodes,
                at: open_at,
                end: at,
                after,
            });
        }
    }

    fn close_use(&mut self, tag: &Tag, at: Pos) {
        if !matches!(
            self.stack.last(),
            Some(Frame {
                open: Open::Use { .. },
                ..
            })
        ) {
            return self.misplaced(tag, at);
        }
        let Some(Frame {
            open:
                Open::Use {
                    target,
                    attrs,
                    sections,
                },
            nodes,
            at: open_at,
        }) = self.stack.pop()
        else {
            return;
        };
        for section in &sections {
            if attrs.iter().any(|attr| attr.name == section.name) {
                let message = format!(
                    "{{% use {} %}}: {} is given twice, as a value and as a section",
                    target.text(),
                    section.name
                );
                self.issue(Code::DuplicateName, open_at, message);
            }
        }
        let body = Body {
            children: nodes,
            sections,
            end: at,
        };
        let node = Node::Use {
            target,
            attrs,
            body: Some(body),
            at: open_at,
        };
        self.current().push(node);
    }

    fn tag(&mut self, tag: Tag, at: Pos) {
        match tag {
            Tag::If(test) => self.open_if(test, at),
            Tag::Elif(ref test) => self.next_branch(&tag, Some(test.clone()), at),
            Tag::Else => self.next_branch(&tag, None, at),
            Tag::EndIf => self.close_if(&tag, at),
            Tag::For { var, iter } => self.open_for(var, iter, at),
            Tag::Empty => self.empty(&tag, at),
            Tag::EndFor => self.close_for(&tag, at),
            Tag::Use(tag) => self.open_use(tag, at),
            Tag::EndUse => self.close_use(&tag, at),
            Tag::Section(name) => self.open_section(name, at),
            Tag::EndSection => self.close_section(&tag, at),
        }
    }

    fn token(&mut self, token: Token) -> bool {
        match token {
            Token::Text { text, .. } => {
                if !self.charge(None) {
                    return false;
                }
                self.current().push(Node::Text(text));
            }
            Token::Output { path, at } => {
                if !self.charge(Some(at)) {
                    return false;
                }
                let read = self.read(path, at);
                self.current().push(Node::Output(read));
            }
            Token::Tag { tag, at } => {
                let opens = matches!(
                    tag,
                    Tag::If(_) | Tag::For { .. } | Tag::Use(_) | Tag::Section(_)
                );
                if opens && !self.charge(Some(at)) {
                    return false;
                }
                self.tag(tag, at);
            }
        }
        true
    }

    fn finish(mut self) -> (Vec<Node>, Issues) {
        while let Some(frame) = self.stack.pop() {
            let message = format!(
                "{} opened here is never closed; add {}",
                frame.shown(),
                frame.closer()
            );
            self.issue(Code::UnclosedBlock, frame.at, message);
        }
        (self.root, self.issues)
    }
}

/// The node tree of a page template's tokens, and the problems found.
pub fn parse(tokens: Vec<Token>) -> (Vec<Node>, Issues) {
    let mut parser = Parser {
        root: Vec::new(),
        stack: Vec::new(),
        issues: Issues::default(),
        nodes: 0,
    };
    for token in tokens {
        if !parser.token(token) {
            return (parser.root, parser.issues);
        }
    }
    parser.finish()
}
