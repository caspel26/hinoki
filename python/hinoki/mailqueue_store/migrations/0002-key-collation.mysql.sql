ALTER TABLE hinoki_email_outbox MODIFY COLUMN idempotency_key
    VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL;
