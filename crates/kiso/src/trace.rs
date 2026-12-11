//! W3C Trace Context (`traceparent` and `tracestate`) parsing, validation, and generation.

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::OnceLock;

const TRACEPARENT_MIN_LEN: usize = 55;
const TRACE_ID_BYTES: usize = 16;
const SPAN_ID_BYTES: usize = 8;
const MAX_TRACESTATE_BYTES: usize = 512;
const MAX_TRACESTATE_MEMBERS: usize = 32;

static FALLBACK_COUNTER: AtomicU64 = AtomicU64::new(1);

/// Validated W3C Trace Context for a single request or span.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TraceContext {
    pub trace_id: String,
    pub span_id: String,
    pub parent_span_id: Option<String>,
    pub flags: u8,
    pub tracestate: Option<String>,
}

impl TraceContext {
    /// Build a fresh root trace context with CSPRNG IDs and `sampled` flag set.
    pub fn fresh() -> Self {
        let (trace_id, span_id) = fresh_ids();
        Self {
            trace_id,
            span_id,
            parent_span_id: None,
            flags: 1,
            tracestate: None,
        }
    }

    /// Resolve an inbound `traceparent` / `tracestate` pair into a validated context.
    /// Missing or malformed `traceparent` headers are ignored and replaced by fresh IDs.
    pub fn from_headers(traceparent: Option<&str>, tracestate: Option<&str>) -> Self {
        let Some((trace_id, parent_id, flags)) = traceparent.and_then(parse_traceparent) else {
            return Self::fresh();
        };
        Self {
            trace_id,
            span_id: new_span_id(),
            parent_span_id: Some(parent_id),
            flags,
            tracestate: sanitize_tracestate(tracestate),
        }
    }

    /// Create a child span context sharing `trace_id` and `tracestate`.
    pub fn child_span(&self) -> Self {
        Self {
            trace_id: self.trace_id.clone(),
            span_id: new_span_id(),
            parent_span_id: Some(self.span_id.clone()),
            flags: self.flags,
            tracestate: self.tracestate.clone(),
        }
    }

    /// Format as a W3C `traceparent` header value (`00-<trace_id>-<span_id>-<flags>`).
    pub fn traceparent(&self) -> String {
        format_traceparent(&self.trace_id, &self.span_id, self.flags)
    }

    pub fn is_sampled(&self) -> bool {
        (self.flags & 0x01) != 0
    }
}

fn is_lower_hex(bytes: &[u8]) -> bool {
    bytes.iter().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

fn all_zeros(bytes: &[u8]) -> bool {
    bytes.iter().all(|&b| b == b'0')
}

/// Parse and strictly validate a W3C `traceparent` header.
/// Returns `(trace_id, parent_span_id, trace_flags)`.
pub fn parse_traceparent(raw: &str) -> Option<(String, String, u8)> {
    let trimmed = raw.trim();
    let bytes = trimmed.as_bytes();
    if bytes.len() < TRACEPARENT_MIN_LEN {
        return None;
    }
    if bytes[2] != b'-' || bytes[35] != b'-' || bytes[52] != b'-' {
        return None;
    }
    let version = &bytes[0..2];
    if !is_lower_hex(version) || version == b"ff" {
        return None;
    }
    if version == b"00" && bytes.len() != TRACEPARENT_MIN_LEN {
        return None;
    }
    if bytes.len() > TRACEPARENT_MIN_LEN && bytes[TRACEPARENT_MIN_LEN] != b'-' {
        return None;
    }
    let trace_id = &bytes[3..35];
    let parent_id = &bytes[36..52];
    let flags = &bytes[53..55];
    if !is_lower_hex(trace_id)
        || !is_lower_hex(parent_id)
        || !is_lower_hex(flags)
        || all_zeros(trace_id)
        || all_zeros(parent_id)
    {
        return None;
    }
    let flags_byte = u8::from_str_radix(&trimmed[53..55], 16).ok()?;
    Some((
        trimmed[3..35].to_owned(),
        trimmed[36..52].to_owned(),
        flags_byte,
    ))
}

/// Sanitize and bound a W3C `tracestate` header (max 512 bytes, max 32 members, no control chars).
pub fn sanitize_tracestate(raw: Option<&str>) -> Option<String> {
    let text = raw?.trim();
    if text.is_empty() || text.len() > MAX_TRACESTATE_BYTES {
        return None;
    }
    if text.bytes().any(|b| b < 0x20 || b == 0x7F) {
        return None;
    }
    let members: Vec<&str> = text
        .split(',')
        .map(str::trim)
        .filter(|part| !part.is_empty() && part.contains('='))
        .take(MAX_TRACESTATE_MEMBERS)
        .collect();
    if members.is_empty() {
        return None;
    }
    Some(members.join(","))
}

pub fn format_traceparent(trace_id: &str, span_id: &str, flags: u8) -> String {
    format!("00-{trace_id}-{span_id}-{flags:02x}")
}

// ring is deprecated for lacking post-quantum key exchange; changing provider is
// a separate decision.
#[allow(deprecated)]
fn secure_random() -> &'static dyn rustls::crypto::SecureRandom {
    static RANDOM: OnceLock<&'static dyn rustls::crypto::SecureRandom> = OnceLock::new();
    *RANDOM.get_or_init(|| rustls::crypto::ring::default_provider().secure_random)
}

fn fresh_ids() -> (String, String) {
    // Draw both IDs together. Keep the existing per-ID fallback on failure.
    let mut ids = [0; TRACE_ID_BYTES + SPAN_ID_BYTES];
    if secure_random().fill(&mut ids).is_err() {
        return (new_trace_id(), new_span_id());
    }
    let (trace_id, span_id) = ids.split_at_mut(TRACE_ID_BYTES);
    ensure_nonzero(trace_id);
    ensure_nonzero(span_id);
    (encode_hex(trace_id), encode_hex(span_id))
}

fn fill_random(buf: &mut [u8]) {
    if secure_random().fill(buf).is_err() {
        let mut val = FALLBACK_COUNTER.fetch_add(1, Ordering::Relaxed);
        for byte in buf.iter_mut() {
            val = val.wrapping_mul(6364136223846793005).wrapping_add(1);
            *byte = (val >> 56) as u8;
        }
    }
    ensure_nonzero(buf);
}

fn ensure_nonzero(buf: &mut [u8]) {
    if buf.iter().all(|&b| b == 0) {
        if let Some(last) = buf.last_mut() {
            *last = 1;
        }
    }
}

fn encode_hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    const HEX: &[u8; 16] = b"0123456789abcdef";
    for &byte in bytes {
        out.push(char::from(HEX[usize::from(byte >> 4)]));
        out.push(char::from(HEX[usize::from(byte & 0x0f)]));
    }
    out
}

pub fn new_trace_id() -> String {
    let mut buf = [0u8; TRACE_ID_BYTES];
    fill_random(&mut buf);
    encode_hex(&buf)
}

pub fn new_span_id() -> String {
    let mut buf = [0u8; SPAN_ID_BYTES];
    fill_random(&mut buf);
    encode_hex(&buf)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fresh_root_round_trips_through_traceparent() {
        let root = TraceContext::fresh();
        assert_eq!(root.trace_id.len(), 32);
        assert_eq!(root.span_id.len(), 16);
        assert_eq!(root.parent_span_id, None);
        assert_eq!(root.tracestate, None);
        assert_eq!(
            parse_traceparent(&root.traceparent()),
            Some((root.trace_id, root.span_id, 1))
        );
    }

    #[test]
    fn an_all_zero_id_is_replaced_without_changing_a_nonzero_id() {
        let mut trace = [0; TRACE_ID_BYTES];
        let mut span = [0; SPAN_ID_BYTES];
        span[0] = 0xff;
        ensure_nonzero(&mut trace);
        ensure_nonzero(&mut span);

        assert_eq!(encode_hex(&trace), "00000000000000000000000000000001");
        assert_eq!(encode_hex(&span), "ff00000000000000");

        trace[0] = 0xab;
        let mut zero_span = [0; SPAN_ID_BYTES];
        ensure_nonzero(&mut trace);
        ensure_nonzero(&mut zero_span);

        assert_eq!(encode_hex(&trace), "ab000000000000000000000000000001");
        assert_eq!(encode_hex(&zero_span), "0000000000000001");
    }

    #[test]
    fn parses_valid_traceparent_and_creates_child_span() {
        let tp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01";
        let ctx = TraceContext::from_headers(Some(tp), Some("congo=t61rcWkgMzE"));
        assert_eq!(ctx.trace_id, "4bf92f3577b34da6a3ce929d0e0e4736");
        assert_eq!(ctx.parent_span_id.as_deref(), Some("00f067aa0ba902b7"));
        assert_ne!(ctx.span_id, "00f067aa0ba902b7");
        assert_eq!(ctx.flags, 1);
        assert_eq!(ctx.tracestate.as_deref(), Some("congo=t61rcWkgMzE"));

        let child = ctx.child_span();
        assert_eq!(child.trace_id, ctx.trace_id);
        assert_eq!(child.parent_span_id.as_deref(), Some(ctx.span_id.as_str()));
        assert_ne!(child.span_id, ctx.span_id);
    }

    #[test]
    fn rejects_malformed_all_zero_uppercase_and_ff_version() {
        let bad = [
            "",
            "invalid",
            "ff-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
            "00-00000000000000000000000000000000-00f067aa0ba902b7-01",
            "00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01",
            "00-4BF92F3577B34DA6A3CE929D0E0E4736-00f067aa0ba902b7-01",
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01-extra",
        ];
        for header in bad {
            assert!(parse_traceparent(header).is_none(), "accepted {header:?}");
            let ctx = TraceContext::from_headers(Some(header), Some("rojo=00f067aa0ba902b7"));
            assert_eq!(ctx.parent_span_id, None);
            assert_eq!(ctx.tracestate, None);
            assert_eq!(ctx.trace_id.len(), 32);
            assert_eq!(ctx.span_id.len(), 16);
        }
    }

    #[test]
    fn sanitizes_and_bounds_tracestate() {
        assert_eq!(sanitize_tracestate(Some("  ")), None);
        assert_eq!(sanitize_tracestate(Some("bad\r\ninjection=1")), None);
        let too_long = "k=v,".repeat(200);
        assert_eq!(sanitize_tracestate(Some(&too_long)), None);
        let valid = sanitize_tracestate(Some(" a=1 , , b=2 "));
        assert_eq!(valid.as_deref(), Some("a=1,b=2"));
    }
}
