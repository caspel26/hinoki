//! Python entry point for SQL compilation. Values stay Python objects: the
//! compiler works on indices into a value store and the placeholders' values
//! are mapped back afterwards, so nothing is converted or interpolated here.

use hinoki_orm::query::{
    compile_aggregate_with, compile_delete_with, compile_insert_with, compile_select_bound,
    compile_select_linked, compile_update_with, compile_upsert_with, like_pattern, AggFunc,
    AggregateSelect, AggregateSpec, Delete, Dialect, Filter, Group, Insert, Join, Keyset, Offset,
    Op, QueryError, RowLock, Select, SubFilter, Trunc, TruncUnit, Update, Upsert, MAX_FILTER_DEPTH,
};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyInt, PyString};

/// `(table, alias, local, remote, left, columns, soft-delete column)`.
pub(crate) type RawJoin = (
    String,
    String,
    String,
    String,
    bool,
    Vec<String>,
    Option<String>,
);
pub(crate) type RawFilter = (String, String, Vec<Py<PyAny>>);
type RawKeyset = (Vec<(String, bool)>, Vec<Py<PyAny>>);
/// `(column, source column, subtract, amount)`.
type RawOffset = (String, String, bool, Py<PyAny>);
/// The operator of a negated group; its values are the grouped filters.
const NOT_GROUP: &str = "not";
const AND_GROUP: &str = "and";
const OR_GROUP: &str = "or";

/// `(table, column, joins, filters, subfilters)`: the select behind a subquery.
#[derive(FromPyObject)]
pub(crate) struct RawSelect(String, String, Vec<RawJoin>, Vec<RawFilter>, Vec<RawSub>);

/// `(outer column, negated, select)`.
#[derive(FromPyObject)]
pub(crate) struct RawSub(String, bool, RawSelect);

pub(crate) fn join_of((table, alias, local, remote, left, columns, live): RawJoin) -> Join {
    Join {
        table,
        alias,
        local,
        remote,
        left,
        columns,
        live,
    }
}

fn error(err: QueryError) -> PyErr {
    PyValueError::new_err(err.to_string())
}

/// Collects Python values and hands out stable indices for the compiler.
#[derive(Default)]
pub(crate) struct Store {
    items: Vec<Py<PyAny>>,
}

impl Store {
    fn add(&mut self, value: Py<PyAny>) -> usize {
        self.items.push(value);
        self.items.len() - 1
    }

    pub(crate) fn filters(
        &mut self,
        py: Python<'_>,
        dialect: Dialect,
        raw: Vec<RawFilter>,
    ) -> PyResult<Vec<Filter<usize>>> {
        self.filters_at(py, dialect, raw, 0)
    }

    fn filters_at(
        &mut self,
        py: Python<'_>,
        dialect: Dialect,
        raw: Vec<RawFilter>,
        depth: usize,
    ) -> PyResult<Vec<Filter<usize>>> {
        raw.into_iter()
            .map(|filter| self.filter_item(py, dialect, filter, depth))
            .collect()
    }

    fn filter_item(
        &mut self,
        py: Python<'_>,
        dialect: Dialect,
        filter: RawFilter,
        depth: usize,
    ) -> PyResult<Filter<usize>> {
        match filter.1.as_str() {
            NOT_GROUP => self.filter_group(py, dialect, Op::NotAll, filter, depth),
            AND_GROUP => self.filter_group(py, dialect, Op::All, filter, depth),
            OR_GROUP => self.filter_group(py, dialect, Op::Any, filter, depth),
            _ => self.filter(py, dialect, filter),
        }
    }

    fn filter_group(
        &mut self,
        py: Python<'_>,
        dialect: Dialect,
        op: Op,
        (column, _, raw): RawFilter,
        depth: usize,
    ) -> PyResult<Filter<usize>> {
        if !column.is_empty() {
            return Err(PyValueError::new_err("a filter group takes no column"));
        }
        if depth >= MAX_FILTER_DEPTH {
            return Err(PyValueError::new_err(
                "filter group nesting exceeds maximum depth",
            ));
        }
        let mut group = Vec::with_capacity(raw.len());
        for item in raw {
            let inner: RawFilter = item.extract(py)?;
            group.push(self.filter_item(py, dialect, inner, depth + 1)?);
        }
        Ok(Filter {
            column: String::new(),
            op,
            values: Vec::new(),
            group,
        })
    }

    fn filter(
        &mut self,
        py: Python<'_>,
        dialect: Dialect,
        (column, op, values): RawFilter,
    ) -> PyResult<Filter<usize>> {
        let op = Op::parse(&op)
            .ok_or_else(|| PyValueError::new_err(format!("unknown operator {op:?}")))?;
        let (op, values) = prebuild_pattern(py, dialect, op, values);
        let values = values.into_iter().map(|v| self.add(v)).collect();
        Ok(Filter {
            column,
            op,
            values,
            group: Vec::new(),
        })
    }

    pub(crate) fn subfilters(
        &mut self,
        py: Python<'_>,
        dialect: Dialect,
        raw: Vec<RawSub>,
    ) -> PyResult<Vec<SubFilter<usize>>> {
        raw.into_iter()
            .map(|RawSub(column, negated, inner)| {
                let RawSelect(table, selected, joins, filters, nested) = inner;
                let select = Select {
                    table,
                    columns: vec![selected],
                    joins: joins.into_iter().map(join_of).collect(),
                    filters: self.filters(py, dialect, filters)?,
                    subfilters: self.subfilters(py, dialect, nested)?,
                    keyset: None,
                    order: Vec::new(),
                    limit: None,
                    offset: None,
                    count: false,
                    lock: None,
                };
                Ok(SubFilter {
                    column,
                    negated,
                    select: Box::new(select),
                })
            })
            .collect()
    }

    pub(crate) fn item(&self, index: usize) -> &Py<PyAny> {
        &self.items[index]
    }

    fn assignments(&mut self, raw: Vec<(String, Py<PyAny>)>) -> Vec<(String, usize)> {
        raw.into_iter().map(|(c, v)| (c, self.add(v))).collect()
    }

    fn offsets(&mut self, raw: Vec<RawOffset>) -> Vec<Offset<usize>> {
        raw.into_iter()
            .map(|(column, source, subtract, value)| Offset {
                column,
                source,
                subtract,
                value: self.add(value),
            })
            .collect()
    }

    fn resolve(
        &self,
        py: Python<'_>,
        sql: String,
        indices: Vec<usize>,
    ) -> (String, Vec<Py<PyAny>>) {
        let params = indices
            .iter()
            .map(|&i| self.items[i].clone_ref(py))
            .collect();
        (sql, params)
    }
}

/// A `contains` filter on a text value becomes a pattern filter whose value is
/// the escaped, wrapped pattern, so the database does not escape it for every
/// row. Other values and MySQL keep the escaping SQL.
fn prebuild_pattern(
    py: Python<'_>,
    dialect: Dialect,
    op: Op,
    values: Vec<Py<PyAny>>,
) -> (Op, Vec<Py<PyAny>>) {
    let pattern_op = match op {
        Op::Contains => Op::ContainsPattern,
        Op::ContainsAny => Op::ContainsAnyPattern,
        _ => return (op, values),
    };
    if dialect == Dialect::Mysql {
        return (op, values);
    }
    let [value] = values.as_slice() else {
        return (op, values);
    };
    match value.bind(py).extract::<String>() {
        Ok(text) => {
            let pattern = PyString::new(py, &like_pattern(&text)).into_any().unbind();
            (pattern_op, vec![pattern])
        }
        Err(_) => (op, values),
    }
}

fn parse_lock(mode: Option<&str>) -> PyResult<Option<RowLock>> {
    match mode {
        None => Ok(None),
        Some("wait") => Ok(Some(RowLock::Wait)),
        Some("nowait") => Ok(Some(RowLock::NoWait)),
        Some("skip_locked") => Ok(Some(RowLock::SkipLocked)),
        Some("current") => Ok(Some(RowLock::Current)),
        Some("share") => Ok(Some(RowLock::Share)),
        Some("exclusive") => Ok(Some(RowLock::Exclusive)),
        Some(other) => Err(PyValueError::new_err(format!(
            "unknown lock mode {other:?}"
        ))),
    }
}

pub(crate) fn parse_dialect(name: &str) -> PyResult<Dialect> {
    match name {
        "postgres" => Ok(Dialect::Postgres),
        "sqlite" => Ok(Dialect::Sqlite),
        "mysql" | "mariadb" => Ok(Dialect::Mysql),
        other => Err(PyValueError::new_err(format!(
            "unknown SQL dialect {other:?}"
        ))),
    }
}

/// Compile one statement. `kind` is `select`, `count`, `insert`, `update` or
/// `delete`; unused arguments are ignored. Returns `(sql, params)` with
/// placeholders for the requested dialect in the order of `params`.
#[pyfunction]
#[pyo3(signature = (kind, table, *, columns=None, filters=None, assignments=None, returning=None, order=None, limit=None, offset=None, joins=None, keyset=None, subfilters=None, dialect="postgres", linked=false, lock=None, offsets=None))]
#[allow(clippy::too_many_arguments)]
pub fn compile_query(
    py: Python<'_>,
    kind: &str,
    table: String,
    columns: Option<Vec<String>>,
    filters: Option<Vec<RawFilter>>,
    assignments: Option<Vec<(String, Py<PyAny>)>>,
    returning: Option<Vec<String>>,
    order: Option<Vec<(String, bool)>>,
    limit: Option<u64>,
    offset: Option<u64>,
    joins: Option<Vec<RawJoin>>,
    keyset: Option<RawKeyset>,
    subfilters: Option<Vec<RawSub>>,
    dialect: &str,
    linked: bool,
    lock: Option<&str>,
    offsets: Option<Vec<RawOffset>>,
) -> PyResult<(String, Vec<Py<PyAny>>)> {
    let dialect = parse_dialect(dialect)?;
    let mut store = Store::default();
    let filters = store.filters(py, dialect, filters.unwrap_or_default())?;
    let subfilters = match subfilters {
        Some(raw) => store.subfilters(py, dialect, raw)?,
        None => Vec::new(),
    };
    let keyset = keyset.map(|(columns, values)| Keyset {
        columns,
        values: values.into_iter().map(|value| store.add(value)).collect(),
    });
    let assignments = store.assignments(assignments.unwrap_or_default());
    let offsets = store.offsets(offsets.unwrap_or_default());
    let lock = parse_lock(lock)?;
    let returning = returning.unwrap_or_default();
    let compiled = match kind {
        "select" | "count" => {
            let select = Select {
                table,
                columns: columns.unwrap_or_default(),
                joins: joins.unwrap_or_default().into_iter().map(join_of).collect(),
                filters,
                subfilters,
                keyset,
                order: order.unwrap_or_default(),
                limit,
                offset,
                count: kind == "count",
                lock,
            };
            let mut count = |n| store.add(PyInt::new(py, n).into_any().unbind());
            if linked {
                compile_select_linked(&select, dialect, &mut count)
            } else {
                compile_select_bound(&select, dialect, &mut count)
            }
        }
        "insert" => compile_insert_with(
            &Insert {
                table,
                assignments,
                returning,
            },
            dialect,
        ),
        "update" => compile_update_with(
            &Update {
                table,
                assignments,
                filters,
                subfilters,
                returning,
                offsets,
            },
            dialect,
        ),
        "delete" => compile_delete_with(
            &Delete {
                table,
                filters,
                subfilters,
                returning: Vec::new(),
            },
            dialect,
        ),
        other => {
            return Err(PyValueError::new_err(format!(
                "unknown statement kind {other:?}"
            )))
        }
    };
    let (sql, indices) = compiled.map_err(error)?;
    Ok(store.resolve(py, sql, indices))
}

#[pyfunction]
#[pyo3(signature = (table, columns, rows, conflict_columns, update_columns, *, returning=None, dialect="postgres"))]
#[allow(clippy::too_many_arguments)]
pub fn compile_upsert(
    py: Python<'_>,
    table: String,
    columns: Vec<String>,
    rows: Vec<Vec<Py<PyAny>>>,
    conflict_columns: Vec<String>,
    update_columns: Vec<String>,
    returning: Option<Vec<String>>,
    dialect: &str,
) -> PyResult<(String, Vec<Py<PyAny>>)> {
    let dialect = parse_dialect(dialect)?;
    let mut store = Store::default();
    let row_indices: Vec<Vec<usize>> = rows
        .into_iter()
        .map(|row| row.into_iter().map(|v| store.add(v)).collect())
        .collect();
    let upsert = Upsert {
        table,
        columns,
        rows: row_indices,
        conflict_columns,
        update_columns,
        returning: returning.unwrap_or_default(),
    };
    let (sql, indices) = compile_upsert_with(&upsert, dialect).map_err(error)?;
    Ok(store.resolve(py, sql, indices))
}

type RawGroup = (String, String, Option<(String, Option<String>)>);

#[pyfunction]
#[pyo3(signature = (table, group_by, aggregates, *, filters=None, joins=None, subfilters=None, order=None, limit=None, offset=None, dialect="postgres"))]
#[allow(clippy::too_many_arguments)]
pub fn compile_aggregate(
    py: Python<'_>,
    table: String,
    group_by: Vec<RawGroup>,
    aggregates: Vec<(String, Option<String>, String)>,
    filters: Option<Vec<RawFilter>>,
    joins: Option<Vec<RawJoin>>,
    subfilters: Option<Vec<RawSub>>,
    order: Option<Vec<(String, bool)>>,
    limit: Option<u64>,
    offset: Option<u64>,
    dialect: &str,
) -> PyResult<(String, Vec<Py<PyAny>>)> {
    let dialect = parse_dialect(dialect)?;
    let mut store = Store::default();
    let filters = store.filters(py, dialect, filters.unwrap_or_default())?;
    let subfilters = match subfilters {
        Some(raw) => store.subfilters(py, dialect, raw)?,
        None => Vec::new(),
    };
    let mut specs = Vec::with_capacity(aggregates.len());
    for (func_name, column, alias) in aggregates {
        let func = AggFunc::parse(&func_name).ok_or_else(|| {
            PyValueError::new_err(format!("unknown aggregate function {func_name:?}"))
        })?;
        specs.push(AggregateSpec {
            func,
            column,
            alias,
        });
    }
    let mut groups = Vec::with_capacity(group_by.len());
    for (column, alias, trunc) in group_by {
        let trunc = match trunc {
            None => None,
            Some((unit_name, tz)) => {
                let unit = TruncUnit::parse(&unit_name).ok_or_else(|| {
                    PyValueError::new_err(format!("unknown trunc unit {unit_name:?}"))
                })?;
                Some(Trunc { unit, tz })
            }
        };
        groups.push(Group {
            column,
            alias,
            trunc,
        });
    }
    let agg = AggregateSelect {
        table,
        group_by: groups,
        aggregates: specs,
        joins: joins.unwrap_or_default().into_iter().map(join_of).collect(),
        filters,
        subfilters,
        order: order.unwrap_or_default(),
        limit,
        offset,
    };
    let mut count = |n| store.add(PyInt::new(py, n).into_any().unbind());
    let (sql, indices) = compile_aggregate_with(&agg, dialect, &mut count).map_err(error)?;
    Ok(store.resolve(py, sql, indices))
}
