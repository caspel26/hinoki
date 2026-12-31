"""A relation declared past 10,000 links: written, read and bounded."""

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import ClassVar
from uuid import UUID, uuid4

import pytest

from hinoki.db import Database
from hinoki.errors import LinkLimitExceeded, RegistrationError
from hinoki.orm import ManyToMany, Model, field, many_to_many, migrator, use_database
from hinoki.orm.migrations import plan

LIMIT = 12_000
HELD = 10_500
URLS = {
    "postgres": os.environ.get("HINOKI_TEST_DATABASE_URL"),
    "mysql": os.environ.get("HINOKI_TEST_MYSQL_URL"),
    "mariadb": os.environ.get("HINOKI_TEST_MARIADB_URL"),
}


class Member(Model, table="m2ml_members"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    teams: ClassVar["ManyToMany[Team]"]


class Team(Model, table="m2ml_teams"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    members: ClassVar[ManyToMany[Member]] = many_to_many(
        Member, related_name="teams", max_items=LIMIT
    )


MODELS: list[type[Model]] = [Member, Team, *Team.__bridges__]
TABLES = ["m2ml_teams_members", "m2ml_teams", "m2ml_members", "hinoki_migrations"]


async def drop_tables(database: Database) -> None:
    quote = "`" if database.dialect in {"mysql", "mariadb"} else '"'
    for table in TABLES:
        await database.aexecute(f"DROP TABLE IF EXISTS {quote}{table}{quote}")


@pytest.fixture(params=["sqlite", "postgres", "mysql", "mariadb"])
async def db(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Database]:
    url: str | None = f"sqlite://{tmp_path / 'large.sqlite3'}"
    if request.param != "sqlite":
        url = URLS[request.param]
    if url is None:
        pytest.skip(f"the {request.param} test database URL is not set")
    database = await Database.connect(url, max_size=1 if "sqlite" in url else 2)
    if request.param != "sqlite":
        await drop_tables(database)
    plan(MODELS, tmp_path, "initial", dialect=database.dialect)
    await migrator.apply(database, tmp_path)
    with use_database(database):
        yield database
    if request.param != "sqlite":
        await drop_tables(database)
    database.close()


async def test_more_than_ten_thousand_links(db: Database) -> None:
    members = await Member.abulk_create([{"id": uuid4()} for _ in range(LIMIT + 1)])
    team = await Team.acreate()

    await team.members.aadd(*members[:HELD])
    assert await team.members.acount() == HELD
    assert len(await team.members.alist()) == HELD
    loaded = await Team.all().prefetch_related("members")
    assert len(loaded[0].members.loaded) == HELD
    assert [t.id for t in await members[0].teams.alist()] == [team.id]

    with pytest.raises(LinkLimitExceeded):
        await team.members.aset(members)
    with pytest.raises(LinkLimitExceeded):
        await team.members.aadd(*members[HELD:])
    assert await team.members.acount() == HELD

    await team.members.aset(members[1:LIMIT])
    assert await team.members.acount() == LIMIT - 1
    await team.members.aremove(*members[1:HELD])
    assert await team.members.acount() == LIMIT - HELD


def test_the_declared_bound_has_a_ceiling() -> None:
    with pytest.raises(RegistrationError, match="1000000"):
        many_to_many(Member, max_items=1_000_001)
