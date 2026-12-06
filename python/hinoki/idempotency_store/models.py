"""The database table backing ``DatabaseIdempotency``."""

from hinoki import db
from hinoki.orm import Model, field


@db.indexed("expires_at")
class IdempotencyKeyRow(Model, table="hinoki_idempotency_keys"):
    """One claimed or completed idempotency key entry."""

    storage_key: str = field(primary_key=True, max_length=64)
    request_hash: str = field(max_length=64)
    status: int = 0
    headers_json: str = "[]"
    body_b64: str = ""
    expires_at: int = 0
