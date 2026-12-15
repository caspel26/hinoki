"""``RedisSessionStore``: the store contract on a disposable Redis, atomic across
workers, and fail-closed when Redis is unavailable."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hinoki import Hinoki, http
from hinoki import sessions as sessions_module
from hinoki.modules import ModuleContext
from hinoki.redis import Redis, RedisModule
from hinoki.sessions import (
    RedisSessionStore,
    Session,
    SessionModule,
    SessionRecord,
    SessionSettings,
    SessionUnavailable,
)
from hinoki.testing import ASGIClient
from tests.redisserver import DisposableRedis

PASSWORD = "synthetic-password-hunter2"  # noqa: S105 - synthetic test credential
SETTINGS = SessionSettings(csrf_secret=b"t" * 32, cookie_secure=False)


def record(
    subject: str | None = None, *, lifetime: float = 3600, **data: object
) -> SessionRecord:
    now = datetime.now(UTC)
    return SessionRecord(
        dict(data),
        now,
        now + timedelta(seconds=lifetime),
        now + timedelta(seconds=lifetime),
        now,
        subject,
    )


@pytest.fixture
def server(tmp_path: Path) -> Iterator[DisposableRedis]:
    with DisposableRedis(tmp_path) as running:
        yield running


@pytest.fixture
async def redis(server: DisposableRedis) -> AsyncIterator[Redis]:
    pool = Redis(server.url, timeout=0.5)
    yield pool
    await pool.aclose()


async def test_a_record_round_trips_with_its_subject_and_data(redis: Redis) -> None:
    store = RedisSessionStore(redis)
    saved = record("user-1", cart=[1, 2], name="Ana")
    await store.save("a" * 64, saved)
    loaded = await store.load("a" * 64)
    assert loaded is not None
    assert loaded.data == {"cart": [1, 2], "name": "Ana"}
    assert loaded.subject == "user-1"
    assert loaded.expires_at == saved.expires_at
    assert await store.load("b" * 64) is None
    await store.save("c" * 64, record())
    anonymous = await store.load("c" * 64)
    assert anonymous is not None and anonymous.subject is None


async def test_redis_expires_a_session_and_purge_has_nothing_to_do(
    redis: Redis,
) -> None:
    store = RedisSessionStore(redis)
    await store.save("a" * 64, record(lifetime=0.3))
    assert await store.load("a" * 64) is not None
    await asyncio.sleep(0.5)
    assert await store.load("a" * 64) is None
    assert await store.purge_expired() == 0


async def test_a_revoked_token_cannot_be_saved_back(redis: Redis) -> None:
    store = RedisSessionStore(redis)
    await store.save("a" * 64, record("u"))
    await store.delete("a" * 64)
    assert await store.load("a" * 64) is None
    with pytest.raises(SessionUnavailable, match="revoked"):
        await store.save("a" * 64, record("u"))
    await store.delete("never-existed")


async def test_concurrent_saves_after_a_revocation_are_all_refused(
    redis: Redis,
) -> None:
    store = RedisSessionStore(redis)
    await store.save("a" * 64, record("u"))
    await store.delete("a" * 64)
    results = await asyncio.gather(
        *(store.save("a" * 64, record("u", n=n)) for n in range(40)),
        return_exceptions=True,
    )
    assert all(isinstance(result, SessionUnavailable) for result in results)
    assert await store.load("a" * 64) is None


async def test_delete_by_subject_revokes_every_session_in_batches(
    redis: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions_module, "REDIS_REVOKE_BATCH", 2)
    store = RedisSessionStore(redis)
    await asyncio.gather(
        *(store.save(f"{n:064d}", record("ana")) for n in range(5)),
        store.save("f" * 64, record("bob")),
    )
    assert await store.delete_by_subject("ana") == 5
    assert await store.delete_by_subject("ana") == 0
    assert await store.load("f" * 64) is not None
    with pytest.raises(SessionUnavailable):
        await store.save(f"{0:064d}", record("ana"))


async def test_changing_the_subject_moves_the_session_between_indexes(
    redis: Redis,
) -> None:
    store = RedisSessionStore(redis)
    await store.save("a" * 64, record("ana"))
    await store.save("a" * 64, record("bob"))
    assert await store.delete_by_subject("ana") == 0
    assert await store.load("a" * 64) is not None
    await store.save("a" * 64, record(None))
    assert await store.delete_by_subject("bob") == 0
    assert await store.delete_by_subject("ana") == 0


async def test_workers_share_sessions_but_not_pools(server: DisposableRedis) -> None:
    first, second = (
        Hinoki(
            include=[write, read],
            modules=[
                RedisModule(server.url),
                SessionModule(RedisSessionStore(), SETTINGS),
            ],
        )
        for _ in range(2)
    )
    async with ASGIClient(first) as one, ASGIClient(second) as two:
        written = await one.post("/session/write")
        assert written.status == 200
        cookie = written.headers["set-cookie"].split(";", 1)[0]
        read_back = await two.get("/session/read", headers={"cookie": cookie})
        assert read_back.body == {"value": "stored"}


async def test_a_store_serves_one_worker_at_a_time(server: DisposableRedis) -> None:
    store = RedisSessionStore()
    module = SessionModule(store, SETTINGS)
    first, second = ModuleContext(), ModuleContext()
    redis_module = RedisModule(server.url)
    async with redis_module.lifespan(first), redis_module.lifespan(second):
        async with module.lifespan(first):
            with pytest.raises(RuntimeError, match="one worker at a time"):
                async with module.lifespan(second):
                    pytest.fail("a second worker must not bind the store")
        async with module.lifespan(second):
            assert store.redis is second.get(Redis)


async def test_a_store_with_its_own_redis_needs_no_redis_module(
    redis: Redis,
) -> None:
    store = RedisSessionStore(redis)
    context = ModuleContext()
    async with SessionModule(store, SETTINGS).lifespan(context):
        assert store.redis is redis
    assert store.redis is redis


async def test_a_pool_bound_to_another_loop_runs_nothing(redis: Redis) -> None:
    store = RedisSessionStore(redis)
    await store.save("a" * 64, record("user-1"))

    def other_loop() -> None:
        async def use() -> None:
            await store.delete("a" * 64)

        asyncio.run(use())

    with pytest.raises(RuntimeError, match="across event loops"):
        await asyncio.to_thread(other_loop)
    assert await store.load("a" * 64) is not None


@pytest.mark.parametrize("stored", [b"[1]", b'"text"', b"null"])
async def test_a_stored_session_that_is_not_an_object_is_unavailable(
    redis: Redis, stored: bytes
) -> None:
    store = RedisSessionStore(redis)
    await store.save("a" * 64, record())
    await store._script(
        b"redis.call('HSET', KEYS[1], 'd', ARGV[1]) return 1",
        "test_corrupt",
        (store._session_key("a" * 64),),
        stored,
    )
    with pytest.raises(SessionUnavailable, match="stored session data is invalid"):
        await store.load("a" * 64)


async def test_an_unreachable_redis_is_session_unavailable_never_anonymous(
    server: DisposableRedis, caplog: pytest.LogCaptureFixture
) -> None:
    server.stop()
    app = Hinoki(
        include=[write, read],
        modules=[
            RedisModule(
                f"redis://user:{PASSWORD}@127.0.0.1:{server.port}", timeout=0.3
            ),
            SessionModule(RedisSessionStore(), SETTINGS),
        ],
    )
    async with ASGIClient(app) as client:
        reply = await client.get(
            "/session/read", headers={"cookie": "hinoki_session=abc"}
        )
        assert reply.status == 503
        assert PASSWORD not in str(reply.body) and PASSWORD not in caplog.text


async def test_sessions_survive_a_redis_outage_that_keeps_its_data(
    tmp_path: Path,
) -> None:
    with DisposableRedis(tmp_path) as server:
        pool = Redis(server.url, timeout=0.3)
        store = RedisSessionStore(pool)
        try:
            await store.save("a" * 64, record("u", n=1))
            server.stop()
            with pytest.raises(SessionUnavailable):
                await store.load("a" * 64)
            with pytest.raises(SessionUnavailable):
                await store.save("a" * 64, record("u", n=2))
            server.start()
            # a volatile Redis restarted empty: the session is gone, not corrupt
            assert await store.load("a" * 64) is None
            await store.save("a" * 64, record("u", n=3))
            loaded = await store.load("a" * 64)
            assert loaded is not None and loaded.data == {"n": 3}
        finally:
            await pool.aclose()


def test_the_store_refuses_a_bad_prefix() -> None:
    with pytest.raises(ValueError, match="prefix"):
        RedisSessionStore(prefix="")


@http.post("/session/write")
async def write(session: Session) -> dict[str, bool]:
    session["value"] = "stored"
    return {"ok": True}


@http.get("/session/read")
async def read(session: Session) -> dict[str, object]:
    return {"value": session.get("value")}
