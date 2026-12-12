//! Problems of page templates. A problem has a stable id (`Code`), the
//! position in the template source and a sentence that says what to write
//! instead. Like mail problems, it names only what the template source holds,
//! never a value of the context.
//!
//! The page dialect keeps its own ids: mail's `Reason` list is published to
//! Python as `TemplateReason`, and must not change with the page dialect.

use std::fmt;

use crate::error::Pos;
use crate::limits::MAX_PROBLEMS;

/// The stable id of a page template problem.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum Code {
    /// A tag or a value that opens and does not parse.
    Syntax,
    /// `{% word %}` with a word that is no tag.
    UnknownTag,
    /// `{{`, `{%` or `{#` that is never closed.
    UnclosedTag,
    /// A block tag that opens and is never closed.
    UnclosedBlock,
    /// A closing or continuing tag that does not match the open block.
    UnexpectedTag,
    /// A reserved word used as a name.
    ReservedWord,
    /// A path that is too long or has a segment that is too long.
    InvalidPath,
    /// `loop` outside a `for`, or a field `loop` does not have.
    InvalidLoop,
    /// Blocks nested more than `MAX_DEPTH` deep.
    TooDeep,
    /// More than `MAX_NODES` tags and text runs.
    TooManyNodes,
    /// A template source over the size limit.
    TooLarge,
    /// A NUL character in the source.
    ControlCharacter,
    /// A value where escaping is not enough: a name, an unquoted value, an
    /// event handler, raw text.
    UnsafeContext,
    /// A value in an attribute no value may go into (`style`, `srcset`, ...).
    ValueRefused,
    /// A literal prefix of an address value that settles another scheme or
    /// holds a character reference before the scheme.
    UnsafeUrl,
    /// A block tag where it may not sit.
    MisplacedBlock,
    /// A branch that does not end where its block started.
    SplitBranch,
    /// Text that continues a tag or attribute name a block tag ended.
    SplitName,
    /// A template that does not end in text.
    EndsOutsideText,
    /// An attribute or a section given twice.
    DuplicateName,
    /// A component tag or a section tag outside text.
    MisplacedComponent,
    /// A block of html (`children`) placed outside text.
    BlockNotInText,
    /// A component body or a section that does not end in text.
    BodyNotInText,
    /// `{% use X %}` where no level has `X`.
    UnknownComponent,
    /// `{% use parent %}` with no version below.
    NoParent,
    /// Components that use each other in a cycle.
    ComponentCycle,
    /// Components nested more than `MAX_DEPTH` levels.
    ComponentsTooDeep,
    /// A page that expands to more than `MAX_COMPOSED_NODES` nodes.
    TooManyExpandedNodes,
    /// A loop variable with the name of a parameter of the component.
    ShadowedName,
    /// A value given to a component that has no parameter of that name.
    UnknownParameter,
    /// A required parameter a call site does not give.
    MissingParameter,
    /// A section (or a body, `children`) the component does not read.
    UnknownSection,
    /// A page whose composed tree holds more than `MAX_COMPOSED_TREE_NODES`.
    TooManyComposedNodes,
    /// A file name outside the name grammar, or a refused file type.
    InvalidName,
    /// More components than `MAX_COMPONENTS` in one composition.
    TooManyComponents,
    /// An element (or a `<!` declaration) the profile refuses.
    RefusedElement,
    /// An attribute the profile refuses, or one whose value is refused.
    RefusedAttribute,
    /// An element a component must keep, missing or not unconditional.
    RequiredElement,
}

impl Code {
    pub const ALL: [Code; 38] = [
        Code::Syntax,
        Code::UnknownTag,
        Code::UnclosedTag,
        Code::UnclosedBlock,
        Code::UnexpectedTag,
        Code::ReservedWord,
        Code::InvalidPath,
        Code::InvalidLoop,
        Code::TooDeep,
        Code::TooManyNodes,
        Code::TooLarge,
        Code::ControlCharacter,
        Code::UnsafeContext,
        Code::ValueRefused,
        Code::UnsafeUrl,
        Code::MisplacedBlock,
        Code::SplitBranch,
        Code::SplitName,
        Code::EndsOutsideText,
        Code::DuplicateName,
        Code::MisplacedComponent,
        Code::BlockNotInText,
        Code::BodyNotInText,
        Code::UnknownComponent,
        Code::NoParent,
        Code::ComponentCycle,
        Code::ComponentsTooDeep,
        Code::TooManyExpandedNodes,
        Code::ShadowedName,
        Code::UnknownParameter,
        Code::MissingParameter,
        Code::UnknownSection,
        Code::TooManyComposedNodes,
        Code::InvalidName,
        Code::TooManyComponents,
        Code::RefusedElement,
        Code::RefusedAttribute,
        Code::RequiredElement,
    ];

    /// The stable snake_case id.
    pub fn as_str(self) -> &'static str {
        match self {
            Code::Syntax => "syntax",
            Code::UnknownTag => "unknown_tag",
            Code::UnclosedTag => "unclosed_tag",
            Code::UnclosedBlock => "unclosed_block",
            Code::UnexpectedTag => "unexpected_tag",
            Code::ReservedWord => "reserved_word",
            Code::InvalidPath => "invalid_path",
            Code::InvalidLoop => "invalid_loop",
            Code::TooDeep => "too_deep",
            Code::TooManyNodes => "too_many_nodes",
            Code::TooLarge => "too_large",
            Code::ControlCharacter => "control_character",
            Code::UnsafeContext => "unsafe_context",
            Code::ValueRefused => "value_refused",
            Code::UnsafeUrl => "unsafe_url",
            Code::MisplacedBlock => "misplaced_block",
            Code::SplitBranch => "split_branch",
            Code::SplitName => "split_name",
            Code::EndsOutsideText => "ends_outside_text",
            Code::DuplicateName => "duplicate_name",
            Code::MisplacedComponent => "misplaced_component",
            Code::BlockNotInText => "block_not_in_text",
            Code::BodyNotInText => "body_not_in_text",
            Code::UnknownComponent => "unknown_component",
            Code::NoParent => "no_parent",
            Code::ComponentCycle => "component_cycle",
            Code::ComponentsTooDeep => "components_too_deep",
            Code::TooManyExpandedNodes => "too_many_expanded_nodes",
            Code::ShadowedName => "shadowed_name",
            Code::UnknownParameter => "unknown_parameter",
            Code::MissingParameter => "missing_parameter",
            Code::UnknownSection => "unknown_section",
            Code::TooManyComposedNodes => "too_many_composed_nodes",
            Code::InvalidName => "invalid_name",
            Code::TooManyComponents => "too_many_components",
            Code::RefusedElement => "refused_element",
            Code::RefusedAttribute => "refused_attribute",
            Code::RequiredElement => "required_element",
        }
    }
}

/// One problem of a page template.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Issue {
    pub code: Code,
    pub at: Option<Pos>,
    pub message: String,
}

impl Issue {
    pub fn new(code: Code, at: Option<Pos>, message: impl Into<String>) -> Self {
        Self {
            code,
            at,
            message: message.into(),
        }
    }
}

/// Collects the problems of one template, up to `MAX_PROBLEMS`.
#[derive(Debug, Default)]
pub struct Issues {
    pub list: Vec<Issue>,
    pub truncated: bool,
}

impl Issues {
    pub fn push(&mut self, issue: Issue) {
        if self.list.len() < MAX_PROBLEMS {
            self.list.push(issue);
        } else {
            self.truncated = true;
        }
    }

    pub fn is_empty(&self) -> bool {
        self.list.is_empty() && !self.truncated
    }

    pub fn finish(self, template: &str) -> Result<(), PageError> {
        if self.is_empty() {
            return Ok(());
        }
        Err(PageError {
            template: template.to_owned(),
            problems: self.list,
            truncated: self.truncated,
        })
    }
}

/// What went wrong with one page template: at least one problem, at most
/// `MAX_PROBLEMS`. `template` is the path the caller named it by.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PageError {
    pub template: String,
    pub problems: Vec<Issue>,
    /// More problems were found than are listed.
    pub truncated: bool,
}

impl PageError {
    /// Each problem as `path:line:col: message`.
    pub fn lines(&self) -> Vec<String> {
        self.problems
            .iter()
            .map(|issue| located(&self.template, issue))
            .collect()
    }
}

fn located(template: &str, issue: &Issue) -> String {
    match issue.at {
        Some(at) => format!("{template}:{}:{}: {}", at.line, at.column, issue.message),
        None => format!("{template}: {}", issue.message),
    }
}

impl fmt::Display for PageError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let Some((first, rest)) = self.problems.split_first() else {
            return f.write_str(&self.template);
        };
        f.write_str(&located(&self.template, first))?;
        match (rest.len(), self.truncated) {
            (0, false) => Ok(()),
            (_, true) => f.write_str(" (and more problems)"),
            (1, false) => f.write_str(" (and 1 more problem)"),
            (more, false) => write!(f, " (and {more} more problems)"),
        }
    }
}

impl std::error::Error for PageError {}

/// The candidate closest to `word`, when one is close enough to be a typo:
/// at most a third of the word's length in edits, and at least one.
pub fn suggest<'a>(word: &str, candidates: impl IntoIterator<Item = &'a str>) -> Option<&'a str> {
    let limit = (word.chars().count() / 3).max(1);
    candidates
        .into_iter()
        .filter(|candidate| *candidate != word)
        .map(|candidate| (distance(word, candidate), candidate))
        .filter(|(edits, _)| *edits <= limit)
        .min()
        .map(|(_, candidate)| candidate)
}

/// The edit distance between two short words, where swapping two neighbours
/// is one edit (optimal string alignment): `frist` is one typo of `first`.
fn distance(a: &str, b: &str) -> usize {
    let a: Vec<char> = a.chars().collect();
    let b: Vec<char> = b.chars().collect();
    let width = b.len() + 1;
    let mut cells: Vec<usize> = (0..(a.len() + 1) * width).collect();
    for i in 0..=a.len() {
        cells[i * width] = i;
    }
    for i in 1..=a.len() {
        for j in 1..=b.len() {
            cells[i * width + j] = step(&cells, &a, &b, i, j, width);
        }
    }
    cells[a.len() * width + b.len()]
}

fn step(cells: &[usize], a: &[char], b: &[char], i: usize, j: usize, width: usize) -> usize {
    let cost = usize::from(a[i - 1] != b[j - 1]);
    let best = (cells[(i - 1) * width + j] + 1)
        .min(cells[i * width + j - 1] + 1)
        .min(cells[(i - 1) * width + j - 1] + cost);
    let swapped = i > 1 && j > 1 && a[i - 1] == b[j - 2] && a[i - 2] == b[j - 1];
    if swapped {
        return best.min(cells[(i - 2) * width + j - 2] + 1);
    }
    best
}
