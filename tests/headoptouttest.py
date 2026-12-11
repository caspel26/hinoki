"""``head=False`` and ``implicit_head=False``: a ``GET`` action whose handler must
not run for ``HEAD`` answers it 405, on Kiso, ASGI and WSGI."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from hinoki import API, Hinoki, RouteGroup, http
from hinoki.http import Request
from tests.hostexempttest import SERVERS, STARTERS, Answer, Send

HOST = "t"
RUNS: list[str] = []


@http.get("/redeem/{code}", head=False)
async def redeem(code: str) -> dict[str, str]:
    RUNS.append(code)
    return {"code": code}


# ``Request`` keeps this one on the Python lane of Kiso.
@http.get("/consume", head=False)
async def consume(request: Request) -> dict[str, str]:
    RUNS.append(request.path)
    return {}


@http.delete("/redeem/{code}")
async def revoke(code: str) -> dict[str, str]:
    return {"code": code}


@http.get("/read")
async def read() -> dict[str, str]:
    return {}


# A literal route beside an overlapping parameter route that does answer HEAD.
@http.get("/items/once", head=False)
async def once() -> dict[str, str]:
    RUNS.append("once")
    return {}


@http.get("/items/{item}")
async def item_of(item: str) -> dict[str, str]:
    RUNS.append(item)
    return {}


tokens = RouteGroup("/tokens", head=False)


@tokens.get("/spend")
async def spend() -> dict[str, str]:
    RUNS.append("spend")
    return {}


@tokens.get("/peek", head=True)
async def peek() -> dict[str, str]:
    return {}


@tokens.post("/issue")
async def issue() -> dict[str, str]:
    return {}


class States(API, path="/states", head=False):
    @http.get("/take")
    async def take(self) -> dict[str, str]:
        RUNS.append("take")
        return {}

    @http.get("/show", head=True)
    async def show(self) -> dict[str, str]:
        return {}


class LoginStates(States, path="/logins"):
    pass


@pytest.fixture(autouse=True)
def forget_runs() -> None:
    RUNS.clear()


def route_app() -> Hinoki:
    return Hinoki(
        include=[
            redeem,
            consume,
            revoke,
            read,
            once,
            item_of,
            tokens,
            States,
            LoginStates,
        ]
    )


@pytest.fixture(params=SERVERS)
async def server(request: pytest.FixtureRequest) -> AsyncIterator[Send]:
    async with STARTERS[request.param](route_app()) as send:
        yield send


async def head(send: Send, path: str) -> Answer:
    return await send("HEAD", path, HOST)


@pytest.mark.parametrize(
    "path",
    [
        "/redeem/abc",
        "/consume",
        "/items/once",
        "/tokens/spend",
        "/states/take",
        "/logins/take",
    ],
)
async def test_head_on_an_opted_out_action_is_405_and_runs_nothing(
    server: Send, path: str
) -> None:
    reply = await head(server, path)
    assert (reply.status, reply.body) == (405, b"")
    assert "HEAD" not in reply.headers["allow"]
    assert "GET" in reply.headers["allow"]
    assert RUNS == []


async def test_get_still_runs_the_opted_out_action(server: Send) -> None:
    assert (await server("GET", "/redeem/abc", HOST)).status == 200
    assert RUNS == ["abc"]


@pytest.mark.parametrize(
    "path", ["/read", "/items/other", "/tokens/peek", "/states/show", "/logins/show"]
)
async def test_head_is_still_answered_elsewhere(server: Send, path: str) -> None:
    assert (await head(server, path)).status == 200


@pytest.mark.parametrize(
    ("path", "allow"),
    [("/redeem/abc", "DELETE, GET"), ("/read", "GET, HEAD")],
)
async def test_a_wrong_method_advertises_head_only_where_it_is_answered(
    server: Send, path: str, allow: str
) -> None:
    reply = await server("PUT", path, HOST)
    assert (reply.status, reply.headers["allow"]) == (405, allow)


@pytest.mark.parametrize("kind", SERVERS)
async def test_the_application_turns_head_off_unless_an_action_asks_for_it(
    kind: str,
) -> None:
    app = Hinoki(include=[read, item_of, tokens_app_group()], implicit_head=False)
    async with STARTERS[kind](app) as send:
        for path in ("/read", "/items/a", "/g/default"):
            reply = await head(send, path)
            assert (reply.status, reply.headers["allow"]) == (405, "GET")
        assert (await head(send, "/g/wanted")).status == 200
        assert (await send("GET", "/read", HOST)).status == 200
    assert RUNS == []


def tokens_app_group() -> RouteGroup:
    """A group that says nothing about ``head`` (a group is included only once)."""
    group = RouteGroup("/g")

    @group.get("/default")
    async def by_default() -> dict[str, str]:
        RUNS.append("default")
        return {}

    @group.get("/wanted", head=True)
    async def wanted() -> dict[str, str]:
        return {}

    return group


def test_resolve_follows_the_option() -> None:
    app = route_app()
    assert app.resolve("HEAD", "/redeem/abc") is None
    assert app.resolve("HEAD", "/read") is not None


def test_head_is_only_for_get_actions() -> None:
    group = RouteGroup("/x")
    with pytest.raises(ValueError, match="only for GET"):
        group.post("/y", head=False)


def test_head_takes_a_boolean() -> None:
    async def plain() -> None:
        return None

    with pytest.raises(ValueError, match="True or False"):
        http.get("/y", head="no")(plain)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="True or False"):
        Hinoki(implicit_head="no")  # type: ignore[arg-type]
