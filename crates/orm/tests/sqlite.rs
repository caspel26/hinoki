//! Integration tests against a throwaway SQLite file.

use std::time::Duration;

use hinoki_orm::{Database, Value};
use tokio::time::timeout;
use uuid::Uuid;

const SLOW: &str =
    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 2000000) \
                    SELECT count(*) FROM c";

fn database() -> (Database, std::path::PathBuf) {
    database_with_wait(Duration::from_millis(300))
}

fn database_with_wait(wait: Duration) -> (Database, std::path::PathBuf) {
    let path = std::env::temp_dir().join(format!("hinoki-orm-{}.sqlite3", Uuid::new_v4()));
    let db = Database::connect(&format!("sqlite://{}", path.display()), 2, wait).unwrap();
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
    db.close().unwrap();
    let _ = std::fs::remove_file(path);
}

fn sidecar(path: &std::path::Path, suffix: &str) -> std::path::PathBuf {
    let mut name = path.as_os_str().to_owned();
    name.push(suffix);
    name.into()
}

#[tokio::test]
async fn close_releases_the_files_and_a_second_close_is_a_no_op() {
    let (db, path) = database();
    db.execute("CREATE TABLE notes (id integer PRIMARY KEY)", &[])
        .await
        .unwrap();
    db.execute("INSERT INTO notes DEFAULT VALUES", &[])
        .await
        .unwrap();
    assert!(sidecar(&path, "-wal").exists());

    db.close().unwrap();

    assert!(!sidecar(&path, "-wal").exists());
    assert!(!sidecar(&path, "-shm").exists());
    db.close().unwrap();
    assert!(db.fetch("SELECT 1", &[]).await.is_err());
    let _ = std::fs::remove_file(path);
}

#[tokio::test]
async fn close_waits_for_a_checked_out_connection_to_return() {
    let (db, path) = database_with_wait(Duration::from_secs(5));
    db.execute("CREATE TABLE notes (id integer PRIMARY KEY)", &[])
        .await
        .unwrap();
    let db = std::sync::Arc::new(db);
    let tx = db.begin().await.unwrap();

    let closer = {
        let db = db.clone();
        std::thread::spawn(move || db.close())
    };
    tokio::time::sleep(Duration::from_millis(100)).await;
    assert!(!closer.is_finished(), "close returned with a lease out");

    tx.rollback().await.unwrap();
    closer.join().unwrap().unwrap();
    assert!(!sidecar(&path, "-wal").exists());
    assert!(!sidecar(&path, "-shm").exists());
    let _ = std::fs::remove_file(path);
}

#[tokio::test]
async fn close_gives_up_after_the_wait_when_a_connection_is_not_returned() {
    let (db, path) = database();
    db.execute("CREATE TABLE notes (id integer PRIMARY KEY)", &[])
        .await
        .unwrap();
    let tx = db.begin().await.unwrap();

    let started = std::time::Instant::now();
    assert!(db.close().is_err());
    assert!(started.elapsed() < Duration::from_secs(5));
    // A retry while the lease is still out reports the same failure.
    assert!(db.close().is_err());

    tx.rollback().await.unwrap();
    db.close().unwrap();
    assert!(!sidecar(&path, "-wal").exists());
    assert!(!sidecar(&path, "-shm").exists());
    db.close().unwrap();
    let _ = std::fs::remove_file(path);
}

#[tokio::test]
async fn close_succeeds_when_the_task_has_used_up_its_cooperative_budget() {
    let (db, path) = database();
    db.execute("CREATE TABLE notes (id integer PRIMARY KEY)", &[])
        .await
        .unwrap();
    let (tx, mut rx) = tokio::sync::mpsc::channel::<u32>(1000);
    for i in 0..1000 {
        tx.try_send(i).unwrap();
    }
    while tokio::task::coop::has_budget_remaining() {
        rx.recv().await;
    }

    db.close().unwrap();

    assert!(!sidecar(&path, "-wal").exists());
    let _ = std::fs::remove_file(path);
}

#[tokio::test]
async fn close_releases_the_files_of_a_dropped_transaction() {
    let (db, path) = database();
    db.execute("CREATE TABLE notes (id integer PRIMARY KEY)", &[])
        .await
        .unwrap();
    let tx = db.begin().await.unwrap();
    tx.execute("INSERT INTO notes DEFAULT VALUES", &[])
        .await
        .unwrap();
    drop(tx);

    db.close().unwrap();

    assert!(!sidecar(&path, "-wal").exists());
    assert!(!sidecar(&path, "-shm").exists());
    let _ = std::fs::remove_file(path);
}

#[tokio::test]
async fn concurrent_closes_agree_on_the_outcome() {
    let (db, path) = database_with_wait(Duration::from_secs(5));
    db.execute("CREATE TABLE notes (id integer PRIMARY KEY)", &[])
        .await
        .unwrap();
    let db = std::sync::Arc::new(db);
    let closers: Vec<_> = (0..4)
        .map(|_| {
            let db = db.clone();
            let wal = sidecar(&path, "-wal");
            std::thread::spawn(move || (db.close().is_ok(), !wal.exists()))
        })
        .collect();
    for closer in closers {
        // No caller returns Ok while the files are still there.
        assert_eq!(closer.join().unwrap(), (true, true));
    }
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

#[tokio::test]
async fn abandoning_a_waiting_writer_does_not_block_the_runtime() {
    let (db, path) = database_with_wait(Duration::from_secs(2));
    let held = db.begin().await.unwrap();
    let start = std::time::Instant::now();
    assert!(timeout(Duration::from_millis(50), db.begin())
        .await
        .is_err());
    let elapsed = start.elapsed();
    held.rollback().await.unwrap();
    db.close().unwrap();
    let _ = std::fs::remove_file(path);
    assert!(elapsed < Duration::from_secs(1), "blocked for {elapsed:?}");
}

#[tokio::test]
async fn a_discarded_writer_keeps_its_slot_until_the_worker_finishes() {
    let (db, path) = database_with_wait(Duration::from_millis(100));
    let held = db.begin().await.unwrap();
    assert!(timeout(Duration::from_millis(30), db.begin())
        .await
        .is_err());
    tokio::time::sleep(Duration::from_millis(200)).await;
    let available = db.status().1;
    held.rollback().await.unwrap();
    db.close().unwrap();
    let _ = std::fs::remove_file(path);
    assert_eq!(available, 0);
}

#[tokio::test]
async fn automatic_rollback_never_turns_later_writes_into_autocommits() {
    let (db, path) = database();
    db.execute(
        "CREATE TABLE notes (id INTEGER UNIQUE ON CONFLICT ROLLBACK)",
        &[],
    )
    .await
    .unwrap();
    let tx = db.begin().await.unwrap();
    let insert = "INSERT INTO notes VALUES (1)";
    tx.execute(insert, &[]).await.unwrap();
    assert!(tx.execute(insert, &[]).await.is_err());
    let write = tx.execute(insert, &[]).await;
    let returning = "INSERT INTO notes VALUES (2) RETURNING id";
    let fetch = tx.fetch(returning, &[]).await;
    let set = tx.fetch_set(returning, &[]).await;
    assert_eq!(
        tx.commit().await.unwrap_err().sqlstate.as_deref(),
        Some("25P02")
    );
    assert!(db
        .fetch("SELECT id FROM notes", &[])
        .await
        .unwrap()
        .is_empty());
    assert!(write.is_err() && fetch.is_err() && set.is_err());
    db.close().unwrap();
    std::fs::remove_file(path).unwrap();
}

#[tokio::test]
async fn a_cancelled_standalone_write_keeps_its_slot_until_the_worker_finishes() {
    let (db, path) = database();
    db.execute("CREATE TABLE notes (id INTEGER)", &[])
        .await
        .unwrap();
    let held = db.begin().await.unwrap();
    let write = db.execute("INSERT INTO notes VALUES (1)", &[]);
    assert!(timeout(Duration::from_millis(30), write).await.is_err());
    let available = db.status().1;
    held.rollback().await.unwrap();
    db.close().unwrap();
    std::fs::remove_file(path).unwrap();
    assert_eq!(available, 0);
}
