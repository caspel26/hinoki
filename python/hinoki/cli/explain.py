"""``hinoki explain``: what an error code means, or what a recorded request did.

    hinoki explain name_taken --source src         # meaning, fix, where raised
    hinoki explain 13342330e5f2 --journal .hinoki/journal.jsonl
    hinoki explain 13342330e5f2 --as-test --app notes.main:app

A request id is looked up in a journal dump (see ``hinoki.journal``, written by a
journaled test client) and shown as a timeline; ``--as-test`` writes a pytest
case replaying it. Nothing is served, no database is opened and an existing
file is never overwritten.
"""

from __future__ import annotations

import argparse
import fnmatch
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

import hinoki
from hinoki import jsontext
from hinoki.ai.errorcatalog import CATALOG, explain
from hinoki.cli.check import USAGE_ERRORS, build_app
from hinoki.journal import DEFAULT_PATH, read_journal
from hinoki.journalreplay import render_replay, slug_of
from hinoki.project import ProjectError, resolve_target

MIN_PREFIX = 8
MAX_SITES = 8
SKIP_DIRS = frozenset({".venv", "venv", "node_modules", "__pycache__", ".git"})
LIMITS_NOTE = (
    "not captured: SQL run by Rust without Python (native CRUD lanes), calls "
    "that are not Redis or noted with journal.note_effect, requests served "
    "outside a journaled client"
)


def add_arguments(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    sub = commands.add_parser(
        "explain", help="explain an error code or a journaled request"
    )
    sub.add_argument(
        "subject", help="an error code, or a request id, or 8+ characters of it"
    )
    sub.add_argument(
        "--journal",
        default=DEFAULT_PATH,
        help=f"journal dump (default: {DEFAULT_PATH})",
    )
    sub.add_argument("--json", action="store_true", help="print JSON")
    sub.add_argument(
        "--source",
        action="append",
        default=[],
        metavar="DIR",
        help="also search this directory for where a code is raised (repeatable)",
    )
    sub.add_argument(
        "--as-test",
        action="store_true",
        help="write a pytest case replaying the request",
    )
    sub.add_argument(
        "--output", help="file for --as-test (default: tests/test_replay_<id>.py)"
    )
    sub.add_argument(
        "--check",
        metavar="MODULE:FUNCTION",
        help="for --as-test: call this function with the reply (project assertions)",
    )
    sub.add_argument(
        "--app", help="module:app for --as-test (default: the project's application)"
    )


def raised_at(code: str, roots: list[Path]) -> list[str]:
    """``file:line`` of the Python lines that quote ``code``, lines that mention
    ``code`` first; the catalogue itself is skipped."""
    quoted = re.compile(rf"""["']{re.escape(code)}["']""")
    found: list[tuple[int, str]] = []
    for root in roots:
        for file in sorted(root.rglob("*.py")):
            if SKIP_DIRS & set(file.parts) or file.name == "errorcatalog.py":
                continue
            found.extend(matches_in(file, quoted))
    found.sort(key=lambda item: item[0])
    return [site for _, site in found]


def matches_in(file: Path, quoted: re.Pattern[str]) -> list[tuple[int, str]]:
    try:
        lines = file.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    return [
        (0 if "code" in line else 1, f"{file}:{number}")
        for number, line in enumerate(lines, 1)
        if quoted.search(line)
    ]


def explain_code(code: str, sources: list[str]) -> dict[str, Any]:
    roots = [Path(hinoki.__file__).parent, *(Path(source) for source in sources)]
    sites = raised_at(code, roots)
    found = explain(code)
    return {
        "code": code,
        "known": found is not None,
        "meaning": found[0] if found else None,
        "fix": found[1] if found else None,
        "raised_at": sites[:MAX_SITES],
        "more_sites": max(0, len(sites) - MAX_SITES),
    }


def code_lines(info: dict[str, Any]) -> list[str]:
    lines = [f"code: {info['code']}"]
    if info["known"]:
        lines += [f"meaning: {info['meaning']}", f"fix: {info['fix']}"]
    else:
        lines.append("not in the Hinoki catalogue (an application code, or a typo)")
    if info["raised_at"]:
        lines.append("raised at:")
        lines += [f"  {site}" for site in info["raised_at"]]
        if info["more_sites"]:
            lines.append(f"  (+{info['more_sites']} more)")
    else:
        lines.append("raised at: not found (pass --source DIR for your own code)")
    return lines


def find_entry(path: Path, subject: str) -> dict[str, Any] | None:
    """The entry whose id is ``subject``, or the only one that contains it.

    Ids of one worker share a prefix, hence the substring match."""
    entries = read_journal(path)
    exact = [e for e in entries if e.get("request_id") == subject]
    if exact:
        return exact[-1]
    if len(subject) < MIN_PREFIX:
        return None
    ids = {
        e["request_id"] for e in entries if subject in str(e.get("request_id") or "")
    }
    if len(ids) != 1:
        return None
    found: dict[str, Any] = next(
        e for e in reversed(entries) if e.get("request_id") in ids
    )
    return found


def event_line(event: dict[str, Any]) -> str:
    at = f"+{event['t_ms']:>8.2f}ms"
    if event["kind"] == "tx":
        extra = f" ({event['error']})" if event.get("error") else ""
        return f"  {at}  tx {event['action']}{extra}"
    if event["kind"] == "guard":
        extra = f" ({event['detail']})" if event.get("detail") else ""
        return f"  {at}  guard {event['stage']}: {event['outcome']}{extra}"
    if event["kind"] == "effect":
        return f"  {at}  {effect_text(event)}"
    noun = "write" if event["write"] else "read "
    return f"  {at}  sql {noun} {event['sql']}  [{event['params']} params]"


def effect_text(event: dict[str, Any]) -> str:
    detail = " ".join(
        f"{name}={event[name]}" for name in ("bytes", "ttl_ms") if name in event
    )
    verdict = "ok" if event["ok"] else f"FAILED {event['error']}"
    parts = [f"{event['service']} {event['op']} {event['target']}", detail, verdict]
    return " ".join(part for part in parts if part)


def timeline(entry: dict[str, Any]) -> list[str]:
    route = entry.get("route") or {}
    answer = f"{entry['status']}"
    if entry.get("error"):
        answer += f" {entry['error']['code']}"
    lines = [
        f"request {entry['request_id']}",
        f"  {entry['method']} {entry['path']}"
        + (f"?{entry['query']}" if entry["query"] else "")
        + f"  ->  {answer}  ({entry['duration_ms']} ms)",
        f"  route: {route.get('path', '-')} "
        f"({route.get('handler', 'no route matched')})",
        f"  transaction: {entry['transaction']}; sql statements: "
        f"{entry['sql_statements']}; writes: {entry['writes']}",
    ]
    if entry.get("effects"):
        lines.append(
            f"  external calls: {entry['effects']}; failed: {entry['failed_effects']}"
        )
    if entry["events"]:
        lines.append("timeline:")
        lines += [event_line(event) for event in entry["events"]]
    if entry["dropped"]:
        lines.append(f"  ... {entry['dropped']} more events were dropped (bounded)")
    lines += validation_lines(entry)
    lines += error_lines(entry)
    lines.append(f"note: {LIMITS_NOTE}")
    return lines


def validation_lines(entry: dict[str, Any]) -> list[str]:
    if not entry["validation"]:
        return []
    return ["validation:"] + [
        f"  {item['source']} {item['loc']}: {item['kind']} - {item['message']}"
        for item in entry["validation"]
    ]


def error_lines(entry: dict[str, Any]) -> list[str]:
    error = entry.get("error")
    if not error:
        return []
    lines = [
        f"error: {error['code']}"
        + (f" - {error['message']}" if error["message"] else "")
    ]
    found = explain(error["code"])
    if found:
        lines += [f"  meaning: {found[0]}", f"  fix: {found[1]}"]
    return lines


def pytest_mismatch(output: Path) -> str | None:
    """A warning when the project's pytest ``python_files`` would skip ``output``."""
    try:
        config = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    patterns = (
        config.get("tool", {})
        .get("pytest", {})
        .get("ini_options", {})
        .get("python_files")
    )
    if not patterns or any(fnmatch.fnmatch(output.name, p) for p in patterns):
        return None
    return (
        f"warning: pytest python_files={patterns} will not collect {output.name}; "
        "pass --output with a matching name"
    )


def write_replay(entry: dict[str, Any], args: argparse.Namespace) -> int:
    try:
        slug = slug_of(str(entry["request_id"]))
        target = resolve_target(args.app)
        app = build_app(target)
    except (ProjectError, ValueError, SystemExit, *USAGE_ERRORS) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    output = Path(args.output or f"tests/test_replay_{slug}.py")
    try:
        text = render_replay(entry, target, app.openapi(), args.check)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError:
        print(f"error: {output} exists; not overwriting it", file=sys.stderr)
        return 1
    print(f"wrote {output}")
    if warning := pytest_mismatch(output):
        print(warning, file=sys.stderr)
    return 0


def show(entry: dict[str, Any], *, as_json: bool) -> None:
    print(jsontext.dumps(entry, indent=2) if as_json else "\n".join(timeline(entry)))


def run_code(args: argparse.Namespace) -> int:
    info = explain_code(args.subject, args.source)
    if not info["known"] and not info["raised_at"]:
        print(
            f"error: {args.subject!r} is neither a known error code, nor a request "
            f"in {args.journal}, nor quoted in the searched sources",
            file=sys.stderr,
        )
        return 1
    print(jsontext.dumps(info, indent=2) if args.json else "\n".join(code_lines(info)))
    return 0


def run_explain(args: argparse.Namespace) -> int:
    subject: str = args.subject
    entry = None if subject in CATALOG else find_entry(Path(args.journal), subject)
    if args.as_test:
        if entry is None:
            print(f"error: no request {subject!r} in {args.journal}", file=sys.stderr)
            return 1
        return write_replay(entry, args)
    if entry is None:
        return run_code(args)
    show(entry, as_json=args.json)
    return 0
