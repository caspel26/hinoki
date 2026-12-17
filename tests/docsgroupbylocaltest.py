"""The "Group by local day or hour" snippet of the aggregations guide, run as written."""

import ast
import os
import re
from collections.abc import AsyncIterator, Coroutine
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from hinoki.db import Database
from hinoki.errors import FieldError
from hinoki.orm import Count, TruncDay, migrator, use_database
from hinoki.orm.migrations import plan

DOCS = Path(__file__).resolve().parents[1] / "docs" / "queries-aggregations.md"
HEADING = "### Group by local day or hour"


def documented_snippet() -> str:
    section = DOCS.read_text(encoding="utf-8").split(HEADING, 1)[1]
    block = re.search(r"```python\n(.*?)\n```", section, re.DOTALL)
    assert block is not None
    return block.group(1)


def compile_snippet(namespace: dict[str, Any]) -> Coroutine[Any, Any, None]:
    code = compile(
        documented_snippet(),
        str(DOCS),
        "exec",
        flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
    )
    coroutine: Coroutine[Any, Any, None] = eval(code, namespace)  # noqa: S307 - our own docs
    return coroutine


async def test_the_snippet_refuses_a_non_utc_zone_on_sqlite(tmp_path: Path) -> None:
    opened = await Database.connect(f"sqlite://{tmp_path / 'docs.sqlite3'}")
    try:
        with use_database(opened), pytest.raises(FieldError, match="not supported"):
            await compile_snippet({"__name__": "queries_docs"})
    finally:
        opened.close()


async def test_the_documented_order_model_creates_rows_without_explicit_id(
    tmp_path: Path,
) -> None:
    model_source = documented_snippet().split("\nrome = ", 1)[0]
    namespace: dict[str, Any] = {"__name__": "queries_docs_order"}
    exec(compile(model_source, str(DOCS), "exec"), namespace)  # noqa: S102 - our own docs
    order_model = namespace["Order"]

    opened = await Database.connect(f"sqlite://{tmp_path / 'orders.sqlite3'}")
    try:
        migrations_dir = tmp_path / "migrations"
        plan([order_model], migrations_dir, dialect="sqlite")
        await migrator.apply(opened, migrations_dir)
        with use_database(opened):
            created = await order_model.acreate(
                created_at=datetime(2026, 3, 29, 10, 0, tzinfo=UTC)
            )
            assert created.id is not None
            rows = await (
                order_model.all()
                .group_by(TruncDay("created_at"))
                .order_by("created_at__day")
                .aaggregate(Count())
            )
            assert rows == [{"created_at__day": date(2026, 3, 29), "count": 1}]
    finally:
        opened.close()


@pytest.fixture
async def orders() -> AsyncIterator[Database]:
    url = os.environ.get("HINOKI_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("HINOKI_TEST_DATABASE_URL is not set")
    opened = await Database.connect(url)
    try:
        await opened.aexecute("DROP TABLE IF EXISTS orders")
        await opened.aexecute(
            "CREATE TABLE orders (id uuid PRIMARY KEY, created_at timestamptz NOT NULL)"
        )
        # Rome, UTC+1 until 2026-03-29 01:00Z (02:00 becomes 03:00) and after
        # 2026-10-25 01:00Z (03:00 becomes 02:00, so 02:00 repeats).
        await opened.aexecute(
            "INSERT INTO orders (id, created_at) VALUES "
            "('00000000-0000-0000-0000-000000000001', '2026-03-28 23:30:00+00'), "
            "('00000000-0000-0000-0000-000000000002', '2026-03-29 00:30:00+00'), "
            "('00000000-0000-0000-0000-000000000003', '2026-03-29 01:30:00+00'), "
            "('00000000-0000-0000-0000-000000000004', '2026-10-24 23:30:00+00'), "
            "('00000000-0000-0000-0000-000000000005', '2026-10-25 00:30:00+00'), "
            "('00000000-0000-0000-0000-000000000006', '2026-10-25 01:30:00+00')"
        )
        with use_database(opened):
            yield opened
    finally:
        await opened.aexecute("DROP TABLE IF EXISTS orders")
        opened.close()


async def test_the_snippet_buckets_rome_days_and_hours_across_dst(
    orders: Database,
) -> None:
    namespace: dict[str, Any] = {"__name__": "queries_docs"}
    await compile_snippet(namespace)
    rome = namespace["rome"]

    assert namespace["per_day"] == [
        {"created_at__day": date(2026, 3, 29), "count": 3},
        {"created_at__day": date(2026, 10, 25), "count": 3},
    ]
    hours = namespace["per_hour"]
    assert [(row["created_at__hour"], row["count"]) for row in hours] == [
        (datetime(2026, 3, 29, 0, tzinfo=rome), 1),
        (datetime(2026, 3, 29, 1, tzinfo=rome), 1),
        (datetime(2026, 3, 29, 3, tzinfo=rome), 1),
        (datetime(2026, 10, 25, 1, tzinfo=rome), 1),
        (datetime(2026, 10, 25, 2, tzinfo=rome), 2),
    ]
    assert all(row["created_at__hour"].tzinfo is rome for row in hours)
    assert all(row["created_at__hour"].fold == 0 for row in hours)
