//! Integration tests against a disposable PostgreSQL.
//!
//! Set `HINOKI_TEST_DATABASE_URL` (for example
//! `postgres://postgres:hinoki@127.0.0.1:54399/hinoki`). Without it every test
//! prints SKIPPED and passes, so a green run without a database proves nothing.

use std::time::Duration;

use hinoki_orm::{Database, ErrorKind, Value};
use tokio::time::timeout;
use uuid::Uuid;

fn url() -> Option<String> {
    let url = std::env::var("HINOKI_TEST_DATABASE_URL").ok();
    if url.is_none() {
        eprintln!("SKIPPED: HINOKI_TEST_DATABASE_URL is not set");
    }
    url
}

async fn database(table: &str, max_size: usize) -> Option<Database> {
    let db = Database::connect(&url()?, max_size, Duration::from_millis(300)).unwrap();
    db.execute(&format!("DROP TABLE IF EXISTS {table}"), &[])
        .await
        .unwrap();
    db.execute(
        &format!(
            "CREATE TABLE {table} (id uuid PRIMARY KEY, slug text UNIQUE NOT NULL, n int, \
             at timestamptz, data jsonb, flag bool, blob bytea, ratio float8)"
        ),
        &[],
    )
    .await
    .unwrap();
    Some(db)
}

fn insert(table: &str) -> String {
    format!("INSERT INTO {table} (id, slug, n) VALUES ($1, $2, $3)")
}

#[tokio::test]
async fn values_round_trip_through_typed_columns() {
    let Some(db) = database("rt_values", 2).await else {
        return;
    };
    let id = Uuid::new_v4();
    let now = time::OffsetDateTime::now_utc();
    let sql = "INSERT INTO rt_values (id, slug, n, at, data, flag, blob, ratio) \
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8)";
    let args = [
        Value::Uuid(id),
        Value::Text("hello".into()),
        Value::Int(7),
        Value::Timestamp(now),
        Value::Json(serde_json::json!({"a": [1, 2]})),
        Value::Bool(true),
        Value::Bytes(vec![1, 2, 3]),
        Value::Float(2.5),
    ];
    assert_eq!(db.execute(sql, &args).await.unwrap(), 1);
    let rows = db
        .fetch("SELECT * FROM rt_values WHERE id = $1", &[Value::Uuid(id)])
        .await
        .unwrap();
    let row: std::collections::HashMap<_, _> = rows[0].iter().cloned().collect();
    assert_eq!(row["id"], Value::Uuid(id));
    assert_eq!(row["n"], Value::Int(7));
    assert_eq!(row["data"], Value::Json(serde_json::json!({"a": [1, 2]})));
    assert_eq!(row["blob"], Value::Bytes(vec![1, 2, 3]));
    assert_eq!(row["ratio"], Value::Float(2.5));
    let Value::Timestamp(back) = &row["at"] else {
        panic!("timestamp expected")
    };
    assert!((*back - now).whole_microseconds().abs() < 2);
}

#[tokio::test]
async fn null_and_type_mismatches_are_explicit() {
    let Some(db) = database("rt_nulls", 2).await else {
        return;
    };
    let id = Uuid::new_v4();
    db.execute(
        &insert("rt_nulls"),
        &[Value::Uuid(id), Value::Text("a".into()), Value::Null],
    )
    .await
    .unwrap();
    let rows = db.fetch("SELECT n FROM rt_nulls", &[]).await.unwrap();
    assert_eq!(rows[0][0].1, Value::Null);
    // A string cannot be sent as a uuid parameter: no implicit cast.
    let err = db
        .execute(
            &insert("rt_nulls"),
            &[
                Value::Text("x".into()),
                Value::Text("b".into()),
                Value::Int(1),
            ],
        )
        .await
        .unwrap_err();
    assert!(
        err.message.len() < 200 && !err.message.contains("INSERT"),
        "{err}"
    );
    // Out-of-range integers are refused, not truncated.
    let err = db
        .execute(
            &insert("rt_nulls"),
            &[
                Value::Uuid(Uuid::new_v4()),
                Value::Text("c".into()),
                Value::Int(i64::MAX),
            ],
        )
        .await
        .unwrap_err();
    assert!(!err.to_string().contains("INSERT"));
}

#[tokio::test]
async fn constraint_violations_are_typed_and_do_not_leak_values() {
    let Some(db) = database("rt_errors", 2).await else {
        return;
    };
    let args = |slug: &str| {
        [
            Value::Uuid(Uuid::new_v4()),
            Value::Text(slug.into()),
            Value::Int(1),
        ]
    };
    db.execute(&insert("rt_errors"), &args("secret-slug"))
        .await
        .unwrap();
    let err = db
        .execute(&insert("rt_errors"), &args("secret-slug"))
        .await
        .unwrap_err();
    assert_eq!(err.kind, ErrorKind::Unique);
    assert_eq!(err.constraint.as_deref(), Some("rt_errors_slug_key"));
    assert!(!err.to_string().contains("secret-slug"));
    let err = db
        .execute(
            &insert("rt_errors"),
            &[Value::Uuid(Uuid::new_v4()), Value::Null, Value::Int(1)],
        )
        .await
        .unwrap_err();
    assert_eq!(err.kind, ErrorKind::NotNull);
}

#[tokio::test]
async fn transactions_commit_roll_back_and_discard_when_dropped() {
    let Some(db) = database("rt_tx", 2).await else {
        return;
    };
    let count = |db: Database| async move {
        let rows = db
            .fetch("SELECT count(*)::int AS c FROM rt_tx", &[])
            .await
            .unwrap();
        rows[0][0].1.clone()
    };
    let row = |slug: &str| {
        [
            Value::Uuid(Uuid::new_v4()),
            Value::Text(slug.into()),
            Value::Int(1),
        ]
    };

    let tx = db.begin().await.unwrap();
    tx.execute(&insert("rt_tx"), &row("kept")).await.unwrap();
    tx.commit().await.unwrap();
    assert_eq!(count(db.clone()).await, Value::Int(1));

    let tx = db.begin().await.unwrap();
    tx.execute(&insert("rt_tx"), &row("rolled-back"))
        .await
        .unwrap();
    tx.rollback().await.unwrap();
    assert_eq!(count(db.clone()).await, Value::Int(1));

    let tx = db.begin().await.unwrap();
    tx.execute(&insert("rt_tx"), &row("dropped")).await.unwrap();
    drop(tx); // never returned to the pool in an open transaction
    assert_eq!(count(db.clone()).await, Value::Int(1));

    // A failed statement poisons the transaction; the caller rolls back.
    let tx = db.begin().await.unwrap();
    assert!(tx.execute(&insert("rt_tx"), &row("kept")).await.is_err());
    tx.rollback().await.unwrap();
    assert_eq!(count(db).await, Value::Int(1));
}

#[tokio::test]
async fn cancelled_query_leaves_the_pool_usable() {
    let Some(db) = database("rt_cancel", 1).await else {
        return;
    };
    let slow = db.fetch("SELECT pg_sleep(5)", &[]);
    assert!(timeout(Duration::from_millis(200), slow).await.is_err());
    // max_size is 1: the same connection (or a fresh one) must work now.
    let rows = timeout(
        Duration::from_secs(5),
        db.fetch("SELECT 1::int AS one", &[]),
    )
    .await;
    assert_eq!(rows.unwrap().unwrap()[0][0].1, Value::Int(1));
}

#[tokio::test]
async fn pool_exhaustion_times_out_instead_of_waiting_forever() {
    let Some(db) = database("rt_pool", 1).await else {
        return;
    };
    let tx = db.begin().await.unwrap();
    let err = db.fetch("SELECT 1", &[]).await.unwrap_err();
    assert_eq!(err.kind, ErrorKind::Pool);
    drop(tx);
}

#[tokio::test]
async fn unreachable_server_fails_the_startup_check_without_leaking_the_url() {
    if url().is_none() {
        return;
    }
    let db = Database::connect(
        "postgres://user:topsecret@127.0.0.1:1/none",
        1,
        Duration::from_millis(300),
    )
    .unwrap();
    let err = db.check().await.unwrap_err();
    assert!(!err.to_string().contains("topsecret"));
}

#[tokio::test]
async fn cancelling_begin_never_leaves_a_transaction_open_in_the_pool() {
    let Some(db) = database("rt_begin", 1).await else {
        return;
    };
    for attempt in 0..150u64 {
        let begin = db.begin();
        let _ = timeout(Duration::from_micros(attempt % 10 * 100), begin).await;
    }
    let first = db.fetch("SELECT now()::text AS t", &[]).await.unwrap();
    tokio::time::sleep(Duration::from_millis(20)).await;
    let second = db.fetch("SELECT now()::text AS t", &[]).await.unwrap();
    assert_ne!(
        first[0][0].1, second[0][0].1,
        "connection is inside a transaction"
    );
}

#[tokio::test]
async fn committing_an_aborted_transaction_is_an_error() {
    let Some(db) = database("rt_abort", 2).await else {
        return;
    };
    let row = |slug: &str| {
        [
            Value::Uuid(Uuid::new_v4()),
            Value::Text(slug.into()),
            Value::Int(1),
        ]
    };
    db.execute(&insert("rt_abort"), &row("dup")).await.unwrap();
    let tx = db.begin().await.unwrap();
    assert!(tx.execute(&insert("rt_abort"), &row("dup")).await.is_err());
    let err = tx.commit().await.unwrap_err();
    assert_eq!(err.sqlstate.as_deref(), Some("25P02"));
    let rows = db
        .fetch("SELECT count(*)::int FROM rt_abort", &[])
        .await
        .unwrap();
    assert_eq!(rows[0][0].1, Value::Int(1));
}

#[tokio::test]
async fn a_statement_abandoned_inside_a_transaction_does_not_block_rollback() {
    let Some(db) = database("rt_poison", 1).await else {
        return;
    };
    let tx = db.begin().await.unwrap();
    let slow = tx.fetch("SELECT pg_sleep(5)", &[]);
    assert!(timeout(Duration::from_millis(200), slow).await.is_err());
    let started = std::time::Instant::now();
    tx.rollback().await.unwrap();
    assert!(started.elapsed() < Duration::from_secs(2));
    let rows = timeout(
        Duration::from_secs(3),
        db.fetch("SELECT 1::int AS one", &[]),
    )
    .await;
    assert_eq!(rows.unwrap().unwrap()[0][0].1, Value::Int(1));
}

#[tokio::test]
async fn infinite_timestamps_are_refused_instead_of_shifted() {
    let Some(db) = database("rt_infinity", 1).await else {
        return;
    };
    for literal in ["'infinity'", "'-infinity'"] {
        let sql = format!("SELECT {literal}::timestamptz AS at");
        assert!(db.fetch(&sql, &[]).await.is_err(), "{literal}");
    }
    let finite = db
        .fetch("SELECT '2026-11-16 10:11:12.5+00'::timestamptz AS at", &[])
        .await
        .unwrap();
    assert_eq!(
        finite[0][0].1,
        Value::Timestamp(time::macros::datetime!(2026-11-16 10:11:12.5 UTC))
    );
}

#[tokio::test]
async fn numeric_columns_round_trip_decimal_text_and_order_by_value() {
    let Some(db) = database("rt_numeric", 1).await else {
        return;
    };
    db.execute("DROP TABLE IF EXISTS rt_numeric_values", &[])
        .await
        .unwrap();
    db.execute("CREATE TABLE rt_numeric_values (v numeric)", &[])
        .await
        .unwrap();
    for text in ["12.30", "-0.5", "100", "1E+3", "0.00000015"] {
        db.execute(
            "INSERT INTO rt_numeric_values (v) VALUES ($1)",
            &[Value::Text(text.into())],
        )
        .await
        .unwrap();
    }
    db.execute(
        "INSERT INTO rt_numeric_values (v) VALUES ($1)",
        &[Value::Int(7)],
    )
    .await
    .unwrap();
    let rows = db
        .fetch("SELECT v FROM rt_numeric_values ORDER BY v", &[])
        .await
        .unwrap();
    let texts: Vec<_> = rows.iter().map(|row| row[0].1.clone()).collect();
    let expected = ["-0.5", "0.00000015", "7", "12.30", "100", "1000"];
    assert_eq!(texts, expected.map(|t| Value::Text(t.into())).to_vec(),);
    let found = db
        .fetch(
            "SELECT v FROM rt_numeric_values WHERE v = $1",
            &[Value::Text("12.3".into())],
        )
        .await
        .unwrap();
    assert_eq!(found[0][0].1, Value::Text("12.30".into()));
    let bad = db
        .execute(
            "INSERT INTO rt_numeric_values (v) VALUES ($1)",
            &[Value::Text("NaN".into())],
        )
        .await;
    assert!(bad.is_err());
}

#[tokio::test]
async fn execute_scalar_returns_the_first_returning_value() {
    let Some(db) = database("rt_scalar", 2).await else {
        return;
    };
    let upsert = "INSERT INTO rt_scalar (id, slug, n) VALUES ($1, $2, 1) \
                  ON CONFLICT (slug) DO UPDATE SET n = rt_scalar.n + 1 RETURNING n::bigint";
    let hit = || async {
        db.execute_scalar(
            upsert,
            &[Value::Uuid(Uuid::new_v4()), Value::Text("a".into())],
        )
        .await
    };
    assert_eq!(hit().await.unwrap(), Some(1));
    assert_eq!(hit().await.unwrap(), Some(2));
    let miss = db
        .execute_scalar(
            "UPDATE rt_scalar SET n = 5 WHERE slug = $1 RETURNING n::bigint",
            &[Value::Text("zz".into())],
        )
        .await
        .unwrap();
    assert_eq!(miss, None);
}

#[tokio::test]
async fn pipelined_trio_returns_each_result_in_order_and_survives_a_schema_change() {
    let Some(db) = database("rt_trio", 2).await else {
        return;
    };
    let id = Uuid::new_v4();
    db.execute(
        &insert("rt_trio"),
        &[Value::Uuid(id), Value::Text("a".into()), Value::Int(1)],
    )
    .await
    .unwrap();
    let by_slug = "SELECT slug FROM rt_trio WHERE id = $1";
    let by_n = "SELECT n FROM rt_trio WHERE id = $1";
    let none = "SELECT slug FROM rt_trio WHERE id = $1 AND n = 99";
    let args = [Value::Uuid(id)];
    let session = db.acquire_pg().await.unwrap().unwrap();
    let (a, b, c) = session
        .fetch_pg_trio((by_slug, &args), (by_n, &args), (none, &args))
        .await
        .unwrap();
    assert_eq!((a.len(), b.len(), c.len()), (1, 1, 0));
    session.release();

    // A cached plan that no longer matches the table is recovered, not surfaced.
    db.execute("ALTER TABLE rt_trio ADD COLUMN extra int", &[])
        .await
        .unwrap();
    let star = "SELECT * FROM rt_trio WHERE id = $1";
    let session = db.acquire_pg().await.unwrap().unwrap();
    session.fetch_pg(star, &args).await.unwrap();
    db.execute("ALTER TABLE rt_trio DROP COLUMN extra", &[])
        .await
        .unwrap();
    let (a, b, _) = session
        .fetch_pg_trio((star, &args), (by_n, &args), (none, &args))
        .await
        .unwrap();
    assert_eq!((a.len(), b.len()), (1, 1));
    session.release();
}

#[tokio::test]
async fn prepared_plans_are_bounded_and_hot_plans_survive_churn() {
    let Some(db) = database("rt_plan_limit", 1).await else {
        return;
    };
    let hot = "SELECT 42 AS hot";
    db.fetch(hot, &[]).await.unwrap();
    let name = "SELECT name FROM pg_prepared_statements WHERE statement = 'SELECT 42 AS hot'";
    let first = db.fetch(name, &[]).await.unwrap();
    for n in 0..300 {
        db.fetch_set(&format!("SELECT {n} AS cold"), &[])
            .await
            .unwrap();
        db.fetch(hot, &[]).await.unwrap();
    }
    assert_eq!(first, db.fetch(name, &[]).await.unwrap());
    let count = db
        .execute_scalar("SELECT count(*) FROM pg_prepared_statements", &[])
        .await
        .unwrap()
        .unwrap();
    assert!(count <= 128, "{count} prepared statements");
}

#[tokio::test]
async fn a_stale_plan_fails_only_the_current_transaction() {
    let Some(db) = database("rt_stale", 1).await else {
        return;
    };
    let sql = "SELECT slug FROM rt_stale";
    db.fetch(sql, &[]).await.unwrap();
    db.execute(
        "ALTER TABLE rt_stale ALTER COLUMN slug TYPE varchar(50)",
        &[],
    )
    .await
    .unwrap();
    let tx = db.begin().await.unwrap();
    assert_eq!(
        tx.fetch_set(sql, &[])
            .await
            .unwrap_err()
            .sqlstate
            .as_deref(),
        Some("0A000")
    );
    tx.rollback().await.unwrap();
    let tx = db.begin().await.unwrap();
    tx.fetch(sql, &[]).await.unwrap();
    tx.commit().await.unwrap();
}

#[tokio::test]
async fn deallocated_statements_are_evicted_on_execute_and_fetch() {
    let Some(db) = database("rt_deallocated", 1).await else {
        return;
    };
    let update = "UPDATE rt_deallocated SET n=0";
    let select = "SELECT n FROM rt_deallocated";
    db.execute(update, &[]).await.unwrap();
    db.fetch(select, &[]).await.unwrap();
    db.execute("DEALLOCATE ALL", &[]).await.unwrap();
    let tx = db.begin().await.unwrap();
    let error = tx.execute(update, &[]).await.unwrap_err();
    assert_eq!(error.sqlstate.as_deref(), Some("26000"));
    tx.rollback().await.unwrap();
    let tx = db.begin().await.unwrap();
    let error = tx.fetch(select, &[]).await.unwrap_err();
    assert_eq!(error.sqlstate.as_deref(), Some("26000"));
    tx.rollback().await.unwrap();
    let tx = db.begin().await.unwrap();
    tx.execute(update, &[]).await.unwrap();
    tx.fetch(select, &[]).await.unwrap();
    tx.commit().await.unwrap();
}

#[tokio::test]
async fn pool_wait_bounds_a_silent_postgres_handshake() {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!(
        "postgres://postgres@{}/test?sslmode=disable",
        listener.local_addr().unwrap()
    );
    let db = Database::connect(&url, 1, Duration::from_millis(100)).unwrap();
    // TCP completes in the listen backlog, but no server handshake follows.
    let result = timeout(Duration::from_secs(2), db.check()).await.unwrap();
    assert_eq!(result.unwrap_err().kind, ErrorKind::Pool);
}
