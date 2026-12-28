"""Moving the stored values of a model to the first encryption and hash keys.

A save writes only what changed and compares text, so rotating a key leaves the
rows as they are until this rewrites them. Each row is read again under a lock
before it is written, so a concurrent write is never replaced by older text.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from hinoki import core
from hinoki.db import UniqueViolation
from hinoki.errors import ModelError
from hinoki.keyring import KeyRing, KeyRingError
from hinoki.orm import encryption
from hinoki.orm.context import current_database
from hinoki.orm.queryset import Filter, write_transaction

if TYPE_CHECKING:
    from hinoki.db import Database
    from hinoki.orm.model import Model


async def reencrypt_rows(model: type[Model], batch_size: int) -> int:
    """Rewrite every row that is not on the first keys; how many were."""
    if not model.__encrypted_columns__:
        raise ModelError(f"{model.__name__} has no encrypted columns")
    if type(batch_size) is not int or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")
    database = current_database()
    key = model.__primary_key__
    moved = 0
    filters: list[Filter] = []
    while True:
        rows = await _read(database, model, filters, batch_size)
        for row in rows:
            if _changes(model, row):
                moved += await _move(database, model, row[key])
        if len(rows) < batch_size:
            return moved
        filters = [(key, "gt", [rows[-1][key]])]


async def _read(
    database: Database,
    model: type[Model],
    filters: list[Filter],
    limit: int,
    lock: str | None = None,
) -> list[dict[str, Any]]:
    """Rows as stored: the primary key, the sealed columns and the hashes."""
    key = model.__primary_key__
    sql, params = core.compile_query(
        "select",
        model.__table__,
        columns=[key, *model.__encrypted_columns__, *model.__hashed_columns__],
        filters=filters,
        order=[(key, False)],
        limit=limit,
        lock=lock,
        dialect=database.dialect,
    )
    return await database.afetch(sql, *params)


def _changes(model: type[Model], row: dict[str, Any]) -> list[tuple[str, Any]]:
    """What has to be written so that ``row`` is on the first keys."""
    changes: list[tuple[str, Any]] = []
    texts: dict[str, str | None] = {}
    for name in model.__encrypted_columns__:
        token = row[name]
        texts[name] = None if token is None else _open(model, name, row)
        if token is not None:
            ring = encryption.database_ring(f"{model.__name__}.{name}")
            if KeyRing.key_id_of(token) != ring.active:
                context = encryption.context_of(model, name)
                changes.append((name, ring.seal(texts[name] or "", context)))
    for name, (source, _) in model.__hashed_columns__.items():
        text = texts[source]
        # As a lookup hashes it: the source may have gained ``lower`` since.
        expected = (
            None if text is None else encryption.lookup_hashes(model, name, text)[0]
        )
        if row[name] != expected:
            changes.append((name, expected))
    return changes


def _open(model: type[Model], name: str, row: dict[str, Any]) -> str:
    try:
        return encryption.reader(model, name)(row[name])
    except KeyRingError as error:
        key = row[model.__primary_key__]
        raise KeyRingError(f"{error} (row {key})") from None


async def _move(database: Database, model: type[Model], value: Any) -> int:
    filters: list[Filter] = [(model.__primary_key__, "eq", [value])]
    async with write_transaction(database):
        rows = await _read(database, model, filters, 1, lock="wait")
        changes = _changes(model, rows[0]) if rows else []
        if not changes:
            return 0
        sql, params = core.compile_query(
            "update",
            model.__table__,
            assignments=changes,
            filters=filters,
            dialect=database.dialect,
        )
        try:
            await database.aexecute(sql, *params)
        except UniqueViolation:
            raise ModelError(
                f"{model.__name__}: row {value} has the same value as another row "
                "in a unique hash column; change or delete one and run "
                "areencrypt() again"
            ) from None
    return 1
