"""Declarative HTTP idempotency (``Idempotency-Key``) with bounded storage."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from hinoki.cache import Cache, _json_bytes, cache_var
from hinoki.db import Database, UniqueViolation
from hinoki.orm.context import current_database

__all__ = [
    "CacheIdempotency",
    "DatabaseIdempotency",
    "Idempotency",
    "IdempotencyRecord",
    "IdempotencyStorage",
    "MemoryIdempotency",
]

MAX_TTL = 31_536_000
MAX_KEY_LIMIT = 512
MIN_VISIBLE_ASCII = 0x21
MAX_VISIBLE_ASCII = 0x7E
CLAIM_ATTEMPTS = 3
TABLE = re.compile(r"[a-z_][a-z0-9_]{0,62}")
ClaimOutcome = Literal["claimed", "replay", "in_flight", "mismatch"]
ScopeKind = Literal["caller", "client", "global"]


@dataclass(frozen=True, slots=True)
class IdempotencyRecord:
    """Stored state of one idempotency key."""

    request_hash: str
    in_flight: bool
    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes
    expires_at: float


class IdempotencyStorage(Protocol):
    """Storage backend for ``Idempotency`` policies."""

    async def claim(
        self, storage_key: str, request_hash: str, ttl: int, in_flight_ttl: int
    ) -> tuple[ClaimOutcome, IdempotencyRecord | None]: ...

    async def complete(
        self,
        storage_key: str,
        request_hash: str,
        status: int,
        headers: tuple[tuple[str, str], ...],
        body: bytes,
        ttl: int,
    ) -> None: ...

    async def release(self, storage_key: str, request_hash: str) -> None: ...


class MemoryIdempotency:
    """In-memory idempotency store for one worker or tests."""

    def __init__(self, *, max_entries: int = 10_000, sweep_every: int = 256) -> None:
        if max_entries < 1 or sweep_every < 1:
            raise ValueError("max_entries and sweep_every must be at least 1")
        self.max_entries = max_entries
        self.sweep_every = sweep_every
        self._lock = threading.Lock()
        self._entries: dict[str, IdempotencyRecord] = {}
        self._ops = 0

    def _sweep(self, now: float) -> None:
        expired = [k for k, v in self._entries.items() if v.expires_at <= now]
        for key in expired:
            del self._entries[key]
        while len(self._entries) >= self.max_entries:
            oldest = next(iter(self._entries))
            del self._entries[oldest]

    async def claim(
        self, storage_key: str, request_hash: str, ttl: int, in_flight_ttl: int
    ) -> tuple[ClaimOutcome, IdempotencyRecord | None]:
        del ttl
        now = time.monotonic()
        with self._lock:
            self._ops += 1
            if self._ops % self.sweep_every == 0:
                self._sweep(now)
            existing = self._entries.get(storage_key)
            if existing is not None and existing.expires_at > now:
                if existing.request_hash != request_hash:
                    return "mismatch", None
                if existing.in_flight:
                    return "in_flight", None
                return "replay", existing
            if len(self._entries) >= self.max_entries:
                self._sweep(now)
            self._entries[storage_key] = IdempotencyRecord(
                request_hash=request_hash,
                in_flight=True,
                status=0,
                headers=(),
                body=b"",
                expires_at=now + in_flight_ttl,
            )
            return "claimed", None

    async def complete(
        self,
        storage_key: str,
        request_hash: str,
        status: int,
        headers: tuple[tuple[str, str], ...],
        body: bytes,
        ttl: int,
    ) -> None:
        now = time.monotonic()
        with self._lock:
            self._entries[storage_key] = IdempotencyRecord(
                request_hash=request_hash,
                in_flight=False,
                status=status,
                headers=headers,
                body=body,
                expires_at=now + ttl,
            )

    async def release(self, storage_key: str, request_hash: str) -> None:
        with self._lock:
            existing = self._entries.get(storage_key)
            if (
                existing is not None
                and existing.in_flight
                and existing.request_hash == request_hash
            ):
                del self._entries[storage_key]


class DatabaseIdempotency:
    """Shared database-backed idempotency store (``hinoki_idempotency_keys``)."""

    def __init__(
        self,
        table: str = "hinoki_idempotency_keys",
        database: Database | None = None,
    ) -> None:
        if not TABLE.fullmatch(table):
            raise ValueError("table must be a lowercase SQL identifier")
        self.table = table
        self._database = database

    def _db(self) -> Database:
        return self._database if self._database is not None else current_database()

    async def claim(
        self, storage_key: str, request_hash: str, ttl: int, in_flight_ttl: int
    ) -> tuple[ClaimOutcome, IdempotencyRecord | None]:
        del ttl
        database = self._db()
        now = int(time.time())
        p1, p2, p3, p4, p5, p6 = _placeholders(database.dialect, 6)
        await database.aexecute(
            f"DELETE FROM {self.table} "  # noqa: S608 - validated table identifier
            f"WHERE storage_key = {p1} AND expires_at <= {p2}",
            storage_key,
            now,
        )
        try:
            await database.aexecute(
                f"INSERT INTO {self.table} "  # noqa: S608 - validated table identifier
                "(storage_key, request_hash, status, headers_json, "
                "body_b64, expires_at) "
                f"VALUES ({p1}, {p2}, {p3}, {p4}, {p5}, {p6})",
                storage_key,
                request_hash,
                0,
                "[]",
                "",
                now + in_flight_ttl,
            )
        except UniqueViolation:
            return await self._read_existing(database, storage_key, request_hash, now)
        return "claimed", None

    async def _read_existing(
        self, database: Database, storage_key: str, request_hash: str, now: int
    ) -> tuple[ClaimOutcome, IdempotencyRecord | None]:
        p1 = _placeholders(database.dialect, 1)[0]
        row = await database.afetch_one(
            f"SELECT request_hash, status, headers_json, body_b64, expires_at "  # noqa: S608
            f"FROM {self.table} WHERE storage_key = {p1}",
            storage_key,
        )
        if row is None or int(row["expires_at"]) <= now:
            return "in_flight", None
        if row["request_hash"] != request_hash:
            return "mismatch", None
        status = int(row["status"])
        if status == 0:
            return "in_flight", None
        headers = tuple(
            (str(k), str(v)) for k, v in json.loads(str(row["headers_json"]))
        )
        body = base64.b64decode(str(row["body_b64"]).encode("ascii"))
        return "replay", IdempotencyRecord(
            request_hash=request_hash,
            in_flight=False,
            status=status,
            headers=headers,
            body=body,
            expires_at=float(row["expires_at"]),
        )

    async def complete(
        self,
        storage_key: str,
        request_hash: str,
        status: int,
        headers: tuple[tuple[str, str], ...],
        body: bytes,
        ttl: int,
    ) -> None:
        database = self._db()
        now = int(time.time())
        p1, p2, p3, p4, p5, p6 = _placeholders(database.dialect, 6)
        await database.aexecute(
            f"UPDATE {self.table} SET status = {p1}, headers_json = {p2}, "  # noqa: S608
            f"body_b64 = {p3}, expires_at = {p4} "
            f"WHERE storage_key = {p5} AND request_hash = {p6}",
            status,
            json.dumps([[k, v] for k, v in headers]),
            base64.b64encode(body).decode("ascii"),
            now + ttl,
            storage_key,
            request_hash,
        )

    async def release(self, storage_key: str, request_hash: str) -> None:
        database = self._db()
        p1, p2 = _placeholders(database.dialect, 2)
        await database.aexecute(
            f"DELETE FROM {self.table} "  # noqa: S608 - validated table identifier
            f"WHERE storage_key = {p1} AND request_hash = {p2} AND status = 0",
            storage_key,
            request_hash,
        )


class CacheIdempotency:
    """``hinoki.cache.Cache``-backed idempotency store."""

    def __init__(self, *, cache: Cache | None = None, prefix: str = "idemp:") -> None:
        self._cache = cache
        self.prefix = prefix

    def _get_cache(self) -> Cache:
        if self._cache is not None:
            return self._cache
        active = cache_var.get()
        if active is None:
            raise RuntimeError("CacheIdempotency requires an active Cache")
        return active

    async def claim(
        self, storage_key: str, request_hash: str, ttl: int, in_flight_ttl: int
    ) -> tuple[ClaimOutcome, IdempotencyRecord | None]:
        del ttl
        cache = self._get_cache()
        full_key = f"{self.prefix}{storage_key}"
        payload = _json_bytes(json.dumps({"hash": request_hash, "in_flight": True}))
        for _ in range(CLAIM_ATTEMPTS):
            if await cache.aset_bytes_when(
                full_key, payload, ttl=in_flight_ttl, nx=True
            ):
                return "claimed", None
            raw = await cache.aget(full_key)
            if isinstance(raw, str | bytes):
                return self._existing(json.loads(raw), request_hash)
            # The holder released its claim, or it expired: try to take it.
        return "in_flight", None

    @staticmethod
    def _existing(
        data: dict[str, Any], request_hash: str
    ) -> tuple[ClaimOutcome, IdempotencyRecord | None]:
        if data["hash"] != request_hash:
            return "mismatch", None
        if data["in_flight"]:
            return "in_flight", None
        return "replay", IdempotencyRecord(
            request_hash=request_hash,
            in_flight=False,
            status=int(data["status"]),
            headers=tuple((str(k), str(v)) for k, v in data["headers"]),
            body=base64.b64decode(str(data["body"]).encode("ascii")),
            expires_at=0.0,
        )

    async def complete(
        self,
        storage_key: str,
        request_hash: str,
        status: int,
        headers: tuple[tuple[str, str], ...],
        body: bytes,
        ttl: int,
    ) -> None:
        cache = self._get_cache()
        payload = json.dumps(
            {
                "hash": request_hash,
                "in_flight": False,
                "status": status,
                "headers": [[k, v] for k, v in headers],
                "body": base64.b64encode(body).decode("ascii"),
            }
        )
        await cache.aset(f"{self.prefix}{storage_key}", payload, ttl=ttl)

    async def release(self, storage_key: str, request_hash: str) -> None:
        cache = self._get_cache()
        full_key = f"{self.prefix}{storage_key}"
        raw = await cache.aget(full_key)
        if not isinstance(raw, str | bytes):
            return
        data = json.loads(raw)
        if data.get("in_flight") and data.get("hash") == request_hash:
            await cache.adelete(full_key)


@dataclass(frozen=True, slots=True)
class Idempotency:
    """Declarative HTTP idempotency policy for mutating actions."""

    ttl: int = 86_400
    in_flight_ttl: int = 60
    header: str = "Idempotency-Key"
    required: bool = False
    scope: ScopeKind = "caller"
    max_key_length: int = 128
    max_body_bytes: int = 1_048_576
    wait_timeout: float = 0.0
    storage: IdempotencyStorage | None = field(default=None)

    def __post_init__(self) -> None:
        if not 1 <= self.ttl <= MAX_TTL:
            raise ValueError(f"ttl must be between 1 and {MAX_TTL}")
        if not 1 <= self.in_flight_ttl <= self.ttl:
            raise ValueError("in_flight_ttl must be between 1 and ttl")
        if not 1 <= self.max_key_length <= MAX_KEY_LIMIT:
            raise ValueError(f"max_key_length must be between 1 and {MAX_KEY_LIMIT}")
        if self.max_body_bytes < 0:
            raise ValueError("max_body_bytes must be non-negative")
        if self.wait_timeout < 0:
            raise ValueError("wait_timeout must be non-negative")

    def resolve_storage(self) -> IdempotencyStorage:
        return self.storage if self.storage is not None else DatabaseIdempotency()


def validate_idempotency_key(raw: str, max_length: int) -> str | None:
    """Validate visible ASCII ``Idempotency-Key`` within ``max_length``."""
    if not 1 <= len(raw) <= max_length:
        return None
    if any(not (MIN_VISIBLE_ASCII <= ord(ch) <= MAX_VISIBLE_ASCII) for ch in raw):
        return None
    return raw


def request_fingerprint(method: str, path: str, query: bytes, body: bytes) -> str:
    """Deterministic SHA-256 hex fingerprint of method, target, and body."""
    h = hashlib.sha256()
    h.update(method.encode("ascii"))
    h.update(b"\x00")
    h.update(path.encode("utf-8"))
    h.update(b"\x00")
    h.update(query)
    h.update(b"\x00")
    h.update(body)
    return h.hexdigest()


def storage_key_for(
    policy: Idempotency,
    method: str,
    route_path: str,
    key: str,
    caller_id: str | None,
    client: str | None,
) -> str:
    """Partition key hashed to 64 hex chars for bounded storage."""
    if policy.scope == "caller":
        identity = caller_id or client or "anonymous"
    elif policy.scope == "client":
        identity = client or "unknown"
    else:
        identity = "global"
    h = hashlib.sha256()
    h.update(policy.scope.encode("ascii"))
    h.update(b"\x00")
    h.update(identity.encode("utf-8"))
    h.update(b"\x00")
    h.update(method.encode("ascii"))
    h.update(b"\x00")
    h.update(route_path.encode("utf-8"))
    h.update(b"\x00")
    h.update(key.encode("ascii"))
    return h.hexdigest()


def _placeholders(dialect: str, count: int) -> tuple[str, ...]:
    if dialect == "postgres":
        return tuple(f"${i}" for i in range(1, count + 1))
    if dialect == "sqlite":
        return tuple(f"?{i}" for i in range(1, count + 1))
    return tuple("?" for _ in range(count))
