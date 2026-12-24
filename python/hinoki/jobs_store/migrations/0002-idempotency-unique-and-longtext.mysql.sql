-- hinoki migration 0002-idempotency-unique-and-longtext (MySQL and MariaDB)
-- Runs instead of 0002-idempotency-unique-and-longtext.sql on these dialects:
-- clears dead and duplicate idempotency keys, widens payload_json to LONGTEXT
-- (TEXT holds only 64 KiB on MySQL/MariaDB), and adds the unique index.

UPDATE hinoki_jobs
SET idempotency_key = NULL
WHERE status = 'dead' AND idempotency_key IS NOT NULL;

-- without an index the duplicate search compares every row with every other
CREATE INDEX ix_hinoki_jobs_idempotency_cleanup
    ON hinoki_jobs (job_name, idempotency_key);

UPDATE hinoki_jobs AS dup
JOIN (
    SELECT a.id
    FROM hinoki_jobs AS a
    JOIN hinoki_jobs AS b
      ON b.job_name = a.job_name
     AND b.idempotency_key = a.idempotency_key
     AND (
         b.created_at < a.created_at
         OR (b.created_at = a.created_at AND b.id < a.id)
     )
    WHERE a.idempotency_key IS NOT NULL
) AS extra ON dup.id = extra.id
SET dup.idempotency_key = NULL;

ALTER TABLE hinoki_jobs MODIFY COLUMN payload_json LONGTEXT NOT NULL;

CREATE UNIQUE INDEX uq_hinoki_jobs_job_name_idempotency_key
    ON hinoki_jobs (job_name, idempotency_key);

DROP INDEX ix_hinoki_jobs_idempotency_cleanup ON hinoki_jobs;
