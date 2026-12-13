//! The page profiles' rule for the literal text of addresses (design §9.2).
//!
//! A value in an address is checked when it is rendered (`check`); the text
//! a template writes itself is checked here, when it is compiled:
//!
//! - in every profile, a fully literal address has no scheme, or `http`,
//!   `https`, `mailto` or `tel`, and no character reference before its scheme
//!   is settled;
//! - in a theme or an override, an attribute that loads a resource (`src`,
//!   `srcset`, `poster`, `ping`, `href` outside `<a>` and `<area>`, ...) names
//!   no host and no scheme at all: its literal text, with its values left
//!   out, is a path on the page's own site. `srcset`, `imagesrcset` and `ping`
//!   hold no block tag, so every address they hold is read here.

use crate::scanner::{PAGE_URL_ATTRIBUTES, SCHEMES};

/// What a browser does with an address attribute.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Follow {
    /// It goes there when the user asks: a link, a form, a citation.
    Navigate,
    /// It loads it with the page.
    Load,
    /// It loads every address of a list (`srcset`, `imagesrcset`, `ping`).
    LoadList,
}

/// How a browser follows attribute `attr` of element `element`, if it holds
/// an address.
pub(crate) fn follow(element: &str, attr: &str) -> Option<Follow> {
    match attr {
        "srcset" | "imagesrcset" | "ping" => Some(Follow::LoadList),
        "xml:base" => Some(Follow::Load),
        "href" | "xlink:href" if matches!(element, "a" | "area") => Some(Follow::Navigate),
        "action" | "formaction" | "cite" | "longdesc" | "usemap" => Some(Follow::Navigate),
        attr if PAGE_URL_ATTRIBUTES.contains(&attr) => Some(Follow::Load),
        _ => None,
    }
}

/// The literal text of an address attribute, as the profiles read it.
pub(crate) struct Literal<'a> {
    /// The literal text, with the values placed in it left out.
    pub(crate) text: &'a str,
    /// Values are placed in it.
    pub(crate) values: bool,
    /// A block tag sits in it.
    pub(crate) blocks: bool,
}

/// Why the literal text of an address is refused, if it is: `loads` applies
/// the theme and override rule to the attributes that load a resource.
pub(crate) fn problem(follow: Follow, literal: &Literal, loads: bool) -> Option<String> {
    let whole = !literal.values && !literal.blocks;
    match follow {
        Follow::LoadList if !loads => None,
        Follow::LoadList if literal.blocks => Some(LIST_BLOCK.to_owned()),
        Follow::LoadList => literal
            .text
            .split(|ch: char| ch.is_ascii_whitespace() || ch == ',')
            .find_map(loaded),
        Follow::Load if loads && !literal.blocks => loaded(literal.text),
        _ if whole => scheme(literal.text),
        _ => None,
    }
}

const LIST_BLOCK: &str = "a block tag is refused in srcset, imagesrcset and ping: each address \
                          they hold is checked when the template is compiled; write every \
                          candidate as a literal path";

/// How the start of an address settles where it points.
enum Settled {
    /// No scheme: a path, a query or a fragment of the page's own site, or
    /// `//host`.
    Relative,
    /// The scheme, in lower case.
    Scheme(String),
    /// A `&` before the scheme is settled: a character reference can hide a
    /// colon or a scheme character.
    Reference,
}

/// The address as a browser's url parser reads it: blanks and control
/// characters before it are dropped, tabs and line breaks anywhere, and a
/// backslash is a slash in an `http` address.
fn normalized(text: &str) -> String {
    text.trim_start_matches(|ch: char| ch <= ' ')
        .chars()
        .filter(|ch| !matches!(ch, '\t' | '\n' | '\r'))
        .map(|ch| if ch == '\\' { '/' } else { ch })
        .collect()
}

fn settle(text: &str) -> Settled {
    for (at, ch) in text.char_indices() {
        match ch {
            '/' | '?' | '#' => return Settled::Relative,
            '&' => return Settled::Reference,
            ':' if is_scheme(&text[..at]) => {
                return Settled::Scheme(text[..at].to_ascii_lowercase())
            }
            ':' => return Settled::Relative,
            _ => {}
        }
    }
    Settled::Relative
}

fn is_scheme(text: &str) -> bool {
    let mut chars = text.chars();
    chars.next().is_some_and(|ch| ch.is_ascii_alphabetic())
        && chars.all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '+' | '-' | '.'))
}

const REFERENCE: &str = "a character reference (&...) before the scheme of an address is \
                         refused: it can hide a colon or a scheme; write the address with plain \
                         characters";

/// Why a fully literal address is refused: a scheme other than `http`,
/// `https`, `mailto` or `tel`, or a character reference before its scheme.
fn scheme(text: &str) -> Option<String> {
    match settle(&normalized(text)) {
        Settled::Relative => None,
        Settled::Reference => Some(REFERENCE.to_owned()),
        Settled::Scheme(scheme) if SCHEMES.contains(&scheme.as_str()) => None,
        Settled::Scheme(scheme) => Some(format!(
            "an address with the {scheme}: scheme is refused: an address has no scheme, or \
             http, https, mailto or tel; write a path such as /x or #x"
        )),
    }
}

const ORIGIN: &str = "an address that loads from another origin is refused in a theme or an \
                      override: it loads only from the page's own site; use a path such as \
                      assets/logo.svg or /static/logo.svg, or an address the view passes as a \
                      value";

/// Why an address that loads a resource is refused in a theme or an
/// override: a scheme, a host (`//host`), or a character reference in its
/// path, which can hide one (`/&#47;host`).
fn loaded(text: &str) -> Option<String> {
    let text = normalized(text);
    let path = text.split(['?', '#']).next().unwrap_or_default();
    match settle(&text) {
        Settled::Reference => Some(REFERENCE.to_owned()),
        Settled::Scheme(scheme) if matches!(scheme.as_str(), "http" | "https") => {
            Some(ORIGIN.to_owned())
        }
        Settled::Scheme(scheme) => Some(format!(
            "an address with the {scheme}: scheme is refused in an attribute that loads a \
             resource: use a path such as assets/logo.svg or /static/logo.svg"
        )),
        Settled::Relative if text.starts_with("//") => Some(ORIGIN.to_owned()),
        Settled::Relative if path.contains('&') => Some(
            "a character reference (&...) in the path of an address that loads a resource is \
             refused: it can hide a host, as in /&#47;host; write the path with plain characters"
                .to_owned(),
        ),
        Settled::Relative => None,
    }
}
