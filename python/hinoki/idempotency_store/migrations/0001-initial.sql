-- hinoki migration 0001-initial
-- One portable statement for SQLite, PostgreSQL, MySQL and MariaDB.

-- create table hinoki_idempotency_keys
CREATE TABLE hinoki_idempotency_keys (
    storage_key VARCHAR(64) NOT NULL PRIMARY KEY,
    request_hash VARCHAR(64) NOT NULL,
    status INTEGER NOT NULL,
    headers_json TEXT NOT NULL,
    body_b64 TEXT NOT NULL,
    expires_at BIGINT NOT NULL
);

CREATE INDEX ix_hinoki_idempotency_keys_expires_at ON hinoki_idempotency_keys (expires_at);
