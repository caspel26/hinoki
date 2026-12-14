"""``query_coerce=Coerce.LAX`` reads bare scalar query parameters the way a lax
``Schema`` reads its fields, on the action, its group or class, or the
application; the default stays strict, on the asyncio path and on Kiso alike."""

from typing import Annotated, Any
from uuid import UUID

import pytest

from hinoki import Hinoki, http
from hinoki.api import API
from hinoki.routing import RouteGroup
from hinoki.runtime.laneplan import decide_lanes
from hinoki.runtime.pipeline import Pipeline
from hinoki.schema import Coerce, Field
from tests.inputerrorstest import call

LANES = ["asgi", "kiso"]
HEX = "12345678123456781234567812345678"


@http.get("/lax", query_coerce=Coerce.LAX)
async def lax(
    n: int = 0,
    flag: bool | None = None,
    ratio: float = 0.0,
    key: UUID | None = None,
    least: Annotated[int, Field(ge=1)] = 1,
    word: str = "",
) -> dict[str, Any]:
    return {
        "word": word,
        "n": n,
        "flag": flag,
        "ratio": ratio,
        "key": None if key is None else str(key),
        "least": least,
    }


@http.get("/strict")
async def strict(n: int = 0, flag: bool | None = None) -> dict[str, Any]:
    return {"n": n, "flag": flag}


group = RouteGroup("/g", query_coerce=Coerce.LAX)


@group.get("/")
async def grouped(n: int = 0) -> dict[str, int]:
    return {"n": n}


@group.get("/own", query_coerce=Coerce.STRICT)
async def own(n: int = 0) -> dict[str, int]:
    return {"n": n}


class Things(API, path="/things", query_coerce=Coerce.LAX):
    @http.get("/")
    async def listing(self, n: int = 0) -> dict[str, int]:
        return {"n": n}


@http.get("/app")
async def app_wide(n: int = 0) -> dict[str, int]:
    return {"n": n}


def make_app(query_coerce: Coerce | None = None) -> Hinoki:
    return Hinoki(
        include=[lax, strict, group, Things, app_wide], query_coerce=query_coerce
    )


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize(
    ("query", "field", "value"),
    [
        ("n=%205%20", "n", 5),
        ("n=%2B5", "n", 5),
        ("n=-5", "n", -5),
        ("flag=TRUE", "flag", True),
        ("flag=yes", "flag", True),
        ("flag=Off", "flag", False),
        ("flag=1", "flag", True),
        ("flag=%20n%20", "flag", False),
        ("flag=T", "flag", True),
        ("ratio=%201.5%20", "ratio", 1.5),
        ("ratio=%2B1e3", "ratio", 1000.0),
        (f"key={HEX}", "key", "12345678-1234-5678-1234-567812345678"),
        (f"key=%7B{UUID(HEX)}%7D", "key", str(UUID(HEX))),
        (f"key=urn:uuid:{str(UUID(HEX)).upper()}", "key", str(UUID(HEX))),
        ("least=%2B2", "least", 2),
        ("word=%20TRUE%20", "word", " TRUE "),
    ],
)
async def test_lax_reads_loose_spellings(
    lane: str, query: str, field: str, value: object
) -> None:
    status, body, _ = await call(make_app(), lane, "GET", f"/lax?{query}")
    assert (status, body[field]) == (200, value)


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize(
    ("query", "code"),
    [
        ("n=5.0", "type"),
        ("n=1_000", "type"),
        ("n=0x1", "type"),
        ("flag=maybe", "type"),
        ("flag=2", "type"),
        ("n=", "type"),
        ("ratio=nan", "type"),
        ("ratio=inf", "type"),
        ("least=%200", "ge"),
        ("n=" + "%20" * 130 + "5", "type"),
    ],
)
async def test_lax_still_refuses_what_it_cannot_read(
    lane: str, query: str, code: str
) -> None:
    status, body, _ = await call(make_app(), lane, "GET", f"/lax?{query}")
    assert (status, body["details"][0]["code"]) == (422, code)


@pytest.mark.parametrize("lane", LANES)
async def test_the_default_stays_strict(lane: str) -> None:
    for query in ("n=%2B5", "flag=TRUE"):
        status, body, _ = await call(make_app(), lane, "GET", f"/strict?{query}")
        assert (status, body["details"][0]["code"]) == (422, "type")


@pytest.mark.parametrize("lane", LANES)
async def test_the_nearest_scope_wins(lane: str) -> None:
    app = make_app()
    assert (await call(app, lane, "GET", "/g?n=%2B5"))[1] == {"n": 5}
    assert (await call(app, lane, "GET", "/things?n=%2B5"))[1] == {"n": 5}
    assert (await call(app, lane, "GET", "/g/own?n=%2B5"))[0] == 422
    assert (await call(app, lane, "GET", "/app?n=%2B5"))[0] == 422
    wide = make_app(Coerce.LAX)
    assert (await call(wide, lane, "GET", "/app?n=%2B5"))[1] == {"n": 5}
    assert (await call(wide, lane, "GET", "/g/own?n=%2B5"))[0] == 422


def test_query_coerce_takes_a_coerce_member() -> None:
    async def handler(n: int = 0) -> dict[str, int]:
        return {"n": n}

    with pytest.raises(TypeError):
        http.get("/x", query_coerce="lax")(handler)  # type: ignore[arg-type]


def test_a_lax_route_names_its_python_lane() -> None:
    pipeline = Pipeline(Hinoki(include=[lax, strict]))
    found = decide_lanes(pipeline, native_dispatch=True)
    reasons = {b.route.path: d for b, d in zip(pipeline.bindings, found, strict=True)}
    assert "lax_query_parameter" in {b.code for b in reasons["/lax"].blockers}
    assert reasons["/strict"].lane == "native"
