"""Preview on one worker process, confirm on another, under Kiso and Granian."""

import asyncio
import contextlib
import html as html_mod
import http.client
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlencode

import pytest

from examples.admin_vouchers_import import init_and_seed_vouchers_db
from tests.adminsharedstagingtest import BACK, CSV
from tests.runtime.harness import free_port, wait_ready

ROOT = Path(__file__).resolve().parents[2]
BOUNDARY = "workersboundary"
pytestmark = pytest.mark.runtime


def start(server: str, port: int, env: dict[str, str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "hinoki",
            "serve",
            "tests.adminworkersapp:app",
            "--server",
            server,
            "--port",
            str(port),
        ],
        cwd=ROOT,
        env={**os.environ, **env},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def stop(process: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(10)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)


def call(
    port: int,
    method: str,
    path: str,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], str]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    connection.request(method, path, body or None, headers or {})
    response = connection.getresponse()
    text = response.read().decode()
    found = {name.lower(): value for name, value in response.getheaders()}
    connection.close()
    return response.status, found, text


def multipart(fields: dict[str, str], name: str, content: bytes) -> bytes:
    head = "".join(
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{key}"'
        f"\r\n\r\n{value}\r\n"
        for key, value in fields.items()
    )
    file = (
        (
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"; '
            'filename="v.csv"\r\nContent-Type: text/csv\r\n\r\n'
        ).encode()
        + content
        + b"\r\n"
    )
    return head.encode() + file + f"--{BOUNDARY}--\r\n".encode()


@pytest.fixture(params=["kiso", "granian"])
def workers(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[tuple[int, int, str, Path]]:
    db = f"sqlite://{tmp_path / 'workers.sqlite3'}"
    stage = tmp_path / "stage"
    asyncio.run(init_and_seed_vouchers_db(db))
    env = {"VOUCHERS_DB_URL": db, "VOUCHERS_STAGE_DIR": str(stage)}
    ports = (free_port(), free_port())
    processes = [start(request.param, port, env) for port in ports]
    try:
        for port in ports:
            wait_ready(port, "/admin/vouchers-import")
        yield ports[0], ports[1], db, stage
    finally:
        for process in processes:
            stop(process)


def test_preview_and_confirm_on_two_worker_processes(
    workers: tuple[int, int, str, Path],
) -> None:
    first, second, _db, stage = workers
    status, _, page = call(first, "GET", "/admin/vouchers-import")
    assert status == 200, page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page)
    assert csrf is not None
    headers = {"cookie": f"hinoki_csrf={csrf[1]}"}

    fields = {
        "csrf": csrf[1],
        "_form": "Preview import",
        "campaign": "Two Workers",
        "note": "n",
        "return_to": BACK,
    }
    status, _, shown = call(
        first,
        "POST",
        "/admin/vouchers-import/run",
        multipart(fields, "file", CSV),
        {**headers, "content-type": f"multipart/form-data; boundary={BOUNDARY}"},
    )
    assert status == 200, shown
    hidden = {
        k: html_mod.unescape(v)
        for k, v in re.findall(r'type="hidden" name="([^"]+)" value="([^"]*)"', shown)
    }
    assert len(list(stage.glob("stage-*"))) == 1

    confirm = urlencode(
        [
            ("csrf", csrf[1]),
            ("_stage", hidden["_stage"]),
            ("_confirmed", hidden["_confirmed"]),
            ("return_to", hidden["return_to"]),
        ]
    ).encode()
    form = {**headers, "content-type": "application/x-www-form-urlencoded"}
    status, response, text = call(
        second, "POST", "/admin/vouchers-import/run", confirm, form
    )
    assert status == 303, text
    location = response["location"]
    assert "status=active" in location and "page=2" in location

    replay, _, _ = call(first, "POST", "/admin/vouchers-import/run", confirm, form)
    assert replay == 409

    # Either worker shows the outcome the other one left.
    for port in (first, second):
        status, _, landing = call(port, "GET", location, headers=headers)
        text = html_mod.unescape(landing)
        assert "Imported 2 vouchers for Two Workers." in text
        assert "VCH-BAD-01: Discount must be positive" in text
    deadline = time.monotonic() + 5
    while list(stage.glob("claimed-*")) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert list(stage.glob("stage-*")) == []
    assert list(stage.glob("claimed-*")) == []
