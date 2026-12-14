"""Failure-only runners for the development MCP server: pytest, ``hinoki check``
and ``hinoki doctor``. Every result lists what is wrong and nothing that passed,
so an agent reads a few hundred bytes instead of a full report.

Running tests executes project code in a child process; the server offers that
tool only when its owner asks for it (``hinoki mcp --tests``).
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import re
import signal
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from hinoki import jsontext
from hinoki.cli import doctor
from hinoki.cli.check import run_check

DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 600
MAX_SELECTORS = 20
MAX_FAILURES = 50
MAX_MESSAGE = 300
MAX_REPLY = 16_000
MAX_OUTPUT_TAIL = 2_000
USAGE_EXIT = 2
SELECTOR = re.compile(r"[\w.][\w./:\[\]-]{0,199}")
KEYWORD = re.compile(r"[\w][\w ().:\[\]-]{0,199}")
LOCATION = re.compile(r"^(\S+\.py):(\d+): ", re.MULTILINE)
REQUEST_ID = re.compile(r"request[_-]?id[\"'=: ]+([\w-]{6,64})", re.IGNORECASE)


class DevToolError(Exception):
    """The tool input or the run itself is unusable."""


def short(text: str, limit: int = MAX_MESSAGE) -> str:
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= limit else one_line[: limit - 1] + "…"


def checked_selectors(raw: object, root: Path) -> list[str]:
    """Paths or node ids inside ``root``; nothing that could be a pytest option."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_SELECTORS:
        raise DevToolError(f"'selectors' must be a list of at most {MAX_SELECTORS}")
    for item in raw:
        if not isinstance(item, str) or not SELECTOR.fullmatch(item):
            raise DevToolError(f"not a test path or node id: {item!r}")
        target = (root / item.split("::", 1)[0]).resolve()
        if not target.is_relative_to(root.resolve()) or not target.exists():
            raise DevToolError(f"no such path inside the project: {item!r}")
    return list(raw)


def checked_timeout(raw: object) -> int:
    if raw is None:
        return DEFAULT_TIMEOUT
    if not isinstance(raw, int) or isinstance(raw, bool) or not 1 <= raw <= MAX_TIMEOUT:
        raise DevToolError(f"'timeout' must be an integer from 1 to {MAX_TIMEOUT}")
    return raw


def checked_keyword(raw: object) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not KEYWORD.fullmatch(raw):
        raise DevToolError("'keyword' must be a plain pytest -k expression")
    return raw


def run_bounded(command: list[str], cwd: Path, log: Path, timeout: int) -> bool:
    """Run ``command`` with output going to ``log``; ``True`` when it timed out.
    The whole process group is killed, so no child outlives the limit."""
    with log.open("wb") as sink:
        process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            command,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            process.wait(timeout)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            return True
    return False


def node_id(classname: str, name: str, root: Path) -> str:
    """``path.py::Class::test`` from JUnit's dotted class name when that file exists."""
    parts = classname.split(".") if classname else []
    for size in range(len(parts), 0, -1):
        if (root / ("/".join(parts[:size]) + ".py")).is_file():
            rest = [*parts[size:], name]
            return "/".join(parts[:size]) + ".py::" + "::".join(rest)
    return f"{classname}::{name}" if classname else name


def failure_of(case: ET.Element, root: Path) -> dict[str, Any] | None:
    problem = case.find("failure")
    if problem is None:
        problem = case.find("error")
    if problem is None:
        return None
    body = problem.text or ""
    where = LOCATION.findall(body)
    noise = "\n".join(
        [body, problem.get("message", "")]
        + [(case.findtext(tag) or "") for tag in ("system-out", "system-err")]
    )
    seen = REQUEST_ID.findall(noise)
    return {
        "id": node_id(case.get("classname", ""), case.get("name", ""), root),
        "kind": problem.tag,
        "message": short(problem.get("message") or body),
        "file": where[-1][0] if where else None,
        "line": int(where[-1][1]) if where else None,
        "request_id": seen[-1] if seen else None,
    }


def read_report(
    report: Path, root: Path
) -> tuple[dict[str, int], list[dict[str, Any]]]:
    suites = ET.parse(report).getroot()  # noqa: S314 - our own pytest wrote it
    cases = list(suites.iter("testcase"))
    failures = [found for case in cases if (found := failure_of(case, root))]
    skipped = sum(case.find("skipped") is not None for case in cases)
    counts = {
        "passed": len(cases) - len(failures) - skipped,
        "failed": len(failures),
        "skipped": skipped,
    }
    return counts, failures


def fit_reply(failures: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """The failures that fit the size cap, and whether some were left out."""
    kept: list[dict[str, Any]] = []
    size = 0
    for item in failures[:MAX_FAILURES]:
        size += len(jsontext.dumps(item))
        if size > MAX_REPLY:
            break
        kept.append(item)
    return kept, len(kept) < len(failures)


def tail_of(log: Path) -> str:
    data = log.read_bytes()[-MAX_OUTPUT_TAIL:]
    return data.decode("utf-8", "replace")


def pytest_command(
    report: Path, selectors: list[str], keyword: str | None
) -> list[str]:
    command = [
        sys.executable,
        "-m",
        "pytest",
        f"--junitxml={report}",
        "--tb=short",
        "-q",
        "-p",
        "no:cacheprovider",
    ]
    if keyword is not None:
        command += ["-k", keyword]
    return [*command, "--", *selectors]


def run_tests(args: dict[str, Any], root: Path) -> dict[str, Any]:
    selectors = checked_selectors(args.get("selectors"), root)
    keyword = checked_keyword(args.get("keyword"))
    timeout = checked_timeout(args.get("timeout"))
    with tempfile.TemporaryDirectory(prefix="hinoki-mcp-") as scratch:
        report, log = Path(scratch, "report.xml"), Path(scratch, "output.log")
        timed_out = run_bounded(
            pytest_command(report, selectors, keyword), root, log, timeout
        )
        if not report.is_file():
            reason = "timed out" if timed_out else "pytest produced no report"
            return {
                "ok": False,
                "error": f"{reason} after {timeout}s" if timed_out else reason,
                "output_tail": tail_of(log),
                "truncated": True,
            }
        counts, failures = read_report(report, root)
    kept, cut = fit_reply(failures)
    return {
        "ok": not failures and not timed_out,
        "timed_out": timed_out,
        "counts": counts,
        "failures": kept,
        "truncated": cut,
    }


def check_namespace(
    target: str | None,
    rules: str | None,
    packages: tuple[str, ...],
    waivers: Path | None,
    phase: str | None,
) -> argparse.Namespace:
    return argparse.Namespace(
        target=target,
        rules=rules,
        package=list(packages) or None,
        phase=phase,
        waivers=str(waivers) if waivers else None,
        format="json",
        allow_effects=False,
        live=False,
        database=None,
        lanes_against=None,
        theme=None,
    )


def check_failures(namespace: argparse.Namespace) -> dict[str, Any]:
    """Run ``hinoki check`` in-process and keep only the failing diagnostics."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = run_check(namespace)
    if code == USAGE_EXIT:
        raise DevToolError(short(err.getvalue() or "hinoki check could not run"))
    report = jsontext.loads(out.getvalue())
    broken = [
        {
            key: d[key]
            for key in ("rule", "subject", "location", "message", "fix")
            if d.get(key)
        }
        for d in report["diagnostics"]
        if d["severity"] == "error" and d["status"] != "waived"
    ]
    kept, cut = fit_reply(broken)
    return {
        "ok": not broken,
        "failing": len(broken),
        "diagnostics": kept,
        "truncated": cut,
    }


def doctor_failures(target: str | None) -> dict[str, Any]:
    """Run ``hinoki doctor``'s checks and keep only the ones that failed."""
    checks, _ = doctor.collect(target)
    broken = [
        {
            key: value
            for key, value in {
                "id": c.id,
                "message": short(c.message),
                "fix": c.remediation,
            }.items()
            if value
        }
        for c in checks
        if c.status == "failed"
    ]
    return {
        "ok": not broken,
        "failed": len(broken),
        "warnings": sum(c.status == "warning" for c in checks),
        "checks": broken,
    }
