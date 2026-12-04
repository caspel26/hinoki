//! Integration tests against a throwaway SQLite file.

use std::time::Duration;

use hinoki_orm::{Database, Value};
use tokio::time::timeout;
use uuid::Uuid;

const SLOW: &str =
    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 2000000) \
                    SELECT count(*) FROM c";

fn database() -> (Database, std::path::PathBuf) {
    let path = std::env::temp_dir().join(format!("hinoki-orm-{}.sqlite3", Uuid::new_v4()));
    let db = Database::connect(
        &format!("sqlite://{}", path.display()),
        2,
        Duration::from_millis(300),
    )
    .unwrap();
    (db, path)
}

#[tokio::test]
async fn a_cancelled_statement_in_a_transaction_cannot_be_committed() {
    let (db, path) = database();
    db.execute(
        "CREATE TABLE notes (id integer PRIMARY KEY, title text)",
        &[],
    )
    .await
    .unwrap();
    let tx = db.begin().await.unwrap();
    tx.execute(
        "INSERT INTO notes (title) VALUES (?)",
        &[Value::Text("a".into())],
    )
    .await
    .unwrap();

    let cancelled = timeout(Duration::from_millis(10), tx.fetch(SLOW, &[])).await;
    assert!(cancelled.is_err(), "the statement was meant to time out");

    assert!(tx.commit().await.is_err());
    let rows = db.fetch("SELECT id FROM notes", &[]).await.unwrap();
    assert!(rows.is_empty());
    let _ = std::fs::remove_file(path);
}

#[tokio::test]
async fn execute_scalar_returns_the_first_returning_value() {
    let (db, path) = database();
    db.execute("CREATE TABLE counters (k text PRIMARY KEY, n integer)", &[])
        .await
        .unwrap();
    let upsert = "INSERT INTO counters (k, n) VALUES (?1, 1) \
                  ON CONFLICT (k) DO UPDATE SET n = n + 1 RETURNING n";
    let hit = || async { db.execute_scalar(upsert, &[Value::Text("a".into())]).await };
    assert_eq!(hit().await.unwrap(), Some(1));
    assert_eq!(hit().await.unwrap(), Some(2));
    let miss = db
        .execute_scalar(
            "UPDATE counters SET n = 5 WHERE k = ?1 RETURNING n",
            &[Value::Text("zz".into())],
        )
        .await
        .unwrap();
    assert_eq!(miss, None);
    let _ = std::fs::remove_file(path);
}

#[tokio::test]
async fn a_large_pool_wait_does_not_overflow_sqlite_busy_timeout() {
    let path = std::env::temp_dir().join(format!("hinoki-orm-{}.sqlite3", Uuid::new_v4()));
    let db = Database::connect(
        &format!("sqlite://{}", path.display()),
        2,
        Duration::from_secs(3_000_000),
    )
    .unwrap();
    db.execute("CREATE TABLE notes (id integer PRIMARY KEY)", &[])
        .await
        .unwrap();
    assert_eq!(
        db.execute_scalar("SELECT count(*) FROM notes", &[])
            .await
            .unwrap(),
        Some(0)
    );
    db.close();
    let _ = std::fs::remove_file(path);
}

#[tokio::test]
async fn timestamp_text_without_an_offset_reads_as_utc_and_garbage_names_the_column() {
    let (db, path) = database();
    db.execute(
        "CREATE TABLE legacy (id integer PRIMARY KEY, created_at text, seen timestamp)",
        &[],
    )
    .await
    .unwrap();
    // `created_at` is declared `text`: the decoder leaves it text, and the model's
    // field type decides how it is read (see `hinoki_orm::read_stored_timestamp`).
    db.execute(
        "INSERT INTO legacy (id, created_at, seen) VALUES \
         (1, 'x', '2025-03-01 10:00:00'), (2, 'x', '2025-03-01T10:00:00.123456'), \
         (3, 'x', '2025-03-01T10:00:00+02:00'), (4, 'x', NULL), (5, 'x', ?1)",
        &[Value::Text(format!("not a date \u{e9}{}", "9".repeat(80)))],
    )
    .await
    .unwrap();
    let plain = db
        .fetch("SELECT created_at FROM legacy WHERE id = 1", &[])
        .await
        .unwrap();
    assert!(matches!(&plain[0][0].1, Value::Text(text) if text == "x"));
    let rows = db
        .fetch("SELECT seen FROM legacy WHERE id <= 4 ORDER BY id", &[])
        .await
        .unwrap();
    let seen: Vec<_> = rows.iter().map(|row| row[0].1.clone()).collect();
    assert!(matches!(seen[0], Value::Timestamp(t) if t.unix_timestamp() == 1_740_823_200));
    assert!(matches!(seen[1], Value::Timestamp(t) if t.microsecond() == 123_456));
    assert!(matches!(seen[2], Value::Timestamp(t) if t.unix_timestamp() == 1_740_816_000));
    assert!(matches!(seen[3], Value::Null));
    let err = db
        .fetch("SELECT seen FROM legacy WHERE id = 5", &[])
        .await
        .unwrap_err()
        .to_string();
    assert!(err.contains("column \"seen\""), "{err}");
    assert!(err.contains("aaa a aaaa ?dd"), "{err}");
    assert!(err.contains("..."), "{err}");
    assert!(!err.contains("9999") && !err.contains("date"), "{err}");
    let _ = std::fs::remove_file(path);
}
