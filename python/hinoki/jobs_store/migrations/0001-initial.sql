-- hinoki migration 0001-initial
-- One portable statement for SQLite, PostgreSQL, MySQL and MariaDB.

-- create table hinoki_jobs
CREATE TABLE hinoki_jobs (
    id VARCHAR(64) NOT NULL PRIMARY KEY,
    queue VARCHAR(64) NOT NULL,
    job_name VARCHAR(128) NOT NULL,
    status VARCHAR(16) NOT NULL,
    priority INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    idempotency_key VARCHAR(128),
    traceparent VARCHAR(128),
    attempt INTEGER NOT NULL,
    max_attempts INTEGER NOT NULL,
    available_at BIGINT NOT NULL,
    locked_until BIGINT,
    worker_id VARCHAR(64),
    last_error TEXT,
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL
);

CREATE INDEX ix_hinoki_jobs_queue_status_available_at ON hinoki_jobs (queue, status, available_at);
