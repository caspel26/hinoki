//! Text-source coercion: turns the text leaves of a form, query or XML tree
//! into the scalar types a schema declares, so the strict validator can then
//! accept them. Only the sources that carry nothing but text use it.
//!
//! The rules are the ones that convert path and query parameters
//! (`kiso::inputs`). A value that does not convert is left as it is:
//! the validator then reports it with its ordinary type error.
//!
//! A schema declared with `coerce=LAX` reads its input with the wider rules of
//! `lax` below instead, whatever the source: the same walk runs over decoded
//! JSON (`coerce_lax_object`), converting only inside the lax schemas.

use kiso::inputs::{convert, Converted, InputValue};
use kiso::plan::InputKind;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString};

use super::{is_composite, Definition, Kind, Node, PyRules, MAX_DEPTH};

type Defs = [Definition<PyRules>];

/// What one walk over a tree needs: the definitions, how fields are named,
/// whether the schema being walked is lax, and whether the source is text.
#[derive(Clone, Copy)]
struct Walk<'a> {
    defs: &'a Defs,
    use_aliases: bool,
    lax: bool,
    text: bool,
}

/// A text source (form, query, XML) read into the declared scalars.
pub(super) fn coerce_object<'py>(
    py: Python<'py>,
    defs: &Defs,
    index: usize,
    data: &Bound<'py, PyAny>,
    use_aliases: bool,
    depth: usize,
) -> PyResult<Bound<'py, PyAny>> {
    let walk = Walk {
        defs,
        use_aliases,
        lax: false,
        text: true,
    };
    walk_object(py, walk, index, data, depth)
}

/// Decoded JSON (or Python) data read with the lax rules inside the lax schemas.
pub(super) fn coerce_lax_object<'py>(
    py: Python<'py>,
    defs: &Defs,
    index: usize,
    data: &Bound<'py, PyAny>,
    use_aliases: bool,
) -> PyResult<Bound<'py, PyAny>> {
    let walk = Walk {
        defs,
        use_aliases,
        lax: false,
        text: false,
    };
    walk_object(py, walk, index, data, 0)
}

fn walk_object<'py>(
    py: Python<'py>,
    walk: Walk<'_>,
    index: usize,
    data: &Bound<'py, PyAny>,
    depth: usize,
) -> PyResult<Bound<'py, PyAny>> {
    let Ok(dict) = data.cast::<PyDict>() else {
        return Ok(data.clone());
    };
    let defs = walk.defs;
    let use_aliases = walk.use_aliases;
    let walk = Walk {
        lax: defs[index].lax,
        ..walk
    };
    if depth > MAX_DEPTH {
        return Ok(data.clone());
    }
    let out = PyDict::new(py);
    for (key, value) in dict.iter() {
        let field = key.extract::<String>().ok().and_then(|name| {
            defs[index].fields.iter().find(|f| {
                name.as_str()
                    == if use_aliases {
                        f.wire_name.as_str()
                    } else {
                        f.name.as_str()
                    }
            })
        });
        let value = match field {
            Some(field) => coerce_node(py, walk, &field.node, &value, depth)?,
            None => value,
        };
        out.set_item(key, value)?;
    }
    Ok(out.into_any())
}

fn coerce_node<'py>(
    py: Python<'py>,
    walk: Walk<'_>,
    node: &Node<PyRules>,
    value: &Bound<'py, PyAny>,
    depth: usize,
) -> PyResult<Bound<'py, PyAny>> {
    match &node.kind {
        Kind::List(item) => coerce_list(py, walk, item, value, depth),
        Kind::Map { value: item, .. } => coerce_map(py, walk, item, value, depth),
        Kind::Tuple(positions) => coerce_tuple(py, walk, positions, value, depth),
        Kind::Any | Kind::Json => Ok(single(walk, value)),
        Kind::AnyOf(variants) => Ok(coerce_union(py, walk, variants, value)),
        Kind::Schema(index) => walk_object(py, walk, *index, value, depth + 1),
        Kind::TaggedUnion {
            discriminator_wire_name,
            variants,
            ..
        } => {
            let tag = value
                .cast::<PyDict>()
                .ok()
                .and_then(|dict| dict.get_item(discriminator_wire_name).ok().flatten())
                .and_then(|tag| tag.extract::<String>().ok());
            match variants.iter().find(|(name, _)| Some(name) == tag.as_ref()) {
                Some((_, index)) => walk_object(py, walk, *index, value, depth + 1),
                None => Ok(value.clone()),
            }
        }
        scalar => coerce_scalar(py, walk, scalar, &single(walk, value)),
    }
}

fn coerce_list<'py>(
    py: Python<'py>,
    walk: Walk<'_>,
    item: &Node<PyRules>,
    value: &Bound<'py, PyAny>,
    depth: usize,
) -> PyResult<Bound<'py, PyAny>> {
    if value.is_none() {
        return Ok(value.clone());
    }
    let items = PyList::empty(py);
    if let Ok(list) = value.cast::<PyList>() {
        for entry in list.iter() {
            items.append(coerce_node(py, walk, item, &entry, depth + 1)?)?;
        }
    } else if walk.text {
        items.append(coerce_node(py, walk, item, value, depth + 1)?)?;
    } else {
        return Ok(value.clone());
    }
    Ok(items.into_any())
}

fn coerce_map<'py>(
    py: Python<'py>,
    walk: Walk<'_>,
    item: &Node<PyRules>,
    value: &Bound<'py, PyAny>,
    depth: usize,
) -> PyResult<Bound<'py, PyAny>> {
    let Ok(dict) = value.cast::<PyDict>() else {
        return Ok(value.clone());
    };
    let out = PyDict::new(py);
    for (key, entry) in dict.iter() {
        out.set_item(key, coerce_node(py, walk, item, &entry, depth + 1)?)?;
    }
    Ok(out.into_any())
}

/// A fixed tuple: each text of a list of the right length is read as its
/// position's type; any other value goes on as it is, for the check to refuse.
fn coerce_tuple<'py>(
    py: Python<'py>,
    walk: Walk<'_>,
    positions: &[Node<PyRules>],
    value: &Bound<'py, PyAny>,
    depth: usize,
) -> PyResult<Bound<'py, PyAny>> {
    let entries: Vec<Bound<'py, PyAny>> = match value.cast::<PyList>() {
        Ok(list) => list.iter().collect(),
        Err(_) if walk.text && !value.is_none() => vec![value.clone()],
        Err(_) => return Ok(value.clone()),
    };
    if entries.len() != positions.len() {
        return Ok(value.clone());
    }
    let items = PyList::empty(py);
    for (position, entry) in positions.iter().zip(&entries) {
        items.append(coerce_node(py, walk, position, entry, depth + 1)?)?;
    }
    Ok(items.into_any())
}

/// A one-item list stands for its item: a form field is always a list of
/// text. Decoded JSON keeps its lists.
fn single<'py>(walk: Walk<'_>, value: &Bound<'py, PyAny>) -> Bound<'py, PyAny> {
    match value.cast::<PyList>() {
        Ok(list) if walk.text && list.len() == 1 => {
            list.get_item(0).unwrap_or_else(|_| value.clone())
        }
        _ => value.clone(),
    }
}

/// A plain union reads its text as the first number or flag variant that
/// parses it, unless a string variant comes first; otherwise the text stays.
/// A union with a container or object variant keeps the text lists as sent.
fn coerce_union<'py>(
    py: Python<'py>,
    walk: Walk<'_>,
    variants: &[Node<PyRules>],
    value: &Bound<'py, PyAny>,
) -> Bound<'py, PyAny> {
    if variants.iter().any(|variant| is_composite(&variant.kind)) {
        return value.clone();
    }
    let text = single(walk, value);
    for variant in variants {
        if matches!(variant.kind, Kind::Str) {
            break;
        }
        match coerce_scalar(py, walk, &variant.kind, &text) {
            Ok(converted) if !converted.is(&text) => return converted,
            _ => {}
        }
    }
    text
}

fn coerce_scalar<'py>(
    py: Python<'py>,
    walk: Walk<'_>,
    kind: &Kind<PyRules>,
    value: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    if walk.lax {
        return lax::scalar(py, kind, value);
    }
    if !walk.text {
        return Ok(value.clone());
    }
    let input = match kind {
        Kind::Int => InputKind::Int,
        Kind::Float => InputKind::Float,
        Kind::Bool => InputKind::Bool,
        _ => return Ok(value.clone()),
    };
    let Ok(text) = value.cast::<PyString>() else {
        return Ok(value.clone());
    };
    let raw = text.to_cow()?.into_owned();
    match convert(input, raw) {
        Converted::Value(InputValue::Int(number)) => Ok(PyInt::new(py, number).into_any()),
        Converted::Value(InputValue::Float(number)) => Ok(PyFloat::new(py, number).into_any()),
        Converted::Value(InputValue::Bool(flag)) => Ok(PyBool::new(py, flag).to_owned().into_any()),
        // Python's own integer limits decide an integer too long for `i64`.
        Converted::Defer => Ok(py
            .get_type::<PyInt>()
            .call1((text,))
            .unwrap_or_else(|_| value.clone())),
        _ => Ok(value.clone()),
    }
}

/// The lax rules of `coerce=LAX`: pydantic's lax table, as a fixed list. A
/// value that does not convert is left as it is, so the strict validator then
/// reports it with its ordinary `type` problem (`expected` and `got` say why).
mod lax {
    use pyo3::prelude::*;
    use pyo3::types::{PyBool, PyFloat, PyInt, PyString};
    use uuid::Uuid;

    use super::{Kind, PyRules};

    pub(super) fn scalar<'py>(
        py: Python<'py>,
        kind: &Kind<PyRules>,
        value: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let read = match kind {
            Kind::Int => int(py, value)?,
            Kind::Float => float(py, value),
            Kind::Bool => boolean(py, value),
            Kind::Uuid => uuid(py, value),
            Kind::Datetime => datetime(py, value),
            _ => None,
        };
        Ok(read.unwrap_or_else(|| value.clone()))
    }

    fn text<'py>(value: &Bound<'py, PyAny>) -> Option<String> {
        let text = value.cast::<PyString>().ok()?;
        Some(text.to_cow().ok()?.trim().to_owned())
    }

    /// `"5"`, `" 5 "`, `"+5"` and a float with no fraction (`5.0`).
    fn int<'py>(py: Python<'py>, value: &Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyAny>>> {
        if let Some(text) = text(value) {
            let digits = text.strip_prefix(['+', '-']).unwrap_or(&text);
            if digits.is_empty() || !digits.bytes().all(|byte| byte.is_ascii_digit()) {
                return Ok(None);
            }
            // Python's own integer limits decide an integer too long for `i64`.
            return Ok(py.get_type::<PyInt>().call1((text,)).ok());
        }
        if let Ok(number) = value.cast::<PyFloat>() {
            let number = number.value();
            if number.is_finite() && number.fract() == 0.0 {
                return Ok(py.get_type::<PyInt>().call1((number,)).ok());
            }
        }
        Ok(None)
    }

    fn float<'py>(py: Python<'py>, value: &Bound<'py, PyAny>) -> Option<Bound<'py, PyAny>> {
        let number = text(value)?.parse::<f64>().ok()?;
        Some(PyFloat::new(py, number).into_any())
    }

    /// `true`/`false`, `yes`/`no`, `on`/`off`, `t`/`f`, `y`/`n` and `1`/`0` as
    /// text (any case), and the integers `1` and `0`.
    fn boolean<'py>(py: Python<'py>, value: &Bound<'py, PyAny>) -> Option<Bound<'py, PyAny>> {
        let flag = if let Some(text) = text(value) {
            match text.to_ascii_lowercase().as_str() {
                "1" | "true" | "yes" | "on" | "t" | "y" => true,
                "0" | "false" | "no" | "off" | "f" | "n" => false,
                _ => return None,
            }
        } else if value.is_exact_instance_of::<PyInt>() {
            match value.extract::<i64>().ok()? {
                1 => true,
                0 => false,
                _ => return None,
            }
        } else {
            return None;
        };
        Some(PyBool::new(py, flag).to_owned().into_any())
    }

    /// Any form `Uuid::parse_str` reads (hyphenated, plain, braced, `urn:`),
    /// rewritten as the canonical hyphenated text the validator accepts.
    fn uuid<'py>(py: Python<'py>, value: &Bound<'py, PyAny>) -> Option<Bound<'py, PyAny>> {
        let parsed = Uuid::parse_str(&text(value)?).ok()?;
        Some(PyString::new(py, &parsed.to_string()).into_any())
    }

    /// A date alone (`2026-03-01`) is midnight UTC.
    fn datetime<'py>(py: Python<'py>, value: &Bound<'py, PyAny>) -> Option<Bound<'py, PyAny>> {
        let text = text(value)?;
        let bytes = text.as_bytes();
        let date = bytes.len() == 10
            && bytes.iter().enumerate().all(|(at, byte)| {
                if matches!(at, 4 | 7) {
                    *byte == b'-'
                } else {
                    byte.is_ascii_digit()
                }
            });
        date.then(|| PyString::new(py, &format!("{text}T00:00:00Z")).into_any())
    }
}
