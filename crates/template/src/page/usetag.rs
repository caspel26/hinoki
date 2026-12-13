//! The component tags of the page dialect: `{% use Name a=b "…" /%}` (no
//! body), `{% use Name … %}…{% enduse %}` (with a body), `{% use parent … %}`
//! and `{% section name %}…{% endsection %}`.
//!
//! Whether a `use` has a body is written on the tag itself (`/%}` or `%}`),
//! never guessed from a later `{% enduse %}`, so nested uses read one way only
//! (design §4.2).

use crate::lexer::{is_ident, Path};
use crate::limits::{MAX_IDENT_BYTES, MAX_PATH_SEGMENTS};
use crate::page::error::Code;
use crate::page::lexer::{is_reserved, read_path};

/// The longest literal attribute value, in bytes.
pub const MAX_LITERAL_BYTES: usize = 256;

/// The component a `use` names.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Target {
    /// A component name, optionally qualified by module: `Badge`,
    /// `shop.components.Badge`.
    Name(String),
    /// `parent`: the version below the component being overridden.
    Parent,
}

impl Target {
    pub fn text(&self) -> &str {
        match self {
            Target::Name(name) => name,
            Target::Parent => "parent",
        }
    }
}

/// The value of an attribute on a `use`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ArgValue {
    Path(Path),
    Text(String),
    Bool(bool),
    Int(i64),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Arg {
    pub name: String,
    pub value: ArgValue,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct UseTag {
    pub target: Target,
    pub args: Vec<Arg>,
    /// Written `/%}`: the component gets no body.
    pub bodiless: bool,
}

impl UseTag {
    /// The tag as messages name it: `{% use Badge /%}`, `{% use Panel %}`.
    pub fn shown(&self) -> String {
        let close = if self.bodiless { "/%}" } else { "%}" };
        format!("{{% use {} {close}", self.target.text())
    }
}

type Refusal = (Code, String);

fn syntax(written: &str, why: &str) -> Refusal {
    (Code::Syntax, format!("{written}: {why}"))
}

/// A component name: `[A-Z][A-Za-z0-9]*`, optionally after lowercase module
/// names (`shop.components.Badge`).
fn component_name(word: &str, written: &str) -> Result<String, Refusal> {
    let segments: Vec<&str> = word.split('.').collect();
    let (last, modules) = segments.split_last().unwrap_or((&"", &[]));
    let named = last.starts_with(|c: char| c.is_ascii_uppercase())
        && last.chars().all(|c| c.is_ascii_alphanumeric());
    let moduled = modules
        .iter()
        .all(|m| is_ident(m) && !m.starts_with(|c: char| c.is_ascii_uppercase()));
    if !named || !moduled {
        return Err(syntax(
            written,
            "a component name starts with an uppercase letter (letters and digits), such as \
             Badge or shop.components.Badge",
        ));
    }
    if segments.len() > MAX_PATH_SEGMENTS || segments.iter().any(|s| s.len() > MAX_IDENT_BYTES) {
        return Err((
            Code::InvalidPath,
            format!(
                "{written}: a component name has at most {MAX_PATH_SEGMENTS} parts of at most \
                 {MAX_IDENT_BYTES} bytes each"
            ),
        ));
    }
    Ok(word.to_owned())
}

/// A name the component is given or a section name: an identifier that is
/// not a reserved word.
fn given_name(name: &str, written: &str, what: &str) -> Result<String, Refusal> {
    if name == "children" {
        return Err((
            Code::ReservedWord,
            format!(
                "{written}: children is the body between the tags; write it between \
                 {{% use %}} and {{% enduse %}}"
            ),
        ));
    }
    if is_reserved(name) {
        return Err((
            Code::ReservedWord,
            format!("{written}: {name} is a reserved word; it cannot name {what}"),
        ));
    }
    if !is_ident(name) {
        return Err(syntax(
            written,
            "write name=value with a name of letters, digits and _, and no blank around =",
        ));
    }
    if name.len() > MAX_IDENT_BYTES {
        return Err((
            Code::InvalidPath,
            format!("{written}: a name is at most {MAX_IDENT_BYTES} bytes"),
        ));
    }
    Ok(name.to_owned())
}

fn literal(text: &str, written: &str) -> Result<ArgValue, Refusal> {
    let inner = text
        .strip_prefix('"')
        .and_then(|rest| rest.strip_suffix('"'))
        .filter(|inner| !inner.contains('"'))
        .ok_or_else(|| {
            syntax(
                written,
                "a literal is one \"double-quoted\" text with no \" inside",
            )
        })?;
    if inner.len() > MAX_LITERAL_BYTES {
        return Err(syntax(
            written,
            &format!("a literal is at most {MAX_LITERAL_BYTES} bytes"),
        ));
    }
    Ok(ArgValue::Text(inner.to_owned()))
}

fn number(text: &str, written: &str) -> Result<ArgValue, Refusal> {
    text.parse::<i64>()
        .map(ArgValue::Int)
        .map_err(|_| syntax(written, "an integer is at most 19 digits"))
}

fn arg_value(text: &str, written: &str) -> Result<ArgValue, Refusal> {
    let digits = text.strip_prefix('-').unwrap_or(text);
    match text {
        "true" => Ok(ArgValue::Bool(true)),
        "false" => Ok(ArgValue::Bool(false)),
        _ if text.starts_with('"') => literal(text, written),
        _ if text.starts_with('\'') => Err(syntax(written, "write a literal in double quotes")),
        _ if !digits.is_empty() && digits.bytes().all(|b| b.is_ascii_digit()) => {
            number(text, written)
        }
        _ => Ok(ArgValue::Path(read_path(text, written)?)),
    }
}

/// `name=value`, or a bare `name` for `name=name`.
fn parse_arg(word: &str, written: &str) -> Result<Arg, Refusal> {
    let (name, value) = match word.split_once('=') {
        Some((name, value)) if !value.is_empty() => (name, value),
        Some(_) => return Err(syntax(written, "write name=value with no blank around =")),
        None => (word, word),
    };
    let name = given_name(name, written, "a value given to a component")?;
    let value = arg_value(value, written)?;
    Ok(Arg { name, value })
}

/// The words after `use`; `bodiless` when the tag ends with `/%}`.
pub fn parse_use(rest: &[&str], written: &str, bodiless: bool) -> Result<UseTag, Refusal> {
    let Some((first, words)) = rest.split_first() else {
        return Err(syntax(
            written,
            "{% use %} names a component, such as {% use Badge /%}",
        ));
    };
    let target = match *first {
        "parent" => Target::Parent,
        word => Target::Name(component_name(word, written)?),
    };
    let mut args: Vec<Arg> = Vec::with_capacity(words.len());
    for word in words {
        let arg = parse_arg(word, written)?;
        if args.iter().any(|given| given.name == arg.name) {
            return Err((
                Code::DuplicateName,
                format!("{written}: {} is given twice", arg.name),
            ));
        }
        args.push(arg);
    }
    Ok(UseTag {
        target,
        args,
        bodiless,
    })
}

/// The words after `section`: one lowercase name.
pub fn parse_section(rest: &[&str], written: &str) -> Result<String, Refusal> {
    let [name] = rest else {
        return Err(syntax(written, "write {% section name %}"));
    };
    if name.starts_with(|c: char| c.is_ascii_uppercase()) {
        return Err(syntax(written, "a section name is lowercase"));
    }
    given_name(name, written, "a section")
}
