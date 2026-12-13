"""RESP2 reply parsing, URL parsing and Redis failure behavior."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import pytest

from hinoki import cache as cache_module
from hinoki import core
from hinoki.cache import (
    MAX_ARRAY_ITEMS,
    MAX_REDIS_VALUE_BYTES,
    CacheCommandError,
    CacheError,
    CacheReplyCode,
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
        b"*1\r\n*1\r\n*1\r\n*1\r\n*1\r\n:1\r\n",
        b"\r\n",
    ],
)
def test_hostile_or_truncated_replies_are_refused(raw: bytes) -> None:
    with pytest.raises(ValueError, match="resp_protocol:"):
        core.parse_resp_reply(raw)


def test_truncated_bulk_reply_reports_io() -> None:
    with pytest.raises(RuntimeError, match="io:"):
        core.parse_resp_reply(b"$5\r\nab")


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
        with pytest.raises(CacheUnavailable) as exc_info:
            await cache.aget_bytes("k")
        assert exc_info.value.cause == "timeout"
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

    wide = RedisCache("redis://127.0.0.1:1", max_value_bytes=MAX_REDIS_VALUE_BYTES)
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


async def _read_resp_command(reader: asyncio.StreamReader) -> list[bytes] | None:
    header = await reader.readline()
    if not header or not header.startswith(b"*"):
        return None
    count = int(header[1:].strip())
    args: list[bytes] = []
    for _ in range(count):
        len_line = await reader.readline()
        size = int(len_line[1:].strip())
        data = await reader.readexactly(size + 2)
        args.append(data[:-2])
    return args


@asynccontextmanager
async def _fake_redis(
    handler: Callable[[list[bytes]], bytes | None],
) -> AsyncIterator[int]:
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                cmd = await _read_resp_command(reader)
                if cmd is None:
                    break
                reply = handler(cmd)
                if reply is None:
                    break
                writer.write(reply)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield port
    finally:
        server.close()
        await server.wait_closed()


def _eval_redis_command(store: dict[bytes, bytes], cmd: list[bytes]) -> bytes:
    if b"DEL" in cmd[1]:
        key = cmd[3]
        current = store.get(key)
        if current is None:
            return b"$-1\r\n"
        if len(current) > int(cmd[4]):
            return b":-1\r\n"
        del store[key]
        return f"${len(current)}\r\n".encode() + current + b"\r\n"
    key, present, expected, new = cmd[3], cmd[4], cmd[5], cmd[6]
    current = store.get(key)
    conflict = (present == b"0" and current is not None) or (
        present == b"1" and current != expected
    )
    if not conflict:
        store[key] = new
    return b":0\r\n" if conflict else b":1\r\n"


def _in_memory_redis_handler(
    store: dict[bytes, bytes],
) -> Callable[[list[bytes]], bytes]:
    def handle(cmd: list[bytes]) -> bytes:
        op = cmd[0].upper()
        if op == b"GET":
            val = store.get(cmd[1])
            reply = (
                b"$-1\r\n"
                if val is None
                else f"${len(val)}\r\n".encode() + val + b"\r\n"
            )
        elif op == b"SET":
            store[cmd[1]] = cmd[2]
            reply = b"+OK\r\n"
        elif op == b"EVAL":
            reply = _eval_redis_command(store, cmd)
        else:
            reply = b"+OK\r\n"
        return reply

    return handle


async def test_noperm_is_cache_command_error_not_unavailable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    noperm = b"-NOPERM user has no permissions to run 'get' on secret_key_payload\r\n"
    async with _fake_redis(lambda _: noperm) as port:
        cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=1.0)
        try:
            with pytest.raises(CacheCommandError) as exc_info:
                await cache.aget_bytes("secret_key_payload")
            err = exc_info.value
            assert err.kind == "NOPERM"
            assert err.status == 500
            assert err.code == "cache_command_error"
            assert err.details is None
            assert err.__cause__ is None
            assert isinstance(err, CacheError)
            assert not isinstance(err, CacheUnavailable)
            assert "secret_key_payload" not in str(err)
            assert "secret_key_payload" not in caplog.text
        finally:
            await cache.aclose()


async def test_wrongtype_on_get_and_update_bytes_eval() -> None:
    wrongtype = (
        b"-WRONGTYPE Operation against a key holding the wrong kind of value\r\n"
    )

    def handle(cmd: list[bytes]) -> bytes:
        op = cmd[0].upper()
        if op in (b"GET", b"EVAL"):
            return wrongtype
        return b"+OK\r\n"

    async with _fake_redis(handle) as port:
        cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=1.0)
        try:
            with pytest.raises(CacheCommandError) as exc_get:
                await cache.aget_bytes("k")
            assert exc_get.value.kind == "WRONGTYPE"
        finally:
            await cache.aclose()

    def handle_eval_wrongtype(cmd: list[bytes]) -> bytes:
        if cmd[0].upper() == b"GET":
            return b"$-1\r\n"
        if cmd[0].upper() == b"EVAL":
            return wrongtype
        return b"+OK\r\n"

    async with _fake_redis(handle_eval_wrongtype) as port:
        cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=1.0)
        try:
            with pytest.raises(CacheCommandError) as exc_upd:
                await cache.aupdate_bytes("k", lambda _: b"v", ttl=30)
            assert exc_upd.value.kind == "WRONGTYPE"
        finally:
            await cache.aclose()


async def test_dropped_connection_reports_io_cause() -> None:
    async with _fake_redis(lambda _: None) as port:
        cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=1.0)
        try:
            with pytest.raises(CacheUnavailable) as exc_info:
                await cache.aget_bytes("k")
            assert exc_info.value.cause == "io"
            assert exc_info.value.status == 503
            assert exc_info.value.details is None
        finally:
            await cache.aclose()


async def test_wrongpass_at_auth_reports_auth_cause_without_leaking_password(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with _fake_redis(
        lambda _: b"-WRONGPASS invalid username-password pair\r\n"
    ) as port:
        cache = RedisCache(f"redis://user:topsecretpw@127.0.0.1:{port}/0", timeout=1.0)
        try:
            with pytest.raises(CacheUnavailable) as exc_info:
                await cache.aget_bytes("k")
            assert exc_info.value.cause == "auth"
            assert "topsecretpw" not in str(exc_info.value)
            assert "topsecretpw" not in caplog.text
        finally:
            await cache.aclose()


@pytest.mark.parametrize(
    "reply", [b"-LOADING Redis is loading\r\n", b"-BUSY script\r\n"]
)
async def test_loading_and_busy_report_loading_cause(reply: bytes) -> None:
    async with _fake_redis(lambda _: reply) as port:
        cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=1.0)
        try:
            with pytest.raises(CacheUnavailable) as exc_info:
                await cache.aget_bytes("k")
            assert exc_info.value.cause == "loading"
        finally:
            await cache.aclose()


async def test_garbage_error_kind_normalizes_to_err(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with _fake_redis(lambda _: b"-lowercase_secret leaked\r\n") as port:
        cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=1.0)
        try:
            with pytest.raises(CacheCommandError) as exc_info:
                await cache.aget_bytes("k")
            assert exc_info.value.kind == "ERR"
            assert "lowercase_secret" not in str(exc_info.value)
            assert "lowercase_secret" not in caplog.text
        finally:
            await cache.aclose()


async def test_aping_returns_false_on_noperm() -> None:
    async with _fake_redis(lambda _: b"-NOPERM no ping permission\r\n") as port:
        cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=1.0)
        try:
            assert await cache.aping() is False
        finally:
            await cache.aclose()


async def test_protocol_reply_error_reports_protocol_cause() -> None:
    async with _fake_redis(lambda _: b"?garbage\r\n") as port:
        cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=1.0)
        try:
            with pytest.raises(CacheUnavailable) as exc_info:
                await cache.aget_bytes("k")
            assert exc_info.value.cause == "protocol"
        finally:
            await cache.aclose()


async def test_redis_scoped_max_value_bytes() -> None:
    store: dict[bytes, bytes] = {}
    oversize = b"x" * (1024 * 1024 + 1)
    two_mib = b"y" * (2 * 1024 * 1024)
    limit = 2 * 1024 * 1024

    async with _fake_redis(_in_memory_redis_handler(store)) as port:
        cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=2.0)
        try:
            with pytest.raises(CacheValueTooLarge) as exc_info:
                await cache.aset_bytes("k", oversize, ttl=30)
            assert exc_info.value.status == 413

            await cache.aset_bytes("k", two_mib, ttl=30, max_value_bytes=limit)
            assert await cache.aget_bytes("k", max_value_bytes=limit) == two_mib
            with pytest.raises(CacheValueTooLarge):
                await cache.aget_bytes("k")

            big = cache.namespace("big", max_value_bytes=limit)
            await big.aset_bytes("item", two_mib, ttl=30)
            assert await big.aget_bytes("item") == two_mib
            with pytest.raises(CacheValueTooLarge):
                await cache.aget_bytes("big:item")

            nested = big.namespace("nested")
            assert (
                await nested.aupdate_bytes(
                    "upd", lambda old: two_mib if old is None else old, ttl=30
                )
                == two_mib
            )
            assert (
                await nested.aupdate_bytes(
                    "upd",
                    lambda old: b"z" * limit if old == two_mib else b"bad",
                    ttl=30,
                )
                == b"z" * limit
            )

            with pytest.raises(ValueError, match="max_value_bytes"):
                cache.namespace("too_big", max_value_bytes=MAX_BULK_BYTES + 1)
            with pytest.raises(ValueError, match="max_value_bytes"):
                await cache.aset_bytes("k", b"a", ttl=30, max_value_bytes=0)
        finally:
            await cache.aclose()


async def test_redis_pop_bytes_refused_413_is_non_destructive() -> None:
    store: dict[bytes, bytes] = {}
    payload = b"p" * 200

    async with _fake_redis(_in_memory_redis_handler(store)) as port:
        cache = RedisCache(
            f"redis://127.0.0.1:{port}", timeout=2.0, max_value_bytes=512
        )
        try:
            assert await cache.apop_bytes("missing") is None
            await cache.aset_bytes("items:k", payload, ttl=30)

            narrow = cache.namespace("items", max_value_bytes=64)
            with pytest.raises(CacheValueTooLarge) as exc_info:
                await narrow.apop_bytes("k")
            assert exc_info.value.status == 413

            # Key must still exist with its original value after a refused pop.
            assert await cache.aget_bytes("items:k") == payload
            assert await cache.apop_bytes("items:k") == payload
            assert await cache.aget_bytes("items:k") is None
        finally:
            await cache.aclose()


async def test_redis_ceiling_boundary_round_trips() -> None:
    assert MAX_REDIS_VALUE_BYTES == MAX_BULK_BYTES - 64
    store: dict[bytes, bytes] = {}
    boundary = b"b" * MAX_REDIS_VALUE_BYTES

    async with _fake_redis(_in_memory_redis_handler(store)) as port:
        cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=5.0)
        try:
            with pytest.raises(ValueError, match="max_value_bytes"):
                cache.namespace("over", max_value_bytes=MAX_REDIS_VALUE_BYTES + 1)
            with pytest.raises(ValueError, match="max_value_bytes"):
                cache.namespace("raw_bulk", max_value_bytes=MAX_BULK_BYTES)

            await cache.aset_bytes(
                "max", boundary, ttl=30, max_value_bytes=MAX_REDIS_VALUE_BYTES
            )
            got = await cache.aget_bytes("max", max_value_bytes=MAX_REDIS_VALUE_BYTES)
            assert got == boundary
            popped = await cache.apop_bytes(
                "max", max_value_bytes=MAX_REDIS_VALUE_BYTES
            )
            assert popped == boundary
            assert (
                await cache.aget_bytes("max", max_value_bytes=MAX_REDIS_VALUE_BYTES)
                is None
            )
        finally:
            await cache.aclose()


def test_public_exports_and_redis_ceiling_constant() -> None:
    assert "MAX_REDIS_VALUE_BYTES" in cache_module.__all__
    assert "CacheReplyCode" in cache_module.__all__
    assert MAX_REDIS_VALUE_BYTES == 16_777_152
    assert MAX_REDIS_VALUE_BYTES == MAX_BULK_BYTES - 64
    with pytest.raises(ValueError, match="max_value_bytes"):
        RedisCache("redis://127.0.0.1:1", max_value_bytes=MAX_REDIS_VALUE_BYTES + 1)


@pytest.mark.parametrize(
    ("code", "expected_cause"),
    [
        (CacheReplyCode.LOADING, "loading"),
        (CacheReplyCode.BUSY, "loading"),
        (CacheReplyCode.MASTERDOWN, "loading"),
        (CacheReplyCode.TRYAGAIN, "loading"),
        (CacheReplyCode.CLUSTERDOWN, "loading"),
        (CacheReplyCode.WRONGPASS, "auth"),
        (CacheReplyCode.NOAUTH, "auth"),
    ],
)
async def test_unavailable_reply_codes_and_redaction(
    code: CacheReplyCode,
    expected_cause: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    detail = "key_alpha payload_beta_value"
    reply = f"-{code} {detail}\r\n".encode()
    async with _fake_redis(lambda _: reply) as port:
        cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=1.0)
        try:
            with pytest.raises(CacheUnavailable) as exc_info:
                await cache.aget_bytes("key_alpha")
            err = exc_info.value
            assert err.cause == expected_cause
            assert err.reply_code == code
            assert isinstance(err.reply_code, CacheReplyCode)
            for sensitive in ("key_alpha", "payload_beta_value"):
                assert sensitive not in (err.reply_code or "")
                assert sensitive not in str(err)
                assert sensitive not in repr(err)
                assert sensitive not in caplog.text
        finally:
            await cache.aclose()


async def test_wrongpass_handshake_exposes_reply_code_without_leaking_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    reply = b"-WRONGPASS invalid username-password pair topsecretpw\r\n"
    async with _fake_redis(lambda _: reply) as port:
        cache = RedisCache(f"redis://user:topsecretpw@127.0.0.1:{port}/0", timeout=1.0)
        try:
            with pytest.raises(CacheUnavailable) as exc_info:
                await cache.aget_bytes("secret_key_alpha")
            err = exc_info.value
            assert err.cause == "auth"
            assert err.reply_code == CacheReplyCode.WRONGPASS
            assert isinstance(err.reply_code, CacheReplyCode)
            for sensitive in ("topsecretpw", "invalid", "secret_key_alpha"):
                assert sensitive not in (err.reply_code or "")
                assert sensitive not in str(err)
                assert sensitive not in repr(err)
                assert sensitive not in caplog.text
        finally:
            await cache.aclose()


@pytest.mark.parametrize(
    "code",
    [
        CacheReplyCode.WRONGTYPE,
        CacheReplyCode.NOPERM,
        CacheReplyCode.READONLY,
        CacheReplyCode.OOM,
        CacheReplyCode.ERR,
    ],
)
async def test_command_error_reply_codes_and_redaction(
    code: CacheReplyCode,
    caplog: pytest.LogCaptureFixture,
) -> None:
    reply = f"-{code} key=secret_key_gamma payload=secret_payload_delta\r\n".encode()
    async with _fake_redis(lambda _: reply) as port:
        cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=1.0)
        try:
            with pytest.raises(CacheCommandError) as exc_info:
                await cache.aget_bytes("secret_key_gamma")
            err = exc_info.value
            assert err.kind == code
            assert err.reply_code == code
            assert isinstance(err.reply_code, CacheReplyCode)
            for sensitive in ("secret_key_gamma", "secret_payload_delta"):
                assert sensitive not in err.reply_code
                assert sensitive not in str(err)
                assert sensitive not in repr(err)
                assert sensitive not in caplog.text
        finally:
            await cache.aclose()


async def test_unknown_and_invalid_reply_codes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with _fake_redis(lambda _: b"-NOSCRIPT secret_script_payload\r\n") as port:
        cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=1.0)
        try:
            with pytest.raises(CacheCommandError) as exc_info:
                await cache.aget_bytes("secret_key")
            err = exc_info.value
            assert err.kind == "NOSCRIPT"
            assert err.reply_code == "NOSCRIPT"
            assert not isinstance(err.reply_code, CacheReplyCode)
            for sensitive in ("secret_script_payload", "secret_key"):
                assert sensitive not in err.reply_code
                assert sensitive not in str(err)
                assert sensitive not in repr(err)
                assert sensitive not in caplog.text
        finally:
            await cache.aclose()

    async with _fake_redis(lambda _: b"-bad_code secret_payload\r\n") as port:
        cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=1.0)
        try:
            with pytest.raises(CacheCommandError) as exc_info:
                await cache.aget_bytes("secret_key")
            err = exc_info.value
            assert err.kind == CacheReplyCode.ERR
            assert err.reply_code == CacheReplyCode.ERR
            for sensitive in ("bad_code", "secret_payload", "secret_key"):
                assert sensitive not in err.reply_code
                assert sensitive not in str(err)
                assert sensitive not in repr(err)
                assert sensitive not in caplog.text
        finally:
            await cache.aclose()


async def test_transport_and_direct_errors_have_none_or_normalized_reply_code() -> None:
    async with _fake_redis(lambda _: None) as port:
        cache = RedisCache(f"redis://127.0.0.1:{port}", timeout=1.0)
        try:
            with pytest.raises(CacheUnavailable) as exc_info:
                await cache.aget_bytes("k")
            assert exc_info.value.cause == "io"
            assert exc_info.value.reply_code is None
        finally:
            await cache.aclose()

    assert CacheUnavailable(cause="backend").reply_code is None
    assert CacheUnavailable(cause="auth", reply_code="WRONGPASS secret").reply_code == (
        CacheReplyCode.ERR
    )
    cmd_err = CacheCommandError(reply_code="NOPERM")
    assert cmd_err.kind == CacheReplyCode.NOPERM
    assert cmd_err.reply_code == CacheReplyCode.NOPERM
    assert CacheCommandError(reply_code="bad secret").reply_code == CacheReplyCode.ERR
