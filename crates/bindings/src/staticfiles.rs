//! Static files: the manifest of a served directory, built once when a worker
//! starts, and the answer to one request for a file in it.
//!
//! The manifest maps each URL key (the `/`-joined path relative to the root,
//! byte for byte) to the real path of a regular file. A request is an exact
//! lookup in it, so no request path ever reaches the file system: `..`, a
//! decoded `/`, a dotfile, a case variant or a Windows name is simply not a
//! key. The walk skips every name that starts with `.`, every name a URL key
//! cannot carry the same way on every platform, and every symbolic link that
//! leaves the root, names a directory or reaches a dotfile.
//!
//! Each answer opens the stored real path again, takes the validators from the
//! `fstat` of that open handle and applies the RFC 9110 conditional rules. On
//! Unix the open walks down from a descriptor of the root, taken when the
//! manifest is built, one component at a time with `openat` and `O_NOFOLLOW`,
//! so a file or a directory swapped for a link after startup is not followed. At most [`MAX_OPENS`] opens run at once in the process;
//! beyond that the answer fails at once with `FileLookupBusy`.

use std::collections::HashMap;
#[cfg(unix)]
use std::ffi::CString;
use std::ffi::OsStr;
use std::fmt;
use std::fs::{File, FileType, Metadata, OpenOptions};
use std::io;
#[cfg(unix)]
use std::os::fd::OwnedFd;
use std::path::{Component, Path, PathBuf};
use std::sync::{Arc, OnceLock};
use std::time::UNIX_EPOCH;

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use time::format_description::BorrowedFormatItem;
use time::macros::format_description;
use time::{OffsetDateTime, PrimitiveDateTime};

use crate::completion;
use crate::filelocate::{FileLookupBusy, Place, Places};

/// The most files one mount serves; a larger tree stops startup.
pub(crate) const MAX_STATIC_FILES: usize = 20_000;
/// The longest decoded tail looked up; a longer one is not found.
pub(crate) const MAX_TAIL_BYTES: usize = 4096;
/// Opens that may run at once, in the whole process, over every mount.
pub(crate) const MAX_OPENS: usize = 64;

type Header = (Vec<u8>, Vec<u8>);

const IMMUTABLE: &[u8] = b"public, max-age=31536000, immutable";
const REVALIDATE: &[u8] = b"no-cache";
// A protected mount's answer depends on the caller: no shared cache keeps it.
const PRIVATE_IMMUTABLE: &[u8] = b"private, max-age=31536000, immutable";
const PRIVATE_REVALIDATE: &[u8] = b"private, no-cache";
const SVG: &str = "image/svg+xml";
const XML: &str = "application/xml";
/// Sent with SVG and XML, which can run script when opened on their own.
const SANDBOX_POLICY: &[u8] =
    b"default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox";
const UNKNOWN_TYPE: &str = "application/octet-stream";

/// The type of each served extension, matched without case.
const TYPES: &[(&str, &str)] = &[
    ("css", "text/css; charset=utf-8"),
    ("js", "text/javascript; charset=utf-8"),
    ("mjs", "text/javascript; charset=utf-8"),
    ("json", "application/json"),
    ("map", "application/json"),
    ("webmanifest", "application/manifest+json"),
    ("html", "text/html; charset=utf-8"),
    ("htm", "text/html; charset=utf-8"),
    ("txt", "text/plain; charset=utf-8"),
    ("csv", "text/csv; charset=utf-8"),
    ("xml", XML),
    ("svg", SVG),
    ("png", "image/png"),
    ("jpg", "image/jpeg"),
    ("jpeg", "image/jpeg"),
    ("gif", "image/gif"),
    ("webp", "image/webp"),
    ("avif", "image/avif"),
    ("ico", "image/vnd.microsoft.icon"),
    ("woff", "font/woff"),
    ("woff2", "font/woff2"),
    ("ttf", "font/ttf"),
    ("otf", "font/otf"),
    ("wasm", "application/wasm"),
    ("pdf", "application/pdf"),
    ("mp4", "video/mp4"),
    ("webm", "video/webm"),
    ("mp3", "audio/mpeg"),
];

/// Windows device names, refused with any extension on every platform.
const DEVICES: &[&str] = &["CON", "PRN", "AUX", "NUL"];

const HTTP_DATE: &[BorrowedFormatItem<'static>] = format_description!(
    "[weekday repr:short], [day] [month repr:short] [year] [hour]:[minute]:[second] GMT"
);

pyo3::create_exception!(
    core,
    StaticDirectoryError,
    pyo3::exceptions::PyValueError,
    "The directory of a static mount cannot be served."
);

/// The content type of a key, from the extension of its last segment.
pub(crate) fn content_type(key: &str) -> &'static str {
    let name = key.rsplit('/').next().unwrap_or(key);
    name.rsplit_once('.')
        .and_then(|(_, extension)| {
            TYPES
                .iter()
                .find(|(known, _)| known.eq_ignore_ascii_case(extension))
        })
        .map_or(UNKNOWN_TYPE, |(_, found)| found)
}

/// `COM1`-`COM9` and `LPT1`-`LPT9`, without case.
fn numbered_device(stem: &str) -> bool {
    let bytes = stem.as_bytes();
    bytes.len() == 4
        && (stem[..3].eq_ignore_ascii_case("COM") || stem[..3].eq_ignore_ascii_case("LPT"))
        && (b'1'..=b'9').contains(&bytes[3])
}

/// The name as a key segment, or `None` when it is a dotfile or a name a URL
/// key cannot carry the same way on every platform.
fn portable_name(name: &OsStr) -> Option<&str> {
    let name = name.to_str()?;
    let refused = name.starts_with('.')
        || name.ends_with(['.', ' '])
        || name
            .chars()
            .any(|c| c.is_control() || "\\:*?\"<>|".contains(c));
    if refused {
        return None;
    }
    let stem = name.split('.').next().unwrap_or(name).trim_end();
    let device = DEVICES.iter().any(|d| d.eq_ignore_ascii_case(stem)) || numbered_device(stem);
    (!device).then_some(name)
}

/// Why a directory cannot be served.
#[derive(Debug)]
pub(crate) enum WalkError {
    Missing,
    NotDirectory,
    FilesystemRoot,
    TooMany(usize),
    Io(io::Error),
}

impl fmt::Display for WalkError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Missing => write!(f, "the directory does not exist"),
            Self::NotDirectory => write!(f, "the path is not a directory"),
            Self::FilesystemRoot => write!(f, "the file system root cannot be served"),
            Self::TooMany(limit) => write!(f, "the directory holds more than {limit} files"),
            Self::Io(error) => write!(f, "the directory cannot be read ({error})"),
        }
    }
}

/// The served directory: its real path and, on Unix, a descriptor opened when
/// the manifest is built, from which every file is opened.
#[derive(Debug)]
struct Root {
    path: PathBuf,
    #[cfg(unix)]
    directory: OwnedFd,
}

impl Root {
    #[cfg(unix)]
    fn open(path: PathBuf) -> io::Result<Self> {
        use std::os::unix::fs::OpenOptionsExt;
        let directory = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
            .open(&path)?
            .into();
        Ok(Self { path, directory })
    }

    #[cfg(not(unix))]
    fn open(path: PathBuf) -> io::Result<Self> {
        Ok(Self { path })
    }
}

/// One served file.
#[derive(Clone, Debug)]
pub(crate) struct Entry {
    /// The mount's root, which `real` lies under.
    root: Arc<Root>,
    pub(crate) real: PathBuf,
    pub(crate) mime: &'static str,
    /// The validator token when the manifest was built.
    token: String,
}

/// The files of one directory, by key.
#[derive(Debug)]
pub(crate) struct Manifest {
    root: Arc<Root>,
    entries: HashMap<String, Entry>,
}

/// `<mtime in ns, hex>-<size, hex>`: URL-safe, and the opaque part of the ETag.
fn token_of(meta: &Metadata) -> String {
    let nanos = meta
        .modified()
        .ok()
        .and_then(|at| at.duration_since(UNIX_EPOCH).ok())
        .map_or(0, |since| since.as_nanos());
    format!("{nanos:x}-{:x}", meta.len())
}

/// Whole seconds since the epoch of the modification time (0 before it).
fn modified_seconds(meta: &Metadata) -> i64 {
    meta.modified()
        .ok()
        .and_then(|at| at.duration_since(UNIX_EPOCH).ok())
        .map_or(0, |since| {
            i64::try_from(since.as_secs()).unwrap_or(i64::MAX)
        })
}

/// Whether a real path lies inside `root` without a component that starts
/// with `.`.
fn inside(root: &Path, real: &Path) -> bool {
    real.strip_prefix(root).is_ok_and(|relative| {
        relative.components().all(|part| match part {
            Component::Normal(name) => !name.as_encoded_bytes().starts_with(b"."),
            _ => false,
        })
    })
}

impl Manifest {
    pub(crate) fn walk(directory: &Path) -> Result<Self, WalkError> {
        Self::walk_limited(directory, MAX_STATIC_FILES)
    }

    fn walk_limited(directory: &Path, limit: usize) -> Result<Self, WalkError> {
        let root = directory
            .canonicalize()
            .map_err(|error| match error.kind() {
                io::ErrorKind::NotFound => WalkError::Missing,
                _ => WalkError::Io(error),
            })?;
        if !root.is_dir() {
            return Err(WalkError::NotDirectory);
        }
        if root.parent().is_none() {
            return Err(WalkError::FilesystemRoot);
        }
        let mut pending = vec![(root.clone(), String::new())];
        let mut manifest = Self {
            root: Arc::new(Root::open(root).map_err(WalkError::Io)?),
            entries: HashMap::new(),
        };
        while let Some((directory, prefix)) = pending.pop() {
            manifest.read(&directory, &prefix, limit, &mut pending)?;
        }
        Ok(manifest)
    }

    /// Add the files of one directory and queue its plain subdirectories.
    fn read(
        &mut self,
        directory: &Path,
        prefix: &str,
        limit: usize,
        pending: &mut Vec<(PathBuf, String)>,
    ) -> Result<(), WalkError> {
        for item in std::fs::read_dir(directory).map_err(WalkError::Io)? {
            let item = item.map_err(WalkError::Io)?;
            let file_name = item.file_name();
            let Some(name) = portable_name(&file_name) else {
                continue;
            };
            let key = if prefix.is_empty() {
                name.to_owned()
            } else {
                format!("{prefix}/{name}")
            };
            let kind = item.file_type().map_err(WalkError::Io)?;
            if kind.is_dir() {
                pending.push((item.path(), key));
                continue;
            }
            let Some((real, meta)) = self.served(&item.path(), kind) else {
                continue;
            };
            if self.entries.len() >= limit {
                return Err(WalkError::TooMany(limit));
            }
            let mime = content_type(&key);
            let token = token_of(&meta);
            let root = Arc::clone(&self.root);
            let entry = Entry {
                root,
                real,
                mime,
                token,
            };
            self.entries.insert(key, entry);
        }
        Ok(())
    }

    /// The real path and metadata of a regular file, or of a link to one that
    /// stays inside the root and reaches no dotfile.
    fn served(&self, path: &Path, kind: FileType) -> Option<(PathBuf, Metadata)> {
        if kind.is_file() {
            return path.metadata().ok().map(|meta| (path.to_path_buf(), meta));
        }
        if !kind.is_symlink() {
            return None;
        }
        let real = path.canonicalize().ok()?;
        let meta = real.metadata().ok()?;
        (meta.is_file() && inside(&self.root.path, &real)).then_some((real, meta))
    }

    /// The entry a decoded tail names; `None` for anything that is not a key.
    pub(crate) fn get(&self, tail: &str) -> Option<&Entry> {
        if tail.len() > MAX_TAIL_BYTES {
            return None;
        }
        self.entries.get(tail)
    }
}

/// What a request asks of a file, besides its key.
#[derive(Debug, Default)]
pub(crate) struct Ask {
    /// `GET` or `HEAD`: the only methods a validator applies to.
    pub(crate) safe: bool,
    pub(crate) if_none_match: Option<Vec<u8>>,
    pub(crate) if_modified_since: Option<Vec<u8>>,
    /// The raw `v` query value.
    pub(crate) version: Option<Vec<u8>>,
    /// The mount has an access policy: the answer is for one caller only.
    pub(crate) private: bool,
}

/// The answer for one entry.
#[derive(Debug)]
pub(crate) enum Served {
    /// Gone, replaced by a link, or not a regular file any more.
    Missing,
    NotModified(Vec<Header>),
    /// The open file and its `fstat`, with the answer's headers.
    Body(Vec<Header>, File, Metadata),
}

/// Open `name` in the directory `parent`, following no link in it.
#[cfg(unix)]
#[allow(unsafe_code)] // see the SAFETY comments in the body
fn open_at(parent: &OwnedFd, name: &OsStr, flags: libc::c_int) -> io::Result<OwnedFd> {
    use std::os::fd::{AsRawFd, FromRawFd};
    use std::os::unix::ffi::OsStrExt;
    let name =
        CString::new(name.as_bytes()).map_err(|_| io::Error::from(io::ErrorKind::InvalidInput))?;
    let flags = flags | libc::O_NOFOLLOW | libc::O_CLOEXEC;
    // SAFETY: `parent` is an open descriptor borrowed for the whole call and
    // `name` a NUL-terminated string that outlives it; `openat` only reads
    // them and keeps neither.
    let raw = unsafe { libc::openat(parent.as_raw_fd(), name.as_ptr(), flags) };
    if raw < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: `openat` succeeded, so `raw` is a new descriptor that nothing
    // else owns; the returned handle closes it.
    Ok(unsafe { OwnedFd::from_raw_fd(raw) })
}

/// Open `real` from the root's descriptor down, one component at a time with
/// `O_NOFOLLOW`: a directory or a file swapped for a link after startup is
/// not followed.
#[cfg(unix)]
fn open_beneath(root: &Root, real: &Path) -> io::Result<File> {
    let relative = real
        .strip_prefix(&root.path)
        .map_err(|_| io::Error::from(io::ErrorKind::NotFound))?;
    let mut opened: Option<OwnedFd> = None;
    let mut parts = relative.components().peekable();
    while let Some(Component::Normal(name)) = parts.next() {
        let parent = opened.as_ref().unwrap_or(&root.directory);
        if parts.peek().is_none() {
            return open_at(parent, name, libc::O_RDONLY).map(File::from);
        }
        let next = open_at(parent, name, libc::O_RDONLY | libc::O_DIRECTORY)?;
        opened = Some(next);
    }
    Err(io::Error::from(io::ErrorKind::NotFound))
}

#[cfg(not(unix))]
fn open_beneath(_root: &Root, real: &Path) -> io::Result<File> {
    OpenOptions::new().read(true).open(real)
}

/// Open an entry's file; it must still be a regular file.
pub(crate) fn open(entry: &Entry) -> io::Result<(File, Metadata)> {
    let file = open_beneath(&entry.root, &entry.real)?;
    let meta = file.metadata()?;
    if !meta.is_file() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "not a regular file",
        ));
    }
    Ok((file, meta))
}

/// A weak comparison of `If-None-Match` against the current token.
fn etag_matches(value: &[u8], token: &str) -> bool {
    let quoted = format!("\"{token}\"");
    String::from_utf8_lossy(value)
        .split(',')
        .map(str::trim)
        .any(|tag| tag == "*" || tag.strip_prefix("W/").unwrap_or(tag) == quoted)
}

/// Seconds since the epoch of an IMF-fixdate; `None` for anything else.
fn parse_http_date(value: &[u8]) -> Option<i64> {
    let text = std::str::from_utf8(value).ok()?;
    let at = PrimitiveDateTime::parse(text.trim(), HTTP_DATE).ok()?;
    Some(at.assume_utc().unix_timestamp())
}

fn http_date(seconds: i64) -> Vec<u8> {
    OffsetDateTime::from_unix_timestamp(seconds)
        .ok()
        .and_then(|at| at.format(HTTP_DATE).ok())
        .unwrap_or_default()
        .into_bytes()
}

/// RFC 9110: `If-None-Match` decides when present; otherwise
/// `If-Modified-Since`, when it parses.
fn unchanged(ask: &Ask, token: &str, modified: i64) -> bool {
    if !ask.safe {
        return false;
    }
    match &ask.if_none_match {
        Some(value) => etag_matches(value, token),
        None => ask
            .if_modified_since
            .as_deref()
            .and_then(parse_http_date)
            .is_some_and(|since| modified <= since),
    }
}

/// The status and headers for an entry whose open handle has `meta`.
pub(crate) fn conditional(entry: &Entry, meta: &Metadata, ask: &Ask) -> (u16, Vec<Header>) {
    let token = token_of(meta);
    let modified = modified_seconds(meta);
    let not_modified = unchanged(ask, &token, modified);
    let fresh = ask.version.as_deref() == Some(token.as_bytes());
    let cache = match (fresh, ask.private) {
        (true, false) => IMMUTABLE,
        (true, true) => PRIVATE_IMMUTABLE,
        (false, false) => REVALIDATE,
        (false, true) => PRIVATE_REVALIDATE,
    };
    let mut headers = Vec::with_capacity(5);
    if !not_modified {
        headers.push((b"content-type".to_vec(), entry.mime.as_bytes().to_vec()));
    }
    headers.push((b"etag".to_vec(), format!("W/\"{token}\"").into_bytes()));
    headers.push((b"last-modified".to_vec(), http_date(modified)));
    headers.push((b"cache-control".to_vec(), cache.to_vec()));
    if !not_modified && matches!(entry.mime, SVG | XML) {
        headers.push((b"content-security-policy".to_vec(), SANDBOX_POLICY.to_vec()));
    }
    (if not_modified { 304 } else { 200 }, headers)
}

/// Open the entry and answer the request. Blocking: run it off the loop.
pub(crate) fn serve(entry: &Entry, ask: &Ask) -> Served {
    let Ok((file, meta)) = open(entry) else {
        return Served::Missing;
    };
    match conditional(entry, &meta, ask) {
        (304, headers) => Served::NotModified(headers),
        (_, headers) => Served::Body(headers, file, meta),
    }
}

/// The process-wide places for static opens.
pub(crate) fn places() -> &'static Places {
    static PLACES: OnceLock<Places> = OnceLock::new();
    PLACES.get_or_init(|| Places::new(MAX_OPENS))
}

/// Serve `entry` on a blocking thread, holding `place` until it is opened.
pub(crate) async fn serve_blocking(place: Place, entry: Entry, ask: Ask) -> Option<Served> {
    tokio::task::spawn_blocking(move || {
        let _place = place;
        serve(&entry, &ask)
    })
    .await
    .ok()
}

/// The files of a directory to serve, read once when it is built.
#[pyclass(name = "StaticManifest", module = "hinoki.core", frozen)]
pub(crate) struct StaticManifest {
    pub(crate) inner: Arc<Manifest>,
}

#[pymethods]
impl StaticManifest {
    /// Walk `directory`; `StaticDirectoryError` when it cannot be served.
    #[new]
    fn new(py: Python<'_>, directory: PathBuf) -> PyResult<Self> {
        let manifest = py
            .detach(|| Manifest::walk(&directory))
            .map_err(|error| StaticDirectoryError::new_err(error.to_string()))?;
        Ok(Self {
            inner: Arc::new(manifest),
        })
    }

    /// The real path of the served directory.
    #[getter]
    fn root(&self) -> std::ffi::OsString {
        self.inner.root.path.clone().into_os_string()
    }

    /// The validator token of `name` when the manifest was built.
    fn token(&self, name: &str) -> Option<String> {
        self.inner.get(name).map(|entry| entry.token.clone())
    }

    fn __len__(&self) -> usize {
        self.inner.entries.len()
    }

    fn __contains__(&self, name: &str) -> bool {
        self.inner.get(name).is_some()
    }
}

type PyAnswer = (u16, Vec<(String, String)>, Option<std::ffi::OsString>);

fn text_headers(headers: Vec<Header>) -> Vec<(String, String)> {
    headers
        .into_iter()
        .map(|(name, value)| {
            (
                String::from_utf8_lossy(&name).into_owned(),
                String::from_utf8_lossy(&value).into_owned(),
            )
        })
        .collect()
}

fn py_answer(served: Option<Served>) -> PyAnswer {
    match served {
        None | Some(Served::Missing) => (404, Vec::new(), None),
        Some(Served::NotModified(headers)) => (304, text_headers(headers), None),
        Some(Served::Body(headers, file, meta)) => {
            // The Python lane sends the file by its path: close this handle now.
            drop((file, meta));
            (200, text_headers(headers), None)
        }
    }
}

/// Awaitable resolving to `(status, headers, real_path)`: `404` with no
/// headers for a tail that is not a key or a file that is gone, `304` with the
/// validators, or `200` with every header and the real path to send. Raises
/// `FileLookupBusy` at once when every place is taken. `private` (the mount
/// has an access policy) makes `cache-control` private.
#[pyfunction]
#[pyo3(signature = (manifest, tail, method, if_none_match=None, if_modified_since=None, version=None, *, private))]
#[allow(clippy::too_many_arguments)]
pub(crate) fn static_answer<'py>(
    py: Python<'py>,
    manifest: &StaticManifest,
    tail: &str,
    method: &str,
    if_none_match: Option<String>,
    if_modified_since: Option<String>,
    version: Option<String>,
    private: bool,
) -> PyResult<Bound<'py, PyAny>> {
    let entry = manifest.inner.get(tail).cloned();
    let place = match &entry {
        Some(_) => Some(
            places()
                .take()
                .ok_or_else(|| FileLookupBusy::new_err("every static file place is taken"))?,
        ),
        None => None,
    };
    let ask = Ask {
        safe: matches!(method, "GET" | "HEAD"),
        if_none_match: if_none_match.map(String::into_bytes),
        if_modified_since: if_modified_since.map(String::into_bytes),
        version: version.map(String::into_bytes),
        private,
    };
    let answer = async move {
        let (Some(entry), Some(place)) = (entry, place) else {
            return Ok::<_, ()>(py_answer(None));
        };
        let real = entry.real.clone();
        let served = serve_blocking(place, entry, ask).await;
        let mut answer = py_answer(served);
        if answer.0 == 200 {
            answer.2 = Some(real.into_os_string());
        }
        Ok(answer)
    };
    completion::submit_with(
        py,
        answer,
        |py, answer: PyAnswer| Ok(answer.into_pyobject(py)?.into_any().unbind()),
        (
            |_: Python<'_>, (): ()| PyRuntimeError::new_err("the static file answer failed"),
            |_: Python<'_>| PyRuntimeError::new_err("the static file task failed"),
        ),
    )
}

/// Test hook: set the number of static file places; returns the previous one.
#[pyfunction]
pub(crate) fn _static_places(limit: usize) -> PyResult<usize> {
    if limit == 0 {
        return Err(PyValueError::new_err("at least one place is needed"));
    }
    Ok(places().set_limit(limit))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<StaticManifest>()?;
    m.add_function(wrap_pyfunction!(static_answer, m)?)?;
    m.add_function(wrap_pyfunction!(_static_places, m)?)?;
    m.add(
        "StaticDirectoryError",
        m.py().get_type::<StaticDirectoryError>(),
    )?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A fresh directory holding the hostile tree of the design's table.
    struct Tree(PathBuf);

    impl Drop for Tree {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn write(root: &Path, name: &str, body: &str) {
        let path = root.join(name);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, body).unwrap();
    }

    fn tree() -> Tree {
        let base = std::env::temp_dir().join(format!("hinoki_static_{}", uuid::Uuid::new_v4()));
        let root = base.join("site");
        write(&root, "app.css", "body{}");
        write(&root, "sub/x.js", "x()");
        write(&root, ".env", "SECRET=1");
        write(&root, ".git/config", "[core]");
        write(&root, "img.svg", "<svg/>");
        write(&root, "deep/.hidden/inner.css", "a{}");
        write(&base, "outside.txt", "outside");
        #[cfg(unix)]
        {
            use std::os::unix::fs::symlink;
            symlink(base.join("outside.txt"), root.join("leak")).unwrap();
            symlink("..", root.join("up")).unwrap();
            symlink(".env", root.join("alias.css")).unwrap();
            symlink("app.css", root.join("same.css")).unwrap();
            symlink("sub", root.join("linked")).unwrap();
            symlink("deep/.hidden/inner.css", root.join("hidden.css")).unwrap();
        }
        Tree(base)
    }

    fn manifest(tree: &Tree) -> Manifest {
        Manifest::walk(&tree.0.join("site")).unwrap()
    }

    fn keys(manifest: &Manifest) -> Vec<&str> {
        let mut found: Vec<&str> = manifest.entries.keys().map(String::as_str).collect();
        found.sort_unstable();
        found
    }

    #[test]
    fn the_walk_keeps_regular_files_and_links_that_stay_inside() {
        let tree = tree();
        let manifest = manifest(&tree);
        let expected: &[&str] = if cfg!(unix) {
            &["app.css", "img.svg", "same.css", "sub/x.js"]
        } else {
            &["app.css", "img.svg", "sub/x.js"]
        };
        assert_eq!(keys(&manifest), expected);
        let root = tree.0.join("site").canonicalize().unwrap();
        assert_eq!(
            manifest.get("sub/x.js").unwrap().real,
            root.join("sub/x.js")
        );
        if cfg!(unix) {
            // A link is stored as the real path it resolves to.
            assert_eq!(manifest.get("same.css").unwrap().real, root.join("app.css"));
        }
    }

    #[test]
    fn hostile_tails_are_not_keys() {
        let tree = tree();
        let manifest = manifest(&tree);
        for tail in [
            "../app.py",
            "..",
            "sub/../app.css",
            "./app.css",
            "/app.css",
            "sub//x.js",
            "sub\\x.js",
            "app.css\0.png",
            "%2e%2e/app.css",
            ".env",
            ".ENV",
            ".git/config",
            "alias.css",
            "leak",
            "up/app.css",
            "linked/x.js",
            "hidden.css",
            "APP.CSS",
            "app.css::$DATA",
            "app.css.",
            "sub",
            "sub/",
            "",
        ] {
            assert!(manifest.get(tail).is_none(), "{tail:?}");
        }
        assert!(manifest.get(&"a/".repeat(2049)).is_none());
    }

    #[test]
    fn unportable_names_are_skipped() {
        for name in [
            "CON",
            "con.txt",
            "Aux.css",
            "nul",
            "COM1",
            "lpt9.js",
            "a:b",
            "a*b",
            "a?b",
            "a\"b",
            "a<b",
            "a>b",
            "a|b",
            "a\\b",
            "tab\there",
            "dot.",
            "space ",
            ".dot",
        ] {
            assert!(portable_name(OsStr::new(name)).is_none(), "{name:?}");
        }
        for name in [
            "app.css",
            "COM0",
            "COM10",
            "console.js",
            "auxiliary",
            "café.css",
        ] {
            assert_eq!(portable_name(OsStr::new(name)), Some(name));
        }
    }

    #[cfg(unix)]
    #[test]
    fn a_name_that_is_not_utf8_is_skipped_when_the_file_system_allows_it() {
        use std::os::unix::ffi::OsStrExt;
        let tree = tree();
        let site = tree.0.join("site");
        let made = std::fs::write(site.join(OsStr::from_bytes(b"bad\xff.css")), "x").is_ok();
        assert!(portable_name(OsStr::from_bytes(b"bad\xff.css")).is_none());
        let manifest = Manifest::walk(&site).unwrap();
        assert_eq!(manifest.entries.len(), 4, "made: {made}");
    }

    #[test]
    fn directories_that_cannot_be_served_are_refused() {
        let tree = tree();
        let missing = Manifest::walk(&tree.0.join("nothing"));
        assert!(matches!(missing, Err(WalkError::Missing)));
        let file = Manifest::walk(&tree.0.join("outside.txt"));
        assert!(matches!(file, Err(WalkError::NotDirectory)));
        let root = Manifest::walk(Path::new("/"));
        assert!(matches!(root, Err(WalkError::FilesystemRoot)));
        let many = Manifest::walk_limited(&tree.0.join("site"), 2);
        assert!(matches!(many, Err(WalkError::TooMany(2))));
        assert!(Manifest::walk_limited(&tree.0.join("site"), 4).is_ok());
        assert_eq!(
            WalkError::TooMany(MAX_STATIC_FILES).to_string(),
            "the directory holds more than 20000 files"
        );
    }

    #[test]
    fn an_empty_directory_serves_nothing() {
        let tree = tree();
        let empty = tree.0.join("empty");
        std::fs::create_dir(&empty).unwrap();
        assert!(Manifest::walk(&empty).unwrap().entries.is_empty());
    }

    #[test]
    fn the_type_comes_from_the_fixed_table() {
        assert_eq!(content_type("app.css"), "text/css; charset=utf-8");
        assert_eq!(content_type("sub/APP.JS"), "text/javascript; charset=utf-8");
        assert_eq!(content_type("m.mjs"), "text/javascript; charset=utf-8");
        assert_eq!(content_type("a.json"), "application/json");
        assert_eq!(content_type("a.js.map"), "application/json");
        assert_eq!(
            content_type("site.webmanifest"),
            "application/manifest+json"
        );
        assert_eq!(content_type("i.HTM"), "text/html; charset=utf-8");
        assert_eq!(content_type("i.svg"), "image/svg+xml");
        assert_eq!(content_type("f.woff2"), "font/woff2");
        assert_eq!(content_type("favicon.ico"), "image/vnd.microsoft.icon");
        assert_eq!(content_type("w.wasm"), "application/wasm");
        assert_eq!(content_type("archive.tar.gz"), UNKNOWN_TYPE);
        assert_eq!(content_type("README"), UNKNOWN_TYPE);
        assert_eq!(content_type("dir.css/file"), UNKNOWN_TYPE);
        for (extension, _) in TYPES {
            assert_ne!(content_type(&format!("x.{extension}")), UNKNOWN_TYPE);
        }
    }

    fn header<'a>(headers: &'a [Header], name: &str) -> Option<&'a str> {
        headers
            .iter()
            .find(|(n, _)| n == name.as_bytes())
            .map(|(_, v)| std::str::from_utf8(v).unwrap())
    }

    fn get(ask: Ask) -> Ask {
        Ask { safe: true, ..ask }
    }

    #[test]
    fn a_full_answer_carries_the_validators_and_the_type() {
        let tree = tree();
        let manifest = manifest(&tree);
        let entry = manifest.get("app.css").unwrap();
        let Served::Body(headers, _, meta) = serve(entry, &get(Ask::default())) else {
            panic!("expected a body");
        };
        assert_eq!(meta.len(), 6);
        let token = token_of(&meta);
        assert_eq!(token, entry.token);
        assert!(token.ends_with("-6"), "{token}");
        assert_eq!(
            header(&headers, "etag"),
            Some(format!("W/\"{token}\"").as_str())
        );
        assert_eq!(
            header(&headers, "content-type"),
            Some("text/css; charset=utf-8")
        );
        assert_eq!(header(&headers, "cache-control"), Some("no-cache"));
        let date = header(&headers, "last-modified").unwrap();
        assert!(date.ends_with(" GMT"), "{date}");
        assert_eq!(
            parse_http_date(date.as_bytes()),
            Some(modified_seconds(&meta))
        );
        assert_eq!(header(&headers, "content-security-policy"), None);
    }

    #[test]
    fn an_svg_is_sandboxed() {
        let tree = tree();
        let manifest = manifest(&tree);
        let Served::Body(headers, ..) =
            serve(manifest.get("img.svg").unwrap(), &get(Ask::default()))
        else {
            panic!("expected a body");
        };
        assert_eq!(header(&headers, "content-type"), Some("image/svg+xml"));
        assert_eq!(
            header(&headers, "content-security-policy"),
            Some("default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox")
        );
    }

    #[test]
    fn xml_is_sandboxed_like_svg_and_html_is_not() {
        let tree = tree();
        write(&tree.0.join("site"), "feed.xml", "<x/>");
        write(&tree.0.join("site"), "page.html", "<p>");
        let manifest = manifest(&tree);
        let policy = |key: &str| {
            let Served::Body(headers, ..) = serve(manifest.get(key).unwrap(), &get(Ask::default()))
            else {
                panic!("expected a body");
            };
            header(&headers, "content-security-policy").map(str::to_owned)
        };
        assert_eq!(policy("feed.xml").as_deref(), Some(SANDBOX_POLICY_TEXT));
        assert_eq!(policy("page.html"), None);
    }

    const SANDBOX_POLICY_TEXT: &str =
        "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox";

    #[test]
    fn the_version_token_decides_immutability() {
        let tree = tree();
        let manifest = manifest(&tree);
        let entry = manifest.get("app.css").unwrap();
        let answer = |version: &str| {
            let ask = get(Ask {
                version: Some(version.as_bytes().to_vec()),
                ..Ask::default()
            });
            let Served::Body(headers, ..) = serve(entry, &ask) else {
                panic!("expected a body");
            };
            header(&headers, "cache-control").unwrap().to_owned()
        };
        assert_eq!(answer(&entry.token), "public, max-age=31536000, immutable");
        assert_eq!(answer("old"), "no-cache");
        assert_eq!(answer(&format!("W/\"{}\"", entry.token)), "no-cache");
    }

    #[test]
    fn a_protected_mount_is_cached_privately_on_200_and_304() {
        let tree = tree();
        let manifest = manifest(&tree);
        let entry = manifest.get("app.css").unwrap();
        let cache = |version: &str, if_none_match: Option<&str>| {
            let ask = get(Ask {
                version: Some(version.as_bytes().to_vec()),
                if_none_match: if_none_match.map(|tag| tag.as_bytes().to_vec()),
                private: true,
                ..Ask::default()
            });
            let (status, headers) = match serve(entry, &ask) {
                Served::Body(headers, ..) => (200, headers),
                Served::NotModified(headers) => (304, headers),
                Served::Missing => panic!("expected an answer"),
            };
            (
                status,
                header(&headers, "cache-control").unwrap().to_owned(),
            )
        };
        let immutable = "private, max-age=31536000, immutable".to_owned();
        let revalidate = "private, no-cache".to_owned();
        assert_eq!(cache(&entry.token, None), (200, immutable.clone()));
        assert_eq!(cache("old", None), (200, revalidate.clone()));
        assert_eq!(cache(&entry.token, Some("*")), (304, immutable));
        assert_eq!(cache("old", Some("*")), (304, revalidate));
    }

    fn status(entry: &Entry, ask: Ask) -> u16 {
        match serve(entry, &ask) {
            Served::Missing => 404,
            Served::NotModified(headers) => {
                assert!(header(&headers, "etag").is_some());
                assert!(header(&headers, "cache-control").is_some());
                assert!(header(&headers, "last-modified").is_some());
                assert!(header(&headers, "content-type").is_none());
                304
            }
            Served::Body(..) => 200,
        }
    }

    fn none_match(value: &str) -> Ask {
        get(Ask {
            if_none_match: Some(value.as_bytes().to_vec()),
            ..Ask::default()
        })
    }

    fn modified_since(value: &str) -> Ask {
        get(Ask {
            if_modified_since: Some(value.as_bytes().to_vec()),
            ..Ask::default()
        })
    }

    #[test]
    fn if_none_match_is_a_weak_comparison() {
        let tree = tree();
        let manifest = manifest(&tree);
        let entry = manifest.get("app.css").unwrap();
        let token = &entry.token;
        assert_eq!(status(entry, none_match(&format!("W/\"{token}\""))), 304);
        assert_eq!(status(entry, none_match(&format!("\"{token}\""))), 304);
        assert_eq!(status(entry, none_match("*")), 304);
        assert_eq!(
            status(entry, none_match(&format!("W/\"x\", W/\"{token}\""))),
            304
        );
        assert_eq!(status(entry, none_match("W/\"x\"")), 200);
        assert_eq!(status(entry, none_match(token)), 200);
        // Only GET and HEAD are answered 304.
        let unsafe_ask = Ask {
            safe: false,
            ..none_match("*")
        };
        assert_eq!(status(entry, unsafe_ask), 200);
    }

    #[test]
    fn if_modified_since_applies_only_without_if_none_match() {
        let tree = tree();
        let manifest = manifest(&tree);
        let entry = manifest.get("app.css").unwrap();
        let (_, meta) = open(entry).unwrap();
        let now = String::from_utf8(http_date(modified_seconds(&meta))).unwrap();
        let before = String::from_utf8(http_date(modified_seconds(&meta) - 1)).unwrap();
        assert_eq!(status(entry, modified_since(&now)), 304);
        assert_eq!(
            status(entry, modified_since("Fri, 31 Dec 9999 23:59:59 GMT")),
            304
        );
        assert_eq!(status(entry, modified_since(&before)), 200);
        assert_eq!(status(entry, modified_since("garbage")), 200);
        assert_eq!(
            status(entry, modified_since("Sunday, 06-Nov-94 08:49:37 GMT")),
            200
        );
        let both = Ask {
            if_modified_since: Some(now.into_bytes()),
            ..none_match("W/\"x\"")
        };
        assert_eq!(status(entry, both), 200);
    }

    #[test]
    fn a_file_changed_after_startup_is_served_as_it_is_now() {
        let tree = tree();
        let manifest = manifest(&tree);
        let entry = manifest.get("app.css").unwrap();
        std::fs::write(&entry.real, "body{color:red}").unwrap();
        let Served::Body(headers, _, meta) = serve(entry, &get(Ask::default())) else {
            panic!("expected a body");
        };
        assert_eq!(meta.len(), 15);
        assert!(header(&headers, "etag").unwrap().ends_with("-f\""));
        std::fs::remove_file(&entry.real).unwrap();
        assert!(matches!(
            serve(entry, &get(Ask::default())),
            Served::Missing
        ));
    }

    #[cfg(unix)]
    #[test]
    fn a_file_swapped_for_a_link_after_startup_is_missing() {
        let tree = tree();
        let manifest = manifest(&tree);
        let entry = manifest.get("app.css").unwrap();
        std::fs::remove_file(&entry.real).unwrap();
        std::os::unix::fs::symlink(tree.0.join("outside.txt"), &entry.real).unwrap();
        assert!(matches!(
            serve(entry, &get(Ask::default())),
            Served::Missing
        ));
    }

    #[cfg(unix)]
    #[test]
    fn a_directory_swapped_for_a_link_after_startup_is_missing() {
        let tree = tree();
        let manifest = manifest(&tree);
        let entry = manifest.get("sub/x.js").unwrap();
        let site = tree.0.join("site");
        write(&tree.0, "elsewhere/x.js", "stolen()");
        std::fs::rename(site.join("sub"), tree.0.join("moved")).unwrap();
        std::os::unix::fs::symlink(tree.0.join("elsewhere"), site.join("sub")).unwrap();
        assert!(matches!(
            serve(entry, &get(Ask::default())),
            Served::Missing
        ));
        // A plain directory put back in its place is served again.
        std::fs::remove_file(site.join("sub")).unwrap();
        std::fs::rename(tree.0.join("moved"), site.join("sub")).unwrap();
        assert!(matches!(
            serve(entry, &get(Ask::default())),
            Served::Body(..)
        ));
    }

    #[test]
    fn opens_beyond_the_limit_are_refused_until_one_ends() {
        let places = Places::new(2);
        let first = places.take().unwrap();
        let _second = places.take().unwrap();
        assert!(places.take().is_none());
        drop(first);
        assert!(places.take().is_some());
        assert_eq!(places.set_limit(5), 2);
    }
}
