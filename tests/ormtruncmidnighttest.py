"""``TruncDay`` and ``TruncHour`` on PostgreSQL put rows on either side of local
midnight in the right bucket, whatever the session's own time zone."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from hinoki.db import Database
from hinoki.orm import Count, Model, TruncDay, TruncHour, field, use_database

ROME = ZoneInfo("Europe/Rome")


class Tick(Model, table="og_midnight_ticks"):
    id: int = field(primary_key=True)
    at: datetime


# Rome is UTC+2 in June (midnight is 22:00Z) and UTC+1 in January (23:00Z).
TICKS = (
    datetime(2026, 6, 1, 21, 59, 59, tzinfo=UTC),
    datetime(2026, 6, 1, 22, 0, tzinfo=UTC),
    datetime(2026, 6, 1, 23, 59, 59, tzinfo=UTC),
    datetime(2026, 1, 15, 22, 59, 59, tzinfo=UTC),
    datetime(2026, 1, 15, 23, 0, tzinfo=UTC),
)


@pytest.fixture(params=["UTC", "America/New_York", "Asia/Tokyo"])
async def ticks(request: pytest.FixtureRequest) -> AsyncIterator[Database]:
    url = os.environ.get("HINOKI_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("HINOKI_TEST_DATABASE_URL is not set")
    opened = await Database.connect(url, max_size=1)
    try:
        await opened.aexecute(f"SET TIME ZONE '{request.param}'")
        zone = await opened.afetch_one("SELECT current_setting('TimeZone') AS zone")
        assert zone is not None
        assert zone["zone"] == request.param
        await opened.aexecute("DROP TABLE IF EXISTS og_midnight_ticks")
        await opened.aexecute(
            "CREATE TABLE og_midnight_ticks "
            "(id integer PRIMARY KEY, at timestamptz NOT NULL)"
        )
        with use_database(opened):
            for number, at in enumerate(TICKS, 1):
                await Tick.acreate(id=number, at=at)
            yield opened
    finally:
        await opened.aexecute("DROP TABLE IF EXISTS og_midnight_ticks")
        opened.close()


async def by_day(key: TruncDay) -> list[tuple[date, int]]:
    rows = await Tick.all().group_by(key).order_by("at__day").aaggregate(Count())
    return [(row["at__day"], row["count"]) for row in rows]


async def test_local_midnight_splits_the_days_utc_keeps_together(
    ticks: Database,
) -> None:
    assert await by_day(TruncDay("at")) == [
        (date(2026, 1, 15), 2),
        (date(2026, 6, 1), 3),
    ]
    assert await by_day(TruncDay("at", tz=ROME)) == [
        (date(2026, 1, 15), 1),
        (date(2026, 1, 16), 1),
        (date(2026, 6, 1), 1),
        (date(2026, 6, 2), 2),
    ]


async def test_hours_around_local_midnight(ticks: Database) -> None:
    rows = await (
        Tick.all()
        .group_by(TruncHour("at", tz=ROME))
        .order_by("at__hour")
        .aaggregate(Count())
    )
    assert [(row["at__hour"], row["count"]) for row in rows] == [
        (datetime(2026, 1, 15, 23, tzinfo=ROME), 1),
        (datetime(2026, 1, 16, 0, tzinfo=ROME), 1),
        (datetime(2026, 6, 1, 23, tzinfo=ROME), 1),
        (datetime(2026, 6, 2, 0, tzinfo=ROME), 1),
        (datetime(2026, 6, 2, 1, tzinfo=ROME), 1),
    ]
    utc = await (
        Tick.all().group_by(TruncHour("at")).order_by("at__hour").aaggregate(Count())
    )
    assert [row["at__hour"] for row in utc] == [
        datetime(2026, 1, 15, 22, tzinfo=UTC),
        datetime(2026, 1, 15, 23, tzinfo=UTC),
        datetime(2026, 6, 1, 21, tzinfo=UTC),
        datetime(2026, 6, 1, 22, tzinfo=UTC),
        datetime(2026, 6, 1, 23, tzinfo=UTC),
    ]
