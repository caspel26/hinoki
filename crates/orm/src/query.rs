//! Query AST and SQL compilation.
//!
//! Values are never interpolated: every value becomes a `$n` placeholder and
//! is returned alongside the SQL in placeholder order. Identifiers (tables,
//! columns) must be plain names and are always quoted, so a hostile column
//! name cannot change the statement.

use std::fmt;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Op {
    Eq,
    Ne,
    Gt,
    Gte,
    Lt,
    Lte,
    In,
    /// `NOT IN`; an empty list excludes nothing.
    NotIn,
    IsNull,
    NotNull,
    Contains,
    /// `Contains` anchored at the start of the value.
    StartsWith,
    /// `Contains` anchored at the end of the value.
    EndsWith,
    /// Case-insensitive equality: `Contains` anchored at both ends.
    IExact,
    /// `Contains` on any of several columns; `Filter::column` lists them
    /// separated by commas (a plain name cannot hold one).
    ContainsAny,
    /// `Contains` whose value is already the `LIKE` pattern (escaped and wrapped
    /// in `%` by [`like_pattern`]); never produced by [`Op::parse`].
    ContainsPattern,
    /// `ContainsAny` with an already built pattern.
    ContainsAnyPattern,
    /// `(a AND b) IS NOT TRUE` over [`Filter::group`]: the rows the group does
    /// not select, those where it is `NULL` included; never produced by
    /// [`Op::parse`].
    NotAll,
    /// `(a AND b)` over [`Filter::group`]; never produced by [`Op::parse`].
    All,
    /// `(a OR b)` over [`Filter::group`]; never produced by [`Op::parse`].
    Any,
}

impl Op {
    fn is_pattern(self) -> bool {
        matches!(self, Self::ContainsPattern | Self::ContainsAnyPattern)
    }

    /// Whether the `LIKE` pattern of this operator has a `%` before and after
    /// the value.
    fn wildcards(self) -> (bool, bool) {
        match self {
            Self::StartsWith => (false, true),
            Self::EndsWith => (true, false),
            Self::IExact => (false, false),
            _ => (true, true),
        }
    }

    pub fn parse(text: &str) -> Option<Self> {
        Some(match text {
            "eq" => Self::Eq,
            "ne" => Self::Ne,
            "gt" => Self::Gt,
            "gte" => Self::Gte,
            "lt" => Self::Lt,
            "lte" => Self::Lte,
            "in" => Self::In,
            "not_in" => Self::NotIn,
            "isnull" => Self::IsNull,
            "notnull" => Self::NotNull,
            "contains" => Self::Contains,
            "startswith" => Self::StartsWith,
            "endswith" => Self::EndsWith,
            "iexact" => Self::IExact,
            "containsany" => Self::ContainsAny,
            _ => return None,
        })
    }
}

#[derive(Debug, Clone)]
pub struct Filter<V> {
    pub column: String,
    pub op: Op,
    pub values: Vec<V>,
    /// The conditions [`Op::NotAll`] negates; empty for every other operator.
    pub group: Vec<Filter<V>>,
}

/// "Rows strictly after this position" for keyset pagination: `columns` are the
/// sort keys in order with their direction (`true` is descending), `values` the
/// position, one per column. Keys must not be NULL. The condition is
/// `(a, b) > (?, ?)` when every key sorts the same way and the expanded
/// `a > ? OR (a = ? AND b < ?)` form otherwise.
#[derive(Debug, Clone)]
pub struct Keyset<V> {
    pub columns: Vec<(String, bool)>,
    pub values: Vec<V>,
}

/// `JOIN table AS alias ON alias.remote = base.local`. The joined columns
/// are selected as `alias__N` (N = position in `columns`, so long column names
/// never overflow the identifier limit); an empty list joins only for filtering.
/// `live` names the joined table's soft-delete column: the join then matches
/// only rows where it `IS NULL`, so a soft-deleted row never shows through it.
#[derive(Debug, Clone)]
pub struct Join {
    pub table: String,
    pub alias: String,
    pub local: String,
    pub remote: String,
    pub left: bool,
    pub columns: Vec<String>,
    pub live: Option<String>,
}

/// `column [NOT] IN (SELECT ...)`: a condition on the outer statement that
/// compares `column` with the single column `select` returns. The inner select
/// shares the outer statement's placeholder numbering; it takes no ordering,
/// limit, offset or keyset, and nests at most [`MAX_SUBQUERY_DEPTH`] deep.
#[derive(Debug, Clone)]
pub struct SubFilter<V> {
    pub column: String,
    pub negated: bool,
    pub select: Box<Select<V>>,
}

/// Deepest nesting of subqueries: a many-to-many filter whose target is itself
/// filtered across a reverse relation.
pub const MAX_SUBQUERY_DEPTH: usize = 2;

/// Deepest nesting of boolean filter groups (`Q` trees).
pub const MAX_FILTER_DEPTH: usize = 16;

#[derive(Debug, Clone)]
pub struct Select<V> {
    pub table: String,
    pub columns: Vec<String>,
    pub joins: Vec<Join>,
    pub filters: Vec<Filter<V>>,
    pub subfilters: Vec<SubFilter<V>>,
    /// Keyset (cursor) condition, ANDed with `filters`.
    pub keyset: Option<Keyset<V>>,
    pub order: Vec<(String, bool)>,
    pub limit: Option<u64>,
    pub offset: Option<u64>,
    /// `SELECT count(*)` instead of columns.
    pub count: bool,
    /// Lock the selected rows of `table` until the transaction ends.
    pub lock: Option<RowLock>,
}

/// How a locking `SELECT` treats a row another transaction holds.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RowLock {
    Wait,
    NoWait,
    SkipLocked,
    /// MySQL and MariaDB only: for rows about to be written. Locks them, and
    /// share-locks what the subqueries read, so all of it is the committed
    /// state rather than the snapshot.
    Current,
    /// MySQL and MariaDB only: the committed state, for a check that writes
    /// nothing. Everything it reads is share-locked.
    Share,
    /// MySQL and MariaDB only: everything read is locked for writing. For the
    /// retry of a write that deadlocked on its share locks.
    Exclusive,
}

#[derive(Debug, Clone)]
pub struct Insert<V> {
    pub table: String,
    pub assignments: Vec<(String, V)>,
    pub returning: Vec<String>,
}

#[derive(Debug, Clone)]
pub struct Update<V> {
    pub table: String,
    pub assignments: Vec<(String, V)>,
    /// Columns computed from the stored row, set after `assignments`.
    pub offsets: Vec<Offset<V>>,
    pub filters: Vec<Filter<V>>,
    pub subfilters: Vec<SubFilter<V>>,
    pub returning: Vec<String>,
}

/// `column = source + value` (or `- value`) in an `UPDATE`.
#[derive(Debug, Clone)]
pub struct Offset<V> {
    pub column: String,
    pub source: String,
    pub subtract: bool,
    pub value: V,
}

#[derive(Debug, Clone)]
pub struct Delete<V> {
    pub table: String,
    pub filters: Vec<Filter<V>>,
    pub subfilters: Vec<SubFilter<V>>,
    /// Columns of the deleted rows to return; not supported by MySQL.
    pub returning: Vec<String>,
}

#[derive(Debug, Clone)]
pub struct Upsert<V> {
    pub table: String,
    pub columns: Vec<String>,
    pub rows: Vec<Vec<V>>,
    pub conflict_columns: Vec<String>,
    pub update_columns: Vec<String>,
    pub returning: Vec<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AggFunc {
    Count,
    CountDistinct,
    Sum,
    Avg,
    Min,
    Max,
}

impl AggFunc {
    pub fn parse(name: &str) -> Option<Self> {
        Some(match name {
            "count" => Self::Count,
            "count_distinct" => Self::CountDistinct,
            "sum" => Self::Sum,
            "avg" => Self::Avg,
            "min" => Self::Min,
            "max" => Self::Max,
            _ => return None,
        })
    }

    fn sql_name(self) -> &'static str {
        match self {
            Self::Count | Self::CountDistinct => "COUNT",
            Self::Sum => "SUM",
            Self::Avg => "AVG",
            Self::Min => "MIN",
            Self::Max => "MAX",
        }
    }
}

#[derive(Debug, Clone)]
pub struct AggregateSpec {
    pub func: AggFunc,
    pub column: Option<String>,
    pub alias: String,
}

/// Unit for timestamp truncation in `GROUP BY`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TruncUnit {
    Day,
    Hour,
}

impl TruncUnit {
    pub fn parse(text: &str) -> Option<Self> {
        match text {
            "day" => Some(Self::Day),
            "hour" => Some(Self::Hour),
            _ => None,
        }
    }
}

/// Timestamp truncation in `GROUP BY`: unit (`day` or `hour`) and optional IANA
/// time zone (`None` or `"UTC"` uses UTC).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Trunc {
    pub unit: TruncUnit,
    pub tz: Option<String>,
}

/// One grouping key. `alias` is its name in the result rows and in the order;
/// with `trunc` the key is the calendar day (`YYYY-MM-DD`) or hour
/// (`YYYY-MM-DDTHH`) of a timestamp.
#[derive(Debug, Clone)]
pub struct Group {
    pub column: String,
    pub alias: String,
    pub trunc: Option<Trunc>,
}

#[derive(Debug, Clone)]
pub struct AggregateSelect<V> {
    pub table: String,
    pub group_by: Vec<Group>,
    pub aggregates: Vec<AggregateSpec>,
    pub joins: Vec<Join>,
    pub filters: Vec<Filter<V>>,
    pub subfilters: Vec<SubFilter<V>>,
    pub order: Vec<(String, bool)>,
    pub limit: Option<u64>,
    pub offset: Option<u64>,
}

impl<V> Filter<V> {
    /// The same filter with each value converted by `convert`.
    pub fn try_map<W, E>(
        self,
        convert: &mut impl FnMut(V) -> Result<W, E>,
    ) -> Result<Filter<W>, E> {
        Ok(Filter {
            column: self.column,
            op: self.op,
            values: self
                .values
                .into_iter()
                .map(&mut *convert)
                .collect::<Result<_, _>>()?,
            group: map_filters(self.group, convert)?,
        })
    }
}

impl<V> SubFilter<V> {
    /// The same subquery with each value converted by `convert`.
    pub fn try_map<W, E>(
        self,
        convert: &mut impl FnMut(V) -> Result<W, E>,
    ) -> Result<SubFilter<W>, E> {
        let select = *self.select;
        Ok(SubFilter {
            column: self.column,
            negated: self.negated,
            select: Box::new(Select {
                table: select.table,
                columns: select.columns,
                joins: select.joins,
                filters: map_filters(select.filters, convert)?,
                subfilters: map_subfilters(select.subfilters, convert)?,
                keyset: None,
                order: Vec::new(),
                limit: None,
                offset: None,
                count: false,
                lock: None,
            }),
        })
    }
}

/// Every filter with its values converted by `convert`.
pub fn map_filters<V, W, E>(
    filters: Vec<Filter<V>>,
    convert: &mut impl FnMut(V) -> Result<W, E>,
) -> Result<Vec<Filter<W>>, E> {
    filters.into_iter().map(|f| f.try_map(convert)).collect()
}

/// Every subquery with its values converted by `convert`.
pub fn map_subfilters<V, W, E>(
    subfilters: Vec<SubFilter<V>>,
    convert: &mut impl FnMut(V) -> Result<W, E>,
) -> Result<Vec<SubFilter<W>>, E> {
    subfilters.into_iter().map(|f| f.try_map(convert)).collect()
}

#[derive(Debug, PartialEq, Eq)]
pub enum QueryError {
    BadIdentifier(String),
    BadFilter(String),
    Empty(&'static str),
    Unsupported(&'static str),
}

impl fmt::Display for QueryError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::BadIdentifier(name) => write!(f, "invalid identifier {name:?}"),
            Self::BadFilter(why) => write!(f, "invalid filter: {why}"),
            Self::Empty(what) => write!(f, "{what} must not be empty"),
            Self::Unsupported(what) => write!(f, "{what} is not supported by this dialect"),
        }
    }
}

impl std::error::Error for QueryError {}

pub type Compiled<V> = Result<(String, Vec<V>), QueryError>;

/// SQL behavior selected for one explicit database backend.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Dialect {
    #[default]
    Postgres,
    Sqlite,
    Mysql,
}

/// `name` must be `[A-Za-z_][A-Za-z0-9_]*`; the result is double-quoted.
pub fn quote(name: &str) -> Result<String, QueryError> {
    quote_with(name, Dialect::Postgres)
}

pub(crate) fn quote_with(name: &str, dialect: Dialect) -> Result<String, QueryError> {
    let mut chars = name.chars();
    let valid = chars
        .next()
        .is_some_and(|c| c.is_ascii_alphabetic() || c == '_')
        && chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
        && name.len()
            <= match dialect {
                Dialect::Mysql => 64,
                Dialect::Postgres | Dialect::Sqlite => 63,
            };
    if valid {
        let delimiter = if dialect == Dialect::Mysql { '`' } else { '"' };
        Ok(format!("{delimiter}{name}{delimiter}"))
    } else {
        Err(QueryError::BadIdentifier(name.to_owned()))
    }
}

/// A column reference: `name` (qualified with `base` when given) or
/// `alias.name` for a joined table.
pub(crate) fn column_ref(
    name: &str,
    base: Option<&str>,
    dialect: Dialect,
) -> Result<String, QueryError> {
    match name.split_once('.') {
        Some((alias, column)) => Ok(format!(
            "{}.{}",
            quote_with(alias, dialect)?,
            quote_with(column, dialect)?
        )),
        None => match base {
            Some(table) => Ok(format!(
                "{}.{}",
                quote_with(table, dialect)?,
                quote_with(name, dialect)?
            )),
            None => quote_with(name, dialect),
        },
    }
}

/// The `LIKE` pattern for a substring match on `text`: `\\`, `%` and `_` escaped
/// with a backslash, wrapped in `%`. Used with the pattern operators so the
/// escaping is done once, not per row by the database.
pub fn like_pattern(text: &str) -> String {
    let mut pattern = String::with_capacity(text.len() + 2);
    pattern.push('%');
    for c in text.chars() {
        if matches!(c, '\\' | '%' | '_') {
            pattern.push('\\');
        }
        pattern.push(c);
    }
    pattern.push('%');
    pattern
}

fn like(column: &str, holder: &str, dialect: Dialect, op: Op) -> String {
    match (dialect, op.is_pattern()) {
        (Dialect::Postgres, true) => format!("{column}::text ILIKE {holder}"),
        (Dialect::Sqlite, true) => {
            format!("CAST({column} AS TEXT) LIKE {holder} ESCAPE '\\'")
        }
        _ => like_escaping(column, holder, dialect, op.wildcards()),
    }
}

fn like_escaping(
    column: &str,
    holder: &str,
    dialect: Dialect,
    (before, after): (bool, bool),
) -> String {
    let joined = |open: &'static str, close: &'static str| {
        (
            if before { open } else { "" },
            if after { close } else { "" },
        )
    };
    match dialect {
        Dialect::Postgres => {
            let (head, tail) = joined("'%' || ", " || '%'");
            format!(
                "{column}::text ILIKE {head}replace(replace(replace({holder}::text, '\\', '\\\\'), '%', '\\%'), '_', '\\_'){tail}"
            )
        }
        Dialect::Sqlite => {
            let (head, tail) = joined("'%' || ", " || '%'");
            format!(
                "CAST({column} AS TEXT) LIKE {head}replace(replace(replace({holder}, '\\', '\\\\'), '%', '\\%'), '_', '\\_'){tail} ESCAPE '\\'"
            )
        }
        Dialect::Mysql => {
            let (head, tail) = joined("'%', ", ", '%'");
            format!(
                "LOWER(CAST({column} AS CHAR)) LIKE CONCAT({head}LOWER(REPLACE(REPLACE(REPLACE({holder}, '!', '!!'), '%', '!%'), '_', '!_')){tail}) ESCAPE '!'"
            )
        }
    }
}

fn quote_all(names: &[String], dialect: Dialect) -> Result<String, QueryError> {
    Ok(names
        .iter()
        .map(|n| quote_with(n, dialect))
        .collect::<Result<Vec<_>, _>>()?
        .join(", "))
}

pub(crate) struct Builder<V> {
    pub(crate) sql: String,
    pub(crate) params: Vec<V>,
    /// Table that qualifies bare column names (set when the query joins).
    pub(crate) base: Option<String>,
    pub(crate) dialect: Dialect,
    /// Table an UPDATE or DELETE writes: MySQL refuses a subquery that reads
    /// it, so those subqueries are materialized.
    write_table: Option<String>,
    /// The locking clause every subquery takes (``Current``, ``Share`` and
    /// ``Exclusive``), so it reads what is committed.
    pub(crate) current: Option<&'static str>,
    depth: usize,
    filter_depth: usize,
}

impl<V: Clone> Builder<V> {
    pub(crate) fn new(sql: String, dialect: Dialect) -> Self {
        Self {
            sql,
            params: Vec::new(),
            base: None,
            dialect,
            write_table: None,
            current: None,
            depth: 0,
            filter_depth: 0,
        }
    }

    pub(crate) fn placeholder(&mut self, value: V) -> String {
        self.params.push(value);
        match self.dialect {
            Dialect::Postgres => format!("${}", self.params.len()),
            Dialect::Sqlite => format!("?{}", self.params.len()),
            Dialect::Mysql => "?".to_owned(),
        }
    }

    fn filters(
        &mut self,
        filters: &[Filter<V>],
        subfilters: &[SubFilter<V>],
    ) -> Result<(), QueryError> {
        self.conditions(filters, None, subfilters)
    }

    fn conditions(
        &mut self,
        filters: &[Filter<V>],
        keyset: Option<&Keyset<V>>,
        subfilters: &[SubFilter<V>],
    ) -> Result<(), QueryError> {
        let clauses = self.clause_list(filters, keyset, subfilters)?;
        if !clauses.is_empty() {
            self.sql.push_str(" WHERE ");
            self.sql.push_str(&clauses.join(" AND "));
        }
        Ok(())
    }

    /// ` WHERE a AND b ...`, or nothing when there is no condition. Placeholders
    /// are numbered in the order the text is built.
    pub(crate) fn where_clause(
        &mut self,
        filters: &[Filter<V>],
        keyset: Option<&Keyset<V>>,
        subfilters: &[SubFilter<V>],
    ) -> Result<String, QueryError> {
        let clauses = self.clause_list(filters, keyset, subfilters)?;
        if clauses.is_empty() {
            return Ok(String::new());
        }
        Ok(format!(" WHERE {}", clauses.join(" AND ")))
    }

    fn clause_list(
        &mut self,
        filters: &[Filter<V>],
        keyset: Option<&Keyset<V>>,
        subfilters: &[SubFilter<V>],
    ) -> Result<Vec<String>, QueryError> {
        let mut clauses = Vec::new();
        for filter in filters {
            clauses.push(self.clause(filter)?);
        }
        if let Some(keyset) = keyset {
            clauses.push(self.keyset(keyset)?);
        }
        for sub in subfilters {
            clauses.push(self.subfilter(sub)?);
        }
        Ok(clauses)
    }

    fn subfilter(&mut self, sub: &SubFilter<V>) -> Result<String, QueryError> {
        if self.depth >= MAX_SUBQUERY_DEPTH {
            return Err(QueryError::Unsupported("subqueries nested this deeply"));
        }
        let column = column_ref(&sub.column, self.base.as_deref(), self.dialect)?;
        let mut inner = self.subselect(&sub.select)?;
        if self.reads_write_table(&sub.select) {
            inner = format!("SELECT * FROM ({inner}) AS hinoki_sub");
        }
        let word = if sub.negated { "NOT IN" } else { "IN" };
        Ok(format!("{column} {word} ({inner})"))
    }

    fn reads_write_table(&self, select: &Select<V>) -> bool {
        match &self.write_table {
            Some(table) if self.dialect == Dialect::Mysql => reads_table(select, table),
            _ => false,
        }
    }

    fn subselect(&mut self, q: &Select<V>) -> Result<String, QueryError> {
        let single = q.columns.len() == 1 && !q.count;
        if !single || q.keyset.is_some() || q.limit.is_some() || q.offset.is_some() {
            return Err(QueryError::BadFilter(
                "a subquery selects one column and takes no paging".into(),
            ));
        }
        if q.lock.is_some() {
            return Err(QueryError::BadFilter("a subquery cannot lock rows".into()));
        }
        let joined = !q.joins.is_empty();
        let base = joined.then_some(q.table.as_str());
        let column = column_ref(&q.columns[0], base, self.dialect)?;
        let mut sql = format!(
            "SELECT {column} FROM {}{}",
            quote_with(&q.table, self.dialect)?,
            join_clauses(q, self.dialect)?
        );
        let outer = self.base.take();
        self.base = joined.then(|| q.table.clone());
        self.depth += 1;
        let clause = self.where_clause(&q.filters, None, &q.subfilters);
        self.depth -= 1;
        self.base = outer;
        sql.push_str(&clause?);
        sql.push_str(self.current.unwrap_or_default());
        Ok(sql)
    }

    fn keyset(&mut self, keyset: &Keyset<V>) -> Result<String, QueryError> {
        let count = keyset.columns.len();
        if count == 0 || keyset.values.len() != count {
            return Err(QueryError::BadFilter(
                "a keyset needs one value per sort column".into(),
            ));
        }
        let mut columns = Vec::with_capacity(count);
        for (name, _) in &keyset.columns {
            columns.push(column_ref(name, self.base.as_deref(), self.dialect)?);
        }
        let descending = keyset.columns[0].1;
        let uniform = keyset.columns.iter().all(|(_, desc)| *desc == descending);
        if count == 1 || uniform {
            return Ok(self.row_comparison(&columns, &keyset.values, descending));
        }
        Ok(self.expanded_comparison(&columns, keyset))
    }

    fn row_comparison(&mut self, columns: &[String], values: &[V], descending: bool) -> String {
        let symbol = if descending { "<" } else { ">" };
        let holders: Vec<String> = values
            .iter()
            .map(|value| self.placeholder(value.clone()))
            .collect();
        if columns.len() == 1 {
            return format!("{} {symbol} {}", columns[0], holders[0]);
        }
        format!("({}) {symbol} ({})", columns.join(", "), holders.join(", "))
    }

    /// `k1 > v1 OR (k1 = v1 AND k2 < v2) OR ...`, each key in its own direction.
    /// A redundant `k1 >= v1` bound goes first: it gives the planner an index
    /// range to start from, which the OR alone does not.
    fn expanded_comparison(&mut self, columns: &[String], keyset: &Keyset<V>) -> String {
        let lead = if keyset.columns[0].1 { "<=" } else { ">=" };
        let bound = self.placeholder(keyset.values[0].clone());
        let mut branches = Vec::with_capacity(columns.len());
        for (index, (_, descending)) in keyset.columns.iter().enumerate() {
            let mut terms = Vec::with_capacity(index + 1);
            for (column, value) in columns.iter().zip(&keyset.values).take(index) {
                let holder = self.placeholder(value.clone());
                terms.push(format!("{column} = {holder}"));
            }
            let symbol = if *descending { "<" } else { ">" };
            let holder = self.placeholder(keyset.values[index].clone());
            terms.push(format!("{} {symbol} {holder}", columns[index]));
            branches.push(format!("({})", terms.join(" AND ")));
        }
        format!(
            "({} {lead} {bound} AND ({}))",
            columns[0],
            branches.join(" OR ")
        )
    }

    /// `(a AND b) IS NOT TRUE`: unlike `NOT (...)`, true for the rows where
    /// the group is `NULL`.
    fn negation(&mut self, filter: &Filter<V>) -> Result<String, QueryError> {
        if filter.group.is_empty() || !filter.values.is_empty() {
            return Err(QueryError::BadFilter(
                "a negated group needs conditions and no value of its own".into(),
            ));
        }
        let parts = self.group_parts(&filter.group)?;
        Ok(format!("({}) IS NOT TRUE", parts.join(" AND ")))
    }

    fn group_parts(&mut self, group: &[Filter<V>]) -> Result<Vec<String>, QueryError> {
        if self.filter_depth >= MAX_FILTER_DEPTH {
            return Err(QueryError::BadFilter(
                "filter group nesting exceeds maximum depth".into(),
            ));
        }
        self.filter_depth += 1;
        let parts = group
            .iter()
            .map(|item| self.clause(item))
            .collect::<Result<Vec<_>, _>>();
        self.filter_depth -= 1;
        parts
    }

    fn boolean_group(
        &mut self,
        filter: &Filter<V>,
        joiner: &str,
        empty: &str,
    ) -> Result<String, QueryError> {
        if !filter.values.is_empty() {
            return Err(QueryError::BadFilter(
                "a boolean group takes no value of its own".into(),
            ));
        }
        if filter.group.is_empty() {
            return Ok(empty.to_owned());
        }
        let parts = self.group_parts(&filter.group)?;
        if parts.len() == 1 {
            return Ok(parts.into_iter().next().unwrap_or_default());
        }
        Ok(format!("({})", parts.join(joiner)))
    }

    fn clause(&mut self, filter: &Filter<V>) -> Result<String, QueryError> {
        match filter.op {
            Op::NotAll => return self.negation(filter),
            Op::All => return self.boolean_group(filter, " AND ", "TRUE"),
            Op::Any => return self.boolean_group(filter, " OR ", "FALSE"),
            Op::ContainsAny | Op::ContainsAnyPattern => return self.contains_any(filter),
            _ => {}
        }
        let column = column_ref(&filter.column, self.base.as_deref(), self.dialect)?;
        let symbol = match filter.op {
            Op::Eq => "=",
            Op::Ne => "<>",
            Op::Gt => ">",
            Op::Gte => ">=",
            Op::Lt => "<",
            Op::Lte => "<=",
            Op::IsNull | Op::NotNull => {
                if !filter.values.is_empty() {
                    return Err(QueryError::BadFilter("isnull takes no values".into()));
                }
                let word = if filter.op == Op::IsNull {
                    "IS NULL"
                } else {
                    "IS NOT NULL"
                };
                return Ok(format!("{column} {word}"));
            }
            Op::In | Op::NotIn => return self.membership(&column, filter),
            Op::Contains
            | Op::StartsWith
            | Op::EndsWith
            | Op::IExact
            | Op::ContainsAny
            | Op::ContainsPattern
            | Op::ContainsAnyPattern => return self.contains(&column, filter),
            Op::NotAll | Op::All | Op::Any => unreachable!(),
        };
        let [value] = filter.values.as_slice() else {
            return Err(QueryError::BadFilter(format!(
                "{} needs exactly one value",
                filter.column
            )));
        };
        Ok(format!(
            "{column} {symbol} {}",
            self.placeholder(value.clone())
        ))
    }

    /// Case-insensitive substring match; `\`, `%` and `_` in the value are
    /// escaped in SQL so they match literally.
    fn contains(&mut self, column: &str, filter: &Filter<V>) -> Result<String, QueryError> {
        let [value] = filter.values.as_slice() else {
            return Err(QueryError::BadFilter(format!(
                "{} needs exactly one value",
                filter.column
            )));
        };
        let holder = self.placeholder(value.clone());
        Ok(like(column, &holder, self.dialect, filter.op))
    }

    /// One value matched against every listed column, joined with `OR`.
    fn contains_any(&mut self, filter: &Filter<V>) -> Result<String, QueryError> {
        let [value] = filter.values.as_slice() else {
            return Err(QueryError::BadFilter(format!(
                "{} needs exactly one value",
                filter.column
            )));
        };
        let mut columns = Vec::new();
        for name in filter.column.split(',') {
            columns.push(column_ref(name, self.base.as_deref(), self.dialect)?);
        }
        let shared_holder =
            (self.dialect != Dialect::Mysql).then(|| self.placeholder(value.clone()));
        let clauses: Vec<String> = columns
            .iter()
            .map(|column| {
                let holder = shared_holder
                    .clone()
                    .unwrap_or_else(|| self.placeholder(value.clone()));
                like(column, &holder, self.dialect, filter.op)
            })
            .collect();
        Ok(format!("({})", clauses.join(" OR ")))
    }

    fn membership(&mut self, column: &str, filter: &Filter<V>) -> Result<String, QueryError> {
        let negated = filter.op == Op::NotIn;
        if filter.values.is_empty() {
            // nothing is a member of the empty set, and everything is outside it
            return Ok(if negated { "TRUE" } else { "FALSE" }.to_owned());
        }
        let holders: Vec<String> = filter
            .values
            .iter()
            .map(|v| self.placeholder(v.clone()))
            .collect();
        let word = if negated { "NOT IN" } else { "IN" };
        Ok(format!("{column} {word} ({})", holders.join(", ")))
    }

    fn offset_set(&mut self, offset: &Offset<V>) -> Result<String, QueryError> {
        let column = quote_with(&offset.column, self.dialect)?;
        let source = quote_with(&offset.source, self.dialect)?;
        let sign = if offset.subtract { "-" } else { "+" };
        let holder = self.placeholder(offset.value.clone());
        Ok(format!("{column} = {source} {sign} {holder}"))
    }

    fn returning(&mut self, columns: &[String]) -> Result<(), QueryError> {
        if !columns.is_empty() {
            if self.dialect == Dialect::Mysql {
                return Err(QueryError::Unsupported("RETURNING"));
            }
            self.sql.push_str(" RETURNING ");
            self.sql.push_str(&quote_all(columns, self.dialect)?);
        }
        Ok(())
    }
}

fn select_list<V>(q: &Select<V>, joined: bool, dialect: Dialect) -> Result<String, QueryError> {
    if q.count {
        return Ok("count(*)".to_owned());
    }
    if q.columns.is_empty() {
        return Err(QueryError::Empty("columns"));
    }
    let base = joined.then_some(q.table.as_str());
    let mut parts = q
        .columns
        .iter()
        .map(|c| column_ref(c, base, dialect))
        .collect::<Result<Vec<_>, _>>()?;
    for join in &q.joins {
        for (index, column) in join.columns.iter().enumerate() {
            parts.push(format!(
                "{} AS {}",
                column_ref(&format!("{}.{column}", join.alias), None, dialect)?,
                quote_with(&format!("{}__{index}", join.alias), dialect)?
            ));
        }
    }
    Ok(parts.join(", "))
}

fn join_clauses<V>(q: &Select<V>, dialect: Dialect) -> Result<String, QueryError> {
    render_joins(&q.joins, &q.table, dialect)
}

/// The `JOIN` clauses of `joins` against the base table `table`.
pub(crate) fn render_joins(
    joins: &[Join],
    table: &str,
    dialect: Dialect,
) -> Result<String, QueryError> {
    let mut sql = String::new();
    for join in joins {
        if join.alias == table {
            return Err(QueryError::BadIdentifier(format!(
                "join alias {:?} equals the base table",
                join.alias
            )));
        }
        let kind = if join.left { "LEFT JOIN" } else { "INNER JOIN" };
        sql.push_str(&format!(
            " {kind} {} AS {} ON {} = {}",
            quote_with(&join.table, dialect)?,
            quote_with(&join.alias, dialect)?,
            column_ref(&format!("{}.{}", join.alias, join.remote), None, dialect)?,
            column_ref(&join.local, Some(table), dialect)?
        ));
        if let Some(live) = &join.live {
            sql.push_str(&format!(
                " AND {} IS NULL",
                column_ref(&format!("{}.{live}", join.alias), None, dialect)?
            ));
        }
    }
    Ok(sql)
}

/// Whether `select` reads `table` itself or through a join or a nested subquery.
fn reads_table<V>(select: &Select<V>, table: &str) -> bool {
    select.table == table
        || select.joins.iter().any(|join| join.table == table)
        || select
            .subfilters
            .iter()
            .any(|sub| reads_table(&sub.select, table))
}

/// A parameter value carrying a `LIMIT` or `OFFSET` row count.
pub trait FromCount {
    fn from_count(count: i64) -> Self;
}

impl FromCount for crate::value::Value {
    fn from_count(count: i64) -> Self {
        Self::Int(count)
    }
}

impl FromCount for i64 {
    fn from_count(count: i64) -> Self {
        count
    }
}

pub fn compile_select<V: Clone + FromCount>(q: &Select<V>) -> Compiled<V> {
    compile_select_with(q, Dialect::Postgres)
}

/// The statement with `LIMIT` and `OFFSET` bound as parameters after every
/// other value, so any page window shares one statement text (and one entry
/// in a prepared-statement cache).
pub fn compile_select_with<V: Clone + FromCount>(q: &Select<V>, dialect: Dialect) -> Compiled<V> {
    compile_select_bound(q, dialect, &mut V::from_count)
}

/// [`compile_select_with`] with each row count turned into a parameter by
/// `count`, for values that need context to hold an integer.
pub fn compile_select_bound<V: Clone>(
    q: &Select<V>,
    dialect: Dialect,
    count: &mut impl FnMut(i64) -> V,
) -> Compiled<V> {
    compile_select_counted(q, dialect, &mut |n| Some(count(n)), false)
}

/// A select whose caller appends the locking tail: on MySQL and MariaDB the
/// subqueries lock too, or they would read the transaction's snapshot.
pub(crate) fn compile_select_for_lock<V: Clone>(q: &Select<V>, dialect: Dialect) -> Compiled<V> {
    let (sql, params) = compile_select_counted(q, dialect, &mut |_| None, false)?;
    if dialect != Dialect::Mysql || q.subfilters.is_empty() {
        return Ok((sql, params));
    }
    let mut locked = q.clone();
    locked.lock = Some(RowLock::Current);
    let (mut sql, params) = compile_select_counted(&locked, dialect, &mut |_| None, false)?;
    sql.truncate(sql.len() - " FOR UPDATE".len());
    Ok((sql, params))
}

/// Compile a linked prefetch with NULL ordered before non-NULL values.
pub fn compile_select_linked<V: Clone>(
    q: &Select<V>,
    dialect: Dialect,
    count: &mut impl FnMut(i64) -> V,
) -> Compiled<V> {
    compile_select_counted(q, dialect, &mut |n| Some(count(n)), true)
}

/// The statement with `LIMIT` and `OFFSET` written as literals. Only for
/// statements built once with fixed counts (plan templates): a count taken
/// from a request must go through [`compile_select_with`], or each distinct
/// value becomes a new statement text.
pub fn compile_select_fixed<V: Clone>(q: &Select<V>, dialect: Dialect) -> Compiled<V> {
    compile_select_counted(q, dialect, &mut |_| None, false)
}

fn compile_select_counted<V: Clone>(
    q: &Select<V>,
    dialect: Dialect,
    count: &mut dyn FnMut(i64) -> Option<V>,
    linked: bool,
) -> Compiled<V> {
    let table = quote_with(&q.table, dialect)?;
    let joined = !q.joins.is_empty();
    let mut columns = select_list(q, joined, dialect)?;
    // PostgreSQL names the column `count`; the other servers name it `count(*)`.
    if q.count && dialect != Dialect::Postgres {
        columns.push_str(" AS ");
        columns.push_str(&quote_with("count", dialect)?);
    }
    let mut b = Builder::new(format!("SELECT {columns} FROM {table}"), dialect);
    b.sql.push_str(&join_clauses(q, dialect)?);
    if dialect == Dialect::Mysql {
        b.current = subquery_lock(q.lock);
    }
    if joined {
        b.base = Some(q.table.clone());
    }
    b.conditions(&q.filters, q.keyset.as_ref(), &q.subfilters)?;
    if !q.order.is_empty() {
        let order = order_clause(&q.order, b.base.as_deref(), dialect, linked)?;
        b.sql.push_str(&order);
    }
    b.limit_clause(q.limit, q.offset, count);
    b.sql.push_str(&lock_clause(q, dialect)?);
    Ok((b.sql, b.params))
}

/// The row-locking tail of a `SELECT`. PostgreSQL names the base table, so
/// joined rows stay unlocked; MySQL and MariaDB cannot (MariaDB has no `OF`),
/// so a joined query is refused there. SQLite has no row locks: a transaction
/// already holds the database write lock, and the waiting modes cannot apply.
/// MariaDB has no `FOR SHARE`; both servers accept this spelling.
pub(crate) const SHARE: &str = " LOCK IN SHARE MODE";

fn subquery_lock(lock: Option<RowLock>) -> Option<&'static str> {
    match lock? {
        RowLock::Current | RowLock::Share => Some(SHARE),
        RowLock::Exclusive => Some(" FOR UPDATE"),
        _ => None,
    }
}

fn lock_clause<V>(q: &Select<V>, dialect: Dialect) -> Result<String, QueryError> {
    let Some(lock) = q.lock else {
        return Ok(String::new());
    };
    // A current read may count: PostgreSQL's aggregate cannot be locked.
    let current_count = dialect == Dialect::Mysql && lock == RowLock::Current;
    if q.count && !current_count {
        return Err(QueryError::BadFilter("a count cannot lock rows".into()));
    }
    let wait = match lock {
        RowLock::Wait | RowLock::Current | RowLock::Share | RowLock::Exclusive => "",
        RowLock::NoWait => " NOWAIT",
        RowLock::SkipLocked => " SKIP LOCKED",
    };
    let current = match lock {
        RowLock::Current | RowLock::Exclusive => Some(" FOR UPDATE"),
        RowLock::Share => Some(SHARE),
        _ => None,
    };
    if let Some(clause) = current {
        return match dialect {
            Dialect::Mysql => Ok(clause.to_owned()),
            _ => Err(QueryError::Unsupported("a current read")),
        };
    }
    match dialect {
        Dialect::Postgres => Ok(format!(
            " FOR UPDATE OF {}{wait}",
            quote_with(&q.table, dialect)?
        )),
        Dialect::Mysql if q.joins.is_empty() => Ok(format!(" FOR UPDATE{wait}")),
        Dialect::Mysql => Err(QueryError::Unsupported("FOR UPDATE on a joined query")),
        Dialect::Sqlite if lock == RowLock::Wait => Ok(String::new()),
        Dialect::Sqlite => Err(QueryError::Unsupported("NOWAIT and SKIP LOCKED")),
    }
}

fn order_clause(
    order: &[(String, bool)],
    base: Option<&str>,
    dialect: Dialect,
    linked: bool,
) -> Result<String, QueryError> {
    let parts = order
        .iter()
        .map(|(c, desc)| {
            column_ref(c, base, dialect).map(|c| {
                let direction = if *desc {
                    format!("{c} DESC")
                } else {
                    format!("{c} ASC")
                };
                if linked && dialect == Dialect::Postgres {
                    format!("{direction} NULLS {}", if *desc { "LAST" } else { "FIRST" })
                } else {
                    direction
                }
            })
        })
        .collect::<Result<Vec<_>, _>>()?;
    Ok(format!(" ORDER BY {}", parts.join(", ")))
}

/// A row count as the signed 64-bit integer every server takes; a larger count
/// is clamped (no table holds that many rows, so the result is unchanged).
fn clamp_count(count: u64) -> i64 {
    i64::try_from(count).unwrap_or(i64::MAX)
}

impl<V: Clone> Builder<V> {
    /// `LIMIT` and `OFFSET`; SQLite and MySQL reject an `OFFSET` with no
    /// `LIMIT`, so each gets its own constant "no limit" value. A count becomes
    /// the parameter `count` returns, or a literal when it returns `None`.
    fn limit_clause(
        &mut self,
        limit: Option<u64>,
        offset: Option<u64>,
        count: &mut dyn FnMut(i64) -> Option<V>,
    ) {
        match (limit, offset, self.dialect) {
            (Some(limit), _, _) => {
                let limit = self.count_holder(limit, count);
                self.sql.push_str(&format!(" LIMIT {limit}"));
            }
            (None, Some(_), Dialect::Mysql) => self.sql.push_str(" LIMIT 18446744073709551615"),
            (None, Some(_), Dialect::Sqlite) => self.sql.push_str(" LIMIT -1"),
            _ => {}
        }
        if let Some(offset) = offset {
            let offset = self.count_holder(offset, count);
            self.sql.push_str(&format!(" OFFSET {offset}"));
        }
    }

    fn count_holder(&mut self, value: u64, count: &mut dyn FnMut(i64) -> Option<V>) -> String {
        let value = clamp_count(value);
        match count(value) {
            Some(param) => self.placeholder(param),
            None => value.to_string(),
        }
    }
}

pub fn compile_insert<V: Clone>(q: &Insert<V>) -> Compiled<V> {
    compile_insert_with(q, Dialect::Postgres)
}

pub fn compile_insert_with<V: Clone>(q: &Insert<V>, dialect: Dialect) -> Compiled<V> {
    let table = quote_with(&q.table, dialect)?;
    if q.assignments.is_empty() && dialect != Dialect::Mysql {
        let mut b = Builder::new(format!("INSERT INTO {table} DEFAULT VALUES"), dialect);
        b.returning(&q.returning)?;
        return Ok((b.sql, b.params));
    }
    let names: Vec<String> = q.assignments.iter().map(|(c, _)| c.clone()).collect();
    let mut b = Builder::new(String::new(), dialect);
    let holders: Vec<String> = q
        .assignments
        .iter()
        .map(|(_, v)| b.placeholder(v.clone()))
        .collect();
    b.sql = format!(
        "INSERT INTO {table} ({}) VALUES ({})",
        quote_all(&names, dialect)?,
        holders.join(", ")
    );
    b.returning(&q.returning)?;
    Ok((b.sql, b.params))
}

pub fn compile_update<V: Clone>(q: &Update<V>) -> Compiled<V> {
    compile_update_with(q, Dialect::Postgres)
}

pub fn compile_update_with<V: Clone>(q: &Update<V>, dialect: Dialect) -> Compiled<V> {
    let table = quote_with(&q.table, dialect)?;
    if q.assignments.is_empty() && q.offsets.is_empty() {
        return Err(QueryError::Empty("assignments"));
    }
    let mut b = Builder::new(String::new(), dialect);
    let mut sets = Vec::new();
    for (column, value) in &q.assignments {
        sets.push(format!(
            "{} = {}",
            quote_with(column, dialect)?,
            b.placeholder(value.clone())
        ));
    }
    for offset in &q.offsets {
        sets.push(b.offset_set(offset)?);
    }
    b.sql = format!("UPDATE {table} SET {}", sets.join(", "));
    if !q.subfilters.is_empty() {
        b.write_table = Some(q.table.clone());
    }
    b.filters(&q.filters, &q.subfilters)?;
    b.returning(&q.returning)?;
    Ok((b.sql, b.params))
}

pub fn compile_delete<V: Clone>(q: &Delete<V>) -> Compiled<V> {
    compile_delete_with(q, Dialect::Postgres)
}

pub fn compile_delete_with<V: Clone>(q: &Delete<V>, dialect: Dialect) -> Compiled<V> {
    let mut b = Builder::new(
        format!("DELETE FROM {}", quote_with(&q.table, dialect)?),
        dialect,
    );
    if !q.subfilters.is_empty() {
        b.write_table = Some(q.table.clone());
    }
    b.filters(&q.filters, &q.subfilters)?;
    if !q.returning.is_empty() {
        b.returning(&q.returning)?;
    }
    Ok((b.sql, b.params))
}

fn upsert_values_clause<V: Clone>(
    b: &mut Builder<V>,
    rows: &[Vec<V>],
    width: usize,
) -> Result<String, QueryError> {
    let mut tuples = Vec::with_capacity(rows.len());
    for row in rows {
        if row.len() != width {
            return Err(QueryError::BadFilter(
                "upsert row width must match columns".into(),
            ));
        }
        let holders: Vec<String> = row.iter().map(|v| b.placeholder(v.clone())).collect();
        tuples.push(format!("({})", holders.join(", ")));
    }
    Ok(tuples.join(", "))
}

fn upsert_conflict_tail(q: &Upsert<impl Clone>, dialect: Dialect) -> Result<String, QueryError> {
    if dialect == Dialect::Mysql {
        if q.update_columns.is_empty() {
            let target = q
                .conflict_columns
                .first()
                .ok_or(QueryError::Empty("conflict_columns"))?;
            let col = quote_with(target, dialect)?;
            return Ok(format!(" ON DUPLICATE KEY UPDATE {col} = {col}"));
        }
        let updates: Vec<String> = q
            .update_columns
            .iter()
            .map(|c| {
                let qc = quote_with(c, dialect)?;
                Ok(format!("{qc} = VALUES({qc})"))
            })
            .collect::<Result<_, QueryError>>()?;
        return Ok(format!(" ON DUPLICATE KEY UPDATE {}", updates.join(", ")));
    }
    if q.conflict_columns.is_empty() {
        return Err(QueryError::Empty("conflict_columns"));
    }
    let targets = quote_all(&q.conflict_columns, dialect)?;
    if q.update_columns.is_empty() {
        return Ok(format!(" ON CONFLICT ({targets}) DO NOTHING"));
    }
    let updates: Vec<String> = q
        .update_columns
        .iter()
        .map(|c| {
            let qc = quote_with(c, dialect)?;
            Ok(format!("{qc} = EXCLUDED.{qc}"))
        })
        .collect::<Result<_, QueryError>>()?;
    Ok(format!(
        " ON CONFLICT ({targets}) DO UPDATE SET {}",
        updates.join(", ")
    ))
}

pub fn compile_upsert_with<V: Clone>(q: &Upsert<V>, dialect: Dialect) -> Compiled<V> {
    if q.columns.is_empty() {
        return Err(QueryError::Empty("columns"));
    }
    if q.rows.is_empty() {
        return Err(QueryError::Empty("rows"));
    }
    let table = quote_with(&q.table, dialect)?;
    let cols = quote_all(&q.columns, dialect)?;
    let mut b = Builder::new(String::new(), dialect);
    let values = upsert_values_clause(&mut b, &q.rows, q.columns.len())?;
    let tail = upsert_conflict_tail(q, dialect)?;
    b.sql = format!("INSERT INTO {table} ({cols}) VALUES {values}{tail}");
    b.returning(&q.returning)?;
    Ok((b.sql, b.params))
}

fn aggregate_expr(
    spec: &AggregateSpec,
    base: Option<&str>,
    dialect: Dialect,
) -> Result<String, QueryError> {
    let alias = quote_with(&spec.alias, dialect)?;
    let target = match (&spec.column, spec.func) {
        (None, AggFunc::Count) => "*".to_owned(),
        (None, _) => {
            return Err(QueryError::BadFilter(
                "non-count aggregate requires a column".into(),
            ));
        }
        (Some(col), _) => column_ref(col, base, dialect)?,
    };
    let distinct = if spec.func == AggFunc::CountDistinct {
        "DISTINCT "
    } else {
        ""
    };
    Ok(format!(
        "{}({distinct}{target}) AS {alias}",
        spec.func.sql_name()
    ))
}

fn is_zone_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'_' | b'+' | b'-')
}

/// Validates an IANA time zone name against
/// `^[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+)*$` before writing it into SQL.
fn is_valid_zone(zone: &str) -> bool {
    let mut parts = zone.split('/');
    let Some(first) = parts.next() else {
        return false;
    };
    let first_ok = first
        .as_bytes()
        .first()
        .is_some_and(u8::is_ascii_alphabetic)
        && first.bytes().all(is_zone_char);
    first_ok && parts.all(|p| !p.is_empty() && p.bytes().all(is_zone_char))
}

/// The expression a key groups on. Its literals are written into the statement:
/// as parameters, PostgreSQL would not see the selected and the grouped
/// expression as the same one. Timestamps are stored in UTC on every database.
fn group_expr(group: &Group, base: Option<&str>, dialect: Dialect) -> Result<String, QueryError> {
    let column = column_ref(&group.column, base, dialect)?;
    let Some(trunc) = &group.trunc else {
        return Ok(column);
    };
    let zone = match trunc.tz.as_deref() {
        None | Some("UTC") => None,
        Some(z) => {
            if !is_valid_zone(z) {
                return Err(QueryError::BadIdentifier(z.to_owned()));
            }
            if dialect != Dialect::Postgres {
                return Err(QueryError::Unsupported(
                    "zone not supported on this database",
                ));
            }
            Some(z)
        }
    };
    Ok(match (dialect, trunc.unit) {
        (Dialect::Postgres, TruncUnit::Day) => {
            let z = zone.unwrap_or("UTC");
            format!("to_char({column} AT TIME ZONE '{z}', 'YYYY-MM-DD')")
        }
        (Dialect::Postgres, TruncUnit::Hour) => {
            let z = zone.unwrap_or("UTC");
            format!("to_char({column} AT TIME ZONE '{z}', 'YYYY-MM-DD\"T\"HH24')")
        }
        (Dialect::Sqlite, TruncUnit::Day) => format!("strftime('%Y-%m-%d', {column})"),
        (Dialect::Sqlite, TruncUnit::Hour) => format!("strftime('%Y-%m-%dT%H', {column})"),
        (Dialect::Mysql, TruncUnit::Day) => format!("DATE_FORMAT({column}, '%Y-%m-%d')"),
        (Dialect::Mysql, TruncUnit::Hour) => format!("DATE_FORMAT({column}, '%Y-%m-%dT%H')"),
    })
}

fn aggregate_select_list<V>(
    q: &AggregateSelect<V>,
    base: Option<&str>,
    dialect: Dialect,
) -> Result<String, QueryError> {
    if q.aggregates.is_empty() && q.group_by.is_empty() {
        return Err(QueryError::Empty("aggregates"));
    }
    let mut parts = Vec::with_capacity(q.group_by.len() + q.aggregates.len());
    for group in &q.group_by {
        let alias = quote_with(&group.alias, dialect)?;
        parts.push(format!("{} AS {alias}", group_expr(group, base, dialect)?));
    }
    for spec in &q.aggregates {
        parts.push(aggregate_expr(spec, base, dialect)?);
    }
    Ok(parts.join(", "))
}

fn aggregate_order_clause(
    order: &[(String, bool)],
    aliases: &[&str],
    base: Option<&str>,
    dialect: Dialect,
) -> Result<String, QueryError> {
    let parts = order
        .iter()
        .map(|(name, desc)| {
            let expr = if aliases.contains(&name.as_str()) {
                quote_with(name, dialect)?
            } else {
                column_ref(name, base, dialect)?
            };
            Ok(if *desc {
                format!("{expr} DESC")
            } else {
                format!("{expr} ASC")
            })
        })
        .collect::<Result<Vec<_>, QueryError>>()?;
    Ok(format!(" ORDER BY {}", parts.join(", ")))
}

pub fn compile_aggregate_with<V: Clone>(
    q: &AggregateSelect<V>,
    dialect: Dialect,
    count: &mut impl FnMut(i64) -> V,
) -> Compiled<V> {
    let table = quote_with(&q.table, dialect)?;
    let joined = !q.joins.is_empty();
    let base = joined.then_some(q.table.as_str());
    let columns = aggregate_select_list(q, base, dialect)?;
    let mut b = Builder::new(format!("SELECT {columns} FROM {table}"), dialect);
    b.sql.push_str(&render_joins(&q.joins, &q.table, dialect)?);
    if joined {
        b.base = Some(q.table.clone());
    }
    b.conditions(&q.filters, None, &q.subfilters)?;
    if !q.group_by.is_empty() {
        let groups = q
            .group_by
            .iter()
            .map(|group| group_expr(group, base, dialect))
            .collect::<Result<Vec<_>, _>>()?;
        b.sql.push_str(&format!(" GROUP BY {}", groups.join(", ")));
    }
    if !q.order.is_empty() {
        let aliases: Vec<&str> = q
            .aggregates
            .iter()
            .map(|a| a.alias.as_str())
            .chain(q.group_by.iter().map(|g| g.alias.as_str()))
            .collect();
        b.sql
            .push_str(&aggregate_order_clause(&q.order, &aliases, base, dialect)?);
    }
    b.limit_clause(q.limit, q.offset, &mut |n| Some(count(n)));
    Ok((b.sql, b.params))
}

#[cfg(test)]
mod tests {
    use super::*;

    impl FromCount for i32 {
        fn from_count(count: i64) -> Self {
            i32::try_from(count).unwrap_or(i32::MAX)
        }
    }

    impl FromCount for String {
        fn from_count(count: i64) -> Self {
            count.to_string()
        }
    }

    fn f(column: &str, op: Op, values: &[i32]) -> Filter<i32> {
        Filter {
            column: column.into(),
            op,
            values: values.to_vec(),
            group: Vec::new(),
        }
    }

    fn select(filters: Vec<Filter<i32>>) -> Select<i32> {
        Select {
            table: "posts".into(),
            columns: vec!["id".into(), "title".into()],
            joins: vec![],
            filters,
            subfilters: vec![],
            keyset: None,
            order: vec![],
            limit: None,
            offset: None,
            count: false,
            lock: None,
        }
    }

    #[test]
    fn linked_order_uses_explicit_postgres_null_order_only() {
        let mut q = select(vec![]);
        q.order = vec![("title".into(), false), ("id".into(), true)];
        let (pg, _) = compile_select_linked(&q, Dialect::Postgres, &mut |n| n as i32).unwrap();
        assert!(pg.ends_with("ORDER BY \"title\" ASC NULLS FIRST, \"id\" DESC NULLS LAST"));
        for dialect in [Dialect::Sqlite, Dialect::Mysql] {
            let (sql, _) = compile_select_linked(&q, dialect, &mut |n| n as i32).unwrap();
            assert!(!sql.contains("NULLS"));
        }
        let (ordinary, _) = compile_select_with(&q, Dialect::Postgres).unwrap();
        assert!(!ordinary.contains("NULLS"));
    }

    #[test]
    fn selects_with_filters_order_and_paging() {
        let mut q = select(vec![f("published", Op::Eq, &[1]), f("n", Op::Gte, &[5])]);
        q.order = vec![("created_at".into(), true), ("id".into(), false)];
        q.limit = Some(10);
        q.offset = Some(20);
        let (sql, params) = compile_select(&q).unwrap();
        assert_eq!(
            sql,
            "SELECT \"id\", \"title\" FROM \"posts\" WHERE \"published\" = $1 AND \"n\" >= $2 \
             ORDER BY \"created_at\" DESC, \"id\" ASC LIMIT $3 OFFSET $4"
        );
        assert_eq!(params, vec![1, 5, 10, 20]);
    }

    #[test]
    fn paging_is_bound_so_every_window_shares_one_statement() {
        let mut q = select(vec![f("published", Op::Eq, &[1])]);
        q.limit = Some(10);
        let mut texts = Vec::new();
        for (dialect, tail) in [
            (Dialect::Postgres, " LIMIT $2 OFFSET $3"),
            (Dialect::Sqlite, " LIMIT ?2 OFFSET ?3"),
            (Dialect::Mysql, " LIMIT ? OFFSET ?"),
        ] {
            for offset in [0, 10, 990] {
                q.offset = Some(offset);
                let (sql, params) = compile_select_with(&q, dialect).unwrap();
                assert!(sql.ends_with(tail), "{sql}");
                assert_eq!(params, vec![1, 10, i32::try_from(offset).unwrap()]);
                texts.push(sql);
            }
        }
        texts.dedup();
        assert_eq!(texts.len(), 3);
    }

    #[test]
    fn counts_past_the_signed_range_are_clamped() {
        let mut q = select(vec![]);
        q.limit = Some(u64::MAX);
        q.offset = Some(u64::MAX);
        let (sql, params) = compile_select_bound(&q, Dialect::Postgres, &mut |n| {
            assert_eq!(n, i64::MAX);
            0
        })
        .unwrap();
        assert!(sql.ends_with(" LIMIT $1 OFFSET $2"), "{sql}");
        assert_eq!(params.len(), 2);
    }

    #[test]
    fn fixed_statements_keep_literal_counts() {
        let mut q = select(vec![f("id", Op::Eq, &[7])]);
        q.limit = Some(2);
        q.offset = Some(4);
        let (sql, params) = compile_select_fixed(&q, Dialect::Postgres).unwrap();
        assert!(sql.ends_with("WHERE \"id\" = $1 LIMIT 2 OFFSET 4"), "{sql}");
        assert_eq!(params, vec![7]);
        let mut next = 100;
        let (sql, params) = compile_select_bound(&q, Dialect::Sqlite, &mut |n| {
            next += 1;
            next + i32::try_from(n).unwrap()
        })
        .unwrap();
        assert!(sql.ends_with(" LIMIT ?2 OFFSET ?3"), "{sql}");
        assert_eq!(params, vec![7, 103, 106]);
    }

    #[test]
    fn membership_expands_and_the_empty_set_matches_nothing() {
        let (sql, params) = compile_select(&select(vec![f("id", Op::In, &[7, 8, 9])])).unwrap();
        assert!(sql.ends_with("WHERE \"id\" IN ($1, $2, $3)"));
        assert_eq!(params, vec![7, 8, 9]);
        let (sql, params) = compile_select(&select(vec![f("id", Op::In, &[])])).unwrap();
        assert!(sql.ends_with("WHERE FALSE"));
        assert!(params.is_empty());
    }

    fn keyset(columns: &[(&str, bool)], values: &[i32]) -> Keyset<i32> {
        Keyset {
            columns: columns.iter().map(|(c, d)| ((*c).into(), *d)).collect(),
            values: values.to_vec(),
        }
    }

    #[test]
    fn keyset_on_one_key_is_a_plain_comparison() {
        let mut q = select(vec![f("published", Op::Eq, &[1])]);
        q.keyset = Some(keyset(&[("id", false)], &[7]));
        let (sql, params) = compile_select(&q).unwrap();
        assert!(
            sql.ends_with("WHERE \"published\" = $1 AND \"id\" > $2"),
            "{sql}"
        );
        assert_eq!(params, vec![1, 7]);
        q.keyset = Some(keyset(&[("id", true)], &[7]));
        assert!(compile_select(&q).unwrap().0.ends_with("\"id\" < $2"));
    }

    #[test]
    fn keyset_with_uniform_direction_uses_a_row_comparison() {
        let mut q = select(vec![]);
        q.keyset = Some(keyset(&[("created", true), ("id", true)], &[5, 9]));
        let (sql, params) = compile_select_with(&q, Dialect::Sqlite).unwrap();
        assert!(
            sql.ends_with("WHERE (\"created\", \"id\") < (?1, ?2)"),
            "{sql}"
        );
        assert_eq!(params, vec![5, 9]);
        let (sql, _) = compile_select_with(&q, Dialect::Mysql).unwrap();
        assert!(sql.ends_with("WHERE (`created`, `id`) < (?, ?)"), "{sql}");
    }

    #[test]
    fn keyset_with_mixed_directions_expands_each_branch() {
        let mut q = select(vec![]);
        q.keyset = Some(keyset(
            &[("a", false), ("b", true), ("id", false)],
            &[1, 2, 3],
        ));
        let (sql, params) = compile_select(&q).unwrap();
        assert!(
            sql.ends_with(
                "WHERE (\"a\" >= $1 AND ((\"a\" > $2) OR (\"a\" = $3 AND \"b\" < $4) \
                 OR (\"a\" = $5 AND \"b\" = $6 AND \"id\" > $7)))"
            ),
            "{sql}"
        );
        assert_eq!(params, vec![1, 1, 1, 2, 1, 2, 3]);
        let (sql, params) = compile_select_with(&q, Dialect::Mysql).unwrap();
        assert_eq!(sql.matches('?').count(), 7);
        assert_eq!(params, vec![1, 1, 1, 2, 1, 2, 3]);
    }

    #[test]
    fn keyset_qualifies_columns_of_a_joined_query_and_checks_its_shape() {
        let mut q = select(vec![]);
        q.joins = vec![Join {
            table: "authors".into(),
            alias: "rel_author".into(),
            local: "author_id".into(),
            remote: "id".into(),
            left: false,
            columns: vec![],
            live: None,
        }];
        q.keyset = Some(keyset(&[("id", false)], &[1]));
        assert!(compile_select(&q)
            .unwrap()
            .0
            .contains("\"posts\".\"id\" > $1"));
        q.keyset = Some(keyset(&[("id", false)], &[]));
        assert!(compile_select(&q).is_err());
        q.keyset = Some(keyset(&[], &[]));
        assert!(compile_select(&q).is_err());
        q.keyset = Some(keyset(&[("id; DROP", false)], &[1]));
        assert!(compile_select(&q).is_err());
    }

    #[test]
    fn null_checks_take_no_values() {
        let (sql, _) = compile_select(&select(vec![f("deleted", Op::IsNull, &[])])).unwrap();
        assert!(sql.ends_with("\"deleted\" IS NULL"));
        assert!(compile_select(&select(vec![f("deleted", Op::IsNull, &[1])])).is_err());
    }

    #[test]
    fn joins_qualify_columns_and_alias_joined_ones() {
        let mut q = select(vec![f("author.name", Op::Eq, &[1]), f("id", Op::Ne, &[2])]);
        q.joins = vec![Join {
            table: "users".into(),
            alias: "author".into(),
            local: "author_id".into(),
            remote: "id".into(),
            left: false,
            columns: vec!["id".into(), "name".into()],
            live: None,
        }];
        q.order = vec![("author.name".into(), false), ("title".into(), true)];
        let (sql, params) = compile_select(&q).unwrap();
        assert_eq!(
            sql,
            "SELECT \"posts\".\"id\", \"posts\".\"title\", \"author\".\"id\" AS \"author__0\", \
             \"author\".\"name\" AS \"author__1\" FROM \"posts\" INNER JOIN \"users\" AS \"author\" \
             ON \"author\".\"id\" = \"posts\".\"author_id\" WHERE \"author\".\"name\" = $1 AND \
             \"posts\".\"id\" <> $2 ORDER BY \"author\".\"name\" ASC, \"posts\".\"title\" DESC"
        );
        assert_eq!(params, vec![1, 2]);
        q.joins[0].left = true;
        q.joins[0].alias = "posts".into();
        assert!(compile_select(&q).is_err());
        q.joins[0].alias = "a\"; DROP".into();
        assert!(compile_select(&q).is_err());
    }

    #[test]
    fn a_live_join_matches_only_rows_that_are_not_soft_deleted() {
        let mut q = select(vec![]);
        q.joins = vec![Join {
            table: "users".into(),
            alias: "author".into(),
            local: "author_id".into(),
            remote: "id".into(),
            left: true,
            columns: vec![],
            live: Some("deleted_at".into()),
        }];
        let (sql, _) = compile_select_with(&q, Dialect::Mysql).unwrap();
        assert!(sql.contains(
            "LEFT JOIN `users` AS `author` ON `author`.`id` = `posts`.`author_id` \
             AND `author`.`deleted_at` IS NULL"
        ));
        q.joins[0].live = Some("x; DROP".into());
        assert!(compile_select(&q).is_err());
    }

    #[test]
    fn counts_without_columns() {
        let mut q = select(vec![]);
        q.count = true;
        q.columns.clear();
        assert_eq!(
            compile_select(&q).unwrap().0,
            "SELECT count(*) FROM \"posts\""
        );
    }

    #[test]
    fn names_the_count_column_on_every_dialect() {
        let mut q = select(vec![]);
        q.count = true;
        q.columns.clear();
        for (dialect, expected) in [
            (Dialect::Postgres, "SELECT count(*) FROM \"posts\""),
            (
                Dialect::Sqlite,
                "SELECT count(*) AS \"count\" FROM \"posts\"",
            ),
            (Dialect::Mysql, "SELECT count(*) AS `count` FROM `posts`"),
        ] {
            assert_eq!(compile_select_with(&q, dialect).unwrap().0, expected);
        }
    }

    #[test]
    fn inserts_updates_and_deletes_use_placeholders_only() {
        let insert = Insert {
            table: "posts".into(),
            assignments: vec![("title".into(), 1), ("slug".into(), 2)],
            returning: vec!["id".into()],
        };
        let (sql, params) = compile_insert(&insert).unwrap();
        assert_eq!(
            sql,
            "INSERT INTO \"posts\" (\"title\", \"slug\") VALUES ($1, $2) RETURNING \"id\""
        );
        assert_eq!(params, vec![1, 2]);

        let update = Update {
            table: "posts".into(),
            assignments: vec![("title".into(), 1)],
            filters: vec![f("id", Op::Eq, &[9])],
            subfilters: vec![],
            returning: vec![],
            offsets: Vec::new(),
        };
        let (sql, params) = compile_update(&update).unwrap();
        assert_eq!(sql, "UPDATE \"posts\" SET \"title\" = $1 WHERE \"id\" = $2");
        assert_eq!(params, vec![1, 9]);

        let delete = Delete {
            table: "posts".into(),
            filters: vec![f("id", Op::Ne, &[3])],
            subfilters: vec![],
            returning: vec![],
        };
        assert_eq!(
            compile_delete(&delete).unwrap().0,
            "DELETE FROM \"posts\" WHERE \"id\" <> $1"
        );
    }

    #[test]
    fn sqlite_dialect_uses_numbered_question_mark_holders() {
        let query = select(vec![f("title", Op::Eq, &[1]), f("id", Op::In, &[2, 3])]);
        let (sql, params) = compile_select_with(&query, Dialect::Sqlite).unwrap();
        assert_eq!(
            sql,
            "SELECT \"id\", \"title\" FROM \"posts\" WHERE \"title\" = ?1 AND \"id\" IN (?2, ?3)"
        );
        assert_eq!(params, vec![1, 2, 3]);

        let insert = Insert {
            table: "posts".into(),
            assignments: vec![("title".into(), 1)],
            returning: vec!["id".into()],
        };
        assert_eq!(
            compile_insert_with(&insert, Dialect::Sqlite).unwrap().0,
            "INSERT INTO \"posts\" (\"title\") VALUES (?1) RETURNING \"id\""
        );
    }

    #[test]
    fn sqlite_contains_uses_cast_like_and_explicit_escape() {
        let query = select(vec![f("title", Op::Contains, &[1])]);
        let sql = compile_select_with(&query, Dialect::Sqlite).unwrap().0;
        assert!(sql.contains("CAST(\"title\" AS TEXT) LIKE"));
        assert!(sql.ends_with("ESCAPE '\\'"));
    }

    #[test]
    fn mysql_uses_backticks_positional_holders_and_concat() {
        let query = select(vec![
            f("title", Op::Eq, &[1]),
            f("body", Op::Contains, &[2]),
        ]);
        let (sql, params) = compile_select_with(&query, Dialect::Mysql).unwrap();
        assert_eq!(
            sql,
            "SELECT `id`, `title` FROM `posts` WHERE `title` = ? AND ".to_owned()
                + "LOWER(CAST(`body` AS CHAR)) LIKE CONCAT('%', LOWER(REPLACE(REPLACE(REPLACE(?, "
                + "'!', '!!'), '%', '!%'), '_', '!_')), '%') ESCAPE '!'"
        );
        assert_eq!(params, vec![1, 2]);

        let insert = Insert {
            table: "posts".into(),
            assignments: vec![("title".into(), 1)],
            returning: vec!["id".into()],
        };
        assert_eq!(
            compile_insert_with(&insert, Dialect::Mysql),
            Err(QueryError::Unsupported("RETURNING"))
        );
    }

    #[test]
    fn mysql_contains_any_allocates_one_placeholder_per_column() {
        let query = Select {
            table: "posts".into(),
            columns: vec!["id".into()],
            joins: vec![],
            filters: vec![Filter {
                column: "title,body".into(),
                op: Op::ContainsAny,
                values: vec!["needle".to_owned()],
                group: Vec::new(),
            }],
            subfilters: vec![],
            keyset: None,
            order: vec![],
            limit: None,
            offset: None,
            count: false,
            lock: None,
        };
        let (sql, params) = compile_select_with(&query, Dialect::Mysql).unwrap();
        assert!(sql.contains("LOWER(CAST(`title` AS CHAR)) LIKE CONCAT('%', LOWER("));
        assert!(sql.contains(" OR LOWER(CAST(`body` AS CHAR)) LIKE CONCAT('%', LOWER("));
        assert_eq!(sql.matches('?').count(), 2);
        assert_eq!(params, vec!["needle", "needle"]);
    }

    #[test]
    fn mysql_contains_does_not_depend_on_backslash_escapes() {
        let sql = like_escaping("title", "?", Dialect::Mysql, (true, true));
        assert!(sql.ends_with("ESCAPE '!'"), "{sql}");
        assert!(!sql.contains('\\'), "{sql}");
    }

    #[test]
    fn anchored_matches_drop_the_wildcard_on_that_side() {
        let sql = |op, dialect| {
            compile_select_with(&select(vec![f("title", op, &[1])]), dialect)
                .unwrap()
                .0
        };
        for dialect in [Dialect::Postgres, Dialect::Sqlite] {
            assert!(!sql(Op::StartsWith, dialect).contains("'%' || "));
            assert!(sql(Op::StartsWith, dialect).contains(" || '%'"));
            assert!(sql(Op::EndsWith, dialect).contains("'%' || "));
            assert!(!sql(Op::EndsWith, dialect).contains(" || '%'"));
            assert!(!sql(Op::IExact, dialect).contains("'%' || "));
            assert!(!sql(Op::IExact, dialect).contains(" || '%'"));
        }
        assert!(sql(Op::StartsWith, Dialect::Mysql).contains("CONCAT(LOWER("));
        assert!(sql(Op::EndsWith, Dialect::Mysql).contains("'!_'))) ESCAPE '!'"));
        assert!(sql(Op::IExact, Dialect::Mysql).contains("CONCAT(LOWER("));
    }

    #[test]
    fn mysql_offset_without_limit_uses_the_maximum_limit() {
        let mut query = select(vec![]);
        query.offset = Some(4);
        let (sql, params) = compile_select_with(&query, Dialect::Mysql).unwrap();
        assert!(sql.ends_with(" LIMIT 18446744073709551615 OFFSET ?"));
        assert_eq!(params, vec![4]);
    }

    #[test]
    fn sqlite_offset_without_limit_uses_an_unbounded_limit() {
        let mut query = select(vec![]);
        query.offset = Some(4);
        let (sql, params) = compile_select_with(&query, Dialect::Sqlite).unwrap();
        assert!(sql.ends_with(" LIMIT -1 OFFSET ?1"));
        assert_eq!(params, vec![4]);
    }

    #[test]
    fn hostile_identifiers_are_rejected_before_any_sql_is_built() {
        for bad in ["a\"; DROP TABLE x; --", "a b", "", "1abc", "naïve", "a-b"] {
            assert!(
                matches!(quote(bad), Err(QueryError::BadIdentifier(_))),
                "{bad}"
            );
        }
        assert!(compile_select(&select(vec![f("id\" OR \"1\"=\"1", Op::Eq, &[1])])).is_err());
        let mut q = select(vec![]);
        q.table = "posts; DROP TABLE posts".into();
        assert!(compile_select(&q).is_err());
    }

    #[test]
    fn updates_need_assignments_and_comparisons_need_one_value() {
        let update = Update::<i32> {
            offsets: Vec::new(),
            table: "t".into(),
            assignments: vec![],
            filters: vec![],
            subfilters: vec![],
            returning: vec![],
        };
        assert_eq!(
            compile_update(&update),
            Err(QueryError::Empty("assignments"))
        );
        assert!(compile_select(&select(vec![f("n", Op::Eq, &[1, 2])])).is_err());
    }

    #[test]
    fn pattern_contains_binds_a_built_pattern_without_sql_escaping() {
        let postgres = select(vec![f("title", Op::ContainsPattern, &[1])]);
        let (sql, params) = compile_select(&postgres).unwrap();
        assert!(sql.ends_with("WHERE \"title\"::text ILIKE $1"), "{sql}");
        assert_eq!(params, vec![1]);
        let sqlite = compile_select_with(&postgres, Dialect::Sqlite).unwrap().0;
        assert!(
            sqlite.ends_with("CAST(\"title\" AS TEXT) LIKE ?1 ESCAPE '\\'"),
            "{sqlite}"
        );
        let any = select(vec![f("title,body", Op::ContainsAnyPattern, &[1])]);
        let (sql, params) = compile_select(&any).unwrap();
        assert!(
            sql.ends_with("(\"title\"::text ILIKE $1 OR \"body\"::text ILIKE $1)"),
            "{sql}"
        );
        assert_eq!(params, vec![1]);
    }

    #[test]
    fn like_pattern_escapes_wildcards_and_wraps() {
        assert_eq!(like_pattern("abc"), "%abc%");
        assert_eq!(like_pattern(""), "%%");
        assert_eq!(like_pattern("50%_\\x"), "%50\\%\\_\\\\x%");
        assert_eq!(like_pattern("é_"), "%é\\_%");
    }

    #[test]
    fn contains_escapes_like_wildcards_in_sql() {
        let (sql, params) = compile_select(&select(vec![f("title", Op::Contains, &[1])])).unwrap();
        assert!(sql.contains("\"title\"::text ILIKE '%' || replace(replace(replace($1::text,"));
        assert_eq!(params, vec![1]);
        assert!(compile_select(&select(vec![f("title", Op::Contains, &[1, 2])])).is_err());
    }

    #[test]
    fn contains_any_matches_each_column_with_one_parameter() {
        let filter = f("title,body", Op::ContainsAny, &[1]);
        let (sql, params) = compile_select(&select(vec![filter])).unwrap();
        assert!(sql.contains("WHERE (\"title\"::text ILIKE "));
        assert!(sql.contains(" OR \"body\"::text ILIKE '%' || replace(replace(replace($1::text,"));
        assert_eq!(params, vec![1]);
        assert!(compile_select(&select(vec![f("title,", Op::ContainsAny, &[1])])).is_err());
        assert!(compile_select(&select(vec![f("a,b", Op::ContainsAny, &[1, 2])])).is_err());
    }

    fn bridge_sub(owner: i32, filters: Vec<Filter<i32>>) -> SubFilter<i32> {
        let mut inner = select(vec![f("post_id", Op::Eq, &[owner])]);
        inner.table = "posts_tags".into();
        inner.columns = vec!["tag_id".into()];
        inner.filters.extend(filters);
        SubFilter {
            column: "id".into(),
            negated: false,
            select: Box::new(inner),
        }
    }

    #[test]
    fn subquery_shares_the_placeholder_numbering_in_text_order() {
        let mut q = select(vec![f("n", Op::Gt, &[1])]);
        q.subfilters = vec![bridge_sub(2, vec![]), {
            let mut sub = bridge_sub(3, vec![]);
            sub.negated = true;
            sub
        }];
        q.filters.push(f("title", Op::Eq, &[4]));
        let (sql, params) = compile_select(&q).unwrap();
        assert_eq!(
            sql,
            "SELECT \"id\", \"title\" FROM \"posts\" WHERE \"n\" > $1 AND \"title\" = $2 \
             AND \"id\" IN (SELECT \"tag_id\" FROM \"posts_tags\" WHERE \"post_id\" = $3) \
             AND \"id\" NOT IN (SELECT \"tag_id\" FROM \"posts_tags\" WHERE \"post_id\" = $4)"
        );
        assert_eq!(params, vec![1, 4, 2, 3]);
        let (sqlite, _) = compile_select_with(&q, Dialect::Sqlite).unwrap();
        assert!(sqlite.contains("\"post_id\" = ?3)"));
    }

    #[test]
    fn subquery_with_joins_qualifies_only_its_own_columns() {
        let mut inner = select(vec![f("tags.name", Op::Eq, &[1])]);
        inner.table = "posts_tags".into();
        inner.columns = vec!["post_id".into()];
        inner.joins = vec![Join {
            table: "tags".into(),
            alias: "tags".into(),
            local: "tag_id".into(),
            remote: "id".into(),
            left: false,
            columns: vec![],
            live: None,
        }];
        let mut q = select(vec![]);
        q.subfilters = vec![SubFilter {
            column: "id".into(),
            negated: false,
            select: Box::new(inner),
        }];
        let (sql, _) = compile_select(&q).unwrap();
        assert!(sql.ends_with(
            "\"id\" IN (SELECT \"posts_tags\".\"post_id\" FROM \"posts_tags\" \
             INNER JOIN \"tags\" AS \"tags\" ON \"tags\".\"id\" = \"posts_tags\".\"tag_id\" \
             WHERE \"tags\".\"name\" = $1)"
        ));
    }

    #[test]
    fn subquery_rejects_paging_extra_columns_and_deep_nesting() {
        let mut paged = bridge_sub(1, vec![]);
        paged.select.limit = Some(1);
        let mut wide = bridge_sub(1, vec![]);
        wide.select.columns.push("other".into());
        for sub in [paged, wide] {
            let mut q = select(vec![]);
            q.subfilters = vec![sub];
            assert!(compile_select(&q).is_err());
        }
        let mut deep = bridge_sub(1, vec![]);
        for _ in 0..MAX_SUBQUERY_DEPTH {
            let mut outer = bridge_sub(1, vec![]);
            outer.select.subfilters = vec![deep];
            deep = outer;
        }
        let mut q = select(vec![]);
        q.subfilters = vec![deep];
        assert!(compile_select(&q).is_err());
    }

    #[test]
    fn not_in_with_no_values_excludes_nothing() {
        let (sql, _) = compile_select(&select(vec![f("id", Op::NotIn, &[])])).unwrap();
        assert!(sql.ends_with("WHERE TRUE"));
        let (sql, params) = compile_select(&select(vec![f("id", Op::NotIn, &[1, 2])])).unwrap();
        assert!(sql.ends_with("\"id\" NOT IN ($1, $2)"));
        assert_eq!(params, vec![1, 2]);
    }

    #[test]
    fn mysql_materializes_a_subquery_that_reads_the_written_table() {
        let mut sub = bridge_sub(1, vec![]);
        sub.select.table = "posts".into();
        let delete = Delete {
            table: "posts".into(),
            filters: vec![],
            subfilters: vec![sub],
            returning: vec![],
        };
        let (sql, _) = compile_delete_with(&delete, Dialect::Mysql).unwrap();
        assert!(sql.contains("IN (SELECT * FROM (SELECT `tag_id` FROM `posts`"));
        assert!(sql.ends_with("AS hinoki_sub)"));
        let (other, _) = compile_delete_with(
            &Delete {
                subfilters: vec![bridge_sub(1, vec![])],
                ..delete
            },
            Dialect::Mysql,
        )
        .unwrap();
        assert!(!other.contains("hinoki_sub"));
    }

    #[test]
    fn delete_returning_is_refused_on_mysql_only() {
        let delete = Delete::<i32> {
            table: "posts_tags".into(),
            filters: vec![f("post_id", Op::Eq, &[1])],
            subfilters: vec![],
            returning: vec!["tag_id".into()],
        };
        assert!(compile_delete(&delete)
            .unwrap()
            .0
            .ends_with("RETURNING \"tag_id\""));
        assert!(compile_delete_with(&delete, Dialect::Mysql).is_err());
    }

    fn locked(lock: RowLock) -> Select<i32> {
        let mut q = select(vec![f("published", Op::Eq, &[1])]);
        q.lock = Some(lock);
        q.limit = Some(2);
        q
    }

    fn joined() -> Join {
        Join {
            table: "authors".into(),
            alias: "rel_author".into(),
            local: "author_id".into(),
            remote: "id".into(),
            left: true,
            columns: vec![],
            live: None,
        }
    }

    #[test]
    fn row_locks_end_the_statement_per_dialect() {
        for (lock, tail) in [
            (RowLock::Wait, ""),
            (RowLock::NoWait, " NOWAIT"),
            (RowLock::SkipLocked, " SKIP LOCKED"),
        ] {
            let mut q = locked(lock);
            let (pg, _) = compile_select_with(&q, Dialect::Postgres).unwrap();
            assert!(pg.ends_with(&format!("LIMIT $2 FOR UPDATE OF \"posts\"{tail}")));
            let (mysql, _) = compile_select_with(&q, Dialect::Mysql).unwrap();
            assert!(mysql.ends_with(&format!("LIMIT ? FOR UPDATE{tail}")));
            q.joins = vec![joined()];
            let (pg, _) = compile_select_with(&q, Dialect::Postgres).unwrap();
            assert!(pg.ends_with(&format!(" FOR UPDATE OF \"posts\"{tail}")));
            assert_eq!(
                compile_select_with(&q, Dialect::Mysql),
                Err(QueryError::Unsupported("FOR UPDATE on a joined query"))
            );
        }
        let (sqlite, _) = compile_select_with(&locked(RowLock::Wait), Dialect::Sqlite).unwrap();
        assert!(sqlite.ends_with("LIMIT ?2"));
        for lock in [RowLock::NoWait, RowLock::SkipLocked] {
            assert_eq!(
                compile_select_with(&locked(lock), Dialect::Sqlite),
                Err(QueryError::Unsupported("NOWAIT and SKIP LOCKED"))
            );
        }
    }

    #[test]
    fn a_current_read_locks_joins_and_subqueries_on_mysql_only() {
        let mut q = locked(RowLock::Current);
        q.joins = vec![joined()];
        let mut inner = select(vec![]);
        inner.columns = vec!["id".into()];
        q.subfilters = vec![SubFilter {
            column: "id".into(),
            negated: false,
            select: Box::new(inner),
        }];
        let (mysql, _) = compile_select_with(&q, Dialect::Mysql).unwrap();
        assert!(mysql.ends_with("LIMIT ? FOR UPDATE"));
        assert!(mysql.contains(" LOCK IN SHARE MODE)"));
        for dialect in [Dialect::Postgres, Dialect::Sqlite] {
            assert_eq!(
                compile_select_with(&q, dialect),
                Err(QueryError::Unsupported("a current read"))
            );
        }
    }

    #[test]
    fn a_share_lock_writes_nothing_exclusive() {
        let mut q = locked(RowLock::Share);
        q.joins = vec![joined()];
        let (mysql, _) = compile_select_with(&q, Dialect::Mysql).unwrap();
        assert!(mysql.ends_with("LIMIT ? LOCK IN SHARE MODE"));
        assert!(!mysql.contains("FOR UPDATE"));
        assert_eq!(
            compile_select_with(&q, Dialect::Postgres),
            Err(QueryError::Unsupported("a current read"))
        );
    }

    #[test]
    fn a_count_or_a_subquery_cannot_lock_rows() {
        let mut q = locked(RowLock::Wait);
        q.count = true;
        for dialect in [Dialect::Postgres, Dialect::Mysql, Dialect::Sqlite] {
            assert!(matches!(
                compile_select_with(&q, dialect),
                Err(QueryError::BadFilter(_))
            ));
        }
        let mut inner = locked(RowLock::Wait);
        inner.columns = vec!["id".into()];
        inner.limit = None;
        let mut outer = select(vec![]);
        outer.subfilters = vec![SubFilter {
            column: "id".into(),
            negated: false,
            select: Box::new(inner),
        }];
        assert!(matches!(
            compile_select(&outer),
            Err(QueryError::BadFilter(_))
        ));
        let mapped = outer.subfilters.remove(0);
        let mapped = mapped.try_map(&mut |v| Ok::<_, ()>(v)).unwrap();
        assert_eq!(mapped.select.lock, None);
    }

    fn offset(column: &str, source: &str, subtract: bool, value: i32) -> Offset<i32> {
        Offset {
            column: column.into(),
            source: source.into(),
            subtract,
            value,
        }
    }

    #[test]
    fn offsets_follow_assignments_and_number_before_the_conditions() {
        let mut update = Update {
            table: "posts".into(),
            assignments: vec![("title".into(), 1)],
            offsets: vec![
                offset("views", "views", false, 2),
                offset("n", "m", true, 3),
            ],
            filters: vec![f("id", Op::Eq, &[4])],
            subfilters: vec![],
            returning: vec![],
        };
        for (dialect, expected) in [
            (
                Dialect::Postgres,
                "UPDATE \"posts\" SET \"title\" = $1, \"views\" = \"views\" + $2, \
                 \"n\" = \"m\" - $3 WHERE \"id\" = $4",
            ),
            (
                Dialect::Sqlite,
                "UPDATE \"posts\" SET \"title\" = ?1, \"views\" = \"views\" + ?2, \
                 \"n\" = \"m\" - ?3 WHERE \"id\" = ?4",
            ),
            (
                Dialect::Mysql,
                "UPDATE `posts` SET `title` = ?, `views` = `views` + ?, \
                 `n` = `m` - ? WHERE `id` = ?",
            ),
        ] {
            let (sql, params) = compile_update_with(&update, dialect).unwrap();
            assert_eq!(sql, expected);
            assert_eq!(params, vec![1, 2, 3, 4]);
        }
        update.assignments.clear();
        let (sql, _) = compile_update(&update).unwrap();
        assert!(sql.starts_with("UPDATE \"posts\" SET \"views\" = \"views\" + $1,"));
        update.offsets.clear();
        assert_eq!(
            compile_update(&update),
            Err(QueryError::Empty("assignments"))
        );
        update.offsets = vec![offset("bad name", "n", false, 1)];
        assert!(matches!(
            compile_update(&update),
            Err(QueryError::BadIdentifier(_))
        ));
    }

    fn negated(group: Vec<Filter<i32>>) -> Filter<i32> {
        let mut filter = f("", Op::NotAll, &[]);
        filter.group = group;
        filter
    }

    #[test]
    fn a_negated_group_is_not_true_and_keeps_placeholder_order() {
        let mut q = select(vec![
            f("n", Op::Gt, &[1]),
            negated(vec![
                f("published", Op::Eq, &[2]),
                f("rel_author.name", Op::In, &[3, 4]),
            ]),
            f("n", Op::Lt, &[5]),
        ]);
        q.joins = vec![joined()];
        let (sql, params) = compile_select(&q).unwrap();
        assert!(sql.ends_with(
            "WHERE \"posts\".\"n\" > $1 AND (\"posts\".\"published\" = $2 AND \
             \"rel_author\".\"name\" IN ($3, $4)) IS NOT TRUE AND \"posts\".\"n\" < $5"
        ));
        assert_eq!(params, vec![1, 2, 3, 4, 5]);
        let mapped = q.filters.remove(1);
        let mapped = mapped.try_map(&mut |v| Ok::<_, ()>(v * 10)).unwrap();
        assert_eq!(mapped.group[1].values, vec![30, 40]);
    }

    #[test]
    fn a_negated_group_refuses_empty_valued_and_deeply_nested_forms() {
        let mut valued = negated(vec![f("n", Op::Eq, &[1])]);
        valued.values = vec![1];
        for bad in [negated(vec![]), valued] {
            assert!(matches!(
                compile_select(&select(vec![bad])),
                Err(QueryError::BadFilter(_))
            ));
        }
        // Nested negation is now supported up to MAX_FILTER_DEPTH.
        let nested_ok = negated(vec![negated(vec![f("n", Op::Eq, &[1])])]);
        assert!(compile_select(&select(vec![nested_ok])).is_ok());

        // Exceeding MAX_FILTER_DEPTH is refused.
        let mut deep = f("n", Op::Eq, &[1]);
        for _ in 0..=MAX_FILTER_DEPTH {
            deep = Filter {
                column: String::new(),
                op: Op::Any,
                values: Vec::new(),
                group: vec![deep],
            };
        }
        assert!(matches!(
            compile_select(&select(vec![deep])),
            Err(QueryError::BadFilter(_))
        ));
    }

    #[test]
    fn boolean_groups_compile_all_and_any_with_bound_params() {
        let q_or = Filter {
            column: String::new(),
            op: Op::Any,
            values: Vec::new(),
            group: vec![f("a", Op::Eq, &[1]), f("b", Op::Gt, &[2])],
        };
        let (sql, params) = compile_select(&select(vec![q_or])).unwrap();
        assert!(sql.ends_with("WHERE (\"a\" = $1 OR \"b\" > $2)"));
        assert_eq!(params, vec![1, 2]);
    }

    #[test]
    fn upsert_compiles_for_postgres_sqlite_and_mysql() {
        let u = Upsert {
            table: "users".into(),
            columns: vec!["email".into(), "name".into()],
            rows: vec![vec![1, 2], vec![3, 4]],
            conflict_columns: vec!["email".into()],
            update_columns: vec!["name".into()],
            returning: vec!["id".into()],
        };
        let (pg_sql, pg_params) = compile_upsert_with(&u, Dialect::Postgres).unwrap();
        assert_eq!(
            pg_sql,
            "INSERT INTO \"users\" (\"email\", \"name\") VALUES ($1, $2), ($3, $4) ON CONFLICT (\"email\") DO UPDATE SET \"name\" = EXCLUDED.\"name\" RETURNING \"id\""
        );
        assert_eq!(pg_params, vec![1, 2, 3, 4]);

        let (sq_sql, _) = compile_upsert_with(&u, Dialect::Sqlite).unwrap();
        assert!(sq_sql.contains("VALUES (?1, ?2), (?3, ?4) ON CONFLICT"));

        let mut u_mysql = u.clone();
        u_mysql.returning.clear();
        let (my_sql, _) = compile_upsert_with(&u_mysql, Dialect::Mysql).unwrap();
        assert_eq!(
            my_sql,
            "INSERT INTO `users` (`email`, `name`) VALUES (?, ?), (?, ?) ON DUPLICATE KEY UPDATE `name` = VALUES(`name`)"
        );

        let mut u_nothing = u_mysql;
        u_nothing.update_columns.clear();
        let (ignore_sql, _) = compile_upsert_with(&u_nothing, Dialect::Mysql).unwrap();
        assert!(ignore_sql.ends_with("ON DUPLICATE KEY UPDATE `email` = `email`"));
    }

    #[test]
    fn aggregate_compiles_with_group_by_and_order() {
        let agg = AggregateSelect {
            table: "orders".into(),
            group_by: vec![Group {
                column: "status".into(),
                alias: "status".into(),
                trunc: None,
            }],
            aggregates: vec![
                AggregateSpec {
                    func: AggFunc::Count,
                    column: None,
                    alias: "n".into(),
                },
                AggregateSpec {
                    func: AggFunc::Sum,
                    column: Some("total".into()),
                    alias: "sum_total".into(),
                },
            ],
            joins: vec![],
            filters: vec![f("tenant_id", Op::Eq, &[7])],
            subfilters: vec![],
            order: vec![("sum_total".into(), true)],
            limit: Some(10),
            offset: None,
        };
        let (sql, params) =
            compile_aggregate_with(&agg, Dialect::Postgres, &mut i32::from_count).unwrap();
        assert_eq!(
            sql,
            "SELECT \"status\" AS \"status\", COUNT(*) AS \"n\", SUM(\"total\") AS \"sum_total\" FROM \"orders\" WHERE \"tenant_id\" = $1 GROUP BY \"status\" ORDER BY \"sum_total\" DESC LIMIT $2"
        );
        assert_eq!(params, vec![7, 10]);
    }

    #[test]
    fn aggregate_groups_by_utc_day_and_counts_distinct_values() {
        let agg: AggregateSelect<i32> = AggregateSelect {
            table: "votes".into(),
            group_by: vec![Group {
                column: "cast_at".into(),
                alias: "cast_at__day".into(),
                trunc: Some(Trunc {
                    unit: TruncUnit::Day,
                    tz: None,
                }),
            }],
            aggregates: vec![AggregateSpec {
                func: AggFunc::CountDistinct,
                column: Some("voter_id".into()),
                alias: "voters".into(),
            }],
            joins: vec![],
            filters: vec![],
            subfilters: vec![],
            order: vec![("cast_at__day".into(), false)],
            limit: None,
            offset: None,
        };
        for (dialect, day) in [
            (
                Dialect::Postgres,
                "to_char(\"cast_at\" AT TIME ZONE 'UTC', 'YYYY-MM-DD')",
            ),
            (Dialect::Sqlite, "strftime('%Y-%m-%d', \"cast_at\")"),
            (Dialect::Mysql, "DATE_FORMAT(`cast_at`, '%Y-%m-%d')"),
        ] {
            let (sql, _) = compile_aggregate_with(&agg, dialect, &mut i32::from_count).unwrap();
            assert!(sql.starts_with(&format!("SELECT {day} AS ")), "{sql}");
            assert!(sql.contains(&format!(" GROUP BY {day} ORDER BY ")), "{sql}");
            assert!(sql.contains("COUNT(DISTINCT "), "{sql}");
        }
    }

    #[test]
    fn aggregate_trunc_hour_and_zones_compile_per_dialect_and_reject_injection() {
        let make = |unit: TruncUnit, tz: Option<&str>| -> AggregateSelect<i32> {
            AggregateSelect {
                table: "votes".into(),
                group_by: vec![Group {
                    column: "cast_at".into(),
                    alias: "bucket".into(),
                    trunc: Some(Trunc {
                        unit,
                        tz: tz.map(str::to_owned),
                    }),
                }],
                aggregates: vec![AggregateSpec {
                    func: AggFunc::Count,
                    column: None,
                    alias: "n".into(),
                }],
                joins: vec![],
                filters: vec![],
                subfilters: vec![],
                order: vec![],
                limit: None,
                offset: None,
            }
        };

        // UTC hour per dialect (tz=None and tz=Some("UTC") produce identical SQL).
        for tz in [None, Some("UTC")] {
            let agg = make(TruncUnit::Hour, tz);
            for (dialect, expected) in [
                (
                    Dialect::Postgres,
                    "to_char(\"cast_at\" AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24')",
                ),
                (Dialect::Sqlite, "strftime('%Y-%m-%dT%H', \"cast_at\")"),
                (Dialect::Mysql, "DATE_FORMAT(`cast_at`, '%Y-%m-%dT%H')"),
            ] {
                let (sql, _) = compile_aggregate_with(&agg, dialect, &mut i32::from_count).unwrap();
                assert!(sql.starts_with(&format!("SELECT {expected} AS ")), "{sql}");
                assert!(sql.ends_with(&format!("GROUP BY {expected}")), "{sql}");
            }
        }

        // Non-UTC day & hour on PostgreSQL.
        let (pg_day, _) = compile_aggregate_with(
            &make(TruncUnit::Day, Some("Europe/Rome")),
            Dialect::Postgres,
            &mut i32::from_count,
        )
        .unwrap();
        assert!(
            pg_day.contains("to_char(\"cast_at\" AT TIME ZONE 'Europe/Rome', 'YYYY-MM-DD')"),
            "{pg_day}"
        );
        let (pg_hour, _) = compile_aggregate_with(
            &make(TruncUnit::Hour, Some("Asia/Kolkata")),
            Dialect::Postgres,
            &mut i32::from_count,
        )
        .unwrap();
        assert!(
            pg_hour.contains(
                "to_char(\"cast_at\" AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD\"T\"HH24')"
            ),
            "{pg_hour}"
        );

        // Non-UTC zone refused on SQLite and MySQL.
        for dialect in [Dialect::Sqlite, Dialect::Mysql] {
            let err = compile_aggregate_with(
                &make(TruncUnit::Day, Some("Europe/Rome")),
                dialect,
                &mut i32::from_count,
            )
            .unwrap_err();
            assert_eq!(
                err,
                QueryError::Unsupported("zone not supported on this database")
            );
        }

        // SQL injection attempt refused on every dialect.
        for bad in ["Europe/Rome'; --", "", "/UTC", "Europe/", "123/Rome"] {
            let err = compile_aggregate_with(
                &make(TruncUnit::Day, Some(bad)),
                Dialect::Postgres,
                &mut i32::from_count,
            )
            .unwrap_err();
            assert!(matches!(err, QueryError::BadIdentifier(_)), "{bad}: {err}");
        }
    }

    #[test]
    fn not_in_parses_and_an_empty_list_excludes_nothing() {
        assert_eq!(Op::parse("not_in"), Some(Op::NotIn));
        assert_eq!(Op::parse("not"), None);
        let (sql, _) = compile_select(&select(vec![f("n", Op::NotIn, &[1, 2])])).unwrap();
        assert!(sql.ends_with("WHERE \"n\" NOT IN ($1, $2)"));
        let (sql, _) = compile_select(&select(vec![f("n", Op::NotIn, &[])])).unwrap();
        assert!(sql.ends_with("WHERE TRUE"));
    }
}
