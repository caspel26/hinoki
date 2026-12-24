"""``RedisModule``: a lifespan-owned, bounded, per-worker pool against a
disposable Redis, including Redis absent at startup, lost mid-use and back."""

import asyncio
import contextlib
import threading
from pathlib import Path

import pytest

from hinoki import core
from hinoki.cache import CacheUnavailable
from hinoki.fields import Secret
from hinoki.modules import ModuleContext
from hinoki.redis import Redis, RedisModule, RedisStartupError
from tests.cacherestest import _fake_redis
from tests.redisserver import DisposableRedis, free_port

PASSWORD = "synthetic-password-hunter2"  # noqa: S105 - synthetic test credential


async def test_declaring_the_module_opens_nothing_and_hides_the_url() -> None:
    port = free_port()
    module = RedisModule(f"redis://user:{PASSWORD}@127.0.0.1:{port}/0")
    assert PASSWORD not in repr(vars(module))
    assert isinstance(module._url, Secret)


def test_a_bad_url_or_limit_is_refused_when_the_module_is_declared() -> None:
    with pytest.raises(ValueError, match="Redis URL"):
        RedisModule("memcached://localhost")
    with pytest.raises(ValueError, match="pool_size"):
        RedisModule("redis://localhost", pool_size=0)
    with pytest.raises(ValueError, match="startup_check"):
        RedisModule("redis://localhost", startup_check="always")


async def test_each_lifespan_owns_its_pool_and_closes_it(tmp_path: Path) -> None:
    with DisposableRedis(tmp_path) as server:
        module = RedisModule(server.url, pool_size=2)
        first, second = ModuleContext(), ModuleContext()
        async with module.lifespan(first), module.lifespan(second):
            one, two = first.get(Redis), second.get(Redis)
            assert one is not two and one.cache is not two.cache
            await one.cache.aset_bytes("k", b"v", ttl=30)
            assert await two.cache.aget_bytes("k") == b"v"
            await one.aclose()
            with pytest.raises(CacheUnavailable):
                await one.cache.aget_bytes("k")
            assert await two.cache.aget_bytes("k") == b"v"
        with pytest.raises(CacheUnavailable):
            await two.cache.aget_bytes("k")


async def test_a_pool_belongs_to_the_loop_that_first_uses_it(tmp_path: Path) -> None:
    with DisposableRedis(tmp_path) as server:
        ctx = ModuleContext()
        async with RedisModule(server.url).lifespan(ctx):
            redis = ctx.get(Redis)
            assert await redis.aping()
            outcome: list[BaseException] = []

            def elsewhere() -> None:
                async def use() -> None:
                    await redis.cache.aget_bytes("k")

                try:
                    asyncio.run(use())
                except RuntimeError as error:
                    outcome.append(error)

            thread = threading.Thread(target=elsewhere)
            thread.start()
            thread.join()
            assert outcome and "across event loops" in str(outcome[0])
            assert await redis.aping()


async def test_redis_down_at_startup_is_lazy_and_use_recovers(tmp_path: Path) -> None:
    server = DisposableRedis(tmp_path)
    module = RedisModule(server.url, timeout=0.5)
    ctx = ModuleContext()
    async with module.lifespan(ctx):
        redis = ctx.get(Redis)
        assert await redis.aping() is False
        with pytest.raises(CacheUnavailable):
            await redis.cache.aget_bytes("k")
        with server:
            await redis.cache.aset_bytes("k", b"v", ttl=30)
            assert await redis.cache.aget_bytes("k") == b"v"


async def test_ping_startup_check_refuses_to_start_without_redis(
    tmp_path: Path,
) -> None:
    server = DisposableRedis(tmp_path)
    module = RedisModule(
        f"redis://user:{PASSWORD}@127.0.0.1:{server.port}", startup_check="ping"
    )
    with pytest.raises(RedisStartupError) as caught:
        async with module.lifespan(ModuleContext()):
            pytest.fail("the lifespan must not start")
    assert PASSWORD not in str(caught.value) and str(server.port) not in str(
        caught.value
    )
    with server:
        ctx = ModuleContext()
        async with RedisModule(server.url, startup_check="ping").lifespan(ctx):
            assert await ctx.get(Redis).aping()


async def test_redis_lost_mid_use_fails_then_recovers(tmp_path: Path) -> None:
    with DisposableRedis(tmp_path) as server:
        ctx = ModuleContext()
        async with RedisModule(server.url, timeout=0.5).lifespan(ctx):
            redis = ctx.get(Redis)
            await redis.cache.aset_bytes("k", b"v", ttl=30)
            server.stop()
            with pytest.raises(CacheUnavailable):
                await redis.cache.aget_bytes("k")
            server.start()
            assert await redis.cache.aget_bytes("k") is None
            await redis.cache.aset_bytes("k", b"w", ttl=30)
            assert await redis.cache.aget_bytes("k") == b"w"


async def test_a_silent_redis_is_cut_off_at_the_timeout() -> None:
    async def silent(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await asyncio.sleep(5)
        writer.close()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    ctx = ModuleContext()
    async with RedisModule(
        f"redis://127.0.0.1:{port}", pool_size=1, timeout=0.3
    ).lifespan(ctx):
        redis = ctx.get(Redis)
        started = asyncio.get_running_loop().time()
        results = await asyncio.gather(
            *(redis.cache.aget_bytes("k") for _ in range(6)), return_exceptions=True
        )
        assert all(isinstance(result, CacheUnavailable) for result in results)
        assert asyncio.get_running_loop().time() - started < 3
    server.close()


async def test_a_rejecting_redis_is_unavailable_without_leaking_the_password() -> None:
    async with _fake_redis(lambda _: b"-WRONGPASS invalid\r\n") as port:
        ctx = ModuleContext()
        module = RedisModule(f"redis://user:{PASSWORD}@127.0.0.1:{port}/0")
        async with module.lifespan(ctx):
            with pytest.raises(CacheUnavailable) as caught:
                await ctx.get(Redis).cache.aget_bytes("k")
        assert caught.value.cause == "auth" and PASSWORD not in str(caught.value)


async def _read_resp_command(reader: asyncio.StreamReader) -> list[bytes] | None:
    line = await reader.readline()
    if not line:
        return None
    count = int(line[1:])
    parts: list[bytes] = []
    for _ in range(count):
        size = int((await reader.readline())[1:])
        raw = await reader.readexactly(size + 2)
        parts.append(raw[:-2])
    return parts


async def test_pool_drops_dead_idle_connections_after_server_close() -> None:
    writers: list[asyncio.StreamWriter] = []

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        writers.append(writer)
        with contextlib.suppress(OSError, asyncio.IncompleteReadError):
            while await _read_resp_command(reader) is not None:
                await asyncio.sleep(0.01)
                writer.write(b"$1\r\nx\r\n")
                await writer.drain()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = core.RedisClient(f"redis://127.0.0.1:{port}/0", pool_size=8)
    try:
        replies = await asyncio.gather(*(client.get_bytes("k") for _ in range(8)))
        assert replies == [b"x"] * 8
        assert len(writers) == 8
        for writer in writers:
            writer.close()
        await asyncio.sleep(0.1)
        for _ in range(10):
            assert await client.get_bytes("k") == b"x"
    finally:
        await client.aclose()
        for writer in writers:
            writer.close()
        server.close()
        await server.wait_closed()


async def test_pool_never_blindly_retries_command_lost_mid_flight() -> None:
    received = 0

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal received
        with contextlib.suppress(OSError, asyncio.IncompleteReadError):
            while await _read_resp_command(reader) is not None:
                received += 1
                writer.close()
                return

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = core.RedisClient(f"redis://127.0.0.1:{port}/0", pool_size=4)
    try:
        with pytest.raises(RuntimeError, match="io:"):
            await client.get_bytes("k")
        assert received == 1
    finally:
        await client.aclose()
        server.close()
        await server.wait_closed()
