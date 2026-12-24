-- hinoki migration 0002-idempotency-unique-and-longtext
-- Portable SQL for SQLite and PostgreSQL. MySQL and MariaDB run
-- 0002-idempotency-unique-and-longtext.mysql.sql instead (also widens
-- payload_json to LONGTEXT).

-- dead rows release their idempotency key so a replacement may be enqueued
UPDATE hinoki_jobs
SET idempotency_key = NULL
WHERE status = 'dead' AND idempotency_key IS NOT NULL;

-- without an index the duplicate search compares every row with every other
CREATE INDEX ix_hinoki_jobs_idempotency_cleanup
    ON hinoki_jobs (job_name, idempotency_key);

-- clear duplicate keys on newer rows before adding the unique index
UPDATE hinoki_jobs
SET idempotency_key = NULL
WHERE idempotency_key IS NOT NULL
  AND EXISTS (
      SELECT 1
      FROM hinoki_jobs AS older
      WHERE older.job_name = hinoki_jobs.job_name
        AND older.idempotency_key = hinoki_jobs.idempotency_key
        AND (
            older.created_at < hinoki_jobs.created_at
            OR (older.created_at = hinoki_jobs.created_at AND older.id < hinoki_jobs.id)
        )
  );

-- enforce atomic idempotency per (job_name, idempotency_key)
CREATE UNIQUE INDEX uq_hinoki_jobs_job_name_idempotency_key
    ON hinoki_jobs (job_name, idempotency_key);

DROP INDEX ix_hinoki_jobs_idempotency_cleanup;
