"""The ``{*name}`` tail segment: reserved for ``http.Static``, refused elsewhere."""

from collections.abc import Callable

import pytest

from hinoki import API, Hinoki, RouteGroup, http
from hinoki.core import Router
from hinoki.errors import RegistrationError
from hinoki.routing import STATIC_ATTR, Includable, Mount
from hinoki.testing import ASGIClient
from hinoki.websocket import WebSocket


def plain_tail() -> Includable:
    @http.get("/files/{*rest}")
    async def files(rest: str) -> dict[str, str]:
        return {"rest": rest}

    return files


def class_prefix_tail() -> Includable:
    class Files(API, path="/files/{*rest}"):
        @http.get("/")
        async def show(self, rest: str) -> dict[str, str]:
            return {"rest": rest}

    return Files


def mount_prefix_tail() -> Includable:
    @http.get("/")
    async def show(rest: str) -> dict[str, str]:
        return {"rest": rest}

    return Mount("/files/{*rest}", show)


def group_tail() -> Includable:
    group = RouteGroup("/files")

    @group.get("/{*rest}")
    async def show(rest: str) -> dict[str, str]:
        return {"rest": rest}

    return group


def websocket_tail() -> Includable:
    @http.websocket("/live/{*rest}")
    async def live(socket: WebSocket, rest: str) -> None:
        await socket.close()

    return live


@pytest.mark.parametrize(
    "declare",
    [plain_tail, class_prefix_tail, mount_prefix_tail, group_tail, websocket_tail],
)
def test_a_tail_segment_in_a_user_path_is_refused(
    declare: Callable[[], Includable],
) -> None:
    app = Hinoki()
    with pytest.raises(RegistrationError, match=r"reserved for http\.Static"):
        app.include(declare())
    assert not app.routes
    assert not app.websockets


async def test_a_marked_handler_binds_the_tail_by_its_name() -> None:
    async def files(rest: str) -> dict[str, str]:
        return {"rest": rest}

    setattr(files, STATIC_ATTR, True)
    app = Hinoki(include=[http.get("/files/{*rest}")(files)])
    found = app.resolve("GET", "/files/a/b.css")
    assert found is not None
    assert found[1] == {"rest": "a/b.css"}
    async with ASGIClient(app) as client:
        answer = await client.get("/files/sub/x.js")
        assert answer.status == 200
        assert answer.body == {"rest": "sub/x.js"}
        assert (await client.get("/files")).status == 404
        assert (await client.get("/files/")).status == 404


def test_the_router_reports_the_tail_name_without_its_star() -> None:
    router = Router()
    router.add("GET", "/s/{*path}", 0)
    assert router.find("GET", "/s/a/b") == (0, {"path": "a/b"})
    assert router.find("GET", "/s") is None
    with pytest.raises(ValueError, match="invalid path template"):
        router.add("GET", "/t/{*path}/x", 1)
