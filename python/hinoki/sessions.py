"""Server-side application sessions with opaque, hashed cookie tokens."""

from __future__ import annotations

import json
import logging
import math
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, TypeVar, cast

from hinoki import core
from hinoki.auth import BaseAuth, Caller, Credentials
from hinoki.blocking import call_hook
from hinoki.cache import CacheError
from hinoki.db import Database, DatabaseModule, numbered_placeholders
from hinoki.errors import APIError, Unauthorized
from hinoki.fields import Secret, SecretInput, secret_keys
from hinoki.modules import Module, ModuleContext, Resource
from hinoki.redis import MAX_PREFIX, Redis, RedisModule
from hinoki.utils import utc_now

if TYPE_CHECKING:
    from hinoki.core import Param, Row

T = TypeVar("T")
log = logging.getLogger("hinoki.sessions")
MAX_SESSION_BYTES = 16 * 1024
MAX_COOKIE_TOKEN_BYTES = 128
MAX_SUBJECT_BYTES = 255
MIN_CSRF_SECRET_BYTES = 32
REDIS_REVOKE_BATCH = 500
REVOKED = "a revoked session cannot be restored"
# One session is a Redis hash: d data, c/e/i/l created, expires, idle expiry and
# last seen (microseconds), u subject, k the subject's index key. A revoked token
# leaves a tombstone until its absolute expiry, so a request that loaded it earlier
# cannot save it back. The index key is a set of the subject's token digests.
REDIS_SAVE_SCRIPT = b"""
if redis.call('EXISTS', KEYS[2]) == 1 then return 0 end
local old = redis.call('HGET', KEYS[1], 'k')
if old and old ~= ARGV[10] then redis.call('SREM', old, ARGV[1]) end
redis.call('DEL', KEYS[1])
redis.call('HSET', KEYS[1], 'd', ARGV[2], 'c', ARGV[3], 'e', ARGV[4],
  'i', ARGV[5], 'l', ARGV[6])
if ARGV[9] == '1' then
  redis.call('HSET', KEYS[1], 'u', ARGV[8], 'k', ARGV[10])
  redis.call('SADD', ARGV[10], ARGV[1])
  if redis.call('PTTL', ARGV[10]) < tonumber(ARGV[7]) then
    redis.call('PEXPIRE', ARGV[10], ARGV[7])
  end
end
redis.call('PEXPIRE', KEYS[1], ARGV[7])
return 1
"""
# Extends a session and, like a save, the index that must outlive it.
REDIS_TOUCH_SCRIPT = b"""
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
redis.call('HSET', KEYS[1], 'i', ARGV[1], 'l', ARGV[2])
redis.call('PEXPIRE', KEYS[1], ARGV[3])
local k = redis.call('HGET', KEYS[1], 'k')
if k and redis.call('PTTL', k) < tonumber(ARGV[3]) then
  redis.call('PEXPIRE', k, ARGV[3])
end
return 1
"""
# How long a revocation outlives the session's expiry: a request that loaded the
# session before its lifetime was shortened may still be running.
TOMBSTONE_GRACE_MS = 3_600_000
REDIS_DELETE_SCRIPT = b"""
local e = redis.call('HGET', KEYS[1], 'e')
if not e then return 0 end
local k = redis.call('HGET', KEYS[1], 'k')
if k then redis.call('SREM', k, ARGV[1]) end
redis.call('DEL', KEYS[1])
local px = math.floor((tonumber(e) - tonumber(ARGV[2])) / 1000)
if px < 0 then px = 0 end
redis.call('SET', KEYS[2], '1', 'PX', px + tonumber(ARGV[3]))
return 1
"""
REDIS_DELETE_SUBJECT_SCRIPT = b"""
local members = redis.call('SPOP', ARGV[1], tonumber(ARGV[5]))
local revoked = 0
for _, h in ipairs(members) do
  local key = ARGV[3] .. h
  local e = redis.call('HGET', key, 'e')
  if e then
    redis.call('DEL', key)
    local px = math.floor((tonumber(e) - tonumber(ARGV[2])) / 1000)
    if px < 0 then px = 0 end
    redis.call('SET', ARGV[4] .. h, '1', 'PX', px + tonumber(ARGV[6]))
    revoked = revoked + 1
  end
end
return {revoked, #members}
"""
MYSQL_SESSION_UPSERT = (
    "INSERT INTO hinoki_sessions (token_hash, data, created_at, expires_at, "
    "idle_expires_at, last_seen_at, subject) VALUES (?, ?, ?, ?, ?, ?, ?) "
    "ON DUPLICATE KEY UPDATE data = IF(revoked = 0, VALUES(data), data), "
    "expires_at = IF(revoked = 0, VALUES(expires_at), expires_at), "
    "idle_expires_at = IF(revoked = 0, VALUES(idle_expires_at), idle_expires_at), "
    "last_seen_at = IF(revoked = 0, VALUES(last_seen_at), last_seen_at), "
    "subject = IF(revoked = 0, VALUES(subject), subject)"
)
SQLITE_SESSION_UPSERT = (
    "INSERT INTO hinoki_sessions (token_hash, data, created_at, expires_at, "
    "idle_expires_at, last_seen_at, subject) VALUES (?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(token_hash) DO UPDATE SET data = excluded.data, "
    "expires_at = excluded.expires_at, idle_expires_at = excluded.idle_expires_at, "
    "last_seen_at = excluded.last_seen_at, subject = excluded.subject "
    "WHERE hinoki_sessions.revoked = 0"
)


class SessionError(APIError):
    """Base failure for session persistence and decoding."""

    status = 500
    code = "session_error"
    message = "Session handling failed."


class SessionUnavailable(SessionError):
    """The configured session store could not serve the request."""

    status = 503
    code = "session_unavailable"
    message = "Session storage is unavailable."


class SessionTooLarge(SessionError):
    """A serialized session exceeds its configured size limit."""

    status = 413
    code = "session_too_large"
    message = "The session exceeds its size limit."


class SessionCapacityExceeded(SessionUnavailable):
    """A memory session backend reached its configured number of live sessions."""

    code = "session_capacity_exceeded"


@dataclass(frozen=True, slots=True)
class SessionRecord:
    data: dict[str, object]
    created_at: datetime
    expires_at: datetime
    idle_expires_at: datetime
    last_seen_at: datetime
    subject: str | None = None


def _copy_record(record: SessionRecord) -> SessionRecord:
    return SessionRecord(
        deepcopy(record.data),
        record.created_at,
        record.expires_at,
        record.idle_expires_at,
        record.last_seen_at,
        record.subject,
    )


class SessionStore(Resource):
    """Worker-owned store contract; records are keyed by token digest."""

    async def load(self, token_hash: str) -> SessionRecord | None:
        raise NotImplementedError

    async def save(self, token_hash: str, record: SessionRecord) -> None:
        raise NotImplementedError

    async def touch(
        self, token_hash: str, idle_expires_at: datetime, last_seen_at: datetime
    ) -> None:
        """Extend a session that a request only read, leaving its data and subject
        as they are stored. Raises ``SessionUnavailable`` when it was revoked.
        This default loads and saves the record; a shared store should update the
        two times in one atomic step, so that no concurrent change is lost."""
        record = await self.load(token_hash)
        if record is None:
            raise SessionUnavailable(REVOKED)
        await self.save(
            token_hash,
            replace(record, idle_expires_at=idle_expires_at, last_seen_at=last_seen_at),
        )

    async def delete(self, token_hash: str) -> None:
        raise NotImplementedError

    async def delete_by_subject(self, subject: str) -> int:
        raise NotImplementedError

    async def purge_expired(self, now: datetime | None = None) -> int:
        raise NotImplementedError


_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
# At least two labels: browsers refuse a cookie for a top-level domain.
_COOKIE_DOMAIN = re.compile(rf"\.?{_LABEL}(?:\.{_LABEL})+")


@dataclass(frozen=True, slots=True)
class SessionSettings(Resource):
    cookie_name: str = "hinoki_session"
    cookie_secure: bool = True
    max_bytes: int = MAX_SESSION_BYTES
    absolute_timeout: timedelta = timedelta(days=14)
    idle_timeout: timedelta = timedelta(days=1)
    touch_seconds: int = 60
    csrf_secret: SecretInput = field(default=b"", repr=False, compare=False)
    cookie_domain: str | None = None
    cookie_path: str = "/"
    cookie_samesite: Literal["Strict", "Lax", "None"] = "Lax"
    _csrf_keys: tuple[bytes, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if (
            self.max_bytes < 1
            or self.idle_timeout <= timedelta(0)
            or self.touch_seconds < 1
        ):
            raise ValueError("session limits and idle timeout must be positive")
        if self.absolute_timeout <= timedelta(0):
            raise ValueError(
                "sessions require an absolute timeout and 32-byte CSRF secret"
            )
        try:
            keys = secret_keys(
                self.csrf_secret,
                min_bytes=MIN_CSRF_SECRET_BYTES,
                label="csrf_secret",
            )
        except ValueError as exc:
            raise ValueError(
                "sessions require an absolute timeout and 32-byte CSRF secret"
            ) from exc
        object.__setattr__(self, "_csrf_keys", keys)
        if isinstance(self.csrf_secret, (bytearray, memoryview)):
            object.__setattr__(self, "csrf_secret", bytes(self.csrf_secret))
        elif isinstance(self.csrf_secret, Sequence) and not isinstance(
            self.csrf_secret, (bytes, str, Secret, tuple)
        ):
            object.__setattr__(
                self,
                "csrf_secret",
                tuple(
                    bytes(v) if isinstance(v, (bytearray, memoryview)) else v
                    for v in self.csrf_secret
                ),
            )
        self._check_cookie()

    def _check_cookie(self) -> None:
        """Refuse options that make a browser drop the cookie."""
        if self.cookie_samesite not in ("Strict", "Lax", "None"):
            raise ValueError('cookie_samesite must be "Strict", "Lax" or "None"')
        if self.cookie_samesite == "None" and not self.cookie_secure:
            raise ValueError('cookie_samesite="None" needs cookie_secure')
        if not self.cookie_path.startswith("/"):
            raise ValueError("cookie_path starts with '/'")
        domain = self.cookie_domain
        if domain is not None and not _COOKIE_DOMAIN.fullmatch(domain):
            raise ValueError("cookie_domain is a host name such as 'example.com'")
        name = self.cookie_name.lower()
        if name.startswith(("__secure-", "__host-")) and not self.cookie_secure:
            raise ValueError("a __Secure- or __Host- cookie needs cookie_secure")
        if name.startswith("__host-") and (
            self.cookie_domain is not None or self.cookie_path != "/"
        ):
            raise ValueError("a __Host- cookie has no cookie_domain and path '/'")
        self._cookie_header("", None)  # the header writer refuses bad characters

    def _cookie_header(self, value: str, max_age: int | None) -> tuple[str, str]:
        """The ``set-cookie`` header of the session cookie."""
        return core.set_cookie_header(
            self.cookie_name,
            value,
            path=self.cookie_path,
            max_age=max_age,
            http_only=True,
            secure=self.cookie_secure,
            same_site=self.cookie_samesite,
            domain=self.cookie_domain,
        )

    def csrf_keys(self) -> tuple[bytes, ...]:
        """``csrf_secret`` normalized to key bytes (first signs, all verify)."""
        return self._csrf_keys

    def csrf_key(self) -> bytes:
        """The active signing key as bytes."""
        return self.csrf_keys()[0]


_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
_ONE_US = timedelta(microseconds=1)


def _to_us(moment: datetime) -> int:
    aware = moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
    return (aware - _EPOCH_UTC) // _ONE_US


def _from_us(micros: int) -> datetime:
    return _EPOCH_UTC + timedelta(microseconds=micros)


def _lifetime_ms(until: datetime) -> int:
    return max(1, math.ceil((until - utc_now()) / timedelta(milliseconds=1)))


class MemorySessionStore(SessionStore):
    """Bounded, process-local store for tests and single-worker deployments.

    Revoked and idle-expired sessions are removed at once, so they neither keep
    their data nor count against ``max_sessions``. Their token digests are kept
    until the session's absolute expiry (at most ``max_sessions`` of them, the
    oldest dropped first) so a request that loaded one before it was revoked
    cannot save it back.
    """

    def __init__(self, max_sessions: int = 10_000) -> None:
        if isinstance(max_sessions, bool) or max_sessions < 1:
            raise ValueError("max_sessions must be positive")
        self.max_sessions = max_sessions
        self._native = core.NativeMemorySessionStore(max_sessions)

    @property
    def _records(self) -> list[str]:
        return self._native.record_keys()

    @property
    def _revoked(self) -> list[str]:
        return self._native.revoked_keys()

    async def load(self, token_hash: str) -> SessionRecord | None:
        found = self._native.load(token_hash)
        if found is None:
            return None
        raw, created, expires, idle, last_seen, subject = found
        return SessionRecord(
            core.decode_json(raw),
            _from_us(created),
            _from_us(expires),
            _from_us(idle),
            _from_us(last_seen),
            subject,
        )

    async def save(self, token_hash: str, record: SessionRecord) -> None:
        payload = core.encode_json(record.data)
        try:
            self._native.save(
                token_hash,
                payload,
                _to_us(record.created_at),
                _to_us(record.expires_at),
                _to_us(record.idle_expires_at),
                _to_us(record.last_seen_at),
                record.subject,
                _to_us(utc_now()),
            )
        except ValueError as exc:
            code = str(exc)
            if code == "revoked":
                raise SessionUnavailable(REVOKED) from None
            if code == "capacity":
                raise SessionCapacityExceeded from None
            raise

    async def touch(
        self, token_hash: str, idle_expires_at: datetime, last_seen_at: datetime
    ) -> None:
        if not self._native.touch(
            token_hash, _to_us(idle_expires_at), _to_us(last_seen_at)
        ):
            raise SessionUnavailable(REVOKED)

    async def delete(self, token_hash: str) -> None:
        self._native.delete(token_hash)

    async def delete_by_subject(self, subject: str) -> int:
        return self._native.delete_by_subject(subject)

    async def purge_expired(self, now: datetime | None = None) -> int:
        return self._native.purge_expired(_to_us(now or utc_now()))


class DatabaseSessionStore(SessionStore):
    """Shared store using an explicitly migrated ``hinoki_sessions`` table."""

    def __init__(self, database: Database | None = None) -> None:
        self._database = database
        self._configured_database = database is not None

    @property
    def database(self) -> Database:
        if self._database is None:
            raise SessionUnavailable("DatabaseSessionStore has no Database")
        return self._database

    async def _execute(self, sql: str, *params: Param) -> int:
        database = self.database
        return await database.aexecute(
            numbered_placeholders(database.dialect, sql), *params
        )

    async def _fetch_one(self, sql: str, *params: Param) -> Row | None:
        database = self.database
        return await database.afetch_one(
            numbered_placeholders(database.dialect, sql), *params
        )

    def bind(self, database: Database) -> None:
        if not self._configured_database:
            self._database = database

    def unbind(self) -> None:
        if not self._configured_database:
            self._database = None

    async def load(self, token_hash: str) -> SessionRecord | None:
        row = await _session_db(
            self._fetch_one(
                "SELECT data, created_at, expires_at, idle_expires_at, last_seen_at, "
                "subject "
                "FROM hinoki_sessions WHERE token_hash = ? AND revoked = 0",
                token_hash,
            )
        )
        if row is None:
            return None
        try:
            data = json.loads(row["data"])
            created = _datetime(row["created_at"])
            expires = _datetime(row["expires_at"])
            idle_expires = _datetime(row["idle_expires_at"])
            last_seen = _datetime(row["last_seen_at"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            raise SessionUnavailable("stored session data is invalid") from None
        if not isinstance(data, dict):
            raise SessionUnavailable("stored session data is invalid")
        return SessionRecord(
            data, created, expires, idle_expires, last_seen, row["subject"]
        )

    async def save(self, token_hash: str, record: SessionRecord) -> None:
        payload = json.dumps(record.data, separators=(",", ":"), sort_keys=True)
        values = (
            token_hash,
            payload,
            record.created_at.isoformat(),
            record.expires_at.isoformat(),
            record.idle_expires_at.isoformat(),
            record.last_seen_at.isoformat(),
            record.subject,
        )
        sql = _session_upsert(self.database.dialect)
        if await _session_db(self._execute(sql, *values)) == 0:
            await self._check_live(token_hash)

    async def _check_live(self, token_hash: str) -> None:
        """After a write that changed no row: MySQL also reports none when the
        stored values were already these."""
        current = await _session_db(
            self._fetch_one(
                "SELECT revoked FROM hinoki_sessions WHERE token_hash = ?",
                token_hash,
            )
        )
        if current is None or current["revoked"] != 0:
            raise SessionUnavailable(REVOKED)

    async def touch(
        self, token_hash: str, idle_expires_at: datetime, last_seen_at: datetime
    ) -> None:
        affected = await _session_db(
            self._execute(
                "UPDATE hinoki_sessions SET idle_expires_at = ?, last_seen_at = ? "
                "WHERE token_hash = ? AND revoked = 0",
                idle_expires_at.isoformat(),
                last_seen_at.isoformat(),
                token_hash,
            )
        )
        if affected == 0:
            await self._check_live(token_hash)

    async def delete(self, token_hash: str) -> None:
        await _session_db(
            self._execute(
                "UPDATE hinoki_sessions SET revoked = 1 WHERE token_hash = ?",
                token_hash,
            )
        )

    async def delete_by_subject(self, subject: str) -> int:
        return await _session_db(
            self._execute(
                "UPDATE hinoki_sessions SET revoked = 1 "
                "WHERE subject = ? AND revoked = 0",
                subject,
            )
        )

    async def purge_expired(self, now: datetime | None = None) -> int:
        instant = now or utc_now()
        revoked_until = instant - timedelta(milliseconds=TOMBSTONE_GRACE_MS)
        return await _session_db(
            self._execute(
                "DELETE FROM hinoki_sessions WHERE expires_at <= ? "
                "AND (revoked = 0 OR expires_at <= ?)",
                instant.isoformat(),
                revoked_until.isoformat(),
            )
        )


class RedisSessionStore(SessionStore):
    """Shared store in Redis: every worker and host sees the same sessions.

    Each session is a hash that Redis expires at the earlier of its absolute and
    idle expiry, so ``purge_expired`` has nothing to do and returns 0. Saves, touches,
    revocations and ``delete_by_subject`` are one Lua script each, atomic across
    workers. A revoked token cannot be saved back (``SessionUnavailable``), as in
    the other stores. Any Redis failure raises ``SessionUnavailable`` (503): a
    session store never fails open, because an unreadable session cannot be told
    from an anonymous visitor.

    The store uses the worker's ``Redis``: pass one, or install ``RedisModule``
    and ``SessionModule`` binds it for the lifespan. Keys start with ``prefix``
    (``<prefix>:s:`` sessions, ``<prefix>:r:`` revoked tokens, ``<prefix>:u:`` the
    per-subject index); a subject is hashed in the key."""

    def __init__(
        self, redis: Redis | None = None, *, prefix: str = "hinoki:sessions"
    ) -> None:
        if not prefix or len(prefix) > MAX_PREFIX or not prefix.isprintable():
            raise ValueError("prefix must be 1 to 128 printable characters")
        self._redis = redis
        self._configured_redis = redis is not None
        self.prefix = prefix

    @property
    def redis(self) -> Redis:
        if self._redis is None:
            raise SessionUnavailable("RedisSessionStore has no Redis")
        return self._redis

    def bind(self, redis: Redis) -> None:
        if self._configured_redis:
            return
        if self._redis is not None and self._redis is not redis:
            raise RuntimeError("a RedisSessionStore serves one worker at a time")
        self._redis = redis

    def unbind(self) -> None:
        if not self._configured_redis:
            self._redis = None

    def _session_key(self, token_hash: str) -> str:
        return f"{self.prefix}:s:{token_hash}"

    def _revoked_key(self, token_hash: str) -> str:
        return f"{self.prefix}:r:{token_hash}"

    def _subject_key(self, subject: str) -> str:
        return f"{self.prefix}:u:{core.sha256_hex(subject)}"

    async def _call[R](self, operation: Awaitable[R], op: str) -> R:
        try:
            return await self.redis.run(operation, op)
        except CacheError:
            raise SessionUnavailable from None

    async def _script(
        self, script: bytes, op: str, keys: Sequence[str], *args: str | int | bytes
    ) -> object:
        redis = self.redis
        redis.bind_loop()
        native = redis.cache._native
        return await self._call(
            native.eval_script(
                script,
                [key.encode() for key in keys],
                [arg if isinstance(arg, bytes) else str(arg).encode() for arg in args],
            ),
            op,
        )

    async def load(self, token_hash: str) -> SessionRecord | None:
        redis = self.redis
        redis.bind_loop()
        native = redis.cache._native
        flat = await self._call(
            native.get_hash(self._session_key(token_hash)), "session_load"
        )
        if not flat:
            return None
        fields = dict(zip(flat[::2], flat[1::2], strict=False))
        try:
            subject = fields.get(b"u")
            data = core.decode_json(fields[b"d"])
            if not isinstance(data, dict):
                raise TypeError("session data is not an object")
            return SessionRecord(
                data,
                _from_us(int(fields[b"c"])),
                _from_us(int(fields[b"e"])),
                _from_us(int(fields[b"i"])),
                _from_us(int(fields[b"l"])),
                None if subject is None else subject.decode(),
            )
        except (KeyError, ValueError, TypeError):
            raise SessionUnavailable("stored session data is invalid") from None

    async def save(self, token_hash: str, record: SessionRecord) -> None:
        lifetime_ms = _lifetime_ms(min(record.expires_at, record.idle_expires_at))
        subject = record.subject
        saved = await self._script(
            REDIS_SAVE_SCRIPT,
            "session_save",
            (self._session_key(token_hash), self._revoked_key(token_hash)),
            token_hash,
            core.encode_json(record.data),
            _to_us(record.created_at),
            _to_us(record.expires_at),
            _to_us(record.idle_expires_at),
            _to_us(record.last_seen_at),
            lifetime_ms,
            subject or "",
            "0" if subject is None else "1",
            "" if subject is None else self._subject_key(subject),
        )
        if saved != 1:
            raise SessionUnavailable(REVOKED)

    async def touch(
        self, token_hash: str, idle_expires_at: datetime, last_seen_at: datetime
    ) -> None:
        touched = await self._script(
            REDIS_TOUCH_SCRIPT,
            "session_touch",
            (self._session_key(token_hash),),
            _to_us(idle_expires_at),
            _to_us(last_seen_at),
            _lifetime_ms(idle_expires_at),
        )
        if touched != 1:
            raise SessionUnavailable(REVOKED)

    async def delete(self, token_hash: str) -> None:
        await self._script(
            REDIS_DELETE_SCRIPT,
            "session_delete",
            (self._session_key(token_hash), self._revoked_key(token_hash)),
            token_hash,
            _to_us(utc_now()),
            TOMBSTONE_GRACE_MS,
        )

    async def delete_by_subject(self, subject: str) -> int:
        total = 0
        while True:
            reply = await self._script(
                REDIS_DELETE_SUBJECT_SCRIPT,
                "session_delete_subject",
                (),
                self._subject_key(subject),
                _to_us(utc_now()),
                f"{self.prefix}:s:",
                f"{self.prefix}:r:",
                REDIS_REVOKE_BATCH,
                TOMBSTONE_GRACE_MS,
            )
            match reply:
                case [int(revoked), int(popped)]:
                    total += revoked
                    if popped < REDIS_REVOKE_BATCH:
                        return total
                case _:
                    raise SessionUnavailable("unexpected Redis reply")

    async def purge_expired(
        self,
        now: datetime | None = None,  # noqa: ARG002 - the protocol's signature
    ) -> int:
        return 0  # Redis expires sessions itself


async def _session_db[T](operation: Awaitable[T]) -> T:
    try:
        return await operation
    except Exception as exc:
        log.warning("session database operation failed: %s", type(exc).__name__)
        raise SessionUnavailable from None


def _datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    raise TypeError("invalid timestamp")


def _session_upsert(dialect: str) -> str:
    if dialect in {"mysql", "mariadb"}:
        return MYSQL_SESSION_UPSERT
    return SQLITE_SESSION_UPSERT


class Session:
    """Mutable state scoped to one request and persisted only after success."""

    __hinoki_session__ = True

    def __init__(
        self,
        store: SessionStore,
        settings: SessionSettings,
        token: str | None = None,
        record: SessionRecord | None = None,
        *,
        now: datetime | None = None,
    ) -> None:
        self.store = store
        self.token = token
        self.record = record
        self._data = deepcopy(record.data) if record else {}
        self._original_token_hash = _digest(token) if token is not None else None
        self.created_at = record.created_at if record else (now or utc_now())
        self.expires_at = (
            record.expires_at if record else self.created_at + settings.absolute_timeout
        )
        self.idle_timeout = settings.idle_timeout
        self.idle_expires_at = (
            record.idle_expires_at
            if record
            else self.created_at + settings.idle_timeout
        )
        self.last_seen_at = record.last_seen_at if record else self.created_at
        self._subject = record.subject if record else None
        self.max_bytes = settings.max_bytes
        self._settings = settings
        self.cookie_name = settings.cookie_name
        self.cookie_secure = settings.cookie_secure
        self.csrf_keys = settings.csrf_keys()
        self.csrf_secret = self.csrf_keys[0]
        self.modified = False
        self.invalidated = False
        self.rotated = False
        self._pending_delete: str | None = None
        self.touch_seconds = settings.touch_seconds
        self.touched = False

    @classmethod
    async def from_cookie(
        cls,
        store: SessionStore,
        value: str | None,
        settings: SessionSettings,
        *,
        now: datetime | None = None,
    ) -> Session:
        """Load a valid, unexpired cookie; invalid tokens start anonymous."""
        now = now or utc_now()
        token = value if value and len(value) <= MAX_COOKIE_TOKEN_BYTES else None
        token_hash = _digest(token) if token is not None else None
        record = await store.load(token_hash) if token_hash is not None else None
        if (
            record is not None
            and token_hash is not None
            and min(record.expires_at, record.idle_expires_at) <= now
        ):
            await store.delete(token_hash)
            record = None
        session = cls(
            store, settings, token if record is not None else None, record, now=now
        )
        if record is not None:
            session.touched = (
                now - record.last_seen_at
            ).total_seconds() >= settings.touch_seconds
        return session

    @property
    def is_new(self) -> bool:
        return self.record is None

    @property
    def subject(self) -> str | None:
        return self._subject

    @subject.setter
    def subject(self, value: str | None) -> None:
        if value is not None and len(value) > MAX_SUBJECT_BYTES:
            raise ValueError("session subject is limited to 255 characters")
        self._subject = value
        self.modified = True

    def get(self, key: str, default: T | None = None) -> object | T | None:
        return deepcopy(self._data.get(key, default))

    @property
    def data(self) -> Mapping[str, object]:
        """Read-only state view for authentication resolvers."""
        return MappingProxyType(deepcopy(self._data))

    def __getitem__(self, key: str) -> object:
        return deepcopy(self._data[key])

    def __setitem__(self, key: str, value: object) -> None:
        candidate = {**self._data, key: deepcopy(value)}
        self._check_size(candidate)
        self._data = candidate
        self.modified = True

    def __delitem__(self, key: str) -> None:
        del self._data[key]
        self.modified = True

    def clear(self) -> None:
        self._data.clear()
        self.modified = True

    def expire_after(self, lifetime: timedelta) -> None:
        """End this session ``lifetime`` from now, instead of at the
        ``absolute_timeout`` of the settings. The idle timeout still applies.
        To shorten an existing session for certain, ``rotate()`` it too: another
        request that is changing it would otherwise store the old lifetime."""
        if lifetime <= timedelta(0):
            raise ValueError("a session lifetime must be positive")
        self.expires_at = utc_now() + lifetime
        self.modified = True

    async def rotate(self) -> None:
        self._record_original_token_for_revocation()
        self.token = secrets.token_urlsafe(32)
        self.rotated = True
        self.modified = True

    async def invalidate(self) -> None:
        self._record_original_token_for_revocation()
        self._data.clear()
        self.invalidated = True
        self.modified = True

    def csrf_token(self) -> str:
        if self.token is None:
            raise SessionError("session has no token")
        return core.hmac_sha256_hex(self.csrf_secret, self.token.encode())

    def verify_csrf(self, token: str) -> bool:
        if self.token is None:
            raise SessionError("session has no token")
        payload = self.token.encode()
        return any(
            core.hmac_sha256_verify(key, payload, token) for key in self.csrf_keys
        )

    def _record_original_token_for_revocation(self) -> None:
        if self._pending_delete is None:
            self._pending_delete = self._original_token_hash

    def _check_size(self, data: dict[str, object] | None = None) -> None:
        try:
            checked = self._data if data is None else data
            size = len(json.dumps(checked, separators=(",", ":")).encode())
        except (TypeError, ValueError):
            raise TypeError("session values must be JSON serializable") from None
        if size > self.max_bytes:
            raise SessionTooLarge

    async def _store(self, token_hash: str, instant: datetime) -> None:
        idle_expires_at = min(self.expires_at, instant + self.idle_timeout)
        if not self.modified:
            # The data was loaded when the request began: writing it back would
            # undo what another request stored since then.
            await self.store.touch(token_hash, idle_expires_at, instant)
            return
        self._check_size()
        await self.store.save(
            token_hash,
            SessionRecord(
                self._data,
                self.created_at,
                self.expires_at,
                idle_expires_at,
                instant,
                self.subject,
            ),
        )

    async def commit(self, now: datetime | None = None) -> tuple[str, str] | None:
        if not self.modified and not self.touched:
            return None
        if self.invalidated:
            if self._pending_delete is not None:
                await self.store.delete(self._pending_delete)
            return self._settings._cookie_header("", 0)
        if self.token is None:
            self.token = secrets.token_urlsafe(32)
        instant = now or utc_now()
        loaded = self.record.expires_at if self.record else self.expires_at
        if min(loaded, self.expires_at) <= instant:
            raise SessionUnavailable("the session has expired")
        await self._store(_digest(self.token), instant)
        if self._pending_delete is not None:
            await self.store.delete(self._pending_delete)
        max_age = max(
            0,
            min(
                int(self.idle_timeout.total_seconds()),
                int((self.expires_at - instant).total_seconds()),
            ),
        )
        return self._settings._cookie_header(self.token, max_age)


def _digest(token: str) -> str:
    return core.sha256_hex(token)


class SessionModule(Module):
    """Provides a worker-owned session store and session policy."""

    name = "sessions"

    def __init__(self, store: SessionStore, settings: SessionSettings) -> None:
        if not isinstance(settings, SessionSettings):
            raise TypeError(
                "SessionModule needs SessionSettings(csrf_secret=...) with a "
                "32-byte secret"
            )
        self.store = store
        self.settings = settings
        requirements: tuple[type[Module], ...] = ()
        if isinstance(store, DatabaseSessionStore) and store._database is None:
            requirements = (DatabaseModule,)
        elif isinstance(store, RedisSessionStore) and store._redis is None:
            requirements = (RedisModule,)
        object.__setattr__(self, "requires", requirements)

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        database_store = (
            self.store if isinstance(self.store, DatabaseSessionStore) else None
        )
        bound = database_store is not None and not database_store._configured_database
        if database_store is not None and bound:
            database_store.bind(ctx.get(Database))
        redis_store = self.store if isinstance(self.store, RedisSessionStore) else None
        redis_bound = redis_store is not None and not redis_store._configured_redis
        if redis_store is not None and redis_bound:
            redis_store.bind(ctx.get(Redis))
        try:
            ctx.provide(SessionStore, self.store)
            if type(self.store) is not SessionStore:
                ctx.provide(type(self.store), self.store)
            ctx.provide(SessionSettings, self.settings)
            yield
        finally:
            if bound and database_store is not None:
                database_store.unbind()
            if redis_bound and redis_store is not None:
                redis_store.unbind()


def migrations_path() -> Path:
    """Path to the explicit application-session migration files."""
    return Path(__file__).parent / "session_migrations"


class SessionAuth(BaseAuth[T]):
    """Resolve an authenticated caller from the active request's session data."""

    challenge = None
    uses_session = True

    def __init__(
        self,
        resolve: Callable[
            [Mapping[str, object]],
            Caller[T] | Awaitable[Caller[T] | None] | None,
        ],
        *,
        cookie_name: str = "hinoki_session",
    ):
        self.resolve = resolve
        self.cookie_name = cookie_name

    def openapi_scheme(self) -> dict[str, object]:
        return {"type": "apiKey", "in": "cookie", "name": self.cookie_name}

    async def authenticate(self, credentials: Credentials) -> Caller[T] | None:
        session = credentials.session
        if not isinstance(session, Session):
            raise Unauthorized()
        caller = cast(Caller[T] | None, await call_hook(self.resolve, session.data))
        if caller is None:
            raise Unauthorized()
        return caller


__all__ = [
    "DatabaseSessionStore",
    "MemorySessionStore",
    "RedisSessionStore",
    "Session",
    "SessionAuth",
    "SessionCapacityExceeded",
    "SessionError",
    "SessionModule",
    "SessionRecord",
    "SessionSettings",
    "SessionStore",
    "SessionTooLarge",
    "SessionUnavailable",
    "migrations_path",
]
