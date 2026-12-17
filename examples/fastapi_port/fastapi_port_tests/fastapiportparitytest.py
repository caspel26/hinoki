"""``hinoki parity run`` of the catalogue against a stand-in and the real port.

The reference is the stdlib stand-in of the old API (FastAPI is not installed
here); the candidate is the port served by ``hinoki serve`` in a child process.
"""

import json
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi_standin.server import Pantry, handler

from hinoki.__main__ import main

pytestmark = pytest.mark.runtime

ROOT = Path(__file__).parents[1]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def old_api() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler(Pantry()))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def new_api() -> Iterator[str]:
    port = free_port()
    command = [sys.executable, "-m", "hinoki", "serve", "--port", str(port)]
    process = subprocess.Popen(  # noqa: S603 - our own interpreter and arguments
        command, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(f"{url}/items", timeout=1).close()  # noqa: S310
            break
        except OSError:
            time.sleep(0.1)
    else:
        process.kill()
        raise AssertionError("the port did not become ready")
    yield url
    process.terminate()
    process.wait(timeout=15)


def run_parity(
    old: str, new: str, catalogue: Path, report: Path, monkeypatch: pytest.MonkeyPatch
) -> int:
    monkeypatch.setenv("PANTRY_TOKEN", "demo-token")
    monkeypatch.setenv("PANTRY_BAD_TOKEN", "wrong-token")
    arguments = ["parity", "run", str(catalogue), "--ref", old, "--cand", new]
    return main([*arguments, "--allow-mutations", "--report", str(report)])


def test_the_only_differences_are_the_listed_ones(
    old_api: str, new_api: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = tmp_path / "report.json"

    code = run_parity(old_api, new_api, ROOT / "parity.toml", report, monkeypatch)

    totals = json.loads(report.read_text())["totals"]
    assert code == 0
    assert (totals["equal"], totals["expected"]) == (5, 5)
    assert totals["diverged"] == totals["error"] == 0


def test_without_the_listed_differences_the_run_fails(
    old_api: str, new_api: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = (ROOT / "parity.toml").read_text()
    bare = tmp_path / "parity.toml"
    bare.write_text(text[: text.index("[[divergence]]")])
    report = tmp_path / "report.json"

    code = run_parity(old_api, new_api, bare, report, monkeypatch)

    assert code == 1
    assert json.loads(report.read_text())["totals"]["diverged"] == 5
