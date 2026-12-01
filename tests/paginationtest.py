from typing import Any

import pytest

from hinoki import Hinoki, http
from hinoki.errors import RegistrationError, ValidationError
from hinoki.pagination import Page, PageNumberPagination, PageParams
from hinoki.schema import Schema, encode
from hinoki.settings import AppSettings, SettingsError
from hinoki.testing import ASGIClient

strategy = PageNumberPagination(page_size=2, max_page_size=5)


def parse(**query: str) -> PageParams:
    return strategy.parse({k: [v] for k, v in query.items()})


def codes(**query: str) -> dict[str, str]:
    with pytest.raises(ValidationError) as info:
        parse(**query)
    return {d.path: d.code for d in info.value.details}


def test_defaults_and_offsets() -> None:
    params = parse()
    assert (params.page, params.page_size, params.offset) == (1, 2, 0)
    assert parse(page="3", page_size="4").offset == 8


class PublicItem(Schema):
    id: int


class PrivateItem(PublicItem):
    secret: str


class ItemEnvelope(Schema):
    items: list[PublicItem]
    count: int


def item_envelope(page: Page[Any]) -> ItemEnvelope:
    return ItemEnvelope(items=page.items, count=page.total)


async def test_page_envelopes_receive_typed_items_then_narrow_to_their_schema() -> None:
    @http.get(
        "/enveloped",
        pagination=PageNumberPagination(10, 20, envelope=item_envelope),
    )
    async def enveloped(page: PageParams) -> Page[PublicItem]:
        return Page(
            [PrivateItem(id=1, secret="hidden")],  # noqa: S106 - synthetic field
            page.page,
            page.page_size,
            1,
        )

    app = Hinoki(include=[enveloped], openapi_url="/openapi.json")
    async with ASGIClient(app) as client:
        response = await client.get("/enveloped")
        assert response.status == 200
        assert response.body == {"items": [{"id": 1}], "count": 1}
        schema = (await client.get("/openapi.json")).body["paths"]["/enveloped"]["get"][
            "responses"
        ]["200"]["content"]["application/json"]["schema"]
        assert schema["$ref"].endswith("/ItemEnvelope")


async def test_dict_page_envelope_narrows_items_before_serialization() -> None:
    def dict_envelope(page: Page[Any]) -> dict[str, Any]:
        return {"items": page.items, "count": page.total}

    @http.get(
        "/dict-enveloped",
        pagination=PageNumberPagination(10, 20, envelope=dict_envelope),
    )
    async def enveloped(page: PageParams) -> Page[PublicItem]:
        return Page(
            [PrivateItem(id=1, secret="hidden")],  # noqa: S106 - synthetic field
            page.page,
            page.page_size,
            1,
        )

    app = Hinoki(include=[enveloped])
    async with ASGIClient(app) as client:
        response = await client.get("/dict-enveloped")
        assert response.status == 200
        assert response.body == {"items": [{"id": 1}], "count": 1}


def test_page_envelope_rejects_union_handler_and_empty_envelope_contracts() -> None:
    strategy_with_envelope = PageNumberPagination(10, 20, envelope=item_envelope)

    @http.get("/optional-page", pagination=strategy_with_envelope)
    async def optional_page(page: PageParams) -> Page[PublicItem] | None:
        return None

    with pytest.raises(RegistrationError, match="direct Page"):
        Hinoki(include=[optional_page])

    def empty_envelope(page: Page[Any]) -> None:
        del page

    @http.get(
        "/empty-envelope",
        pagination=PageNumberPagination(10, 20, envelope=empty_envelope),
    )
    async def ordinary_page(page: PageParams) -> Page[PublicItem]:
        return Page([], page.page, page.page_size, 0)

    with pytest.raises(RegistrationError, match="must return a response value"):
        Hinoki(include=[ordinary_page])


@pytest.mark.parametrize("value", ["0", "-1"])
def test_below_minimum_numbers_are_rejected(value: str) -> None:
    assert codes(page=value) == {"page": "ge"}


@pytest.mark.parametrize("value", ["x", "1.5", " 2", "٣", ""])
def test_invalid_numbers_are_rejected(value: str) -> None:
    assert codes(page=value) == {"page": "type"}


def test_page_size_is_bounded_and_all_errors_are_reported() -> None:
    assert codes(page_size="6") == {"page_size": "le"}
    assert codes(page="0", page_size="9") == {"page": "ge", "page_size": "le"}


def test_repeated_parameters_are_rejected() -> None:
    with pytest.raises(ValidationError):
        strategy.parse({"page": ["1", "2"]})


def test_slicing_totals_and_page_count() -> None:
    rows = list(range(5))
    first = Page.of(rows, parse())
    assert (first.items, first.total, first.pages) == ([0, 1], 5, 3)
    assert Page.of(rows, parse(page="3")).items == [4]


def test_empty_collection_and_pages_past_the_end() -> None:
    empty: Page[int] = Page.of([], parse())
    assert (empty.items, empty.total, empty.pages) == ([], 0, 0)
    assert Page.of([1, 2], parse(page="9")).items == []


def test_map_converts_items_and_keeps_totals() -> None:
    mapped = Page.of([1, 2, 3], parse()).map(str)
    assert (mapped.items, mapped.total) == (["1", "2"], 3)


def test_encode_renders_the_page_contract() -> None:
    dumped = encode(Page.of(["a", "b", "c"], parse(page="2")))
    assert dumped == {
        "items": ["c"],
        "page": 2,
        "page_size": 2,
        "total": 3,
        "pages": 2,
    }


def test_strategy_rejects_inconsistent_limits() -> None:
    with pytest.raises(ValueError, match="page_size"):
        PageNumberPagination(page_size=10, max_page_size=5)


def app_with(env: dict[str, str], strategy: PageNumberPagination) -> Hinoki:
    @http.get("/items", pagination=strategy)
    def items(page: PageParams) -> Page[int]:
        return Page.of(list(range(300)), page)

    app = Hinoki(settings=AppSettings.load(prefix="T_", env=env))
    app.include(items)
    return app


def test_settings_supply_the_sizes_an_action_leaves_out() -> None:
    app = app_with(
        {"T_PAGINATION__PAGE_SIZE": "25", "T_PAGINATION__MAX_PAGE_SIZE": "200"},
        PageNumberPagination(),
    )
    assert app.routes[0].pagination == PageNumberPagination(25, 200)
    assert app.routes[0].pagination.sizes() == (25, 200)


def test_a_size_on_the_action_beats_the_settings_and_each_size_resolves_alone() -> None:
    env = {"T_PAGINATION__PAGE_SIZE": "25", "T_PAGINATION__MAX_PAGE_SIZE": "200"}
    assert app_with(env, PageNumberPagination(page_size=10)).routes[
        0
    ].pagination == PageNumberPagination(10, 200)
    assert app_with(env, PageNumberPagination(10, 50)).routes[
        0
    ].pagination == PageNumberPagination(10, 50)


def test_without_settings_the_framework_defaults_apply() -> None:
    app = Hinoki()

    @http.get("/n", pagination=PageNumberPagination())
    def n(page: PageParams) -> Page[int]:
        return Page.of([], page)

    app.include(n)
    assert app.routes[0].pagination == PageNumberPagination(20, 100)


def test_an_action_that_does_not_fit_the_settings_fails_when_included() -> None:
    with pytest.raises(RegistrationError, match=r"items.*page_size"):
        app_with(
            {"T_PAGINATION__PAGE_SIZE": "25"}, PageNumberPagination(max_page_size=10)
        )
    with pytest.raises(SettingsError):
        AppSettings.load(
            prefix="T_",
            env={
                "T_PAGINATION__PAGE_SIZE": "500",
                "T_PAGINATION__MAX_PAGE_SIZE": "100",
            },
        )


def test_openapi_shows_the_resolved_sizes() -> None:
    app = app_with({"T_PAGINATION__PAGE_SIZE": "25"}, PageNumberPagination())
    parameters = app.openapi()["paths"]["/items"]["get"]["parameters"]
    size = next(p for p in parameters if p["name"] == "page_size")["schema"]
    assert (size["default"], size["maximum"]) == (25, 100)


def test_a_huge_page_number_is_a_validation_error_not_a_crash() -> None:
    for huge in ("9" * 5000, "9" * 19, str(10**30), "1000000001"):
        with pytest.raises(ValidationError) as info:
            strategy.parse({"page": [huge]})
        assert {d.path: d.code for d in info.value.details} == {"page": "le"}
    assert strategy.parse({"page": ["1000000000"]}).page == 1_000_000_000
