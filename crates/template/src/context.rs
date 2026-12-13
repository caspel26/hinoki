//! Where in the html each `{{ path }}` sits: the outputs are classified as
//! the html scanner (`crate::scanner`) reads the literal text around them,
//! following every way through the `{% if %}` and `{% for %}` blocks. An output where escaping is not enough is refused, and an output
//! in a quoted address attribute is marked so that its value, with the
//! literal text around it, is checked when the template is rendered.

use crate::error::{Part, Pos, Problem, Reason};
use crate::lexer::{Path, Tag, Token};
use crate::limits::MAX_DEPTH;
use crate::scanner::{has_control, safe_address, split, HtmlScanner, Need, Reader, SCHEMES};

/// The attributes that load a resource, where a literal `cid:` before a value
/// names an inline image of the message (`<img src="cid:{{ name }}">`). A
/// link or a form (`href`, `action`, `formaction`) never opens a part of the
/// message, so `cid:` stays refused there.
const INLINE_ATTRIBUTES: [&str; 3] = ["src", "background", "poster"];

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
pub struct Address {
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
    /// The address of a value after the literal `prefix`, in an attribute
    /// that `cid:` does not settle (every page attribute).
    pub(crate) fn after(prefix: String) -> Self {
        Self {
            prefix,
            ..Self::default()
        }
    }

    /// Whether `value`, followed by the literal suffix, is a safe address.
    pub fn allows(&self, value: &str) -> bool {
        if self.prefix.is_empty() && self.suffix.is_empty() {
            return self.allows_whole(value);
        }
        if !self.inline && settles_relative(&self.prefix) {
            // A `/`, `?` or `#` before any `:` makes the address relative and
            // closes its scheme, whatever follows: `safe_address` then refuses
            // only a control character.
            return !has_control(&self.prefix) && !has_control(value) && !has_control(&self.suffix);
        }
        let mut full = String::with_capacity(self.prefix.len() + value.len() + self.suffix.len());
        full.push_str(&self.prefix);
        full.push_str(value);
        full.push_str(&self.suffix);
        self.allows_whole(&full)
    }

    /// Whether `full`, the whole attribute value, is a safe address.
    fn allows_whole(&self, full: &str) -> bool {
        if self.inline {
            return !full.chars().any(char::is_control);
        }
        safe_address(full) && (!self.open || closes_scheme(full))
    }
}

/// Whether `prefix`, read from its first non-blank character, holds `/`, `?`
/// or `#` before any `:`.
fn settles_relative(prefix: &str) -> bool {
    prefix
        .trim_start()
        .chars()
        .find(|ch| matches!(ch, '/' | '?' | '#' | ':'))
        .is_some_and(|ch| ch != ':')
}

/// The literal text before a value, as the url parser reads it: a browser
/// drops tabs and line breaks anywhere in an address.
pub(crate) fn literal_prefix(text: &str) -> String {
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
/// loads a resource (`INLINE_ATTRIBUTES`) when `cid` allows it (mail only).
pub(crate) fn literal_prefix_allowed(prefix: &str, attr: &str, cid: bool) -> Option<bool> {
    let text = prefix.trim_start();
    for (at, ch) in text.char_indices() {
        match ch {
            '/' | '?' | '#' => return Some(false),
            '&' => return None,
            ':' => return settled_scheme(&text[..at], attr, cid),
            _ => {}
        }
    }
    Some(false)
}

fn settled_scheme(scheme: &str, attr: &str, cid: bool) -> Option<bool> {
    if cid && scheme.eq_ignore_ascii_case("cid") && INLINE_ATTRIBUTES.contains(&attr) {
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

/// The address value placed last (`index` names where its address is kept),
/// while the literal text after it is read.
pub(crate) struct Follow {
    pub(crate) index: usize,
    pub(crate) value: u32,
}

/// The address of the output token at `index`, if it is one.
fn output_address(found: &mut [Token], index: usize) -> Option<&mut Address> {
    match found.get_mut(index) {
        Some(Token::Output {
            url: Some(address), ..
        }) => Some(address),
        _ => None,
    }
}

impl Follow {
    /// Reads the literal character after the value into its `address`;
    /// `None` once the value's attribute ends or its scheme is settled.
    pub(crate) fn read(
        self,
        scanner: &HtmlScanner,
        address: Option<&mut Address>,
        ch: char,
    ) -> Option<Self> {
        let same = scanner
            .quoted_value()
            .is_some_and(|(_, value, _)| value == self.value);
        let address = address.filter(|_| same)?;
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
    pub(crate) fn leave_open(address: Option<&mut Address>) {
        if let Some(address) = address {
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
    let inline = literal_prefix_allowed(&prefix, attr, true).ok_or_else(refused)?;
    Ok(Some(Address {
        prefix,
        inline,
        ..Address::default()
    }))
}

/// Marks the outputs that sit in an address attribute and refuses those that
/// sit where escaping is not enough.
pub fn classify(tokens: Vec<Token>) -> Result<Vec<Token>, Problem> {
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
                Follow::leave_open(output_address(&mut self.found, open.index));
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
            let found = &mut self.found;
            self.follow = self.follow.take().and_then(|next| {
                let address = output_address(found, next.index);
                next.read(scanner, address, ch)
            });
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::lexer::{tokens, Dialect};
    use crate::scanner::HtmlEvent;

    #[test]
    fn an_address_checks_its_value_with_the_literal_text_around_it() {
        let prefixes = [
            "#i-", "/admin/", " ?q=", "x/y:", "", "java", "https:", "a&b/",
        ];
        let suffixes = ["", "/", "x"];
        let values = [
            "file", "script:x", ":x", "a\tb", "\u{85}x", "", " /x", "ok?a:b",
        ];
        for prefix in prefixes {
            for suffix in suffixes {
                for open in [false, true] {
                    let address = Address {
                        prefix: prefix.to_owned(),
                        suffix: suffix.to_owned(),
                        open,
                        ..Address::default()
                    };
                    for value in values {
                        let full = format!("{prefix}{value}{suffix}");
                        let whole = safe_address(&full) && (!open || closes_scheme(&full));
                        assert_eq!(address.allows(value), whole, "{full:?} open={open}");
                    }
                }
            }
        }
    }

    fn outcome(src: &str) -> Result<Vec<bool>, Reason> {
        let found =
            classify(tokens(src, Dialect::Mail, Part::Html).unwrap()).map_err(|p| p.reason)?;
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
