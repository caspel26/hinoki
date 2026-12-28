"""Trusted origins for cookie credentials, and the session cookie's options."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hinoki import Access, Caller, Hinoki, Public, http
from hinoki.auth import BaseAuth, Credentials
from hinoki.db import Database
from hinoki.redis import Redis
from hinoki.sessions import (
    DatabaseSessionStore,
    MemorySessionStore,
    RedisSessionStore,
    Session,
    SessionModule,
    SessionSettings,
    SessionStore,
    SessionUnavailable,
)
from hinoki.settings import AppSettings, SecuritySettings
from hinoki.testing import ASGIClient
from tests.redisserver import DisposableRedis

SIBLING = "https://app.example.com"
SECRET = b"t" * 32


class CookieCaller(BaseAuth[str]):
    uses_cookie = True
    cookie = "token"

    async def authenticate(self, credentials: Credentials) -> Caller[str] | None:
        return Caller(id="a", user="a") if "token" in credentials.cookies else None


@http.post("/cookie", access=Access(auth=CookieCaller()))
async def cookie_write() -> dict[str, bool]:
    return {"ok": True}


@http.post("/session/start", access=Public("starts a synthetic session"))
async def start_session(session: Session) -> dict[str, bool]:
    session["n"] = 1
    return {"ok": True}


@http.get("/session/token", access=Public("returns the CSRF token"))
async def session_token(session: Session) -> dict[str, str]:
    return {"csrf": session.csrf_token()}


@http.post("/session/write", access=Public("writes the synthetic session"))
async def session_write(session: Session) -> dict[str, bool]:
    session["n"] = 2
    return {"ok": True}


@http.post("/session/long", access=Public("extends the synthetic session"))
async def session_long(session: Session) -> dict[str, bool]:
    session.expire_after(timedelta(seconds=120))
    return {"ok": True}


@http.post("/session/end", access=Public("ends the synthetic session"))
async def session_end(session: Session) -> dict[str, bool]:
    await session.invalidate()
    return {"ok": True}


ROUTES = [start_session, session_token, session_write, session_long, session_end]


def settings(*trusted: str) -> AppSettings:
    return AppSettings(security=SecuritySettings(trusted_origins=trusted))


def headers(origin: str | None, site: str = "same-site") -> dict[str, str]:
    found = {"host": "api.example.com", "sec-fetch-site": site, "cookie": "token=1"}
    if origin is not None:
        found["origin"] = origin
    return found


@pytest.mark.parametrize(
    ("origin", "site", "status"),
    [
        (SIBLING, "same-site", 200),
        (SIBLING, "cross-site", 200),
        ("HTTPS://App.Example.com:443", "same-site", 200),
        ("http://app.example.com", "same-site", 403),
        ("https://app.example.com:8443", "same-site", 403),
        ("https://evil.example.com", "same-site", 403),
        ("https://app.example.com.evil.test", "cross-site", 403),
        ("https://app.example.com/path", "same-site", 403),
        ("null", "cross-site", 403),
        (None, "same-site", 403),
    ],
)
async def test_cookie_credentials_accept_only_listed_origins(
    origin: str | None, site: str, status: int
) -> None:
    app = Hinoki(include=[cookie_write], settings=settings(SIBLING))
    async with ASGIClient(app) as client:
        reply = await client.post("/cookie", headers=headers(origin, site))
    assert reply.status == status


async def test_no_listed_origin_keeps_the_same_origin_rule() -> None:
    async with ASGIClient(Hinoki(include=[cookie_write])) as client:
        reply = await client.post("/cookie", headers=headers(SIBLING))
    assert reply.status == 403


async def test_a_trusted_origin_still_needs_the_session_token() -> None:
    module = SessionModule(MemorySessionStore(), SessionSettings(csrf_secret=SECRET))
    app = Hinoki(include=ROUTES, modules=[module], settings=settings(SIBLING))
    async with ASGIClient(app) as client:
        started = await client.post("/session/start")
        cookie = started.headers["set-cookie"].split(";")[0]
        sent = headers(SIBLING) | {"cookie": cookie}
        refused = await client.post("/session/write", headers=sent)
        token = await client.get("/session/token", headers={"cookie": cookie})
        sent["x-csrf-token"] = token.body["csrf"]
        accepted = await client.post("/session/write", headers=sent)
    assert (refused.status, accepted.status) == (403, 200)


@pytest.mark.parametrize(
    "origin",
    [
        "*",
        "example.com",
        "https://a.test/path",
        "https://",
        "https://a.test?x=1",
        "https://a.test:0443",
        "https://a.test:99999",
        "https://a.test:65536",
        "https://a.test:0",
        "https://a..test",
        "https://[0:0:0:0:0:0:0:1]",
        "https://[::::]",
        "ftp://a.test",
    ],
)
def test_a_malformed_trusted_origin_stops_startup(origin: str) -> None:
    with pytest.raises(ValueError, match="trusted_origins"):
        SecuritySettings(trusted_origins=(origin,))


async def test_the_cookie_carries_domain_path_and_same_site() -> None:
    policy = SessionSettings(
        csrf_secret=SECRET,
        cookie_domain="example.com",
        cookie_path="/session",
        cookie_samesite="None",
    )
    app = Hinoki(include=ROUTES, modules=[SessionModule(MemorySessionStore(), policy)])
    async with ASGIClient(app) as client:
        started = await client.post("/session/start")
        set_cookie = started.headers["set-cookie"]
        cookie = set_cookie.split(";")[0]
        token = await client.get("/session/token", headers={"cookie": cookie})
        ended = await client.post(
            "/session/end",
            headers={"cookie": cookie, "x-csrf-token": token.body["csrf"]},
        )
    for header in (set_cookie, ended.headers["set-cookie"]):
        assert "Domain=example.com" in header
        assert "Path=/session" in header
        assert "SameSite=None" in header
        assert "Secure" in header
    assert "Max-Age=0" in ended.headers["set-cookie"]


@pytest.mark.parametrize(
    "options",
    [
        {"cookie_samesite": "None", "cookie_secure": False},
        {"cookie_samesite": "lax"},
        {"cookie_name": "__Host-s", "cookie_domain": "example.com"},
        {"cookie_name": "__Host-s", "cookie_path": "/a"},
        {"cookie_name": "__Secure-s", "cookie_secure": False},
        {"cookie_path": "relative"},
        {"cookie_path": "/a;b"},
        {"cookie_domain": "a b"},
        {"cookie_domain": ""},
        {"cookie_domain": ".."},
        {"cookie_domain": "example..com"},
        {"cookie_domain": "-a.com"},
        {"cookie_domain": "com"},
    ],
)
def test_cookie_options_a_browser_would_drop_are_refused(
    options: dict[str, Any],
) -> None:
    with pytest.raises(ValueError, match=r"(?i)cookie|domain|path"):
        SessionSettings(csrf_secret=SECRET, **options)


def test_a_lifetime_that_is_not_positive_is_refused() -> None:
    session = Session(MemorySessionStore(), SessionSettings(csrf_secret=SECRET))
    with pytest.raises(ValueError, match="lifetime"):
        session.expire_after(timedelta(0))


async def lifetime_after(store: SessionStore) -> timedelta:
    policy = SessionSettings(csrf_secret=SECRET)
    first = Session(store, policy)
    first["n"] = 1
    await first.commit()
    loaded = await Session.from_cookie(store, first.token, policy)
    loaded.expire_after(timedelta(minutes=5))
    header = await loaded.commit()
    assert header is not None
    assert int(header[1].split("Max-Age=")[1].split(";")[0]) <= 300
    again = await Session.from_cookie(store, first.token, policy)
    late = datetime.now(UTC) + timedelta(minutes=6)
    expired = await Session.from_cookie(store, first.token, policy, now=late)
    assert expired.is_new
    return again.expires_at - datetime.now(UTC)


@asynccontextmanager
async def session_store(kind: str, tmp_path: Path) -> AsyncIterator[SessionStore]:
    if kind == "memory":
        yield MemorySessionStore()
    elif kind == "redis":
        with DisposableRedis(tmp_path) as server:
            redis = Redis(server.url)
            store = RedisSessionStore()
            store.bind(redis)
            try:
                yield store
            finally:
                await redis.aclose()
    else:
        database = await Database.connect(f"sqlite://{tmp_path}/s.sqlite3")
        try:
            await database.aexecute(
                "CREATE TABLE hinoki_sessions (token_hash varchar(64) PRIMARY KEY, "
                "data text NOT NULL, created_at text NOT NULL, "
                "expires_at text NOT NULL, idle_expires_at text NOT NULL, "
                "last_seen_at text NOT NULL, subject varchar(255), "
                "revoked integer NOT NULL DEFAULT 0)"
            )
            yield DatabaseSessionStore(database)
        finally:
            database.close()


@pytest.mark.parametrize("kind", ["memory", "database", "redis"])
async def test_a_session_keeps_its_own_lifetime(kind: str, tmp_path: Path) -> None:
    async with session_store(kind, tmp_path) as store:
        remaining = await lifetime_after(store)
    assert timedelta(minutes=4) < remaining <= timedelta(minutes=5)


async def revoked_after_shortening(store: SessionStore) -> None:
    """A request that loaded the session before it was shortened and revoked,
    and ends after that shorter lifetime, cannot bring it back."""
    policy = SessionSettings(csrf_secret=SECRET)
    first = Session(store, policy)
    first["n"] = 1
    await first.commit()
    slow = await Session.from_cookie(store, first.token, policy)
    other = await Session.from_cookie(store, first.token, policy)
    other.expire_after(timedelta(milliseconds=50))
    await other.commit()
    ended = await Session.from_cookie(store, first.token, policy)
    await ended.invalidate()
    await ended.commit()
    await asyncio.sleep(0.2)
    await store.purge_expired()
    slow["n"] = 2
    with pytest.raises(SessionUnavailable):
        await slow.commit()
    assert (await Session.from_cookie(store, first.token, policy)).is_new


async def extended_after_expiry(store: SessionStore) -> None:
    """A session that ran out while a request held it is not extended by it."""
    policy = SessionSettings(csrf_secret=SECRET)
    first = Session(store, policy)
    first.expire_after(timedelta(milliseconds=50))
    await first.commit()
    held = await Session.from_cookie(store, first.token, policy)
    await asyncio.sleep(0.2)
    held.expire_after(timedelta(days=30))
    with pytest.raises(SessionUnavailable):
        await held.commit()


@pytest.mark.parametrize("scenario", [revoked_after_shortening, extended_after_expiry])
@pytest.mark.parametrize("kind", ["memory", "database", "redis"])
async def test_an_older_request_cannot_revive_a_session(
    kind: str,
    scenario: Callable[[SessionStore], Awaitable[None]],
    tmp_path: Path,
) -> None:
    async with session_store(kind, tmp_path) as store:
        await scenario(store)


@pytest.mark.parametrize(
    "origin", ["https://my_app.example.com", "https://[::1]:8443", "HTTP://LOCALHOST"]
)
def test_origins_a_browser_sends_are_accepted(origin: str) -> None:
    assert SecuritySettings(trusted_origins=(origin,)).trusted_origins == (origin,)
