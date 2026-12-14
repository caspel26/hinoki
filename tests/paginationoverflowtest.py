"""Pagination overflow clamping for page/offset and page_size/limit."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from hinoki import Hinoki, Schema, crud, http
from hinoki.db import Database, DatabaseModule
from hinoki.orm import Model, field, use_database
from hinoki.pagination import (
    LimitOffsetPagination,
    OffsetPage,
    OffsetParams,
    Page,
    PageNumberPagination,
    PageParams,
)
from hinoki.testing import ASGIClient

POSTGRES_URL = os.environ.get("HINOKI_TEST_DATABASE_URL")

DATABASES = (
    pytest.param(None, "sqlite", id="sqlite"),
    pytest.param(
        POSTGRES_URL,
        "postgres",
        marks=pytest.mark.skipif(
            POSTGRES_URL is None, reason="HINOKI_TEST_DATABASE_URL is not set"
        ),
        id="postgresql",
    ),
)


class OverflowItem(Model, table="pagination_overflow_items"):
    id: int = field(primary_key=True)
    name: str


class OverflowItemOut(Schema):
    id: int
    name: str


def _db_url(url: str | None, tmp_path: Path) -> str:
    return url if url is not None else f"sqlite://{tmp_path / 'overflow.db'}"


async def _seed_items(db_url: str) -> None:
    db = await Database.connect(db_url)
    try:
        await db.aexecute(f"DROP TABLE IF EXISTS {OverflowItem.__table__}")
        await db.aexecute(
            f"CREATE TABLE {OverflowItem.__table__} "
            "(id INTEGER PRIMARY KEY, name TEXT NOT NULL)"
        )
        with use_database(db):
            for idx in range(1, 4):
                await OverflowItem.acreate(id=idx, name=f"item-{idx}")
    finally:
        db.close()


@pytest.mark.parametrize(("url", "dialect"), DATABASES)
async def test_page_number_overflow_clamps_to_empty_200_without_sql_error(
    url: str | None, dialect: str, tmp_path: Path
) -> None:
    del dialect
    db_url = _db_url(url, tmp_path)
    await _seed_items(db_url)

    @http.get(
        "/items",
        pagination=PageNumberPagination(
            page_size=2, max_page_size=5, on_overflow="clamp"
        ),
    )
    async def list_items(page: PageParams) -> Page[OverflowItemOut]:
        return (await OverflowItem.all().apaginate(page)).map(
            OverflowItemOut.from_model
        )

    app = Hinoki(include=[list_items], modules=[DatabaseModule(url=db_url)])
    async with ASGIClient(app) as client:
        huge = await client.get("/items", query=f"page={10**30}&page_size={10**30}")
        assert huge.status == 200
        assert huge.body["items"] == []
        assert huge.body["total"] == 3
        assert huge.body["page_size"] == 5

        capped = await client.get("/items", query="page=1&page_size=50")
        assert capped.status == 200
        assert capped.body["page_size"] == 5
        assert len(capped.body["items"]) == 3


@pytest.mark.parametrize(("url", "dialect"), DATABASES)
async def test_limit_offset_overflow_clamps_to_empty_200_without_sql_error(
    url: str | None, dialect: str, tmp_path: Path
) -> None:
    del dialect
    db_url = _db_url(url, tmp_path)
    await _seed_items(db_url)

    def count_envelope(page: OffsetPage[Any]) -> dict[str, Any]:
        return {"items": page.items, "count": page.total}

    @http.get(
        "/offset-items",
        pagination=LimitOffsetPagination(
            limit=2, max_limit=5, on_overflow="clamp", envelope=count_envelope
        ),
    )
    async def list_offset(page: OffsetParams) -> OffsetPage[OverflowItemOut]:
        return (await OverflowItem.all().apaginate_offset(page)).map(
            OverflowItemOut.from_model
        )

    app = Hinoki(include=[list_offset], modules=[DatabaseModule(url=db_url)])
    async with ASGIClient(app) as client:
        huge = await client.get(
            "/offset-items", query=f"offset={10**30}&limit={10**30}"
        )
        assert huge.status == 200
        assert huge.body == {"items": [], "count": 3}

        over_max = await client.get("/offset-items", query="offset=2000000000&limit=99")
        assert over_max.status == 200
        assert over_max.body == {"items": [], "count": 3}


@pytest.mark.parametrize(("url", "dialect"), DATABASES)
async def test_crud_with_overflow_clamp_returns_empty_200_page(
    url: str | None, dialect: str, tmp_path: Path
) -> None:
    del dialect
    db_url = _db_url(url, tmp_path)
    await _seed_items(db_url)
    items_crud = crud(
        OverflowItem,
        path="/crud-items",
        read=OverflowItemOut,
        pagination=PageNumberPagination(
            page_size=2, max_page_size=5, on_overflow="clamp"
        ),
    )
    app = Hinoki(include=[items_crud], modules=[DatabaseModule(url=db_url)])
    async with ASGIClient(app) as client:
        huge = await client.get("/crud-items", query=f"page={10**30}&page_size=999")
        assert huge.status == 200
        assert huge.body["items"] == []
        assert huge.body["total"] == 3
        assert huge.body["page_size"] == 5


@pytest.mark.parametrize(("url", "dialect"), DATABASES)
async def test_apaginate_as_and_reject_default_and_invalid_inputs(
    url: str | None, dialect: str, tmp_path: Path
) -> None:
    del dialect
    db_url = _db_url(url, tmp_path)
    await _seed_items(db_url)

    @http.get(
        "/projected",
        pagination=PageNumberPagination(
            page_size=2, max_page_size=5, on_overflow="clamp"
        ),
    )
    async def projected(page: PageParams) -> Page[OverflowItemOut]:
        return await OverflowItem.all().apaginate_as(OverflowItemOut, page)

    @http.get(
        "/strict",
        pagination=PageNumberPagination(page_size=2, max_page_size=5),
    )
    async def strict(page: PageParams) -> Page[OverflowItemOut]:
        return (await OverflowItem.all().apaginate(page)).map(
            OverflowItemOut.from_model
        )

    app = Hinoki(include=[projected, strict], modules=[DatabaseModule(url=db_url)])
    async with ASGIClient(app) as client:
        huge = await client.get("/projected", query=f"page={10**25}&page_size=50")
        assert huge.status == 200
        assert huge.body["items"] == []
        assert huge.body["total"] == 3
        assert huge.body["page_size"] == 5

        # Invalid values still return 422 even with on_overflow="clamp".
        assert (await client.get("/projected", query="page=0")).status == 422
        assert (await client.get("/projected", query="page=abc")).status == 422
        assert (await client.get("/projected", query="page_size=0")).status == 422

        # Default on_overflow="reject" behavior is unchanged.
        assert (await client.get("/strict", query="page=1000000001")).status == 422
        assert (await client.get("/strict", query="page_size=50")).status == 422


def test_pagination_overflow_unit_edges() -> None:
    with pytest.raises(ValueError, match="on_overflow"):
        PageNumberPagination(on_overflow="ignore")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="on_overflow"):
        LimitOffsetPagination(on_overflow="ignore")  # type: ignore[arg-type]

    clamped = PageNumberPagination(
        page_size=2, max_page_size=5, on_overflow="clamp"
    ).parse({"page": [str(10**30)], "page_size": ["50"]})
    assert clamped.overflow is True
    assert clamped.page_size == 5
    page = Page.of([1, 2, 3], clamped)
    assert page.items == []
    assert page.total == 3
    assert page.pages == 1

    offset_clamped = LimitOffsetPagination(
        limit=2, max_limit=5, on_overflow="clamp"
    ).parse({"offset": [str(10**30)], "limit": ["50"]})
    assert offset_clamped.overflow is True
    assert offset_clamped.limit == 5
    offset_page: OffsetPage[int] = OffsetPage(
        items=[], offset=offset_clamped.offset, limit=5, total=3
    )
    assert offset_page.items == []
    assert offset_page.total == 3
    assert offset_page.limit == 5
