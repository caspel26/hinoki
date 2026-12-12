//! The html check of page templates (design §9.3): the control-flow rule that
//! landed for mail, applied to the page dialect's blocks, and the page
//! profiles' address rule.
//!
//! - Every branch of an `if` (a missing `else` is the empty branch), the body
//!   of a `for` and its `empty` branch start where the block opens and must
//!   end in the same scanner state. This is stricter than mail, which only
//!   requires the ways through a block to agree with each other: the design
//!   says each branch "must end in the scanner state it started in", and that
//!   is the safer reading.
//! - A block tag may sit in text, a comment or raw text, in a start tag
//!   between whole attributes, or in a quoted value that is not an address,
//!   an event handler or a style; anywhere else it is refused at the tag.
//! - A value in one of the 19 address attributes is checked with the literal
//!   text before it and after it (up to the first `/`, `?` or `#`) when it is
//!   rendered, and replaced by `about:invalid` when the result is not safe
//!   (`url_or_invalid`). A literal prefix that already gives another scheme,
//!   or a character reference before the scheme is settled, is refused here.
//!   `cid:` is a mail scheme: in a page it is refused like any other.
//! - Values are refused where escaping is not enough, and in `style`,
//!   `srcset`, `imagesrcset`, `srcdoc`, `ping` and `xml:base`, whose value no
//!   check reads (the attributes `UiTemplate` refuses values in).
//! - A template ends in text.

use crate::context::{literal_prefix, literal_prefix_allowed, Address, Follow};
use crate::error::Pos;
use crate::page::error::{Code, Issue, Issues};
use crate::page::parser::{Branch, Node, Read, Slot};
use crate::scanner::{HtmlScanner, Need, Reader};

/// What an address value that is not safe is replaced by.
pub const INVALID_URL: &str = "about:invalid";

/// Attributes no value may go into: CSS, lists of addresses, inline
/// documents and the base of relative addresses.
const VALUE_REFUSED: [&str; 6] = [
    "style",
    "srcset",
    "imagesrcset",
    "srcdoc",
    "ping",
    "xml:base",
];

/// The value to write for an address value: itself when, with the literal
/// text around it, it is a safe address, else `INVALID_URL`.
pub fn url_or_invalid<'a>(address: &Address, value: &'a str) -> &'a str {
    if address.allows(value) {
        value
    } else {
        INVALID_URL
    }
}

/// What a run of sibling nodes remembers: the address value whose literal
/// suffix is being read, and the quoted value that held the last value with
/// how much of its literal text was read then.
#[derive(Default)]
struct Run {
    follow: Option<Follow>,
    last: Option<(u32, usize)>,
}

/// The address of the value at `index`, if it is an address value.
fn address_of(nodes: &mut [Node], index: usize) -> Option<&mut Address> {
    match nodes.get_mut(index) {
        Some(Node::Output(Read {
            slot: Some(Slot::Url(address)),
            ..
        })) => Some(address),
        _ => None,
    }
}

/// How a way through a block is named in a message, and whether it is a
/// loop body, which may run again after it ends.
struct Way {
    opener: &'static str,
    part: &'static str,
    looped: bool,
}

const IF_BRANCH: Way = Way {
    opener: "{% if %}",
    part: "{% if %} branch",
    looped: false,
};
const FOR_BODY: Way = Way {
    opener: "{% for %}",
    part: "{% for %} body",
    looped: true,
};
const EMPTY_BRANCH: Way = Way {
    opener: "{% for %}",
    part: "{% empty %} branch",
    looped: false,
};

struct Check<'a> {
    issues: &'a mut Issues,
}

impl Check<'_> {
    fn issue(&mut self, code: Code, at: Pos, message: String) {
        self.issues.push(Issue::new(code, Some(at), message));
    }

    fn list(&mut self, nodes: &mut [Node], mut reader: Reader) -> Reader {
        let mut run = Run::default();
        for index in 0..nodes.len() {
            let (before, rest) = nodes.split_at_mut(index);
            let node = &mut rest[0];
            if !matches!(node, Node::Text(_)) {
                if let Some(open) = run.follow.take() {
                    Follow::leave_open(address_of(before, open.index));
                }
            }
            reader = match node {
                Node::Text(text) => self.text(text, reader, &mut run, before),
                Node::Output(read) => {
                    self.output(read, &reader, &mut run, index);
                    reader
                }
                Node::If { branches, end } => {
                    run.last = None;
                    self.branches(branches, *end, reader)
                }
                Node::For {
                    body,
                    empty,
                    at,
                    end,
                    ..
                } => {
                    run.last = None;
                    self.looped(body, empty, (*at, *end), reader)
                }
            };
        }
        reader
    }

    fn text(
        &mut self,
        text: &str,
        mut reader: Reader,
        run: &mut Run,
        before: &mut [Node],
    ) -> Reader {
        for ch in text.chars() {
            self.read_char(&mut reader, ch);
            run.follow = run.follow.take().and_then(|next| {
                let address = address_of(before, next.index);
                next.read(&reader.scanner, address, ch)
            });
        }
        // The element and attribute events are the profiles' (a later step).
        reader.scanner.take_events();
        reader
    }

    /// Reads one literal character; a character that breaks the name a block
    /// tag ended is refused at that block tag, and reading goes on.
    fn read_char(&mut self, reader: &mut Reader, ch: char) {
        let Err(problem) = reader.read(ch) else {
            return;
        };
        if let Some(at) = problem.at {
            self.issue(
                Code::SplitName,
                at,
                "the text after this block tag continues the tag or attribute name it ended; \
                 put a blank, / or > right after the block tag, and no = after it"
                    .to_owned(),
            );
        }
        reader.need = None;
        // Nothing is needed any more, so this reads the character.
        let _ = reader.read(ch);
    }

    fn output(&mut self, read: &mut Read, reader: &Reader, run: &mut Run, index: usize) {
        let scanner = &reader.scanner;
        let slot = self.slot(read, scanner, run);
        let quoted = scanner.quoted_value();
        run.last = quoted.map(|(_, value, literal)| (value, literal.len()));
        if matches!(slot, Some(Slot::Url(_))) {
            run.follow = quoted.map(|(_, value, _)| Follow { index, value });
        }
        read.slot = slot;
    }

    fn slot(&mut self, read: &Read, scanner: &HtmlScanner, run: &Run) -> Option<Slot> {
        let shown = format!("{{{{ {} }}}}", read.path.text());
        if scanner.slot().is_none() {
            let message = format!(
                "{shown} is refused {}: escaping is not enough there",
                scanner.describe()
            );
            self.issue(Code::UnsafeContext, read.at, message);
            return None;
        }
        let Some((attr, value, literal)) = scanner.quoted_value() else {
            return Some(if scanner.in_text() {
                Slot::Text
            } else {
                Slot::Escaped
            });
        };
        if VALUE_REFUSED.contains(&attr) {
            let message = format!(
                "{shown}: a value in a {attr} attribute is refused; no check can read it there"
            );
            self.issue(Code::ValueRefused, read.at, message);
            return None;
        }
        if !scanner.address_attributes().contains(&attr) {
            return Some(Slot::Escaped);
        }
        let since = run
            .last
            .filter(|(previous, _)| *previous == value)
            .map_or(0, |(_, read)| read);
        let prefix = literal_prefix(literal.get(since..).unwrap_or_default());
        if literal_prefix_allowed(&prefix, attr, false).is_some() {
            return Some(Slot::Url(Address::after(prefix)));
        }
        let message = unsafe_prefix(&shown, attr, &prefix);
        self.issue(Code::UnsafeUrl, read.at, message);
        None
    }

    /// Checks where a block tag sits; false (with a problem) when it may not.
    fn at_block(&mut self, reader: &mut Reader, tag: &str, at: Pos) -> bool {
        let quoted = reader
            .scanner
            .quoted_value()
            .map(|(attr, _, _)| attr.to_owned());
        let place = reader.scanner.describe();
        let addresses = reader.scanner.address_attributes();
        if reader.at_block(at).is_ok() {
            return true;
        }
        let message = match quoted {
            Some(attr) if addresses.contains(&attr.as_str()) => format!(
                "{tag} is refused inside the value of {attr}: a block tag in an address could \
                 build its scheme; build the address in Python"
            ),
            Some(attr) => format!(
                "{tag} is refused inside the value of {attr}: a block tag may sit in a quoted \
                 value only when it is not an address, an event handler or a style"
            ),
            None => format!(
                "{tag} is refused {place}: a block tag sits in text, between whole attributes \
                 or inside a quoted value"
            ),
        };
        self.issue(Code::MisplacedBlock, at, message);
        false
    }

    /// Joins one way through a block, which must end where the block started.
    fn join(&mut self, joined: Reader, way: Reader, start: &Reader, how: &Way, at: Pos) -> Reader {
        // A loop body that ends needing more than its start (the end of a name
        // a block tag cut) would leave the next run to continue that name.
        let needs_more = how.looped && !Need::covers(start.need, way.need);
        if needs_more || !way.scanner.same_spot(&start.scanner) {
            let message = format!(
                "this {} ends {}, but the {} started {}; each branch must end where it started",
                how.part,
                way.scanner.describe(),
                how.opener,
                start.scanner.describe()
            );
            self.issue(Code::SplitBranch, at, message);
            return joined;
        }
        joined.merge(way, at).unwrap_or_else(|_| start.clone())
    }

    fn branches(&mut self, branches: &mut [Branch], end: Pos, mut start: Reader) -> Reader {
        let Some(first) = branches.first() else {
            return start;
        };
        if !self.at_block(&mut start, "{% if %}", first.at) {
            return start;
        }
        let mut joined = start.clone();
        let count = branches.len();
        for index in 0..count {
            let (closer, at) = match branches.get(index + 1) {
                Some(next) if next.test.is_some() => ("{% elif %}", next.at),
                Some(next) => ("{% else %}", next.at),
                None => ("{% endif %}", end),
            };
            let mut way = self.list(&mut branches[index].nodes, start.clone());
            if self.at_block(&mut way, closer, at) {
                joined = self.join(joined, way, &start, &IF_BRANCH, at);
            }
        }
        joined
    }

    /// A `for`: its body may run any number of times and its `empty` branch
    /// runs instead, so both start and end where the `for` opens.
    fn looped(
        &mut self,
        body: &mut [Node],
        empty: &mut Option<(Pos, Vec<Node>)>,
        (at, end): (Pos, Pos),
        mut start: Reader,
    ) -> Reader {
        if !self.at_block(&mut start, "{% for %}", at) {
            return start;
        }
        let (closer, body_end) = match empty {
            Some((empty_at, _)) => ("{% empty %}", *empty_at),
            None => ("{% endfor %}", end),
        };
        let mut joined = start.clone();
        let mut way = self.list(body, start.clone());
        if self.at_block(&mut way, closer, body_end) {
            joined = self.join(joined, way, &start, &FOR_BODY, body_end);
        }
        if let Some((_, nodes)) = empty {
            let mut way = self.list(nodes, start.clone());
            if self.at_block(&mut way, "{% endfor %}", end) {
                joined = self.join(joined, way, &start, &EMPTY_BRANCH, end);
            }
        }
        joined
    }
}

/// Why a literal prefix is refused before a value in an address attribute:
/// it settles a scheme that is not allowed, or holds a character reference
/// before the scheme is settled.
fn unsafe_prefix(shown: &str, attr: &str, prefix: &str) -> String {
    let stop = prefix.trim_start().chars().find(|ch| "/?#&:".contains(*ch));
    if stop == Some('&') {
        return format!(
            "{shown} is refused in {attr}: a character reference (&) before the address's \
             scheme could hide a colon; write the characters themselves"
        );
    }
    format!(
        "{shown} is refused in {attr}: the literal text before it gives a scheme that is not \
         http, https, mailto or tel"
    )
}

/// Checks where every value and block tag of a page template sits, records
/// each value's slot, and checks that the template ends in text (`end` is
/// the position after its last character).
pub fn check(nodes: &mut [Node], end: Pos, issues: &mut Issues) {
    let mut check = Check { issues };
    let reader = check.list(nodes, Reader::page());
    if reader.scanner.in_text() && reader.scanner.same_spot(&HtmlScanner::page()) {
        return;
    }
    let message = format!(
        "the template ends {}; it must end in text, after its last tag",
        reader.scanner.describe()
    );
    check.issue(Code::EndsOutsideText, end, message);
}
