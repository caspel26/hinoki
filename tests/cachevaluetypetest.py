"""``ValueRecord`` reconciles its type argument with ``schema=``."""

from __future__ import annotations

from typing import Annotated, Any, NewType

import pytest

from hinoki import Schema
from hinoki.cache import MemoryCache, ValueRecord, use_cache


class Profile(Schema):
    name: str


class Admin(Profile):
    level: int = 1


class Other(Schema):
    name: str


Token = NewType("Token", str)
type Alias = Profile


class Profiles(ValueRecord[Profile]):
    pass


class MoreProfiles(Profiles):
    pass


@pytest.mark.parametrize(
    "record",
    [
        ValueRecord[Profile]("p", ttl=30),
        ValueRecord[Annotated[Profile, "note"]]("p", ttl=30),
        ValueRecord[Alias]("p", ttl=30),
        Profiles("p", ttl=30),
        MoreProfiles("p", ttl=30),
        ValueRecord("p", ttl=30, schema=Profile),
        ValueRecord[Schema]("p", ttl=30, schema=Profile),
    ],
)
async def test_value_record_stores_the_schema(record: ValueRecord[Any]) -> None:
    assert record.schema is Profile
    with use_cache(MemoryCache()):
        await record.aset("k", Profile(name="Ada"))
        assert await record.aget("k") == Profile(name="Ada")
        with pytest.raises(TypeError, match="expected a Profile instance"):
            await record.aset("k", "Ada")


@pytest.mark.parametrize(
    "record",
    [
        ValueRecord[str]("t", ttl=30),
        ValueRecord[Token]("t", ttl=30),
        ValueRecord("t", ttl=30),
    ],
)
async def test_value_record_stores_text(record: ValueRecord[Any]) -> None:
    assert record.schema is None
    with use_cache(MemoryCache()):
        await record.aset("k", "v")
        assert await record.aget("k") == "v"


def test_value_record_accepts_a_narrower_schema() -> None:
    assert ValueRecord[Profile]("p", ttl=30, schema=Admin).schema is Admin


@pytest.mark.parametrize(
    ("record", "message"),
    [
        (ValueRecord[Schema]("p", ttl=30), "pass it as schema="),
        (ValueRecord["Profile"]("p", ttl=30), "pass it as schema="),
        (ValueRecord[Profile | Other]("p", ttl=30), "pass it as schema="),
        (
            ValueRecord[Profile]("p", ttl=30, schema=Other),  # type: ignore[arg-type]
            r"ValueRecord\[Profile\] cannot take schema=Other",
        ),
        (
            ValueRecord[str]("p", ttl=30, schema=Other),  # type: ignore[arg-type]
            r"ValueRecord\[str\] cannot take schema=Other",
        ),
    ],
)
async def test_value_record_refuses_an_unclear_type(
    record: ValueRecord[Any], message: str
) -> None:
    with use_cache(MemoryCache()), pytest.raises(TypeError, match=message):
        await record.aset("k", "v")
