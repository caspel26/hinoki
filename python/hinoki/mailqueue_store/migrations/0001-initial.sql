-- hinoki migration 0001-initial
-- One portable statement for SQLite and PostgreSQL. MySQL and MariaDB run
-- 0001-initial.mysql.sql instead (message_json is LONGTEXT there).

-- create table hinoki_email_outbox
CREATE TABLE hinoki_email_outbox (
    id VARCHAR(64) NOT NULL PRIMARY KEY,
    status VARCHAR(16) NOT NULL,
    message_json TEXT NOT NULL,
    idempotency_key VARCHAR(128) UNIQUE,
    attempt BIGINT NOT NULL,
    max_attempts BIGINT NOT NULL,
    available_at BIGINT NOT NULL,
    locked_until BIGINT,
    worker_id VARCHAR(64),
    last_error VARCHAR(255),
    possibly_sent BIGINT NOT NULL,
    message_id VARCHAR(255),
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    sent_at BIGINT
);

CREATE INDEX ix_hinoki_email_outbox_status_available_at_640afee4 ON hinoki_email_outbox (status, available_at);
