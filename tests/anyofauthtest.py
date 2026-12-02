"""``AnyOf``: several credentials for one action, first success wins."""

from __future__ import annotations

import pytest

from hinoki import Access, Caller, Hinoki, http
from hinoki.auth import (
    AnyOf,
    BaseAuth,
    Credentials,
    HeaderAuth,
    cookie_auth,
)
from hinoki.events import AuthRejected, Handlers
from hinoki.runtime.kiso import KisoWorker
from tests.harness import Client, Pool
from tests.kisoservertest import fetch
from tests.providers import TokenAuth


class KeyHeader(HeaderAuth[str]):
    header = "x-key"
    challenge = "ApiKey"

    def resolve(self, value: str) -> Caller[str] | None:
        return Caller("by-key", "key") if value == "good-key" else None


class SessionCookie(BaseAuth[str]):
    uses_cookie = True

    async def authenticate(self, credentials: Credentials) -> Caller[str] | None:
        if "sid=good" in credentials.headers.get("cookie", ""):
            return Caller("by-cookie", "cookie")
        return None


def build(auth: AnyOf[str], events: list[Handlers] | None = None) -> Hinoki:
    @http.get("/who", access=Access(auth))
    async def who(principal: Caller[str]) -> dict[str, str]:
        return {"id": principal.id}

    @http.post("/change", access=Access(auth))
    async def change(principal: Caller[str]) -> dict[str, str]:
        return {"id": principal.id}

    return Hinoki(include=[who, change], events=events)


async def who_id(client: Client, headers: dict[str, str]) -> dict[str, object]:
    reply = await client.request("GET", "/who", headers=headers)
    assert reply.status == 200
    return dict(reply.body)


def chain(**options: object) -> AnyOf[str]:
    return AnyOf(KeyHeader(), TokenAuth(), SessionCookie(), **options)  # type: ignore[arg-type]


async def test_the_first_provider_that_authenticates_wins(pool: Pool) -> None:
    client = await pool.start(build(chain()))
    both = {"x-key": "good-key", "cookie": "sid=good"}
    assert (await who_id(client, both)) == {"id": "by-key"}
    bearer = {"authorization": "Bearer editor-token"}
    assert (await who_id(client, bearer)) == {"id": "u-editor"}
    cookie = {"cookie": "sid=good"}
    assert (await who_id(client, cookie)) == {"id": "by-cookie"}


async def test_no_credentials_is_one_401_with_one_challenge(pool: Pool) -> None:
    client = await pool.start(build(chain()))
    reply = await client.request("GET", "/who")
    assert reply.status == 401
    assert reply.headers["www-authenticate"] == "ApiKey"
    explicit = await pool.start(build(chain(challenge="Bearer")))
    reply = await explicit.request("GET", "/who")
    assert reply.status == 401 and reply.headers["www-authenticate"] == "Bearer"


async def test_no_challenge_when_no_provider_has_one(pool: Pool) -> None:
    client = await pool.start(build(AnyOf(SessionCookie())))
    reply = await client.request("GET", "/who")
    assert reply.status == 401 and "www-authenticate" not in reply.headers


async def test_an_invalid_credential_stops_the_chain(pool: Pool) -> None:
    client = await pool.start(build(chain()))
    headers = {"x-key": "wrong", "cookie": "sid=good"}
    reply = await client.request("GET", "/who", headers=headers)
    assert reply.status == 401
    assert reply.headers["www-authenticate"] == "ApiKey"


async def test_on_invalid_continue_lets_a_later_provider_win(pool: Pool) -> None:
    client = await pool.start(build(chain(on_invalid="continue")))
    headers = {"x-key": "wrong", "cookie": "sid=good"}
    assert (await who_id(client, headers)) == {"id": "by-cookie"}
    # Still refused when no provider accepts.
    refused = await client.request("GET", "/who", headers={"x-key": "wrong"})
    assert refused.status == 401


async def test_permissions_are_checked_after_the_winning_provider(pool: Pool) -> None:
    @http.get("/edit", access=Access(chain(), permissions=["posts:write"]))
    async def edit(principal: Caller[str]) -> dict[str, str]:
        return {"id": principal.id}

    client = await pool.start(Hinoki(include=[edit]))
    reader = {"authorization": "Bearer reader-token"}
    assert (await client.request("GET", "/edit", headers=reader)).status == 403
    editor = {"authorization": "Bearer editor-token"}
    assert (await client.request("GET", "/edit", headers=editor)).status == 200


async def test_the_auth_rejected_event_says_missing_once_or_invalid(pool: Pool) -> None:
    seen: list[str] = []
    watching = Handlers()

    @watching.after_commit(AuthRejected)
    async def rejected(event: AuthRejected) -> None:
        seen.append(event.reason)

    client = await pool.start(build(chain(), [watching]))
    await client.request("GET", "/who")
    await client.request("GET", "/who", headers={"x-key": "wrong"})
    assert seen == ["missing", "invalid"]


def test_construction_is_bounded_and_typed() -> None:
    with pytest.raises(TypeError):
        AnyOf()
    with pytest.raises(TypeError):
        AnyOf(object())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="at most"):
        AnyOf(*[KeyHeader() for _ in range(9)])
    with pytest.raises(ValueError, match="on_invalid"):
        AnyOf(KeyHeader(), on_invalid="skip")  # type: ignore[arg-type]
    assert isinstance(AnyOf(KeyHeader()), BaseAuth)


def test_composition_is_seen_by_the_cookie_and_session_walk() -> None:
    assert cookie_auth(chain())
    assert not cookie_auth(AnyOf(KeyHeader(), TokenAuth()))
    assert cookie_auth(AnyOf(KeyHeader(), AnyOf(SessionCookie())))


async def test_a_cookie_member_keeps_the_origin_check_for_unsafe_methods(
    pool: Pool,
) -> None:
    client = await pool.start(build(chain()))
    refused = await client.request("POST", "/change", headers={"cookie": "sid=good"})
    assert refused.status == 403
    allowed = {"cookie": "sid=good", "sec-fetch-site": "same-origin"}
    assert (await client.request("POST", "/change", headers=allowed)).status == 200
    # A header credential from a non-browser client needs no cookie.
    assert (
        await client.request("POST", "/change", headers={"x-key": "good-key"})
    ).status == 200


async def test_kiso_matches_the_asgi_answers() -> None:
    worker = KisoWorker(build(chain()), "127.0.0.1", 0)
    port = await worker.start()
    try:
        missing = await fetch(port, "GET", "/who")
        assert missing.status == 401 and missing.header("www-authenticate") == "ApiKey"
        key = await fetch(port, "GET", "/who", "x-key: good-key\r\n")
        assert key.status == 200 and key.json() == {"id": "by-key"}
        bad = await fetch(port, "GET", "/who", "x-key: nope\r\ncookie: sid=good\r\n")
        assert bad.status == 401
        cookie = await fetch(port, "POST", "/change", "cookie: sid=good\r\n")
        assert cookie.status == 403
    finally:
        await worker.stop()


def test_openapi_lists_each_provider_as_an_alternative() -> None:
    document = build(chain()).openapi()
    schemes = document["components"]["securitySchemes"]
    security = document["paths"]["/who"]["get"]["security"]
    assert len(security) == 2  # KeyHeader and TokenAuth; the cookie has no scheme
    names = {next(iter(item)) for item in security}
    assert names <= set(schemes)
    assert {schemes[n]["type"] for n in names} == {"apiKey", "http"}
    assert document["paths"]["/who"]["get"]["responses"]["401"]
    assert "403" not in document["paths"]["/who"]["get"]["responses"]


@pytest.mark.parametrize("kind", [list, tuple])
async def test_a_list_of_providers_is_any_of_with_the_defaults(
    pool: Pool, kind: type[list[object]] | type[tuple[object, ...]]
) -> None:
    access = Access(kind((KeyHeader(), SessionCookie())), permissions=())

    @http.get("/who", access=access)
    async def who(principal: Caller[str]) -> dict[str, str]:
        return {"id": principal.id}

    assert isinstance(access.auth, AnyOf)
    assert access.auth.on_invalid == "stop"
    client = await pool.start(Hinoki(include=[who]))
    both = {"x-key": "good-key", "cookie": "sid=good"}
    assert (await who_id(client, both)) == {"id": "by-key"}
    assert (await who_id(client, {"cookie": "sid=good"})) == {"id": "by-cookie"}
    reply = await client.request("GET", "/who")
    assert reply.status == 401 and reply.headers["www-authenticate"] == "ApiKey"


@pytest.mark.parametrize(
    ("providers", "error"),
    [([], TypeError), ([object()], TypeError), ([KeyHeader()] * 9, ValueError)],
)
def test_an_unusable_list_of_providers_is_refused(
    providers: list[object], error: type[Exception]
) -> None:
    with pytest.raises(error, match="AnyOf"):
        Access(providers)
