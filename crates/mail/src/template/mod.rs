//! The email template engine: a small fixed language (`{{ path }}`,
//! `{% if %}`, `{% for %}`) compiled once, verified against the shape of its
//! context, and rendered to a subject, a text part and an html part.
//!
//! Values inserted in the html part are escaped, values inserted in the
//! subject cannot contain a line break, and every size is bounded.

mod error;
pub mod limits;
mod render;
mod shape;
mod text;
mod value;

#[cfg(test)]
mod tests;

pub use hinoki_template::{
    safe_address, HtmlEvent, HtmlScanner, Part, Pos, Problem, Reason, TemplateError,
};
pub use shape::{Refusal, Shape};
pub use value::{Map, Value};

use hinoki_template::context::classify;
use hinoki_template::lexer::{split_layout, tokens, Dialect, Token};
use hinoki_template::parser::{parse, Budget, Node};
use limits::{MAX_BODY_SOURCE_BYTES, MAX_NAME_BYTES, MAX_SUBJECT_SOURCE_BYTES};

/// A compiled 1-level layout wrapping a template's html (and optionally text).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Layout {
    name: String,
    html: (String, String),
    html_len: usize,
    text: Option<(String, String)>,
    text_len: Option<usize>,
}

impl Layout {
    /// Compiles a layout from its `html` (required) and optional `text`.
    /// Each part must contain exactly one `{% content %}` tag and no outputs
    /// or other tags.
    pub fn compile(name: &str, html: &str, text: Option<&str>) -> Result<Self, TemplateError> {
        if !valid_name(name) {
            let problem = Problem::new(Reason::InvalidName);
            return Err(TemplateError::single(&shown(name), problem));
        }
        let fail = |problem| TemplateError::single(name, problem);
        if html.len() > MAX_BODY_SOURCE_BYTES {
            return Err(fail(
                Problem::new(Reason::TooLarge).within(Part::Html, None),
            ));
        }
        if text.is_some_and(|src| src.len() > MAX_BODY_SOURCE_BYTES) {
            return Err(fail(
                Problem::new(Reason::TooLarge).within(Part::Text, None),
            ));
        }
        let html_parts = split_layout(html, Part::Html).map_err(fail)?;
        let text_parts = text
            .map(|src| split_layout(src, Part::Text))
            .transpose()
            .map_err(fail)?;
        Ok(Self {
            name: name.to_owned(),
            html: html_parts,
            html_len: html.len(),
            text: text_parts,
            text_len: text.map(str::len),
        })
    }

    pub fn name(&self) -> &str {
        &self.name
    }
}

/// The rendered parts of a template.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Rendered {
    pub subject: String,
    pub text: String,
    pub html: String,
}

/// A compiled template: `compile` checks the syntax and the sizes, `verify`
/// checks the variables against a context shape, `render` produces the parts.
#[derive(Clone, Debug)]
pub struct Template {
    name: String,
    subject: Vec<Node>,
    text: Option<Vec<Node>>,
    html: Vec<Node>,
}

fn valid_name(name: &str) -> bool {
    let bytes = name.as_bytes();
    let first = bytes
        .first()
        .is_some_and(|b| b.is_ascii_lowercase() || b.is_ascii_digit());
    first
        && bytes.len() <= MAX_NAME_BYTES
        && bytes
            .iter()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'_' | b'-'))
}

/// The name as shown in an error: printable ASCII, cut to the limit.
fn shown(name: &str) -> String {
    name.chars()
        .take(MAX_NAME_BYTES)
        .map(|ch| if ch.is_ascii_graphic() { ch } else { '?' })
        .collect()
}

fn check_sizes(
    subject: &str,
    text: Option<&str>,
    html: &str,
    layout: Option<&Layout>,
) -> Result<(), Problem> {
    let text_len = match (text, layout.and_then(|l| l.text_len)) {
        (Some(src), Some(l_len)) => src.len().saturating_add(l_len),
        (Some(src), None) => src.len(),
        (None, _) => 0,
    };
    let html_len = match layout {
        Some(l) => html.len().saturating_add(l.html_len),
        None => html.len(),
    };
    let parts = [
        (Part::Subject, subject.len(), MAX_SUBJECT_SOURCE_BYTES),
        (Part::Text, text_len, MAX_BODY_SOURCE_BYTES),
        (Part::Html, html_len, MAX_BODY_SOURCE_BYTES),
    ];
    match parts.into_iter().find(|(_, size, limit)| size > limit) {
        Some((part, _, _)) => Err(Problem::new(Reason::TooLarge).within(part, None)),
        None => Ok(()),
    }
}

fn wrap_tokens(found: Vec<Token>, wrapper: Option<&(String, String)>) -> Vec<Token> {
    let Some((before, after)) = wrapper else {
        return found;
    };
    let mut wrapped = Vec::with_capacity(found.len() + 2);
    if !before.is_empty() {
        wrapped.push(Token::Text(before.clone()));
    }
    wrapped.extend(found);
    if !after.is_empty() {
        wrapped.push(Token::Text(after.clone()));
    }
    wrapped
}

fn compile_part(
    src: &str,
    part: Part,
    wrapper: Option<&(String, String)>,
    budget: &mut Budget,
) -> Result<Vec<Node>, Problem> {
    let found = wrap_tokens(tokens(src, Dialect::Mail, part)?, wrapper);
    let found = if part == Part::Html {
        classify(found)?
    } else {
        found
    };
    parse(found, Dialect::Mail, part, budget)
}

impl Template {
    /// Compiles the three parts. `text` is optional: without it the text is
    /// derived from the rendered html.
    pub fn compile(
        name: &str,
        subject: &str,
        text: Option<&str>,
        html: &str,
    ) -> Result<Self, TemplateError> {
        Self::compile_with_layout(name, subject, text, html, None)
    }

    /// Compiles the three parts, optionally wrapping `html` (and `text` when
    /// both the template and layout provide it) with `layout`.
    pub fn compile_with_layout(
        name: &str,
        subject: &str,
        text: Option<&str>,
        html: &str,
        layout: Option<&Layout>,
    ) -> Result<Self, TemplateError> {
        if !valid_name(name) {
            let problem = Problem::new(Reason::InvalidName);
            return Err(TemplateError::single(&shown(name), problem));
        }
        let fail = |problem| TemplateError::single(name, problem);
        check_sizes(subject, text, html, layout).map_err(fail)?;
        let mut budget = Budget::new();
        let subject = compile_part(subject, Part::Subject, None, &mut budget).map_err(fail)?;
        let text_wrapper = layout.and_then(|l| l.text.as_ref());
        let text = text
            .map(|src| compile_part(src, Part::Text, text_wrapper, &mut budget))
            .transpose()
            .map_err(fail)?;
        let html_wrapper = layout.map(|l| &l.html);
        let html = compile_part(html, Part::Html, html_wrapper, &mut budget).map_err(fail)?;
        Ok(Self {
            name: name.to_owned(),
            subject,
            text,
            html,
        })
    }

    pub fn name(&self) -> &str {
        &self.name
    }

    /// Every problem between the template and the shape of its context, at
    /// most `MAX_PROBLEMS`.
    pub fn verify(&self, shape: &Shape) -> Result<(), TemplateError> {
        let mut parts: Vec<(Part, &[Node])> = vec![(Part::Subject, &self.subject)];
        if let Some(text) = &self.text {
            parts.push((Part::Text, text));
        }
        parts.push((Part::Html, &self.html));
        shape::verify(&self.name, &parts, shape)
    }

    /// Renders against `context` (a map), stopping at the first problem.
    pub fn render(&self, context: &Value) -> Result<Rendered, TemplateError> {
        let fail = |problem| TemplateError::single(&self.name, problem);
        if !matches!(context, Value::Map(_)) {
            return Err(fail(Problem::new(Reason::NotAnObject)));
        }
        let mut iterations = 0;
        let subject = render::render_part(&self.subject, context, Part::Subject, &mut iterations)
            .map_err(fail)?;
        let text = self
            .text
            .as_ref()
            .map(|nodes| render::render_part(nodes, context, Part::Text, &mut iterations))
            .transpose()
            .map_err(fail)?;
        let html =
            render::render_part(&self.html, context, Part::Html, &mut iterations).map_err(fail)?;
        let text = match text {
            Some(text) => text,
            None => text::derive(&html).map_err(fail)?,
        };
        Ok(Rendered {
            subject,
            text,
            html,
        })
    }
}
