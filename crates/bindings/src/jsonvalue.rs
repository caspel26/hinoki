//! What `hinoki.JsonValue` accepts, checked in one walk: used by `Schema`
//! fields of that type and by writes of `JsonValue` model columns.

use pyo3::prelude::*;
use pyo3::types::{
    PyBool, PyBytes, PyDict, PyFloat, PyFrozenSet, PyInt, PyList, PySet, PyString, PyTuple,
};

use crate::pytypes;

/// The most containers a JSON column value nests: what the database drivers
/// can decode back.
pub(crate) const MAX_COLUMN_DEPTH: usize = 127;
const MAX_KEY_ECHO: usize = 64;

/// Why a value is not a `JsonValue`, and where inside it.
pub(crate) struct Fault {
    pub(crate) code: &'static str,
    pub(crate) message: String,
    /// Path segments from the innermost outwards (collected while unwinding).
    segments: Vec<String>,
}

impl Fault {
    fn new(code: &'static str, message: impl Into<String>) -> Box<Self> {
        Box::new(Self {
            code,
            message: message.into(),
            segments: Vec::new(),
        })
    }

    /// The path of the offending value, starting at `base`.
    pub(crate) fn path(&self, base: &str) -> String {
        let mut path = base.to_owned();
        for segment in self.segments.iter().rev() {
            if !path.is_empty() && !segment.starts_with('[') {
                path.push('.');
            }
            path.push_str(segment);
        }
        path
    }
}

type Walked = Result<(), Box<Fault>>;

fn text_fault(text: &Bound<'_, PyString>, code: &'static str) -> Walked {
    match text.to_str() {
        Err(_) => Err(Fault::new("type", "must be valid Unicode text")),
        Ok(found) if found.contains('\0') => {
            Err(Fault::new(code, "must not contain NUL characters"))
        }
        Ok(_) => Ok(()),
    }
}

fn number_fault(value: &Bound<'_, PyAny>) -> Walked {
    if let Ok(float) = value.cast::<PyFloat>() {
        return if float.value().is_finite() {
            Ok(())
        } else {
            Err(Fault::new("type", "must be a finite number"))
        };
    }
    // Beyond 64 bits the digits are written as text, which Python bounds.
    if value.extract::<i64>().is_ok() || value.str().is_ok() {
        Ok(())
    } else {
        Err(Fault::new("type", "integer has too many digits"))
    }
}

fn enter(depth: usize) -> Walked {
    if depth >= MAX_COLUMN_DEPTH {
        return Err(Fault::new("depth", "input is nested too deeply"));
    }
    Ok(())
}

fn list_fault(list: &Bound<'_, PyList>, depth: usize) -> Walked {
    enter(depth)?;
    for (index, item) in list.iter().enumerate() {
        walk(&item, depth + 1).map_err(|mut fault| {
            fault.segments.push(format!("[{index}]"));
            fault
        })?;
    }
    Ok(())
}

fn dict_fault(dict: &Bound<'_, PyDict>, depth: usize) -> Walked {
    enter(depth)?;
    for (key, item) in dict.iter() {
        let Ok(name) = key.cast::<PyString>() else {
            return Err(Fault::new("type", "object keys must be strings"));
        };
        text_fault(name, "key_nul")?;
        walk(&item, depth + 1).map_err(|mut fault| {
            let shown = name.to_string_lossy().chars().take(MAX_KEY_ECHO).collect();
            fault.segments.push(shown);
            fault
        })?;
    }
    Ok(())
}

fn walk(value: &Bound<'_, PyAny>, depth: usize) -> Walked {
    if value.is_none() {
        return Ok(());
    }
    if let Ok(text) = value.cast::<PyString>() {
        return text_fault(text, "nul");
    }
    // `bool` is a subclass of `int`.
    if value.is_instance_of::<PyInt>() || value.is_instance_of::<PyFloat>() {
        return number_fault(value);
    }
    if let Ok(list) = value.cast::<PyList>() {
        return list_fault(list, depth);
    }
    if let Ok(dict) = value.cast::<PyDict>() {
        return dict_fault(dict, depth);
    }
    let kind = value
        .get_type()
        .name()
        .map_or_else(|_| "this value".to_owned(), |name| name.to_string());
    Err(Fault::new("type", format!("{kind} is not a JSON value")))
}

/// The first reason `value` is not a `JsonValue`, or `None` when it is one.
pub(crate) fn fault(value: &Bound<'_, PyAny>) -> Option<Box<Fault>> {
    walk(value, 0).err()
}

/// `(path, code, message)` of the first reason `value` is not a `JsonValue`.
#[pyfunction]
pub(crate) fn json_value_fault(
    value: &Bound<'_, PyAny>,
    path: &str,
) -> Option<(String, &'static str, String)> {
    fault(value).map(|found| (found.path(path), found.code, found.message))
}

fn decimal_fault(value: &Bound<'_, PyAny>) -> Walked {
    let finite = value
        .call_method0("is_finite")
        .and_then(|res| res.is_truthy())
        .unwrap_or(false);
    if finite {
        Ok(())
    } else {
        Err(Fault::new("type", "must be a finite number"))
    }
}

fn is_renderer_scalar(value: &Bound<'_, PyAny>) -> PyResult<Option<Walked>> {
    let py = value.py();
    if value.is_instance_of::<PyBytes>()
        || value.is_instance(pytypes::memoryview_class(py)?)?
        || value.is_instance(pytypes::uuid_class(py)?)?
        || value.is_instance(pytypes::datetime_class(py)?)?
        || value.is_instance(pytypes::date_class(py)?)?
        || value.is_instance(pytypes::time_class(py)?)?
        || value.is_instance(pytypes::timedelta_class(py)?)?
        || pytypes::is_ip_object(value)?
        || value.is_instance(pytypes::pure_path_class(py)?)?
        || value.is_instance(pytypes::secret_class(py)?)?
        || value.is_instance(pytypes::schema_class(py)?)?
    {
        return Ok(Some(Ok(())));
    }
    if value.is_instance(pytypes::decimal_class(py)?)? {
        return Ok(Some(decimal_fault(value)));
    }
    Ok(None)
}

fn sequence_object_fault(value: &Bound<'_, PyAny>, depth: usize) -> Walked {
    enter(depth)?;
    let Ok(iter) = value.try_iter() else {
        return Err(Fault::new("type", "must be iterable"));
    };
    for (index, item) in iter.enumerate() {
        let Ok(item) = item else {
            return Err(Fault::new("type", "failed to iterate sequence"));
        };
        walk_object(&item, depth + 1).map_err(|mut fault| {
            fault.segments.push(format!("[{index}]"));
            fault
        })?;
    }
    Ok(())
}

fn dict_object_fault(dict: &Bound<'_, PyDict>, depth: usize) -> Walked {
    enter(depth)?;
    for (key, item) in dict.iter() {
        let Ok(name) = key.cast::<PyString>() else {
            return Err(Fault::new("type", "object keys must be strings"));
        };
        text_fault(name, "key_nul")?;
        walk_object(&item, depth + 1).map_err(|mut fault| {
            let shown = name.to_string_lossy().chars().take(MAX_KEY_ECHO).collect();
            fault.segments.push(shown);
            fault
        })?;
    }
    Ok(())
}

fn walk_object(value: &Bound<'_, PyAny>, depth: usize) -> Walked {
    if value.is_none() {
        return Ok(());
    }
    if let Ok(text) = value.cast::<PyString>() {
        return text_fault(text, "nul");
    }
    if value.is_instance_of::<PyInt>() || value.is_instance_of::<PyFloat>() {
        return number_fault(value);
    }
    if let Ok(dict) = value.cast::<PyDict>() {
        return dict_object_fault(dict, depth);
    }
    if value.is_instance_of::<PyList>()
        || value.is_instance_of::<PyTuple>()
        || value.is_instance_of::<PySet>()
        || value.is_instance_of::<PyFrozenSet>()
    {
        return sequence_object_fault(value, depth);
    }
    if let Ok(Some(member)) = pytypes::enum_value(value) {
        return walk_object(&member, depth);
    }
    if let Ok(Some(outcome)) = is_renderer_scalar(value) {
        return outcome;
    }
    let kind = value
        .get_type()
        .name()
        .map_or_else(|_| "this value".to_owned(), |name| name.to_string());
    Err(Fault::new(
        "type",
        format!("{kind} is not JSON serializable"),
    ))
}

/// `(path, code, message)` of the first reason `value` is not serializable as a
/// `JsonObject` by `JSONRenderer`.
#[pyfunction]
pub(crate) fn json_object_fault(
    value: &Bound<'_, PyAny>,
    path: &str,
) -> Option<(String, &'static str, String)> {
    walk_object(value, 0)
        .err()
        .map(|found| (found.path(path), found.code, found.message))
}

fn same_object(
    first: &Bound<'_, PyDict>,
    second: &Bound<'_, PyDict>,
    depth: usize,
) -> PyResult<bool> {
    if first.len() != second.len() {
        return Ok(false);
    }
    for (key, item) in first.iter() {
        let Some(other) = second.get_item(&key)? else {
            return Ok(false);
        };
        if !same(&item, &other, depth + 1)? {
            return Ok(false);
        }
    }
    Ok(true)
}

fn same_array(
    first: &Bound<'_, PyList>,
    second: &Bound<'_, PyList>,
    depth: usize,
) -> PyResult<bool> {
    if first.len() != second.len() {
        return Ok(false);
    }
    for (item, other) in first.iter().zip(second.iter()) {
        if !same(&item, &other, depth + 1)? {
            return Ok(false);
        }
    }
    Ok(true)
}

/// How JSON writes a number or boolean. A subclass such as an `IntEnum` is
/// written as its base type.
#[derive(PartialEq, Eq)]
enum Scalar {
    Boolean,
    Integer,
    Float,
}

fn scalar(value: &Bound<'_, PyAny>) -> Option<Scalar> {
    // `bool` is a subclass of `int`.
    if value.is_instance_of::<PyBool>() {
        Some(Scalar::Boolean)
    } else if value.is_instance_of::<PyInt>() {
        Some(Scalar::Integer)
    } else if value.is_instance_of::<PyFloat>() {
        Some(Scalar::Float)
    } else {
        None
    }
}

fn same(first: &Bound<'_, PyAny>, second: &Bound<'_, PyAny>, depth: usize) -> PyResult<bool> {
    if first.is(second) {
        return Ok(true);
    }
    // Deeper than a column can store: report a change and let the write refuse.
    if depth > MAX_COLUMN_DEPTH {
        return Ok(false);
    }
    if let (Ok(first), Ok(second)) = (first.cast::<PyDict>(), second.cast::<PyDict>()) {
        return same_object(first, second, depth);
    }
    if let (Ok(first), Ok(second)) = (first.cast::<PyList>(), second.cast::<PyList>()) {
        return same_array(first, second, depth);
    }
    Ok(scalar(first) == scalar(second) && first.eq(second)?)
}

/// Whether two values Python calls equal are also the same JSON: `1`, `1.0`
/// and `True` compare equal but are stored differently.
#[pyfunction]
pub(crate) fn same_json(first: &Bound<'_, PyAny>, second: &Bound<'_, PyAny>) -> PyResult<bool> {
    same(first, second, 0)
}
