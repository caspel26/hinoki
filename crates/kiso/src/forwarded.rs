//! The RFC 7239 `Forwarded` header from a trusted proxy.
//!
//! The raw values of every `Forwarded` header line are read as one list, each
//! line parsed on its own so a quoted string never spans two lines. The syntax
//! is strict: a token or quoted-string per value, no blanks around `;` or `=`,
//! and a `for=` or `host=` that carries a port or an IPv6 address is a quoted
//! string. Anything else, from a trusted peer, is an error the caller answers
//! with `400 bad_forwarded`; it is never attributed to the proxy.
//!
//! Selection walks the elements from the right, like an `X-Forwarded-For`
//! chain: the first element whose `for=` is not a trusted proxy address is the
//! one the outermost trusted proxy wrote, and only it supplies the client,
//! scheme and host.

use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};

use crate::hosts::host_name;
use crate::proxy::{Networks, MAX_FORWARDED_HOPS};

/// The `Forwarded` header of a trusted peer is not acceptable.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BadForwarded;

/// What the boundary element names. Each field is `None` when it names nothing.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ForwardedView {
    /// An untrusted client address from `for=`.
    pub client: Option<IpAddr>,
    /// `Some(true)` for `proto=https`, `Some(false)` for `proto=http`.
    pub https: Option<bool>,
    /// The `host=` value, validated like a `Host` header.
    pub host: Option<Vec<u8>>,
}

/// `for=`: an address, or an identifier that is not one (`unknown`, `_hidden`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Node {
    Address(IpAddr),
    Opaque,
}

#[derive(Debug, Default)]
struct Element {
    node: Option<Node>,
    https: Option<bool>,
    host: Option<Vec<u8>>,
}

fn is_tchar(byte: u8) -> bool {
    byte.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(&byte)
}

fn is_blank(byte: u8) -> bool {
    byte == b' ' || byte == b'\t'
}

/// Visible ASCII, space and tab only.
fn clean(raw: &[u8]) -> bool {
    raw.iter()
        .all(|byte| byte.is_ascii_graphic() || is_blank(*byte))
}

/// Split one header line at the commas and semicolons that are not inside a
/// quoted string; `None` for an unterminated quote or a dangling escape.
fn split_unquoted(raw: &[u8], separator: u8) -> Option<Vec<&[u8]>> {
    let mut parts = Vec::new();
    let (mut start, mut quoted, mut escaped) = (0, false, false);
    for (index, &byte) in raw.iter().enumerate() {
        if escaped {
            escaped = false;
        } else if quoted && byte == b'\\' {
            escaped = true;
        } else if byte == b'"' {
            quoted = !quoted;
        } else if byte == separator && !quoted {
            parts.push(&raw[start..index]);
            start = index + 1;
        }
    }
    if quoted || escaped {
        return None;
    }
    parts.push(&raw[start..]);
    Some(parts)
}

/// A token, or a quoted string with its escapes resolved.
fn value_of(raw: &[u8]) -> Option<Vec<u8>> {
    let Some(inner) = raw.strip_prefix(b"\"") else {
        return (!raw.is_empty() && raw.iter().all(|b| is_tchar(*b))).then(|| raw.to_vec());
    };
    let inner = inner.strip_suffix(b"\"")?;
    let mut out = Vec::with_capacity(inner.len());
    let mut bytes = inner.iter();
    while let Some(&byte) = bytes.next() {
        match byte {
            b'\\' => out.push(*bytes.next()?),
            b'"' => return None,
            other => out.push(other),
        }
    }
    Some(out)
}

fn is_obfuscated(text: &str) -> bool {
    text.strip_prefix('_').is_some_and(|rest| {
        !rest.is_empty()
            && rest
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b".-_".contains(&b))
    })
}

fn valid_port(text: &str) -> bool {
    (1..=5).contains(&text.len()) && text.bytes().all(|b| b.is_ascii_digit()) || is_obfuscated(text)
}

/// A node (RFC 7239 section 6): an address with an optional port, `unknown`
/// or an obfuscated identifier.
fn node_of(value: &[u8]) -> Option<Node> {
    let text = std::str::from_utf8(value).ok()?;
    if let Some(rest) = text.strip_prefix('[') {
        let (address, after) = rest.split_once(']')?;
        let ok = after.is_empty() || after.strip_prefix(':').is_some_and(valid_port);
        return ok
            .then(|| address.parse::<Ipv6Addr>().ok())
            .flatten()
            .map(|a| Node::Address(IpAddr::V6(a)));
    }
    let (name, port) = match text.split_once(':') {
        Some((name, port)) => (name, Some(port)),
        None => (text, None),
    };
    if port.is_some_and(|port| !valid_port(port)) {
        return None;
    }
    if name.eq_ignore_ascii_case("unknown") || is_obfuscated(name) {
        return Some(Node::Opaque);
    }
    name.parse::<Ipv4Addr>()
        .ok()
        .map(|a| Node::Address(IpAddr::V4(a)))
}

fn proto_of(value: &[u8]) -> Option<bool> {
    if value.eq_ignore_ascii_case(b"https") {
        Some(true)
    } else if value.eq_ignore_ascii_case(b"http") {
        Some(false)
    } else {
        None
    }
}

fn host_of(value: Vec<u8>) -> Option<Vec<u8>> {
    (value.iter().all(u8::is_ascii_graphic) && host_name(&value).is_some()).then_some(value)
}

/// The most parameters one element may carry; a longer element is an error, so
/// the work per element stays bounded however long the header is.
pub const MAX_ELEMENT_PARAMETERS: usize = 16;

/// The parameters an element may name at most once (RFC 7239 section 4),
/// as the bit each owns in a `u8`. An extension parameter may repeat: it is
/// syntax-checked, ignored and counted against `MAX_ELEMENT_PARAMETERS`.
fn known_bit(name: &[u8]) -> u8 {
    match name {
        b"for" => 1,
        b"by" => 2,
        b"proto" => 4,
        b"host" => 8,
        _ => 0,
    }
}

/// One `name=value` pair into the element; a known name seen twice, a value
/// that is not valid for its name, or no `=` is an error. `by` and extension
/// parameters are syntax-checked and ignored.
fn apply_pair(element: &mut Element, seen: &mut u8, pair: &[u8]) -> Option<()> {
    let at = pair.iter().position(|b| *b == b'=')?;
    let name = &pair[..at];
    if name.is_empty() || !name.iter().all(|b| is_tchar(*b)) {
        return None;
    }
    let name = name.to_ascii_lowercase();
    let bit = known_bit(&name);
    if *seen & bit != 0 {
        return None;
    }
    let value = value_of(&pair[at + 1..])?;
    match name.as_slice() {
        b"for" => element.node = Some(node_of(&value)?),
        b"proto" => element.https = Some(proto_of(&value)?),
        b"host" => element.host = Some(host_of(value)?),
        _ => {}
    }
    *seen |= bit;
    Some(())
}

fn element_of(raw: &[u8]) -> Option<Element> {
    let mut element = Element::default();
    let mut seen = 0u8;
    let mut count = 0;
    for pair in split_unquoted(raw, b';')? {
        if pair.is_empty() {
            continue;
        }
        count += 1;
        if count > MAX_ELEMENT_PARAMETERS {
            return None;
        }
        apply_pair(&mut element, &mut seen, pair)?;
    }
    Some(element)
}

/// Every element of every header line, in order. Empty list elements (a stray
/// comma) are ignored; no element at all, an over-long list or any syntax error
/// is `None`.
fn elements_of(values: &[&[u8]]) -> Option<Vec<Element>> {
    let mut elements = Vec::new();
    for raw in values {
        if !clean(raw) {
            return None;
        }
        for part in split_unquoted(raw, b',')? {
            let part = part.trim_ascii();
            if part.is_empty() {
                continue;
            }
            if elements.len() == MAX_FORWARDED_HOPS {
                return None;
            }
            elements.push(element_of(part)?);
        }
    }
    (!elements.is_empty()).then_some(elements)
}

/// The element the outermost trusted proxy wrote: walk left from the last
/// element while its `for=` is a trusted address.
fn boundary<'a>(elements: &'a [Element], networks: &Networks) -> &'a Element {
    let trusted = |element: &Element| matches!(element.node, Some(Node::Address(address)) if networks.contains_hop(address));
    elements
        .iter()
        .rev()
        .find(|element| !trusted(element))
        .unwrap_or(&elements[0])
}

/// The client, scheme and host a trusted peer forwards in `values`, the raw
/// `Forwarded` header lines (none: nothing is forwarded).
pub fn forwarded_view(
    values: &[&[u8]],
    networks: &Networks,
) -> Result<ForwardedView, BadForwarded> {
    if values.is_empty() {
        return Ok(ForwardedView::default());
    }
    let elements = elements_of(values).ok_or(BadForwarded)?;
    let element = boundary(&elements, networks);
    let client = match element.node {
        Some(Node::Address(address)) if !networks.contains_hop(address) => {
            Some(address.to_canonical())
        }
        _ => None,
    };
    Ok(ForwardedView {
        client,
        https: element.https,
        host: element.host.clone(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn nets() -> Networks {
        Networks::parse(&["10.0.0.0/8"]).unwrap()
    }

    fn view(lines: &[&str]) -> Result<ForwardedView, BadForwarded> {
        let raw: Vec<&[u8]> = lines.iter().map(|l| l.as_bytes()).collect();
        forwarded_view(&raw, &nets())
    }

    fn client(text: &str) -> Option<IpAddr> {
        Some(text.parse().unwrap())
    }

    #[test]
    fn one_element_gives_client_scheme_and_host() {
        let got = view(&["for=192.0.2.60;proto=HTTPS;host=App.Example.com"]).unwrap();
        assert_eq!(got.client, client("192.0.2.60"));
        assert_eq!(got.https, Some(true));
        assert_eq!(got.host.as_deref(), Some(&b"App.Example.com"[..]));
    }

    #[test]
    fn no_header_forwards_nothing() {
        assert_eq!(view(&[]), Ok(ForwardedView::default()));
    }

    #[test]
    fn names_are_case_insensitive_and_extensions_ignored() {
        let got = view(&["FOR=192.0.2.60;By=\"[2001:db8::1]\";x-extra=1;PROTO=http"]).unwrap();
        assert_eq!(got.client, client("192.0.2.60"));
        assert_eq!(got.https, Some(false));
    }

    #[test]
    fn empty_pairs_and_stray_commas_are_allowed() {
        let got = view(&[",, for=192.0.2.60;;proto=https;,"]).unwrap();
        assert_eq!(got.https, Some(true));
    }

    #[test]
    fn quoted_forms_of_for() {
        let v4 = view(&["for=\"192.0.2.60:8080\""]).unwrap();
        assert_eq!(v4.client, client("192.0.2.60"));
        let v6 = view(&["for=\"[2001:db8::1]:4711\""]).unwrap();
        assert_eq!(v6.client, client("2001:db8::1"));
        let bare = view(&["for=\"[2001:db8::1]\""]).unwrap();
        assert_eq!(bare.client, client("2001:db8::1"));
        let obfuscated_port = view(&["for=\"192.0.2.60:_p1\""]).unwrap();
        assert_eq!(obfuscated_port.client, client("192.0.2.60"));
    }

    #[test]
    fn unquoted_for_with_a_port_or_ipv6_is_refused() {
        assert_eq!(view(&["for=192.0.2.60:8080"]), Err(BadForwarded));
        assert_eq!(view(&["for=[2001:db8::1]"]), Err(BadForwarded));
        assert_eq!(view(&["for=2001:db8::1"]), Err(BadForwarded));
        assert_eq!(view(&["host=app.example.com:8443"]), Err(BadForwarded));
    }

    #[test]
    fn opaque_nodes_name_no_client() {
        for text in ["for=unknown", "for=_hidden", "for=\"_h:_p\"", "for=UNKNOWN"] {
            let got = view(&[&format!("{text};proto=https")]).unwrap();
            assert_eq!(got.client, None, "{text}");
            assert_eq!(got.https, Some(true));
        }
    }

    #[test]
    fn bad_for_values_are_refused() {
        for text in [
            "for=foo",
            "for=\"192.0.2.60:\"",
            "for=\"192.0.2.60:123456\"",
            "for=\"[::1\"",
            "for=300.1.1.1",
            "for=\"[fe80::1%eth0]\"",
            "for=_",
            "for=",
        ] {
            assert_eq!(view(&[text]), Err(BadForwarded), "{text}");
        }
    }

    #[test]
    fn proto_must_be_http_or_https() {
        assert_eq!(view(&["proto=ftp"]), Err(BadForwarded));
        assert_eq!(view(&["proto=\"\""]), Err(BadForwarded));
    }

    #[test]
    fn host_is_validated_like_host() {
        let got = view(&["host=\"app.example.com:8443\""]).unwrap();
        assert_eq!(got.host.as_deref(), Some(&b"app.example.com:8443"[..]));
        let v6 = view(&["host=\"[::1]:8443\""]).unwrap();
        assert_eq!(v6.host.as_deref(), Some(&b"[::1]:8443"[..]));
        for text in ["host=\"a b\"", "host=\"\"", "host=\"a,b\"", "host=\"a/b\""] {
            assert_eq!(view(&[text]), Err(BadForwarded), "{text}");
        }
    }

    #[test]
    fn quoted_strings_keep_separators_and_escapes() {
        let got = view(&["host=\"a.example;b\"x"]);
        assert_eq!(got, Err(BadForwarded));
        let got = view(&["for=192.0.2.60;by=\"a,b;c\\\"d\";proto=https"]).unwrap();
        assert_eq!(got.https, Some(true));
        assert_eq!(view(&["by=\"a\\"]), Err(BadForwarded));
    }

    #[test]
    fn syntax_errors_are_refused() {
        for text in [
            "for=192.0.2.60;proto=https;for=192.0.2.61",
            "for=\"192.0.2.60",
            "for",
            "=value",
            "for=192.0.2.60; proto=https",
            "for = 192.0.2.60",
            "for=a b",
            "",
            " , ,",
            "for=192.0.2.60\u{e9}",
            "for=192.0.2.60\x01",
        ] {
            assert_eq!(view(&[text]), Err(BadForwarded), "{text:?}");
        }
        assert_eq!(
            forwarded_view(&[b"for=1.1.1.1\x7f"], &nets()),
            Err(BadForwarded)
        );
    }

    #[test]
    fn an_element_is_capped_at_sixteen_parameters() {
        let params = |n: usize| {
            (0..n)
                .map(|i| format!("a{i}=1"))
                .collect::<Vec<_>>()
                .join(";")
        };
        assert!(view(&[&format!("for=192.0.2.60;{}", params(15))]).is_ok());
        assert_eq!(
            view(&[&format!("for=192.0.2.60;{}", params(16))]),
            Err(BadForwarded)
        );
        // the 30 KB shape: thousands of distinct names in one element
        assert_eq!(view(&[&params(4000)]), Err(BadForwarded));
    }

    #[test]
    fn extension_parameters_may_repeat_but_known_ones_may_not() {
        assert!(view(&["for=192.0.2.60;x=1;x=2"]).is_ok());
        assert_eq!(view(&["by=a;by=b"]), Err(BadForwarded));
        assert_eq!(view(&["host=a.example;HOST=b.example"]), Err(BadForwarded));
    }

    #[test]
    fn an_ipv4_mapped_hop_is_its_ipv4_address() {
        let got = view(&["for=192.0.2.60, for=\"[::ffff:10.0.0.9]\", for=10.0.0.5"]).unwrap();
        assert_eq!(got.client, client("192.0.2.60"));
        let got = view(&["for=\"[::ffff:192.0.2.60]\""]).unwrap();
        assert_eq!(got.client, client("192.0.2.60"));
    }

    #[test]
    fn a_quoted_string_does_not_span_two_headers() {
        assert_eq!(
            view(&["for=192.0.2.60;by=\"a", "b\";proto=https"]),
            Err(BadForwarded)
        );
    }

    #[test]
    fn repeated_headers_form_one_list() {
        let got = view(&[
            "for=192.0.2.60;proto=https;host=app.example.com",
            "for=10.0.0.5",
        ])
        .unwrap();
        assert_eq!(got.client, client("192.0.2.60"));
        assert_eq!(got.https, Some(true));
        assert_eq!(got.host.as_deref(), Some(&b"app.example.com"[..]));
    }

    #[test]
    fn the_list_is_bounded() {
        let ok = vec!["for=192.0.2.60"; 32].join(",");
        assert!(view(&[&ok]).is_ok());
        let too_many = vec!["for=192.0.2.60"; 33].join(",");
        assert_eq!(view(&[&too_many]), Err(BadForwarded));
    }

    #[test]
    fn a_forged_element_left_of_an_untrusted_for_is_never_used() {
        let got = view(&[
            "for=6.6.6.6;host=evil.example;proto=http, for=192.0.2.60;proto=https;host=app.example.com, for=10.0.0.5",
        ])
        .unwrap();
        assert_eq!(got.client, client("192.0.2.60"));
        assert_eq!(got.https, Some(true));
        assert_eq!(got.host.as_deref(), Some(&b"app.example.com"[..]));
    }

    #[test]
    fn two_trusted_hops_are_walked() {
        let got =
            view(&["for=192.0.2.60;proto=https, for=10.0.0.9;proto=http, for=10.0.0.5"]).unwrap();
        assert_eq!(got.client, client("192.0.2.60"));
        assert_eq!(got.https, Some(true));
    }

    #[test]
    fn an_all_trusted_chain_keeps_the_socket_client() {
        let got = view(&["for=10.0.0.9;proto=https, for=10.0.0.5"]).unwrap();
        assert_eq!(got.client, None);
        assert_eq!(got.https, Some(true));
    }

    #[test]
    fn the_boundary_without_host_gives_none() {
        let got = view(&["host=evil.example, for=192.0.2.60;proto=https, for=10.0.0.5"]).unwrap();
        assert_eq!(got.host, None);
    }

    #[test]
    fn an_opaque_hop_stops_the_walk() {
        let got =
            view(&["for=192.0.2.60;proto=http, for=unknown;proto=https;host=app.example.com"])
                .unwrap();
        assert_eq!(got.client, None);
        assert_eq!(got.https, Some(true));
    }
}
