"""The database table backing ``hinoki.mailqueue.EmailQueue``."""

from hinoki import db
from hinoki.orm import Model, field


@db.indexed("status", "available_at")
class EmailOutboxRow(Model, table="hinoki_email_outbox"):
    """One queued message. Times are Unix milliseconds."""

    id: str = field(primary_key=True, max_length=64)
    status: str = field(max_length=16)
    message_json: str = field(default="{}", long_text=True)
    idempotency_key: str | None = field(default=None, unique=True, max_length=128)
    attempt: int = 0
    max_attempts: int = 5
    available_at: int = 0
    locked_until: int | None = None
    worker_id: str | None = field(default=None, max_length=64)
    last_error: str | None = field(default=None, max_length=255)
    possibly_sent: int = 0
    message_id: str | None = field(default=None, max_length=255)
    created_at: int = 0
    updated_at: int = 0
    sent_at: int | None = None
