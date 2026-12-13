"""``Mount(error_formatter=...)`` answers errors under its prefix first."""

from __future__ import annotations

import json
from typing import Any

import pytest

from hinoki import Hinoki, errors, http
from hinoki.errors import ErrorEvent, formatter_statuses
from hinoki.http import Response
from hinoki.routing import Mount
from hinoki.testing import ASGIClient


def shaped(tag: str) -> Any:
    def formatter(event: ErrorEvent) -> Response | None:
        return Response(
            event.status,
            json.dumps({"by": tag, "code": event.code}),
            content_type="application/json",
        )

    return formatter


@http.get("/items/{item_id}")
async def item(item_id: int) -> dict[str, int]:
    return {"id": item_id}


@http.get("/other/{item_id}")
async def other(item_id: int) -> dict[str, int]:
    return {"id": item_id}


def make_app(**mount_options: Any) -> Hinoki:
    return Hinoki(
        error_formatter=shaped("app"),
        include=[Mount("/v2", item, **mount_options), other],
    )


async def test_the_mount_formatter_answers_errors_under_its_prefix_only() -> None:
    app = make_app(error_formatter=shaped("mount"))
    async with ASGIClient(app) as client:
        inside = await client.get("/v2/items/abc")
        unmatched = await client.get("/v2/missing")
        outside = await client.get("/other/abc")
    assert inside.body["by"] == "mount"
    assert unmatched.body["by"] == "mount"
    assert outside.body["by"] == "app"


async def test_a_prefix_is_matched_by_whole_segments() -> None:
    app = Hinoki(
        error_formatter=shaped("app"),
        include=[Mount("/v2", item, error_formatter=shaped("mount"))],
    )
    async with ASGIClient(app) as client:
        sibling = await client.get("/v2x/items/1")
    assert sibling.body["by"] == "app"


async def test_statuses_hand_other_answers_back_to_the_application() -> None:
    app = make_app(error_formatter=shaped("mount"), error_statuses=[404])
    async with ASGIClient(app) as client:
        not_found = await client.get("/v2/missing")
        invalid = await client.get("/v2/items/abc")
    assert not_found.body["by"] == "mount"
    assert invalid.body["by"] == "app"


def test_the_runtime_scope_is_the_union_of_every_formatter() -> None:
    scoped_app = Hinoki(
        error_formatter=errors.scoped(shaped("app"), [500]),
        include=[
            Mount(
                "/v2",
                item,
                error_formatter=shaped("mount"),
                error_statuses=[404],
            )
        ],
    )
    assert formatter_statuses(scoped_app.errors.formatter) == frozenset({404, 500})
    unscoped = make_app(error_formatter=shaped("mount"), error_statuses=[404])
    assert formatter_statuses(unscoped.errors.formatter) is None


def test_a_mount_without_a_formatter_cannot_name_statuses() -> None:
    with pytest.raises(ValueError, match="needs an error_formatter"):
        Mount("/v2", item, error_statuses=[404])


def test_two_mounts_cannot_share_a_prefix_and_the_app_stays_unchanged() -> None:
    app = Hinoki(include=[Mount("/v2", item, error_formatter=shaped("one"))])
    with pytest.raises(ValueError, match="already has an error_formatter"):
        app.include(Mount("/v2", other, error_formatter=shaped("two")))
    assert [route.path for route in app.routes] == ["/v2/items/{item_id}"]
