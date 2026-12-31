//! MySQL connection leasing and value conversion.

use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};
use std::time::Duration;

use mysql_async::{
    prelude::Queryable, Conn, Opts, OptsBuilder, Params, Pool, PoolConstraints, PoolOpts,
};
use tokio::sync::{OwnedSemaphorePermit, Semaphore};

use crate::error::{lease_released, DbError, ErrorKind};
use crate::value::Value;
use crate::{Row, RowSet};

struct Inner {
    pool: Mutex<Option<Pool>>,
    metrics: Arc<mysql_async::Metrics>,
    permits: Arc<Semaphore>,
    closed: AtomicBool,
    wait: Duration,
}

#[derive(Clone)]
pub(crate) struct MysqlPool(Arc<Inner>);

pub(crate) struct MysqlLease {
    conn: Option<Conn>,
    transactional: bool,
    _permit: OwnedSemaphorePermit,
    interrupted: Arc<AtomicBool>,
}

struct Flight {
    interrupted: Arc<AtomicBool>,
    armed: bool,
}

impl Drop for Flight {
    fn drop(&mut self) {
        if self.armed {
            self.interrupted.store(true, Ordering::Release);
        }
    }
}

impl Flight {
    /// ERR packets carry no status flags. Probe the same session after a
    /// statement error (including 1205, whose rollback scope is configurable).
    /// Keep the flight armed through the probe so cancellation fails closed.
    async fn settle_statement<T>(
        &mut self,
        result: &Result<T, mysql_async::Error>,
        conn: &mut Conn,
        transactional: bool,
    ) -> Result<(), DbError> {
        use mysql_async::{consts::StatusFlags, Error};
        if !transactional {
            self.settle(result);
            return Ok(());
        }
        if let Err(err) = result {
            if !matches!(err, Error::Server(server) if server.code != 1213)
                || conn.query_drop("DO 0").await.is_err()
            {
                return Ok(()); // armed: discard the connection, preserve the original error
            }
        }
        self.armed = !conn.last_ok_packet().is_some_and(|ok| {
            ok.status_flags()
                .contains(StatusFlags::SERVER_STATUS_IN_TRANS)
        });
        if self.armed && result.is_ok() {
            return Err(DbError::new(
                ErrorKind::Other,
                "server ended the transaction",
            ));
        }
        Ok(())
    }

    /// A request that ended with an error from the server is finished, and the
    /// connection stays usable (a duplicate key does not abort the transaction);
    /// any other outcome leaves the connection unusable.
    fn settle<T>(&mut self, result: &Result<T, mysql_async::Error>) {
        self.armed = matches!(result, Err(e) if !matches!(e, mysql_async::Error::Server(_)));
    }
}

/// The URL with `require_ssl=true` unless the caller chose a value. A
/// `#fragment` ends the URL, so the option goes before it.
fn require_ssl(url: &str) -> String {
    let url = url.split_once('#').map_or(url, |(base, _)| base);
    let query = url.split_once('?').map_or("", |(_, query)| query);
    if query
        .split('&')
        .any(|option| option.starts_with("require_ssl="))
    {
        return url.to_owned();
    }
    let separator = if url.contains('?') { '&' } else { '?' };
    format!("{url}{separator}require_ssl=true")
}

impl MysqlPool {
    pub(crate) fn connect(url: &str, max_size: usize, wait: Duration) -> Result<Self, DbError> {
        if max_size == 0 {
            return Err(DbError::new(
                ErrorKind::Connect,
                "pool size must be positive",
            ));
        }
        if !url.starts_with("mysql://") {
            return Err(DbError::new(
                ErrorKind::Connect,
                "invalid MySQL database URL",
            ));
        }
        let url = require_ssl(url);
        let opts = Opts::from_url(&url)
            .map_err(|_| DbError::new(ErrorKind::Connect, "invalid MySQL database URL"))?;
        let constraints = PoolConstraints::new(0, max_size)
            .ok_or_else(|| DbError::new(ErrorKind::Connect, "invalid pool size"))?;
        // mysql_async only retains idle connections when the idle TTL is
        // enabled; keep them bounded and periodically expire them.
        let pool_opts = PoolOpts::default()
            .with_constraints(constraints)
            .with_inactive_connection_ttl(Duration::from_secs(60))
            .with_ttl_check_interval(Duration::from_secs(30));
        let opts: Opts = OptsBuilder::from_opts(opts)
            .pool_opts(pool_opts)
            // Hinoki locks a row and then expects to read it as committed now.
            // MariaDB 11.6 and later turn that into an error by default; the
            // versioned comment leaves other servers as they are.
            .setup(vec![
                "SET SESSION sql_mode=@@sql_mode /*M!110602 , innodb_snapshot_isolation=OFF */",
            ])
            // Conditional writes depend on changed rows, even for custom URLs.
            .client_found_rows(false)
            .stmt_cache_size(Some(128))
            .into();
        // mysql_async builds its TLS configuration from the process default.
        hinoki_tls::install();
        let pool = Pool::new(opts);
        let metrics = pool.metrics();
        Ok(Self(Arc::new(Inner {
            pool: Mutex::new(Some(pool)),
            metrics,
            permits: Arc::new(Semaphore::new(max_size)),
            closed: AtomicBool::new(false),
            wait,
        })))
    }

    pub(crate) async fn acquire(&self) -> Result<MysqlLease, DbError> {
        if self.0.closed.load(Ordering::Acquire) {
            return Err(DbError::new(ErrorKind::Connect, "database pool is closed"));
        }
        let permit = tokio::time::timeout(self.0.wait, self.0.permits.clone().acquire_owned())
            .await
            .map_err(|_| {
                DbError::new(
                    ErrorKind::Pool,
                    "timed out waiting for a database connection",
                )
            })?
            .map_err(|_| DbError::new(ErrorKind::Connect, "database pool is closed"))?;
        let pool = self
            .0
            .pool
            .lock()
            .map_err(|_| DbError::new(ErrorKind::Connect, "database pool is unavailable"))?
            .as_ref()
            .cloned()
            .ok_or_else(|| DbError::new(ErrorKind::Connect, "database pool is closed"))?;
        let conn = tokio::time::timeout(self.0.wait, pool.get_conn())
            .await
            .map_err(|_| {
                DbError::new(
                    ErrorKind::Pool,
                    "timed out waiting for a database connection",
                )
            })?
            .map_err(|e| error(&e, ErrorKind::Connect))?;
        Ok(MysqlLease {
            conn: Some(conn),
            transactional: false,
            _permit: permit,
            interrupted: Arc::new(AtomicBool::new(false)),
        })
    }

    pub(crate) fn close(&self) {
        self.0.closed.store(true, Ordering::Release);
        self.0.permits.close();
        let pool = self.0.pool.lock().ok().and_then(|mut pool| pool.take());
        if let Some(pool) = pool {
            if let Ok(runtime) = tokio::runtime::Handle::try_current() {
                runtime.spawn(async move {
                    let _ = pool.disconnect().await;
                });
            }
        }
    }

    pub(crate) fn status(&self) -> (usize, usize) {
        (
            self.0.metrics.connection_count.load(Ordering::Relaxed),
            self.0.metrics.connections_in_pool.load(Ordering::Relaxed),
        )
    }
}

impl MysqlLease {
    pub(crate) async fn begin(&mut self) -> Result<(), DbError> {
        self.batch("START TRANSACTION").await?;
        self.transactional = true;
        Ok(())
    }

    pub(crate) fn allow_migration_ddl(&mut self) {
        // The migration lock is session-scoped across implicit DDL commits.
        self.transactional = false;
    }

    pub(crate) async fn batch(&mut self, sql: &str) -> Result<(), DbError> {
        if self.interrupted.load(Ordering::Acquire) {
            return Err(DbError::new(
                ErrorKind::Other,
                "database request was interrupted",
            ));
        }
        let conn = self.conn.as_mut().ok_or_else(lease_released)?;
        let mut flight = Flight {
            interrupted: self.interrupted.clone(),
            armed: true,
        };
        let result = conn.query_drop(sql).await;
        flight.settle(&result);
        result.map_err(|e| error(&e, ErrorKind::Other))?;
        Ok(())
    }

    pub(crate) async fn fetch(&mut self, sql: &str, values: &[Value]) -> Result<Vec<Row>, DbError> {
        if self.interrupted.load(Ordering::Acquire) {
            return Err(DbError::new(
                ErrorKind::Other,
                "database request was interrupted",
            ));
        }
        let params = params(values)?;
        let conn = self.conn.as_mut().ok_or_else(lease_released)?;
        let mut flight = Flight {
            interrupted: self.interrupted.clone(),
            armed: true,
        };
        let res = async {
            let result = conn.exec_iter(sql, params).await?;
            let decoded: Vec<Result<Row, DbError>> =
                result.map_and_drop(|row| decode(&row)).await?;
            Ok::<_, mysql_async::Error>(decoded)
        }
        .await;
        flight
            .settle_statement(&res, conn, self.transactional)
            .await?;
        res.map_err(|e| error(&e, ErrorKind::Other))?
            .into_iter()
            .collect()
    }

    pub(crate) async fn fetch_set(
        &mut self,
        sql: &str,
        values: &[Value],
    ) -> Result<RowSet, DbError> {
        if self.interrupted.load(Ordering::Acquire) {
            return Err(DbError::new(
                ErrorKind::Other,
                "database request was interrupted",
            ));
        }
        let params = params(values)?;
        let conn = self.conn.as_mut().ok_or_else(lease_released)?;
        let mut flight = Flight {
            interrupted: self.interrupted.clone(),
            armed: true,
        };
        let res = async {
            let result = conn.exec_iter(sql, params).await?;
            let columns: Arc<[String]> = result
                .columns_ref()
                .iter()
                .map(|c| c.name_str().into_owned())
                .collect();
            let rows: Vec<Result<Vec<Value>, DbError>> =
                result.map_and_drop(|row| decode_values(&row)).await?;
            Ok::<_, mysql_async::Error>((columns, rows))
        }
        .await;
        flight
            .settle_statement(&res, conn, self.transactional)
            .await?;
        let (columns, rows) = res.map_err(|e| error(&e, ErrorKind::Other))?;
        let rows = rows.into_iter().collect::<Result<Vec<_>, _>>()?;
        Ok(RowSet { columns, rows })
    }

    pub(crate) async fn execute(&mut self, sql: &str, values: &[Value]) -> Result<u64, DbError> {
        if self.interrupted.load(Ordering::Acquire) {
            return Err(DbError::new(
                ErrorKind::Other,
                "database request was interrupted",
            ));
        }
        let params = params(values)?;
        let conn = self.conn.as_mut().ok_or_else(lease_released)?;
        let mut flight = Flight {
            interrupted: self.interrupted.clone(),
            armed: true,
        };
        // MySQL does not accept SAVEPOINT, ROLLBACK TO and RELEASE in the
        // prepared-statement protocol; a statement without values has no
        // reason to be prepared.
        let result = if values.is_empty() {
            conn.query_drop(sql).await
        } else {
            conn.exec_drop(sql, params).await
        };
        flight
            .settle_statement(&result, conn, self.transactional)
            .await?;
        result.map_err(|e| error(&e, ErrorKind::Other))?;
        Ok(conn.affected_rows())
    }

    /// Execute a statement and return the `last_insert_id` of its OK packet;
    /// `None` when it is 0 (`LAST_INSERT_ID(expr)` was not evaluated).
    pub(crate) async fn exec_last_insert_id(
        &mut self,
        sql: &str,
        values: &[Value],
    ) -> Result<Option<i64>, DbError> {
        if self.interrupted.load(Ordering::Acquire) {
            return Err(DbError::new(
                ErrorKind::Other,
                "database request was interrupted",
            ));
        }
        let mut flight = Flight {
            interrupted: self.interrupted.clone(),
            armed: true,
        };
        let params = params(values)?;
        let conn = self.conn.as_mut().expect("lease already released");
        let result = conn.exec_drop(sql, params).await;
        flight.settle(&result);
        result.map_err(|e| error(&e, ErrorKind::Other))?;
        match conn.last_insert_id() {
            None | Some(0) => Ok(None),
            Some(id) => i64::try_from(id).map(Some).map_err(|_| {
                DbError::new(ErrorKind::Type, "integer exceeds Hinoki's 64-bit range")
            }),
        }
    }

    /// Whether a request was interrupted mid-flight; dropping the lease then
    /// disconnects, which rolls back any open transaction on the server.
    pub(crate) fn is_interrupted(&self) -> bool {
        self.interrupted.load(Ordering::Acquire)
    }

    pub(crate) fn release(mut self) {
        self.conn.take();
    }

    pub(crate) fn abandon(&mut self) {
        self.interrupted.store(true, Ordering::Release);
        self.disconnect();
    }

    fn disconnect(&mut self) {
        if let Some(conn) = self.conn.take() {
            if let Ok(runtime) = tokio::runtime::Handle::try_current() {
                runtime.spawn(async move {
                    let _ = conn.disconnect().await;
                });
            }
        }
    }
}

impl Drop for MysqlLease {
    fn drop(&mut self) {
        if self.interrupted.load(Ordering::Acquire) {
            self.disconnect();
        }
    }
}

fn params(values: &[Value]) -> Result<Params, DbError> {
    values
        .iter()
        .map(|value| match value {
            Value::Null => Ok(mysql_async::Value::NULL),
            Value::Bool(value) => Ok(mysql_async::Value::Int(i64::from(*value))),
            Value::Int(value) => Ok(mysql_async::Value::Int(*value)),
            Value::Float(value) => Ok(mysql_async::Value::Double(*value)),
            Value::Text(value) => Ok(mysql_async::Value::Bytes(value.as_bytes().to_vec())),
            Value::Bytes(value) => Ok(mysql_async::Value::Bytes(value.clone())),
            Value::Uuid(value) => Ok(mysql_async::Value::Bytes(value.as_bytes().to_vec())),
            Value::Timestamp(value) => {
                let value = value.to_offset(time::UtcOffset::UTC);
                let year = u16::try_from(value.year()).map_err(|_| {
                    DbError::new(ErrorKind::Type, "timestamp year is outside 0-65535")
                })?;
                Ok(mysql_async::Value::Date(
                    year,
                    u8::from(value.month()),
                    value.day(),
                    value.hour(),
                    value.minute(),
                    value.second(),
                    value.microsecond(),
                ))
            }
            Value::Json(value) => serde_json::to_vec(value)
                .map(mysql_async::Value::Bytes)
                .map_err(|_| DbError::new(ErrorKind::Type, "could not encode JSON parameter")),
        })
        .collect::<Result<Vec<_>, _>>()
        .map(Params::Positional)
}

fn decode_values(row: &mysql_async::Row) -> Result<Vec<Value>, DbError> {
    row.columns_ref()
        .iter()
        .enumerate()
        .map(|(index, column)| {
            let value = row
                .as_ref(index)
                .ok_or_else(|| DbError::new(ErrorKind::Type, "could not decode a MySQL column"))?;
            decode_cell(
                value,
                column.column_type(),
                column.character_set() == 63,
                column.column_length(),
            )
        })
        .collect()
}

fn decode(row: &mysql_async::Row) -> Result<Row, DbError> {
    row.columns_ref()
        .iter()
        .enumerate()
        .map(|(index, column)| {
            let name = column.name_str().into_owned();
            let value = row
                .as_ref(index)
                .ok_or_else(|| DbError::new(ErrorKind::Type, "could not decode a MySQL column"))?;
            Ok((
                name,
                decode_cell(
                    value,
                    column.column_type(),
                    column.character_set() == 63,
                    column.column_length(),
                )?,
            ))
        })
        .collect()
}

fn decode_cell(
    value: &mysql_async::Value,
    ty: mysql_async::consts::ColumnType,
    binary: bool,
    length: u32,
) -> Result<Value, DbError> {
    use mysql_async::{consts::ColumnType as T, Value as M};
    Ok(match value {
        M::NULL => Value::Null,
        M::Int(value) if ty == T::MYSQL_TYPE_TINY && length == 1 => Value::Bool(*value != 0),
        M::Int(value) => Value::Int(*value),
        M::UInt(value) if ty == T::MYSQL_TYPE_TINY && length == 1 => Value::Bool(*value != 0),
        M::UInt(value) => i64::try_from(*value)
            .map(Value::Int)
            .map_err(|_| DbError::new(ErrorKind::Type, "integer exceeds Hinoki's 64-bit range"))?,
        M::Float(value) => Value::Float(f64::from(*value)),
        M::Double(value) => Value::Float(*value),
        M::Bytes(value) if ty == T::MYSQL_TYPE_JSON => {
            let text = String::from_utf8(value.clone())
                .map_err(|_| DbError::new(ErrorKind::Type, "could not decode a JSON column"))?;
            Value::Json(
                serde_json::from_str(&text)
                    .map_err(|_| DbError::new(ErrorKind::Type, "could not decode a JSON column"))?,
            )
        }
        // Decimal expressions also have the binary character set. Their
        // payload is exact decimal text, even when the display width is 16.
        M::Bytes(value) if matches!(ty, T::MYSQL_TYPE_DECIMAL | T::MYSQL_TYPE_NEWDECIMAL) => {
            Value::Text(
                String::from_utf8(value.clone()).map_err(|_| {
                    DbError::new(ErrorKind::Type, "could not decode a decimal column")
                })?,
            )
        }
        M::Bytes(value) if binary && ty == T::MYSQL_TYPE_STRING && length == 16 => Value::Uuid(
            uuid::Uuid::from_slice(value)
                .map_err(|_| DbError::new(ErrorKind::Type, "could not decode a UUID column"))?,
        ),
        M::Bytes(value) if binary => Value::Bytes(value.clone()),
        M::Bytes(value) => {
            let text = String::from_utf8(value.clone())
                .map_err(|_| DbError::new(ErrorKind::Type, "could not decode a text column"))?;
            Value::Text(text)
        }
        M::Date(year, month, day, hour, minute, second, micros) => {
            let invalid = || DbError::new(ErrorKind::Type, "could not decode a timestamp column");
            let month = time::Month::try_from(*month).map_err(|_| invalid())?;
            let date = time::Date::from_calendar_date(i32::from(*year), month, *day)
                .map_err(|_| invalid())?;
            let clock = time::Time::from_hms_micro(*hour, *minute, *second, *micros)
                .map_err(|_| invalid())?;
            Value::Timestamp(time::PrimitiveDateTime::new(date, clock).assume_utc())
        }
        M::Time(is_negative, days, hours, minutes, seconds, micros) => {
            decode_time(*is_negative, *days, *hours, *minutes, *seconds, *micros)?
        }
    })
}

fn decode_time(
    is_negative: bool,
    days: u32,
    hours: u8,
    minutes: u8,
    seconds: u8,
    micros: u32,
) -> Result<Value, DbError> {
    if is_negative || days != 0 {
        return Err(DbError::new(
            ErrorKind::Type,
            "negative or >=24h MySQL TIME values are not supported",
        ));
    }
    let clock = time::Time::from_hms_micro(hours, minutes, seconds, micros)
        .map_err(|_| DbError::new(ErrorKind::Type, "could not decode a time column"))?;
    let formatted = if clock.microsecond() == 0 {
        format!(
            "{:02}:{:02}:{:02}",
            clock.hour(),
            clock.minute(),
            clock.second()
        )
    } else {
        format!(
            "{:02}:{:02}:{:02}.{:06}",
            clock.hour(),
            clock.minute(),
            clock.second(),
            clock.microsecond()
        )
    };
    Ok(Value::Text(formatted))
}

fn error(error: &mysql_async::Error, fallback: ErrorKind) -> DbError {
    if let mysql_async::Error::Server(server) = error {
        let (kind, message) = match server.code {
            1062 => (ErrorKind::Unique, "unique constraint violated"),
            1451 | 1452 => (ErrorKind::ForeignKey, "foreign key constraint violated"),
            1048 => (ErrorKind::NotNull, "not-null constraint violated"),
            // MySQL answers 3819, MariaDB 4025.
            3819 | 4025 => (ErrorKind::Check, "check constraint violated"),
            // NOWAIT, and a lock wait that ran past the server's timeout
            3572 | 1205 => (ErrorKind::LockNotAvailable, "row lock not available"),
            1213 => (
                ErrorKind::Deadlock,
                "deadlock: the transaction was rolled back",
            ),
            _ => (ErrorKind::Other, "database error"),
        };
        let mut result = DbError::new(kind, message);
        result.sqlstate = Some(server.state.clone());
        return result;
    }
    DbError::new(fallback, "database request failed")
}

#[cfg(test)]
mod require_ssl_tests {
    use std::sync::{atomic::AtomicBool, Arc};

    use tokio::sync::Semaphore;

    use super::{error, require_ssl, MysqlLease};
    use crate::error::ErrorKind;

    #[test]
    fn a_row_lock_not_taken_has_its_own_kind() {
        for (code, kind) in [
            (1213, ErrorKind::Deadlock),
            (3572, ErrorKind::LockNotAvailable),
            (1205, ErrorKind::LockNotAvailable),
            (1690, ErrorKind::Other),
        ] {
            let server = mysql_async::ServerError {
                code,
                message: String::new(),
                state: "HY000".into(),
            };
            let mapped = error(&mysql_async::Error::Server(server), ErrorKind::Other);
            assert_eq!(mapped.kind, kind, "{code}");
        }
    }

    #[test]
    fn tls_is_required_before_any_fragment() {
        assert_eq!(
            require_ssl("mysql://u@h/d"),
            "mysql://u@h/d?require_ssl=true"
        );
        assert_eq!(
            require_ssl("mysql://u@h/d?a=1"),
            "mysql://u@h/d?a=1&require_ssl=true"
        );
        assert_eq!(
            require_ssl("mysql://u@h/d#x"),
            "mysql://u@h/d?require_ssl=true"
        );
        assert_eq!(
            require_ssl("mysql://u@h/d?require_ssl=false"),
            "mysql://u@h/d?require_ssl=false"
        );
    }

    #[tokio::test]
    async fn released_lease_returns_error_instead_of_panicking() {
        let permit = Arc::new(Semaphore::new(1))
            .try_acquire_owned()
            .expect("test semaphore permit");
        let mut lease = MysqlLease {
            conn: None,
            transactional: false,
            _permit: permit,
            interrupted: Arc::new(AtomicBool::new(false)),
        };

        let batch_err = lease.batch("SELECT 1").await.unwrap_err();
        assert_eq!(batch_err.kind, ErrorKind::Other);
        assert_eq!(
            batch_err.message,
            "database connection lease already released"
        );

        let fetch_err = lease.fetch("SELECT 1", &[]).await.unwrap_err();
        assert_eq!(fetch_err.kind, ErrorKind::Other);
        assert_eq!(
            fetch_err.message,
            "database connection lease already released"
        );

        let exec_err = lease.execute("SELECT 1", &[]).await.unwrap_err();
        assert_eq!(exec_err.kind, ErrorKind::Other);
        assert_eq!(
            exec_err.message,
            "database connection lease already released"
        );
    }

    #[test]
    fn decode_cell_decodes_mysql_clock_time_and_rejects_durations() {
        use mysql_async::{consts::ColumnType, Value as M};

        use super::decode_cell;
        use crate::value::Value;

        assert_eq!(
            decode_cell(
                &M::Time(false, 0, 0, 0, 0, 0),
                ColumnType::MYSQL_TYPE_TIME,
                false,
                0
            )
            .expect("midnight"),
            Value::Text("00:00:00".to_owned())
        );
        assert_eq!(
            decode_cell(
                &M::Time(false, 0, 9, 30, 15, 0),
                ColumnType::MYSQL_TYPE_TIME,
                false,
                0
            )
            .expect("whole seconds"),
            Value::Text("09:30:15".to_owned())
        );
        assert_eq!(
            decode_cell(
                &M::Time(false, 0, 0, 0, 0, 1),
                ColumnType::MYSQL_TYPE_TIME,
                false,
                0
            )
            .expect("one microsecond"),
            Value::Text("00:00:00.000001".to_owned())
        );
        assert_eq!(
            decode_cell(
                &M::Time(false, 0, 23, 59, 59, 999_999),
                ColumnType::MYSQL_TYPE_TIME,
                false,
                0
            )
            .expect("end of day"),
            Value::Text("23:59:59.999999".to_owned())
        );

        let negative = decode_cell(
            &M::Time(true, 0, 1, 0, 0, 0),
            ColumnType::MYSQL_TYPE_TIME,
            false,
            0,
        )
        .unwrap_err();
        assert_eq!(negative.kind, ErrorKind::Type);

        let multi_day = decode_cell(
            &M::Time(false, 1, 0, 0, 0, 0),
            ColumnType::MYSQL_TYPE_TIME,
            false,
            0,
        )
        .unwrap_err();
        assert_eq!(multi_day.kind, ErrorKind::Type);

        let invalid_hour = decode_cell(
            &M::Time(false, 0, 24, 0, 0, 0),
            ColumnType::MYSQL_TYPE_TIME,
            false,
            0,
        )
        .unwrap_err();
        assert_eq!(invalid_hour.kind, ErrorKind::Type);

        let invalid_micros = decode_cell(
            &M::Time(false, 0, 12, 0, 0, 1_000_000),
            ColumnType::MYSQL_TYPE_TIME,
            false,
            0,
        )
        .unwrap_err();
        assert_eq!(invalid_micros.kind, ErrorKind::Type);
    }
}
