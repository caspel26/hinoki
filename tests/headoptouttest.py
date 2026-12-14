"""``head=False`` and ``implicit_head=False``: a ``GET`` action whose handler must
not run for ``HEAD`` answers it 405, on Kiso, ASGI and WSGI."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from hinoki import API, Hinoki, Mount, RouteGroup, db, http
from hinoki.admin import Admin
from hinoki.db import DatabaseModule
from hinoki.http import Request
from hinoki.settings import AppSettings
from tests.hostexempttest import SECRET, SERVERS, STARTERS, Answer, Send

HOST = "t"
RUNS: list[str] = []
NO_TXN_REASON = "writes to an external service outside a transaction"


@http.get("/redeem/{code}", head=False)
async def redeem(code: str) -> dict[str, str]:
    RUNS.append(code)
    return {"code": code}


# ``Request`` keeps this one on the Python lane of Kiso.
@http.get("/consume", head=False)
async def consume(request: Request) -> dict[str, str]:
    RUNS.append(request.path)
    return {}


@http.delete("/redeem/{code}")
async def revoke(code: str) -> dict[str, str]:
    return {"code": code}


@http.get("/read")
async def read() -> dict[str, str]:
    return {}


# A literal route beside an overlapping parameter route that does answer HEAD.
@http.get("/items/once", head=False)
async def once() -> dict[str, str]:
    RUNS.append("once")
    return {}


@http.get("/items/{item}")
async def item_of(item: str) -> dict[str, str]:
    RUNS.append(item)
    return {}


tokens = RouteGroup("/tokens", head=False)


@tokens.get("/spend")
async def spend() -> dict[str, str]:
    RUNS.append("spend")
    return {}


@tokens.get("/peek", head=True)
async def peek() -> dict[str, str]:
    return {}


@tokens.post("/issue")
async def issue() -> dict[str, str]:
    return {}


class States(API, path="/states", head=False):
    @http.get("/take")
    async def take(self) -> dict[str, str]:
        RUNS.append("take")
        return {}

    @http.get("/show", head=True)
    async def show(self) -> dict[str, str]:
        return {}


class LoginStates(States, path="/logins"):
    pass


@pytest.fixture(autouse=True)
def forget_runs() -> None:
    RUNS.clear()


def route_app() -> Hinoki:
    return Hinoki(
        include=[
            redeem,
            consume,
            revoke,
            read,
            once,
            item_of,
            tokens,
            States,
            LoginStates,
        ]
    )


@pytest.fixture(params=SERVERS)
async def server(request: pytest.FixtureRequest) -> AsyncIterator[Send]:
    async with STARTERS[request.param](route_app()) as send:
        yield send


async def head(send: Send, path: str) -> Answer:
    return await send("HEAD", path, HOST)


@pytest.mark.parametrize(
    "path",
    [
        "/redeem/abc",
        "/consume",
        "/items/once",
        "/tokens/spend",
        "/states/take",
        "/logins/take",
    ],
)
async def test_head_on_an_opted_out_action_is_405_and_runs_nothing(
    server: Send, path: str
) -> None:
    reply = await head(server, path)
    assert (reply.status, reply.body) == (405, b"")
    assert "HEAD" not in reply.headers["allow"]
    assert "GET" in reply.headers["allow"]
    assert RUNS == []


async def test_get_still_runs_the_opted_out_action(server: Send) -> None:
    assert (await server("GET", "/redeem/abc", HOST)).status == 200
    assert RUNS == ["abc"]


@pytest.mark.parametrize(
    "path", ["/read", "/items/other", "/tokens/peek", "/states/show", "/logins/show"]
)
async def test_head_is_still_answered_elsewhere(server: Send, path: str) -> None:
    assert (await head(server, path)).status == 200


@pytest.mark.parametrize(
    ("path", "allow"),
    [("/redeem/abc", "GET, DELETE"), ("/read", "GET, HEAD")],
)
async def test_a_wrong_method_advertises_head_only_where_it_is_answered(
    server: Send, path: str, allow: str
) -> None:
    reply = await server("PUT", path, HOST)
    assert (reply.status, reply.headers["allow"]) == (405, allow)


@pytest.mark.parametrize("kind", SERVERS)
async def test_the_application_turns_head_off_unless_an_action_asks_for_it(
    kind: str,
) -> None:
    app = Hinoki(include=[read, item_of, tokens_app_group()], implicit_head=False)
    async with STARTERS[kind](app) as send:
        for path in ("/read", "/items/a", "/g/default"):
            reply = await head(send, path)
            assert (reply.status, reply.headers["allow"]) == (405, "GET")
        assert (await head(send, "/g/wanted")).status == 200
        assert (await send("GET", "/read", HOST)).status == 200
    assert RUNS == []


def tokens_app_group() -> RouteGroup:
    """A group that says nothing about ``head`` (a group is included only once)."""
    group = RouteGroup("/g")

    @group.get("/default")
    async def by_default() -> dict[str, str]:
        RUNS.append("default")
        return {}

    @group.get("/wanted", head=True)
    async def wanted() -> dict[str, str]:
        return {}

    return group


def test_resolve_follows_the_option() -> None:
    app = route_app()
    assert app.resolve("HEAD", "/redeem/abc") is None
    assert app.resolve("HEAD", "/read") is not None


def test_head_is_only_for_get_actions() -> None:
    group = RouteGroup("/x")
    with pytest.raises(ValueError, match="only for GET"):
        group.post("/y", head=False)


def test_head_takes_a_boolean() -> None:
    async def plain() -> None:
        return None

    with pytest.raises(ValueError, match="True or False"):
        http.get("/y", head="no")(plain)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="True or False"):
        Hinoki(implicit_head="no")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="True or False"):
        Mount("/x", read, implicit_head="no")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="True or False"):
        Admin(implicit_head="no")  # type: ignore[arg-type]


class SharedResource(API, path="/shared"):
    @http.get("/one")
    async def one(self) -> dict[str, str]:
        RUNS.append("shared")
        return {"ok": "yes"}


class HeadOnAPI(API, path="/api-on", head=True):
    @http.get("/show")
    async def show(self) -> dict[str, str]:
        return {"ok": "yes"}


@http.get("/action-on", head=True)
async def action_on() -> dict[str, str]:
    return {"ok": "yes"}


@http.get("/atomic-write", atomic=True)
async def atomic_write() -> dict[str, str]:
    RUNS.append("atomic")
    return {"ok": "yes"}


@http.get("/atomic-head-on", atomic=True, head=True)
async def atomic_head_on() -> dict[str, str]:
    return {"ok": "yes"}


@http.get("/non-atomic", atomic=False)
async def non_atomic() -> dict[str, str]:
    return {"ok": "yes"}


@http.get("/no-txn", atomic=db.NoTransaction(NO_TXN_REASON))
async def no_txn_write() -> dict[str, str]:
    RUNS.append("no-txn")
    return {"ok": "yes"}


@http.get("/no-txn-head-on", atomic=db.NoTransaction(NO_TXN_REASON), head=True)
async def no_txn_head_on() -> dict[str, str]:
    return {"ok": "yes"}


class AtomicHeadOnAPI(API, path="/atomic-api", head=True):
    @http.get("/write", atomic=True)
    async def write(self) -> dict[str, str]:
        RUNS.append("api-atomic")
        return {"ok": "yes"}

    @http.get("/no-txn", atomic=db.NoTransaction(NO_TXN_REASON))
    async def no_txn(self) -> dict[str, str]:
        RUNS.append("api-no-txn")
        return {"ok": "yes"}


def atomic_head_on_group() -> RouteGroup:
    group = RouteGroup("/atomic-group", head=True)

    @group.get("/write", atomic=True)
    async def write() -> dict[str, str]:
        RUNS.append("group-atomic")
        return {"ok": "yes"}

    @group.get("/no-txn", atomic=db.NoTransaction(NO_TXN_REASON))
    async def no_txn() -> dict[str, str]:
        RUNS.append("group-no-txn")
        return {"ok": "yes"}

    return group


@pytest.mark.parametrize("kind", SERVERS)
@pytest.mark.parametrize("mounted", [True, False])
async def test_admin_implicit_head_true_beats_app_false(
    kind: str, mounted: bool, tmp_path: Path
) -> None:
    site = Admin(secret=SECRET, implicit_head=True)
    item: Mount | Admin = Mount("/admin", site) if mounted else site
    app = Hinoki(
        implicit_head=False,
        settings=AppSettings(allowed_hosts=(HOST,)),
        include=[read, item],
        modules=[
            DatabaseModule(f"sqlite://{tmp_path / 'admin-on.sqlite3'}", max_size=1)
        ],
    )
    async with STARTERS[kind](app) as send:
        assert (await head(send, "/admin/login")).status == 200
        # HEAD opt-in stays scoped to the admin and never enables HEAD elsewhere.
        other = await head(send, "/read")
        assert (other.status, other.body, other.headers["allow"]) == (405, b"", "GET")


@pytest.mark.parametrize("kind", SERVERS)
async def test_mounted_trailing_slash_admin_head_stays_scoped(
    kind: str, tmp_path: Path
) -> None:
    site = Admin(secret=SECRET, implicit_head=True, trailing_slash=True)
    app = Hinoki(
        implicit_head=False,
        settings=AppSettings(allowed_hosts=(HOST,)),
        include=[read, Mount("/admin", site)],
        modules=[
            DatabaseModule(f"sqlite://{tmp_path / 'admin-ts-head.sqlite3'}", max_size=1)
        ],
    )
    async with STARTERS[kind](app) as send:
        login = await head(send, "/admin/login/")
        assert (login.status, login.body) == (200, b"")
        bare_login = await head(send, "/admin/login")
        assert (bare_login.status, bare_login.body, bare_login.headers["location"]) == (
            308,
            b"",
            "/admin/login/",
        )
        root = await head(send, "/admin/")
        assert (root.status, root.body, root.headers["location"]) == (
            303,
            b"",
            "/admin/login/",
        )
        bare_root = await head(send, "/admin")
        assert (bare_root.status, bare_root.body, bare_root.headers["location"]) == (
            308,
            b"",
            "/admin/",
        )
        other = await head(send, "/read")
        assert (other.status, other.body, other.headers["allow"]) == (405, b"", "GET")


@pytest.mark.parametrize("kind", SERVERS)
@pytest.mark.parametrize("mounted", [True, False])
async def test_admin_inherits_app_implicit_head_false(
    kind: str, mounted: bool, tmp_path: Path
) -> None:
    site = Admin(secret=SECRET)
    item: Mount | Admin = Mount("/admin", site) if mounted else site
    app = Hinoki(
        implicit_head=False,
        settings=AppSettings(allowed_hosts=(HOST,)),
        include=[item],
        modules=[
            DatabaseModule(f"sqlite://{tmp_path / 'admin-off.sqlite3'}", max_size=1)
        ],
    )
    async with STARTERS[kind](app) as send:
        reply = await head(send, "/admin/login")
        assert (reply.status, reply.body) == (405, b"")
        assert "HEAD" not in reply.headers["allow"]
        assert "GET" in reply.headers["allow"]


@pytest.mark.parametrize("kind", SERVERS)
async def test_mount_implicit_head_scoping_and_precedence(kind: str) -> None:
    app = Hinoki(
        include=[
            read,
            Mount("/off", item_of, action_on, HeadOnAPI, implicit_head=False),
            Mount(
                "/outer",
                Mount("/inner", item_of, implicit_head=True),
                Mount("/inherit", item_of),
                implicit_head=False,
            ),
        ]
    )
    async with STARTERS[kind](app) as send:
        assert (await head(send, "/read")).status == 200
        off = await head(send, "/off/items/a")
        assert (off.status, off.headers["allow"]) == (405, "GET")
        assert (await head(send, "/off/action-on")).status == 200
        assert (await head(send, "/off/api-on/show")).status == 200
        assert (await head(send, "/outer/inner/items/a")).status == 200
        inherited = await head(send, "/outer/inherit/items/a")
        assert (inherited.status, inherited.headers["allow"]) == (405, "GET")
    assert RUNS == ["a"]


@pytest.mark.parametrize("kind", SERVERS)
async def test_same_api_class_under_two_mounts_resolves_independently(
    kind: str,
) -> None:
    app = Hinoki(
        include=[
            Mount("/off", SharedResource, implicit_head=False),
            Mount("/on", SharedResource, implicit_head=True),
        ]
    )
    async with STARTERS[kind](app) as send:
        off = await head(send, "/off/shared/one")
        assert (off.status, off.headers["allow"]) == (405, "GET")
        assert (await head(send, "/on/shared/one")).status == 200


@pytest.mark.parametrize("kind", SERVERS)
async def test_atomic_and_no_transaction_get_rules(kind: str, tmp_path: Path) -> None:
    app = Hinoki(
        implicit_head=True,
        include=[
            atomic_write,
            atomic_head_on,
            non_atomic,
            no_txn_write,
            no_txn_head_on,
            AtomicHeadOnAPI,
            atomic_head_on_group(),
            Mount("/mounted", atomic_write, no_txn_write, implicit_head=True),
        ],
        modules=[DatabaseModule(f"sqlite://{tmp_path / 'atomic.sqlite3'}", max_size=1)],
    )
    async with STARTERS[kind](app) as send:
        for path in (
            "/atomic-write",
            "/no-txn",
            "/atomic-api/write",
            "/atomic-api/no-txn",
            "/atomic-group/write",
            "/atomic-group/no-txn",
            "/mounted/atomic-write",
            "/mounted/no-txn",
        ):
            reply = await head(send, path)
            assert (reply.status, reply.body, reply.headers["allow"]) == (
                405,
                b"",
                "GET",
            )
        assert RUNS == []

        assert (await send("GET", "/atomic-write", HOST)).status == 200
        assert (await send("GET", "/no-txn", HOST)).status == 200
        assert RUNS == ["atomic", "no-txn"]

        for path in ("/atomic-head-on", "/non-atomic", "/no-txn-head-on"):
            assert (await head(send, path)).status == 200
