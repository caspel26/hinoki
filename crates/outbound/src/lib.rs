//! Pure-Rust outbound HTTP/1.1 client with bounded pooling, timeouts,
//! jittered retries, opt-in redirects and secret redaction.

pub mod pool;
pub mod retry;
pub mod tls;

use std::sync::Arc;
use std::time::{Duration, Instant};

use bytes::Bytes;
use http::{HeaderMap, HeaderName, HeaderValue, Method, Request, Uri};
use http_body_util::{BodyExt, Full};

use pool::{ConnectErr, Origin, Pool};
pub use retry::RetryPolicy;

pub use tls::{TlsSettings, TlsSettingsError};

const DEFAULT_CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
const DEFAULT_READ_TIMEOUT: Duration = Duration::from_secs(30);
const DEFAULT_TOTAL_TIMEOUT: Duration = Duration::from_secs(60);
const DEFAULT_MAX_PER_ORIGIN: usize = 16;
const DEFAULT_MAX_REDIRECTS: usize = 5;
const DEFAULT_MAX_RESPONSE_BYTES: usize = 16 * 1024 * 1024;

#[derive(Debug, Clone, Copy)]
pub struct Timeouts {
    pub connect: Duration,
    pub read: Duration,
    pub total: Duration,
}

impl Default for Timeouts {
    fn default() -> Self {
        Self {
            connect: DEFAULT_CONNECT_TIMEOUT,
            read: DEFAULT_READ_TIMEOUT,
            total: DEFAULT_TOTAL_TIMEOUT,
        }
    }
}

#[derive(Debug, Clone)]
pub struct ClientConfig {
    pub base_url: Option<String>,
    pub default_headers: Vec<(String, String)>,
    pub timeouts: Timeouts,
    pub retry: RetryPolicy,
    pub max_per_origin: usize,
    pub follow_redirects: bool,
    pub max_redirects: usize,
    pub max_response_bytes: usize,
    pub allow_private_addresses: bool,
}

impl Default for ClientConfig {
    fn default() -> Self {
        Self {
            base_url: None,
            default_headers: Vec::new(),
            timeouts: Timeouts::default(),
            retry: RetryPolicy::default(),
            max_per_origin: DEFAULT_MAX_PER_ORIGIN,
            follow_redirects: false,
            max_redirects: DEFAULT_MAX_REDIRECTS,
            max_response_bytes: DEFAULT_MAX_RESPONSE_BYTES,
            allow_private_addresses: false,
        }
    }
}

#[derive(Debug, Clone)]
pub struct RequestSpec {
    pub method: String,
    pub url: String,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
    /// Value of the `Host` header instead of the URL authority. The
    /// connection, TLS server name and pool key still use the URL.
    pub host: Option<String>,
    pub timeouts: Option<Timeouts>,
    pub retry: Option<RetryPolicy>,
    pub follow_redirects: Option<bool>,
    pub max_response_bytes: Option<usize>,
}

#[derive(Debug, Clone)]
pub struct ResponseData {
    pub status: u16,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
    pub url: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum OutboundError {
    InvalidUrl(String),
    ConnectTimeout,
    ReadTimeout,
    TotalTimeout,
    TlsError,
    ConnectError,
    BlockedAddress,
    ResponseTooLarge { limit: usize },
    TooManyRedirects { limit: usize },
    InvalidResponse(String),
    ClientClosed,
}

impl std::fmt::Display for OutboundError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::InvalidUrl(msg) => write!(f, "invalid URL: {msg}"),
            Self::ConnectTimeout => write!(f, "connect timeout"),
            Self::ReadTimeout => write!(f, "read timeout"),
            Self::TotalTimeout => write!(f, "request total timeout"),
            Self::TlsError => write!(f, "TLS handshake or certificate error"),
            Self::ConnectError => write!(f, "connection failed"),
            Self::BlockedAddress => {
                write!(f, "connection to private or non-public address is blocked")
            }
            Self::ResponseTooLarge { limit } => {
                write!(f, "response body exceeds {limit} byte limit")
            }
            Self::TooManyRedirects { limit } => {
                write!(f, "exceeded maximum of {limit} redirects")
            }
            Self::InvalidResponse(msg) => write!(f, "invalid HTTP response: {msg}"),
            Self::ClientClosed => write!(f, "outbound client is closed"),
        }
    }
}

impl std::error::Error for OutboundError {}

/// Strips userinfo, query parameters and fragments from a URL for safe logging.
pub fn redact_url(raw: &str) -> String {
    let Some((scheme, rest)) = raw.split_once("://") else {
        return without_query(raw).to_owned();
    };
    let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
    let (authority, tail) = rest.split_at(end);
    let path = without_query(tail);
    match authority.rsplit_once('@') {
        Some((_, host)) => format!("{scheme}://{host}{path}"),
        // A password with a raw `/`, `?` or `#` ends the authority early.
        None if tail.contains('@') && validate_host(authority).is_err() => {
            format!("{scheme}://[REDACTED]")
        }
        None => format!("{scheme}://{authority}{path}"),
    }
}

fn without_query(text: &str) -> &str {
    &text[..text.find(['?', '#']).unwrap_or(text.len())]
}

/// Refuse a base URL the client could not use, such as one carrying userinfo.
pub fn check_base_url(raw: &str) -> Result<(), OutboundError> {
    parse_target(raw).map(|_| ())
}

/// The absolute URL a request for `target` goes to, or why it is refused.
pub fn resolve_request_url(base: Option<&str>, target: &str) -> Result<String, OutboundError> {
    let url = resolve_url(base, target)?;
    parse_target(&url)?;
    Ok(url)
}

/// The caller's headers over the client's defaults, validated as a real
/// request validates them; `host` is only set through the override.
pub fn request_headers(
    defaults: &[(String, String)],
    overrides: &[(String, String)],
) -> Result<Vec<(String, String)>, OutboundError> {
    let mut merged = merge_headers(defaults, overrides)?;
    merged.retain(|(name, _)| !name.eq_ignore_ascii_case("host"));
    Ok(merged)
}

fn redirect_url(current: &str, location: &str) -> Result<(String, ParsedTarget), OutboundError> {
    let unusable = |_| OutboundError::InvalidResponse("unusable redirect location".to_owned());
    let scheme_relative = location
        .strip_prefix("//")
        .and_then(|rest| current.split_once("://").map(|(scheme, _)| (scheme, rest)));
    let url = match scheme_relative {
        Some((scheme, rest)) => format!("{scheme}://{rest}"),
        None => resolve_url(Some(current), location).map_err(unusable)?,
    };
    let target = parse_target(&url).map_err(unusable)?;
    Ok((url, target))
}

pub fn is_sensitive_header(name: &str) -> bool {
    matches!(
        name.to_ascii_lowercase().as_str(),
        "authorization"
            | "proxy-authorization"
            | "cookie"
            | "set-cookie"
            | "x-api-key"
            | "x-auth-token"
            | "api-key"
    )
}

pub fn redact_header_value(name: &str, value: &str) -> String {
    if is_sensitive_header(name) {
        "[REDACTED]".to_owned()
    } else {
        value.to_owned()
    }
}

pub struct OutboundClient {
    config: ClientConfig,
    pool: Arc<Pool>,
}

#[derive(Debug, Clone)]
struct ParsedTarget {
    origin: Origin,
    path_and_query: String,
    clean_url: String,
    host_header: String,
}

impl OutboundClient {
    pub fn new(config: ClientConfig) -> Self {
        let pool = Arc::new(Pool::with_config(
            config.max_per_origin,
            tls::default_config(),
            config.allow_private_addresses,
        ));
        Self { config, pool }
    }

    /// A client with its own TLS identity, roots or verification setting.
    pub fn with_tls(config: ClientConfig, tls: &TlsSettings) -> Result<Self, TlsSettingsError> {
        let pool = Arc::new(Pool::with_config(
            config.max_per_origin,
            tls::build(tls)?,
            config.allow_private_addresses,
        ));
        Ok(Self { config, pool })
    }

    pub async fn close(&self) {
        self.pool.close().await;
    }

    pub async fn execute(&self, spec: RequestSpec) -> Result<ResponseData, OutboundError> {
        let timeouts = spec.timeouts.unwrap_or(self.config.timeouts);
        let retry = spec.retry.as_ref().unwrap_or(&self.config.retry).clone();
        let follow = spec
            .follow_redirects
            .unwrap_or(self.config.follow_redirects);
        let max_bytes = spec
            .max_response_bytes
            .unwrap_or(self.config.max_response_bytes);

        let initial_url = resolve_url(self.config.base_url.as_deref(), &spec.url)?;
        let deadline = Instant::now() + timeouts.total;

        let mut host = spec.host.as_deref().map(validate_host).transpose()?;
        let mut method = parse_method(&spec.method)?;
        let mut headers = merge_headers(&self.config.default_headers, &spec.headers)?;
        let mut body = spec.body;
        let mut current_url = initial_url;
        let mut redirects = 0usize;

        loop {
            let mut target = parse_target(&current_url)?;
            if let Some(value) = &host {
                target.host_header.clone_from(value);
            }
            let resp = self
                .send_with_retry(
                    &method, &target, &headers, &body, timeouts, &retry, max_bytes, deadline,
                )
                .await?;

            if !follow || !is_redirect_status(resp.status) {
                return Ok(resp);
            }

            let Some(location) = find_header(&resp.headers, "location") else {
                return Ok(resp);
            };
            redirects += 1;
            if redirects > self.config.max_redirects {
                return Err(OutboundError::TooManyRedirects {
                    limit: self.config.max_redirects,
                });
            }

            let (next_url, next_target) = redirect_url(&current_url, location)?;
            if next_target.origin != target.origin {
                strip_cross_origin_headers(&mut headers);
                host = None;
            }
            if matches!(resp.status, 301..=303) && method != Method::GET && method != Method::HEAD {
                method = Method::GET;
                body.clear();
                strip_body_headers(&mut headers);
            }
            current_url = next_url;
        }
    }

    #[allow(clippy::too_many_arguments)]
    async fn send_with_retry(
        &self,
        method: &Method,
        target: &ParsedTarget,
        headers: &[(String, String)],
        body: &[u8],
        timeouts: Timeouts,
        retry: &RetryPolicy,
        max_bytes: usize,
        deadline: Instant,
    ) -> Result<ResponseData, OutboundError> {
        let can_retry = retry.should_retry_method(method.as_str());
        let max_attempts = if can_retry { retry.attempts.max(1) } else { 1 };

        for attempt in 0..max_attempts {
            let result = self
                .send_once(method, target, headers, body, timeouts, max_bytes, deadline)
                .await;
            let last_attempt = attempt + 1 >= max_attempts;
            match result {
                Ok(resp) if !last_attempt && retry.should_retry_status(resp.status) => {}
                Ok(resp) => return Ok(resp),
                Err(err) if !last_attempt && is_retryable_err(&err) => {}
                Err(err) => return Err(err),
            }
            let Some(delay) = retry::next_delay(attempt, deadline) else {
                return Err(OutboundError::TotalTimeout);
            };
            tokio::time::sleep(delay).await;
        }
        Err(OutboundError::TotalTimeout)
    }

    #[allow(clippy::too_many_arguments)]
    async fn send_once(
        &self,
        method: &Method,
        target: &ParsedTarget,
        headers: &[(String, String)],
        body: &[u8],
        timeouts: Timeouts,
        max_bytes: usize,
        deadline: Instant,
    ) -> Result<ResponseData, OutboundError> {
        let now = Instant::now();
        if now >= deadline {
            return Err(OutboundError::TotalTimeout);
        }
        let remaining = deadline.saturating_duration_since(now);
        let connect_budget = timeouts.connect.min(remaining);

        let (mut conn, permit) = tokio::time::timeout(
            connect_budget,
            self.pool.acquire(&target.origin, connect_budget),
        )
        .await
        .map_err(|_| {
            if Instant::now() >= deadline {
                OutboundError::TotalTimeout
            } else {
                OutboundError::ConnectTimeout
            }
        })?
        .map_err(map_connect_err)?;

        let req = build_http_request(method, target, headers, body)?;
        let read_budget = timeouts
            .read
            .min(deadline.saturating_duration_since(Instant::now()));

        let response = tokio::time::timeout(read_budget, conn.sender.send_request(req))
            .await
            .map_err(|_| {
                if Instant::now() >= deadline {
                    OutboundError::TotalTimeout
                } else {
                    OutboundError::ReadTimeout
                }
            })?
            .map_err(|_| OutboundError::ConnectError)?;

        let status = response.status().as_u16();
        let resp_headers = collect_response_headers(response.headers());
        let keep_alive = should_keep_alive(response.headers());
        let resp_body =
            read_limited_body(response.into_body(), max_bytes, deadline, timeouts.read).await?;

        if keep_alive && conn.sender.is_ready() {
            self.pool.release(&target.origin, conn).await;
        }
        drop(permit);

        Ok(ResponseData {
            status,
            headers: resp_headers,
            body: resp_body,
            url: target.clean_url.clone(),
        })
    }
}

fn map_connect_err(err: ConnectErr) -> OutboundError {
    match err {
        ConnectErr::Connect => OutboundError::ConnectError,
        ConnectErr::Tls => OutboundError::TlsError,
        ConnectErr::Timeout => OutboundError::ConnectTimeout,
        ConnectErr::Closed => OutboundError::ClientClosed,
        ConnectErr::BlockedAddress => OutboundError::BlockedAddress,
    }
}

fn is_retryable_err(err: &OutboundError) -> bool {
    matches!(
        err,
        OutboundError::ConnectTimeout
            | OutboundError::ConnectError
            | OutboundError::TlsError
            | OutboundError::ReadTimeout
    )
}

fn is_redirect_status(status: u16) -> bool {
    matches!(status, 301 | 302 | 303 | 307 | 308)
}

fn parse_method(raw: &str) -> Result<Method, OutboundError> {
    Method::from_bytes(raw.trim().to_ascii_uppercase().as_bytes())
        .map_err(|_| OutboundError::InvalidUrl("invalid HTTP method".to_owned()))
}

fn is_absolute(url: &str) -> bool {
    url.split_once("://").is_some_and(|(scheme, _)| {
        scheme.eq_ignore_ascii_case("http") || scheme.eq_ignore_ascii_case("https")
    })
}

fn resolve_url(base: Option<&str>, target: &str) -> Result<String, OutboundError> {
    if is_absolute(target) {
        return Ok(target.to_owned());
    }
    let Some(base_str) = base else {
        return Err(OutboundError::InvalidUrl(
            "relative URL requires base_url".to_owned(),
        ));
    };
    let base_parsed = parse_target(base_str)?;
    let default_port = if base_parsed.origin.is_https() {
        443
    } else {
        80
    };
    let port_part = if base_parsed.origin.port == default_port {
        String::new()
    } else {
        format!(":{}", base_parsed.origin.port)
    };
    let origin_str = format!(
        "{}://{}{}",
        base_parsed.origin.scheme, base_parsed.origin.host, port_part
    );
    if target.starts_with('/') {
        return Ok(format!("{origin_str}{target}"));
    }
    let base_path = base_parsed.path_and_query.split('?').next().unwrap_or("/");
    if target.starts_with('?') {
        return Ok(format!("{origin_str}{base_path}{target}"));
    }
    let dir = match base_path.rfind('/') {
        Some(idx) => &base_path[..=idx],
        None => "/",
    };
    Ok(format!("{origin_str}{dir}{target}"))
}

fn parse_target(raw: &str) -> Result<ParsedTarget, OutboundError> {
    let uri: Uri = raw
        .parse()
        .map_err(|_| OutboundError::InvalidUrl("malformed URI".to_owned()))?;
    let scheme = uri
        .scheme_str()
        .ok_or_else(|| OutboundError::InvalidUrl("missing scheme".to_owned()))?
        .to_ascii_lowercase();
    if scheme != "http" && scheme != "https" {
        return Err(OutboundError::InvalidUrl(
            "only http and https schemes are supported".to_owned(),
        ));
    }
    let authority = uri
        .authority()
        .ok_or_else(|| OutboundError::InvalidUrl("missing host".to_owned()))?;
    if authority.as_str().contains('@') {
        return Err(OutboundError::InvalidUrl(
            "userinfo in URL is not permitted".to_owned(),
        ));
    }
    // `http::Uri` accepts any text after the host's colon and reports no port.
    if authority.port_u16().is_none() && authority.as_str() != authority.host() {
        return Err(OutboundError::InvalidUrl("invalid port".to_owned()));
    }
    let host = authority.host().to_owned();
    let default_port = if scheme == "https" { 443 } else { 80 };
    let port = authority.port_u16().unwrap_or(default_port);
    let path_and_query = uri
        .path_and_query()
        .map(|pq| pq.as_str().to_owned())
        .unwrap_or_else(|| "/".to_owned());
    let origin = Origin { scheme, host, port };
    Ok(ParsedTarget {
        clean_url: redact_url(raw),
        host_header: origin.host_header(),
        origin,
        path_and_query,
    })
}

/// A caller-chosen `Host` value: a registered name, IPv4 address or bracketed
/// IPv6 address with an optional port. Anything else (controls, spaces,
/// userinfo, paths) is refused, so the value cannot split the request head.
fn validate_host(raw: &str) -> Result<String, OutboundError> {
    let invalid = || OutboundError::InvalidUrl("invalid Host override".to_owned());
    let (name, port, bracketed) = split_host_port(raw).ok_or_else(invalid)?;
    let port_ok = port.is_none_or(|p| {
        !p.is_empty() && p.len() <= 5 && p.bytes().all(|b| b.is_ascii_digit()) && {
            p.parse::<u32>().is_ok_and(|n| n <= 65535)
        }
    });
    if raw.len() > 255 || !port_ok || !valid_host_name(name, bracketed) {
        return Err(invalid());
    }
    Ok(raw.to_owned())
}

type HostParts<'a> = (&'a str, Option<&'a str>, bool);

fn split_host_port(raw: &str) -> Option<HostParts<'_>> {
    if let Some(rest) = raw.strip_prefix('[') {
        let (inner, tail) = rest.split_once(']')?;
        return match tail {
            "" => Some((inner, None, true)),
            _ => Some((inner, Some(tail.strip_prefix(':')?), true)),
        };
    }
    Some(match raw.split_once(':') {
        Some((name, port)) => (name, Some(port), false),
        None => (raw, None, false),
    })
}

/// A bracketed value holds only what an IPv6 literal holds; a bare name holds
/// letters, digits, `.`, `-` and `_`.
fn valid_host_name(name: &str, bracketed: bool) -> bool {
    !name.is_empty()
        && name.bytes().all(|b| {
            if bracketed {
                b.is_ascii_hexdigit() || matches!(b, b':' | b'.')
            } else {
                b.is_ascii_alphanumeric() || matches!(b, b'-' | b'.' | b'_')
            }
        })
}

fn merge_headers(
    defaults: &[(String, String)],
    overrides: &[(String, String)],
) -> Result<Vec<(String, String)>, OutboundError> {
    let mut merged: Vec<(String, String)> = defaults.to_vec();
    for (k, v) in overrides {
        let lower = k.to_ascii_lowercase();
        merged.retain(|(ek, _)| ek.to_ascii_lowercase() != lower);
        merged.push((k.clone(), v.clone()));
    }
    for (k, v) in &merged {
        HeaderName::from_bytes(k.as_bytes())
            .map_err(|_| OutboundError::InvalidUrl(format!("invalid header name: {k}")))?;
        HeaderValue::from_str(v)
            .map_err(|_| OutboundError::InvalidUrl(format!("invalid header value for {k}")))?;
    }
    Ok(merged)
}

fn build_http_request(
    method: &Method,
    target: &ParsedTarget,
    headers: &[(String, String)],
    body: &[u8],
) -> Result<Request<Full<Bytes>>, OutboundError> {
    let mut builder = Request::builder()
        .method(method.clone())
        .uri(&target.path_and_query)
        .header("host", target.host_header.as_str());

    let has_user_agent = headers
        .iter()
        .any(|(k, _)| k.eq_ignore_ascii_case("user-agent"));
    if !has_user_agent {
        builder = builder.header("user-agent", "hinoki-outbound/0.1");
    }
    for (k, v) in headers {
        if !k.eq_ignore_ascii_case("host") {
            builder = builder.header(k.as_str(), v.as_str());
        }
    }
    builder
        .body(Full::new(Bytes::copy_from_slice(body)))
        .map_err(|_| OutboundError::InvalidUrl("failed to build request".to_owned()))
}

fn collect_response_headers(map: &HeaderMap) -> Vec<(String, String)> {
    map.iter()
        .map(|(k, v)| {
            (
                k.as_str().to_owned(),
                String::from_utf8_lossy(v.as_bytes()).into_owned(),
            )
        })
        .collect()
}

fn should_keep_alive(headers: &HeaderMap) -> bool {
    headers
        .get("connection")
        .and_then(|v| v.to_str().ok())
        .map(|v| !v.to_ascii_lowercase().contains("close"))
        .unwrap_or(true)
}

async fn read_limited_body(
    mut body: hyper::body::Incoming,
    max_bytes: usize,
    deadline: Instant,
    read_timeout: Duration,
) -> Result<Vec<u8>, OutboundError> {
    let mut out = Vec::new();
    loop {
        let now = Instant::now();
        if now >= deadline {
            return Err(OutboundError::TotalTimeout);
        }
        let budget = read_timeout.min(deadline.saturating_duration_since(now));
        let frame_opt = tokio::time::timeout(budget, body.frame())
            .await
            .map_err(|_| {
                if Instant::now() >= deadline {
                    OutboundError::TotalTimeout
                } else {
                    OutboundError::ReadTimeout
                }
            })?;
        let Some(frame_res) = frame_opt else {
            return Ok(out);
        };
        let frame =
            frame_res.map_err(|_| OutboundError::InvalidResponse("body read error".to_owned()))?;
        if let Some(chunk) = frame.data_ref() {
            if out.len().saturating_add(chunk.len()) > max_bytes {
                return Err(OutboundError::ResponseTooLarge { limit: max_bytes });
            }
            out.extend_from_slice(chunk);
        }
    }
}

fn find_header<'a>(headers: &'a [(String, String)], name: &str) -> Option<&'a str> {
    headers
        .iter()
        .find(|(k, _)| k.eq_ignore_ascii_case(name))
        .map(|(_, v)| v.as_str())
}

fn strip_cross_origin_headers(headers: &mut Vec<(String, String)>) {
    headers.retain(|(name, _)| !is_sensitive_header(name));
}

fn strip_body_headers(headers: &mut Vec<(String, String)>) {
    headers.retain(|(k, _)| {
        !matches!(
            k.to_ascii_lowercase().as_str(),
            "content-length" | "content-type"
        )
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn redact_url_strips_userinfo_query_and_fragment() {
        assert_eq!(
            redact_url("https://user:secret@api.example.com:8443/v1/items?token=abc#frag"),
            "https://api.example.com:8443/v1/items"
        );
        assert_eq!(
            redact_url("http://example.com/path?api_key=123"),
            "http://example.com/path"
        );
    }

    #[test]
    fn redact_header_hides_secrets() {
        assert_eq!(
            redact_header_value("Authorization", "Bearer xyz"),
            "[REDACTED]"
        );
        assert_eq!(redact_header_value("X-API-Key", "secret"), "[REDACTED]");
        assert_eq!(
            redact_header_value("Content-Type", "application/json"),
            "application/json"
        );
    }

    #[test]
    fn target_rejects_userinfo_and_non_http() {
        assert!(matches!(
            parse_target("https://user:pass@example.com/a"),
            Err(OutboundError::InvalidUrl(_))
        ));
        assert!(matches!(
            parse_target("ftp://example.com/a"),
            Err(OutboundError::InvalidUrl(_))
        ));
    }

    #[test]
    fn resolve_relative_urls() {
        let u = resolve_url(Some("https://api.example.com/v1/users"), "123").unwrap();
        assert_eq!(u, "https://api.example.com/v1/123");
        let abs = resolve_url(Some("https://api.example.com/v1/users"), "/health").unwrap();
        assert_eq!(abs, "https://api.example.com/health");
        let query =
            resolve_url(Some("https://api.example.com/v1/users?page=1"), "?page=2").unwrap();
        assert_eq!(query, "https://api.example.com/v1/users?page=2");
        let (redir_url, redir_target) =
            redirect_url("https://api.example.com/v1/items?a=1", "?b=2").unwrap();
        assert_eq!(redir_url, "https://api.example.com/v1/items?b=2");
        assert_eq!(redir_target.path_and_query, "/v1/items?b=2");
    }

    #[test]
    fn pool_wait_consumes_absolute_request_deadline() {
        use std::io::{Read, Write};
        use std::net::TcpListener;
        use std::thread;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let server = thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut request = [0; 1024];
            let _ = stream.read(&mut request).unwrap();
            thread::sleep(Duration::from_millis(150));
            stream
                .write_all(b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\nconnection: close\r\n\r\n")
                .unwrap();
        });
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        runtime.block_on(async {
            let client = Arc::new(OutboundClient::new(ClientConfig {
                base_url: Some(format!("http://{address}")),
                max_per_origin: 1,
                allow_private_addresses: true,
                ..ClientConfig::default()
            }));
            let first_client = Arc::clone(&client);
            let first = tokio::spawn(async move {
                first_client
                    .execute(RequestSpec {
                        method: "GET".into(),
                        url: "/slow".into(),
                        headers: vec![],
                        body: vec![],
                        host: None,
                        timeouts: Some(Timeouts {
                            connect: Duration::from_secs(1),
                            read: Duration::from_secs(1),
                            total: Duration::from_secs(1),
                        }),
                        retry: None,
                        follow_redirects: None,
                        max_response_bytes: None,
                    })
                    .await
            });
            tokio::time::sleep(Duration::from_millis(20)).await;
            let queued = client
                .execute(RequestSpec {
                    method: "GET".into(),
                    url: "/queued".into(),
                    headers: vec![],
                    body: vec![],
                    host: None,
                    timeouts: Some(Timeouts {
                        connect: Duration::from_secs(1),
                        read: Duration::from_secs(1),
                        total: Duration::from_millis(40),
                    }),
                    retry: None,
                    follow_redirects: None,
                    max_response_bytes: None,
                })
                .await;
            assert!(
                matches!(queued, Err(OutboundError::TotalTimeout)),
                "queued request returned {queued:?}"
            );
            let first_result = first.await.unwrap();
            assert!(
                first_result.is_ok(),
                "first request returned {first_result:?}"
            );
        });
        server.join().unwrap();
    }

    #[test]
    fn cross_origin_sensitive_header_set_includes_set_cookie() {
        let mut headers = vec![
            ("authorization".into(), "token".into()),
            ("proxy-authorization".into(), "proxy".into()),
            ("cookie".into(), "a=b".into()),
            ("set-cookie".into(), "a=b".into()),
            ("x-trace".into(), "keep".into()),
        ];
        strip_cross_origin_headers(&mut headers);
        assert_eq!(headers, vec![("x-trace".into(), "keep".into())]);
    }

    #[test]
    fn host_override_accepts_names_ports_and_bracketed_ipv6() {
        for ok in [
            "tenant.example.test",
            "tenant.example.test:8443",
            "127.0.0.1:80",
            "[::1]:8000",
            "[2001:db8::1]",
            "a_b-c.d",
        ] {
            assert_eq!(validate_host(ok).as_deref(), Ok(ok), "{ok}");
        }
    }

    #[test]
    fn host_override_refuses_anything_that_is_not_a_host() {
        for bad in [
            "",
            "a\r\nX-Injected: 1",
            "a\nb",
            "a\0b",
            "a b",
            "user@host",
            "host/path",
            "host:",
            "host:99999",
            "host:80:80",
            "[::1",
            "[::1]x",
            "[a_b]",
            "[zz]",
            "[]",
            "host\u{e9}",
        ] {
            assert!(
                matches!(validate_host(bad), Err(OutboundError::InvalidUrl(_))),
                "{bad:?} was accepted"
            );
        }
        assert!(validate_host(&"a".repeat(256)).is_err());
    }

    fn one_shot_server(reply: &'static [u8]) -> (String, std::thread::JoinHandle<String>) {
        use std::io::{Read, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let handle = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut request = [0; 2048];
            let size = stream.read(&mut request).unwrap();
            stream.write_all(reply).unwrap();
            String::from_utf8_lossy(&request[..size]).into_owned()
        });
        (format!("http://{address}"), handle)
    }

    fn spec(url: String, host: Option<&str>) -> RequestSpec {
        RequestSpec {
            method: "GET".into(),
            url,
            headers: vec![("host".into(), "ignored.example".into())],
            body: vec![],
            host: host.map(str::to_owned),
            timeouts: None,
            retry: None,
            follow_redirects: None,
            max_response_bytes: None,
        }
    }

    fn run<T>(future: impl std::future::Future<Output = T>) -> T {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(future)
    }

    #[test]
    fn host_override_is_sent_and_repeated_response_headers_survive() {
        let (base, server) = one_shot_server(
            b"HTTP/1.1 200 OK\r\nset-cookie: a=1\r\nset-cookie: b=2\r\ncontent-length: 0\r\nconnection: close\r\n\r\n",
        );
        let response = run(async {
            let client = OutboundClient::new(ClientConfig {
                allow_private_addresses: true,
                ..ClientConfig::default()
            });
            client
                .execute(spec(format!("{base}/x"), Some("tenant.example.test")))
                .await
        })
        .unwrap();
        let request = server.join().unwrap().to_ascii_lowercase();
        assert!(
            request.contains("\r\nhost: tenant.example.test\r\n"),
            "{request}"
        );
        assert!(!request.contains("ignored.example"), "{request}");
        let cookies: Vec<_> = response
            .headers
            .iter()
            .filter(|(name, _)| name == "set-cookie")
            .map(|(_, value)| value.as_str())
            .collect();
        assert_eq!(cookies, ["a=1", "b=2"]);
    }

    #[test]
    fn without_a_host_override_the_url_authority_is_sent() {
        let (base, server) =
            one_shot_server(b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\nconnection: close\r\n\r\n");
        run(async {
            let client = OutboundClient::new(ClientConfig {
                allow_private_addresses: true,
                ..ClientConfig::default()
            });
            client.execute(spec(format!("{base}/x"), None)).await
        })
        .unwrap();
        let authority = base.trim_start_matches("http://").to_owned();
        let request = server.join().unwrap().to_ascii_lowercase();
        assert!(
            request.contains(&format!("\r\nhost: {authority}\r\n")),
            "{request}"
        );
    }

    #[test]
    fn an_invalid_host_override_fails_before_connecting() {
        let result = run(async {
            let client = OutboundClient::new(ClientConfig::default());
            client
                .execute(spec("http://127.0.0.1:9/x".into(), Some("a\r\nb: c")))
                .await
        });
        assert!(matches!(result, Err(OutboundError::InvalidUrl(_))));
    }

    #[test]
    fn redaction_survives_a_password_that_breaks_the_authority() {
        for raw in [
            "https://user:pa/ss@h/x",
            "https://user:pa?ss@h/x",
            "https://user:pa#ss@h/x",
        ] {
            assert_eq!(redact_url(raw), "https://[REDACTED]", "{raw}");
        }
        assert_eq!(redact_url("https://h:8443/a@b?q=1"), "https://h:8443/a@b");
        assert_eq!(redact_url("https://h/a@b"), "https://h/a@b");
    }

    #[test]
    fn redirects_resolve_scheme_relative_locations_and_refuse_unusable_ones() {
        let (url, target) = redirect_url("https://a.test/x", "//b.test/y").unwrap();
        assert_eq!(url, "https://b.test/y");
        assert_eq!(target.origin.host, "b.test");
        let (_, absolute) = redirect_url("https://a.test/x", "HTTPS://c.test/").unwrap();
        assert_eq!(absolute.origin.host, "c.test");
        for location in ["https://u:p@b.test/", "/a b"] {
            let error = redirect_url("https://a.test/x", location).unwrap_err();
            assert!(matches!(error, OutboundError::InvalidResponse(_)));
        }
    }

    #[test]
    fn every_sensitive_header_stays_on_its_origin() {
        let mut headers: Vec<(String, String)> = [
            "Authorization",
            "Proxy-Authorization",
            "Cookie",
            "Set-Cookie",
            "X-API-Key",
            "X-Auth-Token",
            "API-Key",
            "X-Trace",
        ]
        .map(|name| (name.to_owned(), "v".to_owned()))
        .to_vec();
        strip_cross_origin_headers(&mut headers);
        assert_eq!(headers, vec![("X-Trace".to_owned(), "v".to_owned())]);
    }
}
