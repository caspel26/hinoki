"""Keys resolved per token: JWKS sources, their cache and ``keys_for``.

Nothing leaves the process: the identity provider is ``HTTPClient.fake`` or a
server on the loopback interface. Tokens are Ed25519, which Hinoki can sign.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import gc
import json
import logging
import math
from collections.abc import AsyncIterator, Sequence
from typing import Any, ClassVar, Unpack

import pytest

from hinoki import Access, Caller, Hinoki, core, http
from hinoki.auth import Credentials
from hinoki.crypto import (
    ClaimsJWTAuth,
    JWKSCache,
    JWKSSource,
    JWTAuth,
    JWTKey,
    KeySet,
    KeysUnavailable,
    UnverifiedToken,
    _Fetch,
)
from hinoki.errors import APIError
from hinoki.events import AuthRejected, Handlers
from hinoki.http.clients import (
    TLS,
    ClientResponse,
    ClientsModule,
    FakeReply,
    HTTPClient,
    RecordedCall,
    RequestOptions,
    Timeouts,
)
from hinoki.runtime.crudplan import claims_access_is_plain
from hinoki.runtime.kiso import KisoWorker
from hinoki.runtime.nativelane import lane_refusal
from hinoki.settings import AppSettings, LifecycleSettings
from tests.harness import Pool
from tests.kisoservertest import fetch, record_lanes

URL = "https://fake.local/jwks"
ISSUER = "https://issuer.example"
A = JWTKey("a", "EdDSA", bytes([1]) * 32)
B = JWTKey("b", "EdDSA", bytes([2]) * 32)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Provider:
    """A fake identity provider whose answer the test changes."""

    def __init__(self, *keys: JWTKey) -> None:
        self.reply = published(*keys)
        self.client = HTTPClient.fake({("GET", "/jwks"): self.answer})

    def answer(self, call: RecordedCall) -> FakeReply:
        return self.reply

    @property
    def fetches(self) -> int:
        return len(self.client.calls)

    def source(self, clock: Clock | None = None, **options: Any) -> JWKSSource:
        options.setdefault("algorithms", ["EdDSA"])
        return JWKSSource(URL, client=self.client, clock=clock or Clock(), **options)


class Gated(HTTPClient):
    """Holds every request until ``open`` is set."""

    open: asyncio.Event

    async def arequest(
        self, method: str, url: str, **options: Unpack[RequestOptions]
    ) -> ClientResponse:
        await self.open.wait()
        return await super().arequest(method, url, **options)


class Counted(Gated):
    """Counts the requests it starts, abandoned ones included."""

    started = 0

    async def arequest(
        self, method: str, url: str, **options: Unpack[RequestOptions]
    ) -> ClientResponse:
        self.started += 1
        return await super().arequest(method, url, **options)


def published(*keys: JWTKey) -> FakeReply:
    return FakeReply(json={"keys": [key.public_jwk() for key in keys]})


def signed(key: JWTKey, kid: str | None = None, **claims: Any) -> str:
    body = {"sub": "ada", "exp": 4102444800, "iss": ISSUER, **claims}
    spec = (kid or key.kid, key.algorithm, key.material(), key.public)
    return core.jwt_encode(core.encode_json(body), spec)


class Resolving(JWTAuth[str]):
    async def resolve_claims(self, claims: dict[str, Any]) -> Caller[str]:
        return Caller(claims["sub"], claims["sub"])


def using(source: JWKSSource) -> Resolving:
    class Tokens(Resolving):
        jwks = source

    return Tokens()


async def accepted(provider: JWTAuth[str], token: str) -> bool:
    return await provider.resolve_token(token) is not None


class Idp(ClaimsJWTAuth):
    jwks: ClassVar[JWKSSource | None] = JWKSSource(
        URL, client=HTTPClient.fake(), algorithms=["EdDSA"], issuer=ISSUER
    )


@http.get("/me", access=Access(Idp()))
async def me(who: Caller[None]) -> dict[str, str]:
    return {"id": who.id}


def bearer(token: str) -> dict[str, str]:
    return {"authorization": f"Bearer {token}"}


@contextlib.asynccontextmanager
async def kiso(app: Hinoki) -> AsyncIterator[tuple[KisoWorker, int]]:
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        yield worker, port
    finally:
        await worker.stop()


# Verification through a source


async def test_a_source_verifies_and_enforces_its_issuer() -> None:
    idp = Provider(A)
    tokens = using(idp.source(issuer=ISSUER))
    assert await accepted(tokens, signed(A))
    assert not await accepted(tokens, signed(A, iss="https://other.example"))
    assert not await accepted(tokens, signed(B, kid="a"))
    assert idp.fetches == 1
    call = idp.client.calls[0]
    assert (call.method, call.headers["accept"]) == ("GET", "application/json")


async def test_the_issuer_and_audience_of_the_provider_apply_without_their_own() -> (
    None
):
    idp = Provider(A)

    class Named(Resolving):
        jwks = idp.source()
        issuer = ISSUER
        audience = "api"

    assert await accepted(Named(), signed(A, aud="api"))
    assert not await accepted(Named(), signed(A, aud="web"))
    assert not await accepted(Named(), signed(A, aud="api", iss="https://x.example"))


async def test_the_source_audience_wins_over_the_provider_audience() -> None:
    idp = Provider(A)

    class Named(Resolving):
        jwks = idp.source(audience="mobile")
        audience = "api"

    assert await accepted(Named(), signed(A, aud="mobile"))
    assert not await accepted(Named(), signed(A, aud="api"))


async def test_a_token_that_cannot_be_read_never_reaches_the_endpoint() -> None:
    idp = Provider(A)
    tokens = using(idp.source())
    head = signed(A).split(".", 1)[1]
    for token in ("nonsense", "a.b.c", f"eyJhbGciOiJub25lIn0.{head}"):
        assert not await accepted(tokens, token)
    assert idp.fetches == 0


async def test_unusable_entries_are_skipped_and_a_hook_may_defer_to_jwks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    idp = Provider(A)
    idp.reply = FakeReply(json={"keys": [A.public_jwk(), {"kty": "oct", "k": "AAAA"}]})

    class Deferring(Resolving):
        jwks = idp.source()

        async def keys_for(self, token: Any, credentials: Any) -> Any:
            return super().keys_for(token, credentials)

    with caplog.at_level(logging.DEBUG, logger="hinoki.crypto"):
        assert await accepted(Deferring(), signed(A))
    assert "JWKS keys skipped: private or symmetric key material" in caplog.text
    assert "AAAA" not in caplog.text


async def test_an_oversized_claim_is_a_refusal_not_an_error(pool: Pool) -> None:
    def part(text: str) -> str:
        return base64.urlsafe_b64encode(text.encode()).rstrip(b"=").decode()

    head = part('{"alg":"EdDSA","kid":"a"}')
    body = part('{"sub":"a","exp":4102444800,"n":' + "9" * 5000 + "}")
    client = await pool.start(Hinoki(include=[me]))
    reply = await client.request("GET", "/me", headers=bearer(f"{head}.{body}.AA"))
    assert reply.status == 401
    assert isinstance(Idp.jwks, JWKSSource)
    assert Idp.jwks.client.calls == []


# Single flight, rotation, storms


async def test_concurrent_requests_on_a_cold_source_share_one_fetch() -> None:
    gate = Gated.fake({("GET", "/jwks"): published(A)})
    gate.open = asyncio.Event()
    tokens = using(JWKSSource(URL, client=gate, algorithms=["EdDSA"]))
    waiting = [asyncio.create_task(accepted(tokens, signed(A))) for _ in range(20)]
    await asyncio.sleep(0.01)
    assert not any(task.done() for task in waiting)
    gate.open.set()
    assert all(await asyncio.gather(*waiting))
    assert len(gate.calls) == 1


async def test_a_new_key_is_fetched_once_the_refresh_interval_allows_it() -> None:
    idp, clock = Provider(A), Clock()
    tokens = using(idp.source(clock))
    assert await accepted(tokens, signed(A))
    idp.reply = published(B)
    clock.now = 29
    assert not await accepted(tokens, signed(B))
    assert idp.fetches == 1
    clock.now = 30
    assert await accepted(tokens, signed(B))
    assert idp.fetches == 2
    assert not await accepted(tokens, signed(A))
    assert idp.fetches == 2


async def test_random_kids_cannot_cause_a_fetch_storm() -> None:
    idp, clock = Provider(A), Clock()
    tokens = using(idp.source(clock))
    for window in range(3):
        clock.now = window * 30.0
        for number in range(500):
            assert not await accepted(tokens, signed(A, kid=f"{window}-{number}"))
        assert idp.fetches == window + 1


# Expiry, failures and outages


async def test_expired_keys_are_fetched_again() -> None:
    idp, clock = Provider(A), Clock()
    tokens = using(idp.source(clock, ttl=60))
    assert await accepted(tokens, signed(A))
    idp.reply = published(B)
    clock.now = 59
    assert await accepted(tokens, signed(A))
    clock.now = 60
    assert not await accepted(tokens, signed(A))
    assert idp.fetches == 2


FAILURES = {
    "status": FakeReply(status=500, text="SECRET-BODY"),
    "redirect": FakeReply(status=302, headers={"location": "https://evil.example/"}),
    "too-large": FakeReply(text="x" * 70_000),
    "not-json": FakeReply(text="SECRET-BODY"),
    "no-usable-key": FakeReply(json={"keys": [{"kty": "oct", "k": "SECRET-BODY"}]}),
}


@pytest.mark.parametrize("failure", FAILURES)
async def test_keys_survive_a_failing_endpoint_until_the_stale_window_ends(
    failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    idp, clock = Provider(A), Clock()
    tokens = using(idp.source(clock, ttl=60, stale_for=100))
    assert await accepted(tokens, signed(A))
    idp.reply = FAILURES[failure]
    clock.now = 159
    with caplog.at_level(logging.DEBUG, logger="hinoki.crypto"):
        assert await accepted(tokens, signed(A))
    assert "JWKS refresh from https://fake.local/jwks failed" in caplog.text
    assert "SECRET-BODY" not in caplog.text
    clock.now = 160
    with pytest.raises(KeysUnavailable):
        await accepted(tokens, signed(A))
    idp.reply = published(A)
    clock.now = 189
    assert await accepted(tokens, signed(A))


@pytest.mark.parametrize("failure", FAILURES)
async def test_a_cold_source_that_cannot_fetch_is_unavailable(failure: str) -> None:
    idp = Provider(A)
    idp.reply = FAILURES[failure]
    tokens = using(idp.source())
    for _ in range(3):
        with pytest.raises(KeysUnavailable):
            await accepted(tokens, signed(A))
    assert idp.fetches == 1


async def test_a_client_that_raises_its_own_error_is_a_failed_fetch() -> None:
    class Down(APIError):
        status = 502

    client = HTTPClient.fake({("GET", "/jwks"): FakeReply(status=500)}, error=Down)
    tokens = using(JWKSSource(URL, client=client, algorithms=["EdDSA"]))
    with pytest.raises(KeysUnavailable):
        await accepted(tokens, signed(A))


async def test_the_fetch_asks_for_its_own_limits_and_no_retry() -> None:
    asked: list[RequestOptions] = []

    class Slow(HTTPClient):
        async def arequest(
            self, method: str, url: str, **options: Unpack[RequestOptions]
        ) -> ClientResponse:
            asked.append(options)
            raise TimeoutError

    limits = Timeouts(connect=1, read=1, total=2)
    source = JWKSSource(
        URL, client=Slow.fake(), algorithms=["EdDSA"], timeouts=limits, max_bytes=2048
    )
    with pytest.raises(KeysUnavailable):
        await source.key_set("a")
    options = asked[0]
    assert (options["timeouts"], options["max_response_bytes"]) == (limits, 2048)
    retry = options["retry"]
    assert retry is not None
    assert (retry.attempts, options["follow_redirects"]) == (1, False)


async def test_an_outage_answers_503_without_a_rejection_event(pool: Pool) -> None:
    seen: list[AuthRejected] = []
    handlers = Handlers()

    @handlers.after_commit(AuthRejected)
    async def record(event: AuthRejected) -> None:
        seen.append(event)

    client = await pool.start(Hinoki(include=[me], events=[handlers]))
    reply = await client.request("GET", "/me", headers=bearer(signed(A)))
    assert reply.status == 503
    assert reply.body["error"] == "auth_unavailable"
    assert reply.body["message"] == "Authentication is temporarily unavailable."
    assert seen == []


# Cancellation and cleanup


async def test_a_cancelled_request_leaves_the_fetch_to_the_others() -> None:
    gate = Gated.fake({("GET", "/jwks"): published(A)})
    gate.open = asyncio.Event()
    tokens = using(JWKSSource(URL, client=gate, algorithms=["EdDSA"]))
    first = asyncio.create_task(accepted(tokens, signed(A)))
    second = asyncio.create_task(accepted(tokens, signed(A)))
    await asyncio.sleep(0.01)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    gate.open.set()
    assert await second
    assert len(gate.calls) == 1


async def test_a_cancelled_fetch_wakes_its_waiters() -> None:
    gate = Gated.fake({("GET", "/jwks"): published(A)})
    gate.open = asyncio.Event()
    clock = Clock()
    source = JWKSSource(URL, client=gate, algorithms=["EdDSA"], clock=clock)
    waiter = asyncio.create_task(accepted(using(source), signed(A)))
    await asyncio.sleep(0.01)
    for fetching in list(source._inflight.values()):
        fetching.task.cancel()
    with pytest.raises(KeysUnavailable):
        await waiter
    assert source._inflight == {}
    gate.open.set()
    clock.now = 30
    assert await accepted(using(source), signed(A))


async def test_cancelling_the_last_waiter_cancels_the_fetch() -> None:
    gate = Gated.fake({("GET", "/jwks"): published(A)})
    gate.open = asyncio.Event()
    clock = Clock()
    source = JWKSSource(URL, client=gate, algorithms=["EdDSA"], clock=clock)
    only = asyncio.create_task(accepted(using(source), signed(A)))
    await asyncio.sleep(0.01)
    fetching = next(iter(source._inflight.values())).task
    only.cancel()
    with pytest.raises(asyncio.CancelledError):
        await only
    await asyncio.wait((fetching,))
    assert fetching.cancelled()
    assert source._inflight == {}
    gate.open.set()
    # The abandoned fetch did not use up the refresh interval.
    assert await accepted(using(source), signed(A))


async def test_abandoned_fetches_for_an_unknown_kid_use_up_the_interval() -> None:
    gate = Counted.fake({("GET", "/jwks"): published(A)})
    gate.open = asyncio.Event()
    clock = Clock()
    source = JWKSSource(URL, client=gate, algorithms=["EdDSA"], clock=clock)
    gate.open.set()
    assert await accepted(using(source), signed(A))
    gate.open = asyncio.Event()
    clock.now = 30
    for number in range(5):
        abandoned = asyncio.create_task(source.key_set(f"unknown-{number}"))
        await asyncio.sleep(0.01)
        abandoned.cancel()
        await asyncio.wait((abandoned,))
    assert gate.started == 2  # the first fetch and one for all five
    gate.open.set()
    clock.now = 59
    await source.key_set("unknown")
    assert gate.started == 2
    clock.now = 60
    await source.key_set("unknown")
    assert gate.started == 3


async def test_stopping_the_server_during_a_fetch_leaves_nothing_behind(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    gate = Gated.fake({("GET", "/jwks"): published(A)})
    gate.open = asyncio.Event()
    source = JWKSSource(URL, client=gate, algorithms=["EdDSA"])
    monkeypatch.setattr(Idp, "jwks", source)
    settings = AppSettings(lifecycle=LifecycleSettings(shutdown_timeout=0.1))
    before = asyncio.all_tasks()
    with caplog.at_level(logging.ERROR, logger="asyncio"):
        async with kiso(Hinoki(include=[me], settings=settings)) as (_, port):
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            header = f"authorization: Bearer {signed(A)}\r\n"
            writer.write(f"GET /me HTTP/1.1\r\nhost: t\r\n{header}\r\n".encode())
            while not source._inflight:
                await asyncio.sleep(0.005)
        writer.close()
        await asyncio.sleep(0.01)
        gc.collect()
    assert source._inflight == {}
    assert not [task for task in asyncio.all_tasks() - before if not task.done()]
    assert not [record for record in caplog.records if record.name == "asyncio"]


def test_no_task_or_failure_is_left_behind(caplog: pytest.LogCaptureFixture) -> None:
    async def run() -> int:
        idp, clock = Provider(A), Clock()
        tokens = using(idp.source(clock))
        assert await accepted(tokens, signed(A))
        idp.reply = FakeReply(status=500)
        clock.now = 400
        assert await accepted(tokens, signed(A))
        await asyncio.sleep(0)
        return len(asyncio.all_tasks()) - 1

    with caplog.at_level(logging.ERROR, logger="asyncio"):
        assert asyncio.run(run(), debug=True) == 0
        gc.collect()
    assert not [record for record in caplog.records if record.name == "asyncio"]


def test_a_source_serves_one_event_loop_after_another() -> None:
    idp, clock = Provider(A), Clock()
    tokens = using(idp.source(clock))
    assert asyncio.run(accepted(tokens, signed(A)))
    idp.reply = published(B)
    clock.now = 30
    assert asyncio.run(accepted(tokens, signed(B)))


async def test_keys_sharing_a_kid_are_dropped_and_the_others_still_work() -> None:
    twin = JWTKey("a", "EdDSA", bytes([3]) * 32)
    idp = Provider(A, twin, B)
    tokens = using(idp.source())
    assert await accepted(tokens, signed(B))
    assert not await accepted(tokens, signed(A))
    assert not await accepted(tokens, signed(twin))


async def test_a_cold_source_fetching_on_another_loop_does_not_answer_503() -> None:
    idp, clock = Provider(A), Clock()
    source = idp.source(clock)
    other = asyncio.new_event_loop()
    try:
        # Another loop's fetch is running and was started just now.
        pending = other.create_future()
        source._inflight[other] = _Fetch(pending, 0.0, -math.inf)  # type: ignore[arg-type]
        source._last_attempt = clock.now
        assert (await source.key_set(A.kid)).has_kid(A.kid)
    finally:
        other.close()


async def test_logs_carry_no_token_claim_document_or_unverified_kid(
    caplog: pytest.LogCaptureFixture,
) -> None:
    idp, clock = Provider(A), Clock()
    source = JWKSSource(
        URL + "?code=QUERY-SECRET", client=idp.client, algorithms=["EdDSA"], clock=clock
    )
    tokens = using(source)
    token = signed(B, kid="ATTACKER-KID", sub="PRIVATE-SUBJECT")
    with caplog.at_level(logging.DEBUG, logger="hinoki.crypto"):
        assert not await accepted(tokens, token)
        idp.reply = FakeReply(status=500)
        clock.now = 400
        assert not await accepted(tokens, token)
    assert "token rejected" in caplog.text
    assert "JWKS refresh" in caplog.text
    document = str(A.public_jwk()["x"])
    for private in (
        token,
        token.split(".")[1],
        "PRIVATE-SUBJECT",
        "ATTACKER-KID",
        "QUERY-SECRET",
        document,
    ):
        assert private not in caplog.text
    assert "QUERY-SECRET" not in repr(source)


# keys_for and JWKSCache


class Tenants(Resolving):
    """Each trusted issuer has its own JWKS URL."""

    trusted: ClassVar[dict[str, str]] = {
        "https://a.example": "https://fake.local/a",
        "https://b.example": "https://fake.local/b",
    }

    def __init__(self, cache: JWKSCache) -> None:
        self.cache = cache
        super().__init__()

    async def keys_for(
        self, token: UnverifiedToken, credentials: Credentials | None
    ) -> JWKSSource | None:
        issuer = token.issuer
        if issuer is None or issuer not in self.trusted:
            return None
        return self.cache.source(self.trusted[issuer], issuer=issuer)


def tenant_client() -> HTTPClient:
    return HTTPClient.fake({("GET", "/a"): published(A), ("GET", "/b"): published(B)})


async def test_each_tenant_is_verified_with_its_own_keys_and_issuer() -> None:
    client = tenant_client()
    tokens = Tenants(JWKSCache(client=client, algorithms=["EdDSA"]))
    assert await accepted(tokens, signed(A, iss="https://a.example"))
    assert await accepted(tokens, signed(B, iss="https://b.example"))
    assert not await accepted(tokens, signed(B, iss="https://a.example"))
    assert not await accepted(tokens, signed(A, iss="https://unknown.example"))
    assert not await accepted(tokens, signed(A, iss=7))
    assert len(client.calls) == 2


async def test_a_cached_source_enforces_the_issuer_it_was_asked_for() -> None:
    cache = JWKSCache(client=tenant_client(), algorithms=["EdDSA"])

    class Fixed(Resolving):
        async def keys_for(self, token: Any, credentials: Any) -> JWKSSource:
            return cache.source("https://fake.local/a", issuer="https://a.example")

    assert await accepted(Fixed(), signed(A, iss="https://a.example"))
    assert not await accepted(Fixed(), signed(A, iss="https://b.example"))


def test_a_cached_source_needs_an_issuer() -> None:
    cache = JWKSCache(client=tenant_client(), algorithms=["EdDSA"])
    for issuer in ("", None):
        with pytest.raises(ValueError, match="issuer"):
            cache.source(URL, issuer=issuer)  # type: ignore[arg-type]


def test_the_least_recently_used_source_leaves_a_full_cache() -> None:
    cache = JWKSCache(client=tenant_client(), algorithms=["EdDSA"], max_sources=2)
    one = cache.source(URL, issuer="one")
    two = cache.source(URL, issuer="two")
    assert cache.source(URL, issuer="one") is one
    cache.source(URL, issuer="three")
    assert cache.source(URL, issuer="one") is one
    assert cache.source(URL, issuer="two") is not two
    assert cache.source(URL, issuer="one", audience="x") is not one


async def test_an_evicted_source_comes_back_with_its_keys() -> None:
    client, clock = tenant_client(), Clock()
    cache = JWKSCache(client=client, algorithms=["EdDSA"], max_sources=1, clock=clock)
    first = cache.source("https://fake.local/a", issuer="https://a.example")
    await first.key_set(A.kid)
    cache.source("https://fake.local/b", issuer="https://b.example")
    back = cache.source("https://fake.local/a", issuer="https://a.example")
    assert back is not first
    assert (await back.key_set(A.kid)).has_kid(A.kid)
    assert len(client.calls) == 1


async def test_the_sources_of_a_cache_share_a_fetch_budget() -> None:
    client, clock = tenant_client(), Clock()
    cache = JWKSCache(
        client=client, algorithms=["EdDSA"], fetches_per_minute=1, clock=clock
    )
    tokens = Tenants(cache)
    assert await accepted(tokens, signed(A, iss="https://a.example"))
    with pytest.raises(KeysUnavailable):
        await accepted(tokens, signed(B, iss="https://b.example"))
    assert len(client.calls) == 1
    clock.now = 60
    assert await accepted(tokens, signed(B, iss="https://b.example"))
    assert len(client.calls) == 2


async def test_unknown_kids_use_a_budget_of_their_own() -> None:
    client, clock = tenant_client(), Clock()
    cache = JWKSCache(
        client=client,
        algorithms=["EdDSA"],
        fetches_per_minute=4,
        min_refresh=1,
        clock=clock,
    )
    warm = cache.source("https://fake.local/a", issuer="https://a.example")
    cold = cache.source("https://fake.local/b", issuer="https://b.example")
    await warm.key_set(A.kid)
    for second in (30, 32, 34):  # each refetch is allowed by min_refresh alone
        clock.now = second
        await warm.key_set("unknown")
    assert len(client.calls) == 2  # one fetch of the kid budget (4 // 4 = 1)
    assert (cache._budget._used, cache._kid_budget._used) == (1, 1)
    assert (await cold.key_set(B.kid)).has_kid(B.kid)
    assert cache._budget._used == 2


class Chosen(ClaimsJWTAuth):
    """``keys_for`` is a plain ``def``: it runs on the sync executor."""

    seen: ClassVar[list[tuple[str, str | None, str | None]]] = []

    def keys_for(self, token: UnverifiedToken, credentials: Credentials | None) -> Any:
        wanted = token.claims["want"]
        tenant = None if credentials is None else credentials.headers.get("x-tenant")
        self.seen.append((token.algorithm, token.kid, tenant))
        if wanted == "set":
            return KeySet([JWTKey.from_jwk(A.public_jwk())], issuer=ISSUER)
        if wanted == "none":
            return None
        if wanted == "raise":
            raise LookupError("tenant table")
        return "not keys"


@http.get("/chosen", access=Access(Chosen()))
async def chosen(who: Caller[None]) -> dict[str, str]:
    return {"id": who.id}


@pytest.mark.parametrize(
    ("want", "status"), [("set", 200), ("none", 401), ("raise", 500), ("bad", 500)]
)
async def test_what_keys_for_returns_decides_the_answer(
    pool: Pool, want: str, status: int
) -> None:
    Chosen.seen.clear()
    client = await pool.start(Hinoki(include=[chosen]))
    headers = {**bearer(signed(A, want=want)), "x-tenant": "t1"}
    assert (await client.request("GET", "/chosen", headers=headers)).status == status
    assert Chosen.seen == [("EdDSA", "a", "t1")]


async def test_credentials_survive_an_override_of_resolve_token(pool: Pool) -> None:
    seen: list[Credentials | None] = []

    class Revocable(Resolving):
        async def keys_for(self, token: Any, credentials: Any) -> KeySet:
            seen.append(credentials)
            return KeySet([A])

        async def resolve_token(self, token: str) -> Caller[str] | None:
            if token.endswith("revoked"):
                return None
            return await super().resolve_token(token)

    provider = Revocable()

    @http.get("/r", access=Access(provider))
    async def action() -> dict[str, bool]:
        return {"ok": True}

    client = await pool.start(Hinoki(include=[action]))
    assert (await client.request("GET", "/r", headers=bearer(signed(A)))).status == 200
    assert seen[-1] is not None
    refused = await client.request("GET", "/r", headers=bearer("x.revoked"))
    assert refused.status == 401
    assert await accepted(provider, signed(A))
    assert seen[-1] is None


async def test_a_cookie_token_is_resolved_with_its_credentials(pool: Pool) -> None:
    idp = Provider(A)
    seen: list[Credentials | None] = []

    class Cookie(ClaimsJWTAuth):
        cookie = "session_token"

        async def keys_for(self, token: Any, credentials: Any) -> JWKSSource:
            seen.append(credentials)
            return source

    source = idp.source()

    @http.get("/c", access=Access(Cookie()))
    async def action() -> dict[str, bool]:
        return {"ok": True}

    client = await pool.start(Hinoki(include=[action]))
    good = {"cookie": f"session_token={signed(A)}"}
    assert (await client.request("GET", "/c", headers=good)).status == 200
    assert seen[0] is not None
    bad = {"cookie": "session_token=nonsense"}
    assert (await client.request("GET", "/c", headers=bad)).status == 401
    assert (await client.request("GET", "/c")).status == 401


# Configuration


@pytest.mark.parametrize(
    "url",
    [
        "http://idp.example/jwks",
        "ftp://idp.example/jwks",
        "//idp.example/jwks",
        "https://user:pass@idp.example/jwks",
        "https://idp.example/jwks#part",
        "https://idp.example:99999/jwks",
        "https://idp.example/a b",
        "http://localhost.evil.example/jwks",
        "http://localhost@evil.example/jwks",
        "http://127.0.0.1\\@evil.example/jwks",
        "https://",
    ],
)
def test_a_url_that_could_be_answered_by_others_is_refused(url: str) -> None:
    with pytest.raises(ValueError, match=r"URL|url"):
        JWKSSource(url, client=HTTPClient.fake(), algorithms=["RS256"])


@pytest.mark.parametrize(
    "url",
    [
        "https://idp.example/.well-known/jwks.json?p=1",
        "http://localhost:8080/jwks",
        "http://127.0.0.1/jwks",
        "http://[::1]:9000/jwks",
    ],
)
def test_https_and_loopback_urls_are_accepted(url: str) -> None:
    assert JWKSSource(url, client=HTTPClient.fake(), algorithms=["RS256"]).url == url


def test_a_client_that_skips_certificate_checks_is_refused() -> None:
    client = HTTPClient(tls=TLS(verify=False))
    with pytest.raises(ValueError, match="verify server certificates"):
        JWKSSource(URL, client=client, algorithms=["RS256"])
    assert JWKSSource("http://localhost/jwks", client=client, algorithms=["RS256"])


@pytest.mark.parametrize(
    "client",
    [HTTPClient(headers={"authorization": "Bearer x"})],
)
def test_a_client_with_default_headers_is_refused(client: HTTPClient) -> None:
    with pytest.raises(ValueError, match="dedicated HTTPClient"):
        JWKSSource(URL, client=client, algorithms=["RS256"])


@pytest.mark.parametrize(
    "options",
    [
        {"algorithms": ["HS256"]},
        {"algorithms": []},
        {"ttl": 29},
        {"ttl": 90_000},
        {"ttl": float("nan")},
        {"min_refresh": 0},
        {"ttl": 60, "min_refresh": 61},
        {"stale_for": -1},
        {"max_keys": 0},
        {"max_keys": 257},
        {"max_bytes": 10},
        {"max_bytes": 2_000_000},
        {"timeouts": Timeouts(total=0)},
        {"timeouts": Timeouts(total=61)},
    ],
)
def test_settings_out_of_bounds_are_refused(options: dict[str, Any]) -> None:
    settings = {"algorithms": ["RS256"], **options}
    with pytest.raises(ValueError, match=r"must|symmetric"):
        JWKSSource(URL, client=HTTPClient.fake(), **settings)
    with pytest.raises(ValueError, match=r"must|symmetric"):
        JWKSCache(client=HTTPClient.fake(), **settings)


@pytest.mark.parametrize(
    "options", [{"max_sources": 0}, {"fetches_per_minute": 0}, {"max_sources": 10001}]
)
def test_cache_bounds_are_refused(options: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="must be between"):
        JWKSCache(client=HTTPClient.fake(), algorithms=["RS256"], **options)


def test_a_source_needs_an_http_client() -> None:
    with pytest.raises(TypeError, match="HTTPClient"):
        JWKSSource(URL, client=object(), algorithms=["RS256"])  # type: ignore[arg-type]


def test_a_provider_takes_keys_or_a_source_not_both() -> None:
    class Both(Resolving):
        keys: ClassVar[Sequence[JWTKey]] = (A,)
        jwks = Provider(A).source()

    class Neither(Resolving):
        pass

    with pytest.raises(ValueError, match="not both"):
        Both()
    with pytest.raises(ValueError, match="at least one key"):
        Neither()
    with pytest.raises(RuntimeError, match="no signing key"):
        using(Provider(A).source()).issue({"sub": "a"})


async def test_building_and_documenting_an_application_fetches_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    idp = Provider(A)
    monkeypatch.setattr(Idp, "jwks", idp.source())
    app = Hinoki(include=[me], modules=[ClientsModule(idp.client)])
    document = app.openapi()
    assert json.dumps(document).count('"bearerFormat": "JWT"') >= 1
    async with kiso(app):
        pass
    assert idp.fetches == 0


# Native paths


@pytest.mark.parametrize("attribute", ["jwks", "keys_for"])
def test_a_resolving_claims_provider_is_never_authenticated_by_rust(
    attribute: str,
) -> None:
    class Static(ClaimsJWTAuth):
        keys = (JWTKey.from_jwk(A.public_jwk()),)

    assert claims_access_is_plain(Access(Static()))

    class Hooked(ClaimsJWTAuth):
        def keys_for(self, token: Any, credentials: Any) -> None:
            return None

    dynamic = Idp() if attribute == "jwks" else Hooked()
    assert not claims_access_is_plain(Access(dynamic))
    later = Static()
    setattr(later, attribute, getattr(dynamic, attribute))
    assert not claims_access_is_plain(Access(later))


async def test_a_cold_source_is_fetched_from_the_native_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    idp = Provider(A)
    monkeypatch.setattr(Idp, "jwks", idp.source(issuer=ISSUER))
    async with kiso(Hinoki(include=[me])) as (worker, port):
        assert lane_refusal(worker.pipeline.bindings[0]) is None
        lanes = record_lanes(worker)
        header = f"authorization: Bearer {signed(A)}\r\n"
        first = await fetch(port, "GET", "/me", header)
        second = await fetch(port, "GET", "/me", header)
    assert (first.status, first.body) == (200, b'{"id":"ada"}')
    assert second.status == 200
    assert lanes == [True, True]
    assert idp.fetches == 1


async def test_an_outage_on_the_native_lane_answers_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    idp = Provider(A)
    idp.reply = FakeReply(status=500)
    monkeypatch.setattr(Idp, "jwks", idp.source())
    async with kiso(Hinoki(include=[me])) as (_, port):
        header = f"authorization: Bearer {signed(A)}\r\n"
        replies = [await fetch(port, "GET", "/me", header) for _ in range(2)]
    assert [reply.status for reply in replies] == [503, 503]
    assert replies[1].json()["error"] == "auth_unavailable"
    assert idp.fetches == 1


async def test_keys_for_gets_the_request_credentials_across_the_lane_handover() -> None:
    seen: list[str | None] = []
    idp = Provider(A)
    source = idp.source()

    class Tenanted(Resolving):
        async def keys_for(self, token: Any, credentials: Any) -> JWKSSource:
            seen.append(
                None if credentials is None else credentials.headers.get("x-tenant")
            )
            return source

    provider = Tenanted()

    @http.get("/tenanted", access=Access(provider))
    async def action() -> dict[str, bool]:
        return {"ok": True}

    async with kiso(Hinoki(include=[action])) as (worker, port):
        assert lane_refusal(worker.pipeline.bindings[0]) is None
        lanes = record_lanes(worker)
        header = f"x-tenant: t1\r\nauthorization: Bearer {signed(A)}\r\n"
        replies = [await fetch(port, "GET", "/tenanted", header) for _ in range(2)]
    assert [reply.status for reply in replies] == [200, 200]
    assert lanes == [True, True]
    assert await accepted(provider, signed(A))
    assert seen == ["t1", "t1", None]


async def serve_document(
    status: str, body: bytes, extra: str = ""
) -> tuple[asyncio.Server, str, list[bytes]]:
    """A one-answer identity provider on the loopback interface."""
    requests: list[bytes] = []

    async def answer(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        requests.append(await reader.readuntil(b"\r\n\r\n"))
        head = (
            f"HTTP/1.1 {status}\r\ncontent-length: {len(body)}\r\n"
            f"connection: close\r\n{extra}\r\n"
        )
        writer.write(head.encode() + body)
        with contextlib.suppress(ConnectionError):
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}/jwks", requests


async def test_the_real_client_fetches_on_the_native_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = core.encode_json({"keys": [A.public_jwk()]})
    server, url, requests = await serve_document("200 OK", document)
    client = HTTPClient(allow_private_addresses=True)
    monkeypatch.setattr(
        Idp, "jwks", JWKSSource(url, client=client, algorithms=["EdDSA"])
    )
    async with server, client, kiso(Hinoki(include=[me])) as (_, port):
        reply = await fetch(
            port, "GET", "/me", f"authorization: Bearer {signed(A)}\r\n"
        )
    assert reply.status == 200
    assert len(requests) == 1


@pytest.mark.parametrize("case", ["redirect", "too-large"])
async def test_the_real_client_follows_no_redirect_and_bounds_the_body(
    case: str,
) -> None:
    document = core.encode_json({"keys": [A.public_jwk()]})
    target, target_url, followed = await serve_document("200 OK", document)
    status, body, extra = (
        ("302 Found", b"", f"location: {target_url}\r\n")
        if case == "redirect"
        else ("200 OK", document + b" " * 2000, "")
    )
    server, url, requests = await serve_document(status, body, extra)
    # A client configured to follow redirects and read large bodies.
    client = HTTPClient(follow_redirects=True, allow_private_addresses=True)
    source = JWKSSource(url, client=client, algorithms=["EdDSA"], max_bytes=1024)
    async with target, server, client:
        with pytest.raises(KeysUnavailable):
            await source.key_set("a")
    assert len(requests) == 1
    assert followed == []
