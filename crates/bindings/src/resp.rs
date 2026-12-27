//! Minimal RESP2 client for ``RedisCache``: bounded replies, TLS via rustls,
//! per-worker bounded pool, no secrets in errors.

use std::future::Future;
use std::pin::Pin;
use std::sync::{Arc, OnceLock};
use std::task::{Context, Poll, Waker};
use std::time::Duration;

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rustls::crypto::ring;
use rustls::pki_types::ServerName;
use rustls::{ClientConfig, RootCertStore};
use tokio::io::{
    AsyncBufRead, AsyncBufReadExt, AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, BufReader,
    ReadBuf,
};
use tokio::net::TcpStream;
use tokio::sync::{Mutex, Semaphore};
use tokio_rustls::client::TlsStream;
use tokio_rustls::TlsConnector;

pub(crate) const MAX_BULK_BYTES: usize = 16 * 1024 * 1024;
pub(crate) const MAX_REPLY_BYTES: usize = MAX_BULK_BYTES;
pub(crate) const MAX_ARRAY_ITEMS: usize = 10_000;
pub(crate) const MAX_DEPTH: usize = 4;
pub(crate) const MAX_LINE_BYTES: usize = 64 * 1024;

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum RespValue {
    Null,
    SimpleString(String),
    Error(String),
    Integer(i64),
    Bulk(Vec<u8>),
    Array(Vec<RespValue>),
}

#[derive(Debug)]
pub(crate) enum RespErr {
    Protocol(&'static str),
    Command(String),
    Handshake(String),
    Io,
    Timeout,
    Tls,
}

fn sanitize_kind(msg: &str) -> &str {
    let token = msg.split(' ').next().unwrap_or("ERR");
    let bytes = token.as_bytes();
    let valid = !bytes.is_empty()
        && bytes.len() <= 32
        && bytes[0].is_ascii_uppercase()
        && bytes[1..]
            .iter()
            .all(|b| b.is_ascii_uppercase() || b.is_ascii_digit() || *b == b'_');
    if valid {
        token
    } else {
        "ERR"
    }
}

fn map_handshake_err(err: RespErr) -> RespErr {
    match err {
        RespErr::Command(msg) => RespErr::Handshake(msg),
        other => other,
    }
}

impl RespErr {
    fn kind_message(&self) -> String {
        match self {
            Self::Protocol(msg) => format!("protocol:{msg}"),
            Self::Command(msg) => format!("command:{}", sanitize_kind(msg)),
            Self::Handshake(msg) => format!("auth:{}", sanitize_kind(msg)),
            Self::Io => "io:connection failed".to_owned(),
            Self::Timeout => "timeout:timed out".to_owned(),
            Self::Tls => "tls:handshake failed".to_owned(),
        }
    }
}

impl From<RespErr> for PyErr {
    fn from(err: RespErr) -> Self {
        match err {
            RespErr::Protocol(msg) => PyValueError::new_err(format!("resp_protocol:{msg}")),
            _ => PyRuntimeError::new_err(err.kind_message()),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct RedisAddress {
    pub(crate) host: String,
    pub(crate) port: u16,
    pub(crate) username: Option<String>,
    pub(crate) password: Option<String>,
    pub(crate) db: u32,
    pub(crate) tls: bool,
}

fn percent_decode(raw: &str) -> Result<String, PyErr> {
    let bytes = raw.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut idx = 0;
    while idx < bytes.len() {
        if bytes[idx] == b'%' {
            if idx + 2 >= bytes.len() {
                return Err(PyValueError::new_err(
                    "invalid percent-encoding in Redis URL",
                ));
            }
            let hex = std::str::from_utf8(&bytes[idx + 1..idx + 3])
                .map_err(|_| PyValueError::new_err("invalid percent-encoding in Redis URL"))?;
            let val = u8::from_str_radix(hex, 16)
                .map_err(|_| PyValueError::new_err("invalid percent-encoding in Redis URL"))?;
            out.push(val);
            idx += 3;
        } else {
            out.push(bytes[idx]);
            idx += 1;
        }
    }
    String::from_utf8(out).map_err(|_| PyValueError::new_err("Redis URL must be valid UTF-8"))
}

fn parse_authority(authority: &str) -> Result<(Option<String>, Option<String>, &str), PyErr> {
    let Some((creds, host_port)) = authority.rsplit_once('@') else {
        return Ok((None, None, authority));
    };
    let (user_raw, pass_raw) = match creds.split_once(':') {
        Some((u, p)) => (u, Some(p)),
        None => (creds, None),
    };
    let username = if user_raw.is_empty() {
        None
    } else {
        Some(percent_decode(user_raw)?)
    };
    let password = match pass_raw {
        Some(p) => Some(percent_decode(p)?),
        None => None,
    };
    Ok((username, password, host_port))
}

fn parse_host_port(host_port: &str) -> Result<(String, u16), PyErr> {
    if host_port.starts_with('[') {
        let Some(end) = host_port.find(']') else {
            return Err(PyValueError::new_err(
                "a Redis URL looks like redis://[user:pass@]host[:port][/db]",
            ));
        };
        let host = &host_port[1..end];
        let rest = &host_port[end + 1..];
        let port = parse_port_suffix(rest)?;
        return Ok((host.to_owned(), port));
    }
    match host_port.rsplit_once(':') {
        Some((host, port_str)) if !host.is_empty() => {
            let port: u16 = port_str
                .parse()
                .map_err(|_| PyValueError::new_err("the Redis URL port must be 1-65535"))?;
            if port == 0 {
                return Err(PyValueError::new_err("the Redis URL port must be 1-65535"));
            }
            Ok((host.to_owned(), port))
        }
        Some(_) => Err(PyValueError::new_err(
            "a Redis URL looks like redis://[user:pass@]host[:port][/db]",
        )),
        None if !host_port.is_empty() => Ok((host_port.to_owned(), 6379)),
        None => Err(PyValueError::new_err(
            "a Redis URL looks like redis://[user:pass@]host[:port][/db]",
        )),
    }
}

fn parse_port_suffix(rest: &str) -> Result<u16, PyErr> {
    if rest.is_empty() {
        return Ok(6379);
    }
    let Some(port_str) = rest.strip_prefix(':') else {
        return Err(PyValueError::new_err(
            "a Redis URL looks like redis://[user:pass@]host[:port][/db]",
        ));
    };
    let port: u16 = port_str
        .parse()
        .map_err(|_| PyValueError::new_err("the Redis URL port must be 1-65535"))?;
    if port == 0 {
        return Err(PyValueError::new_err("the Redis URL port must be 1-65535"));
    }
    Ok(port)
}

pub(crate) fn parse_url_inner(url: &str, tls: Option<bool>) -> Result<RedisAddress, PyErr> {
    let (scheme, rest) = url.split_once("://").ok_or_else(|| {
        PyValueError::new_err("a Redis URL looks like redis://[user:pass@]host[:port][/db]")
    })?;
    if scheme != "redis" && scheme != "rediss" {
        return Err(PyValueError::new_err(
            "a Redis URL looks like redis://[user:pass@]host[:port][/db]",
        ));
    }
    let no_query = rest.split(['?', '#']).next().unwrap_or(rest);
    let (authority, path) = match no_query.split_once('/') {
        Some((auth, p)) => (auth, p),
        None => (no_query, ""),
    };
    let (username, password, host_port) = parse_authority(authority)?;
    let (host, port) = parse_host_port(host_port)?;
    let db = if path.is_empty() {
        0
    } else {
        let parsed: i64 = path
            .parse()
            .map_err(|_| PyValueError::new_err("the Redis URL database must be an integer"))?;
        if parsed < 0 {
            return Err(PyValueError::new_err(
                "the Redis URL database must not be negative",
            ));
        }
        u32::try_from(parsed)
            .map_err(|_| PyValueError::new_err("the Redis URL database is too large"))?
    };
    Ok(RedisAddress {
        host,
        port,
        username,
        password,
        db,
        tls: tls.unwrap_or(scheme == "rediss"),
    })
}

pub(crate) struct ReplyBudget {
    bytes_left: usize,
    items_left: usize,
}

impl ReplyBudget {
    pub(crate) fn new() -> Self {
        Self {
            bytes_left: MAX_REPLY_BYTES,
            items_left: MAX_ARRAY_ITEMS,
        }
    }

    fn take_bytes(&mut self, size: usize) -> Result<(), RespErr> {
        self.bytes_left = self
            .bytes_left
            .checked_sub(size)
            .ok_or(RespErr::Protocol("reply exceeds its cumulative byte limit"))?;
        Ok(())
    }

    fn take_items(&mut self, count: usize) -> Result<(), RespErr> {
        self.items_left = self
            .items_left
            .checked_sub(count)
            .ok_or(RespErr::Protocol("reply exceeds its cumulative item limit"))?;
        Ok(())
    }
}

pub(crate) fn encode_command(args: &[&[u8]]) -> Vec<u8> {
    let mut out = Vec::with_capacity(64);
    out.extend_from_slice(format!("*{}\r\n", args.len()).as_bytes());
    for arg in args {
        out.extend_from_slice(format!("${}\r\n", arg.len()).as_bytes());
        out.extend_from_slice(arg);
        out.extend_from_slice(b"\r\n");
    }
    out
}

async fn read_line_crlf<R: AsyncBufRead + Unpin>(reader: &mut R) -> Result<Vec<u8>, RespErr> {
    let mut line = Vec::with_capacity(64);
    loop {
        let buf = reader.fill_buf().await.map_err(|_| RespErr::Io)?;
        if buf.is_empty() {
            return Err(RespErr::Io);
        }
        if let Some(pos) = buf.iter().position(|&b| b == b'\n') {
            if line.len() + pos + 1 > MAX_LINE_BYTES {
                return Err(RespErr::Protocol("reply line is too long"));
            }
            line.extend_from_slice(&buf[..=pos]);
            reader.consume(pos + 1);
            if !line.ends_with(b"\r\n") {
                return Err(RespErr::Protocol("reply line is not CRLF-terminated"));
            }
            line.truncate(line.len() - 2);
            return Ok(line);
        }
        if line.len() + buf.len() >= MAX_LINE_BYTES {
            return Err(RespErr::Protocol("reply line is too long"));
        }
        let len = buf.len();
        line.extend_from_slice(buf);
        reader.consume(len);
    }
}

fn parse_length(raw: &[u8], low: i64, limit: i64) -> Result<i64, RespErr> {
    let text = std::str::from_utf8(raw).map_err(|_| RespErr::Protocol("invalid reply length"))?;
    let size: i64 = text
        .parse()
        .map_err(|_| RespErr::Protocol("invalid reply length"))?;
    if size < low || size > limit {
        return Err(RespErr::Protocol("reply length exceeds its size limit"));
    }
    Ok(size)
}

async fn read_bulk<R: AsyncBufRead + Unpin>(
    reader: &mut R,
    header: &[u8],
    budget: &mut ReplyBudget,
) -> Result<RespValue, RespErr> {
    let size = parse_length(header, -1, MAX_BULK_BYTES as i64)?;
    if size == -1 {
        return Ok(RespValue::Null);
    }
    let size = size as usize;
    budget.take_bytes(size)?;
    let mut buf = vec![0u8; size + 2];
    reader.read_exact(&mut buf).await.map_err(|_| RespErr::Io)?;
    if &buf[size..] != b"\r\n" {
        return Err(RespErr::Protocol("bulk reply is not terminated"));
    }
    buf.truncate(size);
    Ok(RespValue::Bulk(buf))
}

fn read_simple(kind: u8, rest: &[u8]) -> Result<RespValue, RespErr> {
    match kind {
        b':' => Ok(RespValue::Integer(parse_length(rest, i64::MIN, i64::MAX)?)),
        b'+' => Ok(RespValue::SimpleString(
            String::from_utf8_lossy(rest).into_owned(),
        )),
        b'-' => Ok(RespValue::Error(String::from_utf8_lossy(rest).into_owned())),
        _ => Err(RespErr::Protocol("unknown reply type")),
    }
}

pub(crate) fn read_reply<'a, R: AsyncBufRead + Unpin + Send>(
    reader: &'a mut R,
    depth: usize,
    budget: &'a mut ReplyBudget,
) -> Pin<Box<dyn Future<Output = Result<RespValue, RespErr>> + Send + 'a>> {
    Box::pin(async move {
        if depth > MAX_DEPTH {
            return Err(RespErr::Protocol("reply is nested too deeply"));
        }
        let line = read_line_crlf(reader).await?;
        budget.take_bytes(line.len() + 2)?;
        if line.is_empty() {
            return Err(RespErr::Protocol("empty reply line"));
        }
        let kind = line[0];
        let rest = &line[1..];
        match kind {
            b'$' => read_bulk(reader, rest, budget).await,
            b'*' => {
                let size = parse_length(rest, -1, MAX_ARRAY_ITEMS as i64)?;
                if size == -1 {
                    return Ok(RespValue::Null);
                }
                let count = size as usize;
                budget.take_items(count)?;
                let mut items = Vec::with_capacity(count);
                for _ in 0..count {
                    items.push(read_reply(reader, depth + 1, budget).await?);
                }
                Ok(RespValue::Array(items))
            }
            _ => read_simple(kind, rest),
        }
    })
}

trait AsyncRw: AsyncRead + AsyncWrite + Unpin + Send {}
impl<T: AsyncRead + AsyncWrite + Unpin + Send> AsyncRw for T {}

struct RespConn {
    stream: BufReader<Box<dyn AsyncRw>>,
    generation: u64,
}

// ring is deprecated for lacking post-quantum key exchange; changing provider is
// a separate decision.
#[allow(deprecated)]
fn tls_config() -> &'static Arc<ClientConfig> {
    static CONFIG: OnceLock<Arc<ClientConfig>> = OnceLock::new();
    CONFIG.get_or_init(|| {
        let mut roots = RootCertStore::empty();
        roots.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
        Arc::new(
            ClientConfig::builder_with_provider(Arc::new(ring::default_provider()))
                .with_safe_default_protocol_versions()
                .expect("ring supports the default protocol versions")
                .with_root_certificates(roots)
                .with_no_client_auth(),
        )
    })
}

impl RespConn {
    async fn open(address: &RedisAddress, generation: u64) -> Result<Self, RespErr> {
        let tcp = TcpStream::connect((address.host.as_str(), address.port))
            .await
            .map_err(|_| RespErr::Io)?;
        let boxed: Box<dyn AsyncRw> = if address.tls {
            let server_name =
                ServerName::try_from(address.host.clone()).map_err(|_| RespErr::Tls)?;
            let tls: TlsStream<TcpStream> = TlsConnector::from(Arc::clone(tls_config()))
                .connect(server_name, tcp)
                .await
                .map_err(|_| RespErr::Tls)?;
            Box::new(tls)
        } else {
            Box::new(tcp)
        };
        let mut conn = Self {
            stream: BufReader::new(boxed),
            generation,
        };
        conn.handshake(address).await?;
        Ok(conn)
    }

    /// Non-blocking liveness probe for an idle RESP2 connection.
    ///
    /// A healthy idle connection has no buffered unread bytes and yields
    /// `Poll::Pending` on read; EOF, an I/O error or unexpected bytes from the
    /// peer all mean the connection must be dropped before sending a command.
    fn is_alive(&mut self) -> bool {
        if !self.stream.buffer().is_empty() {
            return false;
        }
        let mut probe = [0u8; 1];
        let mut read_buf = ReadBuf::new(&mut probe);
        let mut cx = Context::from_waker(Waker::noop());
        matches!(
            Pin::new(&mut self.stream).poll_read(&mut cx, &mut read_buf),
            Poll::Pending
        )
    }

    async fn handshake(&mut self, address: &RedisAddress) -> Result<(), RespErr> {
        if let Some(password) = &address.password {
            let reply = if let Some(user) = &address.username {
                self.command(&[b"AUTH", user.as_bytes(), password.as_bytes()])
                    .await
            } else {
                self.command(&[b"AUTH", password.as_bytes()]).await
            };
            reply.map_err(map_handshake_err)?;
        }
        if address.db > 0 {
            let db_str = address.db.to_string();
            self.command(&[b"SELECT", db_str.as_bytes()])
                .await
                .map_err(map_handshake_err)?;
        }
        Ok(())
    }

    async fn command(&mut self, args: &[&[u8]]) -> Result<RespValue, RespErr> {
        let encoded = encode_command(args);
        self.stream
            .get_mut()
            .write_all(&encoded)
            .await
            .map_err(|_| RespErr::Io)?;
        self.stream
            .get_mut()
            .flush()
            .await
            .map_err(|_| RespErr::Io)?;
        let mut budget = ReplyBudget::new();
        let reply = read_reply(&mut self.stream, 0, &mut budget).await?;
        if let RespValue::Error(msg) = reply {
            return Err(RespErr::Command(msg));
        }
        Ok(reply)
    }

    async fn transaction(&mut self, cmds: &[Vec<Vec<u8>>]) -> Result<Vec<RespValue>, RespErr> {
        let mut payload = encode_command(&[b"MULTI"]);
        for cmd in cmds {
            let refs: Vec<&[u8]> = cmd.iter().map(Vec::as_slice).collect();
            payload.extend_from_slice(&encode_command(&refs));
        }
        payload.extend_from_slice(&encode_command(&[b"EXEC"]));
        self.stream
            .get_mut()
            .write_all(&payload)
            .await
            .map_err(|_| RespErr::Io)?;
        self.stream
            .get_mut()
            .flush()
            .await
            .map_err(|_| RespErr::Io)?;
        let mut budget = ReplyBudget::new();
        for index in 0..=cmds.len() {
            let expected = if index == 0 { "OK" } else { "QUEUED" };
            match read_reply(&mut self.stream, 0, &mut budget).await? {
                RespValue::SimpleString(value) if value == expected => {}
                _ => return Err(RespErr::Protocol("unexpected transaction reply")),
            }
        }
        // The EXEC envelope adds one item per command around their replies.
        budget.items_left = budget.items_left.saturating_add(cmds.len());
        match read_reply(&mut self.stream, 0, &mut budget).await? {
            RespValue::Array(items) if items.len() == cmds.len() => {
                if let Some(msg) = items.iter().find_map(|item| match item {
                    RespValue::Error(msg) => Some(msg.clone()),
                    _ => None,
                }) {
                    return Err(RespErr::Command(msg));
                }
                Ok(items)
            }
            RespValue::Error(msg) => Err(RespErr::Command(msg)),
            _ => Err(RespErr::Protocol("unexpected EXEC reply")),
        }
    }
}

struct PoolState {
    idle: Vec<RespConn>,
    closed: bool,
    generation: u64,
}

fn take_live_conn(guard: &mut PoolState) -> Option<RespConn> {
    while let Some(mut conn) = guard.idle.pop() {
        if conn.is_alive() {
            return Some(conn);
        }
    }
    None
}

async fn return_conn(pool: &Mutex<PoolState>, conn: Option<RespConn>) {
    if let Some(c) = conn {
        let mut guard = pool.lock().await;
        if !guard.closed && c.generation == guard.generation {
            guard.idle.push(c);
        }
    }
}

async fn evict_stale_generation(pool: &Mutex<PoolState>, failed_gen: u64) {
    let mut guard = pool.lock().await;
    if guard.generation == failed_gen {
        guard.generation = guard.generation.saturating_add(1);
    }
    guard.idle.retain(|c| c.generation > failed_gen);
}

/// A clone of a client's bounded pool, so another native component (the rate
/// limit store) shares its connections, timeout and closed state.
#[derive(Clone)]
pub(crate) struct RedisHandle {
    address: RedisAddress,
    timeout: Duration,
    slots: Arc<Semaphore>,
    pool: Arc<Mutex<PoolState>>,
}

impl RedisHandle {
    /// Run one `EVAL` on the pool; the reply is bounded like every other.
    pub(crate) async fn eval(
        &self,
        script: Vec<u8>,
        keys: Vec<Vec<u8>>,
        args: Vec<Vec<u8>>,
    ) -> Result<RespValue, RespErr> {
        let count = keys.len().to_string().into_bytes();
        RedisClient::run_op(
            &self.address,
            self.timeout,
            &self.slots,
            &self.pool,
            move |conn| {
                Box::pin(async move {
                    let mut parts: Vec<&[u8]> = vec![b"EVAL", &script, &count];
                    parts.extend(keys.iter().map(Vec::as_slice));
                    parts.extend(args.iter().map(Vec::as_slice));
                    conn.command(&parts).await
                })
            },
        )
        .await
    }
}

#[pyclass(frozen)]
pub(crate) struct RedisClient {
    address: RedisAddress,
    timeout: Duration,
    slots: Arc<Semaphore>,
    pool: Arc<Mutex<PoolState>>,
}

impl RedisClient {
    async fn run_op<F, T>(
        address: &RedisAddress,
        timeout: Duration,
        slots: &Semaphore,
        pool: &Mutex<PoolState>,
        op: F,
    ) -> Result<T, RespErr>
    where
        F: for<'a> FnOnce(
            &'a mut RespConn,
        ) -> Pin<Box<dyn Future<Output = Result<T, RespErr>> + Send + 'a>>,
    {
        let deadline = tokio::time::Instant::now()
            .checked_add(timeout)
            .ok_or(RespErr::Timeout)?;
        let _permit = tokio::time::timeout_at(deadline, slots.acquire())
            .await
            .map_err(|_| RespErr::Timeout)?
            .map_err(|_| RespErr::Io)?;
        let (mut conn, conn_gen) = {
            let mut guard = pool.lock().await;
            if guard.closed {
                return Err(RespErr::Io);
            }
            let current_gen = guard.generation;
            let live = take_live_conn(&mut guard);
            let generation = live.as_ref().map_or(current_gen, |c| c.generation);
            (live, generation)
        };
        let work = async {
            let active = match conn.as_mut() {
                Some(existing) => existing,
                None => {
                    conn = Some(RespConn::open(address, conn_gen).await?);
                    conn.as_mut().expect("opened")
                }
            };
            op(active).await
        };
        let result = match tokio::time::timeout_at(deadline, work).await {
            Ok(res) => res,
            Err(_) => Err(RespErr::Timeout),
        };
        match result {
            Ok(val) => {
                return_conn(pool, conn).await;
                Ok(val)
            }
            Err(RespErr::Command(msg)) => {
                return_conn(pool, conn).await;
                Err(RespErr::Command(msg))
            }
            Err(err) => {
                evict_stale_generation(pool, conn_gen).await;
                Err(err)
            }
        }
    }

    pub(crate) fn handle(&self) -> RedisHandle {
        RedisHandle {
            address: self.address.clone(),
            timeout: self.timeout,
            slots: Arc::clone(&self.slots),
            pool: Arc::clone(&self.pool),
        }
    }

    fn future_run<'py, F, T>(&self, py: Python<'py>, op: F) -> PyResult<Bound<'py, PyAny>>
    where
        F: for<'a> FnOnce(
                &'a mut RespConn,
            )
                -> Pin<Box<dyn Future<Output = Result<T, RespErr>> + Send + 'a>>
            + Send
            + 'static,
        T: for<'a> IntoPyObject<'a> + Send + 'static,
    {
        let address = self.address.clone();
        let timeout = self.timeout;
        let slots = Arc::clone(&self.slots);
        let pool = Arc::clone(&self.pool);
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            Self::run_op(&address, timeout, &slots, &pool, op)
                .await
                .map_err(PyErr::from)
        })
    }
}

const REPLACE_SCRIPT: &[u8] = b"local current = redis.call('GET', KEYS[1]) \
if ARGV[1] == '0' then if current then return 0 end \
elseif current ~= ARGV[2] then return 0 end \
redis.call('SET', KEYS[1], ARGV[3], 'PX', ARGV[4]) return 1";

#[pymethods]
impl RedisClient {
    #[new]
    #[pyo3(signature = (url, *, tls=None, pool_size=8, timeout=2.0))]
    fn new(url: &str, tls: Option<bool>, pool_size: isize, timeout: f64) -> PyResult<Self> {
        let address = parse_url_inner(url, tls)?;
        let slots = usize::try_from(pool_size)
            .ok()
            .filter(|size| (1..=Semaphore::MAX_PERMITS).contains(size))
            .ok_or_else(|| {
                PyValueError::new_err(format!(
                    "Redis pool_size must be 1-{}",
                    Semaphore::MAX_PERMITS
                ))
            })?;
        let timeout = Duration::try_from_secs_f64(timeout)
            .ok()
            .filter(|duration| !duration.is_zero())
            .filter(|duration| std::time::Instant::now().checked_add(*duration).is_some())
            .ok_or_else(|| {
                PyValueError::new_err(
                    "Redis timeout must be a positive finite duration within clock range",
                )
            })?;
        Ok(Self {
            address,
            timeout,
            slots: Arc::new(Semaphore::new(slots)),
            pool: Arc::new(Mutex::new(PoolState {
                idle: Vec::new(),
                closed: false,
                generation: 0,
            })),
        })
    }

    fn aclose<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let pool = Arc::clone(&self.pool);
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let mut guard = pool.lock().await;
            guard.closed = true;
            guard.idle.clear();
            Ok(())
        })
    }

    fn get_bytes<'py>(&self, py: Python<'py>, key: String) -> PyResult<Bound<'py, PyAny>> {
        self.future_run(py, move |conn| {
            Box::pin(async move {
                match conn.command(&[b"GET", key.as_bytes()]).await? {
                    RespValue::Null => Ok(None),
                    RespValue::Bulk(b) => Ok(Some(b)),
                    _ => Err(RespErr::Protocol("unexpected Redis reply")),
                }
            })
        })
    }

    fn set_bytes<'py>(
        &self,
        py: Python<'py>,
        key: String,
        value: Vec<u8>,
        ttl_ms: u64,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.future_run(py, move |conn| {
            Box::pin(async move {
                let ttl_str = ttl_ms.to_string();
                conn.command(&[b"SET", key.as_bytes(), &value, b"PX", ttl_str.as_bytes()])
                    .await?;
                Ok(())
            })
        })
    }

    #[pyo3(signature = (key, value, ttl_ms, mode=""))]
    fn set_bytes_when<'py>(
        &self,
        py: Python<'py>,
        key: String,
        value: Vec<u8>,
        ttl_ms: u64,
        mode: &str,
    ) -> PyResult<Bound<'py, PyAny>> {
        let flag = match mode {
            "" => None,
            "nx" => Some(b"NX".as_slice()),
            "xx" => Some(b"XX".as_slice()),
            _ => return Err(PyValueError::new_err("mode must be '', 'nx', or 'xx'")),
        };
        self.future_run(py, move |conn| {
            Box::pin(async move {
                let ttl_str = ttl_ms.to_string();
                let mut args: Vec<&[u8]> =
                    vec![b"SET", key.as_bytes(), &value, b"PX", ttl_str.as_bytes()];
                if let Some(cond) = flag {
                    args.push(cond);
                }
                match conn.command(&args).await? {
                    RespValue::SimpleString(_) => Ok(true),
                    RespValue::Null => Ok(false),
                    _ => Err(RespErr::Protocol("unexpected Redis reply")),
                }
            })
        })
    }

    fn exists<'py>(&self, py: Python<'py>, key: String) -> PyResult<Bound<'py, PyAny>> {
        self.future_run(py, move |conn| {
            Box::pin(async move {
                match conn.command(&[b"EXISTS", key.as_bytes()]).await? {
                    RespValue::Integer(n) => Ok(n > 0),
                    _ => Err(RespErr::Protocol("unexpected Redis reply")),
                }
            })
        })
    }

    fn expire<'py>(
        &self,
        py: Python<'py>,
        key: String,
        ttl_ms: u64,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.future_run(py, move |conn| {
            Box::pin(async move {
                let ttl_str = ttl_ms.to_string();
                match conn
                    .command(&[b"PEXPIRE", key.as_bytes(), ttl_str.as_bytes()])
                    .await?
                {
                    RespValue::Integer(n) => Ok(n == 1),
                    _ => Err(RespErr::Protocol("unexpected Redis reply")),
                }
            })
        })
    }

    fn update_hash<'py>(
        &self,
        py: Python<'py>,
        key: String,
        flat: Vec<String>,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.future_run(py, move |conn| {
            Box::pin(async move {
                let mut args: Vec<Vec<u8>> = Vec::with_capacity(5 + flat.len());
                args.push(b"EVAL".to_vec());
                args.push(b"if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end for i=1,#ARGV,1000 do redis.call('HSET', KEYS[1], unpack(ARGV, i, math.min(i+999,#ARGV))) end return 1".to_vec());
                args.push(b"1".to_vec());
                args.push(key.into_bytes());
                for item in flat {
                    args.push(item.into_bytes());
                }
                let refs: Vec<&[u8]> = args.iter().map(Vec::as_slice).collect();
                match conn.command(&refs).await? {
                    RespValue::Integer(n) if n == 0 || n == 1 => Ok(n == 1),
                    _ => Err(RespErr::Protocol("unexpected Redis reply")),
                }
            })
        })
    }

    /// Store `value` only while the key still holds `expected` (`None`: no
    /// key). One script, so no connection is held between the read and the write.
    #[pyo3(signature = (key, expected, value, ttl_ms))]
    fn replace_bytes<'py>(
        &self,
        py: Python<'py>,
        key: String,
        expected: Option<Vec<u8>>,
        value: Vec<u8>,
        ttl_ms: u64,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.future_run(py, move |conn| {
            Box::pin(async move {
                let ttl = ttl_ms.to_string();
                let present: &[u8] = if expected.is_some() { b"1" } else { b"0" };
                let args: [&[u8]; 8] = [
                    b"EVAL",
                    REPLACE_SCRIPT,
                    b"1",
                    key.as_bytes(),
                    present,
                    expected.as_deref().unwrap_or_default(),
                    &value,
                    ttl.as_bytes(),
                ];
                match conn.command(&args).await? {
                    RespValue::Integer(n) if n == 0 || n == 1 => Ok(n == 1),
                    _ => Err(RespErr::Protocol("unexpected Redis reply")),
                }
            })
        })
    }

    /// Run a fixed Lua script on the pool and return its reply as plain values.
    /// Applications never pass scripts: the sessions adapter does.
    fn eval_script<'py>(
        &self,
        py: Python<'py>,
        script: Vec<u8>,
        keys: Vec<Vec<u8>>,
        args: Vec<Vec<u8>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let handle = self.handle();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let reply = handle.eval(script, keys, args).await.map_err(PyErr::from)?;
            Python::attach(|py| resp_to_py(py, reply))
        })
    }

    fn publish<'py>(
        &self,
        py: Python<'py>,
        channel: String,
        message: Vec<u8>,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.future_run(py, move |conn| {
            Box::pin(async move {
                match conn
                    .command(&[b"PUBLISH", channel.as_bytes(), &message])
                    .await?
                {
                    RespValue::Integer(n) => Ok(n),
                    _ => Err(RespErr::Protocol("unexpected Redis reply")),
                }
            })
        })
    }

    fn scan_keys<'py>(
        &self,
        py: Python<'py>,
        prefix: String,
        limit: usize,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.future_run(py, move |conn| {
            Box::pin(async move {
                let pattern = format!("{}*", escape_glob(&prefix));
                let mut cursor = b"0".to_vec();
                let mut found: Vec<String> = Vec::new();
                for _ in 0..1_000 {
                    let (next, keys) = scan_page(conn, &cursor, &pattern).await?;
                    if push_unique(&mut found, keys, limit)? {
                        return Ok(found);
                    }
                    if next == b"0" {
                        break;
                    }
                    cursor = next;
                }
                Ok(found)
            })
        })
    }

    fn delete<'py>(&self, py: Python<'py>, key: String) -> PyResult<Bound<'py, PyAny>> {
        self.future_run(py, move |conn| {
            Box::pin(async move {
                match conn.command(&[b"DEL", key.as_bytes()]).await? {
                    RespValue::Integer(n) => Ok(n == 1),
                    _ => Err(RespErr::Protocol("unexpected Redis reply")),
                }
            })
        })
    }

    #[pyo3(signature = (key, max_value_bytes = MAX_BULK_BYTES))]
    fn pop_bytes<'py>(
        &self,
        py: Python<'py>,
        key: String,
        max_value_bytes: usize,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.future_run(py, move |conn| {
            Box::pin(async move {
                let script = b"local v = redis.call('GET', KEYS[1]) if not v then return nil end if #v > tonumber(ARGV[1]) then return -1 end redis.call('DEL', KEYS[1]) return v";
                let limit_str = max_value_bytes.to_string();
                let args: [&[u8]; 5] = [
                    b"EVAL",
                    script,
                    b"1",
                    key.as_bytes(),
                    limit_str.as_bytes(),
                ];
                match conn.command(&args).await? {
                    RespValue::Null => Ok((false, None)),
                    RespValue::Integer(-1) => Ok((true, None)),
                    RespValue::Bulk(b) => Ok((false, Some(b))),
                    _ => Err(RespErr::Protocol("unexpected Redis reply")),
                }
            })
        })
    }

    fn ttl<'py>(&self, py: Python<'py>, key: String) -> PyResult<Bound<'py, PyAny>> {
        self.future_run(py, move |conn| {
            Box::pin(async move {
                match conn.command(&[b"PTTL", key.as_bytes()]).await? {
                    RespValue::Integer(ms) if ms > 0 => Ok(Some(ms as f64 / 1000.0)),
                    RespValue::Integer(0) => Ok(Some(0.0)),
                    RespValue::Integer(_) => Ok(None),
                    _ => Err(RespErr::Protocol("unexpected Redis reply")),
                }
            })
        })
    }

    fn ping<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        self.future_run(py, move |conn| {
            Box::pin(async move {
                match conn.command(&[b"PING"]).await? {
                    RespValue::SimpleString(s) => Ok(s == "PONG"),
                    _ => Ok(false),
                }
            })
        })
    }

    fn set_hash<'py>(
        &self,
        py: Python<'py>,
        key: String,
        flat: Vec<String>,
        ttl_ms: u64,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.future_run(py, move |conn| {
            Box::pin(async move {
                let mut hset = Vec::with_capacity(2 + flat.len());
                hset.push(b"HSET".to_vec());
                hset.push(key.as_bytes().to_vec());
                for item in flat {
                    hset.push(item.into_bytes());
                }
                let cmds = vec![
                    vec![b"DEL".to_vec(), key.as_bytes().to_vec()],
                    hset,
                    vec![
                        b"PEXPIRE".to_vec(),
                        key.as_bytes().to_vec(),
                        ttl_ms.to_string().into_bytes(),
                    ],
                ];
                let replies = conn.transaction(&cmds).await?;
                if !matches!(
                    replies.as_slice(),
                    [
                        RespValue::Integer(_),
                        RespValue::Integer(_),
                        RespValue::Integer(1)
                    ]
                ) {
                    return Err(RespErr::Protocol("unexpected hash transaction result"));
                }
                Ok(())
            })
        })
    }

    fn get_hash<'py>(&self, py: Python<'py>, key: String) -> PyResult<Bound<'py, PyAny>> {
        self.future_run(py, move |conn| {
            Box::pin(async move {
                match conn.command(&[b"HGETALL", key.as_bytes()]).await? {
                    RespValue::Array(items) => extract_bulk_list(items),
                    _ => Err(RespErr::Protocol("unexpected Redis reply")),
                }
            })
        })
    }

    fn pop_hash<'py>(&self, py: Python<'py>, key: String) -> PyResult<Bound<'py, PyAny>> {
        self.future_run(py, move |conn| {
            Box::pin(async move {
                let cmds = vec![
                    vec![b"HGETALL".to_vec(), key.as_bytes().to_vec()],
                    vec![b"DEL".to_vec(), key.as_bytes().to_vec()],
                ];
                let mut replies = conn.transaction(&cmds).await?;
                if replies.len() != 2 {
                    return Err(RespErr::Protocol("unexpected EXEC reply"));
                }
                match replies.remove(0) {
                    RespValue::Array(items) => extract_bulk_list(items),
                    _ => Err(RespErr::Protocol("unexpected Redis reply")),
                }
            })
        })
    }
}

/// One `SCAN` page: the next cursor and the raw keys of the reply.
async fn scan_page(
    conn: &mut RespConn,
    cursor: &[u8],
    pattern: &str,
) -> Result<(Vec<u8>, Vec<RespValue>), RespErr> {
    let reply = conn
        .command(&[
            b"SCAN",
            cursor,
            b"MATCH",
            pattern.as_bytes(),
            b"COUNT",
            b"100",
        ])
        .await?;
    let RespValue::Array(mut parts) = reply else {
        return Err(RespErr::Protocol("unexpected SCAN reply"));
    };
    if parts.len() != 2 {
        return Err(RespErr::Protocol("unexpected SCAN reply"));
    }
    let RespValue::Bulk(next_cursor) = parts.remove(0) else {
        return Err(RespErr::Protocol("unexpected SCAN cursor"));
    };
    let RespValue::Array(keys) = parts.remove(0) else {
        return Err(RespErr::Protocol("unexpected SCAN keys"));
    };
    Ok((next_cursor, keys))
}

/// Adds the new UTF-8 keys of a `SCAN` page to `found`; true once `limit` is reached.
fn push_unique(
    found: &mut Vec<String>,
    keys: Vec<RespValue>,
    limit: usize,
) -> Result<bool, RespErr> {
    for item in keys {
        let RespValue::Bulk(raw) = item else { continue };
        let key = String::from_utf8(raw).map_err(|_| RespErr::Protocol("non-UTF-8 key in SCAN"))?;
        if !found.contains(&key) {
            found.push(key);
        }
        if found.len() >= limit {
            return Ok(true);
        }
    }
    Ok(false)
}

fn escape_glob(prefix: &str) -> String {
    let mut out = String::with_capacity(prefix.len());
    for ch in prefix.chars() {
        if matches!(ch, '*' | '?' | '[' | ']' | '\\') {
            out.push('\\');
        }
        out.push(ch);
    }
    out
}

fn extract_bulk_list(items: Vec<RespValue>) -> Result<Option<Vec<Vec<u8>>>, RespErr> {
    if items.is_empty() {
        return Ok(None);
    }
    let mut out = Vec::with_capacity(items.len());
    for item in items {
        match item {
            RespValue::Bulk(b) => out.push(b),
            _ => return Err(RespErr::Protocol("unexpected Redis reply")),
        }
    }
    Ok(Some(out))
}

type ParsedRedisUrl = (String, u16, Option<String>, Option<String>, u32, bool);

#[pyfunction]
#[pyo3(signature = (url, *, tls=None))]
pub(crate) fn parse_redis_url(url: &str, tls: Option<bool>) -> PyResult<ParsedRedisUrl> {
    let parsed = parse_url_inner(url, tls)?;
    Ok((
        parsed.host,
        parsed.port,
        parsed.username,
        parsed.password,
        parsed.db,
        parsed.tls,
    ))
}

#[pyfunction]
pub(crate) fn encode_resp_command(args: Vec<Py<PyAny>>, py: Python<'_>) -> PyResult<Py<PyBytes>> {
    let mut raw_args: Vec<Vec<u8>> = Vec::with_capacity(args.len());
    for arg in args {
        let bound = arg.bind(py);
        if let Ok(b) = bound.extract::<Vec<u8>>() {
            raw_args.push(b);
        } else {
            let s: String = bound.str()?.extract()?;
            raw_args.push(s.into_bytes());
        }
    }
    let refs: Vec<&[u8]> = raw_args.iter().map(Vec::as_slice).collect();
    Ok(PyBytes::new(py, &encode_command(&refs)).unbind())
}

fn resp_to_py(py: Python<'_>, val: RespValue) -> PyResult<Py<PyAny>> {
    match val {
        RespValue::Null => Ok(py.None()),
        RespValue::SimpleString(s) => Ok(s.into_pyobject(py)?.into_any().unbind()),
        RespValue::Integer(n) => Ok(n.into_pyobject(py)?.into_any().unbind()),
        RespValue::Bulk(b) => Ok(PyBytes::new(py, &b).into_any().unbind()),
        RespValue::Error(msg) => Ok(("ERR", msg).into_pyobject(py)?.into_any().unbind()),
        RespValue::Array(items) => {
            let mut out = Vec::with_capacity(items.len());
            for item in items {
                out.push(resp_to_py(py, item)?);
            }
            Ok(out.into_pyobject(py)?.into_any().unbind())
        }
    }
}

#[pyfunction]
pub(crate) fn parse_resp_reply(data: &[u8], py: Python<'_>) -> PyResult<Py<PyAny>> {
    let rt = pyo3_async_runtimes::tokio::get_runtime();
    let val = rt
        .block_on(async move {
            let mut reader = BufReader::new(data);
            let mut budget = ReplyBudget::new();
            read_reply(&mut reader, 0, &mut budget).await
        })
        .map_err(PyErr::from)?;
    resp_to_py(py, val)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<RedisClient>()?;
    m.add_function(wrap_pyfunction!(parse_redis_url, m)?)?;
    m.add_function(wrap_pyfunction!(encode_resp_command, m)?)?;
    m.add_function(wrap_pyfunction!(parse_resp_reply, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    async fn parse(raw: &[u8]) -> Result<RespValue, RespErr> {
        let mut reader = BufReader::new(raw);
        let mut budget = ReplyBudget::new();
        read_reply(&mut reader, 0, &mut budget).await
    }

    #[tokio::test]
    async fn reply_budget_includes_aggregate_lines() {
        let mut reader = BufReader::new(&b"*2\r\n+abc\r\n+def\r\n"[..]);
        let mut budget = ReplyBudget {
            bytes_left: 12,
            items_left: 2,
        };
        assert!(matches!(
            read_reply(&mut reader, 0, &mut budget).await,
            Err(RespErr::Protocol(_))
        ));
    }

    #[tokio::test]
    async fn pool_wait_obeys_operation_deadline() {
        let address = parse_url_inner("redis://127.0.0.1:6379/0", None).unwrap();
        let slots = Semaphore::new(0);
        let pool = Mutex::new(PoolState {
            idle: vec![],
            closed: false,
            generation: 0,
        });
        let result =
            RedisClient::run_op(&address, Duration::from_millis(10), &slots, &pool, |_| {
                Box::pin(async { Ok(()) })
            })
            .await;
        assert!(matches!(result, Err(RespErr::Timeout)));
    }

    #[tokio::test]
    async fn parses_all_resp2_types() {
        assert_eq!(
            parse(b"+OK\r\n").await.unwrap(),
            RespValue::SimpleString("OK".into())
        );
        assert_eq!(parse(b":-42\r\n").await.unwrap(), RespValue::Integer(-42));
        assert_eq!(parse(b"$-1\r\n").await.unwrap(), RespValue::Null);
        assert_eq!(parse(b"*-1\r\n").await.unwrap(), RespValue::Null);
        assert_eq!(
            parse(b"$3\r\nabc\r\n").await.unwrap(),
            RespValue::Bulk(b"abc".to_vec())
        );
        assert_eq!(
            parse(b"*2\r\n$1\r\na\r\n:5\r\n").await.unwrap(),
            RespValue::Array(vec![RespValue::Bulk(b"a".to_vec()), RespValue::Integer(5),])
        );
        assert_eq!(
            parse(b"-ERR nope\r\n").await.unwrap(),
            RespValue::Error("ERR nope".into())
        );
    }

    #[tokio::test]
    async fn enforces_bounds_and_cumulative_budgets() {
        assert!(matches!(
            parse(b"$-999\r\n").await,
            Err(RespErr::Protocol(_))
        ));
        assert!(matches!(
            parse(b"*-999\r\n").await,
            Err(RespErr::Protocol(_))
        ));
        assert!(matches!(
            parse(b":9223372036854775808\r\n").await,
            Err(RespErr::Protocol(_))
        ));
        assert!(matches!(
            parse(b":-9223372036854775809\r\n").await,
            Err(RespErr::Protocol(_))
        ));
        let half = (MAX_BULK_BYTES / 2) + 1;
        let mut two_bulks = format!("*2\r\n${half}\r\n").into_bytes();
        two_bulks.extend(vec![b'x'; half]);
        two_bulks.extend_from_slice(format!("\r\n${half}\r\n").as_bytes());
        two_bulks.extend(vec![b'x'; half]);
        two_bulks.extend_from_slice(b"\r\n");
        assert!(matches!(parse(&two_bulks).await, Err(RespErr::Protocol(_))));
    }

    #[test]
    fn encodes_commands_without_changing_bytes() {
        assert_eq!(
            encode_command(&[b"SET", b"k", b"v\r\n"]),
            b"*3\r\n$3\r\nSET\r\n$1\r\nk\r\n$3\r\nv\r\n\r\n"
        );
    }

    #[test]
    fn sanitizes_command_and_handshake_error_kinds() {
        assert_eq!(
            RespErr::Command("NOPERM no permissions".into()).kind_message(),
            "command:NOPERM"
        );
        assert_eq!(
            RespErr::Command("WRONGTYPE bad type".into()).kind_message(),
            "command:WRONGTYPE"
        );
        assert_eq!(
            RespErr::Command("A_1 ok".into()).kind_message(),
            "command:A_1"
        );
        assert_eq!(
            RespErr::Command("lowercase secret".into()).kind_message(),
            "command:ERR"
        );
        assert_eq!(
            RespErr::Command("123BAD nope".into()).kind_message(),
            "command:ERR"
        );
        assert_eq!(
            RespErr::Command(String::new()).kind_message(),
            "command:ERR"
        );
        assert_eq!(
            RespErr::Command("A".repeat(33)).kind_message(),
            "command:ERR"
        );
        assert_eq!(
            RespErr::Handshake("WRONGPASS invalid".into()).kind_message(),
            "auth:WRONGPASS"
        );
        assert_eq!(
            RespErr::Handshake("bad_secret".into()).kind_message(),
            "auth:ERR"
        );
    }

    #[tokio::test]
    async fn eof_in_line_or_bulk_is_io_not_protocol() {
        assert!(matches!(parse(b"").await, Err(RespErr::Io)));
        assert!(matches!(parse(b"+OK").await, Err(RespErr::Io)));
        assert!(matches!(parse(b"$5\r\nab").await, Err(RespErr::Io)));
    }

    #[tokio::test]
    async fn handshake_auth_and_select_errors_map_to_handshake() {
        use tokio::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = tokio::spawn(async move {
            let (mut sock, _) = listener.accept().await.unwrap();
            let mut buf = [0u8; 256];
            let _ = sock.read(&mut buf).await;
            let _ = sock
                .write_all(b"-WRONGPASS invalid username-password pair\r\n")
                .await;
        });
        let addr = parse_url_inner(&format!("redis://user:pw@127.0.0.1:{port}/0"), None).unwrap();
        let err = RespConn::open(&addr, 0).await.err().expect("must fail");
        assert!(matches!(err, RespErr::Handshake(_)));
        assert_eq!(err.kind_message(), "auth:WRONGPASS");
        server.await.unwrap();

        let listener2 = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port2 = listener2.local_addr().unwrap().port();
        let server2 = tokio::spawn(async move {
            let (mut sock, _) = listener2.accept().await.unwrap();
            let mut buf = [0u8; 256];
            let _ = sock.read(&mut buf).await;
            let _ = sock.write_all(b"+OK\r\n").await;
            let _ = sock.read(&mut buf).await;
            let _ = sock.write_all(b"-ERR DB index is out of range\r\n").await;
        });
        let addr2 = parse_url_inner(&format!("redis://user:pw@127.0.0.1:{port2}/2"), None).unwrap();
        let err2 = RespConn::open(&addr2, 0).await.err().expect("must fail");
        assert!(matches!(err2, RespErr::Handshake(_)));
        assert_eq!(err2.kind_message(), "auth:ERR");
        server2.await.unwrap();
    }

    #[tokio::test]
    async fn is_alive_detects_peer_close_on_idle_connection() {
        use tokio::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let (close_tx, close_rx) = tokio::sync::oneshot::channel::<()>();
        let server = tokio::spawn(async move {
            let (sock, _) = listener.accept().await.unwrap();
            let _ = close_rx.await;
            drop(sock);
        });
        let addr = parse_url_inner(&format!("redis://127.0.0.1:{port}/0"), None).unwrap();
        let mut conn = RespConn::open(&addr, 0).await.unwrap();
        assert!(conn.is_alive());
        let _ = close_tx.send(());
        server.await.unwrap();
        tokio::time::sleep(Duration::from_millis(20)).await;
        assert!(!conn.is_alive());
    }
}
