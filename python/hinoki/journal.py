"""An opt-in, bounded journal of what each request did, for ``hinoki explain``.

Off by default: nothing is recorded unless a ``Journal`` is given to a test
client (``ASGIClient(app, journal=Journal())``) or opened by hand with
``Journal.capture``. While an entry is open, the Python-side database wrappers
note the SQL statements (text with quoted literals masked and the parameter
count, never a value) and the transaction outcome in it. The entries live in a
ring buffer and, with ``path``, are also appended to a JSON-lines dump that
``hinoki explain`` reads.

What it cannot see is listed in ``docs/explain.md``: SQL that Rust executes
without Python (native CRUD lanes), cache and Redis calls, and any request
served outside a journaled client.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic_ns
from typing import Any

from hinoki import core

__all__ = ["DEFAULT_PATH", "Entry", "Journal", "note_sql", "note_tx", "read_journal"]

DEFAULT_PATH = ".hinoki/journal.jsonl"
MAX_ENTRIES = 200
MAX_EVENTS = 200  # per request; the rest is counted in ``dropped``
MAX_SQL_CHARS = 300
MAX_FILE_BYTES = 1_048_576  # one rotated generation is kept next to the live file
WRITE_OPS = frozenset({"INSERT", "UPDATE", "DELETE", "REPLACE", "MERGE", "UPSERT"})
LITERAL = re.compile(r"'(?:[^']|'')*'")

current: ContextVar[Entry | None] = ContextVar("hinoki_journal_entry", default=None)


@dataclass(slots=True)
class Entry:
    """Everything recorded about one request; ``to_dict`` is the dump format."""

    method: str
    path: str
    query: str = ""
    request_id: str | None = None
    route: dict[str, str] | None = None
    status: int | None = None
    error: dict[str, str] | None = None
    validation: list[dict[str, str]] = field(default_factory=list)
    request: dict[str, Any] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    dropped: int = 0
    duration_ms: float = 0.0
    at: float = field(default_factory=time.time)
    started_ns: int = field(default_factory=monotonic_ns)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, event: dict[str, Any]) -> None:
        with self.lock:
            if len(self.events) >= MAX_EVENTS:
                self.dropped += 1
                return
            event["t_ms"] = round((time.monotonic_ns() - self.started_ns) / 1e6, 3)
            self.events.append(event)

    def transaction(self) -> str:
        """``committed``, ``rolled_back`` or ``none``: the outcome of the last
        outermost transaction this request opened."""
        outcome = "none"
        for event in self.events:
            if event["kind"] == "tx" and event["action"] in ("commit", "rollback"):
                outcome = "committed" if event["action"] == "commit" else "rolled_back"
        return outcome

    def to_dict(self) -> dict[str, Any]:
        sql = [e for e in self.events if e["kind"] == "sql"]
        return {
            "request_id": self.request_id,
            "time": round(self.at, 3),
            "method": self.method,
            "path": self.path,
            "query": self.query,
            "route": self.route,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "error": self.error,
            "validation": self.validation,
            "request": self.request,
            "sql_statements": len(sql),
            "writes": sum(1 for e in sql if e["write"]),
            "transaction": self.transaction(),
            "events": self.events,
            "dropped": self.dropped,
        }


class Journal:
    """A bounded ring of finished entries, optionally dumped to ``path``."""

    def __init__(
        self,
        *,
        max_entries: int = MAX_ENTRIES,
        path: str | Path | None = None,
        max_bytes: int = MAX_FILE_BYTES,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self.entries: deque[Entry] = deque(maxlen=max_entries)
        self.path = None if path is None else Path(path)
        self.max_bytes = max_bytes
        self.lock = threading.Lock()

    @contextmanager
    def capture(self, entry: Entry) -> Iterator[Entry]:
        """Make ``entry`` the one the database wrappers write to, for the
        block, and keep it when the block ends. The caller fills in what only
        the response knows (status, error, route)."""
        token = current.set(entry)
        try:
            yield entry
        finally:
            current.reset(token)
            entry.duration_ms = round((time.monotonic_ns() - entry.started_ns) / 1e6, 3)

    def keep(self, entry: Entry) -> None:
        with self.lock:
            self.entries.append(entry)
        if self.path is not None:
            line = json.dumps(entry.to_dict(), separators=(",", ":"))
            core.append_recent(str(self.path), [line], self.max_bytes)

    def get(self, request_id: str) -> Entry | None:
        with self.lock:
            return next(
                (e for e in reversed(self.entries) if e.request_id == request_id), None
            )


def read_journal(path: Path, limit: int = 10_000) -> list[dict[str, Any]]:
    """The newest ``limit`` dumped entries, oldest first; bad lines are skipped."""
    return core.read_recent(str(path), limit)


def note_sql(sql: str, params: int) -> None:
    """Record one statement in the open entry, if any: its masked text and the
    number of parameters, never their values."""
    entry = current.get()
    if entry is None:
        return
    head = sql.lstrip().split(None, 1)
    op = head[0].upper() if head else "SQL"
    entry.add(
        {
            "kind": "sql",
            "op": op,
            "write": op in WRITE_OPS,
            "sql": LITERAL.sub("'?'", sql.strip())[:MAX_SQL_CHARS],
            "params": params,
        }
    )


def note_tx(action: str, error: str | None = None) -> None:
    """Record a transaction event (``begin``, ``commit``, ``rollback``,
    ``savepoint``, ``release``, ``rollback_to``) in the open entry, if any."""
    entry = current.get()
    if entry is None:
        return
    event: dict[str, Any] = {"kind": "tx", "action": action}
    if error is not None:
        event["error"] = error
    entry.add(event)
