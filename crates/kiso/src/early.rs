//! Answers produced without Python.
//!
//! Bodies carry the request id, so they are not constant. The Python side
//! renders each once at startup with a sentinel id ([`SENTINEL`]); the crate
//! splits the bytes around every sentinel and splices the real id per request,
//! escaped for the body's content type (a trusted inbound id is client text).

use std::collections::HashMap;

/// Placeholder request id used when the bodies are rendered at startup.
pub const SENTINEL: &str = "0123456789abcdeffedcba9876543210";

/// How often one body may hold the request id: a bound on the work per answer.
pub const MAX_SENTINELS: usize = 64;

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub enum Early {
    UriTooLong,
    HeadersTooLarge,
    NotReady,
    Overloaded,
    NotFound,
    MethodNotAllowed,
    InvalidQuery,
    NotAcceptable,
    /// A missing or repeated `Host` on HTTP/1.1 (RFC 9112 section 3.2).
    BadHost,
    DisallowedHost,
    /// An unacceptable RFC 7239 `Forwarded` header from a trusted proxy.
    BadForwarded,
    CorsOriginDenied,
    /// No credentials on a route that needs them.
    Unauthorized,
    /// Credentials that do not authenticate.
    InvalidCredentials,
    /// An authenticated caller without the route's permissions.
    Forbidden,
    /// A WebSocket upgrade with a missing or malformed key.
    BadUpgrade,
    /// A WebSocket route reached without an upgrade, or with a version other than 13.
    UpgradeRequired,
}

impl Early {
    pub const fn status(&self) -> u16 {
        match self {
            Early::UriTooLong => 414,
            Early::HeadersTooLarge => 431,
            Early::NotReady | Early::Overloaded => 503,
            Early::NotFound => 404,
            Early::MethodNotAllowed => 405,
            Early::InvalidQuery => 400,
            Early::NotAcceptable => 406,
            Early::BadHost => 400,
            Early::DisallowedHost => 400,
            Early::BadForwarded => 400,
            Early::BadUpgrade => 400,
            Early::UpgradeRequired => 426,
            Early::CorsOriginDenied | Early::Forbidden => 403,
            Early::Unauthorized | Early::InvalidCredentials => 401,
        }
    }

    /// Fixed extra headers (`Retry-After` on the 503s, like the Python runtime).
    pub fn headers(&self) -> &'static [(&'static str, &'static str)] {
        match self {
            Early::NotReady | Early::Overloaded => &[("retry-after", "1")],
            Early::UpgradeRequired => &[("upgrade", "websocket"), ("sec-websocket-version", "13")],
            _ => &[],
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum TemplateError {
    /// The rendered body holds the sentinel more than [`MAX_SENTINELS`] times.
    Sentinel(usize),
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}

/// A body template: static bytes or the bytes around each request id.
#[derive(Debug, Clone, PartialEq, Eq)]
enum Template {
    Static(Vec<u8>),
    /// The bytes between the sentinels: n sentinels, n + 1 parts.
    Spliced(Vec<Vec<u8>>),
}

impl Template {
    fn split(rendered: &[u8]) -> Result<Self, TemplateError> {
        let needle = SENTINEL.as_bytes();
        let mut parts = Vec::new();
        let mut remaining = rendered;
        while let Some(at) = find(remaining, needle) {
            parts.push(remaining[..at].to_vec());
            remaining = &remaining[at + needle.len()..];
        }
        match parts.len() {
            0 => Ok(Self::Static(rendered.to_vec())),
            found if found > MAX_SENTINELS => Err(TemplateError::Sentinel(found)),
            _ => {
                parts.push(remaining.to_vec());
                Ok(Self::Spliced(parts))
            }
        }
    }

    fn fill(&self, request_id: &str, escaping: Escaping) -> Vec<u8> {
        let parts = match self {
            Self::Static(bytes) => return bytes.clone(),
            Self::Spliced(parts) => parts,
        };
        let fixed: usize = parts.iter().map(Vec::len).sum();
        let mut body = Vec::with_capacity(fixed + (parts.len() - 1) * request_id.len());
        for (index, part) in parts.iter().enumerate() {
            if index > 0 {
                escaping.push(&mut body, request_id);
            }
            body.extend_from_slice(part);
        }
        body
    }
}

/// How a request id is written into a body.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Escaping {
    /// Inside a JSON string.
    Json,
    /// As HTML or XML text and quoted attributes: the choice for any other type.
    Markup,
}

impl Escaping {
    /// JSON when every `Content-Type` among `headers` is JSON, also when there
    /// is none: the answer is then sent as `application/json`.
    fn of(headers: &[(Vec<u8>, Vec<u8>)]) -> Self {
        let json = headers
            .iter()
            .filter(|(name, _)| name.eq_ignore_ascii_case(b"content-type"))
            .all(|(_, value)| is_json(value));
        if json {
            Self::Json
        } else {
            Self::Markup
        }
    }

    fn push(self, body: &mut Vec<u8>, request_id: &str) {
        for byte in request_id.bytes() {
            match (self, byte) {
                (Self::Json, b'"' | b'\\') => body.extend_from_slice(&[b'\\', byte]),
                (Self::Markup, b'&') => body.extend_from_slice(b"&amp;"),
                (Self::Markup, b'<') => body.extend_from_slice(b"&lt;"),
                (Self::Markup, b'>') => body.extend_from_slice(b"&gt;"),
                (Self::Markup, b'"') => body.extend_from_slice(b"&quot;"),
                (Self::Markup, b'\'') => body.extend_from_slice(b"&#x27;"),
                _ => body.push(byte),
            }
        }
    }
}

/// `application/json` or a `+json` type, whatever its parameters.
fn is_json(content_type: &[u8]) -> bool {
    let essence = content_type
        .split(|byte| *byte == b';')
        .next()
        .unwrap_or_default()
        .trim_ascii()
        .to_ascii_lowercase();
    essence == b"application/json" || essence.ends_with(b"+json")
}

fn fill_header(value: &[u8], request_id: &str) -> Vec<u8> {
    let mut result = Vec::new();
    let mut remaining = value;
    while let Some(at) = find(remaining, SENTINEL.as_bytes()) {
        result.extend_from_slice(&remaining[..at]);
        result.extend_from_slice(request_id.as_bytes());
        remaining = &remaining[at + SENTINEL.len()..];
    }
    result.extend_from_slice(remaining);
    result
}

/// Custom status, headers and body template for one early answer.
#[derive(Debug, Clone, PartialEq, Eq)]
struct Entry {
    status: u16,
    headers: Vec<(Vec<u8>, Vec<u8>)>,
    template: Template,
    escaping: Escaping,
}

/// `(kind, status, body, headers)` specification for an early answer.
pub type EarlySpec = (Early, u16, Vec<u8>, Vec<(Vec<u8>, Vec<u8>)>);

/// The templates of every early answer, built once at startup.
#[derive(Debug, Default)]
pub struct EarlyBodies {
    templates: HashMap<Early, Entry>,
}

impl EarlyBodies {
    /// `rendered` maps each kind to the Python-rendered JSON body (with optional
    /// sentinel ids). A body with more than [`MAX_SENTINELS`] is an error.
    pub fn new(rendered: &[(Early, Vec<u8>)]) -> Result<Self, TemplateError> {
        let mut bodies = Self::default();
        for (kind, body) in rendered {
            bodies.templates.insert(
                kind.clone(),
                Entry {
                    status: kind.status(),
                    headers: vec![(b"content-type".to_vec(), b"application/json".to_vec())],
                    template: Template::split(body)?,
                    escaping: Escaping::Json,
                },
            );
        }
        Ok(bodies)
    }

    /// Build from explicit `(kind, status, body, headers)` tuples produced by Python.
    pub fn from_specs(specs: Vec<EarlySpec>) -> Result<Self, TemplateError> {
        let mut bodies = Self::default();
        for (kind, status, body, headers) in specs {
            bodies.templates.insert(
                kind,
                Entry {
                    status,
                    escaping: Escaping::of(&headers),
                    headers,
                    template: Template::split(&body)?,
                },
            );
        }
        Ok(bodies)
    }

    /// The body for `kind` with `request_id` spliced in; `None` when no template
    /// was registered for it.
    pub fn render(&self, kind: &Early, request_id: &str) -> Option<Vec<u8>> {
        self.templates
            .get(kind)
            .map(|e| e.template.fill(request_id, e.escaping))
    }

    /// The status, headers and rendered body for `kind`.
    #[allow(clippy::type_complexity)]
    pub fn render_spec(
        &self,
        kind: &Early,
        request_id: &str,
    ) -> Option<(u16, Vec<(Vec<u8>, Vec<u8>)>, Vec<u8>)> {
        self.templates.get(kind).map(|e| {
            (
                e.status,
                e.headers
                    .iter()
                    .map(|(name, value)| (name.clone(), fill_header(value, request_id)))
                    .collect(),
                e.template.fill(request_id, e.escaping),
            )
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn body(error: &str) -> Vec<u8> {
        format!("{{\"error\": \"{error}\", \"request_id\": \"{SENTINEL}\"}}").into_bytes()
    }

    #[test]
    fn fills_header_ids_without_json_escaping() {
        let bodies = EarlyBodies::from_specs(vec![(
            Early::NotReady,
            503,
            body("not_ready"),
            vec![(
                b"x-correlation".to_vec(),
                format!("id={SENTINEL}/{SENTINEL}").into_bytes(),
            )],
        )])
        .unwrap();
        let (_, headers, rendered) = bodies.render_spec(&Early::NotReady, "a\"b").unwrap();
        assert_eq!(headers[0].1, b"id=a\"b/a\"b");
        assert!(String::from_utf8(rendered).unwrap().contains("a\\\"b"));
    }

    #[test]
    fn splices_the_request_id() {
        let bodies = EarlyBodies::new(&[(Early::UriTooLong, body("uri_too_long"))]).unwrap();
        let out = bodies.render(&Early::UriTooLong, "abcd").unwrap();
        assert_eq!(
            out,
            b"{\"error\": \"uri_too_long\", \"request_id\": \"abcd\"}"
        );
    }

    #[test]
    fn escapes_quotes_and_backslashes_in_the_id() {
        let bodies = EarlyBodies::new(&[(Early::NotFound, body("not_found"))]).unwrap();
        let out = bodies.render(&Early::NotFound, "a\"}\\").unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.ends_with(r#""request_id": "a\"}\\"}"#), "{text}");
    }

    #[test]
    fn distinct_kinds_with_one_status_stay_apart() {
        let bodies = EarlyBodies::new(&[
            (Early::NotReady, body("not_ready")),
            (Early::Overloaded, body("overloaded")),
        ])
        .unwrap();
        let ready = bodies.render(&Early::NotReady, "x").unwrap();
        let busy = bodies.render(&Early::Overloaded, "x").unwrap();
        assert!(String::from_utf8(ready).unwrap().contains("not_ready"));
        assert!(String::from_utf8(busy).unwrap().contains("overloaded"));
    }

    fn filled(content_types: &[&str], request_id: &str) -> String {
        let headers = content_types
            .iter()
            .map(|value| (b"Content-Type".to_vec(), value.as_bytes().to_vec()))
            .collect();
        let template = format!("[{SENTINEL}|{SENTINEL}]").into_bytes();
        let bodies =
            EarlyBodies::from_specs(vec![(Early::NotFound, 404, template, headers)]).unwrap();
        let (_, _, out) = bodies.render_spec(&Early::NotFound, request_id).unwrap();
        assert_eq!(bodies.render(&Early::NotFound, request_id).unwrap(), out);
        String::from_utf8(out).unwrap()
    }

    #[test]
    fn json_types_get_json_escaping() {
        for types in [
            &[][..],
            &["application/json"],
            &["Application/JSON ; charset=utf-8"],
            &["application/problem+json"],
        ] {
            assert_eq!(filled(types, "<\"'>"), r#"[<\"'>|<\"'>]"#, "{types:?}");
        }
    }

    #[test]
    fn other_types_get_entity_escaping() {
        let expected = "&quot;&gt;&lt;a b=&#x27;&amp;&#x27;&gt;\\";
        for types in [
            &["text/html"][..],
            &["text/html; x=application/json"],
            &["application/xml"],
            &["application/jsonp"],
            &["text/plain"],
            &["application/json", "text/html"],
        ] {
            let out = filled(types, "\"><a b='&'>\\");
            assert_eq!(out, format!("[{expected}|{expected}]"), "{types:?}");
        }
        assert_eq!(filled(&["text/html"], "18ad931c"), "[18ad931c|18ad931c]");
    }

    #[test]
    fn splices_every_occurrence_of_the_request_id() {
        let cases = [
            ("{}", "{}"),
            ("[S]", "[a\\\"b]"),
            ("S,S", "a\\\"b,a\\\"b"),
            ("<S|SS>", "<a\\\"b|a\\\"ba\\\"b>"),
        ];
        for (template, expected) in cases {
            let rendered = template.replace('S', SENTINEL).into_bytes();
            let bodies = EarlyBodies::new(&[(Early::NotFound, rendered)]).unwrap();
            let out = bodies.render(&Early::NotFound, "a\"b").unwrap();
            assert_eq!(String::from_utf8(out).unwrap(), expected, "{template}");
        }
    }

    #[test]
    fn refuses_a_body_with_too_many_request_ids() {
        let most = SENTINEL.repeat(MAX_SENTINELS).into_bytes();
        let bodies = EarlyBodies::new(&[(Early::NotFound, most)]).unwrap();
        let out = bodies.render(&Early::NotFound, "x").unwrap();
        assert_eq!(out, "x".repeat(MAX_SENTINELS).into_bytes());
        let more = SENTINEL.repeat(MAX_SENTINELS + 1).into_bytes();
        assert_eq!(
            EarlyBodies::new(&[(Early::NotFound, more)]).unwrap_err(),
            TemplateError::Sentinel(MAX_SENTINELS + 1)
        );
    }

    #[test]
    fn unregistered_kind_has_no_body() {
        assert!(EarlyBodies::default()
            .render(&Early::NotFound, "x")
            .is_none());
    }

    #[test]
    fn statuses_and_retry_after() {
        assert_eq!(Early::UriTooLong.status(), 414);
        assert_eq!(Early::HeadersTooLarge.status(), 431);
        assert_eq!(Early::NotReady.headers(), &[("retry-after", "1")]);
        assert!(Early::NotFound.headers().is_empty());
    }
}
