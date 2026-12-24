use std::borrow::Cow;
use std::collections::HashMap;
use std::sync::atomic::{AtomicUsize, Ordering};

use bytes::Bytes;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};

use super::parse::hex;

pub(crate) const MAX_DEPTH: usize = 200;

pyo3::create_exception!(core, JsonDecodeError, PyValueError);

/// The byte forms of JSON output that differ between Python stacks: a space
/// after `,` and `:` (`json.dumps` defaults), `Z` for a zero offset and
/// milliseconds instead of microseconds (`DjangoJSONEncoder`). All off by
/// default, which writes exactly the bytes Hinoki always wrote.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) struct WireOptions {
    pub(crate) spaced: bool,
    pub(crate) utc_z: bool,
    pub(crate) millis: bool,
    pub(crate) normalize_utc: bool,
}

impl WireOptions {
    pub(crate) fn is_default(self) -> bool {
        self == Self::default()
    }
}

/// Optional per-Schema or per-field overrides for datetime wire formatting.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) struct DatetimeWireOverride {
    pub(crate) utc_z: Option<bool>,
    pub(crate) millis: Option<bool>,
}

impl DatetimeWireOverride {
    pub(crate) fn apply(self, mut base: WireOptions) -> WireOptions {
        if let Some(utc_z) = self.utc_z {
            base.utc_z = utc_z;
        }
        if let Some(millis) = self.millis {
            base.millis = millis;
        }
        base
    }
}

/// `core.JsonWire`: the options above, built once by the application and handed
/// to `encode_json`.
#[pyclass(name = "JsonWire", module = "hinoki.core", frozen)]
pub struct PyJsonWire {
    #[pyo3(get)]
    spaced: bool,
    #[pyo3(get)]
    utc_z: bool,
    #[pyo3(get)]
    millis: bool,
    #[pyo3(get)]
    normalize_utc: bool,
}

#[pymethods]
impl PyJsonWire {
    #[new]
    #[pyo3(signature = (spaced=false, utc_z=false, millis=false, normalize_utc=false))]
    fn new(spaced: bool, utc_z: bool, millis: bool, normalize_utc: bool) -> Self {
        Self {
            spaced,
            utc_z,
            millis,
            normalize_utc,
        }
    }
}

impl PyJsonWire {
    fn options(&self) -> WireOptions {
        WireOptions {
            spaced: self.spaced,
            utc_z: self.utc_z,
            millis: self.millis,
            normalize_utc: self.normalize_utc,
        }
    }
}

/// `YYYY-MM-DDTHH:MM:SS`: where the fraction of a `datetime.isoformat()` starts.
const DATETIME_SECONDS_END: usize = 19;
/// `HH:MM:SS`: where the fraction of a `time.isoformat()` starts.
const TIME_SECONDS_END: usize = 8;

/// `text` with its fraction of a second cut to three digits (truncated, not
/// rounded), or `None` when it has no longer fraction.
fn cut_to_millis(text: &str, seconds_end: usize) -> Option<String> {
    let bytes = text.as_bytes();
    if bytes.get(seconds_end) != Some(&b'.') {
        return None;
    }
    let keep = seconds_end + 4;
    let digits_end = bytes[seconds_end + 1..]
        .iter()
        .position(|byte| !byte.is_ascii_digit())
        .map_or(bytes.len(), |at| seconds_end + 1 + at);
    (digits_end > keep).then(|| format!("{}{}", &text[..keep], &text[digits_end..]))
}

/// The `isoformat()` text of a `datetime` in the requested wire form.
pub(crate) fn shape_datetime(text: &str, wire: WireOptions) -> Cow<'_, str> {
    let mut shaped = Cow::Borrowed(text);
    if wire.millis {
        if let Some(cut) = cut_to_millis(text, DATETIME_SECONDS_END) {
            shaped = Cow::Owned(cut);
        }
    }
    if wire.utc_z {
        if let Some(stem) = shaped.strip_suffix("+00:00") {
            shaped = Cow::Owned(format!("{stem}Z"));
        }
    }
    shaped
}

fn is_time(value: &Bound<'_, PyAny>) -> PyResult<bool> {
    value.is_instance(crate::pytypes::time_class(value.py())?)
}

/// The `isoformat()` text of a `time` in the requested wire form.
pub(crate) fn shape_time(text: &str, wire: WireOptions) -> Cow<'_, str> {
    match wire.millis.then(|| cut_to_millis(text, TIME_SECONDS_END)) {
        Some(Some(cut)) => Cow::Owned(cut),
        _ => Cow::Borrowed(text),
    }
}

const MAX_PARSE_DEPTH: usize = 128;

/// What the JSON parser builds a document into: Python objects for
/// `decode_json`, or the GIL-free [`Json`] tree. The parser decides the
/// grammar, the order of the calls and every error message; a builder only
/// stores values.
trait Builder {
    type Value;
    type Object;
    type Array;

    fn null(&mut self) -> Self::Value;
    fn boolean(&mut self, value: bool) -> Self::Value;
    fn string(&mut self, text: &str) -> Self::Value;
    fn integer(&mut self, value: i64) -> Self::Value;
    /// An integer outside `i64`, as its decimal JSON text.
    fn big_integer(&mut self, text: &str) -> Parsed<Self::Value>;
    fn float(&mut self, value: f64) -> Self::Value;
    fn object(&mut self) -> Self::Object;
    /// Store `key`; a repeated key keeps its first position and takes the
    /// last value (Python `dict` semantics).
    fn insert(&mut self, object: &mut Self::Object, key: &str, value: Self::Value) -> Parsed<()>;
    fn close_object(&mut self, object: Self::Object) -> Self::Value;
    fn array(&mut self) -> Self::Array;
    fn push(&mut self, array: &mut Self::Array, value: Self::Value) -> Parsed<()>;
    fn close_array(&mut self, array: Self::Array) -> Self::Value;
}

/// Slots in the per-call key cache. A fixed size bounds its memory.
const KEY_CACHE_SLOTS: usize = 128;
/// Longer keys are rarely repeated, so they are never cached.
const KEY_CACHE_MAX_LEN: usize = 32;
/// Keys seen before the cache starts, so a tiny document pays nothing for it.
const KEY_CACHE_AFTER: usize = 16;

/// Builds Python objects (`decode_json`). Like `json.loads`, it reuses one
/// `str` object for a key repeated within a call. The cache is direct-mapped
/// by a hash of the key (a colliding key replaces the older one) and dies
/// with the call, so it is not an intern table and holds at most
/// `KEY_CACHE_SLOTS` short keys.
struct PyBuilder<'py> {
    py: Python<'py>,
    keys: Vec<Option<(Box<str>, Bound<'py, PyString>)>>,
    seen: usize,
}

impl<'py> PyBuilder<'py> {
    fn new(py: Python<'py>) -> Self {
        Self {
            py,
            keys: Vec::new(),
            seen: 0,
        }
    }

    fn key(&mut self, key: &str) -> Bound<'py, PyString> {
        self.seen += 1;
        if key.len() > KEY_CACHE_MAX_LEN || self.seen <= KEY_CACHE_AFTER {
            return PyString::new(self.py, key);
        }
        if self.keys.is_empty() {
            self.keys.resize_with(KEY_CACHE_SLOTS, || None);
        }
        let hash = key.bytes().fold(0xcbf2_9ce4_u32, |h, b| {
            (h ^ u32::from(b)).wrapping_mul(0x0100_0193)
        });
        let slot = &mut self.keys[hash as usize % KEY_CACHE_SLOTS];
        if let Some((cached, object)) = slot {
            if &**cached == key {
                return object.clone();
            }
        }
        let object = PyString::new(self.py, key);
        *slot = Some((key.into(), object.clone()));
        object
    }
}

impl<'py> Builder for PyBuilder<'py> {
    type Value = Bound<'py, PyAny>;
    type Object = Bound<'py, PyDict>;
    type Array = Bound<'py, PyList>;

    fn null(&mut self) -> Self::Value {
        self.py.None().into_bound(self.py)
    }

    fn boolean(&mut self, value: bool) -> Self::Value {
        PyBool::new(self.py, value).to_owned().into_any()
    }

    fn string(&mut self, text: &str) -> Self::Value {
        PyString::new(self.py, text).into_any()
    }

    fn integer(&mut self, value: i64) -> Self::Value {
        PyInt::new(self.py, value).into_any()
    }

    fn big_integer(&mut self, text: &str) -> Parsed<Self::Value> {
        self.py
            .get_type::<PyInt>()
            .call1((text,))
            .map_err(|e| ParseError::python(&e))
    }

    fn float(&mut self, value: f64) -> Self::Value {
        PyFloat::new(self.py, value).into_any()
    }

    fn object(&mut self) -> Self::Object {
        PyDict::new(self.py)
    }

    fn insert(&mut self, object: &mut Self::Object, key: &str, value: Self::Value) -> Parsed<()> {
        object
            .set_item(self.key(key), value)
            .map_err(|e| ParseError::python(&e))
    }

    fn close_object(&mut self, object: Self::Object) -> Self::Value {
        object.into_any()
    }

    fn array(&mut self) -> Self::Array {
        PyList::empty(self.py)
    }

    fn push(&mut self, array: &mut Self::Array, value: Self::Value) -> Parsed<()> {
        array.append(value).map_err(|e| ParseError::python(&e))
    }

    fn close_array(&mut self, array: Self::Array) -> Self::Value {
        array.into_any()
    }
}

/// A decoded JSON value that holds no Python object, so it can be built and
/// validated without the GIL. It keeps what `decode_json` would produce:
/// integers in `i64` as [`Json::Int`], larger ones as their text, floats
/// as `f64`, object keys in first-seen order with the last value of a
/// repeated key.
#[derive(Debug, Clone, PartialEq)]
pub(crate) enum Json {
    Null,
    Bool(bool),
    Int(i64),
    /// An integer outside `i64`, as its decimal JSON text.
    BigInt(String),
    Float(f64),
    Str(String),
    List(Vec<Json>),
    Object(JsonObject),
}

/// The members of a JSON object in first-seen key order.
#[derive(Debug, Clone, Default, PartialEq)]
pub(crate) struct JsonObject {
    entries: Vec<(String, Json)>,
    index: HashMap<String, usize>,
}

impl JsonObject {
    /// Python `dict` assignment: a new key is appended, a known key keeps its
    /// position and takes the new value.
    pub(crate) fn insert(&mut self, key: String, value: Json) {
        if let Some(&at) = self.index.get(&key) {
            self.entries[at].1 = value;
            return;
        }
        self.index.insert(key.clone(), self.entries.len());
        self.entries.push((key, value));
    }

    pub(crate) fn get(&self, key: &str) -> Option<&Json> {
        self.index.get(key).map(|&at| &self.entries[at].1)
    }

    pub(crate) fn contains(&self, key: &str) -> bool {
        self.index.contains_key(key)
    }

    pub(crate) fn keys(&self) -> impl Iterator<Item = &str> {
        self.entries.iter().map(|(key, _)| key.as_str())
    }

    pub(crate) fn iter(&self) -> impl Iterator<Item = (&str, &Json)> {
        self.entries
            .iter()
            .map(|(key, value)| (key.as_str(), value))
    }
}

/// The Python object `decode_json` builds for the same document.
#[cfg(test)]
pub(crate) fn json_to_python<'py>(py: Python<'py>, value: &Json) -> PyResult<Bound<'py, PyAny>> {
    let mut builder = PyBuilder::new(py);
    Ok(match value {
        Json::Null => builder.null(),
        Json::Bool(flag) => builder.boolean(*flag),
        Json::Int(int) => builder.integer(*int),
        Json::BigInt(text) => builder.big_integer(text).map_err(ParseError::into_py)?,
        Json::Float(float) => builder.float(*float),
        Json::Str(text) => builder.string(text),
        Json::List(items) => {
            let list = builder.array();
            for item in items {
                list.append(json_to_python(py, item)?)?;
            }
            builder.close_array(list)
        }
        Json::Object(object) => {
            let dict = builder.object();
            for (key, item) in object.iter() {
                dict.set_item(key, json_to_python(py, item)?)?;
            }
            builder.close_object(dict)
        }
    })
}

/// A whole decoded body. `big_integers` says that some integer did not fit
/// `i64`: Python decodes such text with `int()`, which has its own digit
/// limit, so a caller that must match `decode_json` exactly treats such a
/// document as uncertain.
#[derive(Debug, Clone, PartialEq)]
pub(crate) struct JsonDocument {
    pub(crate) root: Json,
    pub(crate) big_integers: bool,
}

/// Builds the GIL-free [`Json`] tree.
#[derive(Default)]
struct DomBuilder {
    big_integers: bool,
}

impl Builder for DomBuilder {
    type Value = Json;
    type Object = JsonObject;
    type Array = Vec<Json>;

    fn null(&mut self) -> Json {
        Json::Null
    }

    fn boolean(&mut self, value: bool) -> Json {
        Json::Bool(value)
    }

    fn string(&mut self, text: &str) -> Json {
        Json::Str(text.to_owned())
    }

    fn integer(&mut self, value: i64) -> Json {
        Json::Int(value)
    }

    fn big_integer(&mut self, text: &str) -> Parsed<Json> {
        self.big_integers = true;
        Ok(Json::BigInt(text.to_owned()))
    }

    fn float(&mut self, value: f64) -> Json {
        Json::Float(value)
    }

    fn object(&mut self) -> JsonObject {
        JsonObject::default()
    }

    fn insert(&mut self, object: &mut JsonObject, key: &str, value: Json) -> Parsed<()> {
        object.insert(key.to_owned(), value);
        Ok(())
    }

    fn close_object(&mut self, object: JsonObject) -> Json {
        Json::Object(object)
    }

    fn array(&mut self) -> Vec<Json> {
        Vec::new()
    }

    fn push(&mut self, array: &mut Vec<Json>, value: Json) -> Parsed<()> {
        array.push(value);
        Ok(())
    }

    fn close_array(&mut self, array: Vec<Json>) -> Json {
        Json::List(array)
    }
}

/// Recursive-descent JSON parser over a [`Builder`]. Strict RFC 8259: no
/// comments, no trailing commas, no `NaN`/`Infinity`, no BOM, valid UTF-8
/// and paired surrogates only. Integers of any size are exact.
struct Parser<'a, B> {
    builder: B,
    input: &'a [u8],
    at: usize,
}

/// Why a document was refused. `syntax` is false when Python itself rejected a
/// value (an integer over its digit limit): that error is not the document's fault.
#[derive(Debug)]
pub(crate) struct ParseError {
    message: String,
    syntax: bool,
}

impl<S: Into<String>> From<S> for ParseError {
    fn from(message: S) -> Self {
        Self {
            message: message.into(),
            syntax: true,
        }
    }
}

impl ParseError {
    fn into_py(self) -> PyErr {
        if self.syntax {
            JsonDecodeError::new_err(self.message)
        } else {
            PyValueError::new_err(self.message)
        }
    }

    fn python(error: &PyErr) -> Self {
        Self {
            message: error.to_string(),
            syntax: false,
        }
    }
}

type Parsed<T> = Result<T, ParseError>;

impl<'a, B: Builder> Parser<'a, B> {
    fn fail<T>(&self, what: &str) -> Parsed<T> {
        Err(format!("{what} at byte {}", self.at).into())
    }

    fn peek(&self) -> Option<u8> {
        self.input.get(self.at).copied()
    }

    fn skip_space(&mut self) {
        while matches!(self.peek(), Some(b' ' | b'\t' | b'\n' | b'\r')) {
            self.at += 1;
        }
    }

    fn expect(&mut self, word: &[u8]) -> Parsed<()> {
        if self.input[self.at..].starts_with(word) {
            self.at += word.len();
            Ok(())
        } else {
            self.fail("invalid literal")
        }
    }

    /// A container at `depth` is the `depth + 1`th around the innermost value.
    fn enter(&self, depth: usize) -> Parsed<()> {
        if depth >= MAX_PARSE_DEPTH {
            return self.fail("nesting too deep");
        }
        Ok(())
    }

    fn value(&mut self, depth: usize) -> Parsed<B::Value> {
        self.skip_space();
        match self.peek() {
            Some(b'{') => self.object(depth),
            Some(b'[') => self.array(depth),
            Some(b'"') => {
                let text = self.string()?;
                Ok(self.builder.string(&text))
            }
            Some(b't') => self.expect(b"true").map(|()| self.builder.boolean(true)),
            Some(b'f') => self.expect(b"false").map(|()| self.builder.boolean(false)),
            Some(b'n') => self.expect(b"null").map(|()| self.builder.null()),
            Some(b'-' | b'0'..=b'9') => self.number(),
            _ => self.fail("unexpected character"),
        }
    }

    fn object(&mut self, depth: usize) -> Parsed<B::Value> {
        self.enter(depth)?;
        self.at += 1;
        let mut object = self.builder.object();
        self.skip_space();
        if self.peek() == Some(b'}') {
            self.at += 1;
            return Ok(self.builder.close_object(object));
        }
        loop {
            self.skip_space();
            if self.peek() != Some(b'"') {
                return self.fail("expected a string key");
            }
            let key = self.string()?;
            self.skip_space();
            if self.peek() != Some(b':') {
                return self.fail("expected ':'");
            }
            self.at += 1;
            let item = self.value(depth + 1)?;
            self.builder.insert(&mut object, &key, item)?;
            self.skip_space();
            match self.peek() {
                Some(b',') => self.at += 1,
                Some(b'}') => {
                    self.at += 1;
                    return Ok(self.builder.close_object(object));
                }
                _ => return self.fail("expected ',' or '}'"),
            }
        }
    }

    fn array(&mut self, depth: usize) -> Parsed<B::Value> {
        self.enter(depth)?;
        self.at += 1;
        let mut array = self.builder.array();
        self.skip_space();
        if self.peek() == Some(b']') {
            self.at += 1;
            return Ok(self.builder.close_array(array));
        }
        loop {
            let item = self.value(depth + 1)?;
            self.builder.push(&mut array, item)?;
            self.skip_space();
            match self.peek() {
                Some(b',') => self.at += 1,
                Some(b']') => {
                    self.at += 1;
                    return Ok(self.builder.close_array(array));
                }
                _ => return self.fail("expected ',' or ']'"),
            }
        }
    }

    fn hex4(&mut self) -> Parsed<u32> {
        let digits = self
            .input
            .get(self.at..self.at + 4)
            .ok_or("truncated \\u escape")?;
        let mut code = 0;
        for &digit in digits {
            code = code * 16 + u32::from(hex(digit).ok_or("bad \\u escape")?);
        }
        self.at += 4;
        Ok(code)
    }

    fn escape(&mut self, out: &mut String) -> Parsed<()> {
        let Some(letter) = self.peek() else {
            return self.fail("truncated escape");
        };
        self.at += 1;
        match letter {
            b'"' => out.push('"'),
            b'\\' => out.push('\\'),
            b'/' => out.push('/'),
            b'b' => out.push('\u{8}'),
            b'f' => out.push('\u{c}'),
            b'n' => out.push('\n'),
            b'r' => out.push('\r'),
            b't' => out.push('\t'),
            b'u' => {
                let first = self.hex4()?;
                let code = if (0xD800..0xDC00).contains(&first) {
                    if !self.input[self.at..].starts_with(b"\\u") {
                        return self.fail("unpaired surrogate");
                    }
                    self.at += 2;
                    let second = self.hex4()?;
                    if !(0xDC00..0xE000).contains(&second) {
                        return self.fail("unpaired surrogate");
                    }
                    0x10000 + ((first - 0xD800) << 10) + (second - 0xDC00)
                } else {
                    first
                };
                out.push(char::from_u32(code).ok_or("unpaired surrogate")?);
            }
            _ => return self.fail("invalid escape"),
        }
        Ok(())
    }

    /// The next run of plain string bytes, validated as UTF-8.
    fn plain_run(&mut self) -> Parsed<&'a str> {
        let input = self.input;
        let start = self.at;
        self.at += special_at(&input[start..]);
        std::str::from_utf8(&input[start..self.at]).map_err(|_| "invalid UTF-8".into())
    }

    /// A string without escapes borrows the input; one with escapes is copied.
    fn string(&mut self) -> Parsed<Cow<'a, str>> {
        self.at += 1;
        let run = self.plain_run()?;
        match self.peek() {
            Some(b'"') => {
                self.at += 1;
                Ok(Cow::Borrowed(run))
            }
            _ => self.escaped_string(run).map(Cow::Owned),
        }
    }

    fn escaped_string(&mut self, first: &str) -> Parsed<String> {
        let mut out = String::from(first);
        loop {
            match self.peek() {
                Some(b'"') => {
                    self.at += 1;
                    return Ok(out);
                }
                Some(b'\\') => {
                    self.at += 1;
                    self.escape(&mut out)?;
                }
                Some(_) => return self.fail("control character in string"),
                None => return self.fail("unterminated string"),
            }
            out.push_str(self.plain_run()?);
        }
    }

    /// Digits to the end of the run, with their value when it fits `u64`.
    fn digits(&mut self) -> Parsed<Option<u64>> {
        let start = self.at;
        let mut value = Some(0u64);
        while let Some(digit @ b'0'..=b'9') = self.peek() {
            value = value
                .and_then(|so_far| so_far.checked_mul(10))
                .and_then(|so_far| so_far.checked_add(u64::from(digit - b'0')));
            self.at += 1;
        }
        if self.at == start {
            return self.fail("expected digits");
        }
        Ok(value)
    }

    /// The `.fraction` and `e±exponent` parts; true when either is present.
    fn fraction_and_exponent(&mut self) -> Parsed<bool> {
        let mut real = false;
        if self.peek() == Some(b'.') {
            real = true;
            self.at += 1;
            self.digits()?;
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            real = true;
            self.at += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.at += 1;
            }
            self.digits()?;
        }
        Ok(real)
    }

    fn number(&mut self) -> Parsed<B::Value> {
        let start = self.at;
        let negative = self.peek() == Some(b'-');
        if negative {
            self.at += 1;
        }
        let magnitude = if self.peek() == Some(b'0') {
            self.at += 1;
            Some(0)
        } else {
            self.digits()?
        };
        let real = self.fraction_and_exponent()?;
        if !real {
            let signed = magnitude.map(|m| {
                if negative {
                    -i128::from(m)
                } else {
                    i128::from(m)
                }
            });
            if let Some(int) = signed.and_then(|n| i64::try_from(n).ok()) {
                return Ok(self.builder.integer(int));
            }
        }
        let text =
            std::str::from_utf8(&self.input[start..self.at]).map_err(|_| "invalid number")?;
        if real {
            let float = text.parse::<f64>().map_err(|e| e.to_string())?;
            if !float.is_finite() {
                return self.fail("number out of range");
            }
            return Ok(self.builder.float(float));
        }
        self.builder.big_integer(text)
    }
}

/// Parse one whole document (trailing whitespace only) with `builder`.
fn parse_document<B: Builder>(builder: B, raw: &[u8]) -> Parsed<(B::Value, B)> {
    let mut parser = Parser {
        builder,
        input: raw,
        at: 0,
    };
    let value = parser.value(0)?;
    parser.skip_space();
    if parser.at != raw.len() {
        return Err(format!("trailing data at byte {}", parser.at).into());
    }
    Ok((value, parser.builder))
}

// The GIL-free entry points have no caller in the extension yet: the native
// CRUD executor uses them. Allowing them keeps everything they reach checked.
/// Parse a JSON document into the GIL-free [`Json`] tree. Accepts and
/// refuses exactly what `decode_json` does, with the same error messages.
#[cfg_attr(
    not(test),
    allow(dead_code, reason = "consumed by the native CRUD executor")
)]
pub(crate) fn decode_json_document(raw: &[u8]) -> Result<JsonDocument, String> {
    let (root, builder) = parse_document(DomBuilder::default(), raw).map_err(|e| e.message)?;
    Ok(JsonDocument {
        root,
        big_integers: builder.big_integers,
    })
}

/// Parse a JSON document into Python objects. Raises `JsonDecodeError` (a
/// `ValueError`) for syntax errors, invalid UTF-8, `NaN`/`Infinity`, unpaired
/// surrogates and more than 128 nested arrays or objects, and a plain `ValueError`
/// when Python refuses a value (an integer over its digit limit).
#[pyfunction]
pub fn decode_json<'py>(py: Python<'py>, raw: &[u8]) -> PyResult<Bound<'py, PyAny>> {
    parse_document(PyBuilder::new(py), raw)
        .map(|(value, _)| value)
        .map_err(ParseError::into_py)
}

/// Write `text` as a compact JSON string literal (with surrounding quotes).
#[inline]
pub(crate) fn push_json_string(out: &mut Vec<u8>, text: &str) {
    push_json_bytes_with_suffix(out, text.as_bytes(), b'"', None);
}

/// Write `bytes` (valid UTF-8) as a compact JSON string literal, optionally
/// followed by `suffix` (e.g. `b':'` for object keys), with a single upfront
/// reservation and direct copy on the common escape-free path.
#[allow(unsafe_code)]
#[inline]
fn push_json_bytes_with_suffix(out: &mut Vec<u8>, bytes: &[u8], quote: u8, suffix: Option<u8>) {
    let first = special_at(bytes);
    if first == bytes.len() {
        let len = bytes.len();
        let extra = 2 + usize::from(suffix.is_some());
        out.reserve(len + extra);
        let cur = out.len();
        // SAFETY: `reserve(len + extra)` guarantees capacity for `cur + len + extra`
        // bytes, `bytes` does not overlap `out`'s spare capacity, and every byte
        // in `cur..cur + len + extra` is initialized before `set_len`.
        unsafe {
            let dst = out.as_mut_ptr().add(cur);
            *dst = quote;
            std::ptr::copy_nonoverlapping(bytes.as_ptr(), dst.add(1), len);
            *dst.add(1 + len) = quote;
            if let Some(byte) = suffix {
                *dst.add(2 + len) = byte;
            }
            out.set_len(cur + len + extra);
        }
        return;
    }
    push_json_bytes_escaped(out, bytes, first, quote, suffix);
}

#[cold]
#[inline(never)]
fn push_json_bytes_escaped(
    out: &mut Vec<u8>,
    bytes: &[u8],
    first: usize,
    quote: u8,
    suffix: Option<u8>,
) {
    out.reserve(bytes.len() + 8);
    out.push(quote);
    out.extend_from_slice(&bytes[..first]);
    push_escaped_tail(out, bytes, first);
    out.push(quote);
    if let Some(byte) = suffix {
        out.push(byte);
    }
}

fn write_string(out: &mut Vec<u8>, text: &str) -> PyResult<()> {
    push_json_string(out, text);
    Ok(())
}

fn quoted_json_key(text: &str) -> Box<[u8]> {
    let mut out = Vec::with_capacity(text.len() + 2);
    push_json_string(&mut out, text);
    out.into_boxed_slice()
}

/// The JSON-escaped contents of `text`, without quotes: `"`, `\`, and control
/// characters are escaped (`\n`-style where JSON has one, `\u00xx` otherwise);
/// everything else, DEL and `/` included, is copied as is.
fn push_escaped(out: &mut Vec<u8>, text: &str) {
    let bytes = text.as_bytes();
    let first = special_at(bytes);
    out.extend_from_slice(&bytes[..first]);
    if first < bytes.len() {
        push_escaped_tail(out, bytes, first);
    }
}

#[cold]
#[inline(never)]
fn push_escaped_tail(out: &mut Vec<u8>, bytes: &[u8], mut at: usize) {
    loop {
        push_escape(out, bytes[at]);
        let start = at + 1;
        if start >= bytes.len() {
            return;
        }
        let next = start + special_at(&bytes[start..]);
        out.extend_from_slice(&bytes[start..next]);
        if next >= bytes.len() {
            return;
        }
        at = next;
    }
}

/// The offset of the first byte of `bytes` that a JSON string cannot hold
/// as is (`"`, `\` or a control character), or `bytes.len()`. Uses 16-byte
/// SSE2/NEON SIMD when available, falling back to 8-byte SWAR.
#[inline]
fn special_at(bytes: &[u8]) -> usize {
    #[cfg(target_arch = "x86_64")]
    {
        special_at_sse2(bytes)
    }
    #[cfg(target_arch = "aarch64")]
    {
        special_at_neon(bytes)
    }
    #[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
    {
        special_at_swar(bytes)
    }
}

#[cfg(target_arch = "x86_64")]
#[allow(unsafe_code)]
#[inline]
fn special_at_sse2(bytes: &[u8]) -> usize {
    use std::arch::x86_64::{
        _mm_cmpeq_epi8, _mm_cmplt_epi8, _mm_loadu_si128, _mm_movemask_epi8, _mm_or_si128,
        _mm_set1_epi8, _mm_xor_si128,
    };
    let len = bytes.len();
    let mut at = 0;
    if len >= 16 {
        // SAFETY: SSE2 is guaranteed on all x86_64 targets; loop bounds ensure
        // `at + 32 <= len` and `at + 16 <= len` respectively.
        unsafe {
            let quote = _mm_set1_epi8(b'"' as i8);
            let slash = _mm_set1_epi8(b'\\' as i8);
            let sign_flip = _mm_set1_epi8(i8::MIN);
            let ctrl_bound = _mm_set1_epi8((0x20u8 ^ 0x80u8) as i8);
            while at + 32 <= len {
                let v0 = _mm_loadu_si128(bytes.as_ptr().add(at).cast());
                let v1 = _mm_loadu_si128(bytes.as_ptr().add(at + 16).cast());
                let h0 = _mm_or_si128(
                    _mm_or_si128(_mm_cmpeq_epi8(v0, quote), _mm_cmpeq_epi8(v0, slash)),
                    _mm_cmplt_epi8(_mm_xor_si128(v0, sign_flip), ctrl_bound),
                );
                let h1 = _mm_or_si128(
                    _mm_or_si128(_mm_cmpeq_epi8(v1, quote), _mm_cmpeq_epi8(v1, slash)),
                    _mm_cmplt_epi8(_mm_xor_si128(v1, sign_flip), ctrl_bound),
                );
                let mask0 = _mm_movemask_epi8(h0);
                if mask0 != 0 {
                    return at + mask0.trailing_zeros() as usize;
                }
                let mask1 = _mm_movemask_epi8(h1);
                if mask1 != 0 {
                    return at + 16 + mask1.trailing_zeros() as usize;
                }
                at += 32;
            }
            if at + 16 <= len {
                let v = _mm_loadu_si128(bytes.as_ptr().add(at).cast());
                let hit = _mm_or_si128(
                    _mm_or_si128(_mm_cmpeq_epi8(v, quote), _mm_cmpeq_epi8(v, slash)),
                    _mm_cmplt_epi8(_mm_xor_si128(v, sign_flip), ctrl_bound),
                );
                let mask = _mm_movemask_epi8(hit);
                if mask != 0 {
                    return at + mask.trailing_zeros() as usize;
                }
                at += 16;
            }
        }
    }
    at + special_at_swar(&bytes[at..])
}

#[cfg(target_arch = "aarch64")]
#[allow(unsafe_code)]
#[inline]
fn special_at_neon(bytes: &[u8]) -> usize {
    use std::arch::aarch64::{vceqq_u8, vcltq_u8, vdupq_n_u8, vld1q_u8, vmaxvq_u8, vorrq_u8};
    let len = bytes.len();
    let mut at = 0;
    if len >= 16 {
        // SAFETY: NEON is mandatory on all aarch64 targets; loop bounds ensure
        // `at + 32 <= len` and `at + 16 <= len` respectively.
        unsafe {
            let quote = vdupq_n_u8(b'"');
            let slash = vdupq_n_u8(b'\\');
            let ctrl = vdupq_n_u8(0x20);
            while at + 32 <= len {
                let v0 = vld1q_u8(bytes.as_ptr().add(at));
                let v1 = vld1q_u8(bytes.as_ptr().add(at + 16));
                let h0 = vorrq_u8(
                    vorrq_u8(vceqq_u8(v0, quote), vceqq_u8(v0, slash)),
                    vcltq_u8(v0, ctrl),
                );
                let h1 = vorrq_u8(
                    vorrq_u8(vceqq_u8(v1, quote), vceqq_u8(v1, slash)),
                    vcltq_u8(v1, ctrl),
                );
                if vmaxvq_u8(vorrq_u8(h0, h1)) != 0 {
                    return at + special_at_swar(&bytes[at..at + 32]);
                }
                at += 32;
            }
            if at + 16 <= len {
                let v = vld1q_u8(bytes.as_ptr().add(at));
                let hit = vorrq_u8(
                    vorrq_u8(vceqq_u8(v, quote), vceqq_u8(v, slash)),
                    vcltq_u8(v, ctrl),
                );
                if vmaxvq_u8(hit) != 0 {
                    return at + special_at_swar(&bytes[at..at + 16]);
                }
                at += 16;
            }
        }
    }
    at + special_at_swar(&bytes[at..])
}

#[inline]
fn special_at_swar(bytes: &[u8]) -> usize {
    const ONES: u64 = 0x0101_0101_0101_0101;
    const HIGH: u64 = 0x8080_8080_8080_8080;
    let mut at = 0;
    for chunk in bytes.as_chunks::<8>().0 {
        let word = u64::from_le_bytes(*chunk);
        let quote = word ^ (ONES * 0x22);
        let slash = word ^ (ONES * 0x5c);
        let found = (word.wrapping_sub(ONES * 0x20) & !word)
            | (quote.wrapping_sub(ONES) & !quote)
            | (slash.wrapping_sub(ONES) & !slash);
        if found & HIGH != 0 {
            return at + (found & HIGH).trailing_zeros() as usize / 8;
        }
        at += 8;
    }
    while at < bytes.len() {
        let byte = bytes[at];
        if byte < 0x20 || byte == b'"' || byte == b'\\' {
            return at;
        }
        at += 1;
    }
    at
}

fn push_escape(out: &mut Vec<u8>, byte: u8) {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let short = match byte {
        b'"' => b'"',
        b'\\' => b'\\',
        0x08 => b'b',
        0x0c => b'f',
        b'\n' => b'n',
        b'\r' => b'r',
        b'\t' => b't',
        _ => {
            out.extend_from_slice(b"\\u00");
            out.push(HEX[usize::from(byte >> 4)]);
            out.push(HEX[usize::from(byte & 0x0f)]);
            return;
        }
    };
    out.extend_from_slice(&[b'\\', short]);
}

/// The bytes of a Python `str`: UTF-8, or with `surrogatepass` when it holds
/// lone surrogates. That form sorts like code points.
pub(crate) fn string_bytes<'a>(text: &'a Bound<'_, PyString>) -> PyResult<Cow<'a, [u8]>> {
    match text.to_str() {
        Ok(valid) => Ok(Cow::Borrowed(valid.as_bytes())),
        Err(_) => text
            .call_method1("encode", ("utf-8", "surrogatepass"))?
            .extract::<Vec<u8>>()
            .map(Cow::Owned),
    }
}

/// Write [`string_bytes`] output as a JSON string; each lone surrogate becomes
/// `\udXXX`, as `json.dumps` writes it.
fn write_text(out: &mut Vec<u8>, bytes: &[u8]) -> PyResult<()> {
    let first = match std::str::from_utf8(bytes) {
        Ok(valid) => return write_string(out, valid),
        Err(error) => error,
    };
    out.push(b'"');
    let mut rest = bytes;
    let mut error = Some(first);
    while let Some(found) = error {
        let (valid, tail) = rest.split_at(found.valid_up_to());
        write_body(out, valid)?;
        let [a, b, c, tail @ ..] = tail else {
            return Err(PyValueError::new_err("invalid surrogate encoding"));
        };
        let unit = (u32::from(a & 0x0f) << 12) | (u32::from(b & 0x3f) << 6) | u32::from(c & 0x3f);
        out.extend_from_slice(format!("\\u{unit:04x}").as_bytes());
        rest = tail;
        error = std::str::from_utf8(rest).err();
    }
    write_body(out, rest)?;
    out.push(b'"');
    Ok(())
}

/// The escaped contents of a valid UTF-8 run, without the quotes.
fn write_body(out: &mut Vec<u8>, valid: &[u8]) -> PyResult<()> {
    let text = std::str::from_utf8(valid).map_err(|e| PyValueError::new_err(e.to_string()))?;
    push_escaped(out, text);
    Ok(())
}

/// A Python `str` as a JSON string. A valid one is written from the borrowed
/// UTF-8; one with lone surrogates takes the `surrogatepass` path.
fn write_pystring(out: &mut Vec<u8>, text: &Bound<'_, PyString>) -> PyResult<()> {
    match text.to_str() {
        Ok(valid) => write_string(out, valid),
        Err(_) => write_text(out, &string_bytes(text)?),
    }
}

/// Append a finite float in the same text `serde_json` gives a `Number`
/// (shortest round-trip digits, `1e+21`-style exponents, `1.0` for whole values).
fn push_float(out: &mut Vec<u8>, value: f64) -> PyResult<()> {
    if !value.is_finite() {
        return Err(PyValueError::new_err(
            "out of range float values are not JSON compliant",
        ));
    }
    serde_json::to_writer(out, &value).map_err(|e| PyValueError::new_err(e.to_string()))
}

/// Append the decimal text of `number`.
pub(crate) fn push_i64(out: &mut Vec<u8>, number: i64) {
    if number < 0 {
        out.push(b'-');
    }
    push_u64(out, number.unsigned_abs());
}

/// Append the decimal text of an unsigned 64-bit integer, two digits per step.
#[inline]
pub(crate) fn push_u64(out: &mut Vec<u8>, mut rest: u64) {
    const DIGITS: &[u8; 200] = b"\
        0001020304050607080910111213141516171819\
        2021222324252627282930313233343536373839\
        4041424344454647484950515253545556575859\
        6061626364656667686970717273747576777879\
        8081828384858687888990919293949596979899";
    if rest < 10 {
        out.push(b'0' + rest as u8);
        return;
    }
    let mut buf = [0u8; 20];
    let mut at = buf.len();
    while rest >= 100 {
        let pair = ((rest % 100) as usize) * 2;
        rest /= 100;
        at -= 2;
        buf[at] = DIGITS[pair];
        buf[at + 1] = DIGITS[pair + 1];
    }
    if rest >= 10 {
        let pair = (rest as usize) * 2;
        at -= 2;
        buf[at] = DIGITS[pair];
        buf[at + 1] = DIGITS[pair + 1];
    } else {
        at -= 1;
        buf[at] = b'0' + rest as u8;
    }
    out.extend_from_slice(&buf[at..]);
}

/// The text of a finite float, as `serde_json` writes a `Number`; the XML
/// encoder shares it.
pub(crate) fn float_text(value: f64) -> PyResult<String> {
    serde_json::Number::from_f64(value)
        .map(|number| number.to_string())
        .ok_or_else(|| PyValueError::new_err("out of range float values are not JSON compliant"))
}

/// Decimal text of a Python int, immune to a subclass overriding `__str__`.
pub(crate) fn int_text(value: &Bound<'_, PyAny>) -> PyResult<String> {
    let repr = value.py().get_type::<PyInt>().getattr("__repr__")?;
    repr.call1((value,))?.extract()
}

/// The bytes a dict key is written as; `sort_keys` on string keys orders by
/// them, which is the code point order `json.dumps` uses.
pub(crate) fn key_text(key: &Bound<'_, PyAny>) -> PyResult<Vec<u8>> {
    if let Ok(text) = key.cast::<PyString>() {
        return Ok(string_bytes(text)?.into_owned());
    }
    if key.is_instance_of::<PyBool>() {
        return Ok(if key.is_truthy()? { "true" } else { "false" }.into());
    }
    if key.is_instance_of::<PyInt>() {
        return Ok(int_text(key)?.into_bytes());
    }
    if key.is_none() {
        return Ok(b"null".to_vec());
    }
    Err(PyTypeError::new_err("keys must be str, int, bool or None"))
}

/// Rewrite every character outside printable ASCII (DEL and all non-ASCII) of
/// valid UTF-8 JSON as `\uXXXX` (a surrogate pair above the BMP), as `json.dumps`
/// does by default. Only string contents can hold such characters, so the
/// structure is untouched.
fn escape_non_ascii(json: &[u8]) -> Vec<u8> {
    let text = String::from_utf8_lossy(json);
    let mut out = Vec::with_capacity(json.len());
    let mut units = [0u16; 2];
    for ch in text.chars() {
        if ch.is_ascii() && ch != '\u{7f}' {
            out.push(ch as u8);
            continue;
        }
        for unit in ch.encode_utf16(&mut units) {
            out.extend_from_slice(format!("\\u{unit:04x}").as_bytes());
        }
    }
    out
}

/// How `encode_json` writes: compact by default; `indent` pretty-prints with that
/// many spaces, `sort_keys` orders object keys, and `default` is called for a
/// value that is not JSON (it must return something that is).
const MAX_INDENT: usize = 256;

struct Encoder<'py> {
    out: Vec<u8>,
    indent: Option<usize>,
    wire: WireOptions,
    sort_keys: bool,
    default: Option<Bound<'py, PyAny>>,
    hops: usize,
    /// Fused validate-and-encode of a `list[dict[str, object]]` (see
    /// [`encode_json_vec_strict`]): the items, every dict and every key must be
    /// exact builtins; `str`/`int`/`float` subclass values are accepted (no user
    /// code runs), anything else is a miss.
    strict: bool,
    /// Dict entries being written, one slice per open dict.
    pairs: Vec<Option<(Bound<'py, PyAny>, Bound<'py, PyAny>)>>,
    /// One-entry cache of the last schema class encoded, avoiding repeated
    /// plan lookups when encoding homogeneous lists of `Schema` instances.
    last_schema: Option<(
        Bound<'py, pyo3::types::PyType>,
        std::sync::Arc<crate::schema::JsonFieldPlan>,
    )>,
}

impl<'py> Encoder<'py> {
    fn newline(&mut self, depth: usize) {
        if let Some(width) = self.indent {
            self.out.push(b'\n');
            self.out.resize(self.out.len() + width * depth, b' ');
        }
    }

    fn colon(&mut self) {
        let spaced = self.indent.is_some() || self.wire.spaced;
        self.out
            .extend_from_slice(if spaced { b": " } else { b":" });
    }

    /// The item separator: `,`, and a space after it unless `indent` puts the
    /// next item on its own line (`json.dumps` rule).
    fn comma(&mut self) {
        self.out.push(b',');
        if self.wire.spaced && self.indent.is_none() {
            self.out.push(b' ');
        }
    }

    fn open(&mut self, bracket: u8) {
        self.out.push(bracket);
    }

    fn close(&mut self, bracket: u8, depth: usize, empty: bool) {
        if !empty {
            self.newline(depth);
        }
        self.out.push(bracket);
    }

    /// An exact `int` that fits `i64` is formatted here; big ints take the
    /// `int.__repr__` path.
    fn int_exact(&mut self, value: &Bound<'py, PyAny>) -> PyResult<()> {
        if let Ok(number) = value.extract::<i64>() {
            push_i64(&mut self.out, number);
            return Ok(());
        }
        self.out.extend_from_slice(int_text(value)?.as_bytes());
        Ok(())
    }

    /// An exact `int` that fits `i64` is formatted here; big ints and subclasses
    /// (which may override `__str__`) take the `int.__repr__` path.
    fn int(&mut self, value: &Bound<'py, PyAny>) -> PyResult<()> {
        if value.is_exact_instance_of::<PyInt>() {
            return self.int_exact(value);
        }
        self.out.extend_from_slice(int_text(value)?.as_bytes());
        Ok(())
    }

    /// A container at `depth` is the `depth + 1`th around the innermost value.
    fn enter(depth: usize) -> PyResult<()> {
        if depth >= MAX_DEPTH {
            return Err(PyValueError::new_err("value is nested too deeply"));
        }
        Ok(())
    }

    fn write(&mut self, value: &Bound<'py, PyAny>, depth: usize) -> PyResult<()> {
        if let Ok(text) = value.cast::<PyString>() {
            write_pystring(&mut self.out, text)
        } else if value.is_exact_instance_of::<PyInt>() {
            self.int_exact(value)
        } else if value.is_exact_instance_of::<PyFloat>() {
            push_float(&mut self.out, value.cast::<PyFloat>()?.value())
        } else if let Ok(dict) = value.cast::<PyDict>() {
            self.mapping(dict, depth)
        } else if value.is_exact_instance_of::<PyList>() || value.is_exact_instance_of::<PyTuple>()
        {
            self.sequence(value, depth)
        } else {
            self.scalar(value, depth)
        }
    }

    /// `None`, `bool`, `int` and `float`, then anything else through [`Self::object`].
    fn scalar(&mut self, value: &Bound<'py, PyAny>, depth: usize) -> PyResult<()> {
        if value.is_none() {
            self.out.extend_from_slice(b"null");
        } else if let Ok(flag) = value.cast::<PyBool>() {
            self.out
                .extend_from_slice(if flag.is_true() { b"true" } else { b"false" });
        } else if value.is_instance_of::<PyInt>() {
            self.int(value)?;
        } else if let Ok(float) = value.cast::<PyFloat>() {
            push_float(&mut self.out, float.value())?;
        } else {
            self.object(value, depth)?;
        }
        Ok(())
    }

    /// Entries in key order for `sort_keys`: string keys by code point, any other
    /// keys by Python comparison of the keys themselves, so `{10: 1, 2: 1}` puts
    /// `2` first and mixed key types raise `TypeError`, as in `json.dumps`.
    fn sorted_entries(
        &self,
        mut items: Vec<(Vec<u8>, Bound<'py, PyAny>, Bound<'py, PyAny>)>,
    ) -> PyResult<Vec<(Vec<u8>, Bound<'py, PyAny>)>> {
        if items
            .iter()
            .all(|entry| entry.1.is_instance_of::<PyString>())
        {
            items.sort_by(|a, b| a.0.cmp(&b.0));
        } else if let Some(py) = items.first().map(|entry| entry.1.py()) {
            let tagged = PyList::empty(py);
            for (at, entry) in items.iter().enumerate() {
                tagged.append((&entry.1, at))?;
            }
            tagged.sort()?;
            let mut order = Vec::with_capacity(items.len());
            for tag in tagged.iter() {
                order.push(tag.get_item(1)?.extract::<usize>()?);
            }
            let mut slots: Vec<_> = items.into_iter().map(Some).collect();
            items = order
                .into_iter()
                .filter_map(|at| slots[at].take())
                .collect();
        }
        Ok(items
            .into_iter()
            .map(|(text, _, item)| (text, item))
            .collect())
    }

    fn mapping(&mut self, dict: &Bound<'py, PyDict>, depth: usize) -> PyResult<()> {
        Self::enter(depth)?;
        if self.strict && !dict.is_exact_instance_of::<PyDict>() {
            return Err(strict_miss());
        }
        if self.sort_keys {
            return self.sorted_mapping(dict, depth);
        }
        // Entries go on a shared stack first: writing a value may run Python
        // code (`default`, `dump()`) that mutates the dict being walked.
        let start = self.pairs.len();
        self.pairs.extend(dict.iter().map(Some));
        let end = self.pairs.len();
        self.open(b'{');
        let result = self.mapping_entries(start, end, depth);
        self.pairs.truncate(start);
        result?;
        self.close(b'}', depth, start == end);
        Ok(())
    }

    fn mapping_entries(&mut self, start: usize, end: usize, depth: usize) -> PyResult<()> {
        for at in start..end {
            let Some((key, item)) = self.pairs[at].take() else {
                continue;
            };
            if at > start {
                self.comma();
            }
            self.newline(depth + 1);
            self.write_key(&key)?;
            self.colon();
            self.write(&item, depth + 1)?;
        }
        Ok(())
    }

    fn write_key(&mut self, key: &Bound<'py, PyAny>) -> PyResult<()> {
        if self.strict && !key.is_exact_instance_of::<PyString>() {
            return Err(strict_miss());
        }
        match key.cast::<PyString>() {
            Ok(text) => write_pystring(&mut self.out, text),
            Err(_) => write_text(&mut self.out, &key_text(key)?),
        }
    }

    fn sorted_mapping(&mut self, dict: &Bound<'py, PyDict>, depth: usize) -> PyResult<()> {
        let mut items = Vec::with_capacity(dict.len());
        for (key, item) in dict.iter() {
            items.push((key_text(&key)?, key, item));
        }
        let items = self.sorted_entries(items)?;
        self.open(b'{');
        let empty = items.is_empty();
        for (index, (key, item)) in items.into_iter().enumerate() {
            if index > 0 {
                self.comma();
            }
            self.newline(depth + 1);
            write_text(&mut self.out, &key)?;
            self.colon();
            self.write(&item, depth + 1)?;
        }
        self.close(b'}', depth, empty);
        Ok(())
    }

    /// A list or tuple, read by position; a list's length is re-read on every
    /// step, so a hook that resizes it cannot make the walk run out of bounds.
    fn sequence(&mut self, value: &Bound<'py, PyAny>, depth: usize) -> PyResult<()> {
        Self::enter(depth)?;
        self.open(b'[');
        let mut count = 0;
        if value.is_exact_instance_of::<PyList>() {
            // Read by position with an explicit length check: avoids raising
            // and discarding a Python IndexError at the end of every list while
            // staying safe if a hook mutates the list mid-walk.
            let list = value.cast::<PyList>()?;
            while count < list.len() {
                let item = list.get_item(count)?;
                self.element(&item, count, depth)?;
                count += 1;
            }
        } else if value.is_exact_instance_of::<PyTuple>() {
            let tuple = value.cast::<PyTuple>()?;
            let len = tuple.len();
            while count < len {
                let item = tuple.get_item(count)?;
                self.element(&item, count, depth)?;
                count += 1;
            }
        } else {
            // Subclasses keep their own `__iter__`, as `json.dumps` does.
            for item in value.try_iter()? {
                self.element(&item?, count, depth)?;
                count += 1;
            }
        }
        self.close(b']', depth, count == 0);
        Ok(())
    }

    fn element(&mut self, item: &Bound<'py, PyAny>, index: usize, depth: usize) -> PyResult<()> {
        if self.strict && depth == 0 && !item.is_exact_instance_of::<PyDict>() {
            return Err(strict_miss());
        }
        if index > 0 {
            self.comma();
        }
        self.newline(depth + 1);
        self.write(item, depth + 1)
    }

    /// Write what `dump()` or the `default` hook returned in place of a value: at
    /// the same indentation depth, with a separate budget so a hook that keeps
    /// producing new objects ends in an error instead of overflowing the stack.
    fn replace(&mut self, value: &Bound<'py, PyAny>, depth: usize) -> PyResult<()> {
        self.hops += 1;
        if self.hops > MAX_DEPTH {
            return Err(PyValueError::new_err("value is nested too deeply"));
        }
        let result = self.write(value, depth);
        self.hops -= 1;
        result
    }

    fn write_isoformat(&mut self, value: &Bound<'py, PyAny>) -> PyResult<()> {
        let py = value.py();
        let target = if self.wire.normalize_utc
            && !value.call_method0(intern!(py, "utcoffset"))?.is_none()
        {
            match value.call_method1(intern!(py, "astimezone"), (crate::pytypes::utc_tz(py)?,)) {
                Ok(converted) => Some(converted),
                Err(err) if err.is_instance_of::<pyo3::exceptions::PyOverflowError>(py) => None,
                Err(err) => return Err(err),
            }
        } else {
            None
        };
        let iso = target
            .as_ref()
            .unwrap_or(value)
            .call_method0(intern!(py, "isoformat"))?;
        if !self.wire.is_default() {
            let text = iso.str()?.to_string();
            return write_string(&mut self.out, &shape_datetime(&text, self.wire));
        }
        match iso.cast::<PyString>() {
            Ok(text) => write_pystring(&mut self.out, text),
            Err(_) => write_string(&mut self.out, &iso.str()?.to_string()),
        }
    }

    fn try_preencoded(&mut self, value: &Bound<'py, PyAny>) -> PyResult<bool> {
        if self.indent.is_some()
            || self.sort_keys
            || self.default.is_some()
            || !self.wire.is_default()
        {
            return Ok(false);
        }
        if let Some(handle) = preencoded_handle(value)? {
            self.out.extend_from_slice(&handle.json);
            return Ok(true);
        }
        Ok(false)
    }

    /// Objects that are not plain JSON values: schema instances, UUIDs, datetimes,
    /// anything with a `dump()` method, then the caller's `default` hook.
    fn object(&mut self, value: &Bound<'py, PyAny>, depth: usize) -> PyResult<()> {
        if self.strict {
            return Err(strict_miss());
        }
        if self.try_preencoded(value)? {
            return Ok(());
        }
        let value_type = value.get_type();
        if let Some((cached_type, plan)) = &self.last_schema {
            if value_type.is(cached_type) {
                let plan = std::sync::Arc::clone(plan);
                return self.schema_object(value, &plan, depth);
            }
        }
        if let Some((inner, declared)) = crate::schema::narrowed_parts(value) {
            return self.narrowed_object(&inner, &declared, depth);
        }
        if value.is_instance_of::<PyList>() || value.is_instance_of::<PyTuple>() {
            return self.sequence(value, depth);
        }
        // Exact UUIDs and datetimes cannot be schema instances: skip that lookup.
        if let Some(text) = crate::pytypes::exact_uuid_text(value)? {
            return write_string(&mut self.out, &text);
        }
        if value_type.is(crate::pytypes::datetime_class(value.py())?) {
            return self.write_isoformat(value);
        }
        if let Some(plan) = crate::schema::json_field_plan(value, quoted_json_key)? {
            self.last_schema = Some((value_type, std::sync::Arc::clone(&plan)));
            return self.schema_object(value, &plan, depth);
        }
        self.fallback_object(value, depth)
    }

    fn fallback_object(&mut self, value: &Bound<'py, PyAny>, depth: usize) -> PyResult<()> {
        if value.is_instance(crate::pytypes::uuid_class(value.py())?)? {
            write_string(&mut self.out, &value.str()?.to_string())?;
        } else if value.is_instance(crate::pytypes::datetime_class(value.py())?)? {
            self.write_isoformat(value)?;
        } else if let Some(text) = self.wire_text(value)? {
            write_string(&mut self.out, &text)?;
        } else if let Some(members) = self.set_members(value)? {
            self.replace(&members, depth)?;
        } else if let Some(member) = self.member_value(value)? {
            self.replace(&member, depth)?;
        } else if value.hasattr("dump")? {
            if !self.page(value, depth)? {
                let shown = self.dumped(value)?;
                self.replace(&shown, depth)?;
            }
        } else if let Some(hook) = self.default.clone() {
            let replacement = hook.call1((value,))?;
            if replacement.is(value) {
                return Err(PyValueError::new_err(
                    "the default hook returned the same object",
                ));
            }
            self.replace(&replacement, depth)?;
        } else {
            let name = value.get_type().name()?;
            return Err(PyTypeError::new_err(format!(
                "{name} is not JSON serializable"
            )));
        }
        Ok(())
    }

    /// What an object with a `dump()` method is replaced by. Its `dump()` has
    /// already written datetimes as text, so under wire options an object that
    /// has a `wire_form()` (the pages) offers its content with them as objects.
    fn dumped(&self, value: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        let wire_form = intern!(value.py(), "wire_form");
        if !self.wire.is_default() && value.hasattr(wire_form)? {
            return value.call_method0(wire_form);
        }
        value.call_method0("dump")
    }

    /// The wire text of a `date`, `time`, `timedelta`, `Decimal`, `bytes`,
    /// `memoryview` and the other text scalars, at any depth, the top level
    /// included. A `Secret` is always masked; `default` only runs for types
    /// Rust does not encode natively.
    fn wire_text(&self, value: &Bound<'py, PyAny>) -> PyResult<Option<String>> {
        if value.is_instance(crate::pytypes::secret_class(value.py())?)? {
            return Ok(Some(crate::schema::SECRET_MASK.to_owned()));
        }
        let text = crate::schema::wire_text(value)?;
        match text {
            Some(text) if self.wire.millis && is_time(value)? => {
                Ok(Some(shape_time(&text, self.wire).into_owned()))
            }
            other => Ok(other),
        }
    }

    /// The members of a set or frozenset as a sorted list.
    fn set_members(&self, value: &Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyAny>>> {
        let is_set = value.is_instance_of::<pyo3::types::PySet>()
            || value.is_instance_of::<pyo3::types::PyFrozenSet>();
        if !is_set {
            return Ok(None);
        }
        let members = crate::pytypes::sorted_members(value)?;
        Ok(Some(PyList::new(value.py(), members)?.into_any()))
    }

    /// The value an `Enum` member is written as.
    fn member_value(&self, value: &Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyAny>>> {
        crate::pytypes::enum_value(value)
    }

    /// A `Page` (exactly that class) whose items are all schema instances the
    /// encoder writes itself: its `dump()` keys with the items left as they are,
    /// so they are written once instead of first being dumped to dicts. The
    /// bytes are the same; anything else answers `false` and is dumped.
    fn page(&mut self, value: &Bound<'py, PyAny>, depth: usize) -> PyResult<bool> {
        let py = value.py();
        if !value.get_type().is(crate::pytypes::page_class(py)?) {
            return Ok(false);
        }
        if !value.getattr(intern!(py, "envelope"))?.is_none() {
            return Ok(false);
        }
        let items = value.getattr(intern!(py, "items"))?;
        let Ok(rows) = items.cast::<PyList>() else {
            return Ok(false);
        };
        if !all_native_schemas(rows)? {
            return Ok(false);
        }
        let shown = PyDict::new(py);
        shown.set_item(intern!(py, "items"), rows)?;
        for key in ["page", "page_size", "total", "pages"] {
            shown.set_item(key, value.getattr(key)?)?;
        }
        self.replace(shown.as_any(), depth)?;
        Ok(true)
    }

    /// A subclass instance where its base class is declared: written with the
    /// declared class's fields (its plan, resolved here by class: a plan holds no
    /// plan of a nested class), never seeding the one-entry cache. A declared
    /// class that decides its own `dump()` runs it on the instance through
    /// `declared_dump`, restricted to the declared fields.
    fn narrowed_object(
        &mut self,
        value: &Bound<'py, PyAny>,
        declared: &Bound<'py, pyo3::types::PyType>,
        depth: usize,
    ) -> PyResult<()> {
        let Some(plan) = crate::schema::json_field_plan_of(declared, quoted_json_key)? else {
            // The declared class decides its own shape, not the subclass.
            let dumped = crate::schema::declared_dump(value, declared, None, &[], false, true)?;
            return self.replace(&dumped, depth);
        };
        let prev_wire = self.wire;
        self.wire = plan.datetime_wire.apply(prev_wire);
        let result =
            Self::enter(depth).and_then(|()| self.schema_fields_staged(value, &plan, depth));
        self.wire = prev_wire;
        result
    }

    /// The value of the `index`th field as its declared type has it written.
    fn declared_field(
        plan: &crate::schema::JsonFieldPlan,
        index: usize,
        item: Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let Some(Some(guide)) = plan.guides.get(index) else {
            return Ok(item);
        };
        Ok(crate::schema::narrow(&item, guide, false)?.unwrap_or(item))
    }

    fn schema_object(
        &mut self,
        value: &Bound<'py, PyAny>,
        plan: &crate::schema::JsonFieldPlan,
        depth: usize,
    ) -> PyResult<()> {
        let prev_wire = self.wire;
        self.wire = plan.datetime_wire.apply(prev_wire);
        let result = self.schema_fields(value, plan, depth);
        self.wire = prev_wire;
        result
    }

    fn schema_fields(
        &mut self,
        value: &Bound<'py, PyAny>,
        plan: &crate::schema::JsonFieldPlan,
        depth: usize,
    ) -> PyResult<()> {
        Self::enter(depth)?;
        if plan.streamable && !self.sort_keys && self.default.is_none() {
            self.schema_fields_streaming(value, plan, depth)
        } else {
            self.schema_fields_staged(value, plan, depth)
        }
    }

    fn schema_fields_streaming(
        &mut self,
        value: &Bound<'py, PyAny>,
        plan: &crate::schema::JsonFieldPlan,
        depth: usize,
    ) -> PyResult<()> {
        let py = value.py();
        self.open(b'{');
        let mut written = false;
        for (index, entry) in plan.entries.iter().enumerate() {
            let mut item = value.getattr(entry.attr.bind(py))?;
            if item.is(&plan.unset) {
                continue;
            }
            if plan.guided {
                item = Self::declared_field(plan, index, item)?;
            }
            if written {
                self.comma();
            }
            self.newline(depth + 1);
            self.out.extend_from_slice(&entry.quoted_key);
            self.colon();
            let prev_wire = self.wire;
            self.wire = entry.datetime_wire.apply(prev_wire);
            let outcome = self.write(&item, depth + 1);
            self.wire = prev_wire;
            outcome?;
            written = true;
        }
        self.close(b'}', depth, !written);
        Ok(())
    }

    fn schema_fields_staged(
        &mut self,
        value: &Bound<'py, PyAny>,
        plan: &crate::schema::JsonFieldPlan,
        depth: usize,
    ) -> PyResult<()> {
        let py = value.py();
        let mut present = Vec::with_capacity(plan.entries.len());
        for (index, entry) in plan.entries.iter().enumerate() {
            let mut item = value.getattr(entry.attr.bind(py))?;
            if !item.is(&plan.unset) {
                if plan.guided {
                    item = Self::declared_field(plan, index, item)?;
                }
                present.push((entry, item));
            }
        }
        if self.sort_keys {
            present.sort_by(|a, b| a.0.wire_name.cmp(&b.0.wire_name));
        }
        let empty = present.is_empty();
        self.open(b'{');
        for (index, (entry, item)) in present.into_iter().enumerate() {
            if index > 0 {
                self.comma();
            }
            self.newline(depth + 1);
            self.out.extend_from_slice(&entry.quoted_key);
            self.colon();
            let prev_wire = self.wire;
            self.wire = entry.datetime_wire.apply(prev_wire);
            let outcome = self.write(&item, depth + 1);
            self.wire = prev_wire;
            outcome?;
        }
        self.close(b'}', depth, empty);
        Ok(())
    }
}

fn all_native_schemas(rows: &Bound<'_, PyList>) -> PyResult<bool> {
    let mut verified_type: Option<Bound<'_, pyo3::types::PyType>> = None;
    for row in rows.iter() {
        let row_type = row.get_type();
        if verified_type.as_ref().is_some_and(|seen| row_type.is(seen)) {
            continue;
        }
        if crate::schema::json_field_plan(&row, quoted_json_key)?.is_none() {
            return Ok(false);
        }
        verified_type = Some(row_type);
    }
    Ok(true)
}

/// Whether `value` is an instance of `module.class`, imported on demand; the
/// XML encoder uses it for UUIDs and datetimes.
pub(crate) fn is_instance_of_named(
    value: &Bound<'_, PyAny>,
    module: &str,
    class: &str,
) -> PyResult<bool> {
    let wanted = value.py().import(module)?.getattr(class)?;
    value.is_instance(&wanted)
}

fn preencoded_handle<'py>(
    value: &Bound<'py, PyAny>,
) -> PyResult<Option<PyRef<'py, crate::rows::PyProjectedRows>>> {
    if let Ok(handle) = value.extract::<PyRef<'py, crate::rows::PyProjectedRows>>() {
        return Ok(Some(handle));
    }
    let py = value.py();
    let ty = value.get_type();
    if !ty.is(crate::pytypes::projected_list_class(py)?)
        && !ty.is(crate::pytypes::projected_page_class(py)?)
        && !ty.is(crate::pytypes::projected_item_class(py)?)
    {
        return Ok(None);
    }
    let found = value.getattr(intern!(py, "_projected_handle"))?;
    if found.is_none() {
        return Ok(None);
    }
    Ok(found
        .extract::<PyRef<'py, crate::rows::PyProjectedRows>>()
        .ok())
}

fn is_plain_builtin(value: &Bound<'_, PyAny>) -> bool {
    value.is_exact_instance_of::<PyDict>()
        || value.is_exact_instance_of::<PyList>()
        || value.is_exact_instance_of::<PyString>()
        || value.is_exact_instance_of::<PyInt>()
        || value.is_exact_instance_of::<PyFloat>()
        || value.is_exact_instance_of::<PyBool>()
        || value.is_none()
}

fn strict_miss() -> PyErr {
    PyTypeError::new_err("the value is not a plain list of dicts with str keys")
}

// Direct GIL-bound encoding is kept here because `StrictEncoder` traverses
// abi3-safe borrowed CPython pointers without intermediate tree copies or
// Python callbacks (preserving small/medium payload speed), while native
// row-to-JSON paths bypass Python encoding via `preencoded_handle`.
fn encode_into<'py>(
    value: &Bound<'py, PyAny>,
    indent: Option<usize>,
    sort_keys: bool,
    default: Option<Bound<'py, PyAny>>,
    strict: bool,
    wire: WireOptions,
) -> PyResult<Bytes> {
    if indent.is_none() && !sort_keys && default.is_none() && wire.is_default() {
        if is_plain_builtin(value) {
            if let Ok(bytes) = StrictEncoder::encode_any(value.py(), value) {
                return Ok(bytes);
            }
        } else if let Some(handle) = preencoded_handle(value)? {
            return Ok(handle.json.clone());
        }
    }
    static LAST_LEN: AtomicUsize = AtomicUsize::new(512);
    let capacity = LAST_LEN.load(Ordering::Relaxed).clamp(512, 64 * 1024);
    let mut encoder = Encoder {
        out: Vec::with_capacity(capacity),
        indent,
        wire,
        sort_keys,
        default,
        hops: 0,
        strict,
        pairs: Vec::new(),
        last_schema: None,
    };
    encoder.write(value, 0)?;
    LAST_LEN.store(encoder.out.len(), Ordering::Relaxed);
    Ok(Bytes::from(encoder.out))
}

pub(crate) fn encode_json_bytes(value: &Bound<'_, PyAny>) -> PyResult<Bytes> {
    encode_into(value, None, false, None, false, WireOptions::default())
}

/// Fast single-pass strict encoder for `list[dict[str, object]]` responses.
///
/// # Safety invariants
/// - Only called with the GIL held (`py: Python<'_>`).
/// - Uses borrowed CPython pointers (`PyList_GetItem`, `PyTuple_GetItem`,
///   `PyDict_Next`) ONLY on exact built-in `list`, `tuple`, `dict`, `str`,
///   `int`, `float`, `bool`, and `None` objects.
/// - Never invokes any Python callback (`default`, `dump()`, `__str__`,
///   `__repr__`) while iterating a container, so no Python code can mutate or
///   reallocate any container during traversal.
/// - Exact `int` values overflowing `i64` are formatted via CPython's C
///   `PyObject_Str` (`long_to_decimal_string`, no Python callbacks). Any
///   non-exact type, lone surrogate, or formatting error returns `strict_miss()`
///   immediately so the caller runs the full checked encoder.
///
/// Direct-mapped per-call cache of encoded JSON object keys (`"key":`) stored
/// as `(ptr, start, len)` offsets into `StrictEncoder::out`, backed by a
/// thread-local table with a monotonic generation counter so per-call reset is
/// O(1) without zeroing the table.
///
/// Soundness: `StrictEncoder` holds the GIL and executes zero Python callbacks,
/// so no `PyObject` can be freed or reallocated during a single encode call, and
/// `gen` isolates every call from prior calls.
#[derive(Copy, Clone)]
struct KeySlot {
    ptr: usize,
    start: u32,
    gen: u32,
    len: u16,
}

const STRICT_KEY_SLOTS: usize = 256;

struct TlsKeyCache {
    gen: u32,
    slots: [KeySlot; STRICT_KEY_SLOTS],
}

impl TlsKeyCache {
    const fn new() -> Self {
        Self {
            gen: 0,
            slots: [KeySlot {
                ptr: 0,
                start: 0,
                gen: 0,
                len: 0,
            }; STRICT_KEY_SLOTS],
        }
    }

    #[inline]
    fn next_gen(&mut self) -> u32 {
        let next = self.gen.wrapping_add(1);
        if next == 0 {
            for slot in &mut self.slots {
                slot.gen = 0;
            }
            self.gen = 1;
            return 1;
        }
        self.gen = next;
        next
    }
}

thread_local! {
    /// Heap-allocated lazily so `core.abi3.so` stays well within glibc's small
    /// `dlopen` static TLS surplus (~2 KB on Linux).
    static STRICT_KEY_CACHE: std::cell::UnsafeCell<Option<Box<TlsKeyCache>>> = const {
        std::cell::UnsafeCell::new(None)
    };
}

struct StrictEncoder {
    out: Vec<u8>,
    gen: u32,
    slots: *mut KeySlot,
}

#[allow(unsafe_code)]
impl StrictEncoder {
    #[inline]
    fn with_capacity(capacity: usize) -> Self {
        let (gen, slots) = STRICT_KEY_CACHE.with(|cell| {
            // SAFETY: `StrictEncoder` is `!Send`, never re-enters itself
            // (zero Python callbacks), and is dropped before returning.
            let cache =
                unsafe { (*cell.get()).get_or_insert_with(|| Box::new(TlsKeyCache::new())) };
            let gen = cache.next_gen();
            (gen, cache.slots.as_mut_ptr())
        });
        Self {
            out: Vec::with_capacity(capacity),
            gen,
            slots,
        }
    }

    fn encode_any(py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<Bytes> {
        static LAST_ANY_LEN: AtomicUsize = AtomicUsize::new(512);
        let capacity = LAST_ANY_LEN
            .load(Ordering::Relaxed)
            .saturating_add(256)
            .clamp(512, 64 * 1024);
        let mut enc = Self::with_capacity(capacity);
        enc.write_value(py, value.as_ptr(), 0)?;
        LAST_ANY_LEN.store(enc.out.len(), Ordering::Relaxed);
        Ok(Bytes::from(enc.out))
    }

    fn encode_top_list(py: Python<'_>, list: &Bound<'_, PyAny>) -> PyResult<Bytes> {
        static LAST_STRICT_LEN: AtomicUsize = AtomicUsize::new(512);
        let ptr = list.as_ptr();
        // SAFETY: GIL is held; caller verified `list` is an exact `PyList`.
        let len = unsafe { pyo3::ffi::PyList_Size(ptr) };
        let estimated = (len.max(0) as usize).saturating_mul(128);
        let last = LAST_STRICT_LEN.load(Ordering::Relaxed).saturating_add(256);
        let capacity = last.max(estimated).clamp(512, 64 * 1024);
        let mut enc = Self::with_capacity(capacity);
        enc.out.push(b'[');
        for idx in 0..len {
            if idx > 0 {
                enc.out.push(b',');
            }
            // SAFETY: `ptr` is an exact `PyList`, `0 <= idx < len`, no Python
            // code runs during the loop, so the borrowed pointer stays valid.
            let item = unsafe { pyo3::ffi::PyList_GetItem(ptr, idx) };
            // SAFETY: GIL held, `item` is non-null for in-bounds index.
            if unsafe { pyo3::ffi::Py_TYPE(item) } != &raw mut pyo3::ffi::PyDict_Type {
                return Err(strict_miss());
            }
            enc.write_dict(py, item, 1)?;
        }
        enc.out.push(b']');
        LAST_STRICT_LEN.store(enc.out.len(), Ordering::Relaxed);
        Ok(Bytes::from(enc.out))
    }

    #[inline]
    fn write_str(&mut self, py: Python<'_>, ptr: *mut pyo3::ffi::PyObject) -> PyResult<()> {
        let mut size: pyo3::ffi::Py_ssize_t = 0;
        // SAFETY: GIL is held and caller verified `Py_TYPE(ptr) == &PyUnicode_Type`.
        let raw = unsafe { pyo3::ffi::PyUnicode_AsUTF8AndSize(ptr, &mut size) };
        if raw.is_null() {
            // Clear UnicodeEncodeError (lone surrogate) so the non-strict path handles it.
            // SAFETY: GIL is held.
            unsafe { pyo3::ffi::PyErr_Clear() };
            let _ = py;
            return Err(strict_miss());
        }
        // SAFETY: `PyUnicode_AsUTF8AndSize` guarantees valid UTF-8 of `size` bytes
        // borrowed for the lifetime of the string while the GIL is held.
        let bytes = unsafe { std::slice::from_raw_parts(raw.cast::<u8>(), size as usize) };
        push_json_bytes_with_suffix(&mut self.out, bytes, b'"', None);
        Ok(())
    }

    #[inline]
    fn write_key(&mut self, py: Python<'_>, key: *mut pyo3::ffi::PyObject) -> PyResult<()> {
        let addr = key as usize;
        let idx =
            (addr.wrapping_mul(0x9E37_79B9_7F4A_7C15_u64 as usize) >> 56) & (STRICT_KEY_SLOTS - 1);
        // SAFETY: `idx < STRICT_KEY_SLOTS`, `self.slots` points to the
        // thread-local `TlsKeyCache::slots` array for this non-reentrant call.
        let slot = unsafe { *self.slots.add(idx) };
        if slot.gen == self.gen && slot.ptr == addr {
            let start = slot.start as usize;
            let len = slot.len as usize;
            self.out.reserve(len);
            let cur = self.out.len();
            // SAFETY: `start + len <= cur` (written earlier in this call) and
            // `reserve(len)` ensures `cur + len <= capacity`, so source and
            // destination are strictly non-overlapping and in-bounds.
            unsafe {
                let base = self.out.as_mut_ptr();
                std::ptr::copy_nonoverlapping(base.add(start), base.add(cur), len);
                self.out.set_len(cur + len);
            }
            return Ok(());
        }
        // SAFETY: `key` is a valid borrowed pointer from `PyDict_Next`.
        if unsafe { pyo3::ffi::Py_TYPE(key) } != &raw mut pyo3::ffi::PyUnicode_Type {
            return Err(strict_miss());
        }
        let mut size: pyo3::ffi::Py_ssize_t = 0;
        // SAFETY: GIL is held and `key` is verified exact `PyUnicode`.
        let raw = unsafe { pyo3::ffi::PyUnicode_AsUTF8AndSize(key, &mut size) };
        if raw.is_null() {
            // SAFETY: GIL is held.
            unsafe { pyo3::ffi::PyErr_Clear() };
            let _ = py;
            return Err(strict_miss());
        }
        let start = self.out.len();
        // SAFETY: `raw` is valid UTF-8 of `size` bytes while the GIL is held.
        let bytes = unsafe { std::slice::from_raw_parts(raw.cast::<u8>(), size as usize) };
        push_json_bytes_with_suffix(&mut self.out, bytes, b'"', Some(b':'));
        let written = self.out.len() - start;
        if let (Ok(s), Ok(l)) = (u32::try_from(start), u16::try_from(written)) {
            // SAFETY: `idx < STRICT_KEY_SLOTS`, exclusively accessed by `self`.
            unsafe {
                *self.slots.add(idx) = KeySlot {
                    ptr: addr,
                    start: s,
                    gen: self.gen,
                    len: l,
                };
            }
        }
        Ok(())
    }

    fn write_dict(
        &mut self,
        py: Python<'_>,
        ptr: *mut pyo3::ffi::PyObject,
        depth: usize,
    ) -> PyResult<()> {
        Encoder::enter(depth)?;
        let start = self.out.len();
        self.out.push(b'{');
        let mut pos: pyo3::ffi::Py_ssize_t = 0;
        let mut key: *mut pyo3::ffi::PyObject = std::ptr::null_mut();
        let mut val: *mut pyo3::ffi::PyObject = std::ptr::null_mut();
        // SAFETY: `ptr` is an exact `PyDict`, GIL is held, and no Python code
        // runs inside the loop so the dict cannot be mutated during `PyDict_Next`.
        while unsafe { pyo3::ffi::PyDict_Next(ptr, &mut pos, &mut key, &mut val) } != 0 {
            self.write_key(py, key)?;
            self.write_value(py, val, depth + 1)?;
            self.out.push(b',');
        }
        if self.out.len() > start + 1 {
            if let Some(last) = self.out.last_mut() {
                *last = b'}';
            }
        } else {
            self.out.push(b'}');
        }
        Ok(())
    }

    fn write_list(
        &mut self,
        py: Python<'_>,
        ptr: *mut pyo3::ffi::PyObject,
        depth: usize,
    ) -> PyResult<()> {
        Encoder::enter(depth)?;
        // SAFETY: `ptr` is an exact `PyList`, GIL is held.
        let len = unsafe { pyo3::ffi::PyList_Size(ptr) };
        self.out.push(b'[');
        for idx in 0..len {
            if idx > 0 {
                self.out.push(b',');
            }
            // SAFETY: in-bounds index, no Python code mutates the list.
            let item = unsafe { pyo3::ffi::PyList_GetItem(ptr, idx) };
            self.write_value(py, item, depth + 1)?;
        }
        self.out.push(b']');
        Ok(())
    }

    fn write_tuple(
        &mut self,
        py: Python<'_>,
        ptr: *mut pyo3::ffi::PyObject,
        depth: usize,
    ) -> PyResult<()> {
        Encoder::enter(depth)?;
        // SAFETY: `ptr` is an exact `PyTuple`, GIL is held.
        let len = unsafe { pyo3::ffi::PyTuple_Size(ptr) };
        self.out.push(b'[');
        for idx in 0..len {
            if idx > 0 {
                self.out.push(b',');
            }
            // SAFETY: in-bounds index on immutable `PyTuple`.
            let item = unsafe { pyo3::ffi::PyTuple_GetItem(ptr, idx) };
            self.write_value(py, item, depth + 1)?;
        }
        self.out.push(b']');
        Ok(())
    }

    fn write_big_int(&mut self, py: Python<'_>, ptr: *mut pyo3::ffi::PyObject) -> PyResult<()> {
        // SAFETY: `ptr` is an exact `PyLong`, so `PyObject_Str` invokes
        // CPython's C decimal formatter with no Python callbacks.
        let text_obj = unsafe { Bound::from_owned_ptr_or_err(py, pyo3::ffi::PyObject_Str(ptr)) }?;
        let mut size: pyo3::ffi::Py_ssize_t = 0;
        // SAFETY: `text_obj` is a freshly created `PyUnicode` ASCII digit string.
        let raw = unsafe { pyo3::ffi::PyUnicode_AsUTF8AndSize(text_obj.as_ptr(), &mut size) };
        if raw.is_null() {
            // SAFETY: GIL is held.
            unsafe { pyo3::ffi::PyErr_Clear() };
            return Err(strict_miss());
        }
        // SAFETY: `raw` is valid UTF-8 of `size` bytes owned by `text_obj`.
        let bytes = unsafe { std::slice::from_raw_parts(raw.cast::<u8>(), size as usize) };
        self.out.extend_from_slice(bytes);
        Ok(())
    }

    fn write_value(
        &mut self,
        py: Python<'_>,
        ptr: *mut pyo3::ffi::PyObject,
        depth: usize,
    ) -> PyResult<()> {
        // SAFETY: GIL is held and `ptr` is a valid borrowed `PyObject*`.
        let ty = unsafe { pyo3::ffi::Py_TYPE(ptr) };
        if ty == &raw mut pyo3::ffi::PyUnicode_Type {
            return self.write_str(py, ptr);
        }
        if ty == &raw mut pyo3::ffi::PyLong_Type {
            let mut overflow: std::ffi::c_int = 0;
            // SAFETY: `ptr` is an exact `PyLong`, GIL is held.
            let num = unsafe { pyo3::ffi::PyLong_AsLongLongAndOverflow(ptr, &mut overflow) };
            if overflow != 0 {
                return self.write_big_int(py, ptr);
            }
            push_i64(&mut self.out, num);
            return Ok(());
        }
        if ty == &raw mut pyo3::ffi::PyFloat_Type {
            // SAFETY: `ptr` is an exact `PyFloat`, GIL is held.
            let num = unsafe { pyo3::ffi::PyFloat_AsDouble(ptr) };
            return push_float(&mut self.out, num);
        }
        if ty == &raw mut pyo3::ffi::PyBool_Type {
            // SAFETY: `Py_True` is a static singleton, GIL is held.
            let is_true = ptr == unsafe { pyo3::ffi::Py_True() };
            self.out
                .extend_from_slice(if is_true { b"true" } else { b"false" });
            return Ok(());
        }
        // SAFETY: `Py_None` is a static singleton, GIL is held.
        if ptr == unsafe { pyo3::ffi::Py_None() } {
            self.out.extend_from_slice(b"null");
            return Ok(());
        }
        if ty == &raw mut pyo3::ffi::PyDict_Type {
            return self.write_dict(py, ptr, depth);
        }
        if ty == &raw mut pyo3::ffi::PyList_Type {
            return self.write_list(py, ptr, depth);
        }
        if ty == &raw mut pyo3::ffi::PyTuple_Type {
            return self.write_tuple(py, ptr, depth);
        }
        Err(strict_miss())
    }
}

/// One-pass check and encode of a `list[dict[str, object]]` response: the same
/// bytes as [`encode_json_bytes`] when the value is an exact `list` of exact `dict`
/// items whose keys, at every depth, are exact `str`, and no value needs Python
/// code to be written. Anything else, or any encode error, is a miss: an error
/// the caller answers by running the checked, non-strict path.
pub(crate) fn encode_json_bytes_strict(value: &Bound<'_, PyAny>) -> PyResult<Bytes> {
    if !value.is_exact_instance_of::<PyList>() {
        return Err(strict_miss());
    }
    StrictEncoder::encode_top_list(value.py(), value)
}

/// Serialise plain Python values (`dict`, `list`, `tuple`, `str`, `int`,
/// `float`, `bool`, `None`), schema instances, UUIDs and datetimes to UTF-8 JSON:
/// compact by default, `indent` spaces when given, `sort_keys` to order object
/// keys (by their text, like `json.dumps`), `default` to serialise anything
/// else, `ensure_ascii` to escape every non-ASCII character. `NaN` and infinities raise
/// `ValueError`; an unsupported value without a `default` raises `TypeError`.
#[pyfunction]
#[pyo3(signature = (value, indent=None, sort_keys=false, default=None, ensure_ascii=false, wire=None))]
pub fn encode_json<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
    indent: Option<usize>,
    sort_keys: bool,
    default: Option<Bound<'py, PyAny>>,
    ensure_ascii: bool,
    wire: Option<&PyJsonWire>,
) -> PyResult<Bound<'py, PyBytes>> {
    if indent.is_some_and(|width| width > MAX_INDENT) {
        return Err(PyValueError::new_err(format!(
            "indent must be at most {MAX_INDENT}"
        )));
    }
    let options = wire.map_or_else(WireOptions::default, PyJsonWire::options);
    let out = encode_into(value, indent, sort_keys, default, false, options)?;
    if ensure_ascii {
        return Ok(PyBytes::new(py, &escape_non_ascii(&out)));
    }
    Ok(PyBytes::new(py, &out))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_word_scan_finds_the_first_special_byte_like_a_byte_loop() {
        let naive = |bytes: &[u8]| {
            bytes
                .iter()
                .position(|&b| b < 0x20 || b == b'"' || b == b'\\')
                .unwrap_or(bytes.len())
        };
        for length in 0..20 {
            for position in 0..length {
                for byte in 0..=255u8 {
                    let mut bytes = vec![b'a'; length];
                    bytes[position] = byte;
                    bytes[length - 1] = if position + 1 < length { b'\\' } else { byte };
                    assert_eq!(special_at(&bytes), naive(&bytes), "{bytes:?}");
                }
            }
        }
        assert_eq!(special_at(b""), 0);
        assert_eq!(
            special_at("é日本語 plain".as_bytes()),
            "é日本語 plain".len()
        );
    }

    #[test]
    fn simd_word_scan_boundaries_match_byte_loop() {
        // Exercise 16B/32B/64B SIMD and SWAR tail boundaries, including high bytes (>= 0x80).
        for length in [16usize, 31, 32, 33, 47, 48, 49, 64, 65] {
            let mut plain = vec![b'x'; length];
            plain[length / 2] = 0xC3;
            assert_eq!(special_at(&plain), length, "plain len={length}");
            for pos in [0, 7, 8, 15, 16, 31, 32, length - 1] {
                if pos >= length {
                    continue;
                }
                for special in [0x00u8, 0x1F, b'"', b'\\'] {
                    let mut buf = plain.clone();
                    buf[pos] = special;
                    assert_eq!(
                        special_at(&buf),
                        pos,
                        "len={length} pos={pos} special={special:#x}"
                    );
                }
            }
        }
    }

    #[test]
    fn push_u64_and_i64_match_decimal_formatting_across_boundaries() {
        for value in [
            0u64,
            1,
            9,
            10,
            99,
            100,
            999,
            1000,
            9999,
            10_000,
            u64::from(u32::MAX),
            u64::MAX,
        ] {
            let mut out = Vec::new();
            push_u64(&mut out, value);
            assert_eq!(String::from_utf8(out).unwrap(), value.to_string());
        }
        for value in [i64::MIN, -1_000_000, -10, -1, 0, 1, 10, i64::MAX] {
            let mut out = Vec::new();
            push_i64(&mut out, value);
            assert_eq!(String::from_utf8(out).unwrap(), value.to_string());
        }
    }

    #[test]
    fn strict_key_cache_isolates_calls_and_handles_collisions() {
        Python::initialize();
        Python::attach(|py| {
            // >256 distinct keys forces direct-mapped slot eviction within a single call,
            // and repeated calls with different dicts exercise generation isolation.
            let wide = PyDict::new(py);
            for i in 0..320 {
                wide.set_item(format!("key_{i:03}"), i).unwrap();
            }
            let rows = PyList::new(py, [wide.clone(), wide]).unwrap();
            let first = encode_json_bytes_strict(rows.as_any()).unwrap();
            let second = encode_json_bytes(rows.as_any()).unwrap();
            assert_eq!(first, second);

            let other = PyDict::new(py);
            other.set_item("alpha", "a\"b").unwrap();
            other.set_item("beta", 42).unwrap();
            let other_rows = PyList::new(py, [other]).unwrap();
            assert_eq!(
                encode_json_bytes_strict(other_rows.as_any())
                    .unwrap()
                    .as_ref(),
                br#"[{"alpha":"a\"b","beta":42}]"#
            );
        });
    }

    /// Both builders over the same text: the same error message, or values
    /// with the same Python `repr()` (which tells `1`, `1.0` and `True`
    /// apart and shows key order). `true` when the text was accepted.
    fn same_decoding(py: Python<'_>, text: &[u8]) -> bool {
        let python = decode_json(py, text);
        let native = decode_json_document(text);
        let shown = String::from_utf8_lossy(text);
        match (python, native) {
            (Ok(python), Ok(native)) => {
                let rebuilt = json_to_python(py, &native.root).unwrap();
                let repr = |value: &Bound<'_, PyAny>| value.repr().unwrap().to_string();
                assert_eq!(repr(&rebuilt), repr(&python), "{shown}");
                assert!(rebuilt.eq(&python).unwrap(), "{shown}");
                true
            }
            (Err(python), Err(native)) => {
                assert_eq!(python.value(py).to_string(), native, "{shown}");
                false
            }
            (python, native) => panic!("{shown}: {python:?} vs {native:?}"),
        }
    }

    const ACCEPTED: [&str; 24] = [
        "null",
        " true ",
        "false",
        "0",
        "-0",
        "-0.0",
        "1.5e3",
        "1E-2",
        "9223372036854775807",
        "-9223372036854775808",
        "9223372036854775808",
        "-123456789012345678901234567890",
        "1e308",
        "\"\"",
        r#""a\"b\\c\/d\b\f\n\r\t""#,
        r#""\u00e9\ud83d\ude00\u0000""#,
        "\"日本語 é\"",
        "[]",
        "[1, [2, [3]], {}]",
        r#"{"a": 1, "b": [true, null], "c": {"d": "e"}}"#,
        r#"{"k": 1, "j": 2, "k": 3}"#,
        r#"{"k": {"x": 1}, "k": [2]}"#,
        "\t\n\r [ ] \n",
        r#"{"é": "\u00e9", "": ""}"#,
    ];

    const REFUSED: [&str; 34] = [
        "",
        " ",
        "nul",
        "tru",
        "[1,]",
        "{\"a\":1,}",
        "{'a': 1}",
        "{\"a\" 1}",
        "{1: 2}",
        "[1 2]",
        "01",
        "1.",
        ".5",
        "-",
        "1e",
        "1e+",
        "NaN",
        "Infinity",
        "1e400",
        "-1e400",
        "\"\\ud800\"",
        "\"\\ud800\\u0041\"",
        "\"\\udc00\"",
        "\"\\x41\"",
        "\"\\u12\"",
        "\"\\u12g4\"",
        "\"abc",
        "\"a\\n",
        "\"a\\nb\u{1}\"",
        "\"a\u{1}b\"",
        "\u{feff}{}",
        "{} {}",
        "[1] x",
        "/* c */ 1",
    ];

    #[test]
    fn the_json_tree_decodes_exactly_like_decode_json() {
        Python::initialize();
        Python::attach(|py| {
            for text in ACCEPTED {
                assert!(same_decoding(py, text.as_bytes()), "{text} should decode");
            }
            for text in REFUSED {
                assert!(!same_decoding(py, text.as_bytes()), "{text} is refused");
            }
            let deep = "[".repeat(128) + &"]".repeat(128);
            assert!(same_decoding(py, deep.as_bytes()));
            let deeper = "[".repeat(129) + &"]".repeat(129);
            assert!(!same_decoding(py, deeper.as_bytes()));
            assert!(!same_decoding(py, b"\"\xff\""));
            assert!(!same_decoding(py, b"{\"\xc3\x28\": 1}"));
        });
    }

    #[test]
    fn the_json_tree_keeps_python_dict_semantics_and_flags_big_integers() {
        let document = decode_json_document(br#"{"b": 1, "a": 2, "b": 3}"#).unwrap();
        let Json::Object(object) = &document.root else {
            panic!("an object");
        };
        assert_eq!(object.keys().collect::<Vec<_>>(), vec!["b", "a"]);
        assert_eq!(object.get("b"), Some(&Json::Int(3)));
        assert!(object.contains("a") && !object.contains("c"));
        assert!(!document.big_integers);
        let big = decode_json_document(b"[1, 99999999999999999999]").unwrap();
        assert!(big.big_integers);
        assert_eq!(
            big.root,
            Json::List(vec![
                Json::Int(1),
                Json::BigInt("99999999999999999999".into())
            ])
        );
    }

    #[test]
    fn encode_json_bytes_matches_encode_json_and_recovers_from_errors() {
        Python::initialize();
        Python::attach(|py| {
            let nested = PyDict::new(py);
            nested.set_item("k", "v").unwrap();
            let plain = PyDict::new(py);
            plain.set_item("a", 1).unwrap();
            plain.set_item("b", "text").unwrap();
            plain.set_item("nested", nested).unwrap();
            let via_bytes = encode_json_bytes(plain.as_any()).unwrap();
            let via_py = encode_json(py, plain.as_any(), None, false, None, false, None).unwrap();
            assert_eq!(via_bytes.as_ref(), via_py.as_bytes());

            let failing = PyDict::new(py);
            failing.set_item("ok", 1).unwrap();
            failing.set_item("bad", f64::NAN).unwrap();
            assert!(encode_json_bytes(failing.as_any()).is_err());
            assert_eq!(encode_json_bytes(plain.as_any()).unwrap(), via_bytes);
        });
    }

    #[test]
    fn preencoded_projected_rows_share_underlying_buffer_without_copy() {
        Python::initialize();
        Python::attach(|py| {
            let payload = Bytes::from(vec![b'['; 4096]);
            let original_ptr = payload.as_ptr();
            let rows = Bound::new(
                py,
                crate::rows::PyProjectedRows::new(
                    payload,
                    hinoki_orm::RawRows::Decoded(hinoki_orm::RowSet {
                        columns: std::sync::Arc::from([]),
                        rows: Vec::new(),
                    }),
                    Vec::new(),
                    None,
                ),
            )
            .unwrap();
            let encoded = encode_json_bytes(rows.as_any()).unwrap();
            assert_eq!(encoded.len(), 4096);
            assert_eq!(encoded.as_ptr(), original_ptr);
        });
    }

    #[test]
    fn strict_encoding_matches_the_plain_bytes_and_misses_everything_else() {
        Python::initialize();
        Python::attach(|py| {
            let first = PyDict::new(py);
            first.set_item("id", 1).unwrap();
            first.set_item("name", "caf\u{e9} \"x\"").unwrap();
            first.set_item("score", 1.5).unwrap();
            first
                .set_item("tags", PyList::new(py, ["a", "b"]).unwrap())
                .unwrap();
            first.set_item("none", py.None()).unwrap();
            let rows = PyList::new(py, [first, PyDict::new(py)]).unwrap();
            let plain = encode_json_bytes(rows.as_any()).unwrap();
            assert_eq!(encode_json_bytes_strict(rows.as_any()).unwrap(), plain);
            let empty = PyList::empty(py);
            assert_eq!(
                encode_json_bytes_strict(empty.as_any()).unwrap().as_ref(),
                b"[]"
            );

            let copy = rows.call_method0("copy").unwrap();
            assert!(encode_json_bytes_strict(&copy).is_ok());
            let not_list = pyo3::types::PyTuple::new(py, [PyDict::new(py)]).unwrap();
            assert!(encode_json_bytes_strict(not_list.as_any()).is_err());
            assert!(encode_json_bytes_strict(PyDict::new(py).as_any()).is_err());

            let int_key = PyDict::new(py);
            int_key.set_item(1, "v").unwrap();
            let nested_key = PyDict::new(py);
            nested_key.set_item("in", int_key.clone()).unwrap();
            for bad in [
                PyList::new(py, [1]).unwrap(),
                PyList::new(py, [int_key]).unwrap(),
                PyList::new(py, [nested_key]).unwrap(),
            ] {
                assert!(encode_json_bytes_strict(bad.as_any()).is_err());
            }
            let nan = PyDict::new(py);
            nan.set_item("x", f64::NAN).unwrap();
            let nan_rows = PyList::new(py, [nan]).unwrap();
            assert!(encode_json_bytes_strict(nan_rows.as_any()).is_err());
        });
    }

    #[test]
    fn strict_encoder_handles_subclasses_bigints_surrogates_and_tuples() {
        Python::initialize();
        Python::attach(|py| {
            // Nested tuple/list/dict/bool/int/float/None matches full encoder.
            let payload = py
                .eval(
                    c"[{'a': (1, True, False, None, 1.5, 'hi\\n\"'), 'b': {'c': [-42, 0]}}]",
                    None,
                    None,
                )
                .unwrap();
            let strict = encode_json_bytes_strict(&payload).unwrap();
            assert_eq!(
                strict.as_ref(),
                br#"[{"a":[1,true,false,null,1.5,"hi\n\""],"b":{"c":[-42,0]}}]"#
            );
            assert_eq!(encode_json_bytes(&payload).unwrap(), strict);

            // Exact big integer (> i64::MAX) is encoded directly in strict mode.
            let big = py.eval(c"[{'n': 10**30}]", None, None).unwrap();
            assert_eq!(
                encode_json_bytes_strict(&big).unwrap().as_ref(),
                b"[{\"n\":1000000000000000000000000000000}]"
            );
            assert_eq!(
                encode_json_bytes(&big).unwrap().as_ref(),
                b"[{\"n\":1000000000000000000000000000000}]"
            );

            // Subclasses of int/str/dict/list bail out of strict so custom __str__/methods are never skipped.
            let locals = PyDict::new(py);
            py.run(
                c"
class MyInt(int): pass
class MyStr(str): pass
class MyDict(dict): pass
class MyList(list): pass
cases = [
    [{'v': MyInt(7)}],
    [{'v': MyStr('x')}],
    [MyDict(a=1)],
    MyList([{'a': 1}]),
    [{'v': '\\ud800'}],
]
",
                None,
                Some(&locals),
            )
            .unwrap();
            let cases = locals.get_item("cases").unwrap().unwrap();
            for item in cases.cast::<PyList>().unwrap().iter() {
                assert!(encode_json_bytes_strict(&item).is_err());
            }
        });
    }
    const SPACED: WireOptions = WireOptions {
        spaced: true,
        utc_z: false,
        millis: false,
        normalize_utc: false,
    };
    const DJANGO: WireOptions = WireOptions {
        spaced: true,
        utc_z: true,
        millis: true,
        normalize_utc: false,
    };

    #[test]
    fn datetimes_follow_the_wire_options_like_djangojsonencoder() {
        let shaped = |text, wire| shape_datetime(text, wire).into_owned();
        let micro = "2026-01-02T03:04:05.678901+00:00";
        assert_eq!(shaped(micro, WireOptions::default()), micro);
        assert_eq!(shaped(micro, SPACED), micro);
        assert_eq!(shaped(micro, DJANGO), "2026-01-02T03:04:05.678Z");
        // Truncated, never rounded; a fraction below a millisecond keeps `.000`.
        assert_eq!(
            shaped("2026-01-02T03:04:05.999999+00:00", DJANGO),
            "2026-01-02T03:04:05.999Z"
        );
        assert_eq!(
            shaped("2026-01-02T03:04:05.000123+00:00", DJANGO),
            "2026-01-02T03:04:05.000Z"
        );
        // No fraction, other offsets and naive values keep their form.
        assert_eq!(
            shaped("2026-01-02T03:04:05+00:00", DJANGO),
            "2026-01-02T03:04:05Z"
        );
        assert_eq!(
            shaped("2026-01-02T05:04:05.678901+02:00", DJANGO),
            "2026-01-02T05:04:05.678+02:00"
        );
        assert_eq!(
            shaped("2026-01-02T03:04:05.678901", DJANGO),
            "2026-01-02T03:04:05.678"
        );
        let z_only = WireOptions {
            utc_z: true,
            ..WireOptions::default()
        };
        assert_eq!(shaped(micro, z_only), "2026-01-02T03:04:05.678901Z");
        assert_eq!(
            shaped("2026-01-02T03:04:05-00:00", z_only),
            "2026-01-02T03:04:05-00:00"
        );
    }

    #[test]
    fn times_lose_microseconds_only_in_millisecond_form() {
        let shaped = |text, wire| shape_time(text, wire).into_owned();
        assert_eq!(shaped("01:02:03.456789", DJANGO), "01:02:03.456");
        assert_eq!(
            shaped("01:02:03.456789+05:30", DJANGO),
            "01:02:03.456+05:30"
        );
        assert_eq!(shaped("01:02:03", DJANGO), "01:02:03");
        assert_eq!(shaped("01:02:03.000500", DJANGO), "01:02:03.000");
        assert_eq!(shaped("01:02:03.456789", SPACED), "01:02:03.456789");
    }

    #[test]
    fn the_python_encoder_spaces_separators_and_lets_indent_win() {
        Python::initialize();
        Python::attach(|py| {
            let item = PyDict::new(py);
            item.set_item("a", 1).unwrap();
            item.set_item("b", PyList::new(py, [1, 2]).unwrap())
                .unwrap();
            let encode = |indent, wire: WireOptions| {
                let out = encode_into(item.as_any(), indent, false, None, false, wire).unwrap();
                String::from_utf8(out.to_vec()).unwrap()
            };
            assert_eq!(encode(None, WireOptions::default()), r#"{"a":1,"b":[1,2]}"#);
            assert_eq!(encode(None, SPACED), r#"{"a": 1, "b": [1, 2]}"#);
            assert_eq!(
                encode(Some(1), SPACED),
                encode(Some(1), WireOptions::default())
            );
            let empty = PyDict::new(py);
            let out = encode_into(empty.as_any(), None, false, None, false, SPACED).unwrap();
            assert_eq!(out.as_ref(), b"{}");
        });
    }
}
