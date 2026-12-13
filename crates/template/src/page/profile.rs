//! The page profiles (design §9.2): what elements and attributes the
//! templates of components, of an app's override directory and of a theme
//! may hold, and the elements a document or form component must keep (§7).

use crate::error::Pos;
use crate::page::address::{self, Literal};
use crate::page::error::{Code, Issue, Issues};
use crate::page::lexer::{Tag, Token};
use crate::page::usetag::{Arg, ArgValue, Target};
use crate::scanner::{HtmlEvent, HtmlScanner, Mark};

/// Who wrote a template, which decides what it may hold.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    /// A component of the application (`ui.Component`, a template-only
    /// component of the app's templates directory).
    Component,
    /// The app's override directory (`Admin(templates=…)`).
    Override,
    /// A theme directory or an installed theme package.
    Theme,
}

/// Whether a component holds a form, and how it sends it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FormUse {
    None,
    /// `<form method="post">` with the csrf input.
    Post,
    /// `<form method="get">`, with no csrf input.
    Get,
}

/// The elements a component must keep, unconditionally. An unconditional
/// `{% use parent %}` at the top of the template keeps those of the version
/// below, unless its tag replaces a value they are made of.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Required {
    /// `<html lang=…>`.
    pub lang: bool,
    /// The skip link `<a href="#main">`.
    pub skip_link: bool,
    /// Exactly one element with `id="main"`.
    pub main: bool,
    /// `{{ scripts }}`, which carries admin.js.
    pub scripts: bool,
    /// `<link rel="stylesheet" href="{{ … }}">`.
    pub stylesheet: bool,
}

/// What one template may hold and must keep.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Profile {
    pub kind: Kind,
    /// A document component: it may hold `<html>`, `<head>`, `<body>`,
    /// `<title>`, `<meta>`, `<link>` and `<!doctype html>`.
    pub document: bool,
    pub form: FormUse,
    /// The old `<script src="{{ script }}"></script>` line of `AdminPage` is
    /// kept in an override.
    pub legacy_script: bool,
    pub required: Required,
}

impl Profile {
    /// The profile of an application component.
    pub fn component() -> Self {
        Self {
            kind: Kind::Component,
            document: false,
            form: FormUse::None,
            legacy_script: false,
            required: Required::default(),
        }
    }

    /// The profile of the file of component `name` in an override directory
    /// or a theme: the document components (§7) may hold the document
    /// elements and keep the skip link, `id="main"` (which `AdminPage` gets
    /// from `AdminShell`), `lang`, `{{ scripts }}` and the stylesheet; the
    /// components that hold a form today keep it, posting the csrf value
    /// unless it is a search form. `AdminSignOut` is the sign-out form of the
    /// user card.
    pub fn of(kind: Kind, name: &str) -> Self {
        let all = Required {
            lang: true,
            skip_link: true,
            main: true,
            scripts: true,
            stylesheet: true,
        };
        let mut profile = Self {
            kind,
            ..Self::component()
        };
        match name {
            "Document" => {
                profile.document = true;
                profile.required = Required { main: false, ..all };
            }
            "UiDocument" => {
                profile.document = true;
                profile.required = all;
            }
            "AdminPage" => {
                profile.document = true;
                profile.legacy_script = kind == Kind::Override;
                profile.required = Required { main: false, ..all };
            }
            "AdminAuth" => {
                profile.document = true;
                profile.form = FormUse::Post;
                profile.required = all;
            }
            "AdminShell" => profile.required.main = true,
            "AdminForm" | "AdminConfirm" | "AdminTable" | "AdminSignOut" => {
                profile.form = FormUse::Post
            }
            "AdminSearch" | "AdminTopbar" => profile.form = FormUse::Get,
            _ => {}
        }
        profile
    }

    /// The largest source this profile reads, in bytes: 64 KiB for a
    /// component template, 256 KiB for a theme's (design §9.4).
    pub fn max_bytes(&self) -> usize {
        match self.kind {
            Kind::Theme => 256 * 1024,
            Kind::Component | Kind::Override => 64 * 1024,
        }
    }

    /// Whether the document elements may sit in this template.
    fn documents(&self) -> bool {
        self.kind != Kind::Component && self.document
    }
}

/// Elements refused in every profile, with why.
const REFUSED: [(&str, &str); 19] = [
    ("style", STYLE),
    ("textarea", RAW_TEXT),
    ("xmp", RAW_TEXT),
    ("iframe", RAW_TEXT),
    ("noembed", RAW_TEXT),
    ("noframes", RAW_TEXT),
    ("noscript", RAW_TEXT),
    ("plaintext", RAW_TEXT),
    ("base", BASE),
    ("object", EMBEDDING),
    ("embed", EMBEDDING),
    ("applet", EMBEDDING),
    ("frame", EMBEDDING),
    ("frameset", EMBEDDING),
    ("animate", ANIMATION),
    ("set", ANIMATION),
    ("animatemotion", ANIMATION),
    ("animatetransform", ANIMATION),
    ("animatecolor", ANIMATION),
];

/// Attributes that tie a control to a form or change how it is sent.
const FORM_ATTRIBUTES: [&str; 6] = [
    "form",
    "formaction",
    "formmethod",
    "formenctype",
    "formtarget",
    "formnovalidate",
];

const STYLE: &str = "a <style> element is refused: the page's CSP blocks inline styles; use \
                     classes and a stylesheet";
const RAW_TEXT: &str = "an element whose content is not read as html is refused";
const BASE: &str = "a <base> element is refused: it changes where every address points";
const EMBEDDING: &str = "an embedding element is refused";
const ANIMATION: &str = "an SVG animation element is refused: it can change a link's address";
const CSRF_PLACED: &str = "{{ csrf }} is refused here: a theme or an override places the csrf \
                           value only in <input type=\"hidden\" name=\"csrf\" value=\"{{ csrf \
                           }}\"> inside its form, or passes it on to a component as csrf=csrf";
const CSRF: &str = "a form component must post the csrf value; add <input type=\"hidden\" \
                    name=\"csrf\" value=\"{{ csrf }}\"> inside the <form>";

/// A value of an attribute: its literal text, the values placed in it and
/// whether a block tag sits in it.
#[derive(Debug, Default)]
struct Value {
    text: String,
    outputs: Vec<String>,
    dynamic: bool,
    /// Where the first `{{ csrf }}` placed in it sits.
    csrf: Option<Pos>,
}

impl Value {
    fn literal(&self) -> Option<&str> {
        (self.outputs.is_empty() && !self.dynamic).then_some(self.text.as_str())
    }

    /// Exactly one value and nothing else, such as `"{{ csrf }}"`.
    fn single(&self) -> Option<&str> {
        let alone = self.text.is_empty() && !self.dynamic && self.outputs.len() == 1;
        alone.then(|| self.outputs[0].as_str())
    }

    fn filled(&self) -> bool {
        self.literal().is_none_or(|text| !text.trim().is_empty())
    }

    fn address(&self) -> Literal<'_> {
        Literal {
            text: &self.text,
            values: !self.outputs.is_empty(),
            blocks: self.dynamic,
        }
    }
}

#[derive(Debug)]
struct Attr {
    name: String,
    at: Pos,
    value: Option<Value>,
    /// Written inside a block opened in the tag.
    conditional: bool,
}

#[derive(Debug)]
struct Element {
    name: String,
    at: Pos,
    /// The innermost block around the element, and the line it opens on.
    within: Option<(&'static str, u32)>,
    depth: usize,
    attrs: Vec<Attr>,
}

impl Element {
    fn attr(&self, name: &str) -> Option<&Attr> {
        self.attrs.iter().find(|attr| attr.name == name)
    }

    fn literal(&self, name: &str) -> Option<&str> {
        self.attr(name)
            .and_then(|attr| attr.value.as_ref())
            .and_then(Value::literal)
    }

    /// The element and its attribute `name` are written outside any block.
    fn fixed(&self, name: &str) -> bool {
        self.within.is_none() && self.attr(name).is_some_and(|attr| !attr.conditional)
    }
}

/// An open `<form>`: whether it posts, whether its csrf input was read, and
/// whether its content is checked (not when the form itself is refused).
struct Form {
    at: Pos,
    post: bool,
    csrf: bool,
    checked: bool,
}

/// What the required elements need, as read.
#[derive(Default)]
struct Seen {
    lang: bool,
    skip_link: bool,
    main: bool,
    mains: u32,
    scripts: bool,
    scripts_within: Option<(Pos, &'static str, u32)>,
    stylesheet: bool,
    forms: u32,
    delegated: bool,
    /// An unconditional `{% use Document %}` at the root, passing on the
    /// values the shared document is made of: it supplies the language, the
    /// skip link, `{{ scripts }}` and the stylesheet.
    wrapped: bool,
}

struct Walk<'a> {
    profile: &'a Profile,
    issues: &'a mut Issues,
    scanner: HtmlScanner,
    frames: Vec<(&'static str, u32)>,
    lt: Pos,
    element: Option<Element>,
    pending: Value,
    form: Option<Form>,
    script: Option<(Pos, bool)>,
    seen: Seen,
    /// Inside the body of a root `use parent` that keeps the required
    /// elements below.
    parent_body: bool,
    /// Inside the body of the root `use Document` that supplies the
    /// document: what sits there is as unconditional as the use itself.
    document_body: bool,
}

fn next(pos: Pos, ch: char) -> Pos {
    match ch {
        '\n' => Pos {
            line: pos.line.saturating_add(1),
            column: 1,
        },
        _ => Pos {
            line: pos.line,
            column: pos.column.saturating_add(1),
        },
    }
}

/// A path that reads the csrf value.
fn is_csrf(segments: &[String]) -> bool {
    segments.first().is_some_and(|first| first == "csrf")
}

fn opener(tag: &Tag) -> Option<&'static str> {
    match tag {
        Tag::If(_) => Some("{% if %}"),
        Tag::For { .. } => Some("{% for %}"),
        Tag::Use(tag) if !tag.bodiless => Some("{% use %}"),
        Tag::Section(_) => Some("{% section %}"),
        _ => None,
    }
}

impl Walk<'_> {
    fn issue(&mut self, code: Code, at: Option<Pos>, message: impl Into<String>) {
        self.issues.push(Issue::new(code, at, message));
    }

    fn token(&mut self, token: &Token) {
        match token {
            Token::Text { text, at } => self.text(text, *at),
            Token::Output { path, at } => self.output(&path.segments, *at),
            Token::Tag { tag, at } => self.tag(tag, *at),
        }
    }

    fn text(&mut self, text: &str, mut pos: Pos) {
        for ch in text.chars() {
            if ch == '<' && self.scanner.in_text() {
                self.lt = pos;
            }
            self.scanner.read_char(ch);
            self.scanner.take_events();
            for mark in self.scanner.take_marks() {
                self.mark(mark, pos);
            }
            pos = next(pos, ch);
        }
    }

    fn output(&mut self, segments: &[String], at: Pos) {
        let csrf = self.guards_csrf() && is_csrf(segments);
        if self.scanner.quoted_value().is_some() {
            self.pending.outputs.push(segments.join("."));
            if csrf {
                self.pending.csrf.get_or_insert(at);
            }
            return;
        }
        if csrf {
            return self.issue(Code::ValueRefused, Some(at), CSRF_PLACED);
        }
        if segments != ["scripts"] {
            return;
        }
        match self.frames.last() {
            None => self.seen.scripts = true,
            Some(&(opener, line)) => {
                self.seen.scripts_within.get_or_insert((at, opener, line));
            }
        }
    }

    fn tag(&mut self, tag: &Tag, at: Pos) {
        if self.scanner.quoted_value().is_some() {
            self.pending.dynamic = true;
        }
        match tag {
            Tag::Use(used)
                if self.profile.document
                    && used.target == Target::Name(String::from("Document"))
                    && self.frames.is_empty() =>
            {
                let kept = self.keeps_document_values(&used.args);
                self.seen.wrapped |= kept;
                self.document_body = kept && !used.bodiless;
            }
            Tag::Use(used) if used.target == Target::Parent && self.frames.is_empty() => {
                let kept = used.args.iter().all(|arg| self.passes_on(arg));
                self.seen.delegated |= kept;
                self.parent_body = kept && !used.bodiless;
            }
            // A section of that use parent body replaces what it forwards.
            Tag::Section(name)
                if self.parent_body && self.frames.len() == 1 && self.protected(name) =>
            {
                self.seen.delegated = false;
            }
            _ => {}
        }
        if let Tag::Use(used) = tag {
            self.csrf_passed_on(&used.args, at);
        }
        if let Some(opener) = opener(tag) {
            self.frames.push((opener, at.line));
        }
        if matches!(
            tag,
            Tag::EndIf | Tag::EndFor | Tag::EndUse | Tag::EndSection
        ) {
            self.frames.pop();
        }
        self.parent_body &= !self.frames.is_empty();
        self.document_body &= !self.frames.is_empty();
    }

    /// Whether the csrf value is kept to its hidden input: in a theme or an
    /// override, which hold the forms that post it.
    fn guards_csrf(&self) -> bool {
        self.profile.kind != Kind::Component
    }

    /// Refuses the csrf value given to a component under another name, where
    /// it could place it anywhere.
    fn csrf_passed_on(&mut self, args: &[Arg], at: Pos) {
        let renamed = args.iter().any(|arg| {
            arg.name != "csrf"
                && matches!(&arg.value, ArgValue::Path(path) if is_csrf(&path.segments))
        });
        if self.guards_csrf() && renamed {
            self.issue(Code::ValueRefused, Some(at), CSRF_PLACED);
        }
    }

    /// The values a required element is made of: replacing one on
    /// `use parent` would drop it (admin.js, the stylesheet, the language,
    /// the csrf token).
    fn protected(&self, name: &str) -> bool {
        let document = self.profile.document && matches!(name, "scripts" | "stylesheet" | "lang");
        let legacy = self.profile.legacy_script && name == "script";
        let csrf = self.profile.form == FormUse::Post && name == "csrf";
        document || legacy || csrf
    }

    /// Whether a value written on `use parent` leaves the required elements
    /// below as they are: it is no protected name, or it passes the value on
    /// under its own name (`csrf=csrf`).
    fn passes_on(&self, arg: &Arg) -> bool {
        let same =
            matches!(&arg.value, ArgValue::Path(path) if path.segments == [arg.name.as_str()]);
        same || !self.protected(&arg.name)
    }

    /// Whether the arguments of `{% use Document %}` give the shared
    /// document the language, the stylesheet and `{{ scripts }}` it is made
    /// of: each is passed on under its own name, and the language may be a
    /// non-empty literal.
    fn keeps_document_values(&self, args: &[Arg]) -> bool {
        ["lang", "stylesheet", "scripts"].iter().all(|name| {
            args.iter().filter(|arg| arg.name == *name).all(|arg| {
                let literal = *name == "lang"
                    && matches!(&arg.value, ArgValue::Text(text) if !text.trim().is_empty());
                literal || self.passes_on(arg)
            }) && args.iter().any(|arg| arg.name == *name)
        })
    }

    fn mark(&mut self, mark: Mark, at: Pos) {
        match mark {
            Mark::Event(HtmlEvent::StartTag(name)) => {
                self.element = Some(Element {
                    name,
                    at: self.lt,
                    within: self
                        .frames
                        .iter()
                        .skip(usize::from(self.document_body))
                        .last()
                        .copied(),
                    depth: self.frames.len(),
                    attrs: Vec::new(),
                });
            }
            Mark::Event(HtmlEvent::Attribute { name, .. }) => self.attribute(name, at),
            Mark::Event(HtmlEvent::Declaration) => {}
            Mark::Value(text) => self.value(text),
            Mark::TagEnd => {
                if let Some(element) = self.element.take() {
                    self.element_done(&element);
                }
            }
            Mark::EndTag { name, raw } => self.end_tag(&name, raw),
            Mark::Declaration(text) => self.declaration(&text),
        }
    }

    fn attribute(&mut self, name: String, at: Pos) {
        let depth = self.frames.len();
        let Some(element) = self.element.as_mut() else {
            return;
        };
        let width = u32::try_from(name.chars().count()).unwrap_or(0);
        element.attrs.push(Attr {
            at: Pos {
                line: at.line,
                column: at.column.saturating_sub(width).max(1),
            },
            name,
            value: None,
            conditional: depth > element.depth,
        });
    }

    fn value(&mut self, text: String) {
        let mut value = std::mem::take(&mut self.pending);
        value.text = text;
        if let Some(attr) = self.element.as_mut().and_then(|e| e.attrs.last_mut()) {
            attr.value = Some(value);
        }
    }

    fn element_done(&mut self, element: &Element) {
        self.attributes(element);
        self.addresses(element);
        self.csrf_attributes(element);
        match element.name.as_str() {
            "script" => self.script(element),
            "form" => self.form(element),
            "input" => self.input(element),
            "meta" => self.meta(element),
            "link" => self.link(element),
            "html" => self.html(element),
            "a" => {
                let skip = element.literal("href") == Some("#main") && element.fixed("href");
                self.seen.skip_link |= skip;
            }
            name => self.plain(name, element.at),
        }
        self.main(element);
    }

    fn attributes(&mut self, element: &Element) {
        for attr in &element.attrs {
            let name = attr.name.as_str();
            let why = if name.starts_with("on") {
                format!(
                    "an event handler attribute is refused: the page's CSP blocks inline \
                     script ({name})"
                )
            } else if name == "style" {
                "a style attribute is refused: the page's CSP blocks inline styles; use a class"
                    .to_owned()
            } else if name == "srcdoc" {
                "a srcdoc attribute is refused: it holds a whole document".to_owned()
            } else if FORM_ATTRIBUTES.contains(&name) {
                format!("a {name} attribute is refused: it changes where or how a form is sent")
            } else {
                continue;
            };
            self.issue(Code::RefusedAttribute, Some(attr.at), why);
        }
    }

    /// The literal text of the element's addresses (`address::problem`).
    fn addresses(&mut self, element: &Element) {
        // `link` has its own rule: its address is one value.
        if element.name == "link" {
            return;
        }
        let loads = self.profile.kind != Kind::Component;
        for attr in &element.attrs {
            let Some(value) = attr.value.as_ref() else {
                continue;
            };
            let Some(follow) = address::follow(&element.name, &attr.name) else {
                continue;
            };
            if let Some(message) = address::problem(follow, &value.address(), loads) {
                self.issue(Code::UnsafeUrl, Some(attr.at), message);
            }
        }
    }

    /// Refuses `{{ csrf }}` in any attribute but the value of the csrf input.
    fn csrf_attributes(&mut self, element: &Element) {
        let input = element.name == "input" && element.literal("name") == Some("csrf");
        for attr in &element.attrs {
            let Some(value) = attr.value.as_ref() else {
                continue;
            };
            let Some(at) = value.csrf else {
                continue;
            };
            let kept = input && attr.name == "value" && value.single() == Some("csrf");
            if !kept {
                self.issue(Code::ValueRefused, Some(at), CSRF_PLACED);
            }
        }
    }

    /// Elements without a rule of their own: refused everywhere, or only
    /// outside document components.
    fn plain(&mut self, name: &str, at: Pos) {
        if let Some((_, why)) = REFUSED.iter().find(|(refused, _)| *refused == name) {
            return self.issue(Code::RefusedElement, Some(at), *why);
        }
        if matches!(name, "head" | "body" | "title") {
            self.document_only(name, at);
        }
    }

    /// Refuses a document element outside a document component; false then.
    fn document_only(&mut self, name: &str, at: Pos) -> bool {
        if self.profile.documents() {
            return true;
        }
        let message = match self.profile.kind {
            Kind::Component => format!("a <{name}> element is refused in a component"),
            _ => format!(
                "a <{name}> element is refused here: only the document components (Document, \
                 AdminPage, AdminAuth, UiDocument) hold it"
            ),
        };
        self.issue(Code::RefusedElement, Some(at), message);
        false
    }

    fn html(&mut self, element: &Element) {
        if !self.document_only("html", element.at) {
            return;
        }
        let lang = element
            .attr("lang")
            .and_then(|attr| attr.value.as_ref())
            .is_some_and(Value::filled);
        self.seen.lang |= lang && element.fixed("lang");
    }

    fn main(&mut self, element: &Element) {
        if element.literal("id") != Some("main") {
            return;
        }
        self.seen.mains += 1;
        if self.seen.mains > 1 && self.profile.kind != Kind::Component {
            let message = "a second element with id=\"main\": a page has exactly one";
            return self.issue(Code::RequiredElement, Some(element.at), message);
        }
        self.seen.main |= element.fixed("id");
    }
}
/// Checks the elements and attributes of a template's tokens against its
/// profile, and the elements the profile requires. The tokens are read in
/// source order as one run of html: the html check (`check`) has made every
/// branch and loop body end where it started, so each reads from the same
/// place as it would alone.
pub fn check(tokens: &[Token], profile: &Profile, issues: &mut Issues) {
    let mut walk = Walk {
        profile,
        issues,
        scanner: HtmlScanner::page(),
        frames: Vec::new(),
        lt: Pos { line: 1, column: 1 },
        element: None,
        pending: Value::default(),
        form: None,
        script: None,
        seen: Seen::default(),
        parent_body: false,
        document_body: false,
    };
    for token in tokens {
        walk.token(token);
    }
    walk.finish();
}

impl Walk<'_> {
    fn script(&mut self, element: &Element) {
        let legacy = self.profile.legacy_script
            && self.profile.kind == Kind::Override
            && element.attrs.len() == 1
            && element
                .attr("src")
                .and_then(|attr| attr.value.as_ref())
                .and_then(Value::single)
                == Some("script");
        if legacy {
            self.script = Some((element.at, element.fixed("src")));
            return;
        }
        self.refuse_script(element.at);
    }

    fn refuse_script(&mut self, at: Pos) {
        let message = match self.profile.kind {
            Kind::Component => {
                "a <script> element is refused: the page's CSP blocks inline script; load a \
                 script file with the page's scripts="
            }
            Kind::Override => {
                "a <script> element is refused in an override: the page's CSP blocks inline \
                 script; the only script an override keeps is <script src=\"{{ script }}\">\
                 </script> in AdminPage"
            }
            Kind::Theme => {
                "a <script> element is refused in a theme: a theme cannot run code; scripts \
                 come from {{ scripts }}"
            }
        };
        self.issue(Code::RefusedElement, Some(at), message);
    }

    fn end_tag(&mut self, name: &str, raw: usize) {
        match name {
            "form" => self.close_form(),
            "script" => {
                let Some((at, fixed)) = self.script.take() else {
                    return;
                };
                match raw {
                    0 => self.seen.scripts |= fixed,
                    _ => self.refuse_script(at),
                }
            }
            _ => {}
        }
    }

    fn form(&mut self, element: &Element) {
        self.close_form();
        let checked = self.form_allowed(element.at);
        if checked {
            self.seen.forms += 1;
            self.form_attributes(element);
        }
        self.form = Some(Form {
            at: element.at,
            post: element
                .literal("method")
                .is_some_and(|m| m.eq_ignore_ascii_case("post")),
            csrf: false,
            checked,
        });
    }

    fn form_allowed(&mut self, at: Pos) -> bool {
        let message = match (self.profile.kind, self.profile.form) {
            (Kind::Component, _) => "a <form> is refused: ui components are read-only",
            (_, FormUse::None) => {
                "a <form> is refused here: only the components with a form hold one \
                 (AdminAuth, AdminConfirm, AdminForm, AdminTable, AdminSearch, AdminTopbar)"
            }
            _ => return true,
        };
        self.issue(Code::RefusedElement, Some(at), message);
        false
    }

    fn form_attributes(&mut self, element: &Element) {
        let method = match self.profile.form {
            FormUse::Get => "get",
            _ => "post",
        };
        let written = element.literal("method");
        if !written.is_some_and(|m| m.eq_ignore_ascii_case(method)) || !element.fixed("method") {
            let at = element.attr("method").map_or(element.at, |attr| attr.at);
            let message = format!(
                "the method of this <form> is the literal method=\"{method}\", outside any block"
            );
            self.issue(Code::RefusedAttribute, Some(at), message);
        }
        let Some(action) = element.attr("action") else {
            return;
        };
        if action.value.as_ref().and_then(Value::single).is_none() {
            let message =
                "the action of a <form> comes from one value, such as action=\"{{ action }}\"";
            self.issue(Code::RefusedAttribute, Some(action.at), message);
        }
    }

    fn close_form(&mut self) {
        let Some(form) = self.form.take() else {
            return;
        };
        let wanted = form.checked && form.post && self.profile.form == FormUse::Post;
        if wanted && !form.csrf {
            self.issue(Code::RequiredElement, Some(form.at), CSRF);
        }
    }

    fn input(&mut self, element: &Element) {
        if element.literal("name") != Some("csrf") {
            return;
        }
        let shaped = element.literal("type") == Some("hidden")
            && element
                .attr("value")
                .and_then(|attr| attr.value.as_ref())
                .and_then(Value::single)
                == Some("csrf");
        let (code, message) = match self.form.as_mut() {
            Some(form) if !form.checked => return,
            _ if !shaped => (
                Code::RefusedAttribute,
                "the csrf input is <input type=\"hidden\" name=\"csrf\" value=\"{{ csrf }}\">"
                    .to_owned(),
            ),
            None => (
                Code::RequiredElement,
                "the csrf input sits outside any <form>; put it inside the <form \
                 method=\"post\">"
                    .to_owned(),
            ),
            Some(form) if !form.post => (
                Code::RefusedElement,
                "a GET form carries no csrf value: it would put the token in the address"
                    .to_owned(),
            ),
            Some(form) => match element.within {
                None => {
                    form.csrf = true;
                    return;
                }
                Some((opener, line)) => (
                    Code::RequiredElement,
                    format!(
                        "the csrf input is inside {opener} (line {line}); it must be \
                         unconditional inside <form method=\"post\">"
                    ),
                ),
            },
        };
        if let Some(form) = self.form.as_mut().filter(|_| !shaped) {
            // Already refused: not reported again as missing.
            form.csrf = true;
        }
        self.issue(code, Some(element.at), message);
    }

    fn meta(&mut self, element: &Element) {
        if !self.document_only("meta", element.at) {
            return;
        }
        let mut refused = false;
        for attr in &element.attrs {
            let literal = attr.value.as_ref().and_then(Value::literal).is_some();
            let message = match attr.name.as_str() {
                "http-equiv" => {
                    "<meta http-equiv> is refused: it can refresh or redirect the page; use \
                     <meta charset> or <meta name=\"…\" content=\"…\"> with literal values"
                }
                "charset" | "name" | "content" if literal => continue,
                "charset" | "name" | "content" => {
                    "a <meta> value is literal: a value from the page could refresh, redirect or \
                     mislead"
                }
                _ => "a <meta> holds only charset, or name and content",
            };
            refused = true;
            self.issue(Code::RefusedAttribute, Some(attr.at), message);
        }
        let names: Vec<&str> = element.attrs.iter().map(|a| a.name.as_str()).collect();
        let shaped = matches!(
            names.as_slice(),
            ["charset"] | ["name", "content"] | ["content", "name"]
        );
        if !refused && !shaped {
            let message = "a <meta> holds only charset, or name and content";
            self.issue(Code::RefusedElement, Some(element.at), message);
        }
    }

    fn link(&mut self, element: &Element) {
        if !self.document_only("link", element.at) {
            return;
        }
        let stylesheet = element
            .literal("rel")
            .is_some_and(|rel| rel.eq_ignore_ascii_case("stylesheet"));
        let href = element
            .attr("href")
            .and_then(|attr| attr.value.as_ref())
            .and_then(Value::single)
            .is_some();
        if element.attrs.len() == 2 && stylesheet && href {
            self.seen.stylesheet |= element.fixed("href") && element.fixed("rel");
            return;
        }
        let message = "a <link> is only <link rel=\"stylesheet\" href=\"{{ stylesheet }}\">, its \
                       address from one value";
        self.issue(Code::RefusedElement, Some(element.at), message);
    }

    fn declaration(&mut self, text: &str) {
        let at = Some(self.lt);
        if self.profile.kind == Kind::Component {
            let message =
                "a <! declaration or CDATA section is refused; only <!-- comments --> are allowed";
            return self.issue(Code::RefusedElement, at, message);
        }
        if !self.document_only("!doctype", self.lt) {
            return;
        }
        let words: Vec<String> = text
            .split_whitespace()
            .map(str::to_ascii_lowercase)
            .collect();
        if words != ["doctype", "html"] {
            let message = "only <!doctype html> is allowed: another declaration or a CDATA \
                           section reads differently in a browser";
            self.issue(Code::RefusedElement, at, message);
        }
    }

    fn finish(&mut self) {
        self.close_form();
        if self.profile.kind == Kind::Component || self.seen.delegated {
            return;
        }
        if self.profile.form == FormUse::Post && self.seen.forms == 0 {
            self.issue(Code::RequiredElement, None, CSRF);
        }
        self.required();
    }

    /// The required elements of the profile, missing or not unconditional.
    fn required(&mut self) {
        let mut required = self.profile.required;
        if self.seen.wrapped {
            required = Required {
                main: required.main,
                ..Required::default()
            };
        }
        let seen = &self.seen;
        let missing = [
            (
                required.lang && !seen.lang,
                "<html lang> is missing; a document component gives the page's language, such \
                 as <html lang=\"{{ lang }}\">",
            ),
            (
                required.skip_link && !seen.skip_link,
                "the skip link <a href=\"#main\"> is missing; keyboard users need it (a \
                 document component must keep it)",
            ),
            (
                required.main && !seen.main,
                "an element with id=\"main\" is missing; the skip link leads to it (a document \
                 component must keep exactly one)",
            ),
        ];
        let scripts = required.scripts && !seen.scripts;
        let within = seen.scripts_within;
        let stylesheet = required.stylesheet && !seen.stylesheet;
        for (_, message) in missing.into_iter().filter(|(missing, _)| *missing) {
            self.issue(Code::RequiredElement, None, message);
        }
        match within {
            _ if !scripts => {}
            Some((at, opener, line)) => {
                let message = format!(
                    "{{{{ scripts }}}} is inside {opener} (line {line}); it carries admin.js \
                     and must be unconditional"
                );
                self.issue(Code::RequiredElement, Some(at), message);
            }
            None => self.issue(
                Code::RequiredElement,
                None,
                "{{ scripts }} is missing; it carries admin.js and must be unconditional",
            ),
        }
        if stylesheet {
            self.issue(
                Code::RequiredElement,
                None,
                "the stylesheet <link rel=\"stylesheet\" href=\"{{ stylesheet }}\"> is missing; \
                 a document component must keep it",
            );
        }
    }
}
