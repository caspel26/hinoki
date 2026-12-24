"""``hinoki mail queue`` and ``hinoki mail worker`` on a disposable SQLite file."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from hinoki import Hinoki, mail
from hinoki.__main__ import main
from hinoki.db import Database
from hinoki.fields import Secret
from hinoki.mailqueue import EmailQueue, EmailQueueModule
from hinoki.mailqueue_store.models import EmailOutboxRow
from hinoki.orm import use_database
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.settings import (
    AppSettings,
    DatabaseSettings,
    EmailBackend,
    EmailSettings,
)

REPO = Path(__file__).resolve().parents[1]
APP = "tests.mailqueueclitest:make_app"


class QueueSettings(AppSettings):
    database: DatabaseSettings
    email: EmailSettings


def make_app() -> Hinoki:
    return Hinoki(
        settings=QueueSettings(
            database=DatabaseSettings(
                url=Secret(f"sqlite://{os.environ['MAILQUEUE_TEST_DB']}")
            ),
            email=EmailSettings(
                backend=EmailBackend.CONSOLE, default_sender="noreply@example.com"
            ),
        ),
        modules=[EmailQueueModule()],
    )


def message(subject: str) -> mail.Message:
    return mail.Message(
        to=("ada@example.com",),
        sender="noreply@example.com",
        subject=subject,
        text="Body",
    )


async def seed(database_file: Path, *subjects: str) -> list[str]:
    database = await Database.connect(f"sqlite://{database_file}")
    try:
        await database.aexecute(
            create_table_sql(
                EmailOutboxRow.__table__, table_state(EmailOutboxRow), "sqlite"
            )
        )
        queue = EmailQueue()
        with use_database(database):
            return [
                (await queue.aenqueue(message(subject), idempotency_key=subject)).id
                for subject in subjects
            ]
    finally:
        database.close()


async def kill_one(database_file: Path, mail_id: str) -> None:
    database = await Database.connect(f"sqlite://{database_file}")
    try:
        await database.aexecute(
            "UPDATE hinoki_email_outbox SET status = 'dead', last_error = 'x', "
            "attempt = 5, possibly_sent = 1 WHERE id = ?1",
            mail_id,
        )
    finally:
        database.close()


def test_queue_stats_dead_and_requeue(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_file = tmp_path / "queue.db"
    monkeypatch.setenv("MAILQUEUE_TEST_DB", str(database_file))
    ids = asyncio.run(seed(database_file, "one", "two"))
    asyncio.run(kill_one(database_file, ids[0]))

    assert main(["mail", "queue", "stats", APP, "--format", "json"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert (stats["pending"], stats["dead"], stats["sent"]) == (1, 1, 0)

    assert main(["mail", "queue", "dead", APP, "--format", "json"]) == 0
    [dead] = json.loads(capsys.readouterr().out)["dead"]
    assert dead["id"] == ids[0] and dead["possibly_sent"] is True
    assert "ada@example.com" not in json.dumps(dead)

    assert main(["mail", "queue", "requeue", ids[0], APP]) == 0
    assert main(["mail", "queue", "requeue", ids[0], APP]) == 1
    capsys.readouterr()
    assert main(["mail", "queue", "stats", APP, "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["pending"] == 2


def test_the_worker_command_delivers_then_drains_on_sigterm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_file = tmp_path / "worker.db"
    monkeypatch.setenv("MAILQUEUE_TEST_DB", str(database_file))
    monkeypatch.setenv("PYTHONUNBUFFERED", "1")
    asyncio.run(seed(database_file, "delivered-by-cli"))
    child = subprocess.Popen(
        [sys.executable, "-m", "hinoki", "mail", "worker", APP],
        cwd=REPO,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        seen = ""
        while "Subject: delivered-by-cli" not in seen:
            line = child.stdout.readline()
            assert line, child.stderr.read() if child.stderr else ""
            seen += line
        child.send_signal(signal.SIGTERM)
        assert child.wait(timeout=20) == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    ids = asyncio.run(_statuses(database_file))
    assert ids == ["sent"]


async def _statuses(database_file: Path) -> list[str]:
    database = await Database.connect(f"sqlite://{database_file}")
    try:
        rows = await database.afetch("SELECT status FROM hinoki_email_outbox")
        return [str(row["status"]) for row in rows]
    finally:
        database.close()


@pytest.mark.parametrize(
    "command", [["mail", "queue", "stats"], ["mail", "worker"], ["worker"]]
)
def test_worker_preserves_application_exit(
    command: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / "exiting_app.py").write_text('raise SystemExit("settings are wrong")')
    with pytest.raises(SystemExit, match="settings are wrong"):
        main([*command, "exiting_app:app"])
