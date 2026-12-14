"""``coerce=Coerce.LAX`` lets offset pagination read the integers a lax
``Schema`` reads; the strict default is unchanged."""

from __future__ import annotations

from pathlib import Path

import pytest

from hinoki import Hinoki, Schema, crud
from hinoki.db import Database, DatabaseModule
from hinoki.errors import ValidationError
from hinoki.http.clients import HTTPClient
from hinoki.orm import Model, field
from hinoki.pagination import LimitOffsetPagination, PageNumberPagination
from hinoki.runtime.kiso import KisoWorker
from hinoki.schema import Coerce

LAX_PAGES = PageNumberPagination(coerce=Coerce.LAX)
LAX_SLICES = LimitOffsetPagination(coerce=Coerce.LAX)


@pytest.mark.parametrize("raw", [" 2 ", "+2", "002", "2"])
def test_lax_pagination_reads_a_padded_integer(raw: str) -> None:
    page = LAX_PAGES.parse({"page": [raw], "page_size": [raw]})
    slice_ = LAX_SLICES.parse({"limit": [raw], "offset": [raw]})

    assert (page.page, page.page_size) == (2, 2)
    assert (slice_.limit, slice_.offset) == (2, 2)


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("2.0", "type"),
        ("two", "type"),
        ("", "type"),
        (" " * 100 + "2", "type"),
        (" -1 ", "ge"),
        (" 101 ", "le"),
        ("9" * 40, "le"),
    ],
)
def test_lax_pagination_keeps_its_bounds(raw: str, code: str) -> None:
    with pytest.raises(ValidationError) as refused:
        LAX_SLICES.parse({"limit": [raw]})

    assert [problem.code for problem in refused.value.details] == [code]


def test_a_repeated_value_is_still_refused() -> None:
    with pytest.raises(ValidationError) as page_err:
        PageNumberPagination().parse({"page": ["1", "2"]})
    assert [(d.path, d.code) for d in page_err.value.details] == [("page", "duplicate")]

    with pytest.raises(ValidationError) as lax_page_err:
        LAX_PAGES.parse({"page": ["1", "2"]})
    assert [(d.path, d.code) for d in lax_page_err.value.details] == [
        ("page", "duplicate")
    ]

    with pytest.raises(ValidationError) as slice_err:
        LimitOffsetPagination().parse({"limit": ["1", "2"], "offset": ["0", "1"]})
    assert [(d.path, d.code) for d in slice_err.value.details] == [
        ("limit", "duplicate"),
        ("offset", "duplicate"),
    ]


@pytest.mark.parametrize("strategy", [PageNumberPagination, LimitOffsetPagination])
def test_the_default_stays_strict(
    strategy: type[PageNumberPagination] | type[LimitOffsetPagination],
) -> None:
    name = strategy.names[0]
    with pytest.raises(ValidationError):
        strategy().parse({name: [" 2 "]})


def test_resolving_the_defaults_keeps_the_choice() -> None:
    assert LAX_PAGES.resolved(5, 50).coerce is Coerce.LAX
    assert LAX_SLICES.resolved(5, 50).coerce is Coerce.LAX


def test_the_choice_must_be_a_member() -> None:
    with pytest.raises(TypeError, match="coerce"):
        PageNumberPagination(coerce="lax")  # type: ignore[arg-type]


class Parcel(Model, table="pc_parcel"):
    id: int = field(primary_key=True)


class ParcelOut(Schema):
    id: int


async def test_a_generated_list_reads_padded_integers_on_kiso(tmp_path: Path) -> None:
    url = f"sqlite://{tmp_path}/p.sqlite3"
    database = await Database.connect(url)
    await database.aexecute("CREATE TABLE pc_parcel (id INTEGER PRIMARY KEY)")
    await database.aexecute("INSERT INTO pc_parcel VALUES (1), (2), (3)")
    database.close()
    resource = crud(Parcel, path="/parcels", read=ParcelOut, pagination=LAX_PAGES)
    app = Hinoki(include=[resource], modules=[DatabaseModule(url)])
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=True)
    port = await worker.start()
    try:
        async with HTTPClient(allow_private_addresses=True) as client:
            base = f"http://127.0.0.1:{port}/parcels"
            plain = await client.aget(f"{base}?page=2&page_size=2")
            padded = await client.aget(f"{base}?page=%202%20&page_size=%2B2")
    finally:
        await worker.stop()

    assert (plain.status, padded.status) == (200, 200)
    assert plain.json() == padded.json()
