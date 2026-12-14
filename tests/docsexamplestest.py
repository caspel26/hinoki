"""Every ```python block of docs/ runs, or says why it cannot."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.docexamples import BLOCK_SECONDS, Block, extract

ROOT = Path(__file__).resolve().parent.parent
# ``docs/*-DESIGN.md`` are local, git-ignored working notes, not documentation.
PAGES = sorted(
    page
    for page in (ROOT / "docs").rglob("*.md")
    if not page.name.endswith("-DESIGN.md")
    and any(
        block.action != "skip" or block.problem
        for block in extract(page.read_text(encoding="utf-8"))
    )
)


def run_child(page: Path, blocks: list[Block]) -> list[dict[str, str]]:
    budget = 30 + BLOCK_SECONDS * len(blocks)
    done = subprocess.run(
        [sys.executable, "-m", "tests.docexamples", str(page)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=budget,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    results: list[dict[str, str]] = json.loads(done.stdout.splitlines()[-1])
    return results


@pytest.mark.parametrize("page", PAGES, ids=lambda page: str(page.relative_to(ROOT)))
def test_the_python_blocks_of_a_page_run(page: Path) -> None:
    blocks = extract(page.read_text(encoding="utf-8"))
    results = run_child(page, blocks)
    failures = [
        f"line {block.line}: {result['detail']}"
        for block, result in zip(blocks, results, strict=True)
        if result["status"] == "fail"
    ]
    assert not failures, (
        "documentation example drift; fix the example or mark it with "
        '<!-- doctest: skip reason="..." -->:\n' + "\n".join(failures)
    )


def test_a_skip_marker_needs_a_reason() -> None:
    text = "<!-- doctest: skip -->\n```python\nraise SystemExit\n```\n"
    (block,) = extract(text)
    assert block.problem
    assert (
        extract(text.replace("skip", 'skip reason="needs Redis"'))[0].action == "skip"
    )


def test_a_continue_marker_shares_the_namespace() -> None:
    text = "```python\nx = 1\n```\n\n<!-- doctest: continue -->\n\n```python\nx\n```\n"
    assert [block.action for block in extract(text)] == ["run", "continue"]
