"""``ValueRecord`` is typed by its type argument or its ``schema=``."""

from typing import assert_type

from hinoki import Schema
from hinoki.cache import ValueRecord


class Profile(Schema):
    name: str


TEXT = ValueRecord[str]("tokens", ttl=30)
SPELLED = ValueRecord[Profile]("profile", ttl=30)
INFERRED = ValueRecord("profile", ttl=30, schema=Profile)
PLAIN = ValueRecord("plain", ttl=30)


async def typed() -> None:
    assert_type(INFERRED, ValueRecord[Profile])
    assert_type(PLAIN, ValueRecord[str])
    assert_type(await PLAIN.aget("k"), str | None)
    assert_type(await TEXT.aget("k"), str | None)
    assert_type(await SPELLED.aget("k"), Profile | None)
    await SPELLED.aset("k", Profile(name="Ada"))
    await SPELLED.aset("k", "Ada")  # type: ignore[arg-type]
    await TEXT.aset("k", Profile(name="Ada"))  # type: ignore[arg-type]
    ValueRecord[str]("tokens", ttl=30, schema=Profile)  # type: ignore[arg-type]
