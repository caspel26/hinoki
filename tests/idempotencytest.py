"""Declarative HTTP Idempotency-Key tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from functools import partial
from pathlib import Path

import pytest

from hinoki import API, Hinoki, Public, RouteGroup, Schema, http
from hinoki.cache import CacheModule, MemoryCache
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.http import Response, Stream
from hinoki.idempotency import (
    CacheIdempotency,
    DatabaseIdempotency,
    Idempotency,
    MemoryIdempotency,
)
from hinoki.idempotency_store.models import IdempotencyKeyRow
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.runtime.kiso import KisoWorker
from hinoki.sessions import (
    MemorySessionStore,
    Session,
    SessionModule,
    SessionSettings,
)
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch


class PaymentIn(Schema):
    amount: int
    currency: str = "EUR"


class PaymentOut(Schema):
    charge_id: str
    amount: int


async def test_idempotent_replay_mismatch_validation_and_error_release() -> None:
    calls = 0
    fail_next = False
    store = MemoryIdempotency()

    @http.post(
        "/payments",
        status=201,
        access=Public("test idempotency route"),
        idempotent=Idempotency(storage=store, required=True, scope="global"),
    )
    async def create_payment(body: PaymentIn) -> PaymentOut:
        nonlocal calls
        calls += 1
        if fail_next:
            raise RuntimeError("transient backend failure")
        return PaymentOut(charge_id=f"ch_{calls}", amount=body.amount)

    @http.post(
        "/refunds",
        status=201,
        access=Public("test idempotency route"),
        idempotent=Idempotency(storage=store, scope="global"),
    )
    async def create_refund(body: PaymentIn) -> PaymentOut:
        return PaymentOut(charge_id="rf_1", amount=body.amount)

    app = Hinoki()
    app.include(create_payment, create_refund)

    async with ASGIClient(app) as client:
        # Missing key when required=True -> 400
        missing = await client.post("/payments", json={"amount": 100})
        assert missing.status == 400

        # Invalid key (whitespace / too long) -> 400
        bad = await client.post(
            "/payments",
            json={"amount": 100},
            headers={"Idempotency-Key": "bad key"},
        )
        assert bad.status == 400

        # First execution succeeds and caches response
        first = await client.post(
            "/payments",
            json={"amount": 100},
            headers={"Idempotency-Key": "key-1"},
        )
        assert first.status == 201
        assert first.body == {"charge_id": "ch_1", "amount": 100}
        assert "idempotency-replayed" not in first.headers
        assert calls == 1

        # Replay returns cached response without re-running handler
        replay = await client.post(
            "/payments",
            json={"amount": 100},
            headers={"Idempotency-Key": "key-1"},
        )
        assert replay.status == 201
        assert replay.body == {"charge_id": "ch_1", "amount": 100}
        assert replay.headers.get("idempotency-replayed") == "true"
        assert calls == 1

        # Same key with different payload -> 422
        mismatch = await client.post(
            "/payments",
            json={"amount": 200},
            headers={"Idempotency-Key": "key-1"},
        )
        assert mismatch.status == 422

        # Different route with same key is isolated by route path
        refund = await client.post(
            "/refunds",
            json={"amount": 100},
            headers={"Idempotency-Key": "key-1"},
        )
        assert refund.status == 201
        assert refund.body == {"charge_id": "rf_1", "amount": 100}

        # 5xx failure releases lock so retry with same key succeeds
        fail_next = True
        errored = await client.post(
            "/payments",
            json={"amount": 50},
            headers={"Idempotency-Key": "key-err"},
        )
        assert errored.status == 500
        assert calls == 2

        fail_next = False
        retried = await client.post(
            "/payments",
            json={"amount": 50},
            headers={"Idempotency-Key": "key-err"},
        )
        assert retried.status == 201
        assert retried.body == {"charge_id": "ch_3", "amount": 50}
        assert calls == 3


async def test_in_flight_conflict_and_wait_timeout() -> None:
    store = MemoryIdempotency()
    started = asyncio.Event()
    proceed = asyncio.Event()

    @http.post(
        "/slow",
        access=Public("test concurrent idempotency"),
        idempotent=Idempotency(storage=store, scope="global"),
    )
    async def slow(body: PaymentIn) -> PaymentOut:
        started.set()
        await proceed.wait()
        return PaymentOut(charge_id="ch_slow", amount=body.amount)

    @http.post(
        "/slow-wait",
        access=Public("test wait idempotency"),
        idempotent=Idempotency(storage=store, scope="global", wait_timeout=0.5),
    )
    async def slow_wait(body: PaymentIn) -> PaymentOut:
        started.set()
        await proceed.wait()
        return PaymentOut(charge_id="ch_wait", amount=body.amount)

    app = Hinoki()
    app.include(slow, slow_wait)

    async with ASGIClient(app) as client:
        t1 = asyncio.create_task(
            client.post(
                "/slow",
                json={"amount": 10},
                headers={"Idempotency-Key": "inflight-1"},
            )
        )
        await started.wait()
        conflict = await client.post(
            "/slow",
            json={"amount": 10},
            headers={"Idempotency-Key": "inflight-1"},
        )
        assert conflict.status == 409
        proceed.set()
        done = await t1
        assert done.status == 200

        started.clear()
        proceed.clear()
        t2 = asyncio.create_task(
            client.post(
                "/slow-wait",
                json={"amount": 20},
                headers={"Idempotency-Key": "inflight-2"},
            )
        )
        await started.wait()
        t3 = asyncio.create_task(
            client.post(
                "/slow-wait",
                json={"amount": 20},
                headers={"Idempotency-Key": "inflight-2"},
            )
        )
        await asyncio.sleep(0.05)
        proceed.set()
        res2, res3 = await asyncio.gather(t2, t3)
        assert res2.status == 200
        assert res3.status == 200
        assert res3.headers.get("idempotency-replayed") == "true"


async def test_database_and_cache_idempotency_stores(tmp_path: Path) -> None:
    db_file = tmp_path / "idemp.db"
    raw_db = await Database.connect(f"sqlite://{db_file}")
    try:
        await raw_db.aexecute(
            create_table_sql(
                IdempotencyKeyRow.__table__,
                table_state(IdempotencyKeyRow),
                "sqlite",
            )
        )
    finally:
        raw_db.close()

    db_calls = 0

    @http.post(
        "/db-op",
        access=Public("test database idempotency"),
        atomic=True,
        idempotent=Idempotency(storage=DatabaseIdempotency(), scope="global"),
    )
    async def db_op(body: PaymentIn) -> PaymentOut:
        nonlocal db_calls
        db_calls += 1
        return PaymentOut(charge_id=f"db_{db_calls}", amount=body.amount)

    cache_calls = 0

    @http.post(
        "/cache-op",
        access=Public("test cache idempotency"),
        idempotent=Idempotency(storage=CacheIdempotency(), scope="global"),
    )
    async def cache_op(body: PaymentIn) -> PaymentOut:
        nonlocal cache_calls
        cache_calls += 1
        return PaymentOut(charge_id=f"cache_{cache_calls}", amount=body.amount)

    app = Hinoki(
        modules=[DatabaseModule(f"sqlite://{db_file}"), CacheModule(MemoryCache())]
    )
    app.include(db_op, cache_op)

    async with ASGIClient(app) as client:
        r1 = await client.post(
            "/db-op", json={"amount": 7}, headers={"Idempotency-Key": "db-1"}
        )
        r2 = await client.post(
            "/db-op", json={"amount": 7}, headers={"Idempotency-Key": "db-1"}
        )
        assert r1.body == r2.body == {"charge_id": "db_1", "amount": 7}
        assert r2.headers.get("idempotency-replayed") == "true"
        assert db_calls == 1

        c1 = await client.post(
            "/cache-op", json={"amount": 9}, headers={"Idempotency-Key": "c-1"}
        )
        c2 = await client.post(
            "/cache-op", json={"amount": 9}, headers={"Idempotency-Key": "c-1"}
        )
        assert c1.body == c2.body == {"charge_id": "cache_1", "amount": 9}
        assert c2.headers.get("idempotency-replayed") == "true"
        assert cache_calls == 1


def test_route_group_api_inheritance_stream_refusal_and_openapi() -> None:
    policy = Idempotency(storage=MemoryIdempotency(), required=True)
    group = RouteGroup("/orders", idempotent=policy)

    @group.post("", access=Public("test group post"))
    async def create_order() -> dict[str, str]:
        return {"ok": "1"}

    @group.get("", access=Public("test group get"))
    async def list_orders() -> list[str]:
        return []

    class OrdersAPI(API, path="/v2/orders", idempotent=policy):
        @http.post("", access=Public("test api post"))
        async def create(self) -> dict[str, str]:
            return {"ok": "2"}

    app = Hinoki()
    app.include(group, OrdersAPI)
    doc = app.openapi()
    post_params = doc["paths"]["/orders"]["post"]["parameters"]
    assert any(p["name"] == "Idempotency-Key" and p["required"] for p in post_params)
    assert "parameters" not in doc["paths"]["/orders"]["get"]
    v2_params = doc["paths"]["/v2/orders"]["post"]["parameters"]
    assert any(p["name"] == "Idempotency-Key" for p in v2_params)

    @http.post(
        "/stream",
        access=Public("test stream refusal"),
        idempotent=policy,
    )
    async def bad_stream() -> Stream:
        async def gen() -> AsyncIterator[bytes]:
            yield b"hi"

        return Stream(gen())

    bad_app = Hinoki()
    with pytest.raises(RegistrationError, match="idempotent="):
        bad_app.include(bad_stream)


async def test_kiso_claims_and_replays_on_routes_the_native_path_could_serve() -> None:
    calls: list[str] = []
    policy = Idempotency(storage=MemoryIdempotency(), required=True)

    @http.post("/charge", idempotent=policy)
    async def charge(body: PaymentIn) -> PaymentOut:
        calls.append("charge")
        return PaymentOut(charge_id=str(len(calls)), amount=body.amount)

    @http.post("/charge-sync", idempotent=policy)
    def charge_sync(body: PaymentIn) -> PaymentOut:
        calls.append("sync")
        return PaymentOut(charge_id=str(len(calls)), amount=body.amount)

    @http.delete("/thing", idempotent=policy)
    async def remove() -> None:
        calls.append("remove")

    worker = KisoWorker(Hinoki(include=[charge, charge_sync, remove]), "127.0.0.1", 0)
    port = await worker.start()
    try:
        key = "Idempotency-Key: k1\r\n"
        for method, path, body in (
            ("POST", "/charge", b'{"amount": 5}'),
            ("POST", "/charge-sync", b'{"amount": 5}'),
            ("DELETE", "/thing", b""),
        ):
            send = partial(fetch, port, method, path, body=body)
            json_type = f"Content-Length: {len(body)}\r\n"
            if body:
                json_type += "Content-Type: application/json\r\n"
            before = len(calls)
            first = await send(extra=key + json_type)
            again = await send(extra=key + json_type)
            missing = await send(extra=json_type)
            assert len(calls) == before + 1, path
            assert again.status == first.status
            assert again.body == first.body
            assert again.header("idempotency-replayed") == "true"
            assert missing.status == 400
    finally:
        await worker.stop()


async def test_a_session_cookie_is_neither_stored_nor_replayed() -> None:
    class Recording(MemoryIdempotency):
        stored: tuple[tuple[str, str], ...] = ()

        async def complete(
            self,
            storage_key: str,
            request_hash: str,
            status: int,
            headers: tuple[tuple[str, str], ...],
            body: bytes,
            ttl: int,
        ) -> None:
            self.stored = headers
            await super().complete(
                storage_key, request_hash, status, headers, body, ttl
            )

    store = Recording()

    @http.post(
        "/sign-in",
        access=Public("sign in route"),
        idempotent=Idempotency(storage=store),
    )
    async def sign_in(session: Session) -> Response:
        await session.rotate()
        session["user"] = "ana"
        return Response(201, b"{}", [("Set-Cookie", "theme=dark"), ("x-kept", "yes")])

    settings = SessionSettings(csrf_secret=b"t" * 32)
    app = Hinoki(
        include=[sign_in], modules=[SessionModule(MemorySessionStore(), settings)]
    )
    async with ASGIClient(app) as client:
        headers = {"Idempotency-Key": "sign-in-1"}
        first = await client.post("/sign-in", headers=headers)
        again = await client.post("/sign-in", headers=headers)
    assert "hinoki_session=" in first.headers["set-cookie"]
    assert "set-cookie" not in {name.lower() for name, _ in store.stored}
    assert (again.status, again.headers["idempotency-replayed"]) == (201, "true")
    assert again.headers["x-kept"] == "yes"
    assert "set-cookie" not in again.headers
