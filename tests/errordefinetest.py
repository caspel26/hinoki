"""``errors.define``: a catalogue entry as one call."""

import pytest

from hinoki import Hinoki, errors, http
from hinoki.errors import ErrorEvent
from hinoki.http import Response
from hinoki.testing import ASGIClient

IdpNotFound = errors.define(
    "IdpNotFound",
    code="011_001",
    status=404,
    message="The identity provider was not found",
)


@http.get("/idp/{idp_id}", errors=(IdpNotFound,))
async def idp(idp_id: int) -> dict[str, int]:
    raise IdpNotFound()


def test_define_validates_base_is_api_error_subclass() -> None:
    custom = errors.define(
        "CustomNotFound",
        code="custom_404",
        status=404,
        message="Missing",
        base=errors.NotFound,
    )
    assert isinstance(custom(), errors.NotFound)
    with pytest.raises(TypeError, match="APIError"):
        errors.define(
            "BadBase",
            code="bad",
            status=400,
            message="m",
            base=object,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"code": "", "status": 404, "message": "m"}, "code"),
        ({"code": "x", "status": 200, "message": "m"}, "status"),
        ({"code": "x", "status": 600, "message": "m"}, "status"),
    ],
)
def test_define_validates_its_arguments(kwargs: dict[str, object], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        errors.define("Bad", **kwargs)  # type: ignore[arg-type]


async def test_a_defined_error_is_raised_declared_and_documented() -> None:
    app = Hinoki(include=[idp])
    async with ASGIClient(app, strict_errors=True) as client:
        reply = await client.get("/idp/1")
    assert reply.status == 404
    response = app.openapi()["paths"]["/idp/{idp_id}"]["get"]["responses"]["404"]
    schema = response["content"]["application/json"]["schema"]
    assert schema["allOf"][1]["properties"]["error"]["enum"] == ["011_001"]


async def test_the_formatter_sees_the_defined_code() -> None:
    seen: list[ErrorEvent] = []

    def formatter(event: ErrorEvent) -> Response | None:
        seen.append(event)
        return None

    async with ASGIClient(Hinoki(include=[idp], error_formatter=formatter)) as client:
        await client.get("/idp/1")
    assert [(e.status, e.code) for e in seen] == [(404, "011_001")]
