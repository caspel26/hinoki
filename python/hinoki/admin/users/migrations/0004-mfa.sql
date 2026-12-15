-- hinoki migration 0004-mfa
-- generated from the models; review it.

-- create table hinoki_admin_pending_sessions
CREATE TABLE "hinoki_admin_pending_sessions" (
    "id" UUID PRIMARY KEY,
    "token_hash" varchar(64) NOT NULL UNIQUE,
    "user_id" UUID NOT NULL REFERENCES "hinoki_admin_users" ("id") ON DELETE CASCADE,
    "kind" varchar(8) NOT NULL,
    "created_at" timestamptz NOT NULL,
    "expires_at" timestamptz NOT NULL,
    "fingerprint" varchar(64) NOT NULL
);
CREATE INDEX "ix_hinoki_admin_pending_sessions_user_id_53e9e4ed" ON "hinoki_admin_pending_sessions" ("user_id");

-- create table hinoki_admin_mfa
CREATE TABLE "hinoki_admin_mfa" (
    "id" UUID PRIMARY KEY,
    "user_id" UUID NOT NULL UNIQUE REFERENCES "hinoki_admin_users" ("id") ON DELETE CASCADE,
    "secret" varchar(512) NOT NULL,
    "key_id" varchar(32) NOT NULL,
    "status" varchar(8) NOT NULL,
    "expires_at" timestamptz,
    "last_step" integer NOT NULL,
    "created_at" timestamptz NOT NULL,
    "confirmed_at" timestamptz
);

-- create table hinoki_admin_recovery_codes
CREATE TABLE "hinoki_admin_recovery_codes" (
    "id" UUID PRIMARY KEY,
    "user_id" UUID NOT NULL REFERENCES "hinoki_admin_users" ("id") ON DELETE CASCADE,
    "code_hash" varchar(64) NOT NULL,
    "used_at" timestamptz
);
CREATE INDEX "ix_hinoki_admin_recovery_codes_user_id_4d79f028" ON "hinoki_admin_recovery_codes" ("user_id");
