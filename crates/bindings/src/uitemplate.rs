//! Component templates for `hinoki.ui`, checked against their html context.
//!
//! A template uses the admin's placeholder syntax: `{{ name }}` is escaped and
//! `{{{ name }}}` is a slot for html that Hinoki rendered from blocks. Its
//! literal text is read with the mail crate's strict html scanner, and every
//! placement that escaping cannot protect is refused when the template is
//! compiled: values in script, style, event handler, CSS or URL-list
//! attributes, in tag or attribute names and in unquoted values; literal
//! elements whose content a browser does not read as html (`<script>`,
//! `<textarea>`, ...), document-level and embedding elements, forms and the
//! attributes that submit one, SVG animation, `<!` declarations, inline
//! styles and event handlers. A value that starts a URL attribute is checked
//! when it is rendered; one that is not safe is replaced by `about:invalid`.

use hinoki_mail::{safe_address, HtmlEvent, HtmlScanner};
use pyo3::exceptions::{PyKeyError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyDict;

use crate::admintemplate::{segments_at, write_escaped, Segment};

/// The largest template source, in bytes.
pub const MAX_SOURCE_BYTES: usize = 64 * 1024;

/// What a URL value is replaced by when it is not safe.
const INVALID_URL: &str = "about:invalid";

/// Attributes whose value is a URL a browser may follow or load.
const URL_ATTRIBUTES: [&str; 19] = [
    "href",
    "src",
    "action",
    "formaction",
    "background",
    "poster",
    "cite",
    "data",
    "xlink:href",
    "codebase",
    "longdesc",
    "usemap",
    "manifest",
    "icon",
    "lowsrc",
    "dynsrc",
    "archive",
    "classid",
    "profile",
];

/// Literal text that fixes a URL's scheme before a value: a path, a query, a
/// fragment or one of the schemes an address may carry.
const SAFE_PREFIXES: [&str; 7] = ["/", "?", "#", "http://", "https://", "mailto:", "tel:"];

/// Attributes no value may go into: CSS, URL lists, inline documents and the
/// base of relative URLs.
const VALUE_REFUSED: [&str; 6] = [
    "style",
    "srcset",
    "imagesrcset",
    "srcdoc",
    "ping",
    "xml:base",
];

/// Attributes that tie a control to a form of the page or submit it.
const FORM_ATTRIBUTES: [&str; 6] = [
    "form",
    "formaction",
    "formmethod",
    "formenctype",
    "formtarget",
    "formnovalidate",
];

/// Elements a template may not hold, with why.
const REFUSED_ELEMENTS: [(&str, &str); 24] = [
    ("script", SCRIPT),
    ("style", STYLE),
    ("textarea", RAW_TEXT),
    ("title", RAW_TEXT),
    ("xmp", RAW_TEXT),
    ("iframe", RAW_TEXT),
    ("noembed", RAW_TEXT),
    ("noframes", RAW_TEXT),
    ("noscript", RAW_TEXT),
    ("plaintext", RAW_TEXT),
    ("link", DOCUMENT),
    ("meta", DOCUMENT),
    ("base", DOCUMENT),
    ("object", EMBEDDING),
    ("embed", EMBEDDING),
    ("applet", EMBEDDING),
    ("frame", EMBEDDING),
    ("frameset", EMBEDDING),
    ("form", FORM),
    ("animate", ANIMATION),
    ("set", ANIMATION),
    ("animatemotion", ANIMATION),
    ("animatetransform", ANIMATION),
    ("animatecolor", ANIMATION),
];

const SCRIPT: &str = "a <script> element is refused: the page's CSP blocks inline script; \
                      load a script file with the page's scripts=";
const STYLE: &str = "a <style> element is refused: the page's CSP blocks inline styles; \
                     use classes and a stylesheet";
const RAW_TEXT: &str = "an element whose content is not read as html is refused";
const DOCUMENT: &str = "a document-level element is refused in a component";
const EMBEDDING: &str = "an embedding element is refused in a component";
const FORM: &str = "a <form> is refused: ui components are read-only";
const REFERENCE_IN_SUFFIX: &str = "a character reference (&) right after a URL value is refused: \
                                   the browser decodes it and it could complete the scheme; \
                                   put a literal '/', '?' or '#' before it";
const ANIMATION: &str = "an SVG animation element is refused: it can change a link's address";

/// One compiled part of a template.
#[derive(Clone, Debug, PartialEq, Eq)]
enum Piece {
    Literal(String),
    /// An escaped value in text, a comment or a quoted attribute.
    Text(String),
    /// Html rendered by Hinoki from blocks.
    Slot(String),
    /// An escaped value in a URL attribute. With `checked`, the value starts
    /// the attribute and, followed by `suffix` (the literal rest of the
    /// attribute), must be a safe address.
    Url {
        name: String,
        checked: bool,
        suffix: String,
    },
}

impl Piece {
    fn kind(&self) -> Option<(&str, &'static str)> {
        match self {
            Self::Literal(_) => None,
            Self::Text(name) => Some((name, "text")),
            Self::Slot(name) => Some((name, "slot")),
            Self::Url { name, .. } => Some((name, "url")),
        }
    }
}

/// Why a template is refused, at a byte offset of its source.
#[derive(Clone, Debug, PartialEq, Eq)]
struct Refusal {
    reason: String,
    at: usize,
    name: String,
}

impl Refusal {
    fn new(reason: impl Into<String>, at: usize, name: &str) -> Self {
        Self {
            reason: reason.into(),
            at,
            name: name.to_owned(),
        }
    }
}

/// The 1-based line and column (in characters) of a byte offset.
fn line_column(source: &str, at: usize) -> (usize, usize) {
    let before = &source[..at.min(source.len())];
    let line = before.matches('\n').count() + 1;
    let start = before.rfind('\n').map_or(0, |found| found + 1);
    (line, before[start..].chars().count() + 1)
}

fn refused_element(tag: &str) -> Option<&'static str> {
    REFUSED_ELEMENTS
        .iter()
        .find(|(name, _)| *name == tag)
        .map(|(_, why)| *why)
}

/// Why a literal element or attribute is refused, if it is.
fn event_refusal(event: &HtmlEvent) -> Option<(String, String)> {
    match event {
        HtmlEvent::StartTag(tag) => refused_element(tag).map(|why| (why.to_owned(), tag.clone())),
        HtmlEvent::Attribute { name, .. } if name.starts_with("on") => Some((
            "an event handler attribute is refused: the page's CSP blocks inline script".to_owned(),
            name.clone(),
        )),
        HtmlEvent::Attribute { name, .. } if name == "style" => Some((
            "a style attribute is refused: the page's CSP blocks inline styles; use a class"
                .to_owned(),
            name.clone(),
        )),
        HtmlEvent::Attribute { name, .. } if name == "srcdoc" => Some((
            "a srcdoc attribute is refused: it holds a whole document".to_owned(),
            name.clone(),
        )),
        HtmlEvent::Attribute { name, .. } if FORM_ATTRIBUTES.contains(&name.as_str()) => Some((
            "a form attribute is refused: ui components are read-only".to_owned(),
            name.clone(),
        )),
        HtmlEvent::Attribute { .. } => None,
        HtmlEvent::Declaration => Some((
            "a <! declaration or CDATA section is refused; only <!-- comments --> are allowed"
                .to_owned(),
            String::new(),
        )),
    }
}

fn has_safe_prefix(literal: &str) -> bool {
    SAFE_PREFIXES.iter().any(|prefix| {
        literal
            .get(..prefix.len())
            .is_some_and(|start| start.eq_ignore_ascii_case(prefix))
    })
}

/// The URL value placed last, while the literal rest of its attribute is read.
struct Pending {
    piece: usize,
    value: u32,
}

/// What compiling has seen of the URL attribute value it stands in.
#[derive(Default)]
struct Compiler {
    scanner: HtmlScanner,
    pieces: Vec<Piece>,
    // The quoted value holding URL values so far, and whether its literal
    // start fixed the scheme.
    url_value: Option<(u32, bool)>,
    pending: Option<Pending>,
}

impl Compiler {
    fn new() -> Self {
        Self {
            scanner: HtmlScanner::strict(),
            ..Self::default()
        }
    }

    fn read_literal(&mut self, text: &str, at: usize) -> Result<(), Refusal> {
        for (offset, ch) in text.char_indices() {
            if text[offset..].starts_with("{{") {
                return Err(Refusal::new(
                    "{{ does not open a placeholder: write {{ name }} with a field name \
                     (letters, digits and _)",
                    at + offset,
                    "",
                ));
            }
            self.scanner.feed(ch.encode_utf8(&mut [0; 4]));
            if let Err(name) = self.follow_pending(ch) {
                return Err(Refusal::new(REFERENCE_IN_SUFFIX, at + offset, &name));
            }
            if let Some((reason, name)) = self.scanner.take_events().iter().find_map(event_refusal)
            {
                return Err(Refusal::new(reason, at + offset, &name));
            }
        }
        self.pieces.push(Piece::Literal(text.to_owned()));
        Ok(())
    }

    /// Keeps the literal text that follows a checked URL value in its
    /// attribute: it is checked with the value. A `&` before the suffix's
    /// first `/`, `?` or `#` is refused with the value's name: the browser
    /// decodes a character reference there, and `&#58;` or `&colon;` could end
    /// the scheme the check reads as having none.
    fn follow_pending(&mut self, ch: char) -> Result<(), String> {
        let Some(pending) = &self.pending else {
            return Ok(());
        };
        let same = self
            .scanner
            .quoted_value()
            .is_some_and(|(_, value, _)| value == pending.value);
        if !same {
            self.pending = None;
            return Ok(());
        }
        if let Some(Piece::Url { name, suffix, .. }) = self.pieces.get_mut(pending.piece) {
            if ch == '&' && !suffix.contains(['/', '?', '#']) {
                return Err(name.clone());
            }
            suffix.push(ch);
        }
        Ok(())
    }

    fn place_slot(&mut self, name: &str, at: usize) -> Result<(), Refusal> {
        if !self.scanner.in_text() {
            return Err(Refusal::new(
                "a slot {{{ }}} must stand in text, between tags",
                at,
                name,
            ));
        }
        self.pieces.push(Piece::Slot(name.to_owned()));
        Ok(())
    }

    fn place_value(&mut self, name: &str, at: usize) -> Result<(), Refusal> {
        if self.scanner.slot().is_none() {
            return Err(Refusal::new(unsafe_reason(&self.scanner), at, name));
        }
        let Some((attribute, value, literal)) = self
            .scanner
            .quoted_value()
            .map(|(attribute, value, literal)| (attribute.to_owned(), value, literal.to_owned()))
        else {
            self.pieces.push(Piece::Text(name.to_owned()));
            return Ok(());
        };
        let attribute = attribute.as_str();
        if VALUE_REFUSED.contains(&attribute) {
            let reason = format!("a value in a {attribute} attribute is refused");
            return Err(Refusal::new(reason, at, name));
        }
        if !URL_ATTRIBUTES.contains(&attribute) {
            self.pieces.push(Piece::Text(name.to_owned()));
            return Ok(());
        }
        let checked = self.url_start(value, &literal, at, name)?;
        if checked {
            self.pending = Some(Pending {
                piece: self.pieces.len(),
                value,
            });
        }
        self.pieces.push(Piece::Url {
            name: name.to_owned(),
            checked,
            suffix: String::new(),
        });
        Ok(())
    }

    /// Whether a URL value must be checked when it is rendered: it starts the
    /// attribute. A value after a literal start that fixes the scheme is only
    /// escaped; any other placement could build a scheme from pieces.
    fn url_start(
        &mut self,
        value: u32,
        literal: &str,
        at: usize,
        name: &str,
    ) -> Result<bool, Refusal> {
        if let Some((seen, fixed)) = self.url_value {
            if seen == value {
                return if fixed {
                    Ok(false)
                } else {
                    Err(Refusal::new(
                        "a URL attribute holds more than one value only after a fixed \
                         start: '/', '?', '#', 'http://', 'https://', 'mailto:' or 'tel:'",
                        at,
                        name,
                    ))
                };
            }
        }
        if literal.is_empty() {
            self.url_value = Some((value, false));
            return Ok(true);
        }
        if has_safe_prefix(literal) {
            self.url_value = Some((value, true));
            return Ok(false);
        }
        Err(Refusal::new(
            "a value in a URL attribute must start it or follow a fixed '/', '?', '#', \
             'http://', 'https://', 'mailto:' or 'tel:'",
            at,
            name,
        ))
    }

    fn finish(self, end: usize) -> Result<Vec<Piece>, Refusal> {
        if !self.scanner.in_text() {
            return Err(Refusal::new(
                "the template ends inside a tag, a comment or a declaration",
                end,
                "",
            ));
        }
        Ok(self.pieces)
    }
}

fn unsafe_reason(scanner: &HtmlScanner) -> String {
    match scanner.quoted_value() {
        Some((attribute, _, _)) => {
            format!("a value in the event handler attribute {attribute} is refused")
        }
        None => "value placed where escaping is not enough: in a tag or attribute name, \
                 an unquoted attribute value or a bogus comment; quote the attribute"
            .to_owned(),
    }
}

/// Compiles a component template, or says why and where it is refused.
fn compile(source: &str) -> Result<Vec<Piece>, Refusal> {
    if source.len() > MAX_SOURCE_BYTES {
        return Err(Refusal::new(
            format!("a template is at most {MAX_SOURCE_BYTES} bytes"),
            0,
            "",
        ));
    }
    let mut compiler = Compiler::new();
    for (segment, at) in segments_at(source) {
        match segment {
            Segment::Literal(text) => compiler.read_literal(&text, at)?,
            Segment::Escaped(name) => compiler.place_value(&name, at)?,
            Segment::Raw(name) => compiler.place_slot(&name, at)?,
        }
    }
    compiler.finish(source.len())
}

fn text_of<'py>(values: &Bound<'py, PyDict>, name: &str) -> PyResult<Bound<'py, PyAny>> {
    values
        .get_item(name)?
        .ok_or_else(|| PyKeyError::new_err(name.to_owned()))
}

fn push_url(out: &mut String, value: &str, checked: bool, suffix: &str) -> bool {
    let safe = !checked || safe_address(&format!("{value}{suffix}"));
    write_escaped(out, if safe { value } else { INVALID_URL });
    safe
}

#[pyclass(name = "UiTemplate", module = "hinoki.core", frozen)]
pub struct UiTemplate {
    pieces: Vec<Piece>,
    size: usize,
}

#[pymethods]
impl UiTemplate {
    /// Compiles `source`; a refused template raises `ValueError(reason, line,
    /// column, name)`.
    #[new]
    fn new(source: &str) -> PyResult<Self> {
        match compile(source) {
            Ok(pieces) => Ok(Self {
                pieces,
                size: source.len(),
            }),
            Err(refusal) => {
                let (line, column) = line_column(source, refusal.at);
                Err(PyValueError::new_err((
                    refusal.reason,
                    line,
                    column,
                    refusal.name,
                )))
            }
        }
    }

    /// Each placeholder in order: `(name, kind)`, kind `"text"`, `"url"` or
    /// `"slot"`.
    fn placeholders(&self) -> Vec<(String, &'static str)> {
        self.pieces
            .iter()
            .filter_map(Piece::kind)
            .map(|(name, kind)| (name.to_owned(), kind))
            .collect()
    }

    /// Renders with `values` (text for values, `raw_type` for slots); returns
    /// the html and the names of the URL values replaced by `about:invalid`.
    fn render(
        &self,
        values: &Bound<'_, PyDict>,
        raw_type: &Bound<'_, PyAny>,
    ) -> PyResult<(String, Vec<String>)> {
        let mut out = String::with_capacity(self.size + 64);
        let mut replaced = Vec::new();
        for piece in &self.pieces {
            match piece {
                Piece::Literal(text) => out.push_str(text),
                Piece::Text(name) => {
                    write_escaped(&mut out, &text_of(values, name)?.extract::<String>()?);
                }
                Piece::Slot(name) => {
                    let value = text_of(values, name)?;
                    if !value.is_instance(raw_type)? {
                        return Err(PyTypeError::new_err(name.clone()));
                    }
                    out.push_str(&value.extract::<String>()?);
                }
                Piece::Url {
                    name,
                    checked,
                    suffix,
                } => {
                    let value: String = text_of(values, name)?.extract()?;
                    if !push_url(&mut out, &value, *checked, suffix) {
                        replaced.push(name.clone());
                    }
                }
            }
        }
        Ok((out, replaced))
    }
}

#[cfg(test)]
#[path = "uitemplate_tests.rs"]
mod tests;
