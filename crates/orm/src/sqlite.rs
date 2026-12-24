//! SQLite connection pool, value codec and statement execution.

use std::future::Future;
use std::path::{Path, PathBuf};
use std::pin::pin;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    mpsc, Arc, Mutex,
};
use std::task::{Context, Poll, Wake, Waker};
use std::thread::{self, Thread};
use std::time::{Duration, Instant};

use tokio::sync::{OwnedSemaphorePermit, Semaphore};
use tokio_rusqlite::rusqlite::types::{Value as SqliteValue, ValueRef};
use tokio_rusqlite::rusqlite::{self, params_from_iter};
use tokio_rusqlite::Connection;

use crate::error::{DbError, ErrorKind};
use crate::value::Value;
use crate::{Row, RowSet};

#[derive(Debug)]
enum SqliteCallError {
    Driver(rusqlite::Error),
    Hinoki(DbError),
}

impl From<rusqlite::Error> for SqliteCallError {
    fn from(error: rusqlite::Error) -> Self {
        Self::Driver(error)
    }
}

struct Inner {
    path: PathBuf,
    available: Mutex<Vec<Connection>>,
    permits: Arc<Semaphore>,
    closed: AtomicBool,
    /// Outcome of the drain: serialises concurrent `close` calls and records
    /// whether the pool has been released completely.
    drain: Mutex<Drain>,
    max_size: usize,
    wait: Duration,
}

#[derive(Default)]
struct Drain {
    done: bool,
    closing: Option<mpsc::Receiver<Result<(), DbError>>>,
    /// An idle connection that failed to close; the connection is gone, so
    /// every later `close` reports it again.
    failure: Option<String>,
}

#[derive(Clone)]
pub(crate) struct SqlitePool(Arc<Inner>);

pub(crate) struct SqliteLease {
    connection: Option<Connection>,
    inner: Arc<Inner>,
    permit: Option<OwnedSemaphorePermit>,
    in_transaction: bool,
    foreign_keys_disabled: bool,
    standalone_pending: AtomicBool,
}

impl SqlitePool {
    pub(crate) fn open(path: &Path, max_size: usize, wait: Duration) -> Result<Self, DbError> {
        if max_size == 0 {
            return Err(DbError::new(
                ErrorKind::Connect,
                "pool size must be positive",
            ));
        }
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).map_err(|_| {
                DbError::new(ErrorKind::Connect, "could not create database directory")
            })?;
        }
        if rusqlite::version_number() < 3_035_000 {
            return Err(DbError::new(
                ErrorKind::Connect,
                "SQLite 3.35 or newer is required for RETURNING",
            ));
        }
        let mut connections = Vec::with_capacity(max_size);
        for _ in 0..max_size {
            let connection = rusqlite::Connection::open(path).map_err(DbError::from_sqlite)?;
            connection
                .busy_timeout(sqlite_busy_timeout(wait))
                .map_err(DbError::from_sqlite)?;
            connection
                .pragma_update(None, "foreign_keys", "ON")
                .map_err(DbError::from_sqlite)?;
            connection
                .pragma_update(None, "journal_mode", "WAL")
                .map_err(DbError::from_sqlite)?;
            connections.push(Connection::from(connection));
        }
        Ok(Self(Arc::new(Inner {
            path: path.to_owned(),
            available: Mutex::new(connections),
            permits: Arc::new(Semaphore::new(max_size)),
            closed: AtomicBool::new(false),
            drain: Mutex::new(Drain::default()),
            max_size,
            wait,
        })))
    }

    pub(crate) async fn acquire(&self) -> Result<SqliteLease, DbError> {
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
        let connection = self
            .0
            .available
            .lock()
            .map_err(|_| DbError::new(ErrorKind::Other, "database pool is unavailable"))?
            .pop();
        let connection = match connection {
            Some(connection) => connection,
            None if !self.0.closed.load(Ordering::Acquire) => {
                let connection = rusqlite::Connection::open(&self.0.path)
                    .and_then(|conn| {
                        conn.busy_timeout(sqlite_busy_timeout(self.0.wait))?;
                        conn.pragma_update(None, "foreign_keys", "ON")?;
                        conn.pragma_update(None, "journal_mode", "WAL")?;
                        Ok(conn)
                    })
                    .map_err(DbError::from_sqlite)?;
                Connection::from(connection)
            }
            None => return Err(DbError::new(ErrorKind::Connect, "database pool is closed")),
        };
        Ok(SqliteLease {
            connection: Some(connection),
            inner: self.0.clone(),
            permit: Some(permit),
            in_transaction: false,
            foreign_keys_disabled: false,
            standalone_pending: AtomicBool::new(false),
        })
    }

    pub(crate) async fn acquire_for_migration(
        &self,
    ) -> Result<(SqliteLease, Vec<SqliteLease>), DbError> {
        let mut leases = Vec::with_capacity(self.0.max_size);
        for _ in 0..self.0.max_size {
            leases.push(self.acquire().await?);
        }
        for lease in &mut leases {
            lease.set_foreign_keys(false).await?;
        }
        let mut leases = leases.into_iter();
        let primary = leases
            .next()
            .ok_or_else(|| DbError::new(ErrorKind::Other, "SQLite pool is empty"))?;
        Ok((primary, leases.collect()))
    }

    /// Closes every connection this pool opened and returns after SQLite has
    /// released their files (WAL checkpoint, `-wal` and `-shm` removal).
    ///
    /// Idle connections are closed here. A connection that is checked out
    /// closes when its lease drops; this waits for those leases, and for the
    /// connection workers to answer, for at most the pool `wait` in total and
    /// reports a timeout instead of hanging. A concurrent call waits for the
    /// running one and repeats the drain if it failed; a call after a
    /// successful close is a no-op. The call blocks the calling thread: on an
    /// event loop thread it stalls the loop for as long as it waits, so a
    /// coroutine of that loop that still holds a lease keeps it from being
    /// returned and `close` only ends by timing out.
    pub(crate) fn close(&self) -> Result<(), DbError> {
        let mut drain = self
            .0
            .drain
            .lock()
            .map_err(|_| DbError::new(ErrorKind::Other, "database pool is unavailable"))?;
        if drain.done {
            return Ok(());
        }
        self.0.closed.store(true, Ordering::Release);
        let deadline = Instant::now() + self.0.wait;
        let idle = self
            .0
            .available
            .lock()
            .map(|mut available| std::mem::take(&mut *available))
            .unwrap_or_default();
        self.0.permits.close();
        drain.close_idle(idle, deadline)?;
        self.wait_for_leases(deadline)?;
        drain.done = true;
        Ok(())
    }

    fn wait_for_leases(&self, deadline: Instant) -> Result<(), DbError> {
        while self.0.permits.available_permits() < self.0.max_size {
            if Instant::now() >= deadline {
                return Err(DbError::new(
                    ErrorKind::Pool,
                    "timed out waiting for checked-out database connections to be returned",
                ));
            }
            thread::sleep(Duration::from_millis(1));
        }
        Ok(())
    }

    pub(crate) fn status(&self) -> (usize, usize) {
        (
            self.0.max_size,
            self.0.permits.available_permits().min(self.0.max_size),
        )
    }
}

impl Drain {
    fn close_idle(&mut self, idle: Vec<Connection>, deadline: Instant) -> Result<(), DbError> {
        // A tokio-rusqlite close must keep its receiver until the worker replies.
        // One drain per pool owns all idle closes, even across caller timeouts.
        if !idle.is_empty() {
            let (send, receive) = mpsc::channel();
            thread::spawn(move || {
                let mut result = Ok(());
                for connection in idle {
                    result = result.and(close_connection(connection));
                }
                let _ = send.send(result);
            });
            self.closing = Some(receive);
        }
        if let Some(closing) = &self.closing {
            match closing.recv_timeout(deadline.saturating_duration_since(Instant::now())) {
                Ok(Ok(())) => {}
                Ok(Err(error)) => self.failure = Some(error.to_string()),
                Err(mpsc::RecvTimeoutError::Disconnected) => {
                    self.failure = Some("SQLite drain stopped".into())
                }
                Err(mpsc::RecvTimeoutError::Timeout) => {
                    return Err(DbError::new(
                        ErrorKind::Pool,
                        "timed out waiting for a SQLite connection to close",
                    ))
                }
            }
            self.closing = None;
        }
        match &self.failure {
            Some(message) => Err(DbError::new(ErrorKind::Other, message.clone())),
            None => Ok(()),
        }
    }
}

struct ThreadWaker(Thread);

impl Wake for ThreadWaker {
    fn wake(self: Arc<Self>) {
        self.0.unpark();
    }
}

/// The worker replies over a oneshot, so the drain needs no async runtime.
fn close_connection(connection: Connection) -> Result<(), DbError> {
    let waker = Waker::from(Arc::new(ThreadWaker(thread::current())));
    let mut context = Context::from_waker(&waker);
    let mut future = pin!(tokio::task::coop::unconstrained(connection.close()));
    loop {
        if let Poll::Ready(closed) = future.as_mut().poll(&mut context) {
            return closed.map_err(|error| {
                DbError::new(
                    ErrorKind::Other,
                    format!("could not close a SQLite connection: {error}"),
                )
            });
        }
        thread::park();
    }
}

fn sqlite_busy_timeout(wait: Duration) -> Duration {
    wait.max(Duration::from_secs(5))
        .min(Duration::from_millis(i32::MAX as u64))
}

impl SqliteLease {
    fn conn(&self) -> Result<&Connection, DbError> {
        self.connection
            .as_ref()
            .ok_or_else(|| DbError::new(ErrorKind::Other, "database connection was released"))
    }

    async fn statement<T: Send + 'static>(
        &self,
        run: impl FnOnce(&mut rusqlite::Connection) -> Result<T, SqliteCallError> + Send + 'static,
    ) -> Result<T, DbError> {
        let transactional = self.in_transaction;
        // A standalone lease serves a single call. Cancellation skips the reset
        // and Drop transfers the permit to the worker closing the connection.
        if !transactional {
            self.standalone_pending.store(true, Ordering::Relaxed);
        }
        let result = self
            .conn()?
            .call(move |conn| {
                // Check on the worker, even for calls queued before a previous
                // statement triggered SQLite's automatic rollback.
                if transactional && conn.is_autocommit() {
                    return Err(SqliteCallError::Hinoki(DbError::new(
                        ErrorKind::Other,
                        "SQLite transaction has already ended",
                    )));
                }
                run(conn)
            })
            .await;
        if !transactional {
            self.standalone_pending.store(false, Ordering::Relaxed);
        }
        result.map_err(call_error)
    }

    pub(crate) async fn fetch(&self, sql: &str, values: &[Value]) -> Result<Vec<Row>, DbError> {
        let sql = sql.to_owned();
        let values = values.iter().map(encode).collect::<Result<Vec<_>, _>>()?;
        self.statement(move |conn| {
            let mut statement = conn.prepare_cached(&sql)?;
            let mut cursor = statement.query(params_from_iter(values.iter()))?;
            let mut rows = Vec::new();
            while let Some(row) = cursor.next()? {
                let mut decoded = Vec::with_capacity(row.as_ref().column_count());
                let columns = row.as_ref().columns();
                for (index, column) in columns.enumerate() {
                    let name = row.as_ref().column_name(index)?.to_owned();
                    let declared = column.decl_type();
                    let value = decode(row.get_ref(index)?, declared, &name)
                        .map_err(SqliteCallError::Hinoki)?;
                    decoded.push((name, value));
                }
                rows.push(decoded);
            }
            Ok(rows)
        })
        .await
    }

    pub(crate) async fn fetch_set(&self, sql: &str, values: &[Value]) -> Result<RowSet, DbError> {
        let sql = sql.to_owned();
        let values = values.iter().map(encode).collect::<Result<Vec<_>, _>>()?;
        self.statement(move |conn| {
            let mut statement = conn.prepare_cached(&sql)?;
            let col_count = statement.column_count();
            let mut col_names = Vec::with_capacity(col_count);
            let mut col_kinds = Vec::with_capacity(col_count);
            for column in statement.columns() {
                col_names.push(column.name().to_owned());
                col_kinds.push(SqliteColKind::from_decl(column.decl_type()));
            }
            let columns: Arc<[String]> = col_names.into();
            let mut cursor = statement.query(params_from_iter(values.iter()))?;
            let mut rows = Vec::new();
            while let Some(row) = cursor.next()? {
                let mut decoded = Vec::with_capacity(col_count);
                for (index, &kind) in col_kinds.iter().enumerate() {
                    let value = decode_with_kind(row.get_ref(index)?, kind, &columns[index])
                        .map_err(SqliteCallError::Hinoki)?;
                    decoded.push(value);
                }
                rows.push(decoded);
            }
            Ok(RowSet { columns, rows })
        })
        .await
    }

    pub(crate) async fn scalar(&self, sql: &str, values: &[Value]) -> Result<Option<i64>, DbError> {
        let sql = sql.to_owned();
        let values = values.iter().map(encode).collect::<Result<Vec<_>, _>>()?;
        self.statement(move |conn| {
            let mut statement = conn.prepare_cached(&sql)?;
            let mut cursor = statement.query(params_from_iter(values.iter()))?;
            let first = cursor.next()?.map(|row| row.get::<_, i64>(0)).transpose();
            Ok(first?)
        })
        .await
    }

    pub(crate) async fn execute(&self, sql: &str, values: &[Value]) -> Result<u64, DbError> {
        let sql = sql.to_owned();
        let values = values.iter().map(encode).collect::<Result<Vec<_>, _>>()?;
        self.statement(move |conn| {
            let changed = conn
                .execute(&sql, params_from_iter(values.iter()))
                .map_err(SqliteCallError::from)?;
            Ok(changed as u64)
        })
        .await
    }

    pub(crate) async fn batch(&self, sql: &str) -> Result<(), DbError> {
        let sql = sql.to_owned();
        self.conn()?
            .call(move |conn| {
                // A constraint can already have rolled back the whole transaction.
                if sql == "ROLLBACK" && conn.is_autocommit() {
                    return Ok(());
                }
                conn.execute_batch(&sql).map_err(SqliteCallError::from)
            })
            .await
            .map_err(call_error)
    }

    pub(crate) async fn begin(&mut self, statement: &str) -> Result<(), DbError> {
        self.in_transaction = true;
        self.batch(statement).await
    }

    pub(crate) async fn finish(&mut self, statement: &str) -> Result<(), DbError> {
        self.batch(statement).await?;
        if self.foreign_keys_disabled {
            self.set_foreign_keys(true).await?;
        }
        self.in_transaction = false;
        Ok(())
    }

    pub(crate) async fn set_foreign_keys(&mut self, enabled: bool) -> Result<(), DbError> {
        // OFF may already be queued when the caller cancels. Clear the
        // flag only after SQLite acknowledges ON.
        self.foreign_keys_disabled = true;
        self.batch(if enabled {
            "PRAGMA foreign_keys=ON"
        } else {
            "PRAGMA foreign_keys=OFF"
        })
        .await?;
        self.foreign_keys_disabled = !enabled;
        Ok(())
    }

    pub(crate) fn discard(&mut self) {
        if let Some(connection) = self.connection.take() {
            self.close_discarded(connection);
        }
    }

    fn close_discarded(&mut self, connection: Connection) {
        // A cancelled BEGIN IMMEDIATE can still be waiting on a writer.
        // Transfer the permit with the close so pool drain tracks the work
        // and the number of pending closes stays bounded by the pool size.
        let permit = self.permit.take();
        let close = move || {
            let _ = close_connection(connection);
            drop(permit);
        };
        if let Ok(runtime) = tokio::runtime::Handle::try_current() {
            runtime.spawn_blocking(close);
        } else {
            thread::spawn(close);
        }
    }
}

fn call_error(error: tokio_rusqlite::Error<SqliteCallError>) -> DbError {
    match error {
        tokio_rusqlite::Error::Error(SqliteCallError::Driver(error)) => DbError::from_sqlite(error),
        tokio_rusqlite::Error::Error(SqliteCallError::Hinoki(error)) => error,
        tokio_rusqlite::Error::ConnectionClosed | tokio_rusqlite::Error::Close(_) => {
            DbError::new(ErrorKind::Other, "database connection is unavailable")
        }
        _ => DbError::new(ErrorKind::Other, "database request failed"),
    }
}

impl Drop for SqliteLease {
    fn drop(&mut self) {
        let Some(connection) = self.connection.take() else {
            return;
        };
        let mut discard = Some(connection);
        if !self.in_transaction
            && !self.foreign_keys_disabled
            && !*self.standalone_pending.get_mut()
        {
            if let Ok(mut available) = self.inner.available.lock() {
                // Read under the lock: `close` sets the flag before it drains
                // the idle list, so a connection pushed here is drained.
                if !self.inner.closed.load(Ordering::Acquire) {
                    available.extend(discard.take());
                }
            }
        }
        if let Some(connection) = discard {
            self.close_discarded(connection);
        }
    }
}

fn encode(value: &Value) -> Result<SqliteValue, DbError> {
    Ok(match value {
        Value::Null => SqliteValue::Null,
        Value::Bool(value) => SqliteValue::Integer(i64::from(*value)),
        Value::Int(value) => SqliteValue::Integer(*value),
        Value::Float(value) => SqliteValue::Real(*value),
        Value::Text(value) => SqliteValue::Text(value.clone()),
        Value::Bytes(value) => SqliteValue::Blob(value.clone()),
        Value::Uuid(value) => SqliteValue::Text(value.to_string()),
        Value::Timestamp(value) => {
            SqliteValue::Text(crate::value::timestamp_storage_text(value).ok_or_else(|| {
                DbError::new(
                    ErrorKind::Type,
                    "timestamp year outside 0000-9999 for SQLite",
                )
            })?)
        }
        Value::Json(value) => SqliteValue::Text(
            serde_json::to_string(value)
                .map_err(|_| DbError::new(ErrorKind::Type, "could not encode JSON value"))?,
        ),
    })
}

#[derive(Clone, Copy)]
enum SqliteColKind {
    Plain,
    Bool,
    Uuid,
    Timestamp,
    Json,
}

impl SqliteColKind {
    fn from_decl(declared: Option<&str>) -> Self {
        let Some(text) = declared else {
            return Self::Plain;
        };
        let upper = text.to_ascii_uppercase();
        if upper.contains("BOOL") {
            Self::Bool
        } else if upper.contains("UUID") {
            Self::Uuid
        } else if upper.contains("TIMESTAMP") || upper.contains("DATETIME") {
            Self::Timestamp
        } else if upper.contains("JSON") {
            Self::Json
        } else {
            Self::Plain
        }
    }
}

fn decode_with_kind(
    value: ValueRef<'_>,
    kind: SqliteColKind,
    column: &str,
) -> Result<Value, DbError> {
    match value {
        ValueRef::Null => Ok(Value::Null),
        ValueRef::Integer(value) if matches!(kind, SqliteColKind::Bool) => {
            Ok(Value::Bool(value != 0))
        }
        ValueRef::Integer(value) => Ok(Value::Int(value)),
        ValueRef::Real(value) => Ok(Value::Float(value)),
        ValueRef::Blob(value) => Ok(Value::Bytes(value.to_vec())),
        ValueRef::Text(value) => decode_text(value, kind, column),
    }
}

fn decode_text(value: &[u8], kind: SqliteColKind, column: &str) -> Result<Value, DbError> {
    let text = std::str::from_utf8(value)
        .map_err(|_| DbError::new(ErrorKind::Type, "invalid UTF-8 in database text"))?;
    match kind {
        SqliteColKind::Uuid => uuid::Uuid::parse_str(text)
            .map(Value::Uuid)
            .map_err(|_| DbError::new(ErrorKind::Type, "invalid UUID in database")),
        SqliteColKind::Timestamp => crate::value::read_stored_timestamp(text)
            .map(Value::Timestamp)
            .ok_or_else(|| invalid_timestamp(text, column)),
        SqliteColKind::Json => serde_json::from_str(text).map(Value::Json).map_err(|_| {
            DbError::new(
                ErrorKind::Type,
                "invalid JSON in database, or nested more than 127 containers",
            )
        }),
        SqliteColKind::Plain | SqliteColKind::Bool => Ok(Value::Text(text.to_owned())),
    }
}

/// The error for stored timestamp text that is neither RFC 3339 nor one of the
/// offset-less UTC shapes. It names the column and the value's shape (digits
/// as `d`, letters as `a`, other printable ASCII kept, anything else as `?`,
/// at most 40 characters), never the value itself.
fn invalid_timestamp(text: &str, column: &str) -> DbError {
    let shape: String = text
        .chars()
        .take(40)
        .map(|c| match c {
            '0'..='9' => 'd',
            'a'..='z' | 'A'..='Z' => 'a',
            ' '..='~' => c,
            _ => '?',
        })
        .collect();
    let more = if text.chars().count() > 40 { "..." } else { "" };
    DbError::new(
        ErrorKind::Type,
        format!(
            "invalid timestamp in database: column {column:?} holds text shaped {shape:?}{more}, \
             expected RFC 3339 or YYYY-MM-DD[ T]HH:MM:SS[.fraction] (read as UTC)"
        ),
    )
}

fn decode(value: ValueRef<'_>, declared: Option<&str>, column: &str) -> Result<Value, DbError> {
    decode_with_kind(value, SqliteColKind::from_decl(declared), column)
}

pub(crate) fn connect_path(url: &str) -> Result<PathBuf, DbError> {
    let path = url
        .strip_prefix("sqlite://")
        .ok_or_else(|| DbError::new(ErrorKind::Connect, "invalid SQLite URL"))?;
    if path.is_empty() || path == ":memory:" || path.contains('?') || path.contains('#') {
        return Err(DbError::new(
            ErrorKind::Connect,
            "SQLite requires a file URL without query parameters",
        ));
    }
    Ok(PathBuf::from(path))
}

#[cfg(test)]
mod tests {
    use super::*;

    // Leave the worker busy while the next operation is queued.
    fn block_worker(pool: &SqlitePool) -> mpsc::Sender<()> {
        let (release, wait) = mpsc::channel();
        let conn = pool.0.available.lock().unwrap()[0].clone();
        let busy = conn.call_raw(move |_| wait.recv_timeout(Duration::from_secs(3)));
        assert!(pin!(busy)
            .poll(&mut Context::from_waker(Waker::noop()))
            .is_pending());
        release
    }

    #[tokio::test]
    async fn cancelled_migration_preparation_preserves_foreign_keys() {
        let pool = SqlitePool::open(Path::new(":memory:"), 1, Duration::from_secs(1)).unwrap();
        let release = block_worker(&pool);
        assert!(
            tokio::time::timeout(Duration::from_millis(20), pool.acquire_for_migration())
                .await
                .is_err()
        );
        release.send(()).unwrap();
        let lease = pool.acquire().await.unwrap();
        assert_eq!(
            lease.scalar("PRAGMA foreign_keys", &[]).await.unwrap(),
            Some(1)
        );
    }

    #[tokio::test]
    async fn a_timed_out_idle_close_can_be_drained_later() {
        let pool = SqlitePool::open(Path::new(":memory:"), 1, Duration::from_millis(50)).unwrap();
        let release = block_worker(&pool);
        assert!(pool.close().is_err());
        release.send(()).unwrap();
        pool.close().unwrap();
    }
}
