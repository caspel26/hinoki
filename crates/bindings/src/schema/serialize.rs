use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyList, PyType};

use super::compile::{class_fields, class_fields_with_wire, instance_fields};
use super::model::{FieldDatetimeWires, FieldGuides, SchemaWireNames};
use super::narrow::{narrow, narrowed_parts, Guide};
use super::scalars::wire_text;
use crate::request::{shape_datetime, shape_time, DatetimeWireOverride, WireOptions};

const DUMP_DEPTH: usize = 1000;

/// How nested values are written; shared by every level of one dump.
#[derive(Clone, Copy)]
struct Mode {
    json_mode: bool,
    by_alias: bool,
    exclude_unset: bool,
    controlled: bool,
    /// Storage dumps (the cache) keep only declared fields, at every depth,
    /// ignore `dump()` overrides and refuse `Secret` values, so the result
    /// validates back into the same schema.
    storage: bool,
    datetime_wire: WireOptions,
}

struct SerializationOptions<'a> {
    /// Write the value as this class it derives from (its declared fields
    /// and guides) instead of as its own class.
    declared: Option<&'a Bound<'a, PyType>>,
    mode: Mode,
    exclude: &'a [String],
    include: Option<&'a [String]>,
}

/// A value as `Schema.dump()` (JSON-compatible) or `Schema.to_dict()` (Python
/// values) shows it: nested schemas become dicts, lists and tuples lists, dicts
/// are copied; in JSON mode exact `UUID`/`datetime` values become text and any
/// object with a `dump()` method is replaced by what it returns.
fn convert<'py>(
    value: &Bound<'py, PyAny>,
    mode: Mode,
    depth: usize,
) -> PyResult<Bound<'py, PyAny>> {
    let py = value.py();
    if depth > DUMP_DEPTH {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "value is nested too deeply",
        ));
    }
    if crate::pytypes::is_plain_scalar(value) {
        return Ok(value.clone());
    }
    if value.is_exact_instance_of::<PyList>() {
        if let Ok(list) = value.cast::<PyList>() {
            return convert_list(py, list.iter(), mode, depth);
        }
    } else if value.is_instance_of::<PyList>() {
        let items: Vec<Bound<'py, PyAny>> = value.try_iter()?.collect::<PyResult<_>>()?;
        return convert_list(py, items.into_iter(), mode, depth);
    }
    if let Some(grouped) = convert_grouped(value, mode, depth)? {
        return Ok(grouped);
    }
    if let Ok(dict) = value.cast::<PyDict>() {
        return convert_dict(py, dict, mode, depth);
    }
    if let Some((inner, declared)) = narrowed_parts(value) {
        return convert_narrowed(&inner, &declared, mode, depth);
    }
    if value
        .get_type()
        .is(crate::pytypes::projected_item_class(py)?)
    {
        let inner = value.call_method0(pyo3::intern!(py, "_ensure"))?;
        return convert(&inner, mode, depth);
    }
    if instance_fields(value, false, mode.by_alias, false)?.is_some() {
        return convert_schema(value, mode, depth);
    }
    if mode.json_mode {
        return convert_json_object(value, mode.storage, mode.datetime_wire);
    }
    Ok(value.clone())
}

/// A tuple, set or frozenset: JSON mode writes a list (a set sorted when its
/// members compare); Python mode keeps the container.
fn convert_grouped<'py>(
    value: &Bound<'py, PyAny>,
    mode: Mode,
    depth: usize,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let py = value.py();
    let is_set = value.is_instance_of::<pyo3::types::PySet>()
        || value.is_instance_of::<pyo3::types::PyFrozenSet>();
    if !is_set && !value.is_instance_of::<pyo3::types::PyTuple>() {
        return Ok(None);
    }
    if is_set && !mode.json_mode {
        return Ok(Some(value.clone()));
    }
    let members = if is_set {
        crate::pytypes::sorted_members(value)?
    } else {
        value.try_iter()?.collect::<PyResult<Vec<_>>>()?
    };
    let items = convert_list(py, members.into_iter(), mode, depth)?;
    if mode.json_mode {
        return Ok(Some(items));
    }
    Ok(Some(py.get_type::<pyo3::types::PyTuple>().call1((items,))?))
}

fn convert_list<'py>(
    py: Python<'py>,
    items: impl Iterator<Item = Bound<'py, PyAny>>,
    mode: Mode,
    depth: usize,
) -> PyResult<Bound<'py, PyAny>> {
    let out = PyList::empty(py);
    for item in items {
        out.append(convert(&item, mode, depth + 1)?)?;
    }
    Ok(out.into_any())
}

fn convert_dict<'py>(
    py: Python<'py>,
    items: &Bound<'py, PyDict>,
    mode: Mode,
    depth: usize,
) -> PyResult<Bound<'py, PyAny>> {
    let out = PyDict::new(py);
    for (key, item) in items.iter() {
        out.set_item(key, convert(&item, mode, depth + 1)?)?;
    }
    Ok(out.into_any())
}

fn convert_schema<'py>(
    value: &Bound<'py, PyAny>,
    mode: Mode,
    depth: usize,
) -> PyResult<Bound<'py, PyAny>> {
    if mode.json_mode
        && !mode.storage
        && instance_fields(value, true, mode.by_alias, false)?.is_none()
    {
        if mode.controlled {
            let class_name = value.get_type().name()?.to_string();
            return Err(pyo3::exceptions::PyTypeError::new_err(format!(
                "controlled serialization cannot inspect {class_name} because it overrides dump(); use its dump() or a projection Schema"
            )));
        }
        return value.call_method0("dump"); // the class decides what it exposes
    }
    Ok(dump_instance_at(
        value,
        SerializationOptions {
            declared: None,
            mode,
            exclude: &[],
            include: None,
        },
        depth + 1,
    )?
    .into_any())
}

/// A subclass instance found where its base class is declared: written with the
/// declared fields only. A declared class that decides its own `dump()` runs it
/// on the instance through `declared_dump`, restricted to the declared fields.
fn convert_narrowed<'py>(
    value: &Bound<'py, PyAny>,
    declared: &Bound<'py, PyType>,
    mode: Mode,
    depth: usize,
) -> PyResult<Bound<'py, PyAny>> {
    if mode.json_mode
        && !mode.storage
        && class_fields(declared, true, mode.by_alias, false)?.is_none()
    {
        // The declared class decides its own shape, not the subclass.
        return convert(
            &declared_dump(value, declared, None, &[], false, true)?,
            mode,
            depth,
        );
    }
    Ok(dump_instance_at(
        value,
        SerializationOptions {
            declared: Some(declared),
            mode,
            exclude: &[],
            include: None,
        },
        depth + 1,
    )?
    .into_any())
}

fn convert_json_object<'py>(
    value: &Bound<'py, PyAny>,
    storage: bool,
    wire: WireOptions,
) -> PyResult<Bound<'py, PyAny>> {
    let py = value.py();
    if storage && value.is_instance(crate::pytypes::secret_class(py)?)? {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "Secret values cannot be stored: they would be written masked",
        ));
    }
    if let Some(text) = crate::pytypes::exact_uuid_text(value)? {
        return Ok(pyo3::types::PyString::new(py, &text).into_any());
    }
    if value.get_type().is(crate::pytypes::datetime_class(py)?) {
        let iso = value.call_method0(pyo3::intern!(py, "isoformat"))?;
        if wire.is_default() {
            return Ok(iso);
        }
        let text = iso.cast::<pyo3::types::PyString>()?.to_str()?;
        let shaped = shape_datetime(text, wire);
        return Ok(pyo3::types::PyString::new(py, &shaped).into_any());
    }
    if wire.millis && value.is_instance(crate::pytypes::time_class(py)?)? {
        let iso = value.call_method0(pyo3::intern!(py, "isoformat"))?;
        let text = iso.cast::<pyo3::types::PyString>()?.to_str()?;
        let shaped = shape_time(text, wire);
        return Ok(pyo3::types::PyString::new(py, &shaped).into_any());
    }
    if let Some(text) = wire_text(value)? {
        return Ok(pyo3::types::PyString::new(py, &text).into_any());
    }
    if let Some(member) = crate::pytypes::enum_value(value)? {
        return Ok(member);
    }
    let dump_name = pyo3::intern!(py, "dump");
    if value.hasattr(dump_name)? {
        return value.call_method0(dump_name);
    }
    Ok(value.clone())
}

fn dump_instance_at<'py>(
    value: &Bound<'py, PyAny>,
    options: SerializationOptions<'_>,
    depth: usize,
) -> PyResult<Bound<'py, PyDict>> {
    let py = value.py();
    let (names, unset, computed, guides, schema_wire, field_wires) =
        dump_schema_fields(value, &options)?;
    let mut mode = options.mode;
    if mode.json_mode && !mode.storage {
        mode.datetime_wire = schema_wire.apply(mode.datetime_wire);
    }
    let supplied = supplied_fields(value, mode.exclude_unset)?;
    let out = PyDict::new(py);
    let first_computed = names.len() - computed;
    for (index, (name, wire_name)) in names.into_iter().enumerate() {
        // Computed values are never "unset": only include/exclude apply.
        let tracked = if index < first_computed {
            supplied.as_ref()
        } else {
            None
        };
        if skip_serialized_field(py, &name, &options, tracked)? {
            continue;
        }
        let Some(item) = read_field(value, &name, &unset, guides.get(index))? else {
            continue;
        };
        let field_mode = field_wires
            .get(index)
            .map_or(mode, |wire| field_wire_mode(mode, wire));
        out.set_item(&wire_name, convert(&item, field_mode, depth)?)?;
    }
    Ok(out)
}

/// The field's value narrowed by its guide, or `None` while it is unset.
fn read_field<'py>(
    value: &Bound<'py, PyAny>,
    name: &str,
    unset: &Py<PyAny>,
    guide: Option<&Option<Guide>>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let item = value.getattr(name)?;
    if item.is(unset) {
        return Ok(None);
    }
    if let Some(Some(guide)) = guide {
        return Ok(Some(narrow(&item, guide, false)?.unwrap_or(item)));
    }
    Ok(Some(item))
}

/// `mode` with the field's own datetime wire override applied to JSON output.
fn field_wire_mode(mut mode: Mode, wire: &DatetimeWireOverride) -> Mode {
    if mode.json_mode && !mode.storage {
        mode.datetime_wire = wire.apply(mode.datetime_wire);
    }
    mode
}

type DumpSchemaFields = (
    SchemaWireNames,
    Py<PyAny>,
    usize,
    FieldGuides,
    DatetimeWireOverride,
    FieldDatetimeWires,
);

fn dump_schema_fields(
    value: &Bound<'_, PyAny>,
    options: &SerializationOptions<'_>,
) -> PyResult<DumpSchemaFields> {
    let mode = options.mode;
    let class = options
        .declared
        .cloned()
        .unwrap_or_else(|| value.get_type());
    if let Some(fields) = class_fields_with_wire(
        &class,
        mode.controlled && !mode.storage,
        mode.by_alias,
        mode.json_mode && !mode.storage,
    )? {
        return Ok(fields);
    }
    if mode.controlled {
        let class_name = value.get_type().name()?.to_string();
        return Err(pyo3::exceptions::PyTypeError::new_err(format!(
            "controlled serialization cannot inspect {class_name} because it overrides dump(); use its dump() or a projection Schema"
        )));
    }
    Err(pyo3::exceptions::PyTypeError::new_err(
        "not a schema instance",
    ))
}

fn supplied_fields<'py>(
    value: &Bound<'py, PyAny>,
    exclude_unset: bool,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    if !exclude_unset {
        return Ok(None);
    }
    let marker = value.getattr("__hinoki_supplied_fields__").map_err(|_| {
        pyo3::exceptions::PyTypeError::new_err(format!(
            "{} has no reliable supplied-field tracking; exclude_unset requires the generated Schema constructor",
            value
                .get_type()
                .name()
                .map(|name| name.to_string())
                .unwrap_or_else(|_| "Schema".to_owned())
        ))
    })?;
    Ok(Some(marker))
}

fn skip_serialized_field<'py>(
    py: Python<'py>,
    name: &str,
    options: &SerializationOptions<'_>,
    supplied: Option<&Bound<'py, PyAny>>,
) -> PyResult<bool> {
    if options.exclude.iter().any(|field| field == name) {
        return Ok(true);
    }
    if options
        .include
        .is_some_and(|selected| !selected.iter().any(|field| field == name))
    {
        return Ok(true);
    }
    if let Some(fields) = supplied {
        if !fields.is(PyBool::new(py, true))
            && !fields.call_method1("__contains__", (name,))?.is_truthy()?
        {
            return Ok(true);
        }
    }
    Ok(false)
}

/// The fields of a schema instance as a dict (UNSET omitted): JSON-compatible
/// when `json_mode`, Python values otherwise. `exclude` names Python fields to
/// skip; `by_alias` selects their wire names in the resulting mapping.
#[pyfunction]
#[pyo3(signature = (value, json_mode, exclude=Vec::new(), by_alias=true))]
pub fn dump_instance<'py>(
    value: &Bound<'py, PyAny>,
    json_mode: bool,
    exclude: Vec<String>,
    by_alias: bool,
) -> PyResult<Bound<'py, PyDict>> {
    dump_instance_at(
        value,
        SerializationOptions {
            declared: None,
            mode: Mode {
                json_mode,
                by_alias,
                exclude_unset: false,
                controlled: false,
                storage: false,
                datetime_wire: WireOptions::default(),
            },
            exclude: &exclude,
            include: None,
        },
        0,
    )
}

/// JSON-compatible, explicitly selected Schema projection.
#[pyfunction]
#[pyo3(signature = (value, include=None, exclude=Vec::new(), exclude_unset=false, by_alias=true))]
pub fn serialize_instance<'py>(
    value: &Bound<'py, PyAny>,
    include: Option<Vec<String>>,
    exclude: Vec<String>,
    exclude_unset: bool,
    by_alias: bool,
) -> PyResult<Bound<'py, PyDict>> {
    dump_instance_at(
        value,
        SerializationOptions {
            declared: None,
            mode: Mode {
                json_mode: true,
                by_alias,
                exclude_unset,
                controlled: exclude_unset || !by_alias,
                storage: false,
                datetime_wire: WireOptions::default(),
            },
            exclude: &exclude,
            include: include.as_deref(),
        },
        0,
    )
}

/// JSON-compatible declared fields of a schema instance, for storage that is
/// validated back into the same schema (the cache): no computed values at any
/// depth, `dump()` overrides ignored, and `ValueError` for a `Secret`
/// value, which would otherwise be written as its mask.
#[pyfunction]
pub fn dump_for_storage<'py>(value: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyDict>> {
    dump_instance_at(
        value,
        SerializationOptions {
            declared: None,
            mode: Mode {
                json_mode: true,
                by_alias: true,
                exclude_unset: false,
                controlled: false,
                storage: true,
                datetime_wire: WireOptions::default(),
            },
            exclude: &[],
            include: None,
        },
        0,
    )
}

/// [`serialize_instance`] of a value narrowed to the schema class `declared`.
pub(crate) fn serialize_as<'py>(
    value: &Bound<'py, PyAny>,
    declared: &Bound<'py, PyType>,
    include: Option<&[String]>,
    exclude: &[String],
    exclude_unset: bool,
    by_alias: bool,
) -> PyResult<Bound<'py, PyDict>> {
    dump_instance_at(
        value,
        SerializationOptions {
            declared: Some(declared),
            mode: Mode {
                json_mode: true,
                by_alias,
                exclude_unset,
                controlled: exclude_unset || !by_alias,
                storage: false,
                datetime_wire: WireOptions::default(),
            },
            exclude,
            include,
        },
        0,
    )
}

/// A subclass instance written by the `dump()` its declared class overrides:
/// `declared.dump(value, include=<declared fields>)`, the unbound call, so that
/// `super().dump(**kw)` inside the override cannot reach a subclass field. One
/// site for every output (JSON, XML, WebSocket reply, view). `include` narrows
/// it further (declared fields only); a keyword is passed on only when it is not
/// its default, so an override that forwards `**kw` sees what a caller asked for.
/// An override that does not take `include` raises the `TypeError` Python gives.
fn declared_field_names<'py>(
    py: Python<'py>,
    declared: &Bound<'py, PyType>,
) -> PyResult<Bound<'py, PyList>> {
    let names = PyList::empty(py);
    for fields in [
        declared.call_method0(pyo3::intern!(py, "specs"))?,
        declared.call_method0(pyo3::intern!(py, "computed_fields"))?,
    ] {
        for name in fields.try_iter()? {
            names.append(name?)?;
        }
    }
    Ok(names)
}

/// The `dump` method `declared` defines, called on `value` with `include` when
/// `value` is a strict subclass (or `include` is given) so `super().dump(**kw)`
/// does not pull in subclass fields. An exact instance without `include` calls
/// `declared.dump(value)` directly unless another keyword was given.
pub(crate) fn declared_dump<'py>(
    value: &Bound<'py, PyAny>,
    declared: &Bound<'py, PyType>,
    include: Option<&[String]>,
    exclude: &[String],
    exclude_unset: bool,
    by_alias: bool,
) -> PyResult<Bound<'py, PyAny>> {
    let py = value.py();
    let kwargs = PyDict::new(py);
    if let Some(names) = include {
        kwargs.set_item("include", names)?;
    } else if !value.get_type().is(declared) {
        kwargs.set_item("include", declared_field_names(py, declared)?)?;
    }
    if !exclude.is_empty() {
        kwargs.set_item("exclude", exclude)?;
    }
    if exclude_unset {
        kwargs.set_item("exclude_unset", true)?;
    }
    if !by_alias {
        kwargs.set_item("by_alias", false)?;
    }
    let kw = (!kwargs.is_empty()).then_some(&kwargs);
    declared.call_method(pyo3::intern!(py, "dump"), (value,), kw)
}

/// `declared_dump` with no keyword of its own, for the Python call sites.
#[pyfunction(name = "declared_dump")]
pub fn declared_dump_py<'py>(
    value: &Bound<'py, PyAny>,
    declared: &Bound<'py, PyType>,
) -> PyResult<Bound<'py, PyAny>> {
    declared_dump(value, declared, None, &[], false, true)
}

/// A schema instance as the class it derives from declares it, for a value
/// narrowed to its declared response schema: that class's fields and computed
/// values only, nested values narrowed by its own field types. `None` when the
/// declared class decides its own `dump()`.
#[pyfunction]
pub fn dump_as<'py>(
    value: &Bound<'py, PyAny>,
    declared: &Bound<'py, PyType>,
) -> PyResult<Option<Bound<'py, PyDict>>> {
    if class_fields(declared, true, true, false)?.is_none() {
        return Ok(None);
    }
    dump_instance_at(
        value,
        SerializationOptions {
            declared: Some(declared),
            mode: Mode {
                json_mode: true,
                by_alias: true,
                exclude_unset: false,
                controlled: false,
                storage: false,
                datetime_wire: WireOptions::default(),
            },
            exclude: &[],
            include: None,
        },
        0,
    )
    .map(Some)
}
