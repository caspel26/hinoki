//! Splits page template source into text, `{{ path }}` values and `{% tag %}`
//! blocks, with the position of each. It shares the openers, the standalone
//! line rule and the path grammar with the mail lexer (`crate::lexer`); only
//! the tags differ.
//!
//! `{{`, `{%` and `{#` open a tag; a lone `{`, `}`, `%` or `#` is text. A tag
//! that opens and does not parse is a problem at its position, never literal
//! text. Lexing goes on after such a tag, so one run reports every broken tag
//! (up to `MAX_PROBLEMS`); an unclosed one ends it.

use crate::error::{Pos, Reason};
use crate::lexer::{
    find_open, is_ident, parse_path, position, standalone_span, trim_inner, Cursor, OpenKind, Path,
};
use crate::limits::{MAX_IDENT_BYTES, MAX_PATH_SEGMENTS};
use crate::page::error::{suggest, Code, Issue, Issues};
use crate::page::usetag::{parse_section, parse_use, UseTag};

/// The words of the page dialect. None of them can name a loop variable, a
/// parameter or a section. `loop` and `children` are read as values: `loop`
/// inside a `for`, `children` as the body a component is given.
pub const RESERVED: [&str; 18] = [
    "if",
    "elif",
    "else",
    "endif",
    "for",
    "in",
    "empty",
    "endfor",
    "use",
    "enduse",
    "section",
    "endsection",
    "not",
    "parent",
    "loop",
    "children",
    "true",
    "false",
];

/// The fields of `loop` inside a `for`.
pub const LOOP_FIELDS: [&str; 3] = ["index", "first", "last"];

/// The tag words, for "did you mean".
const TAG_WORDS: [&str; 11] = [
    "if",
    "elif",
    "else",
    "endif",
    "for",
    "empty",
    "endfor",
    "use",
    "enduse",
    "section",
    "endsection",
];

/// How an `if` or `elif` tests its path: truthiness or `is none`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TestKind {
    Truthy,
    IsNone,
}

/// The test of an `if` or `elif`: a path, `not` and a path, or `path is [not] none`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Test {
    pub kind: TestKind,
    pub negated: bool,
    pub path: Path,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Tag {
    If(Test),
    Elif(Test),
    Else,
    EndIf,
    For { var: String, iter: Path },
    Empty,
    EndFor,
    Use(UseTag),
    EndUse,
    Section(String),
    EndSection,
}

impl Tag {
    /// The tag as the messages name it: `{% if %}`.
    pub fn shown(&self) -> &'static str {
        match self {
            Tag::If(_) => "{% if %}",
            Tag::Elif(_) => "{% elif %}",
            Tag::Else => "{% else %}",
            Tag::EndIf => "{% endif %}",
            Tag::For { .. } => "{% for %}",
            Tag::Empty => "{% empty %}",
            Tag::EndFor => "{% endfor %}",
            Tag::Use(_) => "{% use %}",
            Tag::EndUse => "{% enduse %}",
            Tag::Section(_) => "{% section %}",
            Tag::EndSection => "{% endsection %}",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Token {
    /// Literal text and the position of its first character.
    Text {
        text: String,
        at: Pos,
    },
    Output {
        path: Path,
        at: Pos,
    },
    Tag {
        tag: Tag,
        at: Pos,
    },
}

pub fn is_reserved(word: &str) -> bool {
    RESERVED.contains(&word)
}

/// The tag or value as written, cut to a readable length for a message.
fn shown(inner: &str) -> String {
    const LONGEST: usize = 60;
    if inner.chars().count() <= LONGEST {
        return inner.to_owned();
    }
    let cut: String = inner.chars().take(LONGEST).collect();
    format!("{cut}…")
}

fn path_problem(reason: Reason, written: &str) -> (Code, String) {
    match reason {
        Reason::InvalidPath => (
            Code::InvalidPath,
            format!(
                "{written}: a path has at most {MAX_PATH_SEGMENTS} names of at most \
                 {MAX_IDENT_BYTES} bytes each"
            ),
        ),
        _ => (
            Code::Syntax,
            format!(
                "{written}: only a name or a dotted path goes inside {{{{ }}}}; format the \
                 value in Python"
            ),
        ),
    }
}

/// Checks what a path may start with: not a reserved word, except `loop`
/// with one of its fields and `children` alone.
fn check_start(path: &Path, written: &str) -> Result<(), (Code, String)> {
    let first = path.segments[0].as_str();
    match first {
        "loop" => check_loop(path, written),
        "children" if path.segments.len() > 1 => Err((
            Code::Syntax,
            format!("{written}: children is a block of html; it has no fields"),
        )),
        "children" => Ok(()),
        word if is_reserved(word) => Err((
            Code::ReservedWord,
            format!("{written}: {word} is a reserved word; it cannot name a value"),
        )),
        _ => Ok(()),
    }
}

fn check_loop(path: &Path, written: &str) -> Result<(), (Code, String)> {
    let field = path.segments.get(1).map(String::as_str);
    if path.segments.len() == 2 && field.is_some_and(|f| LOOP_FIELDS.contains(&f)) {
        return Ok(());
    }
    let hint = field
        .and_then(|f| suggest(f, LOOP_FIELDS))
        .map(|f| format!("; did you mean loop.{f}?"))
        .unwrap_or_default();
    Err((
        Code::InvalidLoop,
        format!("{written}: loop has the fields index (from 1), first and last{hint}"),
    ))
}

/// A path that a value, a test, a loop or a component attribute reads.
pub(crate) fn read_path(text: &str, written: &str) -> Result<Path, (Code, String)> {
    let path = parse_path(text).map_err(|reason| path_problem(reason, written))?;
    check_start(&path, written)?;
    Ok(path)
}

fn parse_test(words: &[&str], written: &str) -> Result<Test, (Code, String)> {
    let (kind, negated, path) = match words {
        ["not", path] => (TestKind::Truthy, true, *path),
        [path] if *path != "not" => (TestKind::Truthy, false, *path),
        [path, "is", "none"] => (TestKind::IsNone, false, *path),
        [path, "is", "not", "none"] => (TestKind::IsNone, true, *path),
        _ => {
            return Err((
                Code::Syntax,
                format!(
                    "{written}: a test is a path, not and a path, or a path with is none / \
                     is not none, such as {{% if user.name %}} or {{% if count is none %}}; \
                     there are no comparisons"
                ),
            ))
        }
    };
    let path = read_path(path, written)?;
    if path.segments == ["loop", "index"] {
        return Err((
            Code::InvalidLoop,
            format!("{written}: loop.index is never false; test loop.first or loop.last"),
        ));
    }
    Ok(Test {
        kind,
        negated,
        path,
    })
}

fn parse_var(word: &str, written: &str) -> Result<String, (Code, String)> {
    if is_reserved(word) {
        return Err((
            Code::ReservedWord,
            format!(
                "{written}: {word} is a reserved word; choose another name for the loop variable"
            ),
        ));
    }
    if !is_ident(word) {
        return Err((
            Code::Syntax,
            format!("{written}: the loop variable is a name (letters, digits and _)"),
        ));
    }
    if word.len() > MAX_IDENT_BYTES {
        return Err((
            Code::InvalidPath,
            format!("{written}: a name is at most {MAX_IDENT_BYTES} bytes"),
        ));
    }
    Ok(word.to_owned())
}

fn parse_for(words: &[&str], written: &str) -> Result<Tag, (Code, String)> {
    let ["for", var, "in", iter] = words else {
        return Err((
            Code::Syntax,
            format!("{written}: write {{% for item in items %}}"),
        ));
    };
    let var = parse_var(var, written)?;
    let iter = read_path(iter, written)?;
    if iter.segments[0] == "children" {
        return Err((
            Code::Syntax,
            format!("{written}: children is a block of html, not a list"),
        ));
    }
    Ok(Tag::For { var, iter })
}

fn bare(tag: Tag, rest: &[&str], written: &str) -> Result<Tag, (Code, String)> {
    if rest.is_empty() {
        return Ok(tag);
    }
    Err((
        Code::Syntax,
        format!("{written}: {} takes nothing after its name", tag.shown()),
    ))
}

fn unknown(word: &str, written: &str) -> (Code, String) {
    if word.starts_with(|c: char| c.is_ascii_uppercase()) {
        return (
            Code::UnknownTag,
            format!("unknown tag {written}; a component is used with {{% use {word} %}}"),
        );
    }
    let hint = match suggest(word, TAG_WORDS) {
        Some(tag) => format!("; did you mean {{% {tag} %}}?"),
        None => String::from("."),
    };
    (
        Code::UnknownTag,
        format!(
            "unknown tag {written}{hint} Blocks are if and for; a component name starts with an \
             uppercase letter"
        ),
    )
}

/// The words of a tag, split at blanks outside double quotes.
fn words<'a>(inner: &'a str, written: &str) -> Result<Vec<&'a str>, (Code, String)> {
    let mut found = Vec::new();
    let mut start = None;
    let mut quoted = false;
    for (at, ch) in inner.char_indices() {
        match ch {
            '"' => quoted = !quoted,
            ' ' | '\t' if !quoted => {
                if let Some(from) = start.take() {
                    found.push(&inner[from..at]);
                }
                continue;
            }
            _ => {}
        }
        start.get_or_insert(at);
    }
    if quoted {
        return Err((
            Code::Syntax,
            format!("{written}: a \" opens a literal that is never closed"),
        ));
    }
    found.extend(start.map(|from| &inner[from..]));
    Ok(found)
}

fn parse_tag(inner: &str) -> Result<Tag, (Code, String)> {
    let (body, bodiless) = match inner.strip_suffix('/') {
        Some(rest) => (rest.trim_end_matches([' ', '\t']), true),
        None => (inner, false),
    };
    let close = if bodiless { "/%}" } else { "%}" };
    let written = format!("{{% {} {close}", shown(body));
    let words = words(body, &written)?;
    let Some((first, rest)) = words.split_first() else {
        return Err((
            Code::Syntax,
            String::from("{% %} is an empty tag; the blocks are if and for"),
        ));
    };
    if *first == "use" {
        return Ok(Tag::Use(parse_use(rest, &written, bodiless)?));
    }
    if bodiless && TAG_WORDS.contains(first) {
        return Err((
            Code::Syntax,
            format!("{written}: only {{% use %}} ends with /%}}"),
        ));
    }
    match *first {
        "if" => Ok(Tag::If(parse_test(rest, &written)?)),
        "elif" => Ok(Tag::Elif(parse_test(rest, &written)?)),
        "else" => bare(Tag::Else, rest, &written),
        "endif" => bare(Tag::EndIf, rest, &written),
        "for" => parse_for(&words, &written),
        "empty" => bare(Tag::Empty, rest, &written),
        "endfor" => bare(Tag::EndFor, rest, &written),
        "enduse" => bare(Tag::EndUse, rest, &written),
        "section" => Ok(Tag::Section(parse_section(rest, &written)?)),
        "endsection" => bare(Tag::EndSection, rest, &written),
        word => Err(unknown(word, &written)),
    }
}

fn parse_output(inner: &str) -> Result<Path, (Code, String)> {
    let written = format!("{{{{ {} }}}}", shown(inner));
    read_path(inner, &written)
}

/// Where `%}` closes a tag, skipping double-quoted literals, so that
/// `label="50%}"` stays inside its tag.
fn find_tag_close(rest: &str) -> Option<usize> {
    let bytes = rest.as_bytes();
    let mut quoted = false;
    for (at, byte) in bytes.iter().enumerate() {
        match byte {
            b'"' => quoted = !quoted,
            b'%' if !quoted && bytes.get(at + 1) == Some(&b'}') => return Some(at),
            _ => {}
        }
    }
    None
}

struct Lexer<'a> {
    src: &'a str,
    cursor: Cursor<'a>,
    text_cursor: Cursor<'a>,
    out: Vec<Token>,
    issues: Issues,
    text_from: usize,
}

impl Lexer<'_> {
    fn issue(&mut self, code: Code, offset: usize, message: impl Into<String>) {
        let at = position(self.src, offset);
        self.issues.push(Issue::new(code, Some(at), message));
    }

    fn push_text(&mut self, end: usize) {
        let from = self.text_from.min(end);
        if from < end {
            // Text runs come in source order, so their own cursor only moves
            // forward (the tag cursor may already be past `from`).
            let at = self.text_cursor.pos(from);
            let text = self.src[from..end].to_owned();
            self.out.push(Token::Text { text, at });
        }
    }

    /// Drops the tag at `open..end` from the text, with its line when it
    /// stands alone on it.
    fn skip_tag(&mut self, open: usize, end: usize) {
        let (text_end, resume) =
            standalone_span(self.src, self.text_from, open, end).unwrap_or((open, end));
        self.push_text(text_end);
        self.text_from = resume;
    }

    fn comment(&mut self, open: usize) -> bool {
        let Some(found) = self.src[open + 2..].find("#}") else {
            self.issue(
                Code::UnclosedTag,
                open,
                "{# comment opened here is never closed; close it with #}",
            );
            return false;
        };
        self.skip_tag(open, open + 2 + found + 2);
        true
    }

    /// `{{{ x }}}`: the old block placeholder, refused with its fix.
    fn triple(&mut self, open: usize) -> bool {
        let Some(found) = self.src[open + 3..].find("}}") else {
            self.issue(
                Code::UnclosedTag,
                open,
                "{{ opened here is never closed; close it with }}",
            );
            return false;
        };
        let mut end = open + 3 + found + 2;
        if self.src[end..].starts_with('}') {
            end += 1;
        }
        self.issue(
            Code::Syntax,
            open,
            "{{{ }}} is not needed: write {{ body }}; a block renders as html in text",
        );
        self.text_from = end;
        true
    }

    fn output(&mut self, open: usize) -> bool {
        if self.src[open + 2..].starts_with('{') {
            return self.triple(open);
        }
        let Some(found) = self.src[open + 2..].find("}}") else {
            self.issue(
                Code::UnclosedTag,
                open,
                "{{ opened here is never closed; close it with }}",
            );
            return false;
        };
        let close = open + 2 + found;
        let (range, at) = trim_inner(self.src, &mut self.cursor, open + 2, close);
        self.push_text(open);
        match parse_output(&self.src[range]) {
            Ok(path) => self.out.push(Token::Output { path, at }),
            Err((code, message)) => self.issues.push(Issue::new(code, Some(at), message)),
        }
        self.text_from = close + 2;
        true
    }

    fn tag(&mut self, open: usize) -> bool {
        let rest = &self.src[open + 2..];
        let found = match (find_tag_close(rest), rest.find("%}")) {
            (Some(found), _) => found,
            (None, Some(plain)) => {
                // A quote that never closes: the tag ends at its first `%}`.
                self.issue(
                    Code::Syntax,
                    open,
                    "a \" in this tag opens a literal that is never closed",
                );
                self.skip_tag(open, open + 2 + plain + 2);
                return true;
            }
            (None, None) => {
                self.issue(
                    Code::UnclosedTag,
                    open,
                    "{% opened here is never closed; close it with %}",
                );
                return false;
            }
        };
        let close = open + 2 + found;
        let (range, at) = trim_inner(self.src, &mut self.cursor, open + 2, close);
        let parsed = parse_tag(&self.src[range]);
        self.skip_tag(open, close + 2);
        match parsed {
            Ok(tag) => self.out.push(Token::Tag { tag, at }),
            Err((code, message)) => self.issues.push(Issue::new(code, Some(at), message)),
        }
        true
    }

    fn run(mut self) -> (Vec<Token>, Issues) {
        while let Some((open, kind)) = find_open(self.src, self.text_from) {
            let more = match kind {
                OpenKind::Comment => self.comment(open),
                OpenKind::Output => self.output(open),
                OpenKind::Tag => self.tag(open),
            };
            if !more {
                return (self.out, self.issues);
            }
        }
        self.push_text(self.src.len());
        (self.out, self.issues)
    }
}

/// The tokens of a page template and the problems found reading them.
pub fn tokens(src: &str) -> (Vec<Token>, Issues) {
    if let Some(offset) = src.find('\0') {
        let mut issues = Issues::default();
        let at = position(src, offset);
        issues.push(Issue::new(
            Code::ControlCharacter,
            Some(at),
            "a NUL character is refused in a template",
        ));
        return (Vec::new(), issues);
    }
    Lexer {
        src,
        cursor: Cursor::new(src),
        text_cursor: Cursor::new(src),
        out: Vec::new(),
        issues: Issues::default(),
        text_from: 0,
    }
    .run()
}
