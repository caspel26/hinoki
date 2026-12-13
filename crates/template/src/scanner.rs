//! Where in the html each `{{ path }}` sits. Escaping `& < > " '` is enough in
//! text and in a quoted attribute; it is not inside `<script>`, `<style>` or
//! another raw text element, in an unquoted attribute value, in the name of a
//! tag or an attribute or in an event handler, so those are refused when the
//! template is compiled. A quoted address attribute (`href`, `src`, ...) is
//! allowed and its value, with the literal text after it, is checked when the
//! template is rendered.
//!
//! Where a browser may read the same text two ways (a comment that ends at
//! `-->` while Outlook reads conditional comments as markup, a CDATA section
//! that is real only in svg and math, a raw text element that a browser does
//! not honour in svg, math or a select), the scanner follows both readings and
//! requires them to be back in text at the same point; when they are not, it
//! refuses every later value.
//!
//! Each branch of a `{% if %}` and the body of a `{% for %}` are read from
//! where the block opens, and every way through the block must end where the
//! others do, so the scanner never reads a mix of branches that no browser
//! sees. A block tag sits in text, in a comment or raw text, in a start tag
//! between whole attributes (`<td{% if a %} class="x"{% endif %}>`), or in a
//! quoted value that is neither an address, an event handler nor a style
//! (`class="btn{% if p %} primary{% endif %}"`); anywhere else (in a name, an
//! unquoted value, between a name and `=`, or with branches that open or close
//! a tag or a value differently) it is refused when the template is compiled.

use crate::error::{Part, Pos, Problem, Reason};

const ADDRESS_ATTRIBUTES: [&str; 6] = [
    "href",
    "src",
    "action",
    "formaction",
    "background",
    "poster",
];

/// The attributes whose value is an address in the page dialect (design
/// §9.2): every attribute a browser follows or loads, as `UiTemplate` reads
/// them.
pub(crate) const PAGE_URL_ATTRIBUTES: [&str; 19] = [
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

/// The schemes an address attribute may carry; an address without a scheme is
/// relative and always allowed.
pub(crate) const SCHEMES: [&str; 4] = ["http", "https", "mailto", "tel"];

/// The most characters of a raw text element kept to find its end tag.
const RAW_TAIL: usize = 16;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
enum State {
    #[default]
    Data,
    Open,
    Name,
    InTag,
    Attr,
    AfterAttr,
    AfterEq,
    Quoted(char),
    Unquoted,
    Raw,
    // After `</name` in a raw text element: an end tag only if a blank, `/`
    // or `>` follows.
    RawEnd,
    Skip,
    EndOpen,
    // Strict only: after `<!` (with the dashes seen), in a comment.
    Bang(u8),
    Comment,
}

/// How the tokenizer reads the content of an element (HTML, tree
/// construction).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
enum Content {
    /// Raw text: `style`, `xmp`, `iframe`, `noembed`, `noframes`, `noscript`.
    #[default]
    Raw,
    /// Escapable raw text: `title`, `textarea`; a value there is text.
    Escapable,
    /// Script data, with its escaped sections.
    Script,
    /// `plaintext`: text to the end of the document.
    Plain,
}

fn content_of(tag: &str) -> Option<Content> {
    match tag {
        "style" | "xmp" | "iframe" | "noembed" | "noframes" | "noscript" => Some(Content::Raw),
        "title" | "textarea" => Some(Content::Escapable),
        "script" => Some(Content::Script),
        "plaintext" => Some(Content::Plain),
        _ => None,
    }
}

fn is_blank(ch: char) -> bool {
    matches!(ch, ' ' | '\t' | '\r' | '\n' | '\x0c')
}

/// Reads one character of a comment into `tail`: whether the comment ends at
/// `-->` or `--!>`, or at once with `<!-->` and `<!--->`.
fn comment_ends(tail: &mut String, ch: char) -> bool {
    tail.push(ch);
    let text = tail.as_str();
    if matches!(text, ">" | "->") || text.ends_with("-->") || text.ends_with("--!>") {
        return true;
    }
    while tail.chars().count() > 4 {
        tail.remove(0);
    }
    false
}

/// What a strict scanner reports while it reads literal html.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum HtmlEvent {
    /// A start tag's name, lower-cased, once it is complete.
    StartTag(String),
    /// An attribute name, lower-cased, of a start or an end tag.
    Attribute { tag: String, name: String },
    /// `<!` that does not open a comment: a doctype or a CDATA section.
    Declaration,
}

/// What a page scanner records as it reads, for the page profiles: its
/// events, and where attribute values, start tags, end tags and
/// declarations end. Mail scanners record nothing.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum Mark {
    Event(HtmlEvent),
    /// An attribute value ended; its literal text.
    Value(String),
    /// A start tag ended at `>`.
    TagEnd,
    /// An end tag, or the end of a raw text element, with how many
    /// characters of raw text the element held.
    EndTag {
        name: String,
        raw: usize,
    },
    /// A `<!` declaration, with the text after `<!` (at most 64 characters).
    Declaration(String),
}

/// The most characters of a declaration a mark keeps.
const DECLARATION_TAIL: usize = 64;

/// Follows where literal html leaves a browser's tokenizer, so a value placed
/// between two pieces of literal text can be classified.
///
/// The default scanner is the one email templates use. `strict()` follows the
/// tokenizer more closely: comments end at `-->` (not at the first `>`), and
/// it reports what it reads as `HtmlEvent`s, so a caller can refuse elements
/// and attributes whose content a browser reads differently (raw text, CDATA,
/// script attributes).
#[derive(Clone, Debug, Default)]
pub struct HtmlScanner {
    state: Option<State>,
    strict: bool,
    // The page dialect's address attributes (`PAGE_URL_ATTRIBUTES`) instead
    // of mail's.
    page: bool,
    end_tag: bool,
    tag: String,
    attr: String,
    closing: String,
    tail: String,
    value: String,
    values: u32,
    events: Vec<HtmlEvent>,
    content: Content,
    // In an escaped section (`<!--`) of a script.
    escaped: bool,
    // The content of a raw text element read as markup, as a browser that
    // does not honour the element reads it, and whether that reading was in
    // text at the last `<`.
    markup: Option<Box<HtmlScanner>>,
    markup_in_text: bool,
    // Default only: what follows `<!`, and the ends of a comment and of a
    // CDATA section as a browser reads them.
    mark: Option<String>,
    comment: Option<String>,
    cdata: Option<String>,
    // A reading of raw text content as markup: it cannot follow another
    // element of that kind or a declaration, and is lost when it meets one.
    nested: bool,
    // Two readings did not meet in text: no later value is safe.
    lost: bool,
    // Page only: what the profiles read (`Mark`), the raw text read since a
    // raw text element opened, and a declaration being read.
    marks: Vec<Mark>,
    raw_len: usize,
    declaration: Option<String>,
}

impl HtmlScanner {
    /// The scanner of the html parts of templates, reporting events.
    pub fn strict() -> Self {
        Self {
            strict: true,
            ..Self::default()
        }
    }

    /// The strict scanner of page templates, whose address attributes are
    /// `PAGE_URL_ATTRIBUTES`.
    pub fn page() -> Self {
        Self {
            strict: true,
            page: true,
            ..Self::default()
        }
    }

    fn markup_reader(page: bool) -> Self {
        Self {
            strict: true,
            page,
            nested: true,
            ..Self::default()
        }
    }

    /// The attributes whose value is an address.
    pub fn address_attributes(&self) -> &'static [&'static str] {
        if self.page {
            &PAGE_URL_ATTRIBUTES
        } else {
            &ADDRESS_ATTRIBUTES
        }
    }

    /// Whether this scanner records marks: a page scanner reading the
    /// template itself, not a raw text element's content as markup.
    fn recording(&self) -> bool {
        self.page && !self.nested
    }

    fn mark(&mut self, mark: Mark) {
        self.marks.push(mark);
    }

    fn report(&mut self, event: HtmlEvent) {
        if self.recording() {
            self.mark(Mark::Event(event.clone()));
        }
        if self.nested {
            self.lost |= event == HtmlEvent::Declaration;
        } else if self.strict {
            self.events.push(event);
        }
    }

    fn start_name(&mut self, ch: char, end_tag: bool) {
        self.tag.clear();
        self.tag.push(ch.to_ascii_lowercase());
        self.end_tag = end_tag;
        self.state = Some(State::Name);
    }

    fn start_attr(&mut self, ch: char) {
        self.attr.clear();
        self.attr.push(ch.to_ascii_lowercase());
        self.state = Some(State::Attr);
    }

    fn end_name(&mut self) {
        if !self.end_tag {
            self.report(HtmlEvent::StartTag(self.tag.clone()));
        }
    }

    fn end_attr(&mut self) {
        let event = HtmlEvent::Attribute {
            tag: self.tag.clone(),
            name: self.attr.clone(),
        };
        self.report(event);
    }

    fn end_tag(&mut self) {
        self.state = Some(State::Data);
        if self.recording() {
            let mark = match self.end_tag {
                true if self.tag.is_empty() => None,
                true => Some(Mark::EndTag {
                    name: self.tag.clone(),
                    raw: 0,
                }),
                false => Some(Mark::TagEnd),
            };
            mark.into_iter().for_each(|mark| self.mark(mark));
        }
        if self.end_tag {
            return;
        }
        let Some(content) = content_of(&self.tag) else {
            return;
        };
        if self.nested {
            self.lost = true;
            return;
        }
        self.content = content;
        self.closing = match content {
            Content::Plain => String::new(),
            _ => format!("</{}", self.tag),
        };
        self.tail.clear();
        self.escaped = false;
        self.raw_len = 0;
        self.markup = Some(Box::new(Self::markup_reader(self.page)));
        self.markup_in_text = true;
        self.state = Some(State::Raw);
    }

    fn read_markup(&mut self, ch: char) {
        if let Some(markup) = self.markup.as_mut() {
            if ch == '<' {
                self.markup_in_text = markup.in_text();
            }
            markup.step(ch);
        }
    }

    /// A script's escaped section (`<!--` to `-->`) may hold `<script>`,
    /// after which `</script>` no longer ends the script: that is refused.
    fn script_escapes(&mut self) {
        if self.tail.ends_with("<!--") {
            self.escaped = true;
        } else if self.tail.ends_with("-->") {
            self.escaped = false;
        } else if self.escaped && self.tail.ends_with("<script") {
            self.lost = true;
        }
    }

    fn raw(&mut self, ch: char) {
        self.raw_len = self.raw_len.saturating_add(1);
        self.read_markup(ch);
        self.tail.push(ch.to_ascii_lowercase());
        while self.tail.len() > RAW_TAIL {
            self.tail.remove(0);
        }
        if self.content == Content::Script {
            self.script_escapes();
        }
        if !self.closing.is_empty() && self.tail.ends_with(self.closing.as_str()) {
            self.state = Some(State::RawEnd);
        }
    }

    /// After `</name`: a blank, `/` or `>` ends the element (and the reading
    /// of its content as markup must be in text there); anything else is
    /// more raw text.
    fn raw_end(&mut self, ch: char) {
        if !(is_blank(ch) || matches!(ch, '/' | '>')) {
            self.state = Some(State::Raw);
            self.raw(ch);
            return;
        }
        let agreed = self.markup_in_text && self.markup.take().is_some_and(|markup| !markup.lost);
        self.lost |= !agreed;
        if self.recording() {
            let name = self.closing.trim_start_matches("</").to_owned();
            let raw = self.raw_len.saturating_sub(self.closing.chars().count());
            self.mark(Mark::EndTag { name, raw });
        }
        self.tag.clear();
        self.end_tag = true;
        self.state = Some(State::InTag);
        if ch == '>' {
            self.end_tag();
        }
    }

    fn name(&mut self, ch: char) {
        match ch {
            '>' => {
                self.end_name();
                self.end_tag();
            }
            '/' => {
                self.end_name();
                self.state = Some(State::InTag);
            }
            ch if is_blank(ch) => {
                self.end_name();
                self.state = Some(State::InTag);
            }
            ch => self.tag.push(ch.to_ascii_lowercase()),
        }
    }

    fn in_tag(&mut self, ch: char) {
        match ch {
            '>' => self.end_tag(),
            '/' => {}
            ch if is_blank(ch) => {}
            ch => self.start_attr(ch),
        }
    }

    fn attr(&mut self, ch: char) {
        let next = match ch {
            '>' => None,
            '=' => Some(State::AfterEq),
            '/' => Some(State::InTag),
            ch if is_blank(ch) => Some(State::AfterAttr),
            ch => {
                self.attr.push(ch.to_ascii_lowercase());
                return;
            }
        };
        self.end_attr();
        match next {
            Some(state) => self.state = Some(state),
            None => self.end_tag(),
        }
    }

    fn after_attr(&mut self, ch: char) {
        match ch {
            '>' => self.end_tag(),
            '=' => self.state = Some(State::AfterEq),
            // A self-closing slash: the next character starts an attribute.
            '/' => self.state = Some(State::InTag),
            ch if is_blank(ch) => {}
            ch => self.start_attr(ch),
        }
    }

    fn after_eq(&mut self, ch: char) {
        match ch {
            '>' => self.end_tag(),
            '"' | '\'' => {
                self.value.clear();
                self.values = self.values.wrapping_add(1);
                self.state = Some(State::Quoted(ch));
            }
            ch if is_blank(ch) => {}
            ch => {
                self.state = Some(State::Unquoted);
                if self.recording() {
                    self.value.clear();
                    self.value.push(ch);
                }
            }
        }
    }

    /// An unquoted value: a blank or `>` ends it.
    fn unquoted(&mut self, ch: char) {
        let ends = ch == '>' || is_blank(ch);
        if self.recording() {
            match ends {
                true => self.mark(Mark::Value(self.value.clone())),
                false => self.value.push(ch),
            }
        }
        match ch {
            '>' => self.end_tag(),
            ch if is_blank(ch) => self.state = Some(State::InTag),
            _ => {}
        }
    }

    fn quoted(&mut self, quote: char, ch: char) {
        if ch == quote {
            self.state = Some(State::InTag);
            if self.recording() {
                self.mark(Mark::Value(self.value.clone()));
            }
        } else {
            self.value.push(ch);
        }
    }

    fn open(&mut self, ch: char) {
        match ch {
            ch if ch.is_ascii_alphabetic() => self.start_name(ch, false),
            '/' => self.state = Some(State::EndOpen),
            '!' if self.strict => self.state = Some(State::Bang(0)),
            '!' => {
                self.mark = self.comment.is_none().then(String::new);
                self.state = Some(State::Skip);
            }
            '?' => self.state = Some(State::Skip),
            '<' => {}
            _ => self.state = Some(State::Data),
        }
    }

    /// After `</`: an end tag, `</>` (ignored) or a bogus comment.
    fn end_open(&mut self, ch: char) {
        match ch {
            ch if ch.is_ascii_alphabetic() => self.start_name(ch, true),
            '>' => self.state = Some(State::Data),
            _ => self.state = Some(State::Skip),
        }
    }

    /// A bogus comment or, in the default scanner, a comment or a CDATA
    /// section read to its first `>`; `<!--` and `<![CDATA[` also start
    /// following where a browser ends them.
    fn skip(&mut self, ch: char) {
        if let Some(text) = self.declaration.as_mut() {
            match ch {
                '>' => {
                    let text = std::mem::take(text);
                    self.declaration = None;
                    self.mark(Mark::Declaration(text));
                }
                ch if text.chars().count() < DECLARATION_TAIL => text.push(ch),
                _ => {}
            }
        }
        if ch == '>' {
            self.mark = None;
            self.state = Some(State::Data);
            return;
        }
        let Some(mark) = self.mark.as_mut() else {
            return;
        };
        mark.push(ch);
        if mark == "--" {
            self.mark = None;
            self.comment = Some(String::new());
        } else if mark == "[CDATA[" {
            self.mark = None;
            self.cdata.get_or_insert_with(String::new);
        } else if !"--".starts_with(mark.as_str()) && !"[CDATA[".starts_with(mark.as_str()) {
            self.mark = None;
        }
    }

    /// After `<!` and `dashes` dashes: `<!--` opens a comment; anything else
    /// is a declaration, skipped to the next `>` as a browser does in html.
    fn bang(&mut self, dashes: u8, ch: char) {
        match (dashes, ch) {
            (0, '-') => self.state = Some(State::Bang(1)),
            (1, '-') => {
                self.tail.clear();
                self.state = Some(State::Comment);
            }
            (_, '>') => {
                self.report(HtmlEvent::Declaration);
                if self.recording() {
                    self.mark(Mark::Declaration(String::new()));
                }
                self.state = Some(State::Data);
            }
            _ => {
                self.report(HtmlEvent::Declaration);
                if self.recording() {
                    self.declaration = Some(ch.to_string());
                }
                self.state = Some(State::Skip);
            }
        }
    }

    fn comment(&mut self, ch: char) {
        if comment_ends(&mut self.tail, ch) {
            self.state = Some(State::Data);
        }
    }

    /// Where a browser ends a comment or a CDATA section the default scanner
    /// read to its first `>`, the scanner must be in text.
    fn follow_endings(&mut self, ch: char, comment: bool, cdata: bool) {
        let mut ended = false;
        if let Some(tail) = self.comment.as_mut().filter(|_| comment) {
            if comment_ends(tail, ch) {
                self.comment = None;
                ended = true;
            }
        }
        if let Some(tail) = self.cdata.as_mut().filter(|_| cdata) {
            tail.push(ch);
            if tail.ends_with("]]>") {
                self.cdata = None;
                ended = true;
            } else if tail.len() > 3 {
                tail.remove(0);
            }
        }
        self.lost |= ended && self.state != Some(State::Data);
    }

    fn step(&mut self, ch: char) {
        let (comment, cdata) = (self.comment.is_some(), self.cdata.is_some());
        self.step_state(ch);
        if comment || cdata {
            self.follow_endings(ch, comment, cdata);
        }
    }

    fn step_state(&mut self, ch: char) {
        match self.state.unwrap_or_default() {
            State::Data if ch == '<' => self.state = Some(State::Open),
            State::Data => {}
            State::Open => self.open(ch),
            State::Name => self.name(ch),
            State::InTag => self.in_tag(ch),
            State::Attr => self.attr(ch),
            State::AfterAttr => self.after_attr(ch),
            State::AfterEq => self.after_eq(ch),
            State::Quoted(quote) => self.quoted(quote, ch),
            State::Unquoted => self.unquoted(ch),
            State::Raw => self.raw(ch),
            State::RawEnd => self.raw_end(ch),
            State::Skip => self.skip(ch),
            State::EndOpen => self.end_open(ch),
            State::Bang(dashes) => self.bang(dashes, ch),
            State::Comment => self.comment(ch),
        }
    }

    /// Reads literal html.
    pub fn feed(&mut self, text: &str) {
        for ch in text.chars() {
            self.step(ch);
        }
    }

    /// Reads one character of literal html.
    pub(crate) fn read_char(&mut self, ch: char) {
        self.step(ch);
    }

    /// The marks read since the last call (always empty unless a page
    /// scanner).
    pub(crate) fn take_marks(&mut self) -> Vec<Mark> {
        std::mem::take(&mut self.marks)
    }

    /// The events read since the last call (always empty unless strict).
    pub fn take_events(&mut self) -> Vec<HtmlEvent> {
        std::mem::take(&mut self.events)
    }

    /// Whether an output here is an address (true) or plain escaped text
    /// (false); `None` when escaping cannot make it safe.
    pub fn slot(&self) -> Option<bool> {
        if self.lost {
            return None;
        }
        match self.state.unwrap_or_default() {
            State::Data => Some(false),
            State::Comment if self.strict => Some(false),
            State::Raw if self.content == Content::Escapable => self
                .markup
                .as_ref()
                .and_then(|markup| markup.slot())
                .filter(|url| !url),
            // The default scanner keeps refusing values in end tags.
            State::Quoted(_) if self.end_tag && !self.strict => None,
            State::Quoted(_) if self.attr.starts_with("on") => None,
            State::Quoted(_) => Some(self.address_attributes().contains(&self.attr.as_str())),
            _ => None,
        }
    }

    /// Whether the scanner stands in text, outside any tag, comment or raw
    /// text element.
    pub fn in_text(&self) -> bool {
        !self.lost && self.state.unwrap_or_default() == State::Data
    }

    /// Whether the scanner stands inside a comment (strict only).
    pub fn in_comment(&self) -> bool {
        self.state == Some(State::Comment)
    }

    /// The current tag's name, lower-cased.
    pub fn tag(&self) -> &str {
        &self.tag
    }

    /// Where a block tag may sit: in text, a comment or raw text, in a start
    /// tag between attributes, or in a quoted value that is plain text
    /// (`branches_in_value`). In a start tag right after a name, the
    /// name ends at the block tag, and what must follow for a browser to end
    /// it there too is returned: a blank, `/` or `>` after a tag or attribute
    /// name, and no `=` after an attribute name. `None` refuses the place.
    fn at_block(&mut self) -> Option<(bool, bool)> {
        let start_tag = !self.end_tag;
        let need = match self.state.unwrap_or_default() {
            State::Data | State::Raw | State::Skip | State::Comment => return Some((false, false)),
            State::InTag if start_tag => (false, false),
            State::Quoted(_)
                if start_tag && branches_in_value(self.address_attributes(), &self.attr) =>
            {
                return Some((false, false))
            }
            State::Name if start_tag => {
                self.end_name();
                (true, false)
            }
            State::Attr if start_tag => {
                self.end_attr();
                (true, true)
            }
            State::AfterAttr if start_tag => (false, true),
            _ => return None,
        };
        self.state = Some(State::InTag);
        Some(need)
    }

    /// All that the rest of the html can depend on: two scanners with the
    /// same spot read any text the same way.
    fn spot(&self) -> Spot {
        let state = self.state.unwrap_or_default();
        let named = matches!(
            state,
            State::Attr | State::AfterAttr | State::AfterEq | State::Quoted(_) | State::Unquoted
        );
        let tagged = named || matches!(state, State::Name | State::InTag);
        let raw = matches!(state, State::Raw | State::RawEnd).then(|| self.raw_spot());
        Spot {
            state,
            tag: tagged.then(|| (self.tag.clone(), self.end_tag)),
            attr: named.then(|| self.attr.clone()),
            raw: raw.map(Box::new),
            tail: (state == State::Comment).then(|| comment_spot(&self.tail)),
            mark: self.mark.clone(),
            comment: self.comment.as_deref().map(comment_spot),
            cdata: self
                .cdata
                .as_deref()
                .map(|tail| partial(tail, &["]]>"]).to_owned()),
        }
    }

    fn raw_spot(&self) -> RawSpot {
        let mut needles = vec![self.closing.as_str()];
        if self.content == Content::Script {
            needles.extend(["<!--", "-->", "<script"]);
        }
        RawSpot {
            content: self.content,
            closing: self.closing.clone(),
            escaped: self.escaped,
            tail: partial(&self.tail, &needles).to_owned(),
            markup: self
                .markup
                .as_ref()
                .map(|markup| (markup.spot(), markup.lost)),
            markup_in_text: self.markup_in_text,
        }
    }

    /// The attribute whose quoted value the scanner stands in, lower-cased,
    /// with a number that changes with each quoted value and the literal text
    /// of that value read so far.
    pub fn quoted_value(&self) -> Option<(&str, u32, &str)> {
        match self.state.unwrap_or_default() {
            State::Quoted(_) => Some((&self.attr, self.values, &self.value)),
            _ => None,
        }
    }

    /// Whether the rest of the html reads the same after this scanner as
    /// after `other`.
    pub(crate) fn same_spot(&self, other: &HtmlScanner) -> bool {
        self.spot() == other.spot()
    }

    /// Whether the scanner stands inside a tag: in its name, between its
    /// attributes or in one of them.
    pub(crate) fn within_tag(&self) -> bool {
        !matches!(
            self.state.unwrap_or_default(),
            State::Data
                | State::Raw
                | State::RawEnd
                | State::Skip
                | State::Bang(_)
                | State::Comment
        )
    }

    /// Where the scanner stands, for a message: "in text", "inside the title
    /// attribute of <a>", ...
    pub(crate) fn describe(&self) -> String {
        if self.lost {
            return "after markup that a browser can read two ways".to_owned();
        }
        let (tag, attr) = (&self.tag, &self.attr);
        match self.state.unwrap_or_default() {
            State::Data => "in text".to_owned(),
            State::Name => format!("in the name of the <{tag}> tag"),
            State::Open | State::EndOpen => "in a tag name".to_owned(),
            State::InTag => format!("in the <{tag}> tag"),
            State::Attr | State::AfterAttr => {
                format!("in the name of the {attr} attribute of <{tag}>")
            }
            State::AfterEq | State::Unquoted => {
                format!("in the unquoted value of the {attr} attribute of <{tag}>")
            }
            State::Quoted(_) => format!("inside the {attr} attribute of <{tag}>"),
            State::Raw | State::RawEnd => {
                format!("inside <{}>", self.closing.trim_start_matches("</"))
            }
            State::Skip | State::Bang(_) => "in a <! declaration or a bogus comment".to_owned(),
            State::Comment => "in a comment".to_owned(),
        }
    }
}

/// Whether a block tag may sit in the quoted value of `attr`: not in an
/// address, whose scheme the branches could build, nor in an event handler or
/// a style, where escaping is not enough. As anywhere else, every way through
/// the block must end where it started, so no branch holds the closing quote.
fn branches_in_value(addresses: &[&str], attr: &str) -> bool {
    !(addresses.contains(&attr) || attr.starts_with("on") || attr == "style")
}

/// What of a scanner the rest of the html depends on (`HtmlScanner::spot`):
/// of the text read to find an end (`tail`, `comment`, `cdata`), only the part
/// that may still become one.
#[derive(Debug, PartialEq, Eq)]
struct Spot {
    state: State,
    tag: Option<(String, bool)>,
    attr: Option<String>,
    raw: Option<Box<RawSpot>>,
    tail: Option<String>,
    mark: Option<String>,
    comment: Option<String>,
    cdata: Option<String>,
}

#[derive(Debug, PartialEq, Eq)]
struct RawSpot {
    content: Content,
    closing: String,
    escaped: bool,
    tail: String,
    markup: Option<(Spot, bool)>,
    markup_in_text: bool,
}

/// The longest end of `tail` that begins one of `needles`.
fn partial<'a>(tail: &'a str, needles: &[&str]) -> &'a str {
    tail.char_indices()
        .map(|(at, _)| &tail[at..])
        .find(|end| {
            needles
                .iter()
                .any(|needle| !needle.is_empty() && needle.starts_with(end))
        })
        .unwrap_or_default()
}

/// The part of a comment's text that may still end it: right after `<!--`,
/// `>` and `->` end it too (`comment_ends`).
fn comment_spot(tail: &str) -> String {
    match tail {
        "" | "-" => format!("^{tail}"),
        _ => partial(tail, &["-->", "--!>"]).to_owned(),
    }
}

/// What the next literal characters must be after a block tag that ends a
/// tag or attribute name (`HtmlScanner::at_block`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct Need {
    /// The next character is a blank, `/` or `>`.
    blank: bool,
    /// The next character that is not a blank is not `=`.
    no_eq: bool,
    /// The block tag that set the need.
    at: Pos,
}

impl Need {
    fn join(first: Option<Need>, second: Option<Need>) -> Option<Need> {
        match (first, second) {
            (Some(one), Some(two)) => Some(Need {
                blank: one.blank || two.blank,
                no_eq: one.no_eq || two.no_eq,
                at: one.at,
            }),
            (one, two) => one.or(two),
        }
    }

    /// Whether `start` asks at least what `end` asks.
    pub(crate) fn covers(start: Option<Need>, end: Option<Need>) -> bool {
        let asks = |need: Option<Need>| need.map_or((false, false), |n| (n.blank, n.no_eq));
        let (start, end) = (asks(start), asks(end));
        (start.0 || !end.0) && (start.1 || !end.1)
    }

    /// Reads the next character: what is still needed after it, or the
    /// position of the block tag whose boundary it breaks.
    fn read(self, ch: char) -> Result<Option<Need>, Pos> {
        let ends = is_blank(ch) || matches!(ch, '/' | '>');
        if self.blank && !ends {
            return Err(self.at);
        }
        match ch {
            '=' if self.no_eq => Err(self.at),
            ch if self.no_eq && is_blank(ch) => Ok(Some(Need {
                blank: false,
                ..self
            })),
            _ => Ok(None),
        }
    }
}

pub(crate) fn split(at: Pos) -> Problem {
    Problem::new(Reason::UnexpectedTag).within(Part::Html, Some(at))
}

/// One way through the template: the scanner and what the next characters
/// must be.
#[derive(Clone, Debug, Default)]
pub(crate) struct Reader {
    pub(crate) scanner: HtmlScanner,
    pub(crate) need: Option<Need>,
}

impl Reader {
    /// A way through a page template, from its start.
    pub(crate) fn page() -> Self {
        Self {
            scanner: HtmlScanner::page(),
            need: None,
        }
    }

    pub(crate) fn read(&mut self, ch: char) -> Result<(), Problem> {
        if let Some(need) = self.need {
            self.need = need.read(ch).map_err(split)?;
        }
        self.scanner.step(ch);
        Ok(())
    }

    pub(crate) fn at_block(&mut self, at: Pos) -> Result<(), Problem> {
        let (blank, no_eq) = self.scanner.at_block().ok_or_else(|| split(at))?;
        let need = (blank || no_eq).then_some(Need { blank, no_eq, at });
        self.need = Need::join(self.need, need);
        Ok(())
    }

    /// Joins two ways through a block, refused at `at` unless they end in the
    /// same spot.
    pub(crate) fn merge(mut self, other: Reader, at: Pos) -> Result<Reader, Problem> {
        if self.scanner.spot() != other.scanner.spot() {
            return Err(split(at));
        }
        self.scanner.lost |= other.scanner.lost;
        self.need = Need::join(self.need, other.need);
        Ok(self)
    }
}

/// Whether `value` holds a control character (`char::is_control`); ASCII
/// text is read byte by byte.
pub(crate) fn has_control(value: &str) -> bool {
    if value.is_ascii() {
        value.bytes().any(|byte| byte.is_ascii_control())
    } else {
        value.chars().any(char::is_control)
    }
}

/// Whether `value` may be the value of an address attribute: no scheme, or one
/// of `SCHEMES`.
pub fn safe_address(value: &str) -> bool {
    // A browser drops tabs and line breaks inside a scheme, so none is allowed.
    if has_control(value) {
        return false;
    }
    let value = value.trim_start();
    let Some(colon) = value.find(':') else {
        return true;
    };
    let scheme = &value[..colon];
    if scheme.contains(['/', '?', '#']) {
        return true;
    }
    SCHEMES
        .iter()
        .any(|allowed| scheme.eq_ignore_ascii_case(allowed))
}
