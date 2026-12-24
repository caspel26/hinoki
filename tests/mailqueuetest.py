"""The durable email queue: enqueue with the application's transaction, claims,
retries, the dead state, outages, draining and a worker killed mid-send, against
a disposable SQLite file and the fake SMTP server (synthetic recipients only)."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from pathlib import Path

import pytest

from hinoki import context, db, mail
from hinoki.db import Database
from hinoki.mailqueue import (
    EmailQueue,
    EmailQueueError,
    EmailQueueFull,
    EmailQueueWorker,
    QueuedMail,
    _acquire_unless_stopped,
    message_from_json,
    message_to_json,
)
from hinoki.mailqueue_store.models import EmailOutboxRow
from hinoki.orm import migrator, use_database
from hinoki.orm.migrations import dialect_file, latest_state, plan, state_of, statements
from hinoki.settings import EmailSettings
from tests.mailserver import CLOSE, STALL, FakeSMTP

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "python/hinoki/mailqueue_store/migrations/0001-initial.sql"
)
MYSQL_URL = os.environ.get("HINOKI_TEST_MYSQL_URL")
REPO = Path(__file__).resolve().parents[1]
Kind = mail.EmailErrorKind


async def migrated(database: Database) -> None:
    await database.aexecute("DROP TABLE IF EXISTS hinoki_email_outbox")
    source = dialect_file(MIGRATION, database.dialect)
    for statement in statements(source.read_text(encoding="utf-8")):
        await database.aexecute(statement)


@pytest.fixture
async def file_db(tmp_path: Path) -> AsyncIterator[Database]:
    database = await Database.connect(f"sqlite://{tmp_path / 'outbox.db'}")
    await migrated(database)
    try:
        with use_database(database):
            yield database
    finally:
        database.close()


@pytest.fixture(params=["sqlite", "postgres"])
async def outbox_db(
    request: pytest.FixtureRequest, file_db: Database
) -> AsyncIterator[Database]:
    """The queue on a SQLite file and, with HINOKI_TEST_DATABASE_URL set to a
    disposable server, on PostgreSQL (``FOR UPDATE SKIP LOCKED``)."""
    if request.param == "sqlite":
        yield file_db
        return
    url = os.environ.get("HINOKI_TEST_DATABASE_URL")
    if not url:
        pytest.skip("HINOKI_TEST_DATABASE_URL is not set")
    database = await Database.connect(url)
    await migrated(database)
    try:
        with use_database(database):
            yield database
    finally:
        await database.aexecute("DROP TABLE IF EXISTS hinoki_email_outbox")
        database.close()


def smtp_settings(server: FakeSMTP, **options: object) -> EmailSettings:
    defaults: dict[str, object] = {
        "backend": "smtp",
        "host": "127.0.0.1",
        "port": server.port,
        "security": "none",
        "default_sender": "noreply@example.com",
        "retries": 0,
        "command_timeout": 2.0,
        "connect_timeout": 2.0,
        "timeout": 8.0,
    }
    return EmailSettings(**{**defaults, **options})  # type: ignore[arg-type]


def hello(subject: str = "Hello") -> mail.Message:
    return mail.Message(
        to=("ada@example.com",),
        subject=subject,
        text="Body",
        sender="noreply@example.com",
    )


def fast_queue(**options: object) -> EmailQueue:
    defaults: dict[str, object] = {"backoff_base": 0.01, "backoff_max": 0.02}
    return EmailQueue(**{**defaults, **options})  # type: ignore[arg-type]


async def deliver_all(worker: EmailQueueWorker, limit: int = 20) -> int:
    done = 0
    for _ in range(limit):
        if not await worker.run_once():
            await asyncio.sleep(0.03)
            if not await worker.run_once():
                break
        done += 1
    return done


async def row_of(queue: EmailQueue, mail_id: str) -> QueuedMail:
    found = await queue.aget(mail_id)
    assert found is not None
    return found


def test_message_round_trips_through_the_stored_json() -> None:
    message = mail.Message(
        to=("ada@example.com", mail.Address("bob@example.com", "Bob")),
        subject="Hi",
        text="t",
        html="<p>t</p>",
        sender=mail.Address("noreply@example.com", "Notes"),
        bcc=("hidden@example.com",),
        reply_to=("help@example.com",),
        attachments=(mail.Attachment("a.bin", b"\x00\xff", "application/pdf"),),
        inline_images=(mail.InlineImage("logo", b"\x89PNG", "image/png", "l.png"),),
        headers=(("X-Campaign", "welcome"),),
    )
    assert message_from_json(message_to_json(message)) == message
    with pytest.raises(ValueError, match="stored email"):
        message_from_json('{"to": []}')


def test_the_shipped_migration_state_matches_the_model() -> None:
    state = state_of([EmailOutboxRow], "postgres")
    assert latest_state(MIGRATION.parent)["tables"] == state["tables"]


@pytest.mark.parametrize(
    ("dialect", "column"),
    [
        ("postgres", '"message_json" text NOT NULL'),
        ("sqlite", '"message_json" text NOT NULL'),
        ("mysql", "`message_json` longtext NOT NULL"),
        ("mariadb", "`message_json` longtext NOT NULL"),
    ],
)
def test_the_message_column_holds_long_text_on_every_dialect(
    tmp_path: Path, dialect: str, column: str
) -> None:
    created = plan([EmailOutboxRow], tmp_path, dialect=dialect, write=False)
    assert column in "\n".join(operation.sql for operation in created.operations)


async def test_a_message_over_64_kib_is_stored_and_read_back(
    file_db: Database,
) -> None:
    body = "x" * (200 * 1024)
    message = mail.Message(
        to=("ada@example.com",), subject="Long", text=body, sender="a@example.com"
    )
    queued = await EmailQueue().aenqueue(message)
    (row,) = await file_db.afetch(
        "SELECT message_json FROM hinoki_email_outbox WHERE id = ?", queued.id
    )
    assert len(row["message_json"]) > 64 * 1024
    assert message_from_json(row["message_json"]) == message


def test_the_mysql_migration_differs_from_the_portable_one_only_in_the_column() -> None:
    def body(path: Path) -> list[str]:
        return [
            line.replace("LONGTEXT", "TEXT")
            for line in path.read_text(encoding="utf-8").splitlines()
            if not line.startswith("--")
        ]

    variant = dialect_file(MIGRATION, "mysql")
    assert variant.name == "0001-initial.mysql.sql"
    assert dialect_file(MIGRATION, "mariadb") == variant
    assert "LONGTEXT" in variant.read_text(encoding="utf-8")
    assert dialect_file(MIGRATION, "postgres") == dialect_file(MIGRATION, "sqlite")
    assert body(variant) == body(MIGRATION)


@pytest.mark.skipif(MYSQL_URL is None, reason="HINOKI_TEST_MYSQL_URL is not set")
async def test_the_shipped_migration_applies_on_mysql_with_a_long_message() -> None:
    assert MYSQL_URL is not None
    database = await Database.connect(MYSQL_URL)
    try:
        await database.aexecute("DROP TABLE IF EXISTS hinoki_email_outbox")
        await migrator.ensure_ledger(database)
        await database.aexecute(
            "DELETE FROM hinoki_migrations WHERE name IN (?, ?)",
            "mailqueue-test:0001-initial",
            "mailqueue-test:0002-key-collation",
        )
        assert await migrator.apply(
            database, MIGRATION.parent, namespace="mailqueue-test"
        ) == ["0001-initial", "0002-key-collation"]
        assert await migrator.status(
            database, MIGRATION.parent, namespace="mailqueue-test"
        ) == [("0001-initial", "applied"), ("0002-key-collation", "applied")]
        (column,) = await database.afetch(
            "SELECT data_type AS kind FROM information_schema.columns WHERE "
            "table_schema = DATABASE() AND table_name = 'hinoki_email_outbox' "
            "AND column_name = 'message_json'"
        )
        kind = column["kind"]
        assert (kind.decode() if isinstance(kind, bytes) else kind).lower() == (
            "longtext"
        )
        with use_database(database):
            message = mail.Message(
                to=("ada@example.com",),
                subject="Long",
                text="x" * (200 * 1024),
                sender="a@example.com",
            )
            queued = await EmailQueue().aenqueue(message)
        (row,) = await database.afetch(
            "SELECT message_json FROM hinoki_email_outbox WHERE id = ?", queued.id
        )
        assert len(row["message_json"]) > 64 * 1024
        assert message_from_json(row["message_json"]) == message
    finally:
        await database.aexecute("DROP TABLE IF EXISTS hinoki_email_outbox")
        await database.aexecute(
            "DELETE FROM hinoki_migrations WHERE name IN (?, ?)",
            "mailqueue-test:0001-initial",
            "mailqueue-test:0002-key-collation",
        )
        database.close()


def test_queue_settings_are_validated() -> None:
    with pytest.raises(EmailQueueError, match="identifier"):
        EmailQueue(table="x; DROP TABLE y")
    with pytest.raises(EmailQueueError, match="possibly_sent"):
        EmailQueue(possibly_sent="never")  # type: ignore[arg-type]
    with pytest.raises(EmailQueueError, match="at least 1"):
        EmailQueue(max_pending=0)


async def test_a_sync_enqueue_joins_the_sync_atomic_block(
    outbox_db: Database,
) -> None:
    queue = EmailQueue()

    def rolled_back() -> None:
        with db.atomic():
            queue.enqueue(hello("lost"))
            raise ZeroDivisionError

    def work() -> None:
        with db.atomic():
            queue.enqueue(hello("kept"), idempotency_key="kept")
        with pytest.raises(ZeroDivisionError):
            rolled_back()

    token = context.event_loop.set(asyncio.get_running_loop())
    try:
        await asyncio.to_thread(work)
    finally:
        context.event_loop.reset(token)
    assert (await queue.astats())["pending"] == 1
    kept = await queue.aenqueue(hello("kept"), idempotency_key="kept")
    assert kept.attempt == 0
    assert (await queue.astats())["pending"] == 1


async def test_a_rollback_drops_the_message_and_a_commit_keeps_it(
    outbox_db: Database,
) -> None:
    queue = EmailQueue()

    async def abort() -> None:
        async with db.atomic():
            await queue.aenqueue(hello("lost"))
            raise RuntimeError("abort")

    with pytest.raises(RuntimeError, match="abort"):
        await abort()
    assert (await queue.astats())["pending"] == 0

    async with db.atomic():
        queued = await queue.aenqueue(hello("kept"))
        assert await queue.aget(queued.id) is not None
    assert (await row_of(queue, queued.id)).status == "pending"


async def test_an_invalid_message_is_refused_when_enqueued(outbox_db: Database) -> None:
    queue = EmailQueue()
    bad = mail.Message(to=("ada@example.com",), subject="x", text="no sender")
    with pytest.raises(mail.EmailError):
        await queue.aenqueue(bad)
    assert (await queue.astats())["pending"] == 0


async def test_an_idempotency_key_enqueues_once_even_when_racing(
    outbox_db: Database,
) -> None:
    queue = EmailQueue()
    entries = await asyncio.gather(
        *(queue.aenqueue(hello(), idempotency_key="invite:42") for _ in range(8))
    )
    assert len({entry.id for entry in entries}) == 1
    assert (await queue.astats())["pending"] == 1
    again = await queue.aenqueue(hello("other"), idempotency_key="invite:42")
    assert again.id == entries[0].id
    other = await queue.aenqueue(hello(), idempotency_key="invite:43")
    assert other.id != again.id


async def test_the_queue_size_is_bounded(outbox_db: Database) -> None:
    queue = EmailQueue(max_pending=2)
    await queue.aenqueue(hello())
    await queue.aenqueue(hello())
    with pytest.raises(EmailQueueFull):
        await queue.aenqueue(hello())


async def test_concurrent_claims_never_return_the_same_message(
    outbox_db: Database,
) -> None:
    queue = EmailQueue()
    total = 40
    for number in range(total):
        await queue.aenqueue(hello(f"n{number}"))

    async def claimer(name: str) -> list[str]:
        won: list[str] = []
        while (claim := await queue.aclaim(name)) is not None:
            won.append(claim.mail.id)
            assert claim.mail.status == "sending" and claim.mail.attempt == 1
        return won

    results = await asyncio.gather(*(claimer(f"w{n}") for n in range(8)))
    claimed = [mail_id for won in results for mail_id in won]
    assert len(claimed) == total and len(set(claimed)) == total
    stats = await queue.astats()
    assert stats["sending"] == total and stats["pending"] == 0


async def test_a_delayed_message_waits_for_its_time(outbox_db: Database) -> None:
    queue = EmailQueue()
    await queue.aenqueue(hello(), delay=0.15)
    assert await queue.aclaim("w") is None
    await asyncio.sleep(0.2)
    assert await queue.aclaim("w") is not None


async def test_delivery_records_the_message_id_and_the_attempt(
    outbox_db: Database,
) -> None:
    queue = fast_queue()
    async with FakeSMTP() as server:
        mailer = mail.Mailer(smtp_settings(server))
        try:
            queued = await queue.aenqueue(hello())
            assert await EmailQueueWorker(queue, mailer).run_once()
        finally:
            await mailer.aclose()
        [received] = server.messages
        assert received.recipients == ("ada@example.com",)
    done = await row_of(queue, queued.id)
    assert done.status == "sent" and done.attempt == 1
    assert done.message_id is not None and done.message_id.encode() in received.data
    assert done.sent_at is not None and not done.possibly_sent
    assert (await queue.astats())["sent"] == 1


async def test_a_temporary_failure_is_retried_with_backoff_until_it_works(
    outbox_db: Database,
) -> None:
    queue = fast_queue()
    async with FakeSMTP() as server:
        server.script["END"].extend(["451 4.3.0 later", "451 4.3.0 later"])
        mailer = mail.Mailer(smtp_settings(server))
        worker = EmailQueueWorker(queue, mailer)
        try:
            queued = await queue.aenqueue(hello())
            assert await worker.run_once()
            first = await row_of(queue, queued.id)
            assert first.status == "pending" and first.attempt == 1
            assert first.last_error is not None and "451" in first.last_error
            assert first.available_at > first.updated_at - 1
            assert not first.possibly_sent
            await deliver_all(worker)
        finally:
            await mailer.aclose()
        assert server.saw("DATA") == 3
    done = await row_of(queue, queued.id)
    assert done.status == "sent" and done.attempt == 3
    assert worker.stats()["retried"] == 2 and worker.stats()["sent"] == 1


async def test_a_permanent_rejection_goes_dead_at_once(outbox_db: Database) -> None:
    queue = fast_queue()
    async with FakeSMTP() as server:
        server.script["RCPT"].append("550 5.1.1 no such user")
        mailer = mail.Mailer(smtp_settings(server))
        try:
            queued = await queue.aenqueue(hello())
            worker = EmailQueueWorker(queue, mailer)
            assert await worker.run_once()
        finally:
            await mailer.aclose()
        assert server.messages == []
    dead = await row_of(queue, queued.id)
    assert dead.status == "dead" and dead.attempt == 1
    assert dead.last_error == "the SMTP server rejected the message (code 550)"
    assert "ada@example.com" not in dead.last_error
    assert worker.stats()["dead"] == 1


async def test_an_outage_exhausts_attempts_then_requeue_delivers_after_recovery(
    outbox_db: Database,
) -> None:
    queue = fast_queue(max_attempts=3)
    async with FakeSMTP() as server:
        server.script["GREETING"].extend([CLOSE] * 3)
        mailer = mail.Mailer(smtp_settings(server))
        worker = EmailQueueWorker(queue, mailer)
        try:
            queued = await queue.aenqueue(hello())
            assert await deliver_all(worker) == 3
            dead = await row_of(queue, queued.id)
            assert dead.status == "dead" and dead.attempt == 3
            assert [item.id for item in await queue.adead()] == [queued.id]
            assert await worker.run_once() is False
            assert await queue.arequeue(queued.id) is True
            assert await queue.arequeue(queued.id) is False
            assert await deliver_all(worker) == 1
        finally:
            await mailer.aclose()
        assert len(server.messages) == 1
    assert (await row_of(queue, queued.id)).status == "sent"


async def test_an_unknown_outcome_is_retried_and_can_duplicate_the_message(
    outbox_db: Database,
) -> None:
    queue = fast_queue()
    async with FakeSMTP() as server:
        server.script["END"].append(CLOSE)
        mailer = mail.Mailer(smtp_settings(server))
        worker = EmailQueueWorker(queue, mailer)
        try:
            queued = await queue.aenqueue(hello("once?"))
            assert await worker.run_once()
            first = await row_of(queue, queued.id)
            assert first.status == "pending" and first.possibly_sent
            await deliver_all(worker)
        finally:
            await mailer.aclose()
        assert [m.data.count(b"Subject: once?") for m in server.messages] == [1, 1]
    done = await row_of(queue, queued.id)
    assert done.status == "sent" and done.attempt == 2 and done.possibly_sent


async def test_hold_puts_an_unknown_outcome_in_the_dead_state(
    outbox_db: Database,
) -> None:
    queue = fast_queue(possibly_sent="hold")
    async with FakeSMTP() as server:
        server.script["END"].append(CLOSE)
        mailer = mail.Mailer(smtp_settings(server))
        try:
            queued = await queue.aenqueue(hello())
            assert await EmailQueueWorker(queue, mailer).run_once()
        finally:
            await mailer.aclose()
        assert len(server.messages) == 1
    held = await row_of(queue, queued.id)
    assert held.status == "dead" and held.possibly_sent and held.attempt == 1


async def test_an_expired_lease_is_reclaimed_and_the_old_owner_loses_its_ack(
    outbox_db: Database,
) -> None:
    queue = fast_queue(lease_seconds=0.05, max_attempts=2)
    queued = await queue.aenqueue(hello())
    first = await queue.aclaim("w1")
    assert first is not None and await queue.aclaim("w2") is None
    assert await queue.areclaim_stale() == 0
    await asyncio.sleep(0.08)
    assert await queue.areclaim_stale() == 1
    back = await row_of(queue, queued.id)
    assert back.status == "pending" and back.possibly_sent
    assert await queue.aack(queued.id, "w1", "<m@x>") is False
    second = await queue.aclaim("w2")
    assert second is not None and second.mail.attempt == 2
    await asyncio.sleep(0.08)
    assert await queue.areclaim_stale() == 1
    assert (await row_of(queue, queued.id)).status == "dead"


async def test_hold_reclaims_an_expired_lease_as_dead(outbox_db: Database) -> None:
    queue = fast_queue(lease_seconds=0.05, possibly_sent="hold")
    queued = await queue.aenqueue(hello())
    assert await queue.aclaim("w1") is not None
    await asyncio.sleep(0.08)
    assert await queue.areclaim_stale() == 1
    assert (await row_of(queue, queued.id)).status == "dead"


async def test_purge_frees_old_sent_messages_and_their_keys(
    outbox_db: Database,
) -> None:
    queue = fast_queue()
    async with FakeSMTP() as server:
        mailer = mail.Mailer(smtp_settings(server))
        try:
            first = await queue.aenqueue(hello(), idempotency_key="k")
            await EmailQueueWorker(queue, mailer).run_once()
        finally:
            await mailer.aclose()
    assert await queue.apurge(timedelta(hours=1)) == 0
    await asyncio.sleep(0.02)
    assert await queue.apurge(timedelta(0)) == 1
    again = await queue.aenqueue(hello(), idempotency_key="k")
    assert again.id != first.id
    with pytest.raises(EmailQueueError):
        await queue.apurge(timedelta(0), statuses=("pending",))


class SlowMailer(mail.Mailer):
    def __init__(self, settings: EmailSettings, delay: float) -> None:
        super().__init__(settings)
        self.delay = delay
        self.started = asyncio.Event()

    async def asend(self, message: mail.Message) -> mail.SentMail:
        self.started.set()
        await asyncio.sleep(self.delay)
        return await super().asend(message)


async def stopping_after_start(
    worker: EmailQueueWorker, mailer: SlowMailer
) -> asyncio.Task[None]:
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run(stop))
    await asyncio.wait_for(mailer.started.wait(), 5)
    stop.set()
    return task


async def test_shutdown_lets_the_sends_in_flight_finish(outbox_db: Database) -> None:
    queue = fast_queue()
    mailer = SlowMailer(
        EmailSettings(backend="memory", default_sender="noreply@example.com"),  # type: ignore[arg-type]
        delay=0.3,
    )
    try:
        queued = await queue.aenqueue(hello())
        worker = EmailQueueWorker(queue, mailer, shutdown_timeout=5)
        task = await stopping_after_start(worker, mailer)
        await asyncio.wait_for(task, 5)
        assert worker.stats()["in_flight"] == 0
        assert len(mailer.outbox) == 1
    finally:
        await mailer.aclose()
    assert (await row_of(queue, queued.id)).status == "sent"


async def test_a_send_cancelled_at_shutdown_goes_back_marked_possibly_sent(
    outbox_db: Database,
) -> None:
    queue = fast_queue()
    mailer = SlowMailer(
        EmailSettings(backend="memory", default_sender="noreply@example.com"),  # type: ignore[arg-type]
        delay=30,
    )
    try:
        queued = await queue.aenqueue(hello())
        worker = EmailQueueWorker(queue, mailer, shutdown_timeout=0.05)
        task = await stopping_after_start(worker, mailer)
        await asyncio.wait_for(task, 5)
    finally:
        await mailer.aclose()
    back = await row_of(queue, queued.id)
    assert back.status == "pending" and back.possibly_sent and back.attempt == 1


async def test_stop_is_honoured_while_every_delivery_slot_is_busy(
    outbox_db: Database,
) -> None:
    queue = fast_queue(backoff_base=60, backoff_max=60)
    mailer = SlowMailer(
        EmailSettings(backend="memory", default_sender="noreply@example.com"),  # type: ignore[arg-type]
        delay=30,
    )
    try:
        queued = await queue.aenqueue(hello())
        worker = EmailQueueWorker(queue, mailer, concurrency=1, shutdown_timeout=0.05)
        task = await stopping_after_start(worker, mailer)
        await asyncio.wait_for(task, 5)
        assert worker.stats()["in_flight"] == 0
    finally:
        await mailer.aclose()
    back = await row_of(queue, queued.id)
    assert back.status == "pending" and back.possibly_sent
    claim = await queue.aclaim("next")
    assert claim is not None and claim.mail.id == queued.id


async def test_a_failure_of_the_loop_still_drains_the_sends_in_flight(
    outbox_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = fast_queue()
    mailer = SlowMailer(
        EmailSettings(backend="memory", default_sender="noreply@example.com"),  # type: ignore[arg-type]
        delay=30,
    )
    claim = queue.aclaim
    calls = 0

    async def flaky(worker_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls > 1:
            await asyncio.wait_for(mailer.started.wait(), 5)
            raise RuntimeError("claim failed")
        return await claim(worker_id)

    monkeypatch.setattr(queue, "aclaim", flaky)
    try:
        queued = await queue.aenqueue(hello())
        worker = EmailQueueWorker(queue, mailer, concurrency=2, shutdown_timeout=0.05)
        with pytest.raises(RuntimeError, match="claim failed"):
            await asyncio.wait_for(worker.run(asyncio.Event()), 5)
        assert worker.stats()["in_flight"] == 0
    finally:
        await mailer.aclose()
    back = await row_of(queue, queued.id)
    assert back.status == "pending" and back.possibly_sent


async def test_reclaim_sorts_expired_leases_by_attempts_and_hold(
    outbox_db: Database,
) -> None:
    queue = fast_queue(lease_seconds=0.05, max_attempts=1)
    exhausted = await queue.aenqueue(hello("exhausted"))
    assert await queue.aclaim("w1") is not None
    await asyncio.sleep(0.08)
    assert await queue.areclaim_stale() == 1
    assert (await row_of(queue, exhausted.id)).status == "dead"
    roomy = fast_queue(lease_seconds=0.05, max_attempts=3)
    retry = await roomy.aenqueue(hello("retry"))
    assert await roomy.aclaim("w1") is not None
    await asyncio.sleep(0.08)
    assert await roomy.areclaim_stale() == 1
    assert (await row_of(roomy, retry.id)).status == "pending"


async def test_a_send_past_its_timeout_counts_as_an_unknown_outcome(
    outbox_db: Database,
) -> None:
    queue = fast_queue(lease_seconds=5)
    mailer = SlowMailer(
        EmailSettings(backend="memory", default_sender="noreply@example.com"),  # type: ignore[arg-type]
        delay=30,
    )
    try:
        queued = await queue.aenqueue(hello())
        worker = EmailQueueWorker(queue, mailer, send_timeout=0.05)
        assert await worker.run_once()
    finally:
        await mailer.aclose()
    back = await row_of(queue, queued.id)
    assert back.status == "pending" and back.possibly_sent
    assert back.last_error is not None and "timed out" in back.last_error


async def test_the_worker_bounds_are_validated(outbox_db: Database) -> None:
    queue = EmailQueue(lease_seconds=10)
    mailer = mail.Mailer(EmailSettings(backend="memory"))  # type: ignore[arg-type]
    try:
        with pytest.raises(EmailQueueError, match="lease_seconds"):
            EmailQueueWorker(queue, mailer, send_timeout=10)
        with pytest.raises(EmailQueueError, match="concurrency"):
            EmailQueueWorker(queue, mailer, concurrency=0)
    finally:
        await mailer.aclose()


async def test_several_workers_deliver_each_message_once(outbox_db: Database) -> None:
    queue = fast_queue()
    async with FakeSMTP() as server:
        mailer = mail.Mailer(smtp_settings(server))
        workers = [EmailQueueWorker(queue, mailer, concurrency=3) for _ in range(3)]
        try:
            for number in range(15):
                await queue.aenqueue(hello(f"m{number}"))
            stop = asyncio.Event()
            tasks = [asyncio.create_task(w.run(stop)) for w in workers]
            await wait_for(lambda: _sent(queue, 15))
            stop.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
        finally:
            await mailer.aclose()
        subjects = sorted(m.data.split(b"Subject: ")[1][:8] for m in server.messages)
        assert len(subjects) == 15 and len(set(subjects)) == 15
    assert sum(w.stats()["sent"] for w in workers) == 15


async def _sent(queue: EmailQueue, count: int) -> bool:
    return (await queue.astats())["sent"] == count


async def wait_for(
    check: Callable[[], Awaitable[bool]] | Callable[[], bool], timeout: float = 20.0
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        outcome = check()
        if (await outcome) if isinstance(outcome, Awaitable) else outcome:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not reached in time")


async def spawn_worker(
    database_file: Path, port: int, lease: float
) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.mailqueuechild",
        str(database_file),
        str(port),
        str(lease),
        cwd=REPO,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )


async def test_a_worker_killed_mid_send_leaves_a_duplicate_after_the_lease(
    file_db: Database, tmp_path: Path
) -> None:
    """The documented window: the server has the whole message, the worker dies
    before recording it, and the message is sent again once the lease expires."""
    queue = fast_queue(lease_seconds=2.0)
    async with FakeSMTP() as server:
        server.script["END"].append(STALL)
        queued = await queue.aenqueue(hello("mid-send"))
        child = await spawn_worker(tmp_path / "outbox.db", server.port, 2.0)
        try:
            await wait_for(lambda: len(server.messages) == 1)
            assert (await row_of(queue, queued.id)).status == "sending"
            child.send_signal(signal.SIGKILL)
            await child.wait()
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()
        assert (await row_of(queue, queued.id)).status == "sending"

        await asyncio.sleep(2.2)
        assert await queue.areclaim_stale() == 1
        reclaimed = await row_of(queue, queued.id)
        assert reclaimed.status == "pending" and reclaimed.possibly_sent

        mailer = mail.Mailer(smtp_settings(server))
        try:
            assert await EmailQueueWorker(queue, mailer, send_timeout=1.5).run_once()
        finally:
            await mailer.aclose()
        bodies = [m.data.split(b"\r\n\r\n", 1)[1] for m in server.messages]
        assert len(server.messages) == 2 and bodies[0] == bodies[1]
    done = await row_of(queue, queued.id)
    assert done.status == "sent" and done.attempt == 2 and done.possibly_sent


async def test_a_worker_stopped_gracefully_with_sigterm_loses_nothing(
    file_db: Database, tmp_path: Path
) -> None:
    queue = fast_queue(lease_seconds=5.0)
    async with FakeSMTP() as server:
        child = await spawn_worker(tmp_path / "outbox.db", server.port, 5.0)
        try:
            queued = await queue.aenqueue(hello("graceful"))
            await wait_for(lambda: _is_sent(queue, queued.id))
            child.send_signal(signal.SIGTERM)
            assert await asyncio.wait_for(child.wait(), 15) == 0
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()
        assert len(server.messages) == 1


async def _is_sent(queue: EmailQueue, mail_id: str) -> bool:
    return (await row_of(queue, mail_id)).status == "sent"


@pytest.mark.parametrize("steps", range(5))
async def test_cancelling_the_wait_for_a_slot_is_not_swallowed(steps: int) -> None:
    sem = asyncio.Semaphore(0)
    stop = asyncio.Event()
    task = asyncio.ensure_future(_acquire_unless_stopped(sem, stop))
    await asyncio.sleep(0)
    stop.set()
    for _ in range(steps):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_stop_while_waiting_for_a_slot_gives_up_quietly() -> None:
    sem = asyncio.Semaphore(0)
    stop = asyncio.Event()
    task = asyncio.ensure_future(_acquire_unless_stopped(sem, stop))
    await asyncio.sleep(0)
    stop.set()
    assert await task is False


@pytest.mark.parametrize("operation", ["aclaim", "areclaim_stale"])
async def test_poll_recovers_from_database_failure(
    file_db: Database, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    queue = EmailQueue(database=file_db)
    queued = await queue.aenqueue(hello())
    original = getattr(queue, operation)

    async def fail_once(*args: object) -> None:
        monkeypatch.setattr(queue, operation, original)
        raise db.DatabaseError("temporarily unavailable")

    monkeypatch.setattr(queue, operation, fail_once)
    mailer = mail.Mailer(EmailSettings(backend="memory"))  # type: ignore[arg-type]
    stop = asyncio.Event()
    worker = EmailQueueWorker(queue, mailer, concurrency=1, poll_interval=0.01)
    task = asyncio.create_task(worker.run(stop))
    try:
        async with asyncio.timeout(3):
            while not task.done() and not mailer.outbox:
                await asyncio.sleep(0.01)
    finally:
        stop.set()
        try:
            await asyncio.wait_for(task, 3)
        finally:
            await mailer.aclose()
    assert (await row_of(queue, queued.id)).status == "sent"


@pytest.mark.parametrize(
    "message",
    [
        hello("hello\r\nBcc: extra@example.com"),
        mail.Message(to=("invalid",), sender="a@example.com", subject="x", text="test"),
        mail.Message(to=("b@example.com",), sender="a@example.com", subject="x"),
        mail.Message(
            to=("b@example.com", "c@example.com"),
            sender="a@example.com",
            subject="x",
            text="body",
        ),
        mail.Message(
            to=("b@example.com",), sender="a@example.com", subject="x", text="x" * 950
        ),
    ],
)
async def test_queue_refuses_the_same_invalid_mail_as_send(
    file_db: Database, message: mail.Message
) -> None:
    settings = EmailSettings(backend="memory", max_recipients=1, max_message_bytes=1024)  # type: ignore[arg-type]
    queue = EmailQueue(database=file_db, settings=settings)
    mailer = mail.Mailer(settings)
    try:
        with pytest.raises(mail.EmailError) as direct:
            await mailer.asend(message)
        with pytest.raises(mail.EmailError) as queued:
            await queue.aenqueue(message)
        assert direct.value.kind == queued.value.kind
        assert (await queue.astats())["pending"] == 0
    finally:
        await mailer.aclose()
