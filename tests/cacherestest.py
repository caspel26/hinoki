"""RESP2 reply parsing, URL parsing and Redis failure behavior."""

from __future__ import annotations

import asyncio
import sys

import pytest

from hinoki import core
from hinoki.cache import (
    MAX_ARRAY_ITEMS,
    CacheUnavailable,
    CacheValueTooLarge,
    RedisCache,
)

MAX_BULK_BYTES = 16 * 1024 * 1024


def test_each_resp2_type_parses() -> None:
    assert core.parse_resp_reply(b"+OK\r\n") == "OK"
    assert core.parse_resp_reply(b":42\r\n") == 42
    assert core.parse_resp_reply(b":-2\r\n") == -2
    assert core.parse_resp_reply(b"$5\r\nhello\r\n") == b"hello"
    assert core.parse_resp_reply(b"$-1\r\n") is None
    assert core.parse_resp_reply(b"*-1\r\n") is None
    assert core.parse_resp_reply(b"*2\r\n$1\r\na\r\n:1\r\n") == [b"a", 1]
    assert core.parse_resp_reply(b"-WRONGTYPE nope\r\n") == ("ERR", "WRONGTYPE nope")


def test_nested_arrays() -> None:
    reply = core.parse_resp_reply(b"*2\r\n*2\r\n$1\r\na\r\n$1\r\nb\r\n:1\r\n")
    assert reply == [[b"a", b"b"], 1]


@pytest.mark.parametrize(
    "raw",
    [
        b"$%d\r\n" % (MAX_BULK_BYTES + 1),
        b"*%d\r\n" % (MAX_ARRAY_ITEMS + 1),
        b"$3\r\nabcde\r\n",
        b"?what\r\n",
        b":nan\r\n",
        b"$5\r\nab",
        b"*1\r\n*1\r\n*1\r\n*1\r\n*1\r\n:1\r\n",
        b"\r\n",
    ],
)
def test_hostile_or_truncated_replies_are_refused(raw: bytes) -> None:
    with pytest.raises(ValueError, match="resp_protocol:"):
        core.parse_resp_reply(raw)


def test_commands_are_encoded_as_bulk_arrays() -> None:
    assert core.encode_resp_command(["SET", "k", b"v", 3]) == (
        b"*4\r\n$3\r\nSET\r\n$1\r\nk\r\n$1\r\nv\r\n$1\r\n3\r\n"
    )


def test_redis_urls() -> None:
    host, port, user, password, db, tls = core.parse_redis_url(
        "rediss://user:p%40ss@cache.internal:6380/2"
    )
    assert (host, port, db, tls) == ("cache.internal", 6380, 2, True)
    assert (user, password) == ("user", "p@ss")
    plain = core.parse_redis_url("redis://localhost")
    assert (plain[1], plain[4], plain[5], plain[3]) == (6379, 0, False, None)
    assert core.parse_redis_url("redis://localhost", tls=True)[5] is True
    for bad in ("http://localhost", "redis:///0", "redis://h/x", "redis://h/-1"):
        with pytest.raises(ValueError, match="Redis URL"):
            core.parse_redis_url(bad)


async def test_a_dead_redis_is_cache_unavailable_and_ping_is_false() -> None:
    cache = RedisCache("redis://127.0.0.1:1", timeout=0.5)
    try:
        assert await cache.aping() is False
        with pytest.raises(CacheUnavailable):
            await cache.aget_bytes("k")
    finally:
        await cache.aclose()


async def test_a_silent_server_times_out() -> None:
    async def silent(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await asyncio.sleep(5)
        writer.close()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=0.2)
    try:
        started = asyncio.get_running_loop().time()
        with pytest.raises(CacheUnavailable):
            await cache.aget_bytes("k")
        assert asyncio.get_running_loop().time() - started < 2
    finally:
        await cache.aclose()
        server.close()


def test_redis_cache_rejects_bad_settings() -> None:
    with pytest.raises(ValueError, match="pool_size"):
        RedisCache("redis://localhost", pool_size=0)
    with pytest.raises(ValueError, match="timeout"):
        RedisCache("redis://localhost", timeout=0)
    with pytest.raises(ValueError, match="Redis URL"):
        RedisCache("memcached://localhost")


def test_resp_cumulative_byte_and_item_budgets_are_enforced() -> None:
    half_plus = (MAX_BULK_BYTES // 2) + 1
    payload = b"a" * half_plus
    two_bulks = (
        b"*2\r\n"
        + f"${half_plus}\r\n".encode()
        + payload
        + b"\r\n"
        + f"${half_plus}\r\n".encode()
        + payload
        + b"\r\n"
    )
    with pytest.raises(ValueError, match="resp_protocol:"):
        core.parse_resp_reply(two_bulks)

    half_items = MAX_ARRAY_ITEMS // 2
    many_items = (
        b"*3\r\n"
        + f"*{half_items}\r\n".encode()
        + b":1\r\n" * half_items
        + f"*{half_items}\r\n".encode()
        + b":1\r\n" * half_items
        + b"*1\r\n:1\r\n"
    )
    with pytest.raises(ValueError, match="resp_protocol:"):
        core.parse_resp_reply(many_items)


def test_resp_integer_negative_lengths_and_zero_port_are_refused() -> None:
    for raw in (
        b":-9223372036854775809\r\n",
        b":9223372036854775808\r\n",
        b"$-999\r\n",
        b"*-999\r\n",
    ):
        with pytest.raises(ValueError, match="resp_protocol:"):
            core.parse_resp_reply(raw)
    with pytest.raises(ValueError, match="port"):
        core.parse_redis_url("redis://host:0")


async def test_redis_set_hash_enforces_max_value_bytes_and_field_count() -> None:
    small = RedisCache("redis://127.0.0.1:1", max_value_bytes=64)
    with pytest.raises(CacheValueTooLarge):
        await small.aset_hash("k", {"a": "x" * 100}, ttl=30)

    wide = RedisCache("redis://127.0.0.1:1", max_value_bytes=MAX_BULK_BYTES)
    many = {f"f{i}": "v" for i in range((MAX_ARRAY_ITEMS // 2) + 1)}
    with pytest.raises(CacheValueTooLarge):
        await wide.aset_hash("k", many, ttl=30)


async def test_redis_errors_and_logs_never_leak_password(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cache = RedisCache("redis://user:supersecret@127.0.0.1:1/0", timeout=0.2)
    try:
        with pytest.raises(CacheUnavailable) as exc_info:
            await cache.aget_bytes("k")
        assert "supersecret" not in str(exc_info.value)
        assert "supersecret" not in caplog.text
    finally:
        await cache.aclose()


async def test_redis_aclose_refuses_subsequent_commands() -> None:
    cache = RedisCache("redis://127.0.0.1:1", timeout=0.2)
    await cache.aclose()
    with pytest.raises(CacheUnavailable):
        await cache.aget_bytes("k")


@pytest.mark.parametrize(
    "timeout", [-1.0, 0.0, float("nan"), float("inf"), 1e19, 1e100]
)
def test_native_redis_client_rejects_invalid_timeouts(timeout: float) -> None:
    with pytest.raises(ValueError, match="timeout"):
        core.RedisClient("redis://127.0.0.1:6379", timeout=timeout)


@pytest.mark.parametrize("pool_size", [-1, 0, sys.maxsize])
def test_native_redis_client_rejects_invalid_pool_sizes(pool_size: int) -> None:
    with pytest.raises(ValueError, match="pool_size"):
        core.RedisClient("redis://127.0.0.1:6379", pool_size=pool_size)
