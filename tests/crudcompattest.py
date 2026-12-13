"""crud(...) for a ported API: page envelope on both list paths, an inherited
base class and the opt-out of the primary-key tie-break order."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hinoki import API, Hinoki, Schema, crud, db, http
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.orm import Model, field, pk
from hinoki.pagination import (
    CursorPagination,
    LimitOffsetPagination,
    OffsetPage,
    Page,
    PageNumberPagination,
)
from hinoki.runtime.pipeline import Pipeline
from hinoki.runtime.servercore import build_server_core
from hinoki.testing import ASGIClient


@db.table("cc_row")
class Row(Model):
    id: int = pk()
    name: str = field(max_length=50)


class RowOut(Schema):
    id: int
    name: str


def envelope(page: Page[Any] | OffsetPage[Any]) -> dict[str, Any]:
    return {"items": page.items, "count": page.total}


async def seed(db_url: str, rows: int = 5) -> None:
    opened = await Database.connect(db_url)
    try:
        await opened.aexecute(
            "CREATE TABLE cc_row (id INTEGER PRIMARY KEY, name TEXT NOT NULL)"
        )
        for idx in range(1, rows + 1):
            await opened.aexecute(
                "INSERT INTO cc_row (id, name) VALUES (?, ?)", idx, f"row-{idx}"
            )
    finally:
        opened.close()


def list_binding(app: Hinoki, path: str) -> Any:
    return next(
        b for b in app.bindings if b.route.method == "GET" and b.route.path == path
    )


async def test_page_envelope_on_the_row_wire_list_path(tmp_path: Path) -> None:
    db_url = f"sqlite://{tmp_path / 'env.sqlite3'}"
    await seed(db_url)
    resource = crud(
        Row,
        path="/rows",
        read=RowOut,
        pagination=PageNumberPagination(
            page_size=2, max_page_size=2, cap_page_size=True, envelope=envelope
        ),
    )
    app = Hinoki(include=[resource], modules=[DatabaseModule(db_url)])
    assert list_binding(app, "/rows").row_wire is not None
    async with ASGIClient(app) as client:
        r = await client.get("/rows", query="page=2&page_size=500")
    assert r.status == 200
    assert r.body == {
        "items": [{"id": 3, "name": "row-3"}, {"id": 4, "name": "row-4"}],
        "count": 5,
    }


async def test_limit_offset_envelope_on_generated_list(tmp_path: Path) -> None:
    db_url = f"sqlite://{tmp_path / 'envoff.sqlite3'}"
    await seed(db_url)
    resource = crud(
        Row,
        path="/rows",
        read=RowOut,
        pagination=LimitOffsetPagination(limit=2, max_limit=10, envelope=envelope),
    )
    app = Hinoki(include=[resource], modules=[DatabaseModule(db_url)])
    async with ASGIClient(app) as client:
        r = await client.get("/rows", query="limit=2&offset=2")
    assert r.body == {
        "items": [{"id": 3, "name": "row-3"}, {"id": 4, "name": "row-4"}],
        "count": 5,
    }


class UserOwned(API):
    def label(self) -> str:
        return "owned"

    @http.get("/stats")
    async def stats(self) -> dict[str, str]:
        return {"label": self.label()}


async def test_crud_on_a_class_that_inherits_an_api_base(tmp_path: Path) -> None:
    db_url = f"sqlite://{tmp_path / 'base.sqlite3'}"
    await seed(db_url)

    @crud(Row, path="/rows", read=RowOut)
    class Rows(UserOwned):
        async def get_queryset(self, principal: Any) -> Any:
            assert self.label() == "owned"
            return Row.filter(id__gt=1)

    app = Hinoki(include=[Rows], modules=[DatabaseModule(db_url)])
    async with ASGIClient(app) as client:
        stats = await client.get("/rows/stats")
        listed = await client.get("/rows", query="page=1&page_size=10")
    assert stats.status == 200
    assert stats.body == {"label": "owned"}
    assert listed.body["total"] == 4


def test_inherited_base_that_declares_a_generated_action_is_refused() -> None:
    class Clashing(API):
        @http.get("")
        async def list(self) -> list[int]:
            return []

    with pytest.raises(RegistrationError, match="list"):
        crud(Row, path="/rows", read=RowOut)(type("Rows", (Clashing,), {}))


def test_inherited_base_that_is_not_an_api_is_refused() -> None:
    class Plain:
        pass

    with pytest.raises(RegistrationError, match="API classes"):
        crud(Row, path="/rows", read=RowOut)(type("Rows", (Plain,), {}))


def capture_sql(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def spy_on(name: str, sql_arg: str) -> None:
        original = getattr(Database, name)

        async def spy(self: Database, *args: Any, **kwargs: Any) -> Any:
            seen.append(kwargs[sql_arg] if sql_arg in kwargs else args[0])
            return await original(self, *args, **kwargs)

        monkeypatch.setattr(Database, name, spy)

    for name in ("afetch", "fetch_models", "_fetch_page_wire"):
        spy_on(name, "sql")
    for name in ("fetch_page_models", "fetch_page_rows"):
        spy_on(name, "rows_sql")
    return seen


async def test_stable_order_false_leaves_the_query_unordered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url = f"sqlite://{tmp_path / 'unordered.sqlite3'}"
    await seed(db_url)
    seen = capture_sql(monkeypatch)
    unordered = crud(
        Row, path="/free", read=RowOut, name="FreeRows", stable_order=False
    )
    ordered = crud(
        Row,
        path="/sorted",
        read=RowOut,
        name="SortedRows",
        pagination=PageNumberPagination(envelope=envelope),
    )
    app = Hinoki(include=[unordered, ordered], modules=[DatabaseModule(db_url)])
    async with ASGIClient(app) as client:
        assert (await client.get("/free", query="page=1&page_size=3")).status == 200
        free = [s for s in seen if "cc_row" in s]
        seen.clear()
        assert (await client.get("/sorted", query="page=1&page_size=3")).status == 200
        sorted_sql = [s for s in seen if "cc_row" in s]
    assert any("LIMIT" in s for s in free)
    assert all("ORDER BY" not in s for s in free)
    assert any("ORDER BY" in s for s in sorted_sql)


async def test_stable_order_false_declines_the_native_plan(tmp_path: Path) -> None:
    db_url = f"sqlite://{tmp_path / 'lane.sqlite3'}"
    await seed(db_url)
    resource = crud(Row, path="/free", read=RowOut, stable_order=False)
    app = Hinoki(include=[resource], modules=[DatabaseModule(db_url)])
    pipeline = Pipeline(app)
    build_server_core(pipeline)
    by_route = dict(
        zip(
            [(b.route.method, b.route.path) for b in pipeline.bindings],
            pipeline.crud_plan_reasons,
            strict=True,
        )
    )
    assert by_route[("GET", "/free")] == "unordered"


def test_stable_order_false_is_refused_with_cursor_pagination() -> None:
    with pytest.raises(RegistrationError, match="stable_order"):
        crud(
            Row,
            path="/rows",
            read=RowOut,
            pagination=CursorPagination(),
            stable_order=False,
        ).api()


async def test_stable_order_false_on_limit_offset_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url = f"sqlite://{tmp_path / 'offset.sqlite3'}"
    await seed(db_url)
    seen = capture_sql(monkeypatch)
    resource = crud(
        Row,
        path="/rows",
        read=RowOut,
        pagination=LimitOffsetPagination(limit=2, max_limit=10),
        stable_order=False,
    )
    app = Hinoki(include=[resource], modules=[DatabaseModule(db_url)])
    async with ASGIClient(app) as client:
        r = await client.get("/rows", query="limit=2&offset=1")
    assert r.status == 200
    assert any("LIMIT" in s for s in seen)
    assert all("ORDER BY" not in s for s in seen)


async def test_pagination_stable_false_threads_through_crud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url = f"sqlite://{tmp_path / 'crud_stable.sqlite3'}"
    await seed(db_url)
    seen = capture_sql(monkeypatch)

    @crud(
        Row,
        path="/page-unstab",
        read=RowOut,
        pagination=PageNumberPagination(page_size=2, stable=False),
    )
    class PageUnstab(API):
        def get_queryset(self, principal: Any = None) -> Any:
            del principal
            return Row.all().order_by("name")

    @crud(
        Row,
        path="/offset-unstab",
        read=RowOut,
        pagination=LimitOffsetPagination(limit=2, max_limit=10, stable=False),
    )
    class OffsetUnstab(API):
        def get_queryset(self, principal: Any = None) -> Any:
            del principal
            return Row.all().order_by("name")

    plain_unstab = crud(
        Row,
        path="/plain-unstab",
        read=RowOut,
        name="PlainUnstab",
        pagination=PageNumberPagination(page_size=2, stable=False),
    )
    app = Hinoki(
        include=[PageUnstab, OffsetUnstab, plain_unstab],
        modules=[DatabaseModule(db_url)],
    )
    pipeline = Pipeline(app)
    build_server_core(pipeline)
    by_route = dict(
        zip(
            [(b.route.method, b.route.path) for b in pipeline.bindings],
            pipeline.crud_plan_reasons,
            strict=True,
        )
    )
    assert by_route[("GET", "/plain-unstab")] == "unordered"

    async with ASGIClient(app) as client:
        for path, query in [
            ("/page-unstab", "page=1&page_size=2"),
            ("/offset-unstab", "limit=2&offset=0"),
        ]:
            seen.clear()
            r = await client.get(path, query=query)
            assert r.status == 200
            row_sql = [s for s in seen if "LIMIT" in s and "cc_row" in s]
            assert len(row_sql) == 1
            assert 'ORDER BY "name" ASC' in row_sql[0]
            assert '"id" ASC' not in row_sql[0]


async def test_crud_custom_max_number_declines_native_plan_and_enforces_bound(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite://{tmp_path / 'crud_max_num.sqlite3'}"
    await seed(db_url)
    resource = crud(
        Row,
        path="/capped",
        read=RowOut,
        name="CappedRows",
        pagination=PageNumberPagination(page_size=2, max_number=2),
    )
    app = Hinoki(include=[resource], modules=[DatabaseModule(db_url)])
    pipeline = Pipeline(app)
    build_server_core(pipeline)
    by_route = dict(
        zip(
            [(b.route.method, b.route.path) for b in pipeline.bindings],
            pipeline.crud_plan_reasons,
            strict=True,
        )
    )
    assert by_route[("GET", "/capped")] == "custom_route_or_access_policy"

    async with ASGIClient(app) as client:
        assert (await client.get("/capped", query="page=2")).status == 200
        rejected = await client.get("/capped", query="page=3")
        assert rejected.status == 422
        assert any(
            d["path"] == "page" and d["code"] == "le" for d in rejected.body["details"]
        )
