"""A ``Schema`` pagination envelope over exact items is built without the Python
validation walk, and answers the same bytes as a dictionary envelope."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from hinoki import Hinoki, Schema, http
from hinoki.pagination import ItemsPage, Page, PageNumberPagination, PageParams
from hinoki.testing import ASGIClient

STAMP = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


class Row(Schema):
    id: UUID
    name: str
    created_at: datetime


class WideRow(Row):
    secret: str = "hidden"


def rows(kind: type[Row] = Row) -> list[Row]:
    return [
        kind(id=UUID(int=n), name=f"r{n}", created_at=STAMP, **extra(kind))
        for n in (3, 1, 2)
    ]


def extra(kind: type[Row]) -> dict[str, Any]:
    return {"secret": "s"} if kind is WideRow else {}


def dict_envelope(page: Page[Any]) -> dict[str, object]:
    return {"items": page.items, "count": page.total}


def make_app(envelope: Any, kind: type[Row] = Row, bad: bool = False) -> Hinoki:
    @http.get(
        "/rows",
        pagination=PageNumberPagination(page_size=10, envelope=envelope),
    )
    async def listing(page: PageParams) -> Page[Row]:
        data: list[Any] = [*rows(kind), "not a row"] if bad else rows(kind)
        return Page.of(data, page)

    return Hinoki(include=[listing])


async def get(app: Hinoki) -> tuple[int, bytes]:
    async with ASGIClient(app) as client:
        reply = await client.get("/rows")
    return reply.status, reply.raw


async def test_the_typed_envelope_answers_the_dictionary_bytes() -> None:
    typed = await get(make_app(ItemsPage))
    plain = await get(make_app(dict_envelope))
    assert typed[0] == 200
    assert typed == plain


async def test_the_typed_envelope_skips_the_full_walk_for_exact_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = make_app(ItemsPage)
    calls: list[str] = []
    original = Schema._validate_instance.__func__  # type: ignore[attr-defined]

    def counted(cls: type[Schema], *args: Any, **kwargs: Any) -> None:
        calls.append(cls.__name__)
        original(cls, *args, **kwargs)

    monkeypatch.setattr(Schema, "_validate_instance", classmethod(counted))
    status, _ = await get(app)
    assert status == 200
    assert calls == []


async def test_a_wider_item_is_still_narrowed_to_the_declared_fields() -> None:
    typed = await get(make_app(ItemsPage, WideRow))
    plain = await get(make_app(dict_envelope, WideRow))
    assert typed == plain
    assert b"secret" not in typed[1]


async def test_an_invalid_item_is_still_refused() -> None:
    status, _ = await get(make_app(ItemsPage, bad=True))
    assert status == 500
