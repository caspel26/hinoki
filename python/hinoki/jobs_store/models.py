"""The database table backing ``DatabaseJobBackend``."""

from hinoki import db
from hinoki.orm import Model, field


@db.unique("job_name", "idempotency_key")
@db.indexed("queue", "status", "available_at")
class JobRow(Model, table="hinoki_jobs"):
    """One persistent job record in the transactional outbox."""

    id: str = field(primary_key=True, max_length=64)
    queue: str = field(max_length=64)
    job_name: str = field(max_length=128)
    status: str = field(max_length=16)
    priority: int = 0
    payload_json: str = field(default="{}", long_text=True)
    idempotency_key: str | None = field(default=None, max_length=128)
    traceparent: str | None = field(default=None, max_length=128)
    attempt: int = 0
    max_attempts: int = 5
    available_at: int = 0
    locked_until: int | None = None
    worker_id: str | None = field(default=None, max_length=64)
    last_error: str | None = None
    created_at: int = 0
    updated_at: int = 0
