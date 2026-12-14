"""Run the ```python blocks of the documentation pages.

Parsing and the child-process runner live here; ``docsexamplestest.py`` runs
one child per page and reports one test per block. Run a page by hand with
``uv run --locked python -m tests.docexamples docs/testing.md``.

A block runs in a fresh namespace against a disposable SQLite database, with
network connections refused. Two HTML comment lines directly before a fence
change that:

* ``<!-- doctest: skip reason="needs Redis" -->`` skips a block that cannot run
  here; the reason is required.
* ``<!-- doctest: skip-page reason="design proposal" -->`` anywhere on a page
  skips all its blocks.
* ``<!-- doctest: continue -->`` runs the block in the namespace of the
  previous block of the page.
"""

import ast
import asyncio
import json
import os
import re
import signal
import socket
import sys
import tempfile
import traceback
from dataclasses import dataclass
from pathlib import Path
from types import FrameType, ModuleType
from typing import Any, Literal, NoReturn

from hinoki.db import Database
from hinoki.orm import use_database

BLOCK_SECONDS = 10
MARKER = re.compile(r"^<!--\s*doctest:\s*(?P<body>.*?)\s*-->$")
SKIP = re.compile(r'^skip(?P<page>-page)?\s+reason="(?P<reason>[^"]{8,})"$')
FENCE_OPEN = re.compile(r"^(?P<indent> *)```python\s*$")

Action = Literal["run", "skip", "continue"]


@dataclass(frozen=True)
class Block:
    line: int
    source: str
    action: Action = "run"
    reason: str = ""
    problem: str = ""


def _marker(text: str) -> tuple[Action, str, str]:
    """The action, reason and problem a marker line states."""
    body = MARKER.match(text.strip())
    if body is None:
        return "run", "", ""
    words = body["body"]
    if words == "continue":
        return "continue", "", ""
    skip = SKIP.match(words)
    if skip is not None:
        return "skip", skip["reason"], ""
    return (
        "run",
        "",
        f"malformed marker {text.strip()!r}: skip needs reason of 8+ chars",
    )


def _fenced(lines: list[str], start: int, indent: int) -> tuple[str, int]:
    """The dedented source of the fence opened before ``start`` and the line
    after its closing fence."""
    end = start
    while end < len(lines) and lines[end].strip() != "```":
        end += 1
    body = [line[indent:] if line.strip() else "" for line in lines[start:end]]
    return "\n".join(body) + "\n", end + 1


def _marker_before(lines: list[str], fence: int) -> str:
    """The marker line right above a fence, ignoring blank lines."""
    above = fence - 1
    while above >= 0 and not lines[above].strip():
        above -= 1
    if above >= 0 and lines[above].strip().startswith("<!-- doctest:"):
        return lines[above]
    return ""


def _page_skip(lines: list[str]) -> str:
    for line in lines:
        marker = MARKER.match(line.strip())
        skip = SKIP.match(marker["body"]) if marker else None
        if skip is not None and skip["page"]:
            return skip["reason"]
    return ""


def extract(text: str) -> list[Block]:
    lines = text.splitlines()
    page_reason = _page_skip(lines)
    blocks: list[Block] = []
    index = 0
    while index < len(lines):
        opened = FENCE_OPEN.match(lines[index])
        if opened is None:
            index += 1
            continue
        source, after = _fenced(lines, index + 1, len(opened["indent"]))
        action, reason, problem = _marker(_marker_before(lines, index))
        if page_reason:
            action, reason = "skip", page_reason
        blocks.append(Block(index + 1, source, action, reason, problem))
        index = after
    return blocks


class BlockTimeout(Exception):
    pass


def _expire(signum: int, frame: FrameType | None) -> NoReturn:
    raise BlockTimeout(f"the block ran longer than {BLOCK_SECONDS} seconds")


def _refuse_network() -> None:
    def refuse(*args: Any, **kwargs: Any) -> NoReturn:
        raise OSError("network access is refused while running documentation")

    socket.socket.connect = refuse  # type: ignore[method-assign]
    socket.socket.connect_ex = refuse  # type: ignore[method-assign]
    socket.getaddrinfo = refuse


async def _execute(source: str, filename: str, namespace: dict[str, Any]) -> None:
    try:
        plain = compile(source, filename, "exec")
    except SyntaxError:
        code = compile(source, filename, "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        await eval(code, namespace)  # noqa: S307 - our own documentation
        return
    # A block with no top-level await is a script: it may call asyncio.run().
    await asyncio.to_thread(exec, plain, namespace)


def _failure(error: BaseException, filename: str) -> str:
    frames = traceback.extract_tb(error.__traceback__)
    ours = [frame for frame in frames if frame.filename == filename]
    where = f" (line {ours[-1].lineno} of the block)" if ours else ""
    return f"{type(error).__name__}: {error}{where}"


async def _run_block(
    block: Block, filename: str, namespace: dict[str, Any]
) -> str | None:
    signal.setitimer(signal.ITIMER_REAL, BLOCK_SECONDS)
    try:
        await _execute(block.source, filename, namespace)
    except BaseException as error:
        if isinstance(error, KeyboardInterrupt):
            raise
        return _failure(error, filename)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    return None


def _fresh() -> dict[str, Any]:
    # Annotation resolution (``from __future__ import annotations``) looks the
    # module up by name.
    module = ModuleType("docexample")
    sys.modules["docexample"] = module
    return module.__dict__


async def run_page(blocks: list[Block], page: str) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    namespace = _fresh()
    with tempfile.TemporaryDirectory(prefix="hinoki-docs-") as scratch:
        os.chdir(scratch)
        database = await Database.connect(f"sqlite://{scratch}/docs.sqlite3")
        try:
            with use_database(database):
                for block in blocks:
                    if block.action != "continue":
                        namespace = _fresh()
                    results.append(await _one(block, page, namespace, results))
        finally:
            database.close()
    return results


async def _one(
    block: Block,
    page: str,
    namespace: dict[str, Any],
    done: list[dict[str, str]],
) -> dict[str, str]:
    if block.problem:
        return {"status": "fail", "detail": block.problem}
    if block.action == "skip":
        return {"status": "skip", "detail": block.reason}
    if block.action == "continue" and (not done or done[-1]["status"] != "pass"):
        return {"status": "fail", "detail": "continues a block that did not pass"}
    detail = await _run_block(block, f"{page}:{block.line}", namespace)
    return (
        {"status": "pass"} if detail is None else {"status": "fail", "detail": detail}
    )


def main(argv: list[str]) -> int:
    page = Path(argv[0])
    blocks = extract(page.read_text(encoding="utf-8"))
    signal.signal(signal.SIGALRM, _expire)
    _refuse_network()
    results = asyncio.run(run_page(blocks, page.name))
    sys.stdout.write("\n" + json.dumps(results) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
