"""``Count(distinct=True)``, grouping by day and by a related column, on every
database that is configured."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from hinoki.db import Database
from hinoki.errors import FieldError
from hinoki.orm import (
    Aggregate,
    Count,
    Model,
    OnDelete,
    TruncDay,
    field,
    foreign_key,
    use_database,
)

BACKENDS = {
    "sqlite": None,
    "postgres": "HINOKI_TEST_DATABASE_URL",
    "mysql": "HINOKI_TEST_MYSQL_URL",
    "mariadb": "HINOKI_TEST_MARIADB_URL",
}


class Voter(Model, table="og_voters"):
    id: int = field(primary_key=True)
    plan: str


class Vote(Model, table="og_votes"):
    id: int = field(primary_key=True)
    voter_id: int | None = foreign_key(
        Voter, on_delete=OnDelete.SET_NULL, default=None, related_name="votes"
    )
    score: int
    cast_at: datetime


class Ballot(Model, table="og_ballots"):
    id: int = field(primary_key=True)
    vote_id: int | None = foreign_key(
        Vote, on_delete=OnDelete.SET_NULL, default=None, related_name="ballots"
    )


TABLES = ("og_ballots", "og_votes", "og_voters")


def at(day: int, hour: int, offset: int = 0) -> datetime:
    return datetime(2026, 3, day, hour, tzinfo=timezone(timedelta(hours=offset)))


# id, voter, score, when: vote 3 is on the 2nd locally and on the 1st in UTC
VOTES = (
    (1, 1, 5, at(1, 10)),
    (2, 1, 3, at(1, 23)),
    (3, 2, 5, at(2, 1, 3)),
    (4, 2, 1, at(2, 12)),
    (5, None, 4, at(3, 0)),
)


@pytest.fixture(params=list(BACKENDS))
async def database(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[str]:
    variable = BACKENDS[request.param]
    if variable is None:
        url = f"sqlite://{tmp_path / 'grouping.sqlite3'}"
    else:
        url = os.environ.get(variable, "")
        if not url:
            pytest.skip(f"{variable} is not set")
    opened = await Database.connect(url)
    stamp = {"sqlite": "text", "postgres": "timestamptz"}.get(
        opened.dialect, "datetime(6)"
    )
    try:
        for table in TABLES:
            await opened.execute(f"DROP TABLE IF EXISTS {table}")
        await opened.execute(
            "CREATE TABLE og_voters (id integer PRIMARY KEY, plan varchar(20) NOT NULL)"
        )
        await opened.execute(
            "CREATE TABLE og_votes (id integer PRIMARY KEY, voter_id integer, "
            f"score integer NOT NULL, cast_at {stamp} NOT NULL)"
        )
        await opened.execute(
            "CREATE TABLE og_ballots (id integer PRIMARY KEY, vote_id integer)"
        )
        with use_database(opened):
            await Voter.acreate(id=1, plan="free")
            await Voter.acreate(id=2, plan="pro")
            for key, voter, score, when in VOTES:
                await Vote.acreate(id=key, voter_id=voter, score=score, cast_at=when)
            await Ballot.acreate(id=1, vote_id=2)
            await Ballot.acreate(id=2)
            yield opened.dialect
    finally:
        for table in TABLES:
            await opened.execute(f"DROP TABLE IF EXISTS {table}")
        opened.close()


async def test_count_distinct(database: str) -> None:
    found = await Vote.all().aaggregate(
        Count("voter_id", distinct=True, alias="voters"),
        Count("voter_id", alias="votes"),
    )

    assert found == {"voters": 2, "votes": 4}


async def test_named_distinct_count_stays_distinct(database: str) -> None:
    found = await Vote.all().aaggregate(voters=Count("voter_id", distinct=True))

    assert found == {"voters": 2}


async def test_distinct_count_has_its_own_default_name(database: str) -> None:
    found = await Vote.all().aaggregate(Count("score"), Count("score", distinct=True))

    assert found == {"score__count": 5, "score__count_distinct": 4}


async def test_group_by_day_in_utc(database: str) -> None:
    rows = await (
        Vote.all()
        .group_by(TruncDay("cast_at"))
        .order_by("cast_at__day")
        .aaggregate(Count())
    )

    assert rows == [
        {"cast_at__day": date(2026, 3, 1), "count": 3},
        {"cast_at__day": date(2026, 3, 2), "count": 1},
        {"cast_at__day": date(2026, 3, 3), "count": 1},
    ]


async def test_group_by_a_related_column(database: str) -> None:
    rows = await (
        Vote.all()
        .group_by("voter__plan")
        .order_by("-count")
        .aaggregate(Count(), Count("voter_id", distinct=True, alias="voters"))
    )

    found = {row["voter__plan"]: (row["count"], row["voters"]) for row in rows}
    assert found == {"free": (2, 1), "pro": (2, 1), None: (1, 0)}


async def test_grouping_combines_with_filters_and_order(database: str) -> None:
    rows = await (
        Vote.filter(score__gte=3, voter__plan="free")
        .group_by(TruncDay("cast_at"), "voter__plan")
        .order_by("-cast_at__day", "voter__plan")
        .limit(5)
        .aaggregate(Count())
    )

    assert rows == [
        {"cast_at__day": date(2026, 3, 1), "voter__plan": "free", "count": 2}
    ]


async def test_group_by_the_day_of_a_related_column(database: str) -> None:
    rows = await Ballot.all().group_by(TruncDay("vote__cast_at")).aaggregate(Count())

    found = {row["vote__cast_at__day"]: row["count"] for row in rows}
    assert found == {None: 1, date(2026, 3, 1): 1}


@pytest.mark.parametrize(
    "group",
    [
        "voter__missing",
        "missing__plan",
        "voter__votes__score",
        TruncDay("score"),
        TruncDay("missing"),
    ],
)
def test_a_group_that_cannot_work_is_refused(group: object) -> None:
    with pytest.raises(FieldError):
        Vote.all().group_by(group)  # type: ignore[arg-type]


def test_distinct_needs_a_column() -> None:
    with pytest.raises(FieldError):
        Count(distinct=True)


@pytest.mark.parametrize("func", ["sum", "avg", "min", "max"])
def test_distinct_is_only_for_count(func: Any) -> None:
    with pytest.raises(FieldError):
        Aggregate(func, "score", distinct=True)


@pytest.mark.parametrize(
    ("key", "name"), [("score", "score"), (TruncDay("cast_at"), "cast_at__day")]
)
async def test_an_aggregate_cannot_take_the_name_of_a_key(
    database: str, key: Any, name: str
) -> None:
    with pytest.raises(FieldError, match="also a group_by key"):
        await Vote.all().group_by(key).aaggregate(**{name: Count()})


class Priced(Model, table="og_priced"):
    id: int = field(primary_key=True)
    amount: Decimal


async def test_distinct_decimal_is_refused_on_sqlite(tmp_path: Path) -> None:
    opened = await Database.connect(f"sqlite://{tmp_path / 'priced.sqlite3'}")
    try:
        with use_database(opened), pytest.raises(FieldError, match="stored as text"):
            await Priced.all().aaggregate(Count("amount", distinct=True))
    finally:
        opened.close()


class LongName(Model, table="og_long"):
    id: int = field(primary_key=True)
    a_column_name_that_goes_on_and_on_until_it_is_far_too_long_to_use: datetime


def test_a_key_too_long_for_a_database_is_refused() -> None:
    column = "a_column_name_that_goes_on_and_on_until_it_is_far_too_long_to_use"
    with pytest.raises(FieldError, match="longer than"):
        LongName.all().group_by(TruncDay(column))
