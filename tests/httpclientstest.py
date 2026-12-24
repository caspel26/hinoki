"""Tests for ``hinoki.http.clients`` (redirects, retries, fakes, sync twins)."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar

import pytest

from hinoki import Hinoki, Schema, http
from hinoki.http.clients import (
    ClientConnectError,
    ClientProtocolError,
    ClientRedirectError,
    ClientResponseTooLargeError,
    ClientsModule,
    ClientStatusError,
    ClientTimeoutError,
    FakeReply,
    HTTPClient,
    Retry,
    Timeouts,
)
from hinoki.testing import ASGIClient


class ItemPayload(Schema):
    name: str
    count: int


class _StubServer:
    def __init__(self, handler_cls: type[BaseHTTPRequestHandler]) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class _SecondaryHandler(BaseHTTPRequestHandler):
    state: ClassVar[dict[str, Any]] = {}

    def do_GET(self) -> None:
        self.state["cross_headers"] = {k.lower(): v for k, v in self.headers.items()}
        payload = json.dumps({"origin": "secondary", "path": self.path}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return None


class _PrimaryHandler(BaseHTTPRequestHandler):
    state: ClassVar[dict[str, Any]] = {}
    secondary_url: ClassVar[str] = ""

    def _send_json(
        self, status: int, obj: object, extra: dict[str, str] | None = None
    ) -> None:
        payload = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def _send_redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("location", location)
        self.send_header("content-length", "0")
        self.end_headers()

    def _handle_flaky(self) -> None:
        self.state["flaky_calls"] += 1
        if self.state["flaky_calls"] < 2:
            self._send_json(503, {"err": "busy"})
        else:
            self._send_json(200, {"ok": True, "attempt": self.state["flaky_calls"]})

    def _handle_big(self) -> None:
        body = b"x" * 2048
        self.send_response(200)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_items(self) -> None:
        if self.path == "/v1/items?page=1":
            self._send_redirect("?page=2")
        else:
            self._send_json(200, {"path": self.path})

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        static: dict[str, tuple[int, object]] = {
            "/echo": (200, {"method": "GET", "path": self.path}),
            "/item": (200, {"name": "bolt", "count": 4}),
            "/fail": (404, {"error": "missing"}),
        }
        redirects = {
            "/redirect-cross": f"{self.secondary_url}/landed",
            "/redirect-userinfo": "http://user:pw@127.0.0.1/x",
            "/redirect-loop": "/redirect-loop",
        }
        if path in static:
            status, payload = static[path]
            self._send_json(status, payload)
        elif path in redirects:
            self._send_redirect(redirects[path])
        elif path == "/flaky":
            self._handle_flaky()
        elif path == "/slow":
            time.sleep(0.25)
            self._send_json(200, {"slow": True})
        elif path == "/big":
            self._handle_big()
        elif path == "/v1/items":
            self._handle_items()
        else:
            self._send_json(200, {"ok": True})

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        raw = self.rfile.read(length) if length else b""
        if self.path == "/flaky-post":
            self.state["post_calls"] += 1
            self._send_json(503, {"err": "no-retry"})
        elif self.path == "/redirect-302":
            self._send_redirect("/echo")
        else:
            self._send_json(201, {"method": "POST", "body": json.loads(raw.decode())})

    def do_PUT(self) -> None:
        self._send_json(200, {"method": "PUT"})

    def do_PATCH(self) -> None:
        self._send_json(200, {"method": "PATCH"})

    def do_DELETE(self) -> None:
        self._send_json(204, {})

    def log_message(self, format: str, *args: object) -> None:
        return None


@pytest.fixture
def http_servers() -> Iterator[tuple[str, str, dict[str, Any]]]:
    state: dict[str, Any] = {
        "flaky_calls": 0,
        "post_calls": 0,
        "cross_headers": {},
    }

    class Secondary(_SecondaryHandler):
        pass

    Secondary.state = state
    secondary = _StubServer(Secondary)

    class Primary(_PrimaryHandler):
        pass

    Primary.state = state
    Primary.secondary_url = secondary.base_url
    primary = _StubServer(Primary)
    try:
        yield primary.base_url, secondary.base_url, state
    finally:
        primary.close()
        secondary.close()


async def test_http_client_http_methods_schema_and_errors(
    http_servers: tuple[str, str, dict[str, Any]],
) -> None:
    base_url, _, _ = http_servers
    async with HTTPClient(base_url=base_url, allow_private_addresses=True) as client:
        res = await client.aget("/echo", params={"q": "hi", "n": 2})
        assert res.status == 200
        assert res.json() == {"method": "GET", "path": "/echo?q=hi&n=2"}

        item = (await client.aget("/item")).schema(ItemPayload)
        assert item == ItemPayload(name="bolt", count=4)

        created = await client.apost("/items", json=ItemPayload(name="nut", count=9))
        assert created.status == 201
        assert created.json() == {"method": "POST", "body": {"name": "nut", "count": 9}}

        assert (await client.aput("/items")).status == 200
        assert (await client.apatch("/items")).status == 200
        assert (await client.adelete("/items")).status == 204

        err_resp = await client.aget("/fail", params={"secret": "tok"})
        assert err_resp.status == 404
        assert "tok" not in repr(err_resp)
        with pytest.raises(ClientStatusError) as exc_info:
            err_resp.raise_for_status()
        assert "tok" not in str(exc_info.value)


async def test_http_client_retries_timeouts_and_size_limit(
    http_servers: tuple[str, str, dict[str, Any]],
) -> None:
    base_url, _, state = http_servers
    async with HTTPClient(
        base_url=base_url,
        retry=Retry(attempts=3),
        timeouts=Timeouts(connect=1.0, read=0.08, total=2.0),
        max_response_bytes=512,
        allow_private_addresses=True,
    ) as client:
        ok = await client.aget("/flaky")
        assert ok.status == 200
        assert state["flaky_calls"] == 2

        # POST is not retried by default
        post_res = await client.apost("/flaky-post")
        assert post_res.status == 503
        assert state["post_calls"] == 1

        with pytest.raises(ClientTimeoutError):
            await client.aget("/slow", retry=Retry(attempts=1))

        with pytest.raises(ClientResponseTooLargeError):
            await client.aget("/big")


async def test_http_client_redirects_and_cross_origin_header_stripping(
    http_servers: tuple[str, str, dict[str, Any]],
) -> None:
    base_url, _, state = http_servers
    async with HTTPClient(
        base_url=base_url,
        follow_redirects=False,
        allow_private_addresses=True,
    ) as no_follow:
        r302 = await no_follow.aget("/redirect-cross")
        assert r302.status == 302

    async with HTTPClient(
        base_url=base_url,
        follow_redirects=True,
        max_redirects=2,
        allow_private_addresses=True,
        headers={
            "Authorization": "Bearer top-secret",
            "Proxy-Authorization": "Basic proxy-secret",
            "Cookie": "session=secret",
            "Set-Cookie": "session=secret",
            "X-Trace": "keep",
        },
    ) as follow:
        r_cross = await follow.aget("/redirect-cross")
        assert r_cross.status == 200
        assert r_cross.json()["origin"] == "secondary"
        assert "authorization" not in state["cross_headers"]
        assert "proxy-authorization" not in state["cross_headers"]
        assert "cookie" not in state["cross_headers"]
        assert "set-cookie" not in state["cross_headers"]
        assert state["cross_headers"].get("x-trace") == "keep"

        r_post = await follow.apost("/redirect-302", json={"a": 1})
        assert r_post.status == 200
        assert r_post.json() == {"method": "GET", "path": "/echo"}

        with pytest.raises(ClientRedirectError):
            await follow.aget("/redirect-loop")


async def test_fake_client_routes_asgi_and_sync_handler() -> None:
    @http.get("/downstream")
    async def downstream() -> dict[str, str]:
        return {"service": "ok"}

    downstream_app = Hinoki(include=[downstream])

    fake_client = HTTPClient.fake(
        routes={
            ("GET", "/static"): FakeReply(json={"hello": "world"}),
            ("POST", "/echo"): lambda call: FakeReply(
                status=201, json={"seen_auth": call.headers.get("authorization")}
            ),
        },
        app=downstream_app,
    )

    @http.post("/proxy-sync")
    def proxy_sync(client: HTTPClient) -> dict[str, Any]:
        a = client.get("/static").json()
        b = client.post(
            "/echo?token=secret",
            headers={"Authorization": "Bearer secret-key"},
        ).json()
        c = client.get("/downstream").json()
        return {"a": a, "b": b, "c": c}

    app = Hinoki(include=[proxy_sync], modules=[ClientsModule(fake_client)])
    async with ASGIClient(app) as asgi:
        reply = await asgi.post("/proxy-sync")
    assert reply.status == 200
    assert reply.body == {
        "a": {"hello": "world"},
        "b": {"seen_auth": "[REDACTED]"},
        "c": {"service": "ok"},
    }
    assert len(fake_client.calls) == 3
    assert "secret" not in fake_client.calls[1].url
    assert "secret-key" not in repr(fake_client.calls[1])


async def test_fake_enforces_response_cap_and_request_retry_override() -> None:
    calls = 0

    def flaky(_call: object) -> FakeReply:
        nonlocal calls
        calls += 1
        return FakeReply(status=503 if calls == 1 else 200, body=b"ok")

    client = HTTPClient.fake(
        routes={
            ("POST", "/flaky"): flaky,
            ("GET", "/oversized"): FakeReply(body=b"too large"),
        }
    )
    with pytest.raises(ClientResponseTooLargeError):
        await client.aget("/oversized", max_response_bytes=1)

    response = await client.apost(
        "/flaky", retry=Retry(attempts=2, on_status=(503,), methods=("POST",))
    )
    assert response.status == 200
    assert calls == 2


class Billing(HTTPClient):
    pass


class Ledger(HTTPClient):
    pass


async def test_several_typed_clients_are_injected_by_class_and_closed() -> None:
    billing = Billing.fake({("GET", "/who"): FakeReply(text="billing")})
    ledger = Ledger.fake({("GET", "/who"): FakeReply(text="ledger")})

    @http.get("/both")
    async def both(first: Billing, second: Ledger) -> list[str]:
        return [(await first.aget("/who")).text, (await second.aget("/who")).text]

    app = Hinoki(include=[both], modules=[ClientsModule(billing, ledger)])
    async with ASGIClient(app) as asgi:
        reply = await asgi.get("/both")
    assert reply.body == ["billing", "ledger"]
    assert repr(billing).startswith("Billing(")
    assert len(billing.calls) == len(ledger.calls) == 1
    billing.reset()
    assert billing.calls == []
    for client in (billing, ledger):
        with pytest.raises(ClientConnectError, match="closed"):
            await client.aget("/who")


def test_clients_module_needs_a_client() -> None:
    with pytest.raises(ValueError, match="at least one"):
        ClientsModule()


async def test_plain_instances_are_used_directly_and_closed_by_the_module() -> None:
    billing = HTTPClient.fake({("GET", "/who"): FakeReply(text="billing")})
    ledger = HTTPClient.fake(
        {("GET", "/who"): FakeReply(status=500)}, error=BillingUnavailable
    )

    @http.get("/both")
    async def both() -> list[str]:
        first = (await billing.aget("/who")).text
        try:
            await ledger.aget("/who")
        except BillingUnavailable:
            return [first, "ledger failed"]
        return [first]

    app = Hinoki(include=[both], modules=[ClientsModule(billing, ledger)])
    async with ASGIClient(app) as asgi:
        assert (await asgi.get("/both")).body == ["billing", "ledger failed"]
    for client in (billing, ledger):
        with pytest.raises((ClientConnectError, BillingUnavailable)):
            await client.aget("/who")


async def test_two_clients_of_one_class_are_not_injected() -> None:
    @http.get("/ask")
    async def ask(client: Billing) -> str:
        return "unreachable"

    module = ClientsModule(Billing.fake(), Billing.fake())
    app = Hinoki(include=[ask], modules=[module])
    with pytest.raises(RuntimeError, match="requires Resource Billing"):
        async with ASGIClient(app):
            pass


def test_an_instance_error_wins_over_the_class_error() -> None:
    client = Invoices.fake(error=InvoiceMissing)
    assert client._mapped(500, {}) is InvoiceMissing
    assert Invoices.fake()._mapped(500, {}) is BillingUnavailable


async def test_a_real_client_records_nothing() -> None:
    async with Billing(base_url="http://127.0.0.1:9") as client:
        client.reset()
        assert client.calls == []


class BillingUnavailable(Exception):
    pass


class InvoiceMissing(Exception):
    pass


class Invoices(HTTPClient, error=BillingUnavailable):
    pass


class _Regional(Invoices):
    pass


def _invoices(**routes: int) -> Invoices:
    return Invoices.fake(
        {("GET", f"/{name}"): FakeReply(status=code) for name, code in routes.items()}
    )


@pytest.mark.parametrize(("code", "level"), [(403, "WARNING"), (503, "ERROR")])
async def test_a_failed_status_raises_the_class_error_and_is_logged(
    code: int, level: str, caplog: pytest.LogCaptureFixture
) -> None:
    client = _invoices(x=code)
    with pytest.raises(BillingUnavailable) as raised:
        await client.aget("/x", params={"token": "hidden-value"})
    cause = raised.value.__cause__
    assert isinstance(cause, ClientStatusError)
    assert cause.status == code
    [record] = [r for r in caplog.records if r.name == "hinoki.http.clients"]
    assert record.levelname == level
    assert f"Invoices: GET https://fake.local/x failed: status {code}" in (
        record.getMessage()
    )
    assert "hidden-value" not in caplog.text


async def test_single_statuses_can_be_mapped_or_returned() -> None:
    client = _invoices(gone=404, ok=200, moved=302)
    with pytest.raises(InvoiceMissing):
        await client.aget("/gone", errors={404: InvoiceMissing})
    assert (await client.aget("/gone", errors={404: None})).status == 404
    assert (await client.aget("/ok")).status == 200
    assert (await client.aget("/moved")).status == 302
    with pytest.raises(InvoiceMissing):
        await client.aget("/ok", errors={200: InvoiceMissing})


async def test_without_a_class_error_replies_are_returned_unless_mapped() -> None:
    client = HTTPClient.fake({("GET", "/x"): FakeReply(status=500)})
    assert (await client.aget("/x")).status == 500
    with pytest.raises(InvoiceMissing):
        await client.aget("/x", errors={500: InvoiceMissing})
    with pytest.raises(ClientConnectError):
        await client.aget("/unknown")


async def test_a_call_without_reply_raises_the_class_error_in_subclasses_too(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _Regional.fake()
    with pytest.raises(BillingUnavailable) as raised:
        await client.aget("/unknown?token=hidden-value")
    assert isinstance(raised.value.__cause__, ClientConnectError)
    assert "hidden-value" not in caplog.text


async def test_the_class_error_applies_to_blocking_calls() -> None:
    @http.get("/read")
    def read(invoices: Invoices) -> str:
        try:
            invoices.get("/x")
        except BillingUnavailable:
            return "mapped"
        return "passed through"

    app = Hinoki(include=[read], modules=[ClientsModule(_invoices(x=500))])
    async with ASGIClient(app) as asgi:
        assert (await asgi.get("/read")).body == "mapped"


async def test_a_redirect_to_another_origin_drops_api_keys(
    http_servers: tuple[str, str, dict[str, Any]],
) -> None:
    base_url, _, state = http_servers
    headers = {"X-API-Key": "k", "X-Auth-Token": "t", "API-Key": "a", "X-Trace": "1"}
    async with HTTPClient(
        base_url=base_url,
        follow_redirects=True,
        headers=headers,
        allow_private_addresses=True,
    ) as client:
        await client.aget("/redirect-cross")
    seen = state["cross_headers"]
    assert not {"x-api-key", "x-auth-token", "api-key"} & set(seen)
    assert seen["x-trace"] == "1"


@pytest.mark.parametrize(
    ("base", "path", "requested"),
    [
        ("https://h.test/v1", "/health", "https://h.test/health"),
        ("https://h.test/v1", "users", "https://h.test/users"),
        ("https://h.test/v1/", "users", "https://h.test/v1/users"),
        ("https://h.test", "https://other.test/x", "https://other.test/x"),
    ],
)
async def test_a_fake_resolves_urls_as_a_real_client_does(
    base: str, path: str, requested: str
) -> None:
    client = HTTPClient.fake({("GET", requested): FakeReply()}, base_url=base)
    await client.aget(path)
    assert client.calls[0].url == requested


async def test_a_fake_refuses_and_drops_what_a_real_client_does() -> None:
    client = HTTPClient.fake({("GET", "/x"): FakeReply()})
    with pytest.raises(ValueError, match="header"):
        await client.aget("/x", headers={"x": "a\r\nb: c"})
    with pytest.raises(ValueError, match="userinfo"):
        await client.aget("https://user:pw@h.test/x")
    await client.aget("/x", headers={"Host": "ignored.test", "X-A": "1"})
    assert client.calls[0].headers == {"x-a": "1"}


@pytest.mark.parametrize("password", ["pw", "pa/ss", "pa?ss", "pa#ss"])
def test_a_base_url_with_userinfo_is_refused_without_echoing_it(password: str) -> None:
    with pytest.raises(ValueError, match="URL") as refused:
        HTTPClient(base_url=f"https://svc:{password}@h.test/v1")
    assert password not in str(refused.value)


async def test_an_unusable_redirect_location_raises_the_client_error(
    http_servers: tuple[str, str, dict[str, Any]],
) -> None:
    base_url, _, _ = http_servers
    async with HTTPClient(
        base_url=base_url,
        follow_redirects=True,
        error=BillingUnavailable,
        allow_private_addresses=True,
    ) as client:
        with pytest.raises(BillingUnavailable) as raised:
            await client.aget("/redirect-userinfo")
    assert isinstance(raised.value.__cause__, ClientProtocolError)


async def test_query_only_redirect_keeps_last_path_segment(
    http_servers: tuple[str, str, dict[str, Any]],
) -> None:
    base_url, _, _ = http_servers
    async with HTTPClient(
        base_url=base_url,
        follow_redirects=True,
        allow_private_addresses=True,
    ) as client:
        res = await client.aget("/v1/items?page=1")
    assert res.status == 200
    assert res.json() == {"path": "/v1/items?page=2"}


async def test_unknown_request_kwargs_are_rejected_async() -> None:
    client = HTTPClient.fake({("PUT", "/items"): FakeReply()}, error=BillingUnavailable)
    with pytest.raises(TypeError, match=r"'body'.*use 'data'.*'json'") as exc:
        await client.aput("/items", body=b"abc")  # type: ignore[call-arg]
    assert "data" in str(exc.value)
    with pytest.raises(TypeError, match=r"'foo'"):
        await client.arequest("POST", "/items", foo=1)  # type: ignore[call-arg]
    with pytest.raises(TypeError, match=r"'timeout'.*timeouts"):
        await client.aget("/items", timeout=5)  # type: ignore[call-arg]
    with pytest.raises(TypeError, match=r"'body'.*'foo'"):
        await client.apatch("/items", body=b"x", foo=1)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:9/x",
        "http://10.0.0.1/x",
        "http://172.16.0.1/x",
        "http://192.168.1.1/x",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/x",
        "http://[::1]:9/x",
        "http://[::ffff:127.0.0.1]:9/x",
        "http://[::ffff:169.254.169.254]/x",
    ],
)
async def test_http_client_blocks_private_addresses_by_default(url: str) -> None:
    async with HTTPClient(
        timeouts=Timeouts(connect=0.5, read=0.5, total=0.5),
        retry=Retry(attempts=1),
    ) as client:
        with pytest.raises(ClientConnectError, match="private or non-public"):
            await client.aget(url)
    assert client.calls == []


def test_unknown_request_kwargs_are_rejected_sync() -> None:
    client = HTTPClient.fake(
        {("PUT", "/items"): FakeReply(), ("GET", "/items"): FakeReply()},
        error=BillingUnavailable,
    )
    with pytest.raises(TypeError, match=r"'body'.*use 'data'.*'json'"):
        client.put("/items", body=b"abc")  # type: ignore[call-arg]
    with pytest.raises(TypeError, match=r"'foo'"):
        client.get("/items", foo=1)  # type: ignore[call-arg]
    with pytest.raises(TypeError, match=r"'foo'"):
        client.delete("/items", foo=1)  # type: ignore[call-arg]
    assert client.calls == []
