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
