"""``RedisRateLimit``: one shared budget across workers, atomic under
concurrency, hashed keys, and an explicit fail-closed/fail-open choice when Redis
is unavailable."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hinoki import Access, Caller, Hinoki, core, http
from hinoki.auth import BearerAuth
from hinoki.ratelimit import (
    RateLimit,
    RateLimitContext,
    RedisLimits,
    RedisRateLimit,
)
from hinoki.redis import Redis, RedisModule
from hinoki.testing import ASGIClient, ManualClock
from tests.redisserver import DisposableRedis

START = datetime(2030, 1, 1, tzinfo=UTC)
CLIENT = "203.0.113.77"


def context(redis: Redis | None, client: str | None = CLIENT) -> RateLimitContext:
    def resource(kind: type) -> object:
        if kind is Redis and redis is not None:
            return redis
        raise LookupError(kind)

    return RateLimitContext("GET", "/items", client, None, resource)


@pytest.fixture
async def server(tmp_path: Path) -> AsyncIterator[DisposableRedis]:
    with DisposableRedis(tmp_path) as running:
        yield running


@pytest.fixture
async def pool(server: DisposableRedis) -> AsyncIterator[Redis]:
    redis = Redis(server.url, pool_size=8, timeout=1.0)
    yield redis
    await redis.aclose()


async def test_a_burst_is_admitted_then_refused_with_the_time_to_wait(
    pool: Redis,
) -> None:
    policy = RedisRateLimit(3, 60, clock=ManualClock(START))
    seen = [await policy.adecide(context(pool)) for _ in range(5)]
    assert [d.allowed for d in seen] == [True, True, True, False, False]
    assert [d.remaining for d in seen[:3]] == [2, 1, 0]
    assert seen[3].retry_after > 0


async def test_a_refusal_consumes_nothing_and_time_restores_the_budget(
    pool: Redis,
) -> None:
    clock = ManualClock(START)
    policy = RedisRateLimit(2, 60, clock=clock)
    assert [(await policy.adecide(context(pool))).allowed for _ in range(3)] == [
        True,
        True,
        False,
    ]
    clock.advance(seconds=31)
    assert (await policy.adecide(context(pool))).allowed
    assert not (await policy.adecide(context(pool))).allowed


async def test_clients_have_separate_budgets_and_only_hashes_reach_redis(
    pool: Redis,
) -> None:
    policy = RedisRateLimit(1, 60, clock=ManualClock(START))
    assert (await policy.adecide(context(pool, "198.51.100.1"))).allowed
    assert (await policy.adecide(context(pool, "198.51.100.2"))).allowed
    assert not (await policy.adecide(context(pool, "198.51.100.1"))).allowed
    keys = await pool.cache.ascan("", limit=100)
    assert keys and all(key.startswith("hinoki:rl:") for key in keys)
    assert not any("198.51.100" in key for key in keys)


async def test_workers_share_one_exact_budget_under_concurrency(
    server: DisposableRedis,
) -> None:
    pools = [Redis(server.url, pool_size=8, timeout=2.0) for _ in range(2)]
    try:
        policy = RedisRateLimit(25, 3600)
        decisions = await asyncio.gather(
            *(policy.adecide(context(pools[n % 2])) for n in range(200))
        )
        assert sum(d.allowed for d in decisions) == 25
    finally:
        for redis in pools:
            await redis.aclose()


async def test_a_bucket_expires_in_redis_on_its_own(pool: Redis) -> None:
    policy = RedisRateLimit(1, 1)
    assert (await policy.adecide(context(pool))).allowed
    assert await pool.cache.ascan("", limit=10)
    await asyncio.sleep(1.4)
    assert await pool.cache.ascan("", limit=10) == []
    assert (await policy.adecide(context(pool))).allowed


async def test_the_prefix_separates_policies_sharing_one_redis(pool: Redis) -> None:
    clock = ManualClock(START)
    one = RedisRateLimit(1, 60, clock=clock, storage=RedisLimits(prefix="a:"))
    two = RedisRateLimit(1, 60, clock=clock, storage=RedisLimits(prefix="b:"))
    assert (await one.adecide(context(pool))).allowed
    assert (await two.adecide(context(pool))).allowed
    assert not (await one.adecide(context(pool))).allowed


async def test_unavailable_redis_fails_closed_by_default_and_recovers(
    tmp_path: Path,
) -> None:
    server = DisposableRedis(tmp_path)
    redis = Redis(server.url, timeout=0.3)
    policy = RedisRateLimit(2, 3600)
    try:
        with pytest.raises(core.RateLimitUnavailable):
            await policy.adecide(context(redis))
        with server:
            assert (await policy.adecide(context(redis))).allowed
            server.stop()
            with pytest.raises(core.RateLimitUnavailable):
                await policy.adecide(context(redis))
            server.start()
            assert (await policy.adecide(context(redis))).allowed
    finally:
        await redis.aclose()


async def test_on_error_open_admits_and_counts_the_failure(tmp_path: Path) -> None:
    server = DisposableRedis(tmp_path)
    redis = Redis(server.url, timeout=0.3)
    policy = RedisRateLimit(1, 3600, on_error="open")
    try:
        decision = await policy.adecide(context(redis))
        assert decision.allowed and decision.failed_open
    finally:
        await redis.aclose()


async def test_a_closed_pool_is_unavailable_not_a_silent_pass(pool: Redis) -> None:
    policy = RedisRateLimit(5, 60)
    assert (await policy.adecide(context(pool))).allowed
    await pool.aclose()
    with pytest.raises(core.RateLimitUnavailable):
        await policy.adecide(context(pool))


async def test_a_missing_redis_module_is_an_error_not_an_open_gate() -> None:
    with pytest.raises(LookupError):
        await RedisRateLimit(1, 60, on_error="open").adecide(context(None))


def test_redis_limits_validate_their_options() -> None:
    with pytest.raises(ValueError, match="prefix"):
        RedisRateLimit(1, 1, storage=RedisLimits(prefix=""))
    with pytest.raises(ValueError, match="timeout"):
        RedisRateLimit(1, 1, storage=RedisLimits(timeout=0))
    assert isinstance(RedisRateLimit(1, 1), RateLimit)


class Tokens(BearerAuth[str]):
    async def resolve_token(self, token: str) -> Caller[str] | None:
        return Caller(id=token, user=token)


SIGNED_IN = Access(auth=Tokens())
ANN = {"authorization": "Bearer ann"}


def make_app(url: str, policy: RedisRateLimit) -> Hinoki:
    @http.get("/limited", access=SIGNED_IN, rate_limit=policy)
    async def limited() -> dict[str, bool]:
        return {"ok": True}

    return Hinoki(include=[limited], modules=[RedisModule(url, timeout=0.5)])


async def test_the_pipeline_answers_429_then_503_when_redis_goes(
    server: DisposableRedis,
) -> None:
    app = make_app(server.url, RedisRateLimit(2, 3600, key="caller"))
    async with ASGIClient(app) as client:
        replies = [await client.get("/limited", headers=ANN) for _ in range(3)]
        assert [r.status for r in replies] == [200, 200, 429]
        assert int(replies[2].headers["retry-after"]) > 0
        server.stop()
        assert (await client.get("/limited", headers=ANN)).status == 503
        server.start()
        assert (await client.get("/limited", headers=ANN)).status in (200, 429)


async def test_the_pipeline_without_the_module_is_a_503() -> None:
    policy = RedisRateLimit(2, 60, on_error="open", key="caller")

    @http.get("/limited", access=SIGNED_IN, rate_limit=policy)
    async def limited() -> dict[str, bool]:
        return {"ok": True}

    async with ASGIClient(Hinoki(include=[limited])) as client:
        assert (await client.get("/limited", headers=ANN)).status == 503
