"""G7 CRUD, Pagination (LimitOffset, envelope, cap_page_size), and FilterSet."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Annotated, Any

import pytest

from hinoki import API, Hinoki, Schema, crud, db, http
from hinoki.db import DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.filters import Eq, FilterParam, FilterSet, Range
from hinoki.orm import Model, field, pk
from hinoki.pagination import (
    LimitOffsetPagination,
    OffsetPage,
    OffsetParams,
    Page,
    PageNumberPagination,
    PageParams,
)
from hinoki.runtime.pipeline import Pipeline
from hinoki.runtime.servercore import build_server_core
from hinoki.schema import derive
from hinoki.testing import ASGIClient


@db.table("item")
class Item(Model):
    id: int = pk()
    name: str = field(max_length=50)
    secret_note: str = field(max_length=100, default="")
    created_at: date = field(default=date(2026, 1, 1))


class ItemSummary(Schema):
    id: int
    name: str


class ItemDetail(Schema):
    id: int
    name: str
    secret_note: str


def test_detail_schema_is_checked_at_registration() -> None:
    class UnknownDetail(Schema):
        missing: str

    with pytest.raises(RegistrationError, match="detail schema has fields"):
        crud(Item, path="/bad-detail", read=ItemSummary, detail=UnknownDetail).api()

    class Other(Model, table="crud_detail_other"):
        id: int = pk()

    @derive(Other)
    class OtherDetail(Schema):
        id: int

    with pytest.raises(RegistrationError, match="detail_schema is derived"):
        crud(Item, path="/wrong-detail", read=ItemSummary, detail=OtherDetail).api()

    @crud(Item, path="/custom-detail", read=ItemSummary, detail=UnknownDetail)
    class CustomDetail(API):
        def to_schema(self, item: Any) -> UnknownDetail:
            return UnknownDetail(missing=item.name)


class ItemFilters(FilterSet):
    extra = "ignore"
    name: Annotated[Eq[str], FilterParam(alias="q_name")]
    created_at: Annotated[
        Range[date], FilterParam(from_name="date_from", to_name="date_to")
    ]


def items_count_envelope(page: Page[Any] | OffsetPage[Any]) -> dict[str, Any]:
    return {"items": page.items, "count": page.total}


async def seed_items(db_url: str) -> None:
    opened = await db.Database.connect(db_url)
    try:
        await opened.aexecute(
            "CREATE TABLE item (id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
            "secret_note TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        for idx in range(1, 6):
            await opened.aexecute(
                "INSERT INTO item (id, name, secret_note, created_at) "
                "VALUES (?, ?, ?, ?)",
                idx,
                f"item-{idx}",
                f"secret-{idx}",
                f"2026-01-0{idx}",
            )
    finally:
        opened.close()


async def test_manual_limit_offset_and_capped_page_size(tmp_path: Path) -> None:
    db_url = f"sqlite://{tmp_path / 'manual_page.sqlite3'}"
    await seed_items(db_url)

    @http.get(
        "/offset",
        pagination=LimitOffsetPagination(
            limit=2, max_limit=3, cap_limit=True, envelope=items_count_envelope
        ),
    )
    async def list_offset(page: OffsetParams) -> OffsetPage[ItemSummary]:
        result = await Item.all().apaginate_offset(page, envelope=items_count_envelope)
        return result.map(lambda r: ItemSummary(id=r.id, name=r.name))

    @http.get(
        "/capped",
        pagination=PageNumberPagination(
            page_size=2,
            max_page_size=2,
            cap_page_size=True,
            envelope=items_count_envelope,
        ),
    )
    async def list_capped(page: PageParams) -> Page[ItemSummary]:
        result = await Item.all().apaginate(page)
        mapped = result.map(lambda r: ItemSummary(id=r.id, name=r.name))
        return Page(
            mapped.items,
            mapped.page,
            mapped.page_size,
            mapped.total,
            items_count_envelope,
        )

    app = Hinoki(include=[list_offset, list_capped], modules=[DatabaseModule(db_url)])
    async with ASGIClient(app) as client:
        r = await client.get("/offset", query="limit=100&offset=2")
        assert r.status == 200
        assert r.body == {
            "items": [
                {"id": 3, "name": "item-3"},
                {"id": 4, "name": "item-4"},
                {"id": 5, "name": "item-5"},
            ],
            "count": 5,
        }

        # page_size=500 is capped to 2 BEFORE computing offset -> page 2 starts at id 3
        r = await client.get("/capped", query="page=2&page_size=500")
        assert r.status == 200
        assert r.body == {
            "items": [
                {"id": 3, "name": "item-3"},
                {"id": 4, "name": "item-4"},
            ],
            "count": 5,
        }


async def test_crud_item_name_operation_ids_detail_filters_and_offset(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite://{tmp_path / 'crud_ext.sqlite3'}"
    await seed_items(db_url)

    resource = crud(
        Item,
        path="/items",
        read=ItemSummary,
        detail=ItemDetail,
        pagination=LimitOffsetPagination(
            limit=2, max_limit=3, envelope=items_count_envelope
        ),
        filters=ItemFilters,
        item_name="id",
        operation_ids={"list": "list_items", "retrieve": "get_item"},
    )
    app = Hinoki(
        include=[resource],
        modules=[DatabaseModule(db_url)],
        openapi_url="/openapi.json",
    )
    async with ASGIClient(app) as client:
        r = await client.get(
            "/items",
            query="date_from=2026-01-02&date_to=2026-01-04&ignored_extra=yes&limit=2&offset=1",
        )
        assert r.status == 200
        assert r.body == {
            "items": [
                {"id": 3, "name": "item-3"},
                {"id": 4, "name": "item-4"},
            ],
            "count": 3,
        }

        r = await client.get("/items", query="q_name=item-2")
        assert r.status == 200
        assert r.body == {"items": [{"id": 2, "name": "item-2"}], "count": 1}

        r = await client.get("/items/2")
        assert r.status == 200
        assert r.body == {"id": 2, "name": "item-2", "secret_note": "secret-2"}

        spec = (await client.get("/openapi.json")).body
        list_op = spec["paths"]["/items"]["get"]
        assert list_op["operationId"] == "list_items"
        envelope_schema = list_op["responses"]["200"]["content"]["application/json"][
            "schema"
        ]
        assert envelope_schema["type"] == "object"
        param_names = {p["name"] for p in list_op["parameters"]}
        assert {"limit", "offset", "q_name", "date_from", "date_to"} <= param_names

        ret_op = spec["paths"]["/items/{id}"]["get"]
        assert ret_op["operationId"] == "get_item"
        assert ret_op["parameters"][0]["name"] == "id"


async def test_crud_page_number_envelope_and_capped_offset(tmp_path: Path) -> None:
    db_url = f"sqlite://{tmp_path / 'crud_page_env.sqlite3'}"
    await seed_items(db_url)

    resource = crud(
        Item,
        path="/paged-items",
        read=ItemSummary,
        pagination=PageNumberPagination(
            page_size=2,
            max_page_size=2,
            cap_page_size=True,
            envelope=items_count_envelope,
        ),
    )
    app = Hinoki(include=[resource], modules=[DatabaseModule(db_url)])
    async with ASGIClient(app) as client:
        r = await client.get("/paged-items", query="page=2&page_size=500")
        assert r.status == 200
        assert r.body == {
            "items": [
                {"id": 3, "name": "item-3"},
                {"id": 4, "name": "item-4"},
            ],
            "count": 5,
        }


async def test_crud_lane_selection_with_and_without_envelope(tmp_path: Path) -> None:
    db_url = f"sqlite://{tmp_path / 'crud_lanes.sqlite3'}"
    await seed_items(db_url)

    plain = crud(
        Item,
        path="/plain",
        name="PlainItemCrud",
        read=ItemSummary,
        pagination=PageNumberPagination(2, 10),
    )
    paged_env = crud(
        Item,
        path="/env-page",
        name="EnvPageItemCrud",
        read=ItemSummary,
        pagination=PageNumberPagination(2, 10, envelope=items_count_envelope),
    )
    offset_env = crud(
        Item,
        path="/env-offset",
        name="EnvOffsetItemCrud",
        read=ItemSummary,
        pagination=LimitOffsetPagination(2, 10, envelope=items_count_envelope),
    )
    app = Hinoki(
        include=[plain, paged_env, offset_env],
        modules=[DatabaseModule(db_url)],
    )
    pipeline = Pipeline(app)
    build_server_core(pipeline)

    by_route = {
        (b.route.method, b.route.path): (sel, reason)
        for b, sel, reason in zip(
            pipeline.bindings,
            pipeline.crud_plan_selections,
            pipeline.crud_plan_reasons,
            strict=True,
        )
    }
    plain_sel, plain_reason = by_route[("GET", "/plain")]
    assert plain_sel is not None
    assert plain_reason == "eligible"

    env_sel, env_reason = by_route[("GET", "/env-page")]
    assert env_sel is None
    assert env_reason == "custom_route_or_access_policy"

    offset_sel, offset_reason = by_route[("GET", "/env-offset")]
    assert offset_sel is None
    assert offset_reason == "generated_route_shape_changed"

    async with ASGIClient(app) as client:
        r = await client.get("/env-page", query="page=1&page_size=2")
        assert r.status == 200
        assert r.body == {
            "items": [{"id": 1, "name": "item-1"}, {"id": 2, "name": "item-2"}],
            "count": 5,
        }


@db.table("json_box")
class JsonBox(Model):
    id: int = pk()
    extra_config: dict[str, Any] | None = None


async def test_json_column_scalar_and_composite_roundtrip(tmp_path: Path) -> None:
    db_url = f"sqlite://{tmp_path / 'json_box.sqlite3'}"
    opened = await db.Database.connect(db_url)
    try:
        await opened.aexecute(
            "CREATE TABLE json_box (id INTEGER PRIMARY KEY, extra_config TEXT)"
        )
    finally:
        opened.close()

    values: list[Any] = ["hello", 42, True, [1, "a"], {"k": "v"}, None]

    @http.post("/run-json-roundtrip")
    async def run_roundtrip() -> dict[str, bool]:
        for idx, val in enumerate(values, start=1):
            await JsonBox.acreate(id=idx, extra_config=val)
            loaded = await JsonBox.filter(id=idx).aget()
            assert loaded.extra_config == val
            assert type(loaded.extra_config) is type(val)

        row = await JsonBox.filter(id=1).aget()
        await row.aupdate_from(extra_config="updated-string")
        reloaded = await JsonBox.filter(id=1).aget()
        expected1: Any = "updated-string"
        assert reloaded.extra_config == expected1

        await JsonBox.filter(id=2).aupdate({"extra_config": "bulk-string"})
        reloaded2 = await JsonBox.filter(id=2).aget()
        expected2: Any = "bulk-string"
        assert reloaded2.extra_config == expected2
        return {"ok": True}

    app = Hinoki(include=[run_roundtrip], modules=[DatabaseModule(db_url)])
    async with ASGIClient(app) as client:
        r = await client.post("/run-json-roundtrip")
        assert r.status == 200
        assert r.body == {"ok": True}


class QueryWithFields(Schema):
    fields: str | None = None  # type: ignore[assignment]


class BodyWithFields(Schema):
    fields: list[str]  # type: ignore[assignment]


async def test_schema_field_named_fields_openapi_and_query() -> None:

    @http.get("/with-fields")
    async def get_with_fields(q: http.Query[QueryWithFields]) -> BodyWithFields:
        chosen = q.fields.split(",") if q.fields else []
        return BodyWithFields(fields=chosen)

    @http.post("/with-fields")
    async def post_with_fields(body: BodyWithFields) -> BodyWithFields:
        return body

    app = Hinoki(
        include=[get_with_fields, post_with_fields], openapi_url="/openapi.json"
    )
    spec = app.openapi()
    get_op = spec["paths"]["/with-fields"]["get"]
    assert [p["name"] for p in get_op["parameters"]] == ["fields"]
    body_schema = spec["components"]["schemas"]["BodyWithFields"]
    assert "fields" in body_schema["properties"]

    async with ASGIClient(app) as client:
        r = await client.get("/with-fields", query="fields=id,name")
        assert r.status == 200
        assert r.body == {"fields": ["id", "name"]}

        r_post = await client.post("/with-fields", json={"fields": ["a", "b"]})
        assert r_post.status == 200
        assert r_post.body == {"fields": ["a", "b"]}
