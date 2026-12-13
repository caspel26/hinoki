"""``Count(distinct=True)``, grouping by day and by a related column, on every
database that is configured."""

from __future__ import annotations

import io
import os
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from hinoki.db import Database
from hinoki.errors import FieldError
from hinoki.orm import (
    Aggregate,
    Count,
    Model,
    OnDelete,
    TruncDay,
    TruncHour,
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
            await opened.aexecute(f"DROP TABLE IF EXISTS {table}")
        await opened.aexecute(
            "CREATE TABLE og_voters (id integer PRIMARY KEY, plan varchar(20) NOT NULL)"
        )
        await opened.aexecute(
            "CREATE TABLE og_votes (id integer PRIMARY KEY, voter_id integer, "
            f"score integer NOT NULL, cast_at {stamp} NOT NULL)"
        )
        await opened.aexecute(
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
            await opened.aexecute(f"DROP TABLE IF EXISTS {table}")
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


def _keyless_zoneinfo() -> ZoneInfo:
    # Minimal valid TZif v1 file (UTC) loaded via from_file so .key is None.
    tzif = (
        b"TZif\x00"
        + b"\x00" * 15
        + b"\x00\x00\x00\x00" * 3
        + b"\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x04"
        + b"\x00\x00\x00\x00\x00\x00"
        + b"UTC\x00"
    )
    return ZoneInfo.from_file(io.BytesIO(tzif))


@pytest.mark.parametrize("cls", [TruncDay, TruncHour])
@pytest.mark.parametrize(
    "bad_tz",
    [
        UTC,
        timezone(timedelta(hours=2)),
        "Europe/Rome",
        _keyless_zoneinfo(),
    ],
)
def test_trunc_rejects_non_zoneinfo_and_keyless_zoneinfo(
    cls: type[TruncDay] | type[TruncHour], bad_tz: Any
) -> None:
    with pytest.raises(FieldError):
        cls("cast_at", tz=bad_tz)


async def test_group_by_hour_in_utc(database: str) -> None:
    rows = await (
        Vote.all()
        .group_by(TruncHour("cast_at"))
        .order_by("cast_at__hour")
        .aaggregate(Count())
    )
    assert rows == [
        {"cast_at__hour": datetime(2026, 3, 1, 10, tzinfo=UTC), "count": 1},
        {"cast_at__hour": datetime(2026, 3, 1, 22, tzinfo=UTC), "count": 1},
        {"cast_at__hour": datetime(2026, 3, 1, 23, tzinfo=UTC), "count": 1},
        {"cast_at__hour": datetime(2026, 3, 2, 12, tzinfo=UTC), "count": 1},
        {"cast_at__hour": datetime(2026, 3, 3, 0, tzinfo=UTC), "count": 1},
    ]
    assert all(row["cast_at__hour"].fold == 0 for row in rows)


async def test_group_by_hour_with_explicit_utc_zoneinfo(database: str) -> None:
    utc = ZoneInfo("UTC")
    rows = await (
        Vote.all()
        .group_by(TruncHour("cast_at", tz=utc))
        .order_by("cast_at__hour")
        .aaggregate(Count())
    )
    assert rows[0]["cast_at__hour"] == datetime(2026, 3, 1, 10, tzinfo=utc)
    assert rows[0]["cast_at__hour"].tzinfo is utc


async def test_non_utc_zone_raises_field_error_on_sqlite(tmp_path: Path) -> None:
    opened = await Database.connect(f"sqlite://{tmp_path / 'tz.sqlite3'}")
    rome = ZoneInfo("Europe/Rome")
    try:
        with use_database(opened):
            with pytest.raises(FieldError, match="not supported"):
                await (
                    Vote.all()
                    .group_by(TruncDay("cast_at", tz=rome))
                    .aaggregate(Count())
                )
            with pytest.raises(FieldError, match="not supported"):
                await (
                    Vote.all()
                    .group_by(TruncHour("cast_at", tz=rome))
                    .aaggregate(Count())
                )
    finally:
        opened.close()


class Stamp(Model, table="og_tz_stamps"):
    id: int = field(primary_key=True)
    at: datetime


@pytest.fixture
async def pg_stamps() -> AsyncIterator[Database]:
    url = os.environ.get("HINOKI_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("HINOKI_TEST_DATABASE_URL is not set")
    opened = await Database.connect(url)
    try:
        await opened.aexecute("DROP TABLE IF EXISTS og_tz_stamps")
        await opened.aexecute(
            "CREATE TABLE og_tz_stamps "
            "(id integer PRIMARY KEY, at timestamptz NOT NULL)"
        )
        with use_database(opened):
            yield opened
    finally:
        await opened.aexecute("DROP TABLE IF EXISTS og_tz_stamps")
        opened.close()


async def test_postgres_trunc_day_and_hour_in_rome(pg_stamps: Database) -> None:
    rome = ZoneInfo("Europe/Rome")
    await Stamp.acreate(id=1, at=datetime(2026, 6, 1, 23, 30, tzinfo=UTC))

    days = await Stamp.all().group_by(TruncDay("at", tz=rome)).aaggregate(Count())
    assert days == [{"at__day": date(2026, 6, 2), "count": 1}]

    hours = await Stamp.all().group_by(TruncHour("at", tz=rome)).aaggregate(Count())
    assert hours == [
        {"at__hour": datetime(2026, 6, 2, 1, tzinfo=rome, fold=0), "count": 1}
    ]
    assert hours[0]["at__hour"].tzinfo is rome
    assert hours[0]["at__hour"].fold == 0


async def test_postgres_trunc_hour_dst_spring_forward_and_autumn_fallback(
    pg_stamps: Database,
) -> None:
    rome = ZoneInfo("Europe/Rome")
    # Spring forward 2026-03-29: 00:30Z -> 01:30 CET, 01:30Z -> 03:30 CEST (no 02).
    await Stamp.acreate(id=1, at=datetime(2026, 3, 29, 0, 30, tzinfo=UTC))
    await Stamp.acreate(id=2, at=datetime(2026, 3, 29, 1, 30, tzinfo=UTC))
    spring = await (
        Stamp.filter(id__in=[1, 2])
        .group_by(TruncHour("at", tz=rome))
        .order_by("at__hour")
        .aaggregate(Count())
    )
    assert spring == [
        {"at__hour": datetime(2026, 3, 29, 1, tzinfo=rome, fold=0), "count": 1},
        {"at__hour": datetime(2026, 3, 29, 3, tzinfo=rome, fold=0), "count": 1},
    ]

    # Autumn fallback 2026-10-25: 00:30Z (02:30 CEST) and 01:30Z (02:30 CET) merge.
    await Stamp.acreate(id=3, at=datetime(2026, 10, 25, 0, 30, tzinfo=UTC))
    await Stamp.acreate(id=4, at=datetime(2026, 10, 25, 1, 30, tzinfo=UTC))
    autumn = await (
        Stamp.filter(id__in=[3, 4])
        .group_by(TruncHour("at", tz=rome))
        .order_by("at__hour")
        .aaggregate(Count())
    )
    assert autumn == [
        {"at__hour": datetime(2026, 10, 25, 2, tzinfo=rome, fold=0), "count": 2}
    ]
    assert autumn[0]["at__hour"].fold == 0


async def test_postgres_trunc_day_asia_kolkata_half_hour_offset(
    pg_stamps: Database,
) -> None:
    kolkata = ZoneInfo("Asia/Kolkata")
    await Stamp.acreate(id=1, at=datetime(2026, 6, 1, 18, 29, tzinfo=UTC))
    await Stamp.acreate(id=2, at=datetime(2026, 6, 1, 18, 30, tzinfo=UTC))
    days = await (
        Stamp.all()
        .group_by(TruncDay("at", tz=kolkata))
        .order_by("at__day")
        .aaggregate(Count())
    )
    assert days == [
        {"at__day": date(2026, 6, 1), "count": 1},
        {"at__day": date(2026, 6, 2), "count": 1},
    ]
