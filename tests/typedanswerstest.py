"""``responses=`` with ``http.Answer``: one action answers several statuses with
typed bodies and headers of their own, checked like any result and documented
in the OpenAPI document, on the asyncio path and on Kiso alike."""

import pytest

from hinoki import Hinoki, http
from hinoki.errors import RegistrationError
from hinoki.http import ResponseSpec
from hinoki.schema import Schema
from tests.inputerrorstest import LANES, call


class Ready(Schema):
    status: str


class Item(Schema):
    name: str


class Missing(Schema):
    reason: str


CACHE = {"Cache-Control": "How long the answer may be cached."}


@http.get("/ready", responses={503: Ready})
async def ready(up: bool = True) -> Ready | http.Answer:
    if up:
        return Ready(status="ok")
    return http.Answer(Ready(status="down"), status=503)


@http.get(
    "/items/{n}",
    responses={
        200: ResponseSpec(headers=CACHE),
        404: ResponseSpec(Missing, headers=CACHE, description="No such item"),
    },
)
async def item(n: int) -> Item | http.Answer:
    cache = [("cache-control", "max-age=60")]
    if n == 1:
        return http.Answer(Item(name="one"), headers=cache)
    return http.Answer(Missing(reason="gone"), status=404, headers=cache)


@http.get("/wrong/{case}", responses={404: Missing, 410: None})
async def wrong(case: str) -> Item | http.Answer:
    if case == "undeclared":
        return http.Answer(Missing(reason="x"), status=409)
    if case == "body":
        return http.Answer(Item(name="x"), status=404)
    if case == "bodyless":
        return http.Answer(Missing(reason="x"), status=410)
    return http.Answer(status=410)


@http.get("/unnamed")
async def unnamed() -> Item:
    return http.Answer(Item(name="x"), status=200)  # type: ignore[return-value]


def make_app() -> Hinoki:
    return Hinoki(include=[ready, item, wrong, unnamed])


@pytest.mark.parametrize("lane", LANES)
async def test_a_readiness_probe_answers_200_or_503(lane: str) -> None:
    app = make_app()
    assert (await call(app, lane, "GET", "/ready"))[:2] == (200, {"status": "ok"})
    down = await call(app, lane, "GET", "/ready?up=false")
    assert down[:2] == (503, {"status": "down"})


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize(
    ("n", "status", "body"), [(1, 200, {"name": "one"}), (2, 404, {"reason": "gone"})]
)
async def test_each_status_carries_its_body_and_headers(
    lane: str, n: int, status: int, body: dict[str, str]
) -> None:
    got, payload, headers = await call(make_app(), lane, "GET", f"/items/{n}")
    assert (got, payload) == (status, body)
    assert headers["cache-control"] == "max-age=60"


@pytest.mark.parametrize("lane", LANES)
async def test_a_declared_status_without_a_body_is_empty(lane: str) -> None:
    status, body, _ = await call(make_app(), lane, "GET", "/wrong/empty")
    assert (status, body) == (410, None)


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("case", ["undeclared", "body", "bodyless"])
async def test_a_reply_outside_the_contract_is_a_server_error(
    lane: str, case: str
) -> None:
    status, body, _ = await call(make_app(), lane, "GET", f"/wrong/{case}")
    assert status == 500
    assert body["error"] == "internal_error"


@pytest.mark.parametrize("lane", LANES)
async def test_a_reply_the_annotation_does_not_name_is_refused(lane: str) -> None:
    assert (await call(make_app(), lane, "GET", "/unnamed"))[0] == 500


def test_responses_need_a_reply_arm() -> None:
    @http.get("/r", responses={404: Missing})
    async def bare() -> Item:
        return Item(name="x")

    with pytest.raises(RegistrationError, match=r"http\.Answer"):
        Hinoki(include=[bare]).openapi()


@pytest.mark.parametrize(
    "responses",
    [{200: Missing}, {204: Missing}, {"404": Missing}, {700: None}, {404: int}],
)
def test_responses_refuse_a_bad_declaration(responses: object) -> None:
    with pytest.raises((ValueError, TypeError)):

        @http.get("/r", responses=responses)  # type: ignore[arg-type]
        async def bad() -> Item | http.Answer:
            return Item(name="x")


def test_openapi_documents_every_status() -> None:
    paths = make_app().openapi()["paths"]
    answers = paths["/items/{n}"]["get"]["responses"]
    assert set(answers["200"]["headers"]) == {"Cache-Control"}
    assert answers["404"]["description"] == "No such item"
    assert answers["404"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Missing"
    }
    assert answers["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Item"
    }
    probe = paths["/ready"]["get"]["responses"]
    assert probe["503"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Ready"
    }
    assert "content" not in paths["/wrong/{case}"]["get"]["responses"]["410"]


@pytest.mark.parametrize("name", ["content-type", "Content-Type"])
def test_an_answer_leaves_content_type_to_the_renderer(name: str) -> None:
    with pytest.raises(ValueError, match="Content-Type"):
        http.Answer(Item(name="x"), headers=[(name, "text/plain")])
    with pytest.raises(ValueError, match="Content-Type"):
        ResponseSpec(Missing, headers={name: "The media type."})


@http.get("/late")
async def late() -> Item | http.Answer:
    answer = http.Answer(Item(name="x"))
    answer.headers.append((b"content-type", b"text/plain"))
    return answer


@pytest.mark.parametrize("lane", LANES)
async def test_a_content_type_added_later_is_a_server_error(lane: str) -> None:
    status, _, headers = await call(Hinoki(include=[late]), lane, "GET", "/late")
    assert status == 500
    assert headers["content-type"] == "application/json"
