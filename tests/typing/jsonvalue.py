"""``JsonValue`` types a ``Model`` column and a ``Schema`` field; every ignored
line must be rejected by mypy."""

from datetime import date
from typing import assert_type

from hinoki import Schema
from hinoki.orm import Model, field
from hinoki.schema import JsonValue


class Stored(Model, table="typing_json_values"):
    id: int = field(primary_key=True)
    payload: JsonValue
    extra: JsonValue | None = None


class Sent(Schema):
    payload: JsonValue
    items: list[JsonValue]


async def typed(row: Stored) -> None:
    assert_type(row.payload, JsonValue)
    Stored(id=1, payload="text")
    Stored(id=2, payload=[1, {"a": [None, True, 1.5]}])
    Sent(payload=None, items=[{}, "x"])
    saved = await Stored.acreate(id=3, payload={"a": 1})
    if isinstance(saved.payload, dict):
        assert_type(saved.payload["a"], JsonValue)
    row.payload.upper()  # type: ignore[union-attr]
    Stored(id=4, payload={1, 2})  # type: ignore[arg-type]
    Stored(id=5, payload=date(2026, 1, 1))  # type: ignore[arg-type]
    Sent(payload={1: 2}, items=[])  # type: ignore[dict-item]
