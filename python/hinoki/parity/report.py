"""The parity report: deterministic JSON and a Markdown/human matrix.

No timestamps, so two runs over the same answers write the same bytes. Every
text in a report already went through the run's :class:`Redactor`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from hinoki.core import redact_outbound_url
from hinoki.parity.catalogue import Case, Divergence, EnvRef, resolve_value
from hinoki.parity.compare import Difference
from hinoki.parity.redact import Redactor

if TYPE_CHECKING:
    from hinoki.terminal import Style

SCHEMA_VERSION = 1
OUTCOMES = ("equal", "diverged", "expected", "fixed", "skipped", "error")
PASSING = frozenset({"equal", "expected", "skipped"})
EXIT_EQUAL, EXIT_DIVERGED, EXIT_USAGE, EXIT_INCOMPLETE = 0, 1, 2, 3
_COLOURS = {
    "equal": "good",
    "expected": "info",
    "skipped": "dim",
    "diverged": "bad",
    "fixed": "warn",
    "error": "bad",
}


@dataclass(frozen=True, slots=True)
class Result:
    """The outcome of one case; ``detail`` is a skip reason or an error text."""

    case: Case
    outcome: str
    statuses: tuple[int | None, int | None] = (None, None)
    differences: tuple[Difference, ...] = ()
    divergence: Divergence | None = None
    detail: str = ""
    target: str = ""

    @property
    def ok(self) -> bool:
        """Whether the case counts as a success (strict xfail applied)."""
        return self.outcome in PASSING

    def explain(self) -> str:
        """A short multi-line account for a failing assertion."""
        lines = [f"{self.case.id}: {self.outcome} {self.case.method} {self.target}"]
        if self.detail:
            lines.append(f"  {self.detail}")
        if self.outcome == "fixed" and self.divergence is not None:
            lines.append(
                f"  divergence {self.divergence.id} no longer applies: remove it"
            )
        lines.extend(
            f"  {d.aspect} at {d.where}: ref={d.ref} cand={d.cand}"
            for d in self.differences
        )
        return "\n".join(lines)


def display_target(case: Case, redactor: Redactor) -> str:
    """``/path?key=value`` for a report: env values and secret keys masked."""
    pairs = []
    for key, value in case.query:
        if isinstance(value, EnvRef):
            shown = f"[env:{value.name}]"
        else:
            shown = redactor.query_value(key, resolve_value(value, {}))
        pairs.append(f"{key}={shown}")
    return f"{case.path}?{'&'.join(pairs)}" if pairs else case.path


@dataclass(frozen=True, slots=True)
class Report:
    ref: str
    cand: str
    results: tuple[Result, ...]
    interrupted: bool = False

    def totals(self) -> dict[str, int]:
        return {o: sum(1 for r in self.results if r.outcome == o) for o in OUTCOMES}

    @property
    def exit_code(self) -> int:
        counts = self.totals()
        if counts["error"] or self.interrupted:
            return EXIT_INCOMPLETE
        if counts["diverged"] or counts["fixed"]:
            return EXIT_DIVERGED
        return EXIT_EQUAL

    def to_json(self) -> str:
        document = {
            "version": SCHEMA_VERSION,
            "ref": redact_outbound_url(self.ref),
            "cand": redact_outbound_url(self.cand),
            "totals": {**self.totals(), "interrupted": self.interrupted},
            "cases": [_case_json(r) for r in self.results],
        }
        return json.dumps(document, indent=2, ensure_ascii=True) + "\n"

    def matrix(self, style: Style | None = None) -> str:
        rows = [
            "| case | request | ref | cand | outcome | first difference |",
            "|---|---|---|---|---|---|",
        ]
        for result in self.results:
            ref, cand = (str(s) if s is not None else "-" for s in result.statuses)
            outcome = result.outcome
            if style is not None:
                outcome = style.paint(outcome, _COLOURS[outcome])
            cells = [
                result.case.id,
                f"{result.case.method} {result.target}",
                ref,
                cand,
                outcome,
                _first(result),
            ]
            rows.append("| " + " | ".join(_cell(c) for c in cells) + " |")
        totals = ", ".join(f"{n} {o}" for o, n in self.totals().items())
        suffix = " (interrupted)" if self.interrupted else ""
        return "\n".join(rows) + f"\n\n{len(self.results)} cases: {totals}{suffix}\n"


def _first(result: Result) -> str:
    if result.differences:
        first = result.differences[0]
        extra = len(result.differences) - 1
        more = f" (+{extra} more)" if extra else ""
        return f"{first.aspect} {first.where}: {first.ref} vs {first.cand}{more}"
    return result.detail


def _cell(text: str) -> str:
    flat = " ".join(text.split())
    return flat.replace("|", "\\|")


def _case_json(result: Result) -> dict[str, object]:
    entry: dict[str, object] = {
        "id": result.case.id,
        "method": result.case.method,
        "path": result.target,
        "outcome": result.outcome,
        "statuses": list(result.statuses),
        "differences": [
            {"aspect": d.aspect, "where": d.where, "ref": d.ref, "cand": d.cand}
            for d in result.differences
        ],
    }
    if result.divergence is not None:
        entry["divergence"] = {
            "id": result.divergence.id,
            "reason": result.divergence.reason,
        }
    if result.detail:
        entry["detail"] = result.detail
    return entry
