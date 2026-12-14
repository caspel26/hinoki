"""A typed result an admin action leaves for the page it redirects to.

``Redirect(outcome=ActionOutcome(...))`` keeps the counts and the per-row
problems of an action (an import, for example) in a bounded store, and the
redirect carries only an opaque ``?done=outcome:<id>``. The destination page
shows them for the same account until they expire, on any worker when the admin
uses a shared directory (``Admin(stage_dir=...)``).
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import secrets
import shutil
import time
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hinoki.ui.parts import Tone
from hinoki.ui.templates import Raw, escape

OUTCOME_TTL = 3600
DEFAULT_MAX_OUTCOMES = 256
MAX_ISSUES = 200
MAX_TEXT = 300
OUTCOME_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
OUTCOME_PREFIX = "outcome:"


@dataclasses.dataclass(frozen=True, slots=True)
class RowIssue:
    """One row that could not be imported: its 1-based number and why."""

    row: int
    message: str


@dataclasses.dataclass(frozen=True, slots=True)
class ActionOutcome:
    """What an action did: ``summary``, named ``counts`` (``{"Imported": 40,
    "Duplicates": 2}``) and the ``issues`` per row. At most ``MAX_ISSUES`` issues
    are kept; ``omitted`` says how many more there were."""

    summary: str
    counts: Mapping[str, int] = dataclasses.field(default_factory=dict)
    issues: tuple[RowIssue, ...] = ()
    omitted: int = 0

    def __post_init__(self) -> None:
        if not self.summary or len(self.summary) > MAX_TEXT:
            raise ValueError("outcome summary must be 1-300 characters")
        for label, count in self.counts.items():
            if not label or isinstance(count, bool) or not isinstance(count, int):
                raise TypeError("outcome counts map a label to an int")
            if count < 0:
                raise ValueError("outcome counts cannot be negative")
        if len(self.issues) > MAX_ISSUES:
            object.__setattr__(
                self, "omitted", self.omitted + len(self.issues) - MAX_ISSUES
            )
            object.__setattr__(self, "issues", self.issues[:MAX_ISSUES])

    @property
    def tone(self) -> Tone:
        return Tone.WARN if self.issues or self.omitted else Tone.OK

    def to_json(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "counts": dict(self.counts),
            "issues": [[issue.row, issue.message[:MAX_TEXT]] for issue in self.issues],
            "omitted": self.omitted,
        }

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> ActionOutcome:
        return cls(
            raw["summary"],
            dict(raw["counts"]),
            tuple(RowIssue(int(row), str(text)) for row, text in raw["issues"]),
            int(raw["omitted"]),
        )


class OutcomeStore:
    """Bounded, expiring outcomes, in memory or in a directory shared by workers."""

    def __init__(
        self,
        directory: str | os.PathLike[str] | None = None,
        *,
        max_entries: int = DEFAULT_MAX_OUTCOMES,
        ttl: int = OUTCOME_TTL,
    ) -> None:
        if max_entries < 1 or ttl < 1:
            raise ValueError("max_entries and ttl must be at least 1")
        self.max_entries = max_entries
        self.ttl = ttl
        self._memory: OrderedDict[str, tuple[str, float, ActionOutcome]] = OrderedDict()
        self._dir = None if directory is None else Path(directory)
        if self._dir is not None:
            self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    def put(
        self, subject: str, outcome: ActionOutcome, now: float | None = None
    ) -> str:
        """Keep ``outcome`` for ``subject``; the id to put in the redirect."""
        current = time.time() if now is None else now
        self._sweep(current)
        outcome_id = secrets.token_urlsafe(18)
        expires = current + self.ttl
        if self._dir is None:
            self._memory[outcome_id] = (subject, expires, outcome)
            return outcome_id
        body = {"subject": subject, "expires_at": expires, **outcome.to_json()}
        building = self._dir / f"tmp-{secrets.token_hex(8)}"
        building.write_text(json.dumps(body), "utf-8")
        building.rename(self._dir / f"{outcome_id}.json")
        return outcome_id

    def get(
        self, outcome_id: str, subject: str, now: float | None = None
    ) -> ActionOutcome | None:
        """The outcome, only for the account it was made for and before it expires."""
        current = time.time() if now is None else now
        found = self._lookup(outcome_id)
        if found is None or found[0] != subject or found[1] <= current:
            return None
        return found[2]

    def _lookup(self, outcome_id: str) -> tuple[str, float, ActionOutcome] | None:
        if not OUTCOME_ID.fullmatch(outcome_id):
            return None
        if self._dir is None:
            return self._memory.get(outcome_id)
        try:
            body = json.loads((self._dir / f"{outcome_id}.json").read_text("utf-8"))
            return body["subject"], body["expires_at"], ActionOutcome.from_json(body)
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _sweep(self, current: float) -> None:
        if self._dir is None:
            for key in [k for k, v in self._memory.items() if v[1] <= current]:
                del self._memory[key]
            while len(self._memory) >= self.max_entries:
                self._memory.popitem(last=False)
            return
        entries = sorted(self._dir.glob("*.json"), key=_mtime)
        for path in entries[: max(0, len(entries) - self.max_entries + 1)]:
            path.unlink(missing_ok=True)
        for path in self._dir.glob("*.json"):
            if _mtime(path) + self.ttl <= current:
                path.unlink(missing_ok=True)
        for path in self._dir.glob("tmp-*"):
            if _mtime(path) + self.ttl <= current:
                path.unlink(missing_ok=True)

    def cleanup_all(self) -> None:
        self._memory.clear()
        if self._dir is not None:
            shutil.rmtree(self._dir, ignore_errors=True)


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def render_outcome(outcome: ActionOutcome) -> Raw:
    """The summary, the counts and the per-row problems as escaped HTML."""
    counts = "".join(
        f"<li>{escape(label)}: <strong>{count}</strong></li>"
        for label, count in outcome.counts.items()
    )
    rows = "".join(
        f"<tr><td>{issue.row}</td><td>{escape(issue.message)}</td></tr>"
        for issue in outcome.issues
    )
    more = f"<p>{outcome.omitted} more not shown.</p>" if outcome.omitted else ""
    table = (
        f'<table class="hn-outcome-issues"><thead><tr><th>Row</th><th>Problem</th>'
        f"</tr></thead><tbody>{rows}</tbody></table>{more}"
        if rows
        else more
    )
    return Raw(
        f'<div class="hn-outcome"><p>{escape(outcome.summary)}</p>'
        f"<ul>{counts}</ul>{table}</div>"
    )
