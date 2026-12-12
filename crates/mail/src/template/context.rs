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

use super::error::{Part, Pos, Problem, Reason};
use super::lexer::{Path, Tag, Token};
use super::limits::MAX_DEPTH;

const ADDRESS_ATTRIBUTES: [&str; 6] = [
    "href",
    "src",
    "action",
    "formaction",
    "background",
    "poster",
];

/// The schemes an address attribute may carry; an address without a scheme is
/// relative and always allowed.
const SCHEMES: [&str; 4] = ["http", "https", "mailto", "tel"];

/// The attributes that load a resource, where a literal `cid:` before a value
/// names an inline image of the message (`<img src="cid:{{ name }}">`). A
/// link or a form (`href`, `action`, `formaction`) never opens a part of the
/// message, so `cid:` stays refused there.
const INLINE_ATTRIBUTES: [&str; 3] = ["src", "background", "poster"];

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
}

impl HtmlScanner {
    /// The scanner of the html parts of templates, reporting events.
    pub fn strict() -> Self {
        Self {
            strict: true,
            ..Self::default()
        }
    }

    fn markup_reader() -> Self {
        Self {
            strict: true,
            nested: true,
            ..Self::default()
        }
    }

    fn report(&mut self, event: HtmlEvent) {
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
        self.markup = Some(Box::new(Self::markup_reader()));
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
            _ => self.state = Some(State::Unquoted),
        }
    }

    fn quoted(&mut self, quote: char, ch: char) {
        if ch == quote {
            self.state = Some(State::InTag);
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
                self.state = Some(State::Data);
            }
            _ => {
                self.report(HtmlEvent::Declaration);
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
            State::Unquoted if ch == '>' => self.end_tag(),
            State::Unquoted if is_blank(ch) => self.state = Some(State::InTag),
            State::Unquoted => {}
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
            State::Quoted(_) => Some(ADDRESS_ATTRIBUTES.contains(&self.attr.as_str())),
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
            State::Quoted(_) if start_tag && branches_in_value(&self.attr) => {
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
}

/// Whether a block tag may sit in the quoted value of `attr`: not in an
/// address, whose scheme the branches could build, nor in an event handler or
/// a style, where escaping is not enough. As anywhere else, every way through
/// the block must end where it started, so no branch holds the closing quote.
fn branches_in_value(attr: &str) -> bool {
    !(ADDRESS_ATTRIBUTES.contains(&attr) || attr.starts_with("on") || attr == "style")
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
struct Need {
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
    fn covers(start: Option<Need>, end: Option<Need>) -> bool {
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

fn split(at: Pos) -> Problem {
    Problem::new(Reason::UnexpectedTag).within(Part::Html, Some(at))
}

/// One way through the template: the scanner and what the next characters
/// must be.
#[derive(Clone, Debug, Default)]
struct Reader {
    scanner: HtmlScanner,
    need: Option<Need>,
}

impl Reader {
    fn read(&mut self, ch: char) -> Result<(), Problem> {
        if let Some(need) = self.need {
            self.need = need.read(ch).map_err(split)?;
        }
        self.scanner.step(ch);
        Ok(())
    }

    fn at_block(&mut self, at: Pos) -> Result<(), Problem> {
        let (blank, no_eq) = self.scanner.at_block().ok_or_else(|| split(at))?;
        let need = (blank || no_eq).then_some(Need { blank, no_eq, at });
        self.need = Need::join(self.need, need);
        Ok(())
    }

    /// Joins two ways through a block, refused at `at` unless they end in the
    /// same spot.
    fn merge(mut self, other: Reader, at: Pos) -> Result<Reader, Problem> {
        if self.scanner.spot() != other.scanner.spot() {
            return Err(split(at));
        }
        self.scanner.lost |= other.scanner.lost;
        self.need = Need::join(self.need, other.need);
        Ok(self)
    }
}

/// An open `if` (with its first branch once past `else`) or `for`, and the
/// reader where it opened.
struct Block {
    start: Reader,
    then: Option<Reader>,
    looped: bool,
}

/// How a value in an address attribute is checked when it is rendered.
///
/// A browser reads the scheme from the whole attribute value, so the value is
/// checked with the literal text around it: `prefix + value + suffix` must be
/// a safe address (`safe_address`). The prefix is the literal text before the
/// value, from the start of the attribute or from the previous value in it
/// (that value must then close the scheme itself, see `open`). A prefix that
/// already settles an unsafe scheme, or holds a character reference before
/// the scheme is settled, is refused when the template is compiled
/// (`literal_prefix_allowed`). A literal `cid:` in an attribute that loads a
/// resource settles the scheme before the value, which then only must not
/// hold a control character.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) struct Address {
    /// The literal text before the value in its attribute, without tabs and
    /// line breaks.
    prefix: String,
    /// The prefix is a literal `cid:` scheme (`INLINE_ATTRIBUTES`).
    inline: bool,
    /// The literal text after the value in its attribute, without tabs and
    /// line breaks, up to its end or the first `/`, `?` or `#`.
    suffix: String,
    /// Whether a tag, another value or a character reference comes after the
    /// value before its scheme is settled: the value must settle it itself.
    open: bool,
}

impl Address {
    /// Whether `value`, followed by the literal suffix, is a safe address.
    pub(crate) fn allows(&self, value: &str) -> bool {
        let full = format!("{}{value}{}", self.prefix, self.suffix);
        if self.inline {
            return !full.chars().any(char::is_control);
        }
        safe_address(&full) && (!self.open || closes_scheme(&full))
    }
}

/// The literal text before a value, as the url parser reads it: a browser
/// drops tabs and line breaks anywhere in an address.
fn literal_prefix(text: &str) -> String {
    text.chars()
        .filter(|ch| !matches!(ch, '\t' | '\n' | '\r'))
        .collect()
}

/// Whether a value may follow `prefix` in an address attribute. Read from its
/// first non-blank character, the prefix settles the scheme at the first `:`
/// (which must then be an allowed scheme) or `/`, `?`, `#` (a relative
/// address); before that, a `&` may start a character reference that hides a
/// colon or a scheme character (`&colon;`, `&#106;`, or `&` completed by the
/// value), so it is refused. An unsettled prefix is checked with the value
/// when it is rendered. `Some(true)` is a `cid:` prefix in an attribute that
/// loads a resource (`INLINE_ATTRIBUTES`).
fn literal_prefix_allowed(prefix: &str, attr: &str) -> Option<bool> {
    let text = prefix.trim_start();
    for (at, ch) in text.char_indices() {
        match ch {
            '/' | '?' | '#' => return Some(false),
            '&' => return None,
            ':' => return settled_scheme(&text[..at], attr),
            _ => {}
        }
    }
    Some(false)
}

fn settled_scheme(scheme: &str, attr: &str) -> Option<bool> {
    if scheme.eq_ignore_ascii_case("cid") && INLINE_ATTRIBUTES.contains(&attr) {
        return Some(true);
    }
    SCHEMES
        .iter()
        .any(|allowed| scheme.eq_ignore_ascii_case(allowed))
        .then_some(false)
}

/// Whether no text after `text` can make it part of a scheme: it is blank or
/// holds a character a scheme cannot.
fn closes_scheme(text: &str) -> bool {
    let text = text.trim_start();
    text.is_empty()
        || text
            .chars()
            .any(|ch| !(ch.is_ascii_alphanumeric() || matches!(ch, '+' | '-' | '.')))
}

/// The address value placed last, while the literal text after it is read.
struct Follow {
    index: usize,
    value: u32,
}

impl Follow {
    /// Reads the literal character after the value; `None` once the value's
    /// attribute ends or its scheme is settled.
    fn read(self, scanner: &HtmlScanner, found: &mut [Token], ch: char) -> Option<Self> {
        let same = scanner
            .quoted_value()
            .is_some_and(|(_, value, _)| value == self.value);
        let Some(Token::Output {
            url: Some(address), ..
        }) = found.get_mut(self.index).filter(|_| same)
        else {
            return None;
        };
        match ch {
            '/' | '?' | '#' => address.suffix.push(ch),
            // A character reference could be a colon (`&#58;`, `&colon;`).
            '&' => address.open = true,
            '\t' | '\n' | '\r' => return Some(self),
            ch => {
                address.suffix.push(ch);
                return Some(self);
            }
        }
        None
    }

    /// A tag or a value comes after the value: the scheme is not settled.
    fn leave_open(self, found: &mut [Token]) {
        if let Some(Token::Output {
            url: Some(address), ..
        }) = found.get_mut(self.index)
        {
            address.open = true;
        }
    }
}

/// The slot of a value: `last` is the quoted value that held the previous
/// value and how much of its literal text was read then.
fn place(
    scanner: &HtmlScanner,
    last: Option<(u32, usize)>,
    path: &Path,
    at: Pos,
) -> Result<Option<Address>, Problem> {
    let refused = || {
        let problem = Problem::new(Reason::UnsafeContext).within(Part::Html, Some(at));
        problem.named(path.text())
    };
    let url = scanner.slot().ok_or_else(refused)?;
    let Some((attr, value, literal)) = scanner.quoted_value().filter(|_| url) else {
        return Ok(None);
    };
    let since = last
        .filter(|(previous, _)| *previous == value)
        .map_or(0, |(_, read)| read);
    let prefix = literal_prefix(literal.get(since..).unwrap_or_default());
    let inline = literal_prefix_allowed(&prefix, attr).ok_or_else(refused)?;
    Ok(Some(Address {
        prefix,
        inline,
        ..Address::default()
    }))
}

/// Marks the outputs that sit in an address attribute and refuses those that
/// sit where escaping is not enough.
pub(crate) fn classify(tokens: Vec<Token>) -> Result<Vec<Token>, Problem> {
    let mut walk = Walk {
        found: Vec::with_capacity(tokens.len()),
        ..Walk::default()
    };
    for token in tokens {
        walk.token(token)?;
    }
    Ok(walk.found)
}

/// The classification under way: the reader of the current way through the
/// template, the blocks open around it and the tokens classified so far.
#[derive(Default)]
struct Walk {
    reader: Reader,
    blocks: Vec<Block>,
    found: Vec<Token>,
    // The address value placed last, while the literal text after it is read.
    follow: Option<Follow>,
    // The quoted value that held the last value and how much of its literal
    // text was read then.
    last: Option<(u32, usize)>,
}

impl Walk {
    fn token(&mut self, token: Token) -> Result<(), Problem> {
        if !matches!(token, Token::Text(_)) {
            if let Some(open) = self.follow.take() {
                open.leave_open(&mut self.found);
            }
        }
        match token {
            Token::Text(text) => {
                self.text(&text)?;
                self.found.push(Token::Text(text));
            }
            Token::Output { path, at, .. } => self.output(path, at)?,
            Token::Tag { tag, at } => {
                self.block(&tag, at)?;
                self.found.push(Token::Tag { tag, at });
            }
        }
        Ok(())
    }

    fn text(&mut self, text: &str) -> Result<(), Problem> {
        for ch in text.chars() {
            self.reader.read(ch)?;
            let scanner = &self.reader.scanner;
            self.follow = self
                .follow
                .take()
                .and_then(|next| next.read(scanner, &mut self.found, ch));
        }
        Ok(())
    }

    fn output(&mut self, path: Path, at: Pos) -> Result<(), Problem> {
        let scanner = &self.reader.scanner;
        let url = place(scanner, self.last, &path, at)?;
        self.last = scanner
            .quoted_value()
            .map(|(_, value, literal)| (value, literal.len()));
        if url.is_some() {
            self.follow = scanner.quoted_value().map(|(_, value, _)| Follow {
                index: self.found.len(),
                value,
            });
        }
        self.found.push(Token::Output { path, at, url });
        Ok(())
    }

    /// A block tag: checked where it sits, then the way through the
    /// template forks at `if` and `for` and joins at `endif` and `endfor`.
    /// Misplaced tags are refused as the parser refuses them.
    fn block(&mut self, tag: &Tag, at: Pos) -> Result<(), Problem> {
        // No value is placed across a block tag.
        self.last = None;
        self.reader.at_block(at)?;
        match tag {
            Tag::If(_) => self.open(false, at),
            Tag::For { .. } => self.open(true, at),
            Tag::Else => self.otherwise(at),
            Tag::EndIf => self.close(false, at),
            Tag::EndFor => self.close(true, at),
        }
    }

    fn open(&mut self, looped: bool, at: Pos) -> Result<(), Problem> {
        if self.blocks.len() >= MAX_DEPTH {
            return Err(Problem::new(Reason::TooDeep).within(Part::Html, Some(at)));
        }
        self.blocks.push(Block {
            start: self.reader.clone(),
            then: None,
            looped,
        });
        Ok(())
    }

    fn otherwise(&mut self, at: Pos) -> Result<(), Problem> {
        match self.blocks.last_mut() {
            Some(block) if !block.looped && block.then.is_none() => {
                let start = block.start.clone();
                block.then = Some(std::mem::replace(&mut self.reader, start));
                Ok(())
            }
            _ => Err(split(at)),
        }
    }

    /// Joins the ways through the block: both branches of an `if` (the
    /// missing `else` is the way that skips it), or a `for` run zero or more
    /// times, whose body must then need nothing more than its start did.
    fn close(&mut self, looped: bool, at: Pos) -> Result<(), Problem> {
        let Some(block) = self.blocks.pop().filter(|block| block.looped == looped) else {
            return Err(split(at));
        };
        let end = std::mem::take(&mut self.reader);
        if looped && !Need::covers(block.start.need, end.need) {
            return Err(split(at));
        }
        let other = block.then.unwrap_or(block.start);
        self.reader = other.merge(end, at)?;
        Ok(())
    }
}

/// Whether `value` may be the value of an address attribute: no scheme, or one
/// of `SCHEMES`.
pub fn safe_address(value: &str) -> bool {
    // A browser drops tabs and line breaks inside a scheme, so none is allowed.
    if value.chars().any(char::is_control) {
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::template::lexer::tokens;

    fn outcome(src: &str) -> Result<Vec<bool>, Reason> {
        let found = classify(tokens(src, Part::Html).unwrap()).map_err(|p| p.reason)?;
        Ok(found
            .iter()
            .filter_map(|token| match token {
                Token::Output { url, .. } => Some(url.is_some()),
                _ => None,
            })
            .collect())
    }

    #[test]
    fn text_and_quoted_attributes_are_plain_slots() {
        assert_eq!(
            outcome("<p class=\"{{ a }}\">{{ b }}</p>"),
            Ok(vec![false, false])
        );
        assert_eq!(
            outcome("<a title='x {{ a }}'>{{ b }}</a>"),
            Ok(vec![false, false])
        );
        assert_eq!(
            outcome("a < {{ b }} <!-- c --> {{ d }}"),
            Ok(vec![false, false])
        );
    }

    #[test]
    fn quoted_address_attributes_are_marked() {
        assert_eq!(
            outcome("<a href=\"{{ u }}\">{{ t }}</a>"),
            Ok(vec![true, false])
        );
        assert_eq!(
            outcome("<IMG SRC = '{{ u }}' alt=\"{{ a }}\">"),
            Ok(vec![true, false])
        );
        assert_eq!(outcome("<a href=\"/x/{{ u }}\">"), Ok(vec![true]));
    }

    #[test]
    fn what_escaping_cannot_make_safe_is_refused() {
        for src in [
            "<a href={{ u }}>",
            "<a title=x{{ u }}>",
            "<a {{ u }}>",
            "<{{ u }}>",
            "<a onclick=\"{{ u }}\">",
            "<script>var a = '{{ u }}';</script>",
            "<style>p { color: {{ u }} }</style>",
            "</a {{ u }}>",
        ] {
            assert_eq!(outcome(src), Err(Reason::UnsafeContext), "{src}");
        }
    }

    #[test]
    fn a_slash_after_a_blank_in_a_tag_does_not_start_an_attribute_name() {
        // A browser reads `/` there as a self-closing slash and starts the
        // next attribute at the following character.
        for src in [
            "<a x /href=\"{{ u }}\">",
            "<a x\t/href=\"{{ u }}\">",
            "<a x //href=\"{{ u }}\">",
            "<a x / href=\"{{ u }}\">",
            "<img x /src=\"{{ u }}\">",
        ] {
            assert_eq!(outcome(src), Ok(vec![true]), "{src}");
        }
        for src in ["<a x /onclick=\"{{ u }}\">", "<a x /{{ u }}>"] {
            assert_eq!(outcome(src), Err(Reason::UnsafeContext), "{src}");
        }
        assert_eq!(
            strict_events("<a x /href='/'>"),
            vec![
                HtmlEvent::StartTag("a".to_owned()),
                HtmlEvent::Attribute {
                    tag: "a".to_owned(),
                    name: "x".to_owned()
                },
                HtmlEvent::Attribute {
                    tag: "a".to_owned(),
                    name: "href".to_owned()
                },
            ]
        );
    }

    #[test]
    fn a_script_ends_at_its_closing_tag() {
        assert_eq!(
            outcome("<script>a</SCRIPT ><p>{{ x }}</p>"),
            Ok(vec![false])
        );
    }

    #[test]
    fn a_raw_text_end_tag_needs_the_exact_name_then_a_blank_a_slash_or_gt() {
        for src in [
            "<script>x</scriptx><a title='{{ u }}'>",
            "<style>x</stylex><a title='{{ u }}'>",
            "<script>x</scripts>{{ u }}",
            "<style>x</style-a>{{ u }}",
        ] {
            assert_eq!(outcome(src), Err(Reason::UnsafeContext), "{src}");
        }
        for src in [
            "<script>x</script>{{ u }}",
            "<script>x</script >{{ u }}",
            "<script>x</script\n>{{ u }}",
            "<script>x</script/>{{ u }}",
            "<style>x</STYLE>{{ u }}",
            "<script>x</scriptx></script>{{ u }}",
        ] {
            assert_eq!(outcome(src), Ok(vec![false]), "{src}");
        }
    }

    #[test]
    fn every_element_the_tokenizer_reads_as_text_is_followed() {
        // Raw text: a value inside is refused, and the element ends only at
        // its own end tag.
        for name in [
            "xmp",
            "iframe",
            "noembed",
            "noframes",
            "noscript",
            "plaintext",
        ] {
            let inside = format!("<{name}>{{{{ u }}}}</{name}>");
            assert_eq!(outcome(&inside), Err(Reason::UnsafeContext), "{inside}");
        }
        for name in ["xmp", "iframe", "noembed", "noframes", "noscript"] {
            let after = format!("<{name}>a <b> c</{name}><p>{{{{ u }}}}</p>");
            assert_eq!(outcome(&after), Ok(vec![false]), "{after}");
        }
        // Escapable raw text: a value is text, the element ends at its own
        // end tag.
        for name in ["title", "textarea"] {
            let inside = format!("<{name}>Order {{{{ u }}}}</{name}><p>{{{{ v }}}}</p>");
            assert_eq!(outcome(&inside), Ok(vec![false, false]), "{inside}");
            let early = format!("<{name}>x</{name}x>{{{{ u }}}}</{name}>");
            assert_eq!(outcome(&early), Ok(vec![false]), "{early}");
        }
    }

    #[test]
    fn markup_inside_a_raw_text_element_must_end_where_the_element_ends() {
        // A browser that does not honour the element (in svg or math, in a
        // select, with scripting off for noscript) reads its content as
        // markup; both readings must be back in text at its end tag.
        for name in [
            "script", "style", "xmp", "iframe", "noembed", "noframes", "noscript", "title",
            "textarea",
        ] {
            let src = format!("<{name}><a title=\"</{name}><b {{{{ u }}}}\">");
            assert_eq!(outcome(&src), Err(Reason::UnsafeContext), "{src}");
            let svg = format!("<svg><{name}><a title=\"</{name}><b {{{{ u }}}}\">");
            assert_eq!(outcome(&svg), Err(Reason::UnsafeContext), "{svg}");
        }
        assert_eq!(
            outcome("<style><!-- p > a { } --></style><p>{{ u }}</p>"),
            Ok(vec![false])
        );
    }

    #[test]
    fn a_script_that_nests_another_in_an_escaped_section_is_refused() {
        for src in [
            "<script><!--<script></script><p>{{ u }}</p>",
            "<script><!--<script>x</script></script><p>{{ u }}</p>",
        ] {
            assert_eq!(outcome(src), Err(Reason::UnsafeContext), "{src}");
        }
        assert_eq!(
            outcome("<script><!-- x --></script><p>{{ u }}</p>"),
            Ok(vec![false])
        );
    }

    #[test]
    fn cdata_in_svg_and_math_ends_only_at_its_own_end() {
        for src in [
            "<svg><![CDATA[ > <a title=\"]]><b {{ u }}\">",
            "<math><![CDATA[ > <a title=\"]]><b {{ u }}\">",
            "<svg><desc><![CDATA[ > <a title='x]]><b {{ u }}'>",
        ] {
            assert_eq!(outcome(src), Err(Reason::UnsafeContext), "{src}");
        }
        assert_eq!(
            outcome("<svg><![CDATA[ x ]]></svg><p>{{ u }}</p>"),
            Ok(vec![false])
        );
    }

    #[test]
    fn a_comment_ends_where_a_browser_ends_it() {
        // The default scanner reads a comment's content as markup (Outlook's
        // conditional comments), but a browser ends it at `-->`: both
        // readings must be in text there.
        for src in [
            "<!-- > <a title=\"--><b {{ u }}\">",
            "<!-- > <a title='--!><b {{ u }}'>",
            "<!--[if mso]><a title=\"<![endif]--><b {{ u }}\">",
        ] {
            assert_eq!(outcome(src), Err(Reason::UnsafeContext), "{src}");
        }
        for (src, slots) in [
            (
                "<!--[if mso]><v:roundrect href=\"{{ u }}\"></v:roundrect><![endif]-->",
                vec![true],
            ),
            ("<!-- a > b -->{{ u }}", vec![false]),
            ("<!-->{{ u }}", vec![false]),
            ("<!--->{{ u }}", vec![false]),
            ("<!-- --!>{{ u }}", vec![false]),
        ] {
            assert_eq!(outcome(src), Ok(slots), "{src}");
        }
    }

    #[test]
    fn an_end_tag_is_read_to_its_own_gt_past_quoted_values() {
        assert_eq!(
            outcome("</a title=\"> <p title='\"><b {{ u }}'>"),
            Err(Reason::UnsafeContext)
        );
        assert_eq!(outcome("</a title='>'>{{ u }}"), Ok(vec![false]));
    }

    fn strict_events(src: &str) -> Vec<HtmlEvent> {
        let mut scanner = HtmlScanner::strict();
        scanner.feed(src);
        scanner.take_events()
    }

    #[test]
    fn the_default_scanner_reports_nothing_and_skips_comments_to_the_first_gt() {
        let mut scanner = HtmlScanner::default();
        scanner.feed("<p class=x><!-- a > ");
        assert!(scanner.take_events().is_empty());
        assert_eq!(scanner.slot(), Some(false));
        assert_eq!(outcome("<!-- {{ x }} -->"), Err(Reason::UnsafeContext));
    }

    #[test]
    fn a_strict_scanner_reports_start_tags_attributes_and_declarations() {
        assert_eq!(
            strict_events("<A HREF='/x' data-y>t</a title=z><!DOCTYPE html>"),
            vec![
                HtmlEvent::StartTag("a".to_owned()),
                HtmlEvent::Attribute {
                    tag: "a".to_owned(),
                    name: "href".to_owned()
                },
                HtmlEvent::Attribute {
                    tag: "a".to_owned(),
                    name: "data-y".to_owned()
                },
                HtmlEvent::Attribute {
                    tag: "a".to_owned(),
                    name: "title".to_owned()
                },
                HtmlEvent::Declaration,
            ]
        );
    }

    #[test]
    fn a_strict_scanner_reads_comments_to_their_end() {
        let mut scanner = HtmlScanner::strict();
        scanner.feed("<!-- a > <b c=\"");
        assert!(scanner.in_comment());
        assert_eq!(scanner.slot(), Some(false));
        assert!(scanner.take_events().is_empty());
        scanner.feed(" --!><i>");
        assert!(scanner.in_text());
        assert_eq!(
            scanner.take_events(),
            vec![HtmlEvent::StartTag("i".to_owned())]
        );
        for closed in ["<!-->", "<!--->", "<!---->", "<!-- x -- y -->"] {
            let mut scanner = HtmlScanner::strict();
            scanner.feed(closed);
            assert!(scanner.in_text(), "{closed}");
        }
    }

    #[test]
    fn a_strict_scanner_follows_quoted_values() {
        let mut scanner = HtmlScanner::strict();
        scanner.feed("<a href=\"/u/");
        let (attr, first, literal) = scanner.quoted_value().unwrap();
        assert_eq!((attr, literal), ("href", "/u/"));
        scanner.feed("\" title='");
        let (attr, second, literal) = scanner.quoted_value().unwrap();
        assert_eq!((attr, literal), ("title", ""));
        assert_ne!(first, second);
        assert_eq!(scanner.tag(), "a");
    }

    #[test]
    fn addresses_without_a_scheme_or_with_a_safe_one_pass() {
        for ok in [
            "",
            "/a",
            "a/b:c",
            "?q=a:b",
            "#x",
            "https://a",
            "HTTP://a",
            "mailto:a@b",
            "tel:1",
        ] {
            assert!(safe_address(ok), "{ok}");
        }
        for bad in [
            "javascript:alert(1)",
            " JavaScript:x",
            "\tjava:x",
            "data:text/html,x",
            "vbscript:x",
            "file:///etc",
        ] {
            assert!(!safe_address(bad), "{bad}");
        }
    }
}
