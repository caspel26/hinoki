"""``Access(user=...)``: the application's user is loaded once per request for a
verified caller, on the Python pipeline, both Rust-admitted native paths,
WebSockets and generated CRUD."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from hinoki import (
    API,
    UNSET,
    Access,
    Caller,
    Hinoki,
    Schema,
    Unset,
    core,
    crud,
    errors,
    http,
)
from hinoki.__main__ import main
from hinoki.ai.mcpapp import expose_as_mcp
from hinoki.auth import AnyOf, BearerAuth
from hinoki.crypto import ClaimsJWTAuth, JWTKey
from hinoki.db import Database, DatabaseModule
from hinoki.errors import Forbidden, RegistrationError, UnknownUser
from hinoki.events import AuthRejected, Handlers
from hinoki.orm import Model, QuerySet, field, use_database
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.ratelimit import RateLimitContext
from hinoki.resources import (
    CrudDeclaration,
    RowScope,
    UserLookup,
    access_user_type,
    from_user,
    lookup_user,
)
from hinoki.runtime import RuntimeConfig
from hinoki.runtime.crudplan import select_crud_plan
from hinoki.runtime.kiso import KisoWorker
from hinoki.runtime.nativelane import user_resolver_refusal
from hinoki.runtime.pipeline import Pipeline
from hinoki.testing import ASGIClient
from tests.kisoservertest import Received, fetch, record_lanes
from tests.providers import TokenAuth

SECRET = b"u" * 32


class Account(Model, table="ur_accounts"):
    id: str = field(primary_key=True, max_length=32)
    subject: str = field(unique=True, max_length=64)
    tenant_id: str = field(max_length=32)
    region: str = field(max_length=8, default="emea")
    active: bool = True


class Loose(Model, table="ur_loose"):
    id: str = field(primary_key=True, max_length=32)
    name: str = field(max_length=32)


class Ticket(Model, table="ur_tickets"):
    id: int = field(primary_key=True)
    title: str = field(max_length=32, default="")


class Invoice(Model, table="ur_invoices"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    tenant_id: str = field(max_length=32)
    owner_id: str = field(max_length=32)
    title: str = field(max_length=60)
    region: str = field(max_length=8, default="")


class InvoiceOut(Schema):
    id: UUID
    tenant_id: str
    owner_id: str
    title: str
    region: str


class InvoiceIn(Schema):
    title: str


class InvoicePatch(Schema):
    title: str | Unset = UNSET


class PlainItemPatch(Schema):
    label: str | Unset = UNSET


class Tokens(ClaimsJWTAuth):
    keys = (JWTKey(None, "HS256", SECRET),)
    issuer = "https://issuer.example"
    audience = "notes"


class Spy:
    """A resolver that counts its calls and delegates."""

    def __init__(self, inner: Callable[[Caller[Any]], Awaitable[object | None]]):
        self.inner = inner
        self.calls = 0
        self.seen: list[Caller[Any]] = []

    async def __call__(self, caller: Caller[Any]) -> object | None:
        self.calls += 1
        self.seen.append(caller)
        return await self.inner(caller)


def make_token(**changes: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": "sub-alice",
        "scopes": ["notes:read"],
        "iss": Tokens.issuer,
        "aud": Tokens.audience,
        "iat": now,
        "exp": now + 600,
    }
    claims.update(changes)
    claims = {k: v for k, v in claims.items() if v is not None}
    return core.jwt_encode(core.encode_json(claims), (None, "HS256", SECRET, False))


def auth(**changes: Any) -> dict[str, str]:
    return {"authorization": f"Bearer {make_token(**changes)}"}


def raw(**changes: Any) -> str:
    return f"authorization: Bearer {make_token(**changes)}\r\n"


@pytest.fixture
async def url(tmp_path: Path) -> str:
    target = f"sqlite://{tmp_path / 'users.sqlite3'}"
    database = await Database.connect(target, max_size=1, wait=1)
    try:
        for model in (Account, Loose, Invoice, Ticket):
            await database.aexecute(
                create_table_sql(model.__table__, table_state(model), "sqlite")
            )
        with use_database(database):
            await Account.acreate(id="acc-alice", subject="sub-alice", tenant_id="acme")
            await Account.acreate(id="acc-bob", subject="sub-bob", tenant_id="globex")
            await Account.acreate(
                id="acc-eve", subject="sub-eve", tenant_id="acme", active=False
            )
            await Ticket.acreate(id=7, title="seven")
            await Invoice.acreate(tenant_id="acme", owner_id="acc-alice", title="A1")
            await Invoice.acreate(tenant_id="globex", owner_id="acc-bob", title="B1")
    finally:
        database.close()
    return target


def counting(resolver: Callable[..., Any] | None = None) -> Spy:
    return Spy(resolver or lookup_user(Account, "subject"))


def app_of(spy: Spy, url: str, *, permissions: list[str] | None = None) -> Hinoki:
    member = Access(Tokens(), permissions or ["notes:read"], user=spy)

    @http.get("/me", access=member)
    async def me(request: http.Request, caller: Caller[Account]) -> dict[str, Any]:
        return {
            "account": caller.user.id,
            "same": request.user is caller,
            "permissions": sorted(caller.permissions),
        }

    return Hinoki(include=[me], modules=[DatabaseModule(url)])


async def test_the_resolved_user_reaches_the_handler_once_per_request(url: str) -> None:
    spy = counting()
    async with ASGIClient(app_of(spy, url)) as client:
        first = await client.get("/me", headers=auth())
        second = await client.get("/me", headers=auth(sub="sub-bob"))
    assert first.status == 200
    assert first.body == {
        "account": "acc-alice",
        "same": True,
        "permissions": ["notes:read"],
    }
    assert second.body["account"] == "acc-bob"
    assert spy.calls == 2
    assert spy.seen[0].user is None  # the resolver sees the verified caller


async def test_an_unknown_subject_is_refused(url: str) -> None:
    spy = counting()
    async with ASGIClient(app_of(spy, url)) as client:
        unknown = await client.get("/me", headers=auth(sub="nobody"))
    assert unknown.status == 403
    assert unknown.body["error"] == "unknown_user"
    assert spy.calls == 1
    assert issubclass(UnknownUser, Forbidden)


async def test_listeners_hear_unknown_user(url: str) -> None:
    seen: list[AuthRejected] = []
    handlers = Handlers("audit")

    @handlers.after_commit(AuthRejected)
    async def rejected(event: AuthRejected) -> None:
        seen.append(event)

    spy = counting()
    member = Access(Tokens(), ["notes:read"], user=spy)

    @http.get("/me", access=member)
    async def me(caller: Caller[Account]) -> dict[str, str]:
        return {"id": caller.user.id}

    app = Hinoki(include=[me], modules=[DatabaseModule(url)], events=[handlers])
    async with ASGIClient(app) as client:
        reply = await client.get("/me", headers=auth(sub="nobody"))
    assert reply.status == 403
    assert seen == [AuthRejected("unknown_user", "/me", "GET")]


async def test_no_credential_or_missing_permission_never_calls_the_resolver(
    url: str,
) -> None:
    spy = counting()
    async with ASGIClient(app_of(spy, url, permissions=["notes:write"])) as client:
        anonymous = await client.get("/me")
        forged = await client.get("/me", headers={"authorization": "Bearer a.b.c"})
        wrong_audience = await client.get("/me", headers=auth(aud="elsewhere"))
        read_only = await client.get("/me", headers=auth())
    assert (anonymous.status, forged.status, wrong_audience.status) == (401, 401, 401)
    assert read_only.status == 403
    assert read_only.body["error"] == "forbidden"
    assert spy.calls == 0


@pytest.mark.parametrize(
    ("claims", "found"),
    [
        ({"uid": "sub-bob"}, True),
        ({}, False),
        ({"uid": 7}, False),
        ({"uid": ""}, False),
    ],
)
async def test_lookup_user_can_key_on_a_claim(
    url: str, claims: dict[str, Any], found: bool
) -> None:
    member = Access(Tokens(), user=lookup_user(Account, "subject", claim="uid"))

    @http.get("/me", access=member)
    async def me(caller: Caller[Account]) -> dict[str, str]:
        return {"id": caller.user.id}

    app = Hinoki(include=[me], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        reply = await client.get("/me", headers=auth(**claims))
    assert reply.status == (200 if found else 403)
    if found:
        assert reply.body == {"id": "acc-bob"}
    else:
        assert reply.body["error"] == "unknown_user"


def test_declaration_errors() -> None:
    class Abstract(Model, abstract=True):
        name: str

    with pytest.raises(RegistrationError, match="primary key or a unique"):
        lookup_user(Loose, "name")
    with pytest.raises(RegistrationError, match="no column"):
        lookup_user(Account, "missing")
    with pytest.raises(RegistrationError, match="abstract"):
        lookup_user(Abstract, "name")
    with pytest.raises(RegistrationError, match="Model subclass"):
        lookup_user(dict, "id")  # type: ignore[type-var]
    with pytest.raises(RegistrationError, match="text, integer or uuid"):
        lookup_user(Account, "active")
    with pytest.raises(TypeError, match="callable"):
        Access(Tokens(), user="subject")  # type: ignore[arg-type]

    class Unhashable:
        __hash__ = None  # type: ignore[assignment]

        def __call__(self, caller: Caller[Any]) -> None: ...

    with pytest.raises(TypeError, match="hashable"):
        Access(Tokens(), user=Unhashable())
    assert Access(Tokens()).user is None
    assert hash(Access(Tokens(), user=lookup_user(Account, "id"))) is not None


async def test_the_primary_key_is_a_valid_lookup_column(url: str) -> None:
    member = Access(Tokens(), user=lookup_user(Account, "id"))

    @http.get("/me", access=member)
    async def me(caller: Caller[Account]) -> dict[str, str]:
        return {"subject": caller.user.subject}

    app = Hinoki(include=[me], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        reply = await client.get("/me", headers=auth(sub="acc-bob"))
    assert reply.body == {"subject": "sub-bob"}


@pytest.mark.parametrize("subject", ["9" * 23, "9" * 5000, "9223372036854775808"])
async def test_an_integer_subject_out_of_range_is_an_unknown_user(
    url: str, subject: str
) -> None:
    member = Access(Tokens(), user=lookup_user(Ticket, "id"))

    @http.get("/me", access=member)
    async def me(caller: Caller[Ticket]) -> dict[str, str]:
        return {"title": caller.user.title}

    app = Hinoki(include=[me], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        reply = await client.get("/me", headers=auth(sub=subject))
        found = await client.get("/me", headers=auth(sub="7"))
    assert (reply.status, reply.body["error"]) == (403, "unknown_user")
    assert found.body == {"title": "seven"}


async def test_one_row_answers_to_one_subject_spelling(url: str) -> None:
    lookup_int = lookup_user(Ticket, "id")
    lookup_uuid = lookup_user(Invoice, "id")
    database = await Database.connect(url, max_size=1, wait=1)
    try:
        with use_database(database):
            invoice = await Invoice.aget(owner_id="acc-alice")
            canonical = str(invoice.id)
            for spelling in ("007", "0007", "+7", "\u0667", "7 "):
                assert await lookup_int(Caller(spelling, None)) is None
            by_text = await lookup_int(Caller("7", None))
            by_number = await lookup_int(Caller(cast("Any", 7), None))
            assert by_text is not None and by_text.title == "seven"
            assert by_number is not None and by_number.title == "seven"
            assert await lookup_int(Caller(cast("Any", 2**70), None)) is None
            for spelling in (
                canonical.replace("-", ""),
                "{" + canonical + "}",
                "urn:uuid:" + canonical,
            ):
                assert await lookup_uuid(Caller(spelling, None)) is None
            for spelling in (canonical.upper(), canonical):
                found = await lookup_uuid(Caller(spelling, None))
                assert found is not None and found.id == invoice.id
    finally:
        database.close()


async def test_a_resolver_401_carries_the_challenge_and_unknown_user_is_heard(
    url: str,
) -> None:
    async def expired(caller: Caller[Any]) -> object:
        raise errors.Unauthorized()

    async def gone(caller: Caller[Any]) -> object:
        raise UnknownUser()

    heard: list[str] = []
    handlers = Handlers("audit")

    @handlers.after_commit(AuthRejected)
    async def rejected(event: AuthRejected) -> None:
        heard.append(event.reason)

    for resolver in (expired, gone):
        member = Access(Tokens(), user=resolver)

        @http.get("/me", access=member)
        async def me(caller: Caller[Any]) -> dict[str, str]:
            return {}

        app = Hinoki(include=[me], modules=[DatabaseModule(url)], events=[handlers])
        async with ASGIClient(app) as client:
            reply = await client.get("/me", headers=auth())
        if resolver is expired:
            assert reply.status == 401
            assert reply.headers["www-authenticate"] == "Bearer"
        else:
            assert reply.status == 403
    assert heard == ["invalid", "unknown_user"]


def test_a_caller_subclass_keeps_its_type_and_fields_when_admitted() -> None:
    @dataclass(frozen=True, init=False)
    class Staff(Caller[Any]):
        badge: str = ""

        def __init__(self, id: str, badge: str) -> None:
            super().__init__(id, None, permissions=["p"])
            object.__setattr__(self, "badge", badge)

    admitted = Staff("s1", "b-9")._with_user("who")
    assert type(admitted) is Staff
    assert (admitted.id, admitted.badge, admitted.user) == ("s1", "b-9", "who")
    assert admitted.permissions == frozenset({"p"})


async def refused_as(resolver: Callable[..., Any], url: str) -> Any:
    member = Access(Tokens(), user=resolver)

    @http.get("/me", access=member)
    async def me(caller: Caller[Any]) -> dict[str, str]:
        return {"user": str(caller.user)}

    app = Hinoki(include=[me], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        return await client.get("/me", headers=auth())


async def test_a_resolver_refusal_is_its_own_answer(url: str) -> None:
    async def disabled(caller: Caller[Any]) -> object:
        raise Forbidden("This account is disabled.")

    async def expired(caller: Caller[Any]) -> object:
        raise errors.Unauthorized()

    forbidden = await refused_as(disabled, url)
    unauthorized = await refused_as(expired, url)
    assert (forbidden.status, unauthorized.status) == (403, 401)
    assert forbidden.body["error"] == "forbidden"


async def test_returning_a_caller_is_a_server_error(
    url: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def wrong(caller: Caller[Any]) -> object:
        return caller

    with caplog.at_level(logging.ERROR):
        reply = await refused_as(wrong, url)
    assert reply.status == 500


async def test_plain_def_async_def_and_callable_object_resolvers(url: str) -> None:
    def plain(caller: Caller[Any]) -> object:
        return {"id": caller.id}

    async def asynchronous(caller: Caller[Any]) -> object:
        return {"id": caller.id}

    class Called:
        def __call__(self, caller: Caller[Any]) -> object:
            return {"id": caller.id}

    class CalledAsync:
        async def __call__(self, caller: Caller[Any]) -> object:
            return {"id": caller.id}

    for resolver in (plain, asynchronous, Called(), CalledAsync()):
        reply = await refused_as(resolver, url)
        assert reply.status == 200, resolver
        assert "sub-alice" in reply.body["user"]


class Staff(BearerAuth[None]):
    def __init__(self, names: dict[str, str]) -> None:
        super().__init__()
        self.names = names

    async def resolve_token(self, token: str) -> Caller[None] | None:
        name = self.names.get(token)
        return None if name is None else Caller(id=name, user=None)


async def test_any_of_resolves_each_providers_caller(url: str) -> None:
    spy = counting()
    member = Access(
        AnyOf(
            Staff({"a": "sub-alice"}), Staff({"b": "sub-bob"}), on_invalid="continue"
        ),
        user=spy,
    )

    @http.get("/me", access=member)
    async def me(caller: Caller[Account]) -> dict[str, str]:
        return {"id": caller.user.id}

    app = Hinoki(include=[me], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        first = await client.get("/me", headers={"authorization": "Bearer a"})
        second = await client.get("/me", headers={"authorization": "Bearer b"})
    assert (first.body["id"], second.body["id"]) == ("acc-alice", "acc-bob")
    assert spy.calls == 2


async def test_the_rate_limit_sees_the_user_and_unknown_users_skip_it(
    url: str,
) -> None:
    counted: list[str] = []

    class Limit:
        async def check(self, context: RateLimitContext) -> None:
            assert context.caller is not None
            counted.append(context.caller.user.id)

    spy = counting()
    member = Access(Tokens(), user=spy)

    @http.get("/limited", access=member, rate_limit=Limit())
    async def limited() -> dict[str, str]:
        return {}

    app = Hinoki(include=[limited], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        assert (await client.get("/limited", headers=auth())).status == 200
        assert (await client.get("/limited", headers=auth(sub="x"))).status == 403
    assert counted == ["acc-alice"]


async def test_a_websocket_resolves_per_authorization_and_refuses_unknown(
    url: str,
) -> None:
    spy = counting()
    member = Access(Tokens(), user=spy)
    got: list[str] = []

    @http.websocket("/live", access=member)
    async def live(socket: http.WebSocket, caller: Caller[Account]) -> None:
        got.append(caller.user.id)

    app = Hinoki(include=[live], modules=[DatabaseModule(url)])

    async def connect(sub: str) -> list[dict[str, Any]]:
        sent: list[dict[str, Any]] = []
        inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        inbox.put_nowait({"type": "websocket.connect"})
        scope = {
            "type": "websocket",
            "path": "/live",
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"authorization", f"Bearer {make_token(sub=sub)}".encode()),
            ],
            "subprotocols": [],
        }

        async def send(event: dict[str, Any]) -> None:
            sent.append(event)

        inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
        async with ASGIClient(app) as client:
            await asyncio.wait_for(client.adapter(scope, inbox.get, send), 5)
        return sent

    accepted = await connect("sub-alice")
    refused = await connect("nobody")
    assert accepted[0]["type"] == "websocket.accept"
    assert got == ["acc-alice"]
    assert [event["type"] for event in refused] == ["websocket.close"]
    assert spy.calls == 2


# CRUD -------------------------------------------------------------------


member_access = Access(Tokens(), user=lookup_user(Account, "subject"))
invoice_scope: RowScope[Invoice, Account] = RowScope.by(
    Invoice, "tenant_id", from_user("tenant_id")
)


@crud(
    Invoice,
    path="/invoices",
    read=InvoiceOut,
    create=InvoiceIn,
    update=InvoicePatch,
    delete=True,
    access=member_access,
    owner="owner_id",
    scope=invoice_scope,
    assign={"region": from_user("region")},
)
class Invoices(API):
    pass


def crud_app(url: str) -> Hinoki:
    return Hinoki(include=[Invoices], modules=[DatabaseModule(url)])


async def test_generated_crud_scopes_to_the_resolved_account(url: str) -> None:
    async with ASGIClient(crud_app(url)) as client:
        alice = auth()
        bob = auth(sub="sub-bob")
        listed = await client.get("/invoices", headers=alice)
        assert [item["title"] for item in listed.body["items"]] == ["A1"]
        created = await client.post("/invoices", json={"title": "A2"}, headers=alice)
        assert created.status == 201
        assert created.body["tenant_id"] == "acme"
        assert created.body["region"] == "emea"
        assert created.body["owner_id"] == "acc-alice"
        item = created.body["id"]
        assert (await client.get(f"/invoices/{item}", headers=bob)).status == 404
        assert (
            await client.patch(f"/invoices/{item}", json={"title": "x"}, headers=bob)
        ).status == 404
        assert (await client.delete(f"/invoices/{item}", headers=bob)).status == 404
        assert (await client.delete(f"/invoices/{item}", headers=alice)).status == 204
        gone = await client.get("/invoices", headers=auth(sub="nobody"))
        assert gone.status == 403
        assert gone.body["error"] == "unknown_user"


class Other(Model, table="ur_other"):
    id: str = field(primary_key=True, max_length=8)


def test_hooks_typed_from_the_resolver_register_and_a_mismatch_is_refused() -> None:
    @crud(
        Invoice,
        path="/good",
        read=InvoiceOut,
        access=member_access,
        scope=invoice_scope,
    )
    class Good(API):
        def get_queryset(self, caller: Caller[Account]) -> QuerySet[Invoice]:
            return Invoice.all()

    assert Good.__name__ == "Good"
    with pytest.raises(RegistrationError, match="Caller"):

        @crud(
            Invoice,
            path="/bad",
            read=InvoiceOut,
            access=member_access,
            scope=invoice_scope,
        )
        class Bad(API):
            def get_queryset(self, caller: Caller[Other]) -> QuerySet[Invoice]:
                return Invoice.all()


def test_the_user_type_comes_from_the_resolver() -> None:
    async def typed(caller: Caller[Any]) -> Account | None:
        return None

    def returns_awaitable(caller: Caller[Any]) -> Awaitable[Account | None]:
        raise NotImplementedError

    def untyped(caller):  # type: ignore[no-untyped-def]
        ...

    assert access_user_type(member_access) is Account
    assert access_user_type(Access(Tokens(), user=typed)) is Account
    assert access_user_type(Access(Tokens(), user=returns_awaitable)) is Account
    assert access_user_type(Access(Tokens(), user=untyped)) is Any
    assert access_user_type(Access(Tokens())) is type(None)


# Native lane and generated CRUD plan -------------------------------------


def lane_app(spy: Spy, url: str, **options: Any) -> Hinoki:
    member = Access(Tokens(), ["notes:read"], user=spy)

    @http.get("/direct", access=member)
    async def direct(caller: Caller[Account]) -> dict[str, str]:
        return {"id": caller.user.id}

    @http.post("/guarded", access=member)
    async def guarded(data: InvoiceIn, caller: Caller[Account]) -> dict[str, str]:
        return {"id": caller.user.id, "title": data.title}

    return Hinoki(include=[direct, guarded], modules=[DatabaseModule(url)], **options)


def normal(received: Received) -> tuple[int, list[tuple[str, str]], bytes]:
    headers = [(k, v) for k, v in received.headers if k not in {"x-request-id", "date"}]
    return (
        received.status,
        headers,
        re.sub(rb"[0-9a-f]{32}", b"<id>", received.body),
    )


async def serve_both(
    url: str, *, native: bool, events: list[Handlers] | None = None
) -> tuple[list[tuple[int, list[tuple[str, str]], bytes]], int, int]:
    spy = counting()
    app = lane_app(spy, url, **({"events": events} if events else {}))
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=native)
    port = await worker.start()
    record_lanes(worker)
    json_head = "content-type: application/json\r\ncontent-length: 13\r\n"
    answers = []
    try:
        for sub in ("sub-alice", "nobody"):
            extra = raw(sub=sub)
            answers.append(normal(await fetch(port, "GET", "/direct", extra)))
            answers.append(
                normal(
                    await fetch(
                        port,
                        "POST",
                        "/guarded",
                        extra + json_head,
                        body=b'{"title":"t"}',
                    )
                )
            )
        before = spy.calls
        # A permission Rust refuses by itself never reaches the resolver.
        refused = await fetch(port, "GET", "/direct", raw(scopes=["other"]))
        assert refused.status == 403
        assert refused.json()["error"] == "forbidden"
        assert spy.calls == before
    finally:
        await worker.stop()
    return answers, spy.calls, before


async def test_rust_admitted_callers_are_resolved_like_python_ones(url: str) -> None:
    native, native_calls, _ = await serve_both(url, native=True)
    python, python_calls, _ = await serve_both(url, native=False)
    assert native == python
    assert [item[0] for item in native] == [200, 200, 403, 403]
    assert b"unknown_user" in native[2][2] and b"unknown_user" in native[3][2]
    assert native_calls == python_calls == 4  # exactly one lookup per request


@pytest.mark.parametrize("native", [True, False])
async def test_a_resolver_401_carries_the_challenge_on_both_lanes(
    url: str, native: bool
) -> None:
    async def expired(caller: Caller[Any]) -> object:
        raise errors.Unauthorized()

    member = Access(Tokens(), ["notes:read"], user=expired)

    @http.get("/direct", access=member)
    async def direct(caller: Caller[Any]) -> dict[str, str]:
        return {}

    app = Hinoki(include=[direct], modules=[DatabaseModule(url)])
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=native)
    port = await worker.start()
    record_lanes(worker)
    try:
        reply = await fetch(port, "GET", "/direct", raw())
    finally:
        await worker.stop()
    assert reply.status == 401
    assert ("www-authenticate", "Bearer") in reply.headers


async def test_an_auth_rejected_listener_keeps_the_same_answers(url: str) -> None:
    handlers = Handlers("audit")
    heard: list[str] = []

    @handlers.after_commit(AuthRejected)
    async def rejected(event: AuthRejected) -> None:
        heard.append(event.reason)

    listening, _, _ = await serve_both(url, native=True, events=[handlers])
    plain, _, _ = await serve_both(url, native=False)
    assert listening == plain
    assert "unknown_user" in heard


async def test_a_resolver_that_needs_a_task_takes_the_route_off_auth_direct(
    url: str,
) -> None:
    async def slow(caller: Caller[Any]) -> object:
        async with asyncio.timeout(5):
            return await Account.aget_or_none(subject=caller.id)

    stock = Access(Tokens(), user=lookup_user(Account, "subject"))
    timed = Access(Tokens(), user=slow)

    @http.get("/stock", access=stock)
    async def stock_route(caller: Caller[Account]) -> dict[str, str]:
        return {"id": caller.user.id}

    @http.get("/timed", access=timed)
    async def timed_route(caller: Caller[Account]) -> dict[str, str]:
        return {"id": caller.user.id}

    app = Hinoki(include=[stock_route, timed_route], modules=[DatabaseModule(url)])
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=True)
    port = await worker.start()
    lane = worker.lane
    assert lane is not None
    try:
        bindings = lane.pipeline.bindings
        in_task = {bindings[a].route.path for a in lane.in_task}
        direct = {bindings[a].route.path for a in lane.auth_direct}
        assert in_task == {"/timed"}
        assert "/timed" not in direct
        assert "/stock" in direct
        assert (await fetch(port, "GET", "/stock", raw())).json() == {"id": "acc-alice"}
        assert (await fetch(port, "GET", "/timed", raw())).json() == {"id": "acc-alice"}
        unknown = await fetch(port, "GET", "/timed", raw(sub="nobody"))
        assert unknown.status == 403
    finally:
        await worker.stop()


def test_provability_of_each_kind_of_resolver() -> None:
    async def orm_only(caller: Caller[Any]) -> object:
        return await Account.aget_or_none(subject=caller.id)

    async def uses_timeout(caller: Caller[Any]) -> object:
        async with asyncio.timeout(1):
            return None

    class Mine(UserLookup[Account]):
        async def __call__(self, caller: Caller[Any]) -> Account | None:
            async with asyncio.timeout(1):
                return None

    class Replaced(Model, table="ur_replaced"):
        id: str = field(primary_key=True, max_length=8)
        subject: str = field(unique=True, max_length=8)

        @classmethod
        async def aget_or_none(cls, **conditions: Any) -> Any:
            return await super().aget_or_none(**conditions)

    assert user_resolver_refusal(lookup_user(Account, "subject"), None) is None
    assert user_resolver_refusal(orm_only, None) is None
    assert user_resolver_refusal(lambda _caller: None, None) is None
    assert user_resolver_refusal(uses_timeout, None) is not None
    assert user_resolver_refusal(Mine(Account, "subject"), None) is not None
    reason = user_resolver_refusal(lookup_user(Replaced, "subject"), None)
    assert reason is not None and "read path" in reason


# A native CRUD plan never runs a resolver ------------------------------------


class PlainItem(Model, table="ur_plain_items"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    account_id: str
    label: str


class PlainItemOut(Schema):
    id: UUID
    account_id: str
    label: str


class PlainItemIn(Schema):
    label: str


def plain_api(access: Access, path: str, name: str) -> CrudDeclaration:
    return crud(
        PlainItem,
        name=name,
        path=path,
        read=PlainItemOut,
        create=PlainItemIn,
        update=PlainItemPatch,
        delete=True,
        access=access,
        scope=RowScope.by_caller(PlainItem, "account_id"),
    )


async def test_native_crud_with_a_resolver_runs_in_python_and_refuses_unknown(
    tmp_path: Path,
) -> None:
    target = f"sqlite://{tmp_path / 'plain.sqlite3'}"
    database = await Database.connect(target, max_size=1, wait=1)
    try:
        for model in (Account, PlainItem):
            await database.aexecute(
                create_table_sql(model.__table__, table_state(model), "sqlite")
            )
        with use_database(database):
            await Account.acreate(id="a1", subject="sub-alice", tenant_id="acme")
            await PlainItem.acreate(account_id="sub-alice", label="mine")
            await PlainItem.acreate(account_id="nobody", label="orphan")
    finally:
        database.close()
    spy = counting()
    resolved = plain_api(Access(Tokens(), user=spy), "/resolved", "Resolved")
    bare = plain_api(Access(Tokens()), "/bare", "Bare")
    app = Hinoki(include=[resolved, bare], modules=[DatabaseModule(target)])
    pipeline = Pipeline(app)
    reasons = {
        binding.route.path: select_crud_plan(binding, pipeline)
        for binding in pipeline.bindings
        if binding.route.path.startswith(("/resolved", "/bare"))
    }
    for path, (selection, reason) in reasons.items():
        if path.startswith("/resolved"):
            assert (selection, reason) == (None, "user_resolver")
        else:
            assert selection is not None, (path, reason)

    answers: list[list[int]] = []
    for native in (True, False):
        spy.calls = 0
        worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=native)
        port = await worker.start()
        try:
            item = "00000000-0000-4000-8000-000000000001"
            steps = (
                ("GET", "/resolved", b""),
                ("GET", f"/resolved/{item}", b""),
                ("POST", "/resolved", b'{"label":"x"}'),
                ("PATCH", f"/resolved/{item}", b'{"label":"x"}'),
                ("DELETE", f"/resolved/{item}", b""),
            )
            statuses = []
            for method, path, body in steps:
                head = (
                    f"content-type: application/json\r\ncontent-length: {len(body)}\r\n"
                    if body
                    else ""
                )
                answer = await fetch(
                    port, method, path, raw(sub="ghost") + head, body=body
                )
                assert answer.json()["error"] == "unknown_user"
                statuses.append(answer.status)
            answers.append(statuses)
            assert spy.calls == len(steps)
            known = await fetch(port, "GET", "/resolved", raw())
            assert known.status == 200
        finally:
            await worker.stop()
    assert answers[0] == answers[1] == [403] * 5


def routes_app() -> Hinoki:
    resolved = plain_api(
        Access(Tokens(), user=lookup_user(Account, "subject")),
        "/resolved",
        "Resolved",
    )
    bare = plain_api(Access(Tokens()), "/bare", "Bare")
    return Hinoki(
        include=[resolved, bare],
        modules=[DatabaseModule("sqlite:///user-resolver-unused.sqlite3")],
    )


def test_routes_lanes_show_the_user_resolver_fallback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = "tests.userresolvertest:routes_app"
    assert main(["routes", target, "--format", "json"]) == 0
    found = {
        (item["method"], item["path"]): (item["lane"], item["lane_reason"])
        for item in json.loads(capsys.readouterr().out)
    }
    assert found[("GET", "/resolved")] == ("python", "user_resolver")
    assert found[("DELETE", "/resolved/{item_id}")] == ("python", "user_resolver")
    assert found[("GET", "/bare")] == ("native", "eligible")
    assert main(["routes", target, "--lanes", "--path", "/resolved"]) == 0
    assert "[python: user_resolver]" in capsys.readouterr().out


async def test_an_mcp_tool_call_resolves_once_per_request_it_makes() -> None:
    endpoint_calls: list[str] = []
    tool_calls: list[str] = []

    async def for_endpoint(caller: Caller[Any]) -> object:
        endpoint_calls.append(caller.id)
        return f"endpoint:{caller.id}"

    async def for_tool(caller: Caller[Any]) -> object:
        tool_calls.append(caller.id)
        return f"tool:{caller.id}"

    @http.get("/whoami", access=Access(TokenAuth(), user=for_tool))
    async def whoami(request: http.Request, caller: Caller[str]) -> dict[str, str]:
        return {"user": caller.user}

    app = Hinoki(include=[whoami])
    app.include(
        *expose_as_mcp(
            app,
            tools=["*.whoami"],
            access=Access(TokenAuth(), user=for_endpoint),
        )
    )
    headers = {"authorization": "Bearer editor-token"}
    async with ASGIClient(app) as client:
        listed = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers=headers,
        )
        name = listed.body["result"]["tools"][0]["name"]
        endpoint_calls.clear()
        called = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": name},
            },
            headers=headers,
        )
    assert called.status == 200
    assert "tool:u-editor" in json.dumps(called.body)
    assert endpoint_calls == ["u-editor"]
    assert tool_calls == ["u-editor"]


async def test_a_slow_resolver_is_cut_by_the_request_timeout() -> None:
    async def slow(caller: Caller[Any]) -> object:
        await asyncio.sleep(1)
        return "never"

    @http.get("/slow", access=Access(Tokens(), user=slow))
    async def slow_route() -> dict[str, str]:
        return {}

    app = Hinoki(include=[slow_route], runtime=RuntimeConfig(request_timeout=0.05))
    async with ASGIClient(app) as client:
        reply = await client.get("/slow", headers=auth())
    assert reply.status == 504


async def test_user_resolver_runs_before_path_binding_returning_403_before_422(
    url: str,
) -> None:
    @http.get("/items/{item_id}", access=member_access)
    async def read_item(item_id: UUID, caller: Caller[Account]) -> dict[str, str]:
        return {"item": str(item_id), "user": caller.user.id}

    app = Hinoki(include=[read_item], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        unknown = await client.get("/items/not-a-uuid", headers=auth(sub="nobody"))
        known = await client.get("/items/not-a-uuid", headers=auth(sub="sub-alice"))
    assert unknown.status == 403
    assert unknown.body["error"] == "unknown_user"
    assert known.status == 422
