//! The page dialect: the template language of pages, components and themes
//! (ADR 0012). It shares the openers, the path grammar, the html scanner and
//! the limits with the mail dialect, and reads its own tags:
//! `{% if %}`/`{% elif %}`/`{% else %}`, `{% for %}`/`{% empty %}` with
//! `loop.index`, `loop.first` and `loop.last`, and `{# comments #}`.
//!
//! Every value and block tag is checked against the html around it
//! (`check`): branches end where they start, block tags sit only where the
//! html reads the same whichever branch runs, and values in address
//! attributes are checked with their literal text when they are rendered.
//!
//! `Library::compose` then checks the components of an application together:
//! every `use` resolves, no cycle, at most 16 levels, and a bounded expanded
//! size.
//!
//! `compile` reads a template and reports every problem it finds, up to
//! `MAX_PROBLEMS`, each with its line and column.

mod address;
pub mod calls;
pub mod check;
pub mod compose;
pub mod error;
pub mod lexer;
pub mod names;
pub mod params;
pub mod parser;
pub mod profile;
pub mod usetag;

pub use check::{url_or_invalid, INVALID_URL};
pub use compose::{
    compose, Call, Composition, Library, Loader, MAX_COMPONENTS, MAX_COMPOSED_NODES,
    MAX_COMPOSED_TREE_NODES,
};
pub use error::{Code, Issue, Issues, PageError};
pub use lexer::TestKind;
pub use params::{Inferred, Param};
pub use parser::{Branch, Node, Read, Slot};
pub use profile::{FormUse, Kind, Profile, Required};

use crate::lexer::position;

/// The largest page template source, in bytes: a theme component file
/// (design §9.4). The profiles that allow less check their own limit.
pub const MAX_SOURCE_BYTES: usize = 256 * 1024;

/// A compiled page template: its name (the path messages show) and its tree.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PageTemplate {
    pub name: String,
    pub nodes: Vec<Node>,
    /// The parameters inferred from the template (design §4.4).
    pub inferred: Inferred,
    /// Parameters declared to carry rendered blocks by a Python class or contract.
    pub block_parameters: Vec<String>,
}

/// Compiles a page template named `name` (the path its problems show) with
/// the html check only, and no element policy: the templates of an
/// application, an override directory or a theme are compiled with
/// `compile_as` and their profile.
pub fn compile(name: &str, src: &str) -> Result<PageTemplate, PageError> {
    compile_with(name, src, None)
}

/// Compiles a page template named `name` under `profile`: the html check,
/// then the elements and attributes the profile allows and requires.
pub fn compile_as(name: &str, src: &str, profile: &Profile) -> Result<PageTemplate, PageError> {
    compile_with(name, src, Some(profile))
}

fn compile_with(
    name: &str,
    src: &str,
    profile: Option<&Profile>,
) -> Result<PageTemplate, PageError> {
    let limit = profile.map_or(MAX_SOURCE_BYTES, Profile::max_bytes);
    if src.len() > limit {
        let mut issues = Issues::default();
        issues.push(Issue::new(
            Code::TooLarge,
            None,
            format!("a template is at most {limit} bytes"),
        ));
        issues.finish(name)?;
    }
    let (tokens, issues) = lexer::tokens(src);
    issues.finish(name)?;
    let mut checked = Issues::default();
    if let Some(profile) = profile {
        profile::check(&tokens, profile, &mut checked);
    }
    let (mut nodes, mut issues) = parser::parse(tokens);
    if issues.is_empty() {
        check::check(&mut nodes, position(src, src.len()), &mut issues);
    }
    let inferred = params::infer(&nodes);
    params::loop_names(&nodes, &inferred, &mut issues);
    issues.truncated |= checked.truncated;
    checked
        .list
        .into_iter()
        .for_each(|issue| issues.push(issue));
    issues.finish(name)?;
    Ok(PageTemplate {
        name: name.to_owned(),
        nodes,
        inferred,
        block_parameters: Vec::new(),
    })
}
