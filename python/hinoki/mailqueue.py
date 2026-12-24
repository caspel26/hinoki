"""Durable email outbox: a message is written to a database table in the
application's transaction and delivered later, with retries, by a separate
worker (``hinoki mail worker``).

    outbox = EmailQueue(settings.email)

    async with db.atomic():
        await Invite.acreate(...)
        await outbox.aenqueue(mail.Message(...), idempotency_key="invite:42")

The message is committed or rolled back with the writes around it. Delivery is
at-least-once: a message is never lost once the transaction committed, and may
be delivered twice when a worker dies between the SMTP server accepting it and
the worker recording that. Nothing here opens a connection or touches a
database at import; the table is created by an explicit migration
(``hinoki.mailqueue_store``).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any, Final, Literal, TypedDict
from uuid import uuid4

from hinoki import core, jsontext
from hinoki.blocking import run_sync
from hinoki.db import (
    Database,
    DatabaseError,
    UniqueViolation,
    lending_transaction,
    may_nest,
)
from hinoki.jobs import RECLAIM_INTERVAL, _holders, _signal_stop_event
from hinoki.mail import (
    Address,
    Attachment,
    EmailError,
    EmailErrorKind,
    InlineImage,
    Mailer,
    Message,
    Recipient,
    native_message,
)
from hinoki.modules import Module, ModuleContext
from hinoki.orm.context import current_database
from hinoki.settings import EmailSettings

__all__ = [
    "EmailQueue",
    "EmailQueueError",
    "EmailQueueFull",
    "EmailQueueModule",
    "EmailQueueWorker",
    "QueueStats",
    "QueuedMail",
    "WorkerStats",
    "message_from_json",
    "message_to_json",
]

log = logging.getLogger("hinoki.mailqueue")

type PossiblySent = Literal["retry", "hold"]

PENDING: Final = "pending"
SENDING: Final = "sending"
SENT: Final = "sent"
DEAD: Final = "dead"
STATUSES: Final = (PENDING, SENDING, SENT, DEAD)
MAX_KEY_CHARS: Final = 128
MAX_ERROR_CHARS: Final = 255
MAX_CLAIM_TRIES: Final = 3
ACK_TRIES: Final = 3
ACK_PAUSE: Final = 0.2
TABLE_NAME: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
PERMANENT: Final = frozenset(
    {
        EmailErrorKind.INVALID_ADDRESS,
        EmailErrorKind.INVALID_HEADER,
        EmailErrorKind.INVALID_MESSAGE,
        EmailErrorKind.LIMIT_EXCEEDED,
        EmailErrorKind.REJECTED,
        EmailErrorKind.TEMPLATE,
    }
)
"""Errors a retry cannot fix: the message goes dead at once."""
META_COLUMNS: Final = (
    "id, status, attempt, max_attempts, available_at, idempotency_key, "
    "message_id, last_error, possibly_sent, created_at, updated_at, sent_at"
)
LEASE_LOST_ERROR: Final = "lease expired: delivery outcome unknown"
SHUTDOWN_ERROR: Final = "worker stopped during the send: delivery outcome unknown"
TIMEOUT_ERROR: Final = "send timed out: delivery outcome unknown"


class EmailQueueError(Exception):
    """The queue refused an operation (a bad setting or a bad argument)."""


class EmailQueueFull(EmailQueueError):
    """``max_pending`` messages are already waiting or being sent."""


@dataclass(frozen=True, slots=True)
class QueuedMail:
    """The state of one queued message, without its content. Times are Unix
    milliseconds. ``last_error`` is a fixed sentence (never an address or a
    server reply). ``possibly_sent`` is set when an attempt ended with the
    outcome unknown, so the message may already have been delivered."""

    id: str
    status: str
    attempt: int
    max_attempts: int
    available_at: int
    idempotency_key: str | None
    message_id: str | None
    last_error: str | None
    possibly_sent: bool
    created_at: int
    updated_at: int
    sent_at: int | None


class QueueStats(TypedDict):
    pending: int
    sending: int
    sent: int
    dead: int
    oldest_pending_age_ms: int | None


class WorkerStats(TypedDict):
    sent: int
    retried: int
    dead: int
    lost_lease: int
    reclaimed: int
    in_flight: int


@dataclass(frozen=True, slots=True)
class _Claim:
    mail: QueuedMail
    message_json: str


def message_to_json(message: Message) -> str:
    """``message`` as the JSON text the queue stores (bytes as base64)."""
    document: dict[str, Any] = {
        "to": [_recipient_out(item) for item in message.to],
        "subject": message.subject,
        "text": message.text,
        "html": message.html,
        "sender": None if message.sender is None else _recipient_out(message.sender),
        "cc": [_recipient_out(item) for item in message.cc],
        "bcc": [_recipient_out(item) for item in message.bcc],
        "reply_to": [_recipient_out(item) for item in message.reply_to],
        "attachments": [
            [a.filename, _b64(a.content), a.content_type] for a in message.attachments
        ],
        "inline_images": [
            [i.content_id, _b64(i.content), i.content_type, i.filename]
            for i in message.inline_images
        ],
        "headers": [list(pair) for pair in message.headers],
    }
    return jsontext.dumps(document)


def message_from_json(text: str) -> Message:
    """The ``Message`` stored by ``message_to_json``; ``ValueError`` when the
    text is not one."""
    try:
        data = jsontext.loads(text)
        return Message(
            to=tuple(_recipient_in(item) for item in data["to"]),
            subject=data["subject"],
            text=data["text"],
            html=data["html"],
            sender=None if data["sender"] is None else _recipient_in(data["sender"]),
            cc=tuple(_recipient_in(item) for item in data["cc"]),
            bcc=tuple(_recipient_in(item) for item in data["bcc"]),
            reply_to=tuple(_recipient_in(item) for item in data["reply_to"]),
            attachments=tuple(
                Attachment(name, base64.b64decode(body), kind)
                for name, body, kind in data["attachments"]
            ),
            inline_images=tuple(
                InlineImage(cid, base64.b64decode(body), kind, name)
                for cid, body, kind, name in data["inline_images"]
            ),
            headers=tuple((name, value) for name, value in data["headers"]),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("not a stored email message") from error


def _b64(content: bytes) -> str:
    return base64.b64encode(content).decode("ascii")


def _recipient_out(value: Recipient) -> str | list[str | None]:
    if isinstance(value, Address):
        return [value.email, value.name]
    return value


def _recipient_in(value: object) -> Recipient:
    if isinstance(value, str):
        return value
    if isinstance(value, list) and len(value) == 2:  # noqa: PLR2004
        return Address(value[0], value[1])
    raise ValueError("not a stored recipient")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _row_mail(row: dict[str, Any]) -> QueuedMail:
    return QueuedMail(
        id=str(row["id"]),
        status=str(row["status"]),
        attempt=int(row["attempt"]),
        max_attempts=int(row["max_attempts"]),
        available_at=int(row["available_at"]),
        idempotency_key=row["idempotency_key"],
        message_id=row["message_id"],
        last_error=row["last_error"],
        possibly_sent=bool(row["possibly_sent"]),
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
        sent_at=None if row["sent_at"] is None else int(row["sent_at"]),
    )


def _error_text(error: EmailError) -> str:
    return str(error)[:MAX_ERROR_CHARS]


class EmailQueue:
    """The outbox: enqueue, observe and administer queued messages.

    Construction opens nothing. ``settings`` (the application's
    ``EmailSettings``) supplies the sender and delivery limits so a
    message that could never be sent is refused when it is enqueued, in the
    caller's request, rather than going dead later.

    ``max_pending`` bounds the messages waiting or being sent (a soft bound:
    concurrent enqueuers may overshoot it by their number). ``max_attempts`` is
    the number of delivery attempts, each of which may itself retry inside the
    mailer. A failed attempt waits ``backoff_base * 2**(attempt - 1)`` seconds,
    at most ``backoff_max``, scaled by a random factor between one half and one.
    ``lease_seconds`` is how long a claimed message belongs to its worker before
    another may take it back. ``possibly_sent`` decides what happens to a message
    whose delivery outcome is unknown (the connection broke after the message
    data was written, a send timed out, or a worker died): ``"retry"`` (the
    default, at-least-once) sends it again, which can deliver it twice;
    ``"hold"`` puts it in the dead state for an operator to decide.
    """

    def __init__(  # noqa: PLR0913
        self,
        settings: EmailSettings | None = None,
        *,
        table: str = "hinoki_email_outbox",
        database: Database | None = None,
        max_pending: int = 10_000,
        max_attempts: int = 5,
        backoff_base: float = 5.0,
        backoff_max: float = 3600.0,
        lease_seconds: float = 300.0,
        possibly_sent: PossiblySent = "retry",
    ) -> None:
        if TABLE_NAME.fullmatch(table) is None:
            raise EmailQueueError("table must be a plain SQL identifier")
        if max_pending < 1 or max_attempts < 1:
            raise EmailQueueError("max_pending and max_attempts must be at least 1")
        if not 0 < backoff_base <= backoff_max or lease_seconds <= 0:
            raise EmailQueueError(
                "backoff_base, backoff_max and lease_seconds must be positive, "
                "with backoff_base at most backoff_max"
            )
        if possibly_sent not in ("retry", "hold"):
            raise EmailQueueError("possibly_sent must be 'retry' or 'hold'")
        self.table = table
        self.max_pending = max_pending
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.lease_seconds = lease_seconds
        self.possibly_sent = possibly_sent
        self._database = database
        # Use the mailer's bounded MIME renderer without constructing an SMTP pool.
        options = settings.native_options() if settings is not None else {}
        options["backend"] = "memory"
        self._validator = core.Mailer(options)
        self._default_sender = None if settings is None else settings.default_sender
        self._max_message_bytes = (
            10 * 1024 * 1024 if settings is None else settings.max_message_bytes
        )

    def _db(self) -> Database:
        return self._database if self._database is not None else current_database()

    async def aenqueue(
        self,
        message: Message,
        *,
        idempotency_key: str | None = None,
        delay: timedelta | float = 0.0,
    ) -> QueuedMail:
        """Write ``message`` to the outbox, in the active transaction when there
        is one (a rollback drops it). With an ``idempotency_key`` already in the
        table, nothing is written and the existing entry is returned, whatever
        its state; keys are kept until ``apurge`` removes the entry. Raises
        ``EmailError`` for a message that could never be sent and
        ``EmailQueueFull`` at ``max_pending``."""
        if idempotency_key is not None and not (
            0 < len(idempotency_key) <= MAX_KEY_CHARS
        ):
            raise EmailQueueError(f"idempotency_key must be 1-{MAX_KEY_CHARS} chars")
        seconds = delay.total_seconds() if isinstance(delay, timedelta) else delay
        if seconds < 0:
            raise EmailQueueError("delay must not be negative")
        native = native_message(message, self._default_sender, self._max_message_bytes)
        await self._validator.validate(native)
        database = self._db()
        if idempotency_key is not None:
            existing = await self._by_key(database, idempotency_key)
            if existing is not None:
                return existing
        await self._check_room(database)
        now = _now_ms()
        queued = QueuedMail(
            id=str(uuid4()),
            status=PENDING,
            attempt=0,
            max_attempts=self.max_attempts,
            available_at=now + int(seconds * 1000),
            idempotency_key=idempotency_key,
            message_id=None,
            last_error=None,
            possibly_sent=False,
            created_at=now,
            updated_at=now,
            sent_at=None,
        )
        return await self._insert(database, queued, message_to_json(message))

    def enqueue(
        self,
        message: Message,
        *,
        idempotency_key: str | None = None,
        delay: timedelta | float = 0.0,
    ) -> QueuedMail:
        """Sync twin of ``aenqueue``."""
        # The thread blocks while the task runs, so that task may open the
        # insert's savepoint inside the thread's ``db.atomic()`` block.
        with lending_transaction():
            return run_sync(
                self.aenqueue(message, idempotency_key=idempotency_key, delay=delay)
            )

    async def _by_key(
        self, database: Database, key: str, *, current: bool = False
    ) -> QueuedMail | None:
        (p1,) = _holders(database.dialect, 1)
        # Only the read after a lost insert needs to see past a MySQL snapshot.
        lock = (
            " FOR UPDATE"
            if current and database.dialect in ("mysql", "mariadb")
            else ""
        )
        row = await database.afetch_one(
            f"SELECT {META_COLUMNS} FROM {self.table} "  # noqa: S608
            f"WHERE idempotency_key = {p1}{lock}",
            key,
        )
        return None if row is None else _row_mail(row)

    async def _check_room(self, database: Database) -> None:
        row = await database.afetch_one(
            f"SELECT COUNT(*) AS n FROM {self.table} "  # noqa: S608
            "WHERE status IN ('pending', 'sending')"
        )
        if row is not None and int(row["n"]) >= self.max_pending:
            raise EmailQueueFull(f"the email queue holds {self.max_pending} messages")

    async def _insert(
        self, database: Database, queued: QueuedMail, message_json: str
    ) -> QueuedMail:
        holders = ", ".join(_holders(database.dialect, 10))
        sql = (
            f"INSERT INTO {self.table} (id, status, message_json, idempotency_key, "  # noqa: S608
            "attempt, max_attempts, available_at, possibly_sent, created_at, "
            f"updated_at) VALUES ({holders})"
        )
        active = database.active()
        shared = active is not None and may_nest(active)
        try:
            # A savepoint inside the caller's transaction: a lost race on the
            # key must not abort that transaction. ``shared`` lets the task a
            # sync ``enqueue`` hands over open it for its blocked thread.
            async with database.atomic(shared=shared):
                await database.aexecute(
                    sql,
                    queued.id,
                    queued.status,
                    message_json,
                    queued.idempotency_key,
                    0,
                    queued.max_attempts,
                    queued.available_at,
                    0,
                    queued.created_at,
                    queued.updated_at,
                )
        except UniqueViolation:
            if queued.idempotency_key is not None:
                existing = await self._by_key(
                    database, queued.idempotency_key, current=True
                )
                if existing is not None:
                    return existing
            raise
        return queued

    async def aget(self, mail_id: str) -> QueuedMail | None:
        """The state of one queued message, or ``None``."""
        database = self._db()
        (p1,) = _holders(database.dialect, 1)
        row = await database.afetch_one(
            f"SELECT {META_COLUMNS} FROM {self.table} WHERE id = {p1}",  # noqa: S608
            mail_id,
        )
        return None if row is None else _row_mail(row)

    async def astats(self) -> QueueStats:
        """The number of messages in each state and the age of the oldest
        message still waiting to be sent."""
        database = self._db()
        rows = await database.afetch(
            f"SELECT status, COUNT(*) AS n, MIN(available_at) AS oldest "  # noqa: S608
            f"FROM {self.table} GROUP BY status"
        )
        counts = dict.fromkeys(STATUSES, 0)
        oldest: int | None = None
        for row in rows:
            counts[str(row["status"])] = int(row["n"])
            if row["status"] == PENDING and row["oldest"] is not None:
                oldest = max(0, _now_ms() - int(row["oldest"]))
        return {
            "pending": counts[PENDING],
            "sending": counts[SENDING],
            "sent": counts[SENT],
            "dead": counts[DEAD],
            "oldest_pending_age_ms": oldest,
        }

    async def adead(self, limit: int = 100) -> list[QueuedMail]:
        """Up to ``limit`` dead messages, oldest first."""
        database = self._db()
        (p1,) = _holders(database.dialect, 1)
        rows = await database.afetch(
            f"SELECT {META_COLUMNS} FROM {self.table} WHERE status = 'dead' "  # noqa: S608
            f"ORDER BY updated_at ASC, id ASC LIMIT {p1}",
            max(1, limit),
        )
        return [_row_mail(row) for row in rows]

    async def arequeue(self, mail_id: str) -> bool:
        """Put a dead message back in line with a fresh attempt count. Returns
        whether a dead message with this id existed. Requeueing a message
        flagged ``possibly_sent`` may deliver it twice."""
        database = self._db()
        p1, p2, p3 = _holders(database.dialect, 3)
        now = _now_ms()
        changed = await database.aexecute(
            f"UPDATE {self.table} SET status = 'pending', attempt = 0, "  # noqa: S608
            f"available_at = {p1}, updated_at = {p2} "
            f"WHERE id = {p3} AND status = 'dead'",
            now,
            now,
            mail_id,
        )
        return changed > 0

    async def apurge(
        self, older_than: timedelta, *, statuses: tuple[str, ...] = (SENT,)
    ) -> int:
        """Delete messages in ``statuses`` (``sent`` and ``dead`` only) not
        changed for ``older_than``, and free their idempotency keys. Returns the
        number deleted."""
        if not statuses or any(item not in (SENT, DEAD) for item in statuses):
            raise EmailQueueError("only sent and dead messages can be purged")
        database = self._db()
        holders = _holders(database.dialect, len(statuses) + 1)
        cutoff = _now_ms() - int(older_than.total_seconds() * 1000)
        return await database.aexecute(
            f"DELETE FROM {self.table} WHERE updated_at <= {holders[0]} "  # noqa: S608
            f"AND status IN ({', '.join(holders[1:])})",
            cutoff,
            *statuses,
        )

    async def aclaim(self, worker_id: str) -> _Claim | None:
        """Lease the next ready message to ``worker_id``. Two callers never get
        the same message: on PostgreSQL, MySQL and MariaDB the candidate row is
        locked with ``FOR UPDATE SKIP LOCKED``, and on every dialect the update
        only succeeds while the row is still ``pending``."""
        database = self._db()
        for _ in range(MAX_CLAIM_TRIES):
            async with database.atomic():
                claim = await self._claim_one(database, worker_id)
            if claim is not None:
                return claim
            if not await self._has_ready(database):
                return None
        return None

    async def _has_ready(self, database: Database) -> bool:
        (p1,) = _holders(database.dialect, 1)
        row = await database.afetch_one(
            f"SELECT 1 AS one FROM {self.table} "  # noqa: S608
            f"WHERE status = 'pending' AND available_at <= {p1} LIMIT 1",
            _now_ms(),
        )
        return row is not None

    async def _claim_one(self, database: Database, worker_id: str) -> _Claim | None:
        now = _now_ms()
        tail = "" if database.dialect == "sqlite" else " FOR UPDATE SKIP LOCKED"
        (p1,) = _holders(database.dialect, 1)
        row = await database.afetch_one(
            f"SELECT * FROM {self.table} "  # noqa: S608
            f"WHERE status = 'pending' AND available_at <= {p1} "
            f"ORDER BY available_at ASC, id ASC LIMIT 1{tail}",
            now,
        )
        if row is None:
            return None
        p1, p2, p3, p4 = _holders(database.dialect, 4)
        until = now + int(self.lease_seconds * 1000)
        changed = await database.aexecute(
            f"UPDATE {self.table} SET status = 'sending', "  # noqa: S608
            "attempt = attempt + 1, "
            f"locked_until = {p1}, worker_id = {p2}, updated_at = {p3} "
            f"WHERE id = {p4} AND status = 'pending'",
            until,
            worker_id,
            now,
            str(row["id"]),
        )
        if changed == 0:
            return None
        mail = replace(_row_mail(row), status=SENDING, attempt=int(row["attempt"]) + 1)
        return _Claim(replace(mail, updated_at=now), str(row["message_json"]))

    async def aack(self, mail_id: str, worker_id: str, message_id: str) -> bool:
        """Record a delivery. ``False`` when the lease was lost meanwhile."""
        database = self._db()
        p1, p2, p3, p4, p5 = _holders(database.dialect, 5)
        now = _now_ms()
        changed = await database.aexecute(
            f"UPDATE {self.table} SET status = 'sent', message_id = {p1}, "  # noqa: S608
            f"sent_at = {p2}, updated_at = {p3}, locked_until = NULL, "
            f"worker_id = NULL WHERE id = {p4} AND worker_id = {p5} "
            "AND status = 'sending'",
            message_id,
            now,
            now,
            mail_id,
            worker_id,
        )
        return changed > 0

    async def afail(
        self,
        mail_id: str,
        worker_id: str,
        error: str,
        *,
        retry_at: int | None,
        possibly_sent: bool,
    ) -> bool:
        """Record a failed attempt: back to ``pending`` at ``retry_at``, or
        ``dead`` when it is ``None``. ``possibly_sent`` is sticky. ``False`` when
        the lease was lost meanwhile."""
        database = self._db()
        p1, p2, p3, p4, p5, p6 = _holders(database.dialect, 6)
        now = _now_ms()
        sticky = "possibly_sent = 1, " if possibly_sent else ""
        changed = await database.aexecute(
            f"UPDATE {self.table} SET status = {p1}, available_at = {p2}, "  # noqa: S608
            f"last_error = {p3}, updated_at = {p4}, {sticky}locked_until = NULL, "
            f"worker_id = NULL WHERE id = {p5} AND worker_id = {p6} "
            "AND status = 'sending'",
            DEAD if retry_at is None else PENDING,
            now if retry_at is None else retry_at,
            error[:MAX_ERROR_CHARS],
            now,
            mail_id,
            worker_id,
        )
        return changed > 0

    async def areclaim_stale(self) -> int:
        """Take back messages whose lease ran out: their worker died or hung
        and the delivery outcome is unknown. They are marked ``possibly_sent``
        and go back to ``pending`` (``possibly_sent="retry"``), or ``dead`` when
        out of attempts or ``possibly_sent="hold"``. Returns how many."""
        database = self._db()
        now = _now_ms()
        p1, p2, p3, p4 = _holders(database.dialect, 4)
        hold = "1 = 1" if self.possibly_sent == "hold" else "1 = 0"
        exhausted = f"(attempt >= max_attempts OR {hold})"
        # One statement, so a row is never dead for one reason and pending for
        # another: it goes dead when out of attempts or held, else back to pending.
        return await database.aexecute(
            f"UPDATE {self.table} SET "  # noqa: S608
            f"status = CASE WHEN {exhausted} THEN 'dead' ELSE 'pending' END, "
            f"possibly_sent = 1, last_error = {p1}, updated_at = {p2}, "
            f"available_at = CASE WHEN {exhausted} THEN available_at ELSE {p3} END, "
            f"locked_until = NULL, worker_id = NULL "
            f"WHERE status = 'sending' AND locked_until <= {p4}",
            LEASE_LOST_ERROR,
            now,
            now,
            now,
        )

    def retry_at(self, attempt: int) -> int:
        """When (Unix milliseconds) a message that failed its ``attempt``-th
        delivery is tried again."""
        raw = min(self.backoff_max, self.backoff_base * 2 ** max(0, attempt - 1))
        jitter = 0.5 + secrets.randbelow(501) / 1000.0
        return _now_ms() + int(raw * jitter * 1000)


class EmailQueueModule(Module):
    """Provides the ``EmailQueue`` to handlers and commands as a resource. It
    runs no worker and creates no table: deliver with ``hinoki mail worker`` and
    migrate with ``hinoki.mailqueue_store``."""

    name = "email_queue"

    def __init__(self, queue: EmailQueue | None = None) -> None:
        self.queue = queue if queue is not None else EmailQueue()

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        ctx.provide(EmailQueue, self.queue)
        yield


async def _acquire_unless_stopped(sem: asyncio.Semaphore, stop: asyncio.Event) -> bool:
    """Take a delivery slot, or give up when ``stop`` is set first."""
    acquiring = asyncio.ensure_future(sem.acquire())
    stopping = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait({acquiring, stopping}, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        acquiring.cancel()
        raise
    finally:
        stopping.cancel()
    if acquiring.done():
        return True
    acquiring.cancel()
    await asyncio.wait({acquiring})
    return not acquiring.cancelled()


class EmailQueueWorker:
    """Delivers queued messages through a ``Mailer``, at most ``concurrency`` at
    a time, each bounded by ``send_timeout`` seconds (which must be less than
    the queue's ``lease_seconds``, and should exceed the mailer's ``timeout``).

    ``run`` returns after ``stop_event`` is set (or SIGINT/SIGTERM): it stops
    claiming, waits up to ``shutdown_timeout`` seconds for the sends in flight,
    and hands back what it had to cancel as ``possibly_sent`` retries. Run one
    per process; any number of processes may share a table."""

    def __init__(
        self,
        queue: EmailQueue,
        mailer: Mailer,
        *,
        concurrency: int = 4,
        poll_interval: float = 0.25,
        send_timeout: float = 90.0,
        shutdown_timeout: float = 30.0,
    ) -> None:
        if concurrency < 1:
            raise EmailQueueError("concurrency must be at least 1")
        if poll_interval <= 0 or shutdown_timeout < 0:
            raise EmailQueueError("poll_interval must be positive")
        if not 0 < send_timeout < queue.lease_seconds:
            raise EmailQueueError(
                "send_timeout must be positive and less than the queue's lease_seconds"
            )
        self.queue = queue
        self.mailer = mailer
        self.concurrency = concurrency
        self.poll_interval = poll_interval
        self.send_timeout = send_timeout
        self.shutdown_timeout = shutdown_timeout
        self.worker_id = f"mail-{secrets.token_hex(6)}"
        self._counts = {"sent": 0, "retried": 0, "dead": 0, "lost_lease": 0}
        self._reclaimed = 0
        self._in_flight: set[asyncio.Task[None]] = set()

    def stats(self) -> WorkerStats:
        return {
            "sent": self._counts["sent"],
            "retried": self._counts["retried"],
            "dead": self._counts["dead"],
            "lost_lease": self._counts["lost_lease"],
            "reclaimed": self._reclaimed,
            "in_flight": len(self._in_flight),
        }

    async def run_once(self) -> bool:
        """Claim and deliver at most one ready message; ``True`` if one ran."""
        claim = await self.queue.aclaim(self.worker_id)
        if claim is None:
            return False
        await self._deliver(claim)
        return True

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Deliver until ``stop_event`` is set, then drain."""
        stop = stop_event or _signal_stop_event()
        sem = asyncio.Semaphore(self.concurrency)
        last_reclaim = 0.0
        try:
            while not stop.is_set():
                if time.monotonic() - last_reclaim >= RECLAIM_INTERVAL:
                    await self._reclaim()
                    last_reclaim = time.monotonic()
                if not await _acquire_unless_stopped(sem, stop):
                    break
                claim = None if stop.is_set() else await self._claim_or_release(sem)
                if claim is None:
                    sem.release()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=self.poll_interval)
                    continue
                self._spawn(claim, sem)
        finally:
            await self._drain()

    async def _reclaim(self) -> None:
        try:
            self._reclaimed += await self.queue.areclaim_stale()
        except DatabaseError:
            log.warning("email reclaim failed; retrying next interval", exc_info=True)

    async def _claim_or_release(self, sem: asyncio.Semaphore) -> _Claim | None:
        try:
            return await self.queue.aclaim(self.worker_id)
        except DatabaseError:
            log.warning("email claim failed; backing off", exc_info=True)
            return None
        except BaseException:
            sem.release()
            raise

    def _spawn(self, claim: _Claim, sem: asyncio.Semaphore) -> None:
        async def deliver() -> None:
            try:
                await self._deliver(claim)
            finally:
                sem.release()

        task = asyncio.create_task(deliver())
        self._in_flight.add(task)
        task.add_done_callback(self._in_flight.discard)

    async def _drain(self) -> None:
        tasks = set(self._in_flight)
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=self.shutdown_timeout)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _deliver(self, claim: _Claim) -> None:
        mail = claim.mail
        try:
            message = message_from_json(claim.message_json)
        except ValueError:
            await self._finish_failed(mail, "undecodable stored message", False, True)
            return
        try:
            sent = await asyncio.wait_for(
                self.mailer.asend(message), timeout=self.send_timeout
            )
        except asyncio.CancelledError:
            await asyncio.shield(
                self._finish_failed(mail, SHUTDOWN_ERROR, True, False, immediate=True)
            )
            raise
        except TimeoutError:
            await self._finish_failed(mail, TIMEOUT_ERROR, True, False)
        except EmailError as error:
            await self._finish_failed(
                mail,
                _error_text(error),
                error.possibly_sent,
                error.kind in PERMANENT,
            )
        except Exception as error:
            log.exception("unexpected error while sending queued email %s", mail.id)
            await self._finish_failed(mail, type(error).__name__, False, False)
        else:
            await self._acknowledge(mail, sent.message_id)

    async def _acknowledge(self, mail: QueuedMail, message_id: str) -> None:
        for turn in range(ACK_TRIES):
            try:
                kept = await self.queue.aack(mail.id, self.worker_id, message_id)
            except Exception:
                log.exception("could not record the delivery of email %s", mail.id)
                if turn + 1 < ACK_TRIES:
                    await asyncio.sleep(ACK_PAUSE)
                continue
            if kept:
                self._counts["sent"] += 1
            else:
                self._counts["lost_lease"] += 1
                log.warning("email %s was delivered after its lease was lost", mail.id)
            return

    async def _finish_failed(
        self,
        mail: QueuedMail,
        error: str,
        possibly_sent: bool,
        permanent: bool,
        *,
        immediate: bool = False,
    ) -> None:
        held = possibly_sent and self.queue.possibly_sent == "hold"
        dead = permanent or held or mail.attempt >= mail.max_attempts
        retry_at = None
        if not dead:
            retry_at = _now_ms() if immediate else self.queue.retry_at(mail.attempt)
        try:
            kept = await self.queue.afail(
                mail.id,
                self.worker_id,
                error,
                retry_at=retry_at,
                possibly_sent=possibly_sent,
            )
        except Exception:
            log.exception("could not record the failure of email %s", mail.id)
            return
        if not kept:
            self._counts["lost_lease"] += 1
        else:
            self._counts["dead" if dead else "retried"] += 1
        log.info(
            "email %s attempt %d failed: %s (%s)",
            mail.id,
            mail.attempt,
            error,
            "dead" if dead else "will retry",
        )
