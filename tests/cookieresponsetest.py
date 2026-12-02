"""Response cookies, request cookies, Redirect and HTML: unit behaviour and one
parity case across the ASGI and Kiso servers."""

from __future__ import annotations

import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from email.utils import formatdate
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

import pytest

from hinoki import Access, Caller, Hinoki, http
from hinoki.auth import BaseAuth, Credentials
from hinoki.db import DatabaseModule
from hinoki.http import HTML, MiddlewareRequest, Redirect, Request, Response
from hinoki.runtime.kiso import KisoWorker
from hinoki.settings import AppSettings, CookieFormat, ResponseSettings
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch

EPOCH = "Thu, 01 Jan 1970 00:00:00 GMT"


def morsel(name: str, value: str, **attrs: object) -> str:
    """The header Python's own cookie module writes: the reference for Django."""
    jar: SimpleCookie = SimpleCookie()
    jar[name] = value
    for key, attr in attrs.items():
        jar[name][key] = attr
    return jar[name].OutputString()


def only_cookie(response: Response, cookie_format: str = "standard") -> str:
    found = [
        value.decode("latin-1")
        for name, value in response.headers_in(CookieFormat(cookie_format))
        if name == b"set-cookie"
    ]
    assert len(found) == 1
    return found[0]


def test_standard_format_matches_the_function_form() -> None:
    reply = Response(200).set_cookie("sid", "abc", max_age=60, path="/app")
    expected = http.set_cookie("sid", "abc", max_age=60, path="/app")
    assert only_cookie(reply) == expected[1]
    assert (
        only_cookie(reply)
        == "sid=abc; Path=/app; SameSite=Lax; Max-Age=60; HttpOnly; Secure"
    )


def test_standard_format_writes_domain_and_expires() -> None:
    when = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    reply = Response(200).set_cookie("sid", "abc", domain=".example.com", expires=when)
    assert only_cookie(reply) == (
        "sid=abc; Path=/; Domain=.example.com; "
        "Expires=Wed, 02 Jan 2030 03:04:05 GMT; SameSite=Lax; HttpOnly; Secure"
    )


def test_expires_is_converted_to_utc_and_must_be_aware() -> None:
    plus_two = timezone(timedelta(hours=2))
    when = datetime(2030, 1, 2, 5, 4, 5, tzinfo=plus_two)
    assert "Expires=Wed, 02 Jan 2030 03:04:05 GMT" in only_cookie(
        Response(200).set_cookie("a", "b", expires=when)
    )
    with pytest.raises(ValueError, match="timezone"):
        Response(200).set_cookie("a", "b", expires=datetime(2030, 1, 1))


def test_django_format_equals_the_morsel_form() -> None:
    when = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    reply = Response(200).set_cookie(
        "sid",
        "abc",
        max_age=60,
        expires=when,
        path="/api",
        domain="example.com",
        secure=True,
        http_only=True,
        same_site="Strict",
    )
    assert only_cookie(reply, "django") == morsel(
        "sid",
        "abc",
        **{
            "max-age": 60,
            "expires": "Wed, 02 Jan 2030 03:04:05 GMT",
            "path": "/api",
            "domain": "example.com",
            "secure": True,
            "httponly": True,
            "samesite": "Strict",
        },
    )


def test_django_format_writes_expires_from_max_age() -> None:
    before = time.time()
    line = only_cookie(Response(200).set_cookie("sid", "abc", max_age=60), "django")
    after = time.time()
    found = re.search(r"expires=([^;]+);", line)
    assert found is not None
    stamp = datetime.strptime(found[1], "%a, %d %b %Y %H:%M:%S GMT").replace(tzinfo=UTC)
    assert before + 59 <= stamp.timestamp() <= after + 61
    assert line == morsel(
        "sid",
        "abc",
        **{
            "max-age": 60,
            "expires": found[1],
            "path": "/",
            "samesite": "Lax",
            "secure": True,
            "httponly": True,
        },
    )
    assert formatdate(stamp.timestamp(), usegmt=True) == found[1]


def test_delete_cookie_is_the_django_deletion_form() -> None:
    reply = Response(204).delete_cookie("bff_token")
    expected = f'bff_token=""; expires={EPOCH}; Max-Age=0; Path=/'
    assert only_cookie(reply, "django") == expected
    assert expected == morsel(
        "bff_token", "", **{"expires": EPOCH, "max-age": 0, "path": "/"}
    )
    assert only_cookie(reply) == f"bff_token=; Path=/; Expires={EPOCH}; Max-Age=0"


def test_delete_cookie_carries_the_attributes_that_match_the_cookie() -> None:
    reply = Response(204).delete_cookie(
        "sid", path="/api", domain="example.com", same_site="None", secure=True
    )
    assert only_cookie(reply, "django") == morsel(
        "sid",
        "",
        **{
            "expires": EPOCH,
            "max-age": 0,
            "path": "/api",
            "domain": "example.com",
            "samesite": "None",
            "secure": True,
        },
    )
    with pytest.raises(ValueError, match="same_site"):
        Response(204).delete_cookie("sid", same_site="None")


def test_empty_values_are_allowed_only_as_the_cookie_api_writes_them() -> None:
    assert only_cookie(Response(200).set_cookie("a", "")).startswith("a=; ")
    assert only_cookie(Response(200).set_cookie("a", ""), "django").startswith('a=""; ')


@pytest.mark.parametrize(
    "arguments",
    [
        {"name": "", "value": "x"},
        {"name": "a b", "value": "x"},
        {"name": "a;b", "value": "x"},
        {"name": "a,b", "value": "x"},
        {"name": "a\r\nSet-Cookie: x=1", "value": "x"},
        {"name": "a\x00b", "value": "x"},
        {"name": "a", "value": "x y"},
        {"name": "a", "value": "x;y"},
        {"name": "a", "value": "x,y"},
        {"name": "a", "value": 'x"y'},
        {"name": "a", "value": "x\\y"},
        {"name": "a", "value": "x\r\ny"},
        {"name": "a", "value": "x\x00"},
        {"name": "a", "value": "x", "path": "app"},
        {"name": "a", "value": "x", "path": "/a;b"},
        {"name": "a", "value": "x", "path": "/a\r\nb"},
        {"name": "a", "value": "x", "path": "/a\x00"},
        {"name": "a", "value": "x", "domain": "a b.com"},
        {"name": "a", "value": "x", "domain": "a;b.com"},
        {"name": "a", "value": "x", "domain": "a\r\n.com"},
        {"name": "a", "value": "x", "domain": ""},
        {"name": "a", "value": "x", "same_site": "Wrong"},
        {"name": "a", "value": "x", "same_site": "None", "secure": False},
    ],
)
def test_unsafe_cookies_are_refused(arguments: dict[str, Any]) -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        Response(200).set_cookie(**arguments)


def test_set_cookie_returns_a_copy_and_repeats_are_kept() -> None:
    first = Response(200, b"x")
    second = first.set_cookie("a", "1").set_cookie("a", "2").set_cookie("b", "3")
    assert first.headers == []
    values = [v for n, v in second.headers if n == b"set-cookie"]
    assert [v.split(b";")[0] for v in values] == [b"a=1", b"a=2", b"b=3"]
    assert second.body == b"x"


def test_cookies_follow_header_order_when_the_format_changes() -> None:
    reply = (
        Response(200, headers=[("x-one", "1")])
        .set_cookie("a", "1")
        .with_header("x-two", "2")
        .set_cookie("b", "2")
    )
    rewritten = reply.headers_in(CookieFormat.DJANGO)
    assert [n for n, _ in rewritten] == [n for n, _ in reply.headers]
    assert rewritten[1][1].decode() == morsel(
        "a", "1", path="/", samesite="Lax", secure=True, httponly=True
    )
    assert reply.headers_in(CookieFormat.STANDARD) is reply.headers


def test_response_settings_validate_the_format() -> None:
    assert AppSettings().response.cookie_format is CookieFormat.STANDARD
    with pytest.raises(ValueError, match="cookie_format"):
        ResponseSettings(cookie_format="nope").validate()  # type: ignore[arg-type]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_statuses(status: int) -> None:
    reply = Redirect("/next?a=1#top", status=status)
    assert reply.status == status
    assert reply.body == b""
    assert reply.headers == [(b"location", b"/next?a=1#top")]


def test_redirect_defaults_and_composes_with_cookies() -> None:
    reply = Redirect("/x").set_cookie("login_state", "s", max_age=600)
    assert isinstance(reply, Redirect)
    assert reply.status == 302
    assert only_cookie(reply).startswith("login_state=s; ")


@pytest.mark.parametrize("status", [200, 300, 304, 305, 306, 309, 404])
def test_redirect_refuses_other_statuses(status: int) -> None:
    with pytest.raises(ValueError, match="status"):
        Redirect("/x", status=status)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "/a\r\nSet-Cookie: x=1",
        "/a\nb",
        "/a\x00",
        "/a b",
        "//evil.example/x",
        "/\\evil.example",
        "\\\\evil.example",
        "https://evil.example/x",
        "HTTP://evil.example/x",
        "javascript:alert(1)",
        "mailto:a@b.c",
        "a:b",
    ],
)
def test_redirect_refuses_external_or_unsafe_targets_by_default(url: str) -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        Redirect(url)


@pytest.mark.parametrize("url", ["/", "/a/b?x=1#y", "a/b", "?page=2", "#top", "../up"])
def test_redirect_accepts_relative_targets(url: str) -> None:
    assert Redirect(url).headers == [(b"location", url.encode())]


def test_redirect_allow_external_is_explicit_and_still_checked() -> None:
    url = "https://idp.example/authorize?state=s"
    assert Redirect(url, allow_external=True).headers == [(b"location", url.encode())]
    assert Redirect("//idp.example/x", allow_external=True).status == 302
    for bad in ("javascript:alert(1)", "https://idp.example/\r\nx: y", "ftp://x/y", ""):
        with pytest.raises(ValueError):  # noqa: PT011
            Redirect(bad, allow_external=True)


def test_html_response() -> None:
    reply = HTML("<p>Signed in</p>")
    assert reply.status == 200
    assert reply.body == b"<p>Signed in</p>"
    assert (b"content-type", b"text/html; charset=utf-8") in reply.headers
    assert HTML("é", status=404).body == "é".encode()
    with pytest.raises(ValueError, match="cannot have a body"):
        HTML("x", status=204)


def make_request(cookie: str) -> Request:
    return Request(
        method="GET",
        path="/",
        scheme="http",
        host="t",
        client=None,
        headers={"cookie": cookie},
        query={},
        body=b"",
        path_params={},
        user=None,
        request_id="r",
    )


def test_request_and_middleware_request_expose_cookies() -> None:
    request = make_request('a=1; b="two"; a=3; c=; d=x=y; junk; =z; e = 5 ')
    expected = {"a": "1", "b": "two", "c": "", "d": "x=y", "e": "5"}
    assert request.cookies == expected
    assert request.cookies is request.COOKIES
    head = MiddlewareRequest(
        "GET", "/", "/", {"cookie": "a=1; a=2"}, "", None, "http", "rid"
    )
    assert head.cookies == {"a": "1"}
    assert MiddlewareRequest("GET", "/", "/", {}, "", None, "http", "r").cookies == {}


def test_credentials_cookies_are_parsed_once_and_lazily() -> None:
    creds = Credentials({"cookie": 'bff_token="x"; other=1'}, {})
    assert creds.cookies == {"bff_token": "x", "other": "1"}
    assert creds.cookies is creds.cookies
    assert Credentials({}, {}).cookies == {}


def test_a_huge_cookie_header_is_parsed_without_error() -> None:
    raw = "; ".join(f"k{i}=v" for i in range(5000))
    assert len(make_request(raw).cookies) == 5000


class CookieAuth(BaseAuth[str]):
    uses_cookie = True

    def authenticate(self, credentials: Credentials) -> Caller[str] | None:
        token = credentials.cookies.get("bff_token")
        if token is None:
            return None
        return Caller(id=token, user=token, permissions=frozenset())


def build_app(cookie_format: CookieFormat, db_url: str = "") -> Hinoki:
    class Settings(AppSettings):
        allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "testserver")

    @http.get("/login")
    async def login() -> http.Redirect:
        return http.Redirect("/done").set_cookie("login_state", "s1", same_site="Lax")

    @http.get("/idp")
    async def idp() -> http.Redirect:
        return http.Redirect("https://idp.example/a?x=1", 303, allow_external=True)

    @http.get("/done")
    async def done() -> http.HTML:
        return http.HTML("<!doctype html><p>Signed in.</p>")

    @http.get("/logout")
    async def logout() -> http.Response:
        return http.Response(204).delete_cookie("bff_token")

    @http.get("/stream")
    async def stream() -> http.Stream:
        return http.Stream([b"x"]).set_cookie("s", "1")

    @http.get("/either")
    async def either() -> http.HTML | http.Redirect:
        return http.HTML("<p>x</p>")

    @http.get("/who", access=Access(auth=CookieAuth()))
    async def who(caller: Caller[str]) -> dict[str, str]:
        return {"token": caller.id}

    @http.post("/who", access=Access(auth=CookieAuth()), atomic=bool(db_url))
    async def who_post(caller: Caller[str]) -> http.Redirect:
        return http.Redirect("/done", 303)

    return Hinoki(
        settings=Settings(response=ResponseSettings(cookie_format=cookie_format)),
        include=[login, idp, done, logout, stream, either, who, who_post],
        modules=[DatabaseModule(db_url)] if db_url else [],
    )


@asynccontextmanager
async def kiso_server(app: Hinoki) -> AsyncIterator[int]:
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        yield port
    finally:
        await worker.stop()


EXPECTED_LOGOUT = {
    CookieFormat.STANDARD: f"bff_token=; Path=/; Expires={EPOCH}; Max-Age=0",
    CookieFormat.DJANGO: f'bff_token=""; expires={EPOCH}; Max-Age=0; Path=/',
}
EXPECTED_LOGIN = {
    CookieFormat.STANDARD: "login_state=s1; Path=/; SameSite=Lax; HttpOnly; Secure",
    CookieFormat.DJANGO: "login_state=s1; HttpOnly; Path=/; SameSite=Lax; Secure",
}


EXPECTED_STREAM = {
    CookieFormat.STANDARD: "s=1; Path=/; SameSite=Lax; HttpOnly; Secure",
    CookieFormat.DJANGO: "s=1; HttpOnly; Path=/; SameSite=Lax; Secure",
}


@pytest.mark.parametrize("cookie_format", list(CookieFormat))
async def test_response_helpers_answer_the_same_on_asgi_and_kiso(
    cookie_format: CookieFormat,
) -> None:
    asgi_app, kiso_app = build_app(cookie_format), build_app(cookie_format)
    cases = ["/login", "/idp", "/done", "/logout", "/either"]
    async with (
        ASGIClient(asgi_app, host="localhost") as client,
        kiso_server(kiso_app) as port,
    ):
        for path in cases:
            asgi_r = await client.get(path)
            kiso_r = await fetch(port, "GET", path, host="localhost")
            assert kiso_r.status == asgi_r.status, path
            assert kiso_r.body == asgi_r.raw, path
            for name in ("location", "content-type", "set-cookie"):
                assert dict(kiso_r.headers).get(name) == asgi_r.headers.get(name), (
                    path,
                    name,
                )
        login = await client.get("/login")
        assert (login.status, login.headers["location"]) == (302, "/done")
        assert login.headers["set-cookie"] == EXPECTED_LOGIN[cookie_format]
        logout = await client.get("/logout")
        assert logout.status == 204
        assert logout.headers["set-cookie"] == EXPECTED_LOGOUT[cookie_format]
        assert (await client.get("/idp")).headers["location"] == (
            "https://idp.example/a?x=1"
        )
        done = await client.get("/done")
        assert done.headers["content-type"] == "text/html; charset=utf-8"
        assert done.raw == b"<!doctype html><p>Signed in.</p>"
        streamed = await fetch(port, "GET", "/stream", host="localhost")
        assert streamed.status == 200
        assert streamed.header("set-cookie") == EXPECTED_STREAM[cookie_format]


async def test_request_cookies_reach_a_custom_provider_on_both_servers() -> None:
    cookie = 'other=1; bff_token="abc"; bff_token=second'
    async with (
        ASGIClient(build_app(CookieFormat.STANDARD), host="localhost") as client,
        kiso_server(build_app(CookieFormat.STANDARD)) as port,
    ):
        asgi_r = await client.get("/who", headers={"cookie": cookie})
        kiso_r = await fetch(
            port, "GET", "/who", f"cookie: {cookie}\r\n", host="localhost"
        )
        assert asgi_r.body == {"token": "abc"}
        assert kiso_r.json() == {"token": "abc"}
        assert (await client.get("/who")).status == 401


async def test_a_redirect_from_an_atomic_action_is_a_success(tmp_path: Path) -> None:
    app = build_app(CookieFormat.STANDARD, f"sqlite://{tmp_path / 'c.sqlite3'}")
    async with ASGIClient(app, host="localhost") as client:
        reply = await client.post(
            "/who", headers={"cookie": "bff_token=t", "origin": "http://localhost"}
        )
        assert (reply.status, reply.headers["location"]) == (303, "/done")


async def test_security_headers_and_request_id_are_unchanged_on_a_redirect() -> None:
    async with ASGIClient(build_app(CookieFormat.DJANGO), host="localhost") as client:
        reply = await client.get("/login")
        assert reply.headers["x-content-type-options"] == "nosniff"
        assert reply.headers["x-frame-options"] == "SAMEORIGIN"
        assert "x-request-id" in reply.headers


def test_openapi_documents_redirect_and_html() -> None:
    document = build_app(CookieFormat.STANDARD).openapi()
    login = document["paths"]["/login"]["get"]["responses"]
    assert list(login) == ["3XX"]
    assert "location" in {key.lower() for key in login["3XX"]["headers"]}
    assert "content" not in login["3XX"]
    done = document["paths"]["/done"]["get"]["responses"]["200"]
    assert done["content"] == {"text/html": {"schema": {"type": "string"}}}
    either = document["paths"]["/either"]["get"]["responses"]
    assert "200" in either
    logout = document["paths"]["/logout"]["get"]["responses"]
    assert "204" in logout or "200" in logout


def test_protected_cookie_prefixes_require_browser_attributes() -> None:
    with pytest.raises(ValueError, match="cookies require"):
        Response().set_cookie("__Secure-session", "x", secure=False)
    with pytest.raises(ValueError, match="cookies require"):
        Response().set_cookie("__Host-session", "x", domain="example.test")
    with pytest.raises(ValueError, match="cookies require"):
        Response().delete_cookie("__Host-session")
    assert "Secure" in only_cookie(
        Response().delete_cookie("__Host-session", secure=True)
    )
    with pytest.raises(ValueError, match="cookies require"):
        Response().set_cookie("__Http-session", "x", http_only=False)
    deleted = only_cookie(Response().delete_cookie("__Host-Http-session", secure=True))
    assert "Secure" in deleted and "HttpOnly" in deleted


def test_special_responses_reject_duplicate_singleton_headers() -> None:
    with pytest.raises(ValueError, match="headers cannot include"):
        Redirect("/safe", headers=[("LOCATION", "/other")])
    with pytest.raises(ValueError, match="headers cannot include"):
        HTML("hello", headers=[("Content-Type", "text/plain")])


def test_django_cookie_quotes_values_like_python_morsel() -> None:
    assert only_cookie(Response().set_cookie("token", "a=b/c"), "django").startswith(
        'token="a=b/c";'
    )


async def test_error_formatter_uses_configured_cookie_format() -> None:
    app = build_app(CookieFormat.DJANGO)
    app.errors.set_formatter(
        lambda event: Response(event.status).set_cookie("sid", "a=b")
    )
    async with ASGIClient(app) as client:
        reply = await client.get("/missing")
    assert reply.status == 400
    assert reply.headers["set-cookie"].startswith('sid="a=b";')


@pytest.mark.parametrize(
    ("name", "flags"),
    [
        ("__SeCuRe-session", {"secure": False}),
        ("__hOsT-session", {"path": "/private"}),
        ("__hTtP-session", {"http_only": False}),
        ("__hOsT-hTtP-session", {"http_only": False}),
        ("__hOsT-hTtP-session", {"domain": "example.test"}),
    ],
)
def test_protected_cookie_prefixes_are_ascii_case_insensitive(
    name: str, flags: dict[str, Any]
) -> None:
    with pytest.raises(ValueError, match="cookies require"):
        Response().set_cookie(name, "x", **flags)
    assert only_cookie(Response().set_cookie(name, "x")).startswith(f"{name}=x;")
