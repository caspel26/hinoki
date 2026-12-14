"""The request journal and ``hinoki explain``: a 422 and a 409 seeded end to end."""

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

from hinoki import Hinoki, Schema, db, errors, http, journal
from hinoki.__main__ import main
from hinoki.db import Database, DatabaseModule
from hinoki.journal import Entry, Journal
from hinoki.journalcapture import open_entry
from hinoki.orm import current_database
from hinoki.testing import ASGIClient, SyncClient

DATABASE_VARIABLE = "HINOKI_EXPLAIN_TEST_DATABASE"


class Item(Schema):
    name: str
    qty: int
    password: str | None = None


class NameTaken(errors.Conflict):
    code = "name_taken"
    message = "That name is taken."


@http.post("/items", status=201, errors=[NameTaken])
@db.atomic
async def create_item(data: Item) -> Item:
    database = current_database()
    taken = await database.afetch(
        "SELECT name FROM explain_items WHERE name = ?", data.name
    )
    if taken:
        raise NameTaken
    await database.aexecute("INSERT INTO explain_items (name) VALUES (?)", data.name)
    return data


def make_app() -> Hinoki:
    import os  # noqa: PLC0415 - the generated replay calls this factory

    url = os.environ[DATABASE_VARIABLE]
    return Hinoki(include=[create_item], modules=[DatabaseModule(url)])


@pytest.fixture
async def url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    url = f"sqlite://{tmp_path / 'explain.sqlite3'}"
    opened = await Database.connect(url, max_size=1)
    await opened.aexecute("CREATE TABLE explain_items (name text PRIMARY KEY)")
    opened.close()
    monkeypatch.setenv(DATABASE_VARIABLE, url)
    return url


async def seeded(dump: Path | None = None) -> tuple[Journal, dict[str, str]]:
    """A created row, a 409 on it and a 422, journaled; request id per outcome."""
    log = Journal(path=dump)
    async with ASGIClient(make_app(), journal=log) as client:
        headers = {"authorization": "Bearer real-secret-value", "x-trace": "a@b.org"}
        sent = [
            ("created", {"name": "a", "qty": 1}),
            ("conflict", {"name": "a", "qty": 1, "password": "hunter2"}),
            ("invalid", {"name": "b", "qty": "many"}),
        ]
        for _, body in sent:
            await client.post("/items", json=body, headers=headers, query="token=zzz")
    ids = {
        label: entry.request_id or ""
        for (label, _), entry in zip(sent, log.entries, strict=True)
    }
    return log, ids


async def test_the_journal_records_each_outcome(url: str) -> None:
    log, ids = await seeded()
    created, conflict, invalid = (
        log.get(ids[k]) for k in ("created", "conflict", "invalid")
    )
    assert created is not None and conflict is not None and invalid is not None
    assert [
        e["kind"] + ":" + e.get("action", e.get("op", ""))
        for e in created.events
        if e["kind"] in ("tx", "sql")
    ] == [
        "tx:begin",
        "sql:SELECT",
        "sql:INSERT",
        "tx:commit",
    ]
    assert (created.status, created.transaction(), created.to_dict()["writes"]) == (
        201,
        "committed",
        1,
    )
    first_sql = next(e for e in created.events if e["kind"] == "sql")
    assert first_sql["params"] == 1
    assert (conflict.status, conflict.transaction()) == (409, "rolled_back")
    assert conflict.error == {"code": "name_taken", "message": "That name is taken."}
    rollback = next(
        e for e in conflict.events if e["kind"] == "tx" and e["action"] == "rollback"
    )
    assert rollback == {
        "kind": "tx",
        "action": "rollback",
        "error": "NameTaken",
        "t_ms": rollback["t_ms"],
    }
    assert conflict.events[-1]["detail"] == "409 name_taken"
    assert invalid.status == 422
    assert [e for e in invalid.events if e["kind"] != "guard"] == []
    assert invalid.validation == [
        {
            "source": "body",
            "loc": "data.qty",
            "kind": "type",
            "message": "expected an integer",
        }
    ]
    assert conflict.route == {"path": "/items", "handler": "create_item"}


async def test_secrets_and_personal_data_never_enter_the_journal(url: str) -> None:
    log, ids = await seeded()
    entry = log.get(ids["conflict"])
    assert entry is not None
    dumped = json.dumps(entry.to_dict())
    for secret in ("real-secret-value", "hunter2", "zzz", "a@b.org"):
        assert secret not in dumped
    assert entry.request["headers"]["authorization"] == "[REDACTED]"
    assert entry.request["body"]["password"] == "synthetic-secret"  # noqa: S105
    assert entry.query == "token=synthetic"
    assert "SELECT name FROM explain_items WHERE name = ?" in dumped


def test_sql_literals_are_masked_and_values_are_never_stored() -> None:
    entry = Entry("GET", "/")
    with Journal().capture(entry):
        journal.note_sql("SELECT 1 WHERE email = 'ann@example.org'", 0)
    assert entry.events[0]["sql"] == "SELECT 1 WHERE email = '?'"


def test_the_journal_is_bounded_and_idle_without_an_open_entry() -> None:
    journal.note_sql("SELECT 1", 0)  # no entry open: nothing happens
    log = Journal(max_entries=2)
    for number in range(3):
        entry = open_entry("GET", f"/n{number}", "", [], b"")
        entry.request_id = f"id{number}"
        with log.capture(entry):
            for _ in range(journal.MAX_EVENTS + 5):
                journal.note_tx("begin")
        log.keep(entry)
    assert [e.request_id for e in log.entries] == ["id1", "id2"]
    assert len(entry.events) == journal.MAX_EVENTS
    assert entry.dropped == 5


def test_a_client_without_a_journal_records_nothing(url: str) -> None:
    with SyncClient(make_app()) as client:
        assert client.post("/items", json={"name": "z", "qty": 1}).status == 201
    assert journal.current.get() is None


async def test_explain_prints_the_timeline_and_json(
    url: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dump = tmp_path / "journal.jsonl"
    _, ids = await seeded(dump)
    assert main(["explain", ids["conflict"][-10:], "--journal", str(dump)]) == 0
    text = capsys.readouterr().out
    assert "POST /items" in text and "409 name_taken" in text
    assert "transaction: rolled_back" in text
    assert "tx rollback (NameTaken)" in text
    assert "sql read  SELECT name FROM explain_items WHERE name = ?  [1 params]" in text
    assert main(["explain", ids["invalid"], "--journal", str(dump), "--json"]) == 0
    entry = json.loads(capsys.readouterr().out)
    assert entry["validation"][0]["loc"] == "data.qty"
    assert main(["explain", "0" * 32, "--journal", str(dump)]) == 1


def test_explain_a_code_gives_the_meaning_and_where_it_is_raised(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "src"
    source.mkdir()
    (source / "rules.py").write_text('code = "name_taken"\n')
    args = ["explain", "name_taken", "--journal", str(tmp_path / "none")]
    assert main([*args, "--source", str(source)]) == 0
    assert f"{source / 'rules.py'}:1" in capsys.readouterr().out
    assert main(["explain", "unique_conflict", "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["known"] and "UniqueViolation" in info["fix"]
    assert main([*args]) == 1


def load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_replay_file_runs_and_asserts_the_recorded_answer(
    url: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dump = tmp_path / "journal.jsonl"
    _, ids = await seeded(dump)
    output = tmp_path / "out" / "test_replay_conflict.py"
    command = ["explain", ids["conflict"], "--journal", str(dump)]
    command += ["--as-test", "--output", str(output), "--app", f"{__name__}:make_app"]
    assert main(command) == 0
    text = output.read_text()
    for secret in ("real-secret-value", "hunter2", "a@b.org", "zzz"):
        assert secret not in text
    assert "'authorization': 'Bearer synthetic-token'" in text
    assert "assert reply.status == 409" in text
    function = next(v for k, v in vars(load(output)).items() if k.startswith("test_"))
    function()  # the seeded row is in the database, so the conflict repeats
    capsys.readouterr()
    assert main(command) == 1
    assert "not overwriting" in capsys.readouterr().err


async def test_the_replay_derives_a_body_the_journal_lacks(
    url: str, tmp_path: Path
) -> None:
    dump = tmp_path / "journal.jsonl"
    log = Journal(path=dump)
    async with ASGIClient(make_app(), journal=log) as client:
        await client.post(
            "/items",
            body=b'{"name":"c","qty":1,' + b" " * 20_000 + b"}",
            headers={"content-type": "application/json"},
        )
    entry = next(iter(log.entries))
    assert entry.request["body_state"] == "too_large"
    output = tmp_path / "test_replay_derived.py"
    command = ["explain", entry.request_id or "", "--journal", str(dump), "--as-test"]
    command += ["--output", str(output), "--app", f"{__name__}:make_app"]
    assert main(command) == 0
    text = output.read_text()
    assert "derived from the OpenAPI schema" in text and "json={'name': " in text
    assert "TODO" not in text


@http.get("/sync")
def sync_probe() -> dict[str, int]:
    journal.note_tx("begin")
    return {"ok": 1}


def test_events_from_a_worker_thread_reach_the_entry() -> None:
    log = Journal()
    with SyncClient(Hinoki(include=[sync_probe]), journal=log) as client:
        assert client.get("/sync").status == 200
    events = next(iter(log.entries)).events
    assert [e["action"] for e in events if e["kind"] == "tx"] == ["begin"]
