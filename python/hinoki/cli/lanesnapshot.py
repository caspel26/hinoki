"""The lane snapshot: a file that remembers which routes ran on the Rust lane.

``hinoki routes --output FILE`` writes it, ``hinoki routes --check FILE`` and
``hinoki check --lanes-against FILE`` compare the application with it and report
a route that left the native lane. Nothing is written or read unless a path is
given, no database is opened, and nothing happens at import or startup.

    {"schema_version": 1, "server": "kiso", "native_dispatch": true,
     "dialect": "postgres",
     "routes": {"GET /notes/{id}": {"lane": "native", "mode": "driven",
                                    "handler": "notes.api.read"}}}

Only the lane, the mode and the handler are recorded, never wording, so a better
explanation never produces a difference. A route is keyed by ``METHOD path``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hinoki import jsontext
from hinoki.app import Hinoki
from hinoki.routing import Route
from hinoki.rules import qualified
from hinoki.runtime.crudplan import database_module_of, dialect_of
from hinoki.runtime.laneplan import LaneDecision, decide_lanes, explain
from hinoki.runtime.pipeline import Pipeline
from hinoki.serve import settings_of
from hinoki.sourcenames import visible

SCHEMA_VERSION = 1

# From the worst mode to the best one.
RANK = {
    "pipeline": 0,
    "static": 1,
    "rust_inputs": 1,
    "driven_in_task": 2,
    "driven": 3,
    "crud": 4,
}


class SnapshotError(Exception):
    """The snapshot cannot be written, read or compared."""


@dataclass(frozen=True, slots=True)
class LaneChange:
    """One difference between a snapshot and the application. A ``warning`` is a
    route that is worse off; a ``note`` is information (better, new or removed)."""

    severity: str
    route: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"severity": self.severity, "route": self.route, "message": self.message}

    def text(self) -> str:
        return f"{self.severity}: {self.route}: {self.message}"


def decisions_of(app: Hinoki) -> dict[int, LaneDecision]:
    """The decision per route (by identity) as ``hinoki serve`` would take it:
    ``server.native_dispatch`` off drives no handler. No database is opened."""
    pipeline = Pipeline(app)
    enabled = settings_of(app).native_dispatch is not False
    decided = decide_lanes(pipeline, native_dispatch=enabled)
    return {
        id(binding.route): decision
        for binding, decision in zip(pipeline.bindings, decided, strict=True)
    }


def route_key(route: Route) -> str:
    return f"{route.method} {route.path}"


def snapshot_of(app: Hinoki, decisions: dict[int, LaneDecision]) -> dict[str, Any]:
    """The snapshot of an application served by the Rust server."""
    settings = settings_of(app)
    if settings.server != "kiso" or settings.interface == "wsgi":
        raise SnapshotError(
            "lanes belong to the Rust server on ASGI; this application is set to "
            f"server.server = {settings.server}, interface = {settings.interface}"
        )
    module = database_module_of(app)
    return {
        "schema_version": SCHEMA_VERSION,
        "server": settings.server,
        "native_dispatch": settings.native_dispatch is not False,
        "dialect": None if module is None else dialect_of(module),
        "routes": {
            route_key(route): {
                "lane": decisions[id(route)].lane,
                "mode": decisions[id(route)].mode,
                "handler": qualified(route),
            }
            for route in app.routes
        },
    }


def write_snapshot(app: Hinoki, path: Path) -> None:
    """Write the snapshot of ``app`` to ``path``, deterministically."""
    rendered = jsontext.dumps(
        snapshot_of(app, decisions_of(app)), indent=2, sort_keys=True
    )
    data = (rendered + "\n").encode("utf-8")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise SnapshotError(f"cannot write {path}: {exc}") from None


def read_snapshot(path: Path) -> dict[str, Any]:
    """The snapshot in ``path``; ``SnapshotError`` when it cannot be used."""
    try:
        loaded = jsontext.loads(path.read_bytes())
    except FileNotFoundError:
        raise SnapshotError(f"lane snapshot {path} does not exist") from None
    except (OSError, ValueError) as exc:
        raise SnapshotError(f"cannot read JSON from {path}: {exc}") from None
    if not isinstance(loaded, dict) or not isinstance(loaded.get("routes"), dict):
        raise SnapshotError(f"{path} is not a lane snapshot")
    version = loaded.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise SnapshotError(
            f"{path} has schema_version {version!r}, this Hinoki reads {SCHEMA_VERSION}"
        )
    dialect = loaded.get("dialect")
    if type(loaded.get("native_dispatch")) is not bool or not (
        dialect is None or isinstance(dialect, str)
    ):
        raise SnapshotError(f"{path} is not a lane snapshot")
    for entry in loaded["routes"].values():
        if not isinstance(entry, dict) or entry.get("mode") not in RANK:
            raise SnapshotError(f"{path} is not a lane snapshot")
    return loaded


def describe(decision: LaneDecision) -> str:
    """What holds the route where it is, in plain words with its fix."""
    if not decision.blockers:
        return f"CRUD plan refused: {decision.crud_reason}"
    blocker = decision.blockers[0]
    text, fix = explain(blocker)
    where = (
        f" ({visible(blocker.detail)})" if blocker.detail and "(" not in text else ""
    )
    at = f" at {visible(blocker.location)}" if blocker.location else ""
    return f"{blocker.code}: {text}{where}{at}" + (f"; fix: {fix}" if fix else "")


def route_change(
    key: str, was: dict[str, Any], decision: LaneDecision
) -> LaneChange | None:
    """The change of one route present in both, ``None`` when its mode is the same."""
    before, now = was["mode"], decision.mode
    if before == now:
        return None
    if RANK[now] > RANK[before]:
        return LaneChange(
            "note", key, f"now {now} (was {before}); refresh the snapshot"
        )
    return LaneChange("warning", key, f"{before} -> {now}, {describe(decision)}")


def lane_changes(
    app: Hinoki,
    before: dict[str, Any],
    decisions: dict[int, LaneDecision] | None = None,
) -> list[LaneChange]:
    """What differs between ``before`` and the application, worst first by route."""
    decisions = decisions_of(app) if decisions is None else decisions
    current = snapshot_of(app, decisions)
    if before.get("native_dispatch") != current["native_dispatch"]:
        return [
            LaneChange(
                "note",
                "*",
                "snapshot taken with native_dispatch "
                f"{before.get('native_dispatch')}, now {current['native_dispatch']}: "
                "lanes not compared",
            )
        ]
    changes = []
    same_dialect = before.get("dialect") == current["dialect"]
    if not same_dialect:
        changes.append(
            LaneChange(
                "note",
                "*",
                f"snapshot taken with dialect {before.get('dialect')}, now "
                f"{current['dialect']}: CRUD lanes not compared",
            )
        )
    by_key = {route_key(route): decisions[id(route)] for route in app.routes}
    for key in sorted(before["routes"].keys() | by_key.keys()):
        was = before["routes"].get(key)
        if was is None:
            changes.append(LaneChange("note", key, "new route, not in the snapshot"))
        elif key not in by_key:
            changes.append(LaneChange("note", key, "removed since the snapshot"))
        elif same_dialect or "crud" not in (was["mode"], by_key[key].mode):
            found = route_change(key, was, by_key[key])
            if found is not None:
                changes.append(found)
    return changes
