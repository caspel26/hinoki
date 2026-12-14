"""A replay keeps the Host, the cookie names and the tenant header, and can call a
project function for assertions on its own database, Redis and external calls."""

import importlib.util
from pathlib import Path

import pytest

from hinoki import Hinoki, http
from hinoki.__main__ import main
from hinoki.journal import Journal
from hinoki.testing import ASGIClient

SEEN: list[object] = []


@http.get("/who")
async def who() -> dict[str, str]:
    return {"ok": "yes"}


def make_app() -> Hinoki:
    return Hinoki(include=[who])


def project_check(reply: object) -> None:
    SEEN.append(reply)


async def journaled(dump: Path) -> str:
    log = Journal(path=dump)
    headers = {
        "host": "acme.example.test",
        "cookie": "session=real-session-value; theme=dark",
        "x-tenant": "acme",
        "authorization": "Bearer real-token",
    }
    async with ASGIClient(make_app(), journal=log) as client:
        await client.get("/who", headers=headers)
    return log.entries[0].request_id or ""


async def test_the_replay_carries_host_cookie_names_and_tenant(
    tmp_path: Path,
) -> None:
    dump = tmp_path / "journal.jsonl"
    request_id = await journaled(dump)
    output = tmp_path / "replay_test.py"
    command = ["explain", request_id, "--journal", str(dump), "--as-test"]
    command += ["--output", str(output), "--app", f"{__name__}:make_app"]
    command += ["--check", f"{__name__}:project_check"]
    assert main(command) == 0
    text = output.read_text()
    for secret in ("real-session-value", "real-token", "dark"):
        assert secret not in text
    assert "'host': 'acme.example.test'" in text
    assert "'cookie': 'session=synthetic-session; theme=synthetic-theme'" in text
    assert "'x-tenant': 'acme'" in text
    spec = importlib.util.spec_from_file_location("replay_generated", output)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    SEEN.clear()
    next(v for k, v in vars(module).items() if k.startswith("test_"))()
    assert len(SEEN) == 1


async def test_a_malformed_check_target_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dump = tmp_path / "journal.jsonl"
    request_id = await journaled(dump)
    command = ["explain", request_id, "--journal", str(dump), "--as-test"]
    command += [
        "--output",
        str(tmp_path / "x_test.py"),
        "--app",
        f"{__name__}:make_app",
    ]
    command += ["--check", "not a target"]
    assert main(command) == 2
    assert "module:function" in capsys.readouterr().err
