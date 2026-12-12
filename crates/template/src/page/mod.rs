//! The page dialect: the template language of pages, components and themes
//! (ADR 0012). It shares the openers, the path grammar, the html scanner and
//! the limits with the mail dialect, and reads its own tags:
//! `{% if %}`/`{% elif %}`/`{% else %}`, `{% for %}`/`{% empty %}` with
//! `loop.index`, `loop.first` and `loop.last`, and `{# comments #}`.
//!
//! `compile` reads a template and reports every problem it finds, up to
//! `MAX_PROBLEMS`, each with its line and column.

pub mod error;
pub mod lexer;
pub mod parser;

pub use error::{Code, Issue, Issues, PageError};
pub use parser::{Branch, Node, Read};

/// The largest page template source, in bytes: a theme component file
/// (design §9.4). The profiles that allow less check their own limit.
pub const MAX_SOURCE_BYTES: usize = 256 * 1024;

/// A compiled page template: its name (the path messages show) and its tree.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PageTemplate {
    pub name: String,
    pub nodes: Vec<Node>,
}

/// Compiles a page template named `name` (the path its problems show).
pub fn compile(name: &str, src: &str) -> Result<PageTemplate, PageError> {
    if src.len() > MAX_SOURCE_BYTES {
        let mut issues = Issues::default();
        issues.push(Issue::new(
            Code::TooLarge,
            None,
            format!("a template is at most {MAX_SOURCE_BYTES} bytes"),
        ));
        issues.finish(name)?;
    }
    let (tokens, issues) = lexer::tokens(src);
    issues.finish(name)?;
    let (nodes, issues) = parser::parse(tokens);
    issues.finish(name)?;
    Ok(PageTemplate {
        name: name.to_owned(),
        nodes,
    })
}
