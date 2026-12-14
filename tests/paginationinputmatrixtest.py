"""What the pagination policies accept, apart from the shape of the answer.

Every query value a legacy list endpoint takes (padded and signed integers,
integral decimals, repeated keys, values past ``1e9`` and past int64) is sent to
the same handler under the default policy and under the opt-in policy a port
uses to keep its legacy contract. The matrix pins the status and the number of
rows, never the envelope: the envelope cost has its own benchmark."""

from __future__ import annotations

from typing import Any

import pytest

from hinoki import Hinoki, Schema, http
from hinoki.db import Database, DatabaseModule
from hinoki.orm import Model, field, use_database
from hinoki.orm.migrations import EMPTY, diff, models_of, render, state_of, statements
from hinoki.pagination import (
    MAX_NUMBER,
    ItemsPage,
    LimitOffsetPagination,
    OffsetPage,
    OffsetParams,
    Page,
    PageNumberPagination,
    PageParams,
)
from hinoki.schema import Coerce
from tests.composablepaginationtest import LANES, send_get


class MatrixRow(Model):
    __tablename__ = "matrix_rows"
    id: str = field(primary_key=True)
    name: str


class MatrixOut(Schema):
    id: str
    name: str


POLICY = {
    "envelope": ItemsPage,
    "coerce": Coerce.LAX,
    "repeated": "last",
    "integral_decimal": True,
    "on_overflow": "clamp",
    "stable": False,
}
LEGACY_OFFSET = LimitOffsetPagination(limit=100, max_limit=MAX_NUMBER, **POLICY)  # type: ignore[arg-type]
LEGACY_PAGES = PageNumberPagination(
    page_size=100,
    max_page_size=100,
    cap_page_size=True,
    **POLICY,  # type: ignore[arg-type]
)
DEFAULT_OFFSET = LimitOffsetPagination(limit=100, max_limit=100)
DEFAULT_PAGES = PageNumberPagination(page_size=100, max_page_size=100)

INT64_NEXT = str(1 << 63)
# (query, status, items) under the legacy policy. ``None`` items means no body check.
OFFSET_LEGACY = [
    ("", 200, 3),
    ("limit=1&offset=1", 200, 1),
    ("limit=0", 422, None),
    ("offset=-1", 422, None),
    ("limit=%20%2B2%20", 200, 2),
    ("limit=2.0", 200, 2),
    ("limit=%202.00%20", 200, 2),
    ("limit=-0.0&offset=0", 422, None),
    ("limit=2e0", 422, None),
    ("limit=2.5", 422, None),
    ("limit=1&limit=2", 200, 2),
    ("limit=1000000001", 200, 3),
    ("offset=1000000001", 200, 0),
    (f"offset={INT64_NEXT}", 200, 0),
    ("offset=99999999999999999999999", 200, 0),
    ("offset=2.0", 200, 1),
    ("limit=2_0", 422, None),
]
PAGES_LEGACY = [
    ("", 200, 3),
    ("page=2&page_size=2", 200, 1),
    ("page=0", 422, None),
    ("page_size=0", 422, None),
    ("page_size=500", 200, 3),
    ("page=%20%2B2%20&page_size=%20%2B1%20", 200, 1),
    ("page=2.0&page_size=1.0", 200, 1),
    ("page=2e0", 422, None),
    ("page=1&page=2&page_size=2", 200, 1),
    ("page_size=1000000001", 200, 3),
    ("page=1000000001", 200, 0),
    (f"page={INT64_NEXT}&page_size=1", 200, 0),
]
# What the defaults say about the same inputs: the strict contract.
OFFSET_DEFAULT = {
    "limit=%20%2B2%20": 422,
    "limit=2.0": 422,
    "limit=1&limit=2": 422,
    "limit=1000000001": 422,
    "offset=1000000001": 422,
    f"offset={INT64_NEXT}": 422,
}
PAGES_DEFAULT = {
    "page=%20%2B2%20&page_size=%20%2B1%20": 422,
    "page=2.0&page_size=1.0": 422,
    "page=1&page=2&page_size=2": 422,
    "page_size=1000000001": 422,
    "page=1000000001": 422,
    f"page={INT64_NEXT}&page_size=1": 422,
}


async def make_app(tmp_path: Any, offset: Any, pages: Any) -> tuple[Hinoki, Database]:
    url = f"sqlite://{tmp_path / 'matrix.sqlite3'}"
    db = await Database.connect(url, max_size=1)
    models = models_of(__name__)
    for stmt in statements(
        render(
            "init", diff(EMPTY, state_of(models, dialect="sqlite"), dialect="sqlite")
        )
    ):
        await db.aexecute(stmt)
    with use_database(db):
        for key, name in (("a", "Alfa"), ("b", "Bravo"), ("c", "Charlie")):
            await MatrixRow.acreate(id=key, name=name)

    @http.get("/offset", pagination=offset)
    async def by_offset(page: OffsetParams) -> OffsetPage[MatrixOut]:
        rows = MatrixRow.all().order_by("name")
        return (await rows.apaginate_offset(page)).map(MatrixOut.from_model)

    @http.get("/pages", pagination=pages)
    async def by_pages(page: PageParams) -> Page[MatrixOut]:
        rows = MatrixRow.all().order_by("name")
        return (await rows.apaginate(page)).map(MatrixOut.from_model)

    app = Hinoki(include=[by_offset, by_pages], modules=[DatabaseModule(url)])
    return app, db


def items_of(body: Any) -> int:
    return len(body["items"])


@pytest.mark.parametrize("lane", LANES)
async def test_legacy_policy_accepts_the_forms_a_legacy_endpoint_takes(
    tmp_path: Any, lane: str
) -> None:
    app, db = await make_app(tmp_path, LEGACY_OFFSET, LEGACY_PAGES)
    try:
        for path, matrix in (("/offset", OFFSET_LEGACY), ("/pages", PAGES_LEGACY)):
            for query, status, items in matrix:
                got, body = await send_get(app, lane, f"{path}?{query}")
                assert got == status, (path, query, body)
                if items is not None:
                    assert items_of(body) == items, (path, query)
                    assert body["count"] == 3, (path, query)
    finally:
        db.close()


async def test_defaults_keep_the_strict_contract(tmp_path: Any) -> None:
    app, db = await make_app(tmp_path, DEFAULT_OFFSET, DEFAULT_PAGES)
    try:
        for path, matrix in (("/offset", OFFSET_DEFAULT), ("/pages", PAGES_DEFAULT)):
            for query, status in matrix.items():
                got, body = await send_get(app, "asgi", f"{path}?{query}")
                assert got == status, (path, query, body)
        got, body = await send_get(app, "asgi", "/offset?limit=2&offset=1")
        assert got == 200
        assert body["limit"] == 2
        assert body["offset"] == 1
        assert body["total"] == 3
    finally:
        db.close()


async def test_overflow_never_reaches_the_database_and_keeps_the_real_count(
    tmp_path: Any,
) -> None:
    app, db = await make_app(tmp_path, LEGACY_OFFSET, LEGACY_PAGES)
    try:
        got, body = await send_get(app, "asgi", f"/offset?offset={INT64_NEXT}&limit=2")
        assert got == 200
        assert body == {"items": [], "count": 3}
        got, body = await send_get(app, "asgi", f"/pages?page={INT64_NEXT}")
        assert got == 200
        assert body == {"items": [], "count": 3}
    finally:
        db.close()
