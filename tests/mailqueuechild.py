"""A queue worker as its own process, for the tests that kill it mid-send:
``python -m tests.mailqueuechild DATABASE_FILE SMTP_PORT LEASE_SECONDS``."""

from __future__ import annotations

import asyncio
import sys

from hinoki import mail
from hinoki.db import Database
from hinoki.mailqueue import EmailQueue, EmailQueueWorker
from hinoki.orm import use_database
from hinoki.settings import EmailSettings


async def main(database_file: str, port: int, lease_seconds: float) -> None:
    database = await Database.connect(f"sqlite://{database_file}")
    mailer = mail.Mailer(
        EmailSettings(
            backend="smtp",  # type: ignore[arg-type]
            host="127.0.0.1",
            port=port,
            security="none",  # type: ignore[arg-type]
            default_sender="noreply@example.com",
            command_timeout=30.0,
            data_timeout=30.0,
            timeout=60.0,
        )
    )
    queue = EmailQueue(lease_seconds=lease_seconds)
    worker = EmailQueueWorker(queue, mailer, send_timeout=lease_seconds - 0.5)
    try:
        with use_database(database):
            await worker.run()
    finally:
        await mailer.aclose()
        database.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], int(sys.argv[2]), float(sys.argv[3])))
