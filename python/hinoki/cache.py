"""Typed JSON and byte caches with bounded memory and explicit DB storage."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from enum import StrEnum
from functools import cached_property
from pathlib import Path
from types import UnionType
from typing import (
    TYPE_CHECKING,
    Annotated,
    ClassVar,
    ForwardRef,
    Generic,
    Literal,
    Self,
    TypeAliasType,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
)

from hinoki import core, journal
from hinoki.blocking import run_sync
from hinoki.db import (
    Database,
    DatabaseModule,
    numbered_placeholders,
)
from hinoki.errors import APIError, ValidationError
from hinoki.modules import Module, ModuleContext, Resource
from hinoki.schema import Schema
from hinoki.schemaconfig import Coerce, SchemaConfig
from hinoki.settings import (
    CACHE_DEFAULT_MAX_BYTES,
    CACHE_DEFAULT_MAX_ENTRIES,
    CACHE_DEFAULT_POOL_SIZE,
    CACHE_DEFAULT_TIMEOUT,
    CacheSettings,
    Secret,
)
from hinoki.utils import utc_now

if TYPE_CHECKING:
    from hinoki.core import Param, Row
    from hinoki.fieldtypes import FieldType

S = TypeVar("S", bound=Schema)
log = logging.getLogger("hinoki.cache")
MAX_KEY_BYTES = 256
DEFAULT_MAX_VALUE_BYTES = 1024 * 1024
MAX_BULK_BYTES = 16 * 1024 * 1024
MAX_REDIS_VALUE_BYTES = MAX_BULK_BYTES - 64
"""Hard per-value byte ceiling for ``RedisCache`` (16 MiB - 64 = 16,777,152 bytes)."""
MAX_DATABASE_VALUE_BYTES = 16 * 1024 * 1024
# MySQL/MariaDB TEXT holds at most 65,535 bytes; value_hex stores 2 hex chars per byte.
MAX_MYSQL_VALUE_BYTES = 65_535 // 2
MAX_UPDATE_ATTEMPTS = 100
MAX_ARRAY_ITEMS = 10_000
MAX_SCAN_LIMIT = 10_000
MAX_TTL_SECONDS = 366 * 24 * 60 * 60
_COMMAND_KIND_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,31}$")
type CacheUnavailableCause = Literal[
    "io",
    "timeout",
    "tls",
    "auth",
    "loading",
    "protocol",
    "contention",
    "backend",
    "unconfigured",
]


class CacheReplyCode(StrEnum):
    """Well-known Redis error reply codes surfaced on cache exceptions."""

    LOADING = "LOADING"
    BUSY = "BUSY"
    MASTERDOWN = "MASTERDOWN"
    TRYAGAIN = "TRYAGAIN"
    CLUSTERDOWN = "CLUSTERDOWN"
    WRONGPASS = "WRONGPASS"
    NOAUTH = "NOAUTH"
    WRONGTYPE = "WRONGTYPE"
    NOPERM = "NOPERM"
    READONLY = "READONLY"
    OOM = "OOM"
    ERR = "ERR"


_KNOWN_REPLY_CODES: dict[str, CacheReplyCode] = {
    code.value: code for code in CacheReplyCode
}
_LOADING_COMMANDS = frozenset(
    {
        CacheReplyCode.LOADING,
        CacheReplyCode.BUSY,
        CacheReplyCode.MASTERDOWN,
        CacheReplyCode.TRYAGAIN,
        CacheReplyCode.CLUSTERDOWN,
    }
)
_AUTH_COMMANDS = frozenset({CacheReplyCode.WRONGPASS, CacheReplyCode.NOAUTH})
_UNAVAILABLE_PREFIXES: dict[str, CacheUnavailableCause] = {
    "io": "io",
    "timeout": "timeout",
    "tls": "tls",
    "resp_protocol": "protocol",
    "protocol": "protocol",
}
MYSQL_UPSERT = (
    "INSERT INTO hinoki_cache (cache_key, value_hex, expires_at) VALUES (?, ?, ?) "
    "ON DUPLICATE KEY UPDATE value_hex = VALUES(value_hex), "
    "expires_at = VALUES(expires_at)"
)
SQLITE_UPSERT = (
    "INSERT INTO hinoki_cache (cache_key, value_hex, expires_at) VALUES (?, ?, ?) "
    "ON CONFLICT(cache_key) DO UPDATE SET value_hex = excluded.value_hex, "
    "expires_at = excluded.expires_at"
)

# Take a key that is absent or expired. One statement, so callers racing for the
# key wait for each other instead of deadlocking; a live key changes no row.
# MySQL assigns left to right: ``expires_at`` last, both conditions read the old one.
MYSQL_INSERT_ABSENT = (
    "INSERT INTO hinoki_cache (cache_key, value_hex, expires_at) VALUES (?, ?, ?) "
    "ON DUPLICATE KEY UPDATE "
    "value_hex = IF(expires_at <= ?, VALUES(value_hex), value_hex), "
    "expires_at = IF(expires_at <= ?, VALUES(expires_at), expires_at)"
)
SQLITE_INSERT_ABSENT = f"{SQLITE_UPSERT} WHERE hinoki_cache.expires_at <= ?"


def _normalize_command_kind(kind: str) -> str:
    if not _COMMAND_KIND_RE.fullmatch(kind):
        return CacheReplyCode.ERR
    return _KNOWN_REPLY_CODES.get(kind, kind)


class CacheError(APIError):
    """Base class for explicit cache failures."""

    status = 500
    code = "cache_error"
    message = "Cache operation failed."


class CacheUnavailable(CacheError):
    """The selected cache backend failed."""

    status = 503
    code = "cache_unavailable"
    message = "Cache storage is unavailable."

    def __init__(
        self,
        message: str | None = None,
        *,
        cause: CacheUnavailableCause = "backend",
        reply_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.cause: CacheUnavailableCause = cause
        self.reply_code: str | None = (
            None if reply_code is None else _normalize_command_kind(reply_code)
        )


class CacheCommandError(CacheError):
    """The cache server rejected a command (for example ACL or type mismatch)."""

    status = 500
    code = "cache_command_error"
    message = "Cache command was rejected."

    def __init__(
        self,
        message: str | None = None,
        *,
        kind: str | None = None,
        reply_code: str | None = None,
    ) -> None:
        super().__init__(message)
        raw_kind = (
            kind
            if kind is not None
            else (reply_code if reply_code is not None else CacheReplyCode.ERR)
        )
        self.kind: str = _normalize_command_kind(raw_kind)
        self.reply_code: str = (
            self.kind if reply_code is None else _normalize_command_kind(reply_code)
        )


class InvalidCacheKey(CacheError):
    """A cache key is empty, too long, or contains a forbidden byte."""

    status = 400
    code = "invalid_cache_key"
    message = "The cache key is invalid."


class CacheValueTooLarge(CacheError):
    """The encoded cache value exceeds its configured bound."""

    status = 413
    code = "cache_value_too_large"
    message = "The cache value exceeds its size limit."


def _updated_bytes(value: object) -> bytes:
    # ``bytes(5)`` would silently store five zero bytes.
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise TypeError(f"update must return bytes, not {type(value).__name__}")
    return bytes(value)


class CacheConflict(CacheError):
    """Other writers kept changing a value for every ``aupdate_bytes`` attempt."""

    status = 409
    code = "cache_conflict"
    message = "The cached value kept changing; try again."


class CacheDecodeError(CacheError):
    """A stored value is not valid JSON."""

    status = 500
    code = "cache_decode_error"
    message = "A cached value could not be decoded."


class CacheRecordNotFound(CacheError, KeyError):
    """A typed record lookup found no entry for that key."""

    status = 404
    code = "cache_record_not_found"
    message = "The cached record was not found."


cache_var: ContextVar[Cache | None] = ContextVar("hinoki_current_cache", default=None)


@contextmanager
def use_cache(cache: Cache) -> Iterator[Cache]:
    """Bind ``cache`` as the current cache for this task/thread."""
    token = cache_var.set(cache)
    try:
        yield cache
    finally:
        cache_var.reset(token)


def current_cache() -> Cache:
    """The active ``Cache`` for this request or test."""
    found = cache_var.get()
    if found is None:
        raise CacheUnavailable(
            "no Cache is active in this context",
            cause="unconfigured",
        )
    return found


def _ttl_seconds(value: float | timedelta) -> float:
    return core.validate_cache_ttl(value)


def _positive_limit(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")


def _json_bytes(value: object) -> bytes:
    if value is None:
        raise TypeError("None is reserved to represent a cache miss")
    try:
        return core.encode_json(value)
    except (TypeError, ValueError):
        raise TypeError("cache values must be JSON serializable") from None


def _decode_json(raw: bytes) -> object:
    try:
        return core.decode_json(raw)
    except (ValueError, TypeError):
        raise CacheDecodeError from None


def _key(value: str, prefix: str = "") -> str:
    try:
        return core.validate_cache_key(value, prefix)
    except ValueError:
        raise InvalidCacheKey from None


def _hash_bytes(fields: Mapping[str, str]) -> bytes:
    _check_fields(fields)
    return core.encode_json(dict(fields))


def _check_fields(fields: Mapping[str, str]) -> None:
    if not fields:
        raise ValueError("a hash needs at least one field")
    for name, value in fields.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise TypeError("hash field names and values must be str")


def _decode_hash(raw: bytes | None) -> dict[str, str] | None:
    if raw is None:
        return None
    value = _decode_json(raw)
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise CacheDecodeError("stored value is not a hash")
    return value


class Cache(Resource):
    """Base resource API with async methods and explicit sync counterparts."""

    def __init__(self) -> None:
        self._prefix = ""

    def _validate_limit(self, limit: int) -> int:
        _positive_limit(limit, "max_value_bytes")
        return limit

    def namespace(self, name: str, *, max_value_bytes: int | None = None) -> Cache:
        """A view whose keys are prefixed with ``name``; it shares this backend,
        so the backend's worker binding and cleanup still apply to it."""
        validated = (
            None if max_value_bytes is None else self._validate_limit(max_value_bytes)
        )
        return _NamespacedCache(self, _key(name), max_value_bytes=validated)

    def _name(self, key: str) -> str:
        return _key(key, self._prefix)

    async def aget_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        raise NotImplementedError

    def get_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        raise NotImplementedError

    async def aset_bytes(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        raise NotImplementedError

    def set_bytes(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        raise NotImplementedError

    async def adelete(self, key: str) -> bool:
        raise NotImplementedError

    def delete(self, key: str) -> bool:
        raise NotImplementedError

    async def apop_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        """Read and delete a value in one step: of concurrent callers, one
        gets the value and the others get ``None``."""
        raise NotImplementedError

    def pop_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        raise NotImplementedError

    async def attl(self, key: str) -> float | None:
        """Seconds left, or ``None`` when the key is missing or expired."""
        raise NotImplementedError

    def ttl(self, key: str) -> float | None:
        raise NotImplementedError

    async def aping(self) -> bool:
        """Whether the backend answers; ``False`` instead of raising."""
        return True

    def ping(self) -> bool:
        return True

    async def apop(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> object | None:
        raw = (
            await self.apop_bytes(key)
            if max_value_bytes is None
            else await self.apop_bytes(key, max_value_bytes=max_value_bytes)
        )
        return None if raw is None else _decode_json(raw)

    def pop(self, key: str, *, max_value_bytes: int | None = None) -> object | None:
        raw = (
            self.pop_bytes(key)
            if max_value_bytes is None
            else self.pop_bytes(key, max_value_bytes=max_value_bytes)
        )
        return None if raw is None else _decode_json(raw)

    async def aset_hash(
        self,
        key: str,
        fields: Mapping[str, str],
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        """Store ``str`` fields under ``key``, replacing any previous value."""
        encoded = _hash_bytes(fields)
        if max_value_bytes is None:
            await self.aset_bytes(key, encoded, ttl=ttl)
        else:
            await self.aset_bytes(
                key, encoded, ttl=ttl, max_value_bytes=max_value_bytes
            )

    def set_hash(
        self,
        key: str,
        fields: Mapping[str, str],
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        encoded = _hash_bytes(fields)
        if max_value_bytes is None:
            self.set_bytes(key, encoded, ttl=ttl)
        else:
            self.set_bytes(key, encoded, ttl=ttl, max_value_bytes=max_value_bytes)

    async def aget_hash(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> dict[str, str] | None:
        raw = (
            await self.aget_bytes(key)
            if max_value_bytes is None
            else await self.aget_bytes(key, max_value_bytes=max_value_bytes)
        )
        return _decode_hash(raw)

    def get_hash(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> dict[str, str] | None:
        raw = (
            self.get_bytes(key)
            if max_value_bytes is None
            else self.get_bytes(key, max_value_bytes=max_value_bytes)
        )
        return _decode_hash(raw)

    async def apop_hash(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> dict[str, str] | None:
        raw = (
            await self.apop_bytes(key)
            if max_value_bytes is None
            else await self.apop_bytes(key, max_value_bytes=max_value_bytes)
        )
        return _decode_hash(raw)

    def pop_hash(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> dict[str, str] | None:
        raw = (
            self.pop_bytes(key)
            if max_value_bytes is None
            else self.pop_bytes(key, max_value_bytes=max_value_bytes)
        )
        return _decode_hash(raw)

    async def aget(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> object | None:
        raw = (
            await self.aget_bytes(key)
            if max_value_bytes is None
            else await self.aget_bytes(key, max_value_bytes=max_value_bytes)
        )
        return None if raw is None else _decode_json(raw)

    def get(self, key: str, *, max_value_bytes: int | None = None) -> object | None:
        raw = (
            self.get_bytes(key)
            if max_value_bytes is None
            else self.get_bytes(key, max_value_bytes=max_value_bytes)
        )
        return None if raw is None else _decode_json(raw)

    async def aset(
        self,
        key: str,
        value: object,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        encoded = _json_bytes(value)
        if max_value_bytes is None:
            await self.aset_bytes(key, encoded, ttl=ttl)
        else:
            await self.aset_bytes(
                key, encoded, ttl=ttl, max_value_bytes=max_value_bytes
            )

    def set(
        self,
        key: str,
        value: object,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        encoded = _json_bytes(value)
        if max_value_bytes is None:
            self.set_bytes(key, encoded, ttl=ttl)
        else:
            self.set_bytes(key, encoded, ttl=ttl, max_value_bytes=max_value_bytes)

    async def aexists(self, key: str) -> bool:
        return await self.aget_bytes(key) is not None

    def exists(self, key: str) -> bool:
        return run_sync(self.aexists(key))

    async def aexpire(self, key: str, ttl: float | timedelta) -> bool:
        raise NotImplementedError

    def expire(self, key: str, ttl: float | timedelta) -> bool:
        return run_sync(self.aexpire(key, ttl))

    async def aset_bytes_when(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        nx: bool = False,
        xx: bool = False,
        max_value_bytes: int | None = None,
    ) -> bool:
        raise NotImplementedError

    def set_bytes_when(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        nx: bool = False,
        xx: bool = False,
        max_value_bytes: int | None = None,
    ) -> bool:
        return run_sync(
            self.aset_bytes_when(
                key,
                value,
                ttl=ttl,
                nx=nx,
                xx=xx,
                max_value_bytes=max_value_bytes,
            )
        )

    async def aupdate_hash(
        self,
        key: str,
        fields: Mapping[str, str],
        *,
        max_value_bytes: int | None = None,
    ) -> bool:
        raise NotImplementedError

    def update_hash(
        self,
        key: str,
        fields: Mapping[str, str],
        *,
        max_value_bytes: int | None = None,
    ) -> bool:
        return run_sync(self.aupdate_hash(key, fields, max_value_bytes=max_value_bytes))

    async def aupdate_bytes(
        self,
        key: str,
        update: Callable[[bytes | None], bytes],
        *,
        ttl: float | timedelta,
        attempts: int = 5,
        max_value_bytes: int | None = None,
    ) -> bytes:
        """Replace a value with ``update(old)`` (``None`` for a missing key)
        and return it, without losing a concurrent write: the new value is
        stored only if ``old`` is still there, else ``update`` runs again on the
        newer value, ``attempts`` times (1-100) before ``CacheConflict``.
        ``update`` may therefore run more than once and should only compute."""
        _check_attempts(attempts)
        for _ in range(attempts):
            old = (
                await self.aget_bytes(key)
                if max_value_bytes is None
                else await self.aget_bytes(key, max_value_bytes=max_value_bytes)
            )
            new = _updated_bytes(update(old))
            replaced = (
                await self._areplace_bytes(key, old, new, ttl=ttl)
                if max_value_bytes is None
                else await self._areplace_bytes(
                    key, old, new, ttl=ttl, max_value_bytes=max_value_bytes
                )
            )
            if replaced:
                return new
        raise CacheConflict

    def update_bytes(
        self,
        key: str,
        update: Callable[[bytes | None], bytes],
        *,
        ttl: float | timedelta,
        attempts: int = 5,
        max_value_bytes: int | None = None,
    ) -> bytes:
        return run_sync(
            self.aupdate_bytes(
                key,
                update,
                ttl=ttl,
                attempts=attempts,
                max_value_bytes=max_value_bytes,
            )
        )

    async def _areplace_bytes(
        self,
        key: str,
        old: bytes | None,
        new: bytes,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> bool:
        """Store ``new`` only if ``key`` still holds ``old`` (``None``: nothing)."""
        raise NotImplementedError

    async def apublish(
        self,
        channel: str,
        message: bytes | str,
        *,
        max_value_bytes: int | None = None,
    ) -> int:
        """Send ``message`` on a channel and return how many subscribers got it."""
        raise NotImplementedError("only RedisCache can publish a message")

    def publish(
        self,
        channel: str,
        message: bytes | str,
        *,
        max_value_bytes: int | None = None,
    ) -> int:
        return run_sync(
            self.apublish(channel, message, max_value_bytes=max_value_bytes)
        )

    async def ascan(self, prefix: str = "", *, limit: int = 100) -> list[str]:
        raise NotImplementedError

    def scan(self, prefix: str = "", *, limit: int = 100) -> list[str]:
        return run_sync(self.ascan(prefix, limit=limit))

    async def aget_or_set[T](
        self,
        key: str,
        factory: Callable[[], Awaitable[T]],
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> T:
        found = (
            await self.aget(key)
            if max_value_bytes is None
            else await self.aget(key, max_value_bytes=max_value_bytes)
        )
        if found is not None:
            return cast(T, found)
        value = await factory()
        if max_value_bytes is None:
            await self.aset(key, value, ttl=ttl)
        else:
            await self.aset(key, value, ttl=ttl, max_value_bytes=max_value_bytes)
        return value

    async def aget_schema(
        self,
        key: str,
        schema: type[S],
        *,
        max_value_bytes: int | None = None,
    ) -> S | None:
        value = (
            await self.aget(key)
            if max_value_bytes is None
            else await self.aget(key, max_value_bytes=max_value_bytes)
        )
        if value is None:
            return None
        try:
            return schema.validate(value)
        except ValidationError:
            await self.adelete(key)
            return None

    async def aset_schema(
        self,
        key: str,
        value: S,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        """Store the declared fields of ``value``; computed values are left out
        so ``aget_schema`` validates them back. A schema with a ``Secret``
        field is refused: the cache would only ever hold its mask."""
        encoded = _schema_bytes(value)
        if max_value_bytes is None:
            await self.aset_bytes(key, encoded, ttl=ttl)
        else:
            await self.aset_bytes(
                key, encoded, ttl=ttl, max_value_bytes=max_value_bytes
            )


def _schema_bytes(value: Schema) -> bytes:
    if not isinstance(value, Schema):
        raise TypeError("aset_schema stores a Schema instance")
    secret = _secret_field(type(value))
    if secret is not None:
        raise ValueError(
            f"{secret} is a Secret field; secrets cannot be cached because "
            "they serialize masked"
        )
    return core.encode_json(core.dump_for_storage(value))


def _secret_field(
    schema: type[Schema], seen: frozenset[type] = frozenset()
) -> str | None:
    """``Schema.field`` path of the first ``Secret`` declared in ``schema``."""
    if schema in seen:
        return None
    for name, spec in schema.specs().items():
        found = _secret_in(spec.ftype, seen | {schema})
        if found is not None:
            return f"{schema.__name__}.{name}" if found == "" else found
    return None


def _secret_in(ftype: FieldType, seen: frozenset[type]) -> str | None:
    """``""`` for a secret here, a nested path, or ``None`` when there is none."""
    if ftype.kind == "secret":
        return ""
    nested = [ftype.schema, *(variant for _, variant in ftype.variants)]
    for schema in nested:
        if schema is not None:
            found = _secret_field(schema, seen)
            if found is not None:
                return found
    for child in ftype.children():
        found = _secret_in(child, seen)
        if found is not None:
            return found
    return None


class _NamespacedCache(Cache):
    """A key-prefixed view that delegates every operation to its backend."""

    def __init__(
        self,
        backend: Cache,
        prefix: str,
        *,
        max_value_bytes: int | None = None,
    ) -> None:
        super().__init__()
        self._backend = backend
        self._prefix = prefix
        self._max_value_bytes = max_value_bytes

    def _validate_limit(self, limit: int) -> int:
        return self._backend._validate_limit(limit)

    def _resolve_limit(self, max_value_bytes: int | None) -> int | None:
        if max_value_bytes is not None:
            return self._backend._validate_limit(max_value_bytes)
        return self._max_value_bytes

    @property
    def max_value_bytes(self) -> int:
        if self._max_value_bytes is not None:
            return self._max_value_bytes
        return cast(
            int, getattr(self._backend, "max_value_bytes", DEFAULT_MAX_VALUE_BYTES)
        )

    def namespace(self, name: str, *, max_value_bytes: int | None = None) -> Cache:
        limit = (
            self._max_value_bytes
            if max_value_bytes is None
            else self._backend._validate_limit(max_value_bytes)
        )
        return _NamespacedCache(
            self._backend, _key(name, self._prefix), max_value_bytes=limit
        )

    def __getattr__(self, name: str) -> object:
        # Backend-specific helpers such as ``purge_expired`` or ``database``.
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._backend, name)

    async def aget_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            return await self._backend.aget_bytes(self._name(key))
        return await self._backend.aget_bytes(self._name(key), max_value_bytes=limit)

    def get_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            return self._backend.get_bytes(self._name(key))
        return self._backend.get_bytes(self._name(key), max_value_bytes=limit)

    async def aset_bytes(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            await self._backend.aset_bytes(self._name(key), value, ttl=ttl)
        else:
            await self._backend.aset_bytes(
                self._name(key), value, ttl=ttl, max_value_bytes=limit
            )

    def set_bytes(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            self._backend.set_bytes(self._name(key), value, ttl=ttl)
        else:
            self._backend.set_bytes(
                self._name(key), value, ttl=ttl, max_value_bytes=limit
            )

    async def adelete(self, key: str) -> bool:
        return await self._backend.adelete(self._name(key))

    def delete(self, key: str) -> bool:
        return self._backend.delete(self._name(key))

    async def apop_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            return await self._backend.apop_bytes(self._name(key))
        return await self._backend.apop_bytes(self._name(key), max_value_bytes=limit)

    def pop_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            return self._backend.pop_bytes(self._name(key))
        return self._backend.pop_bytes(self._name(key), max_value_bytes=limit)

    async def attl(self, key: str) -> float | None:
        return await self._backend.attl(self._name(key))

    def ttl(self, key: str) -> float | None:
        return self._backend.ttl(self._name(key))

    async def aping(self) -> bool:
        return await self._backend.aping()

    def ping(self) -> bool:
        return self._backend.ping()

    # The hash operations go to the backend so that a backend with native
    # hashes (Redis) keeps them as hashes.
    async def aset_hash(
        self,
        key: str,
        fields: Mapping[str, str],
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            await self._backend.aset_hash(self._name(key), fields, ttl=ttl)
        else:
            await self._backend.aset_hash(
                self._name(key), fields, ttl=ttl, max_value_bytes=limit
            )

    def set_hash(
        self,
        key: str,
        fields: Mapping[str, str],
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            self._backend.set_hash(self._name(key), fields, ttl=ttl)
        else:
            self._backend.set_hash(
                self._name(key), fields, ttl=ttl, max_value_bytes=limit
            )

    async def aget_hash(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> dict[str, str] | None:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            return await self._backend.aget_hash(self._name(key))
        return await self._backend.aget_hash(self._name(key), max_value_bytes=limit)

    def get_hash(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> dict[str, str] | None:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            return self._backend.get_hash(self._name(key))
        return self._backend.get_hash(self._name(key), max_value_bytes=limit)

    async def apop_hash(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> dict[str, str] | None:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            return await self._backend.apop_hash(self._name(key))
        return await self._backend.apop_hash(self._name(key), max_value_bytes=limit)

    def pop_hash(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> dict[str, str] | None:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            return self._backend.pop_hash(self._name(key))
        return self._backend.pop_hash(self._name(key), max_value_bytes=limit)

    async def aexists(self, key: str) -> bool:
        return await self._backend.aexists(self._name(key))

    def exists(self, key: str) -> bool:
        return self._backend.exists(self._name(key))

    async def aexpire(self, key: str, ttl: float | timedelta) -> bool:
        return await self._backend.aexpire(self._name(key), ttl)

    def expire(self, key: str, ttl: float | timedelta) -> bool:
        return self._backend.expire(self._name(key), ttl)

    async def aset_bytes_when(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        nx: bool = False,
        xx: bool = False,
        max_value_bytes: int | None = None,
    ) -> bool:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            return await self._backend.aset_bytes_when(
                self._name(key), value, ttl=ttl, nx=nx, xx=xx
            )
        return await self._backend.aset_bytes_when(
            self._name(key),
            value,
            ttl=ttl,
            nx=nx,
            xx=xx,
            max_value_bytes=limit,
        )

    def set_bytes_when(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        nx: bool = False,
        xx: bool = False,
        max_value_bytes: int | None = None,
    ) -> bool:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            return self._backend.set_bytes_when(
                self._name(key), value, ttl=ttl, nx=nx, xx=xx
            )
        return self._backend.set_bytes_when(
            self._name(key),
            value,
            ttl=ttl,
            nx=nx,
            xx=xx,
            max_value_bytes=limit,
        )

    async def aupdate_hash(
        self,
        key: str,
        fields: Mapping[str, str],
        *,
        max_value_bytes: int | None = None,
    ) -> bool:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            return await self._backend.aupdate_hash(self._name(key), fields)
        return await self._backend.aupdate_hash(
            self._name(key), fields, max_value_bytes=limit
        )

    def update_hash(
        self,
        key: str,
        fields: Mapping[str, str],
        *,
        max_value_bytes: int | None = None,
    ) -> bool:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            return self._backend.update_hash(self._name(key), fields)
        return self._backend.update_hash(self._name(key), fields, max_value_bytes=limit)

    async def ascan(self, prefix: str = "", *, limit: int = 100) -> list[str]:
        full_prefix = f"{self._prefix}:{prefix}" if prefix else f"{self._prefix}:"
        found = await self._backend.ascan(full_prefix, limit=limit)
        strip = f"{self._prefix}:"
        return [item.removeprefix(strip) for item in found]

    def scan(self, prefix: str = "", *, limit: int = 100) -> list[str]:
        return run_sync(self.ascan(prefix, limit=limit))

    async def aupdate_bytes(
        self,
        key: str,
        update: Callable[[bytes | None], bytes],
        *,
        ttl: float | timedelta,
        attempts: int = 5,
        max_value_bytes: int | None = None,
    ) -> bytes:
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            return await self._backend.aupdate_bytes(
                self._name(key), update, ttl=ttl, attempts=attempts
            )
        return await self._backend.aupdate_bytes(
            self._name(key),
            update,
            ttl=ttl,
            attempts=attempts,
            max_value_bytes=limit,
        )

    async def apublish(
        self,
        channel: str,
        message: bytes | str,
        *,
        max_value_bytes: int | None = None,
    ) -> int:
        # A channel is not a key: subscribers need the name exactly as written.
        limit = self._resolve_limit(max_value_bytes)
        if limit is None:
            return await self._backend.apublish(channel, message)
        return await self._backend.apublish(channel, message, max_value_bytes=limit)


class MemoryCache(Cache):
    """Rust-backed bounded cache; state belongs to this worker process."""

    def __init__(
        self,
        max_entries: int = 10_000,
        max_bytes: int = 64 * 1024 * 1024,
        max_value_bytes: int | None = None,
    ) -> None:
        super().__init__()
        _positive_limit(max_entries, "max_entries")
        _positive_limit(max_bytes, "max_bytes")
        self._max_bytes = max_bytes
        value_limit = min(DEFAULT_MAX_VALUE_BYTES, max_bytes)
        if max_value_bytes is not None:
            value_limit = self._validate_limit(max_value_bytes)
        self.max_value_bytes = value_limit
        self._native = core.MemoryCache(max_entries, max_bytes)
        self._max_entries = max_entries
        # The native cache has no TTL read, so deadlines are kept beside it.
        self._deadlines: dict[str, float] = {}
        self._lock = threading.Lock()

    def _validate_limit(self, limit: int) -> int:
        _positive_limit(limit, "max_value_bytes")
        if limit > self._max_bytes:
            raise ValueError("max_value_bytes must be within max_bytes")
        return limit

    def _limit(self, max_value_bytes: int | None) -> int:
        if max_value_bytes is None:
            return self.max_value_bytes
        return self._validate_limit(max_value_bytes)

    async def aget_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        return self.get_bytes(key, max_value_bytes=max_value_bytes)

    def get_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        limit = self._limit(max_value_bytes)
        raw = self._native.get(self._name(key))
        if raw is not None and len(raw) > limit:
            raise CacheValueTooLarge
        return raw

    async def aset_bytes(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        self.set_bytes(key, value, ttl=ttl, max_value_bytes=max_value_bytes)

    def set_bytes(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        if len(value) > self._limit(max_value_bytes):
            raise CacheValueTooLarge
        full_key = self._name(key)
        seconds = _ttl_seconds(ttl)
        with self._lock:
            self._native.set(full_key, bytes(value), seconds)
            self._deadlines[full_key] = time.monotonic() + seconds
            if len(self._deadlines) > 2 * self._max_entries:
                self._sweep_deadlines()

    def _sweep_deadlines(self) -> None:
        """Forget deadlines of entries the native cache evicted or expired."""
        for name in [n for n in self._deadlines if self._native.get(n) is None]:
            self._deadlines.pop(name, None)

    async def adelete(self, key: str) -> bool:
        return self.delete(key)

    def delete(self, key: str) -> bool:
        full_key = self._name(key)
        with self._lock:
            self._deadlines.pop(full_key, None)
            return self._native.delete(full_key)

    async def aexists(self, key: str) -> bool:
        return self._native.get(self._name(key)) is not None

    async def apop_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        return self.pop_bytes(key, max_value_bytes=max_value_bytes)

    def pop_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        limit = self._limit(max_value_bytes)
        full_key = self._name(key)
        with self._lock:
            raw = self._native.get(full_key)
            if raw is None:
                return None
            if len(raw) > limit:
                raise CacheValueTooLarge
            if not self._native.delete(full_key):
                return None
            self._deadlines.pop(full_key, None)
            return raw

    async def attl(self, key: str) -> float | None:
        return self.ttl(key)

    def ttl(self, key: str) -> float | None:
        full_key = self._name(key)
        with self._lock:
            deadline = self._deadlines.get(full_key)
            if deadline is None or self._native.get(full_key) is None:
                self._deadlines.pop(full_key, None)
                return None
            return max(deadline - time.monotonic(), 0.0)

    async def aexpire(self, key: str, ttl: float | timedelta) -> bool:
        return self.expire(key, ttl)

    def expire(self, key: str, ttl: float | timedelta) -> bool:
        full_key = self._name(key)
        seconds = _ttl_seconds(ttl)
        with self._lock:
            raw = self._native.get(full_key)
            if raw is None:
                self._deadlines.pop(full_key, None)
                return False
            self._native.set(full_key, raw, seconds)
            self._deadlines[full_key] = time.monotonic() + seconds
            return True

    async def aset_bytes_when(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        nx: bool = False,
        xx: bool = False,
        max_value_bytes: int | None = None,
    ) -> bool:
        return self.set_bytes_when(
            key,
            value,
            ttl=ttl,
            nx=nx,
            xx=xx,
            max_value_bytes=max_value_bytes,
        )

    def set_bytes_when(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        nx: bool = False,
        xx: bool = False,
        max_value_bytes: int | None = None,
    ) -> bool:
        if nx and xx:
            raise ValueError("nx and xx cannot both be True")
        if len(value) > self._limit(max_value_bytes):
            raise CacheValueTooLarge
        full_key = self._name(key)
        seconds = _ttl_seconds(ttl)
        with self._lock:
            exists = self._native.get(full_key) is not None
            if (nx and exists) or (xx and not exists):
                return False
            self._native.set(full_key, bytes(value), seconds)
            self._deadlines[full_key] = time.monotonic() + seconds
            if len(self._deadlines) > 2 * self._max_entries:
                self._sweep_deadlines()
            return True

    async def _areplace_bytes(
        self,
        key: str,
        old: bytes | None,
        new: bytes,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> bool:
        if len(new) > self._limit(max_value_bytes):
            raise CacheValueTooLarge
        full_key = self._name(key)
        seconds = _ttl_seconds(ttl)
        with self._lock:
            if self._native.get(full_key) != old:
                return False
            self._native.set(full_key, new, seconds)
            self._deadlines[full_key] = time.monotonic() + seconds
            if len(self._deadlines) > 2 * self._max_entries:
                self._sweep_deadlines()
            return True

    async def aupdate_hash(
        self,
        key: str,
        fields: Mapping[str, str],
        *,
        max_value_bytes: int | None = None,
    ) -> bool:
        return self.update_hash(key, fields, max_value_bytes=max_value_bytes)

    def update_hash(
        self,
        key: str,
        fields: Mapping[str, str],
        *,
        max_value_bytes: int | None = None,
    ) -> bool:
        _check_fields(fields)
        limit = self._limit(max_value_bytes)
        full_key = self._name(key)
        with self._lock:
            raw = self._native.get(full_key)
            if raw is None:
                return False
            current = _decode_hash(raw)
            assert current is not None  # noqa: S101 - raw was checked non-None
            merged = {**current, **fields}
            encoded = _hash_bytes(merged)
            if len(encoded) > limit:
                raise CacheValueTooLarge
            deadline = self._deadlines.get(full_key)
            seconds = (
                max(deadline - time.monotonic(), 0.001) if deadline is not None else 1.0
            )
            self._native.set(full_key, encoded, seconds)
            return True

    async def ascan(self, prefix: str = "", *, limit: int = 100) -> list[str]:
        return self.scan(prefix, limit=limit)

    def _scan_prefix(self, prefix: str) -> str:
        if prefix:
            return self._name(prefix)
        return f"{self._prefix}:" if self._prefix else ""

    def scan(self, prefix: str = "", *, limit: int = 100) -> list[str]:
        bounded = _checked_scan_limit(limit)
        return self._native.scan_keys(self._scan_prefix(prefix), bounded)


class DatabaseCache(Cache):
    """Shared DB cache using an explicit ``hinoki_cache`` migration."""

    def __init__(
        self,
        database: Database | None = None,
        *,
        max_value_bytes: int | None = None,
    ) -> None:
        super().__init__()
        self._database = database
        self._configured_database = database is not None
        self._explicit_max_value_bytes = max_value_bytes
        self.max_value_bytes = self._resolve_default_limit()

    def _max_ceiling(self) -> int:
        if getattr(self._database, "dialect", None) in {"mysql", "mariadb"}:
            return MAX_MYSQL_VALUE_BYTES
        return MAX_DATABASE_VALUE_BYTES

    def _resolve_default_limit(self) -> int:
        if self._explicit_max_value_bytes is not None:
            return self._validate_limit(self._explicit_max_value_bytes)
        return min(DEFAULT_MAX_VALUE_BYTES, self._max_ceiling())

    def _validate_limit(self, limit: int) -> int:
        _positive_limit(limit, "max_value_bytes")
        ceiling = self._max_ceiling()
        if limit > ceiling:
            raise ValueError(f"max_value_bytes must be at most {ceiling}")
        return limit

    def _limit(self, max_value_bytes: int | None) -> int:
        if max_value_bytes is None:
            return self.max_value_bytes
        return self._validate_limit(max_value_bytes)

    @property
    def database(self) -> Database:
        if self._database is None:
            raise CacheUnavailable(
                "DatabaseCache has no Database", cause="unconfigured"
            )
        return self._database

    def _sql(self, sql: str) -> str:
        return numbered_placeholders(self.database.dialect, sql)

    async def _execute(self, sql: str, *params: Param) -> int:
        return await self.database.aexecute(self._sql(sql), *params)

    async def _fetch(self, sql: str, *params: Param) -> list[Row]:
        return await self.database.afetch(self._sql(sql), *params)

    async def _fetch_one(self, sql: str, *params: Param) -> Row | None:
        return await self.database.afetch_one(self._sql(sql), *params)

    def bind(self, database: Database) -> None:
        if not self._configured_database:
            previous = self._database
            self._database = database
            try:
                self.max_value_bytes = self._resolve_default_limit()
            except ValueError:
                self._database = previous
                raise

    def unbind(self) -> None:
        if not self._configured_database:
            self._database = None
            self.max_value_bytes = self._resolve_default_limit()

    async def aget_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        found = await self._live_row(
            self._name(key), limit=self._limit(max_value_bytes)
        )
        return None if found is None else found[1]

    async def _live_row(
        self, full_key: str, *, limit: int | None = None
    ) -> tuple[Row, bytes] | None:
        row = await _cache_db(
            self._fetch_one(
                "SELECT value_hex, expires_at FROM hinoki_cache WHERE cache_key = ?",
                full_key,
            )
        )
        if row is None:
            return None
        expires = _datetime(row["expires_at"])
        if expires <= utc_now():
            await self._delete_observed(full_key, row)
            return None
        try:
            value = bytes.fromhex(row["value_hex"])
        except (TypeError, ValueError):
            raise CacheDecodeError("stored bytes are invalid") from None
        if limit is not None and len(value) > limit:
            raise CacheValueTooLarge
        return row, value

    async def apop_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        limit = self._limit(max_value_bytes)
        full_key = self._name(key)
        for _ in range(8):
            found = await self._live_row(full_key, limit=limit)
            if found is None:
                return None
            row, value = found
            removed = await _cache_db(
                self._execute(
                    "DELETE FROM hinoki_cache WHERE cache_key = ? "
                    "AND value_hex = ? AND expires_at = ? AND expires_at > ?",
                    full_key,
                    row["value_hex"],
                    row["expires_at"],
                    utc_now().isoformat(),
                )
            )
            if removed:
                return value
        raise CacheUnavailable("cache consume contention", cause="contention")

    def pop_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        return run_sync(self.apop_bytes(key, max_value_bytes=max_value_bytes))

    async def attl(self, key: str) -> float | None:
        found = await self._live_row(self._name(key))
        if found is None:
            return None
        return (_datetime(found[0]["expires_at"]) - utc_now()).total_seconds()

    def ttl(self, key: str) -> float | None:
        return run_sync(self.attl(key))

    async def aping(self) -> bool:
        try:
            await self._fetch_one("SELECT 1 AS ok")
        except Exception:
            return False
        return True

    def ping(self) -> bool:
        return run_sync(self.aping())

    async def _delete_observed(self, key: str, row: Row) -> None:
        await _cache_db(
            self._execute(
                "DELETE FROM hinoki_cache WHERE cache_key = ? "
                "AND value_hex = ? AND expires_at = ?",
                key,
                row["value_hex"],
                row["expires_at"],
            )
        )

    def get_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        return run_sync(self.aget_bytes(key, max_value_bytes=max_value_bytes))

    async def aset_bytes(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        full_key = self._name(key)
        if len(value) > self._limit(max_value_bytes):
            raise CacheValueTooLarge
        expiry = (utc_now() + timedelta(seconds=_ttl_seconds(ttl))).isoformat()
        sql = (
            MYSQL_UPSERT
            if self.database.dialect in {"mysql", "mariadb"}
            else SQLITE_UPSERT
        )
        await _cache_db(self._execute(sql, full_key, bytes(value).hex(), expiry))

    def set_bytes(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        run_sync(self.aset_bytes(key, value, ttl=ttl, max_value_bytes=max_value_bytes))

    async def adelete(self, key: str) -> bool:
        return bool(
            await _cache_db(
                self._execute(
                    "DELETE FROM hinoki_cache WHERE cache_key = ?", self._name(key)
                )
            )
        )

    def delete(self, key: str) -> bool:
        return run_sync(self.adelete(key))

    async def purge_expired(self, now: datetime | None = None) -> int:
        return await _cache_db(
            self._execute(
                "DELETE FROM hinoki_cache WHERE expires_at <= ?",
                (now or utc_now()).isoformat(),
            )
        )

    async def aexists(self, key: str) -> bool:
        return await self._live_row(self._name(key)) is not None

    async def aexpire(self, key: str, ttl: float | timedelta) -> bool:
        full_key = self._name(key)
        now = utc_now()
        expiry = (now + timedelta(seconds=_ttl_seconds(ttl))).isoformat()
        updated = await _cache_db(
            self._execute(
                "UPDATE hinoki_cache SET expires_at = ? "
                "WHERE cache_key = ? AND expires_at > ?",
                expiry,
                full_key,
                now.isoformat(),
            )
        )
        return bool(updated)

    async def aset_bytes_when(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        nx: bool = False,
        xx: bool = False,
        max_value_bytes: int | None = None,
    ) -> bool:
        if nx and xx:
            raise ValueError("nx and xx cannot both be True")
        limit = self._limit(max_value_bytes)
        if len(value) > limit:
            raise CacheValueTooLarge
        if not nx and not xx:
            await self.aset_bytes(key, value, ttl=ttl, max_value_bytes=limit)
            return True
        full_key = self._name(key)
        now = utc_now()
        expiry = (now + timedelta(seconds=_ttl_seconds(ttl))).isoformat()
        if nx:
            return await self._insert_absent(full_key, bytes(value).hex(), now, expiry)
        updated = await _cache_db(
            self._execute(
                "UPDATE hinoki_cache SET value_hex = ?, expires_at = ? "
                "WHERE cache_key = ? AND expires_at > ?",
                bytes(value).hex(),
                expiry,
                full_key,
                now.isoformat(),
            )
        )
        return bool(updated)

    async def aupdate_hash(
        self,
        key: str,
        fields: Mapping[str, str],
        *,
        max_value_bytes: int | None = None,
    ) -> bool:
        _check_fields(fields)
        limit = self._limit(max_value_bytes)
        full_key = self._name(key)
        for _ in range(8):
            found = await self._live_row(full_key, limit=limit)
            if found is None:
                return False
            row, raw = found
            current = _decode_hash(raw)
            assert current is not None  # noqa: S101 - raw was checked non-None
            encoded = _hash_bytes({**current, **fields})
            if len(encoded) > limit:
                raise CacheValueTooLarge
            updated = await _cache_db(
                self._execute(
                    "UPDATE hinoki_cache SET value_hex = ? "
                    "WHERE cache_key = ? AND expires_at = ? AND value_hex = ? "
                    "AND expires_at > ?",
                    encoded.hex(),
                    full_key,
                    row["expires_at"],
                    row["value_hex"],
                    utc_now().isoformat(),
                )
            )
            if updated:
                return True
        raise CacheUnavailable("cache update contention", cause="contention")

    async def _areplace_bytes(
        self,
        key: str,
        old: bytes | None,
        new: bytes,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> bool:
        if len(new) > self._limit(max_value_bytes):
            raise CacheValueTooLarge
        full_key = self._name(key)
        now = utc_now()
        expiry = (now + timedelta(seconds=_ttl_seconds(ttl))).isoformat()
        if old is None:
            return await self._insert_absent(full_key, new.hex(), now, expiry)
        return bool(
            await _cache_db(
                self._execute(
                    "UPDATE hinoki_cache SET value_hex = ?, expires_at = ? "
                    "WHERE cache_key = ? AND value_hex = ? AND expires_at > ?",
                    new.hex(),
                    expiry,
                    full_key,
                    old.hex(),
                    now.isoformat(),
                )
            )
        )

    async def _insert_absent(
        self, full_key: str, value: str, now: datetime, expiry: str
    ) -> bool:
        """Store a value unless the key holds one that has not expired."""
        moment = now.isoformat()
        if self.database.dialect in {"mysql", "mariadb"}:
            stored = self._execute(
                MYSQL_INSERT_ABSENT, full_key, value, expiry, moment, moment
            )
        else:
            stored = self._execute(
                SQLITE_INSERT_ABSENT, full_key, value, expiry, moment
            )
        return bool(await _cache_db(stored))

    def _scan_prefix(self, prefix: str) -> str:
        if prefix:
            return self._name(prefix)
        return f"{self._prefix}:" if self._prefix else ""

    async def ascan(self, prefix: str = "", *, limit: int = 100) -> list[str]:
        bounded = _checked_scan_limit(limit)
        full_prefix = self._scan_prefix(prefix)
        if self.database.dialect in {"mysql", "mariadb"}:
            predicate = "BINARY substr(cache_key, 1, ?) = BINARY ?"
        elif self.database.dialect == "postgres":
            predicate = 'substr(cache_key, 1, ?) COLLATE "C" = ?'
        else:
            predicate = "substr(cache_key, 1, ?) COLLATE BINARY = ?"
        rows = await _cache_db(
            self._fetch(
                "SELECT cache_key FROM hinoki_cache WHERE "  # noqa: S608 - fixed dialect predicate
                f"{predicate} AND expires_at > ? ORDER BY cache_key LIMIT ?",
                len(full_prefix),
                full_prefix,
                utc_now().isoformat(),
                bounded,
            )
        )
        return [str(row["cache_key"]) for row in rows]


class RedisCache(Cache):
    """Shared Redis backend over a small bounded RESP2 client (no dependency).

    Connections are opened lazily on the event loop that first uses the cache
    and closed by ``aclose`` (``CacheModule`` calls it at shutdown). Hashes are
    native Redis hashes, so another service can read the same keys. ``apublish``
    sends on a channel; subscribing, Cluster and Sentinel are not supported.
    """

    def __init__(
        self,
        url: str,
        *,
        tls: bool | None = None,
        pool_size: int = 8,
        timeout: float | timedelta = 2.0,
        max_value_bytes: int = DEFAULT_MAX_VALUE_BYTES,
    ) -> None:
        super().__init__()
        _positive_limit(pool_size, "pool_size")
        self.max_value_bytes = self._validate_limit(max_value_bytes)
        seconds = timeout.total_seconds() if isinstance(timeout, timedelta) else timeout
        if isinstance(seconds, bool) or not seconds > 0:
            raise ValueError("timeout must be positive")
        self._native = core.RedisClient(
            url, tls=tls, pool_size=pool_size, timeout=float(seconds)
        )
        self._loop: asyncio.AbstractEventLoop | None = None

    def _validate_limit(self, limit: int) -> int:
        _positive_limit(limit, "max_value_bytes")
        if limit > MAX_REDIS_VALUE_BYTES:
            raise ValueError(f"max_value_bytes must be at most {MAX_REDIS_VALUE_BYTES}")
        return limit

    def _limit(self, max_value_bytes: int | None) -> int:
        if max_value_bytes is None:
            return self.max_value_bytes
        return self._validate_limit(max_value_bytes)

    def _bind_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise RuntimeError("a RedisCache pool cannot be shared across event loops")

    async def _run[T](
        self, operation: Awaitable[T], op: str, target: str = "", **detail: int
    ) -> T:
        """Await one native call; the open journal entry, if any, gets the
        operation, the masked key or channel and the outcome."""
        self._bind_loop()
        try:
            result = await operation
        except (RuntimeError, ValueError) as exc:
            err, tag = _classify(exc)
            log.warning("redis cache error: %s", tag)
            journal.note_effect(
                "redis",
                op,
                target,
                error=type(err).__name__,
                detail={"cause": tag, **detail},
            )
            raise err from None
        journal.note_effect("redis", op, target, detail=detail)
        return result

    async def aclose(self) -> None:
        self._loop = None
        await self._native.aclose()

    async def aget_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        limit = self._limit(max_value_bytes)
        reply = await self._run(self._native.get_bytes(self._name(key)), "get", key)
        return self._value(reply, limit=limit)

    def _value(self, reply: object, *, limit: int) -> bytes | None:
        if reply is None:
            return None
        if not isinstance(reply, bytes):
            raise CacheDecodeError("unexpected Redis reply")
        if len(reply) > limit:
            raise CacheValueTooLarge
        return reply

    def get_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        return run_sync(self.aget_bytes(key, max_value_bytes=max_value_bytes))

    async def aset_bytes(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        full_key = self._name(key)
        if len(value) > self._limit(max_value_bytes):
            raise CacheValueTooLarge
        await self._run(
            self._native.set_bytes(full_key, bytes(value), _ttl_millis(ttl)),
            "set",
            key,
            bytes=len(value),
            ttl_ms=_ttl_millis(ttl),
        )

    def set_bytes(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        run_sync(self.aset_bytes(key, value, ttl=ttl, max_value_bytes=max_value_bytes))

    async def adelete(self, key: str) -> bool:
        return await self._run(self._native.delete(self._name(key)), "delete", key)

    def delete(self, key: str) -> bool:
        return run_sync(self.adelete(key))

    async def apop_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        limit = self._limit(max_value_bytes)
        too_large, reply = await self._run(
            self._native.pop_bytes(self._name(key), limit), "pop", key
        )
        if too_large:
            raise CacheValueTooLarge
        return self._value(reply, limit=limit)

    def pop_bytes(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> bytes | None:
        return run_sync(self.apop_bytes(key, max_value_bytes=max_value_bytes))

    async def attl(self, key: str) -> float | None:
        return await self._run(self._native.ttl(self._name(key)), "ttl", key)

    def ttl(self, key: str) -> float | None:
        return run_sync(self.attl(key))

    async def aping(self) -> bool:
        try:
            return await self._run(self._native.ping(), "ping")
        except (CacheUnavailable, CacheCommandError):
            return False

    def ping(self) -> bool:
        return run_sync(self.aping())

    async def aset_hash(
        self,
        key: str,
        fields: Mapping[str, str],
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        full_key = self._name(key)
        _check_fields(fields)
        total_bytes = sum(len(k.encode()) + len(v.encode()) for k, v in fields.items())
        if total_bytes > self._limit(max_value_bytes):
            raise CacheValueTooLarge
        if len(fields) * 2 > MAX_ARRAY_ITEMS:
            raise CacheValueTooLarge
        flat: list[str] = []
        for name, value in fields.items():
            flat.extend((name, value))
        await self._run(
            self._native.set_hash(full_key, flat, _ttl_millis(ttl)), "hset", key
        )

    def set_hash(
        self,
        key: str,
        fields: Mapping[str, str],
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> None:
        run_sync(self.aset_hash(key, fields, ttl=ttl, max_value_bytes=max_value_bytes))

    async def aget_hash(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> dict[str, str] | None:
        if max_value_bytes is not None:
            self._validate_limit(max_value_bytes)
        reply = await self._run(self._native.get_hash(self._name(key)), "hget", key)
        return _hash_reply(reply)

    def get_hash(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> dict[str, str] | None:
        return run_sync(self.aget_hash(key, max_value_bytes=max_value_bytes))

    async def apop_hash(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> dict[str, str] | None:
        if max_value_bytes is not None:
            self._validate_limit(max_value_bytes)
        reply = await self._run(self._native.pop_hash(self._name(key)), "hpop", key)
        return _hash_reply(reply)

    def pop_hash(
        self, key: str, *, max_value_bytes: int | None = None
    ) -> dict[str, str] | None:
        return run_sync(self.apop_hash(key, max_value_bytes=max_value_bytes))

    async def aexists(self, key: str) -> bool:
        return await self._run(self._native.exists(self._name(key)), "exists", key)

    async def aexpire(self, key: str, ttl: float | timedelta) -> bool:
        return await self._run(
            self._native.expire(self._name(key), _ttl_millis(ttl)), "expire", key
        )

    async def aset_bytes_when(
        self,
        key: str,
        value: bytes,
        *,
        ttl: float | timedelta,
        nx: bool = False,
        xx: bool = False,
        max_value_bytes: int | None = None,
    ) -> bool:
        if nx and xx:
            raise ValueError("nx and xx cannot both be True")
        if len(value) > self._limit(max_value_bytes):
            raise CacheValueTooLarge
        mode = "nx" if nx else ("xx" if xx else "")
        return await self._run(
            self._native.set_bytes_when(
                self._name(key), bytes(value), _ttl_millis(ttl), mode
            ),
            "set_" + (mode or "always"),
            key,
            bytes=len(value),
            ttl_ms=_ttl_millis(ttl),
        )

    async def aupdate_hash(
        self,
        key: str,
        fields: Mapping[str, str],
        *,
        max_value_bytes: int | None = None,
    ) -> bool:
        _check_fields(fields)
        total_bytes = sum(len(k.encode()) + len(v.encode()) for k, v in fields.items())
        if total_bytes > self._limit(max_value_bytes):
            raise CacheValueTooLarge
        if len(fields) * 2 > MAX_ARRAY_ITEMS:
            raise CacheValueTooLarge
        full_key = self._name(key)
        flat: list[str] = []
        for name, value in fields.items():
            flat.extend((name, value))
        return await self._run(self._native.update_hash(full_key, flat), "hupdate", key)

    async def _areplace_bytes(
        self,
        key: str,
        old: bytes | None,
        new: bytes,
        *,
        ttl: float | timedelta,
        max_value_bytes: int | None = None,
    ) -> bool:
        if len(new) > self._limit(max_value_bytes):
            raise CacheValueTooLarge
        return await self._run(
            self._native.replace_bytes(self._name(key), old, new, _ttl_millis(ttl)),
            "replace",
            key,
            bytes=len(new),
            ttl_ms=_ttl_millis(ttl),
        )

    async def apublish(
        self,
        channel: str,
        message: bytes | str,
        *,
        max_value_bytes: int | None = None,
    ) -> int:
        if not channel:
            raise ValueError("a channel name cannot be empty")
        payload = message.encode() if isinstance(message, str) else bytes(message)
        if len(payload) > self._limit(max_value_bytes):
            raise CacheValueTooLarge
        return await self._run(
            self._native.publish(channel, payload),
            "publish",
            channel,
            bytes=len(payload),
        )

    def _scan_prefix(self, prefix: str) -> str:
        if prefix:
            return self._name(prefix)
        return f"{self._prefix}:" if self._prefix else ""

    async def ascan(self, prefix: str = "", *, limit: int = 100) -> list[str]:
        bounded = _checked_scan_limit(limit)
        full_prefix = self._scan_prefix(prefix)
        return await self._run(
            self._native.scan_keys(full_prefix, bounded), "scan", prefix
        )


def _check_attempts(attempts: int) -> None:
    if isinstance(attempts, bool) or not 1 <= attempts <= MAX_UPDATE_ATTEMPTS:
        raise ValueError(f"attempts must be 1-{MAX_UPDATE_ATTEMPTS}")


def _classify(error: Exception) -> tuple[CacheError, str]:
    prefix, _, rest = str(error).partition(":")
    if prefix == "auth":
        code = _normalize_command_kind(rest.split(" ", 1)[0])
        return CacheUnavailable(cause="auth", reply_code=code), f"auth:{code}"
    if prefix in _UNAVAILABLE_PREFIXES:
        return CacheUnavailable(cause=_UNAVAILABLE_PREFIXES[prefix]), prefix
    if prefix == "command":
        kind = _normalize_command_kind(rest.split(" ", 1)[0])
        if kind in _LOADING_COMMANDS:
            exc: CacheError = CacheUnavailable(cause="loading", reply_code=kind)
        elif kind in _AUTH_COMMANDS:
            exc = CacheUnavailable(cause="auth", reply_code=kind)
        else:
            exc = CacheCommandError(kind=kind)
        return exc, f"command:{kind}"
    return CacheUnavailable(cause="backend"), "backend"


def _ttl_millis(ttl: float | timedelta) -> int:
    return max(1, round(_ttl_seconds(ttl) * 1000))


def _hash_reply(reply: object) -> dict[str, str] | None:
    if not isinstance(reply, list) or not reply:
        return None
    try:
        items = [item.decode() for item in reply if isinstance(item, bytes)]
    except UnicodeDecodeError:
        raise CacheDecodeError("stored hash is not UTF-8") from None
    if len(items) != len(reply) or len(items) % 2:
        raise CacheDecodeError("unexpected Redis reply")
    return dict(zip(items[::2], items[1::2], strict=True))


async def _cache_db[T](operation: Awaitable[T]) -> T:
    try:
        return await operation
    except CacheError:
        raise
    except Exception as exc:
        log.warning("cache database operation failed: %s", type(exc).__name__)
        raise CacheUnavailable(cause="backend") from None


def _datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            raise CacheDecodeError("stored expiry is invalid") from None
    raise CacheDecodeError("stored expiry is invalid")


def _backend_cache(cache: Cache) -> Cache:
    while isinstance(cache, _NamespacedCache):
        cache = cache._backend
    return cache


class CacheModule(Module):
    """Provides a worker-owned cache backend to annotated route handlers."""

    name = "cache"

    def __init__(self, cache: Cache) -> None:
        self.cache = cache
        backend = _backend_cache(cache)
        requirements = (
            (DatabaseModule,)
            if isinstance(backend, DatabaseCache) and backend._database is None
            else ()
        )
        object.__setattr__(self, "requires", requirements)

    @classmethod
    def from_settings(cls, settings: object) -> CacheModule:
        """The module for ``settings.cache`` (a ``CacheSettings``), so
        ``Hinoki(settings=...)`` installs it and ``CacheModule`` in ``modules=``
        works. Nothing connects until a worker starts."""
        group = getattr(settings, "cache", None)
        if not isinstance(group, CacheSettings):
            raise TypeError(
                "CacheModule needs a `cache: CacheSettings` field in the "
                "application's settings"
            )
        return cls(_cache_from_settings(group))

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        backend = _backend_cache(self.cache)
        bound = isinstance(backend, DatabaseCache) and not (
            backend._configured_database
        )
        if bound and isinstance(backend, DatabaseCache):
            backend.bind(ctx.get(Database))
        try:
            ctx.provide(Cache, self.cache)
            if type(self.cache) is not Cache:
                ctx.provide(type(self.cache), self.cache)
            yield
        finally:
            if bound and isinstance(backend, DatabaseCache):
                backend.unbind()
            if isinstance(backend, RedisCache):
                await backend.aclose()


def _cache_from_settings(group: CacheSettings) -> Cache:
    value_limit = group.max_value_bytes or DEFAULT_MAX_VALUE_BYTES
    if group.backend == "database":
        return DatabaseCache(max_value_bytes=value_limit)
    if group.backend == "memory":
        memory = group.memory
        return MemoryCache(
            max_entries=memory.max_entries or CACHE_DEFAULT_MAX_ENTRIES,
            max_bytes=memory.max_bytes or CACHE_DEFAULT_MAX_BYTES,
            # unset: MemoryCache's own default, 1 MiB or its whole budget
            max_value_bytes=group.max_value_bytes,
        )
    redis = group.redis
    url = cast(Secret, redis.url)  # CacheSettings refuses redis without a URL
    return RedisCache(
        url.reveal(),
        tls=redis.tls,
        pool_size=redis.pool_size or CACHE_DEFAULT_POOL_SIZE,
        timeout=redis.timeout or CACHE_DEFAULT_TIMEOUT,
        max_value_bytes=value_limit,
    )


def _checked_scan_limit(limit: int) -> int:
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_SCAN_LIMIT
    ):
        raise ValueError(f"limit must be 1-{MAX_SCAN_LIMIT}")
    return limit


def _encode_hash_field(value: object) -> str:
    if isinstance(value, Secret):
        raise ValueError(
            "HashRecord cannot store Secret values because they serialize masked"
        )
    if isinstance(value, bool):
        encoded = "1" if value else "0"
    elif isinstance(value, (datetime, date, dt_time)):
        encoded = value.isoformat()
    elif isinstance(value, Schema):
        encoded = core.encode_json(core.dump_for_storage(value)).decode()
    elif isinstance(value, (dict, list, tuple, set, frozenset)):
        encoded = core.encode_json(value).decode()
    elif isinstance(value, str):
        encoded = value
    else:
        encoded = str(value)
    return encoded


def _encode_record_field(ftype: FieldType, value: object) -> str:
    """One hash field. A ``JsonValue`` field, null and strings included, is
    written as the JSON it is."""
    if ftype.kind == "jsonvalue":
        return core.encode_json(value).decode()
    return _encode_hash_field(value)


def _is_json_ftype(ftype: FieldType) -> bool:
    if ftype.kind in {"dict", "map", "list", "schema", "tuple", "set", "jsonvalue"}:
        return True
    return any(
        _is_json_ftype(variant) if isinstance(variant, FieldType) else True
        for _, variant in ftype.variants
    )


def _resolve_cache(cache: Cache | None) -> Cache:
    return current_cache() if cache is None else cache


class HashRecord(Schema, config=SchemaConfig(coerce=Coerce.LAX)):
    """Typed Redis/cache hash record backed by a Hinoki ``Schema``.

    Subclasses declare ``namespace`` and ``ttl`` as class attributes.
    """

    namespace: ClassVar[str]
    ttl: ClassVar[float | timedelta]

    @classmethod
    def _store(cls, cache: Cache | None) -> Cache:
        # Checked here, not at class creation: the fields of a recursive or
        # generic record are only resolved on first use.
        secret = _secret_field(cls)
        if secret is not None:
            raise ValueError(
                f"{secret} is a Secret field; HashRecord cannot store secrets "
                "because they serialize masked"
            )
        ns = getattr(cls, "namespace", "")
        if not isinstance(ns, str) or not ns:
            raise ValueError(f"{cls.__name__} must define a non-empty namespace")
        ttl = getattr(cls, "ttl", None)
        if ttl is None:
            raise ValueError(f"{cls.__name__} must define a positive ttl")
        _ttl_seconds(ttl)
        return _resolve_cache(cache).namespace(ns)

    def _to_hash_fields(self) -> dict[str, str]:
        fields: dict[str, str] = {}
        for name, spec in type(self).specs().items():
            value = getattr(self, name)
            if value is not None or spec.ftype.kind == "jsonvalue":
                fields[name] = _encode_record_field(spec.ftype, value)
        return fields

    @classmethod
    def _from_hash_fields(cls, raw: dict[str, str]) -> Self:
        specs = cls.specs()
        data: dict[str, object] = {}
        for key, value in raw.items():
            spec = specs.get(key)
            if spec is not None and _is_json_ftype(spec.ftype):
                data[key] = _decode_json(value.encode())
            else:
                data[key] = value
        try:
            return cls.validate(data)
        except ValidationError:
            raise CacheDecodeError("stored hash record is invalid") from None

    async def acreate(
        self, key: str | None = None, *, cache: Cache | None = None
    ) -> str:
        resolved_key = secrets.token_urlsafe(18) if key is None else key
        await (
            type(self)
            ._store(cache)
            .aset_hash(resolved_key, self._to_hash_fields(), ttl=type(self).ttl)
        )
        return resolved_key

    def create(self, key: str | None = None, *, cache: Cache | None = None) -> str:
        return run_sync(self.acreate(key, cache=cache))

    @classmethod
    async def aget(cls, key: str, *, cache: Cache | None = None) -> Self | None:
        raw = await cls._store(cache).aget_hash(key)
        return None if raw is None else cls._from_hash_fields(raw)

    @classmethod
    def get(cls, key: str, *, cache: Cache | None = None) -> Self | None:
        return run_sync(cls.aget(key, cache=cache))

    @classmethod
    async def aread(cls, key: str, *, cache: Cache | None = None) -> Self:
        found = await cls.aget(key, cache=cache)
        if found is None:
            raise CacheRecordNotFound(f"{cls.__name__} record not found")
        return found

    @classmethod
    def read(cls, key: str, *, cache: Cache | None = None) -> Self:
        return run_sync(cls.aread(key, cache=cache))

    @classmethod
    async def aupdate(
        cls, key: str, *, cache: Cache | None = None, **fields: object
    ) -> bool:
        if not fields:
            raise ValueError("update needs at least one field")
        specs = cls.specs()
        unknown = sorted(set(fields) - set(specs))
        if unknown:
            raise ValueError(f"{cls.__name__}: unknown fields {unknown}")
        supplied = {name: value for name, value in fields.items() if value is not None}
        if not supplied:
            raise ValueError("update needs at least one non-None field")
        store = cls._store(cache)
        raw = await store.aget_hash(key)
        if raw is None:
            return False
        current = cls._from_hash_fields(raw)
        values = core.dump_for_storage(current)
        values.update(supplied)
        try:
            validated = cls.validate(values)
        except ValidationError:
            raise ValueError("invalid hash record update") from None
        encoded = {
            name: _encode_record_field(specs[name].ftype, getattr(validated, name))
            for name in supplied
        }
        return await store.aupdate_hash(key, encoded)

    @classmethod
    def update(cls, key: str, *, cache: Cache | None = None, **fields: object) -> bool:
        return run_sync(cls.aupdate(key, cache=cache, **fields))

    @classmethod
    async def aconsume(cls, key: str, *, cache: Cache | None = None) -> Self | None:
        raw = await cls._store(cache).apop_hash(key)
        return None if raw is None else cls._from_hash_fields(raw)

    @classmethod
    def consume(cls, key: str, *, cache: Cache | None = None) -> Self | None:
        return run_sync(cls.aconsume(key, cache=cache))

    @classmethod
    async def adelete(cls, key: str, *, cache: Cache | None = None) -> bool:
        return await cls._store(cache).adelete(key)

    @classmethod
    def delete(cls, key: str, *, cache: Cache | None = None) -> bool:
        return run_sync(cls.adelete(key, cache=cache))

    @classmethod
    async def areset_ttl(
        cls,
        key: str,
        ttl: float | timedelta | None = None,
        *,
        cache: Cache | None = None,
    ) -> bool:
        target = cls.ttl if ttl is None else ttl
        return await cls._store(cache).aexpire(key, target)

    @classmethod
    def reset_ttl(
        cls,
        key: str,
        ttl: float | timedelta | None = None,
        *,
        cache: Cache | None = None,
    ) -> bool:
        return run_sync(cls.areset_ttl(key, ttl, cache=cache))

    @classmethod
    async def aremaining_seconds(
        cls, key: str, *, cache: Cache | None = None
    ) -> float | None:
        return await cls._store(cache).attl(key)

    @classmethod
    def remaining_seconds(cls, key: str, *, cache: Cache | None = None) -> float | None:
        return run_sync(cls.aremaining_seconds(key, cache=cache))

    @classmethod
    async def aexists(cls, key: str, *, cache: Cache | None = None) -> bool:
        return await cls._store(cache).aexists(key)

    @classmethod
    def exists(cls, key: str, *, cache: Cache | None = None) -> bool:
        return run_sync(cls.aexists(key, cache=cache))

    @classmethod
    async def ascan(
        cls, prefix: str = "", *, limit: int = 100, cache: Cache | None = None
    ) -> list[str]:
        return await cls._store(cache).ascan(prefix, limit=limit)

    @classmethod
    def scan(
        cls, prefix: str = "", *, limit: int = 100, cache: Cache | None = None
    ) -> list[str]:
        return run_sync(cls.ascan(prefix, limit=limit, cache=cache))


_UNIONS = (Union, UnionType)


def _value_type_argument(record: object) -> object:
    """The ``T`` written in ``ValueRecord[T](...)`` or in a subclass base."""
    alias = getattr(record, "__orig_class__", None)
    if get_origin(alias) is not ValueRecord:
        bases = (
            base
            for klass in type(record).__mro__
            for base in klass.__dict__.get("__orig_bases__", ())
        )
        alias = next((b for b in bases if get_origin(b) is ValueRecord), None)
    argument = next(iter(get_args(alias)), None)
    while isinstance(argument, TypeAliasType) or get_origin(argument) is Annotated:
        argument = (
            argument.__value__
            if isinstance(argument, TypeAliasType)
            else get_args(argument)[0]
        )
    return argument


def _names_a_schema(argument: object) -> bool:
    """Whether ``argument`` means schema values, or a name that cannot tell."""
    if isinstance(argument, ForwardRef):
        return argument.__forward_arg__ != "str"
    members = get_args(argument) if get_origin(argument) in _UNIONS else (argument,)
    return any(
        isinstance(kind, type) and issubclass(kind, Schema)
        for kind in (get_origin(member) or member for member in members)
    )


def _value_schema(argument: object, schema: type[Schema] | None) -> type[Schema] | None:
    """Reconcile the type argument of a ``ValueRecord`` with its ``schema=``."""
    if argument is str and schema is not None:
        raise TypeError(f"ValueRecord[str] cannot take schema={schema.__name__}")
    concrete = isinstance(argument, type) and issubclass(argument, Schema)
    if concrete and argument is not Schema:
        declared = cast("type[Schema]", argument)
        if schema is None:
            return declared
        if not issubclass(schema, declared):
            raise TypeError(
                f"ValueRecord[{declared.__name__}] cannot take schema={schema.__name__}"
            )
    elif schema is None and _names_a_schema(argument):
        raise TypeError("this ValueRecord stores a Schema; pass it as schema=")
    return schema


# What a ``ValueRecord`` stores. Python 3.12 has no syntax for a type parameter
# default, and only type checkers need it: an unannotated record is ``str``.
if TYPE_CHECKING:
    from typing_extensions import TypeVar as DefaultTypeVar

    ValueT = DefaultTypeVar("ValueT", bound=str | Schema, default=str)
else:
    ValueT = TypeVar("ValueT", bound=str | Schema)


class ValueRecord(Generic[ValueT]):  # noqa: UP046 - needs the default
    """Typed single-value record (``str`` or JSON ``Schema``) in a namespace."""

    def __init__(
        self,
        namespace: str,
        *,
        ttl: float | timedelta,
        schema: type[ValueT] | None = None,
    ) -> None:
        if not isinstance(namespace, str) or not namespace:
            raise ValueError("ValueRecord needs a non-empty namespace")
        _ttl_seconds(ttl)
        if schema is not None and not (
            isinstance(schema, type) and issubclass(schema, Schema)
        ):
            raise TypeError("schema must be a Schema subclass or None")
        self.namespace = namespace
        self.default_ttl = ttl
        self._given_schema = cast("type[Schema] | None", schema)

    @cached_property
    def schema(self) -> type[Schema] | None:
        """The stored ``Schema``, or ``None`` for ``str``.

        Resolved on first use: Python attaches the type argument of
        ``ValueRecord[T](...)`` only after ``__init__`` returns."""
        return _value_schema(_value_type_argument(self), self._given_schema)

    def _store(self, cache: Cache | None) -> Cache:
        return _resolve_cache(cache).namespace(self.namespace)

    def _encode(self, value: ValueT) -> bytes:
        if self.schema is None:
            if not isinstance(value, str):
                raise TypeError("ValueRecord without schema stores str")
            return value.encode()
        if not isinstance(value, self.schema):
            raise TypeError(f"expected a {self.schema.__name__} instance")
        return _schema_bytes(value)

    def _decode(self, raw: bytes | None) -> ValueT | None:
        if raw is None:
            return None
        if self.schema is None:
            try:
                decoded: object = raw.decode()
                return cast("ValueT", decoded)
            except UnicodeDecodeError:
                raise CacheDecodeError("stored value is not UTF-8") from None
        try:
            validated: object = self.schema.validate(_decode_json(raw))
            return cast("ValueT", validated)
        except ValidationError:
            raise CacheDecodeError("stored value record is invalid") from None

    async def aset(
        self,
        key: str,
        value: ValueT,
        *,
        nx: bool = False,
        xx: bool = False,
        ttl: float | timedelta | None = None,
        cache: Cache | None = None,
    ) -> bool:
        target = self.default_ttl if ttl is None else ttl
        return await self._store(cache).aset_bytes_when(
            key, self._encode(value), ttl=target, nx=nx, xx=xx
        )

    def set(
        self,
        key: str,
        value: ValueT,
        *,
        nx: bool = False,
        xx: bool = False,
        ttl: float | timedelta | None = None,
        cache: Cache | None = None,
    ) -> bool:
        return run_sync(self.aset(key, value, nx=nx, xx=xx, ttl=ttl, cache=cache))

    async def aget(self, key: str, *, cache: Cache | None = None) -> ValueT | None:
        return self._decode(await self._store(cache).aget_bytes(key))

    def get(self, key: str, *, cache: Cache | None = None) -> ValueT | None:
        return run_sync(self.aget(key, cache=cache))

    async def aconsume(self, key: str, *, cache: Cache | None = None) -> ValueT | None:
        return self._decode(await self._store(cache).apop_bytes(key))

    def consume(self, key: str, *, cache: Cache | None = None) -> ValueT | None:
        return run_sync(self.aconsume(key, cache=cache))

    async def adelete(self, key: str, *, cache: Cache | None = None) -> bool:
        return await self._store(cache).adelete(key)

    def delete(self, key: str, *, cache: Cache | None = None) -> bool:
        return run_sync(self.adelete(key, cache=cache))

    async def aexists(self, key: str, *, cache: Cache | None = None) -> bool:
        return await self._store(cache).aexists(key)

    def exists(self, key: str, *, cache: Cache | None = None) -> bool:
        return run_sync(self.aexists(key, cache=cache))

    async def attl(self, key: str, *, cache: Cache | None = None) -> float | None:
        return await self._store(cache).attl(key)

    def ttl(self, key: str, *, cache: Cache | None = None) -> float | None:
        return run_sync(self.attl(key, cache=cache))


def migrations_path() -> Path:
    """Path to the explicit DB cache migration file."""
    return Path(__file__).parent / "cache_migrations"


__all__ = [
    "MAX_REDIS_VALUE_BYTES",
    "Cache",
    "CacheCommandError",
    "CacheConflict",
    "CacheDecodeError",
    "CacheError",
    "CacheModule",
    "CacheRecordNotFound",
    "CacheReplyCode",
    "CacheUnavailable",
    "CacheUnavailableCause",
    "CacheValueTooLarge",
    "DatabaseCache",
    "HashRecord",
    "InvalidCacheKey",
    "MemoryCache",
    "RedisCache",
    "ValueRecord",
    "current_cache",
    "migrations_path",
    "use_cache",
]
