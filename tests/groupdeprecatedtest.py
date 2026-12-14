"""A group or class sets ``deprecated`` for its actions and refuses ``operation_id``."""

import logging
from datetime import UTC, date, datetime

import pytest

from hinoki import API, Hinoki, RouteGroup, http
from hinoki.cli.routes import lanes_of
from hinoki.testing import ASGIClient

legacy = RouteGroup("/legacy", deprecated=date(2026, 11, 22))


@legacy.get("/inherits")
async def inherits() -> dict[str, str]:
    return {"v": "inherits"}


@legacy.get("/revived", deprecated=False)
async def revived() -> dict[str, str]:
    return {"v": "revived"}


@legacy.get("/own", deprecated=True)
async def own() -> dict[str, str]:
    return {"v": "own"}


current = RouteGroup("/current")


@current.get("/kept")
async def kept() -> dict[str, str]:
    return {"v": "kept"}


@current.get("/sunset", deprecated=True)
async def sunset() -> dict[str, str]:
    return {"v": "sunset"}


class Old(API, path="/old", deprecated=True):
    @http.get("/a")
    async def a(self) -> dict[str, str]:
        return {"v": "a"}

    @http.get("/b", deprecated=False)
    async def b(self) -> dict[str, str]:
        return {"v": "b"}


def operations(app: Hinoki) -> dict[str, dict[str, object]]:
    return {path: item["get"] for path, item in app.openapi()["paths"].items()}


def test_the_document_marks_inherited_and_own_values() -> None:
    app = Hinoki(include=[legacy, current, Old])
    found = operations(app)
    flags = {path: op.get("deprecated") for path, op in found.items()}
    assert flags == {
        "/legacy/inherits": True,
        "/legacy/revived": None,
        "/legacy/own": True,
        "/current/kept": None,
        "/current/sunset": True,
        "/old/a": True,
        "/old/b": None,
    }


async def test_runtime_follows_the_effective_value() -> None:
    app = Hinoki(include=[legacy, current, Old])
    stamp = int(datetime(2026, 11, 22, tzinfo=UTC).timestamp())
    async with ASGIClient(app) as client:
        inherited = await client.get("/legacy/inherits")
        revived_reply = await client.get("/legacy/revived")
        own_reply = await client.get("/legacy/own")
        kept_reply = await client.get("/current/kept")
        class_reply = await client.get("/old/a")
    assert inherited.headers["deprecation"] == f"@{stamp}"
    assert own_reply.headers["deprecation"] == "true"
    assert class_reply.headers["deprecation"] == "true"
    assert "deprecation" not in revived_reply.headers
    assert "deprecation" not in kept_reply.headers


async def test_an_inherited_value_is_logged_and_leaves_the_native_lane(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = Hinoki(include=[legacy, current])
    lanes = {route.path: lanes_of(app)[id(route)] for route in app.routes}
    assert lanes["/legacy/inherits"] == ("python", "deprecated")
    assert lanes["/legacy/revived"][1] != "deprecated"
    with caplog.at_level(logging.WARNING, logger="hinoki.deprecated"):
        async with ASGIClient(app) as client:
            await client.get("/legacy/inherits")
            await client.get("/legacy/revived")
    assert [r.getMessage() for r in caplog.records] == [
        "deprecated action called: GET /legacy/inherits "
        "(1 call(s) since the last report)"
    ]


@pytest.mark.parametrize("value", ["yes", 1, datetime(2026, 1, 1, tzinfo=UTC)])
def test_a_group_or_class_refuses_a_bad_value(value: object) -> None:
    with pytest.raises(ValueError, match="takes True, False or a date"):
        RouteGroup("/x", deprecated=value)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="takes True, False or a date"):

        class Bad(API, path="/x", deprecated=value):  # type: ignore[arg-type]
            pass


def test_operation_id_is_refused_on_a_group_and_a_class() -> None:
    with pytest.raises(ValueError, match="declare it on each action"):
        RouteGroup("/x", operation_id="all")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="declare it on each action"):

        class Bad(API, path="/x", operation_id="all"):  # type: ignore[arg-type]
            pass


def test_an_action_still_declares_its_own_operation_id() -> None:
    group = RouteGroup("/named", deprecated=True)

    @group.get("/one", operation_id="oneOnly")
    async def one() -> dict[str, str]:
        return {}

    document = Hinoki(include=[group]).openapi()
    operation = document["paths"]["/named/one"]["get"]
    assert (operation["operationId"], operation["deprecated"]) == ("oneOnly", True)
