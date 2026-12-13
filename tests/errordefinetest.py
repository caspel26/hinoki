"""``errors.define`` and ``errors.define_many``: catalogue entries in one call."""

import pickle
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from hinoki import Hinoki, Schema, errors, http
from hinoki.db import Database, DatabaseModule
from hinoki.errors import ErrorEvent, ErrorSpec, ErrorTable
from hinoki.http import Response
from hinoki.orm import current_database, use_database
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


class RowDetail(Schema):
    reason: str


DomainErrors = errors.define_many(
    {
        "not_found": (404, "Resource was not found."),
        "already_used": ErrorSpec(
            "already_used", 409, "Already used.", commit=False, details=RowDetail
        ),
        "idp_missing": ErrorSpec("011_001", 404, "Identity provider missing."),
    },
    commit=True,
)


def test_define_many_mapping_shared_defaults_and_overrides() -> None:
    assert isinstance(DomainErrors, ErrorTable)
    assert len(DomainErrors) == 3
    assert list(DomainErrors) == ["not_found", "already_used", "idp_missing"]
    assert DomainErrors.not_found is DomainErrors["not_found"]
    assert DomainErrors.not_found.__module__ == __name__
    assert DomainErrors.not_found.__name__ == "NotFound"
    assert DomainErrors.not_found.commit is True
    assert DomainErrors.not_found.status == 404
    assert DomainErrors.not_found.code == "not_found"
    assert DomainErrors.already_used.commit is False
    assert DomainErrors.already_used.details_schema is RowDetail
    assert DomainErrors.idp_missing.code == "011_001"
    assert DomainErrors.idp_missing.commit is True
    assert "not_found" in dir(DomainErrors)
    with pytest.raises(AttributeError):
        _ = DomainErrors.does_not_exist
    with pytest.raises(KeyError):
        _ = DomainErrors["does_not_exist"]


def test_define_many_sequence_and_shared_status_and_base() -> None:
    seq = errors.define_many(
        [
            ErrorSpec("bad_email", message="Invalid email."),
            ErrorSpec("bad_phone", message="Invalid phone.", commit=True),
            ErrorSpec("012_003", 422, "Numeric code."),
            ErrorSpec("012_004", message="Named code.", name="NamedFailure"),
        ],
        status=400,
        base=errors.BadRequest,
    )
    assert issubclass(seq.bad_email, errors.BadRequest)
    assert (seq.bad_email.status, seq.bad_email.commit) == (400, False)
    assert (seq.bad_phone.status, seq.bad_phone.commit) == (400, True)
    assert seq["012_003"].__name__ == "Error012003"
    assert seq["012_003"].status == 422
    assert seq.NamedFailure.code == "012_004"
    assert seq.NamedFailure.status == 400

    shorthand = errors.define_many(
        {"expired": "Token expired.", "revoked": "Token revoked."},
        status=401,
        commit=True,
        base=errors.Unauthorized,
    )
    assert isinstance(shorthand.expired(), errors.Unauthorized)
    assert (shorthand.expired.status, shorthand.expired.commit) == (401, True)


def test_define_many_identity_and_pickle_stability() -> None:
    first = errors.define_many({"gone": (410, "Gone.")}, commit=True)
    second = errors.define_many({"gone": (410, "Gone.")}, commit=True)
    assert first.gone is first["gone"]
    assert first.gone is not second.gone

    assert (
        pickle.loads(pickle.dumps(DomainErrors.not_found))  # noqa: S301
        is DomainErrors.not_found
    )
    assert pickle.loads(pickle.dumps(first.gone)) is first.gone  # noqa: S301

    instance = DomainErrors.not_found("missing item", headers={"X-Hint": "1"})
    restored = pickle.loads(pickle.dumps(instance))  # noqa: S301
    assert type(restored) is DomainErrors.not_found
    assert (restored.status, restored.code, restored.message) == (
        404,
        "not_found",
        "missing item",
    )
    assert restored.commit is True
    assert restored.headers == {"X-Hint": "1"}

    table_restored = pickle.loads(pickle.dumps(DomainErrors))  # noqa: S301
    assert table_restored.not_found is DomainErrors.not_found
    assert table_restored.already_used is DomainErrors.already_used


@pytest.mark.parametrize(
    ("table", "kwargs", "exc", "match"),
    [
        ({"": (400, "m")}, {}, ValueError, "code"),
        ([ErrorSpec("", 400, "m")], {}, ValueError, "code"),
        ([ErrorSpec("", 400, "m", name="Named")], {}, ValueError, "code"),
        (
            [ErrorSpec("dup", 400, "m1"), ErrorSpec("dup", 409, "m2")],
            {},
            ValueError,
            "duplicate error code",
        ),
        (
            {"a": ErrorSpec("dup", 400, "m1"), "b": ErrorSpec("dup", 409, "m2")},
            {},
            ValueError,
            "duplicate error code",
        ),
        (
            [
                ErrorSpec("c1", 400, "m1", name="Same"),
                ErrorSpec("c2", 400, "m2", name="Same"),
            ],
            {},
            ValueError,
            "duplicate error key",
        ),
        ({"bad": (200, "m")}, {}, ValueError, "status"),
        ({"bad": (600, "m")}, {}, ValueError, "status"),
        ({"bad": "m"}, {}, ValueError, "status"),
        ({}, {"status": 200}, ValueError, "status"),
        ({"bad": (400, "m")}, {"commit": "yes"}, TypeError, "commit"),
        ({"bad": (400, "m")}, {"commit": 1}, TypeError, "commit"),
        ([ErrorSpec("bad", 400, "m", commit="yes")], {}, TypeError, "commit"),  # type: ignore[arg-type]
        ([ErrorSpec("bad", 400, "m", commit=1)], {}, TypeError, "commit"),  # type: ignore[arg-type]
        ({"bad": (400, "m")}, {"base": object}, TypeError, "APIError"),
        ([ErrorSpec("bad", 400, "m", base=object)], {}, TypeError, "APIError"),  # type: ignore[arg-type]
        ([ErrorSpec("bad", 400, "m", details=dict)], {}, TypeError, "details_schema"),  # type: ignore[arg-type]
        ("not-a-table", {}, TypeError, "table"),
        ([("a", 400, "m")], {}, TypeError, "ErrorSpec"),
        ({"bad": (400, 123)}, {}, TypeError, "str"),
    ],
)
def test_define_many_validation_matches_define(
    table: object,
    kwargs: dict[str, object],
    exc: type[Exception],
    match: str,
) -> None:
    with pytest.raises(exc, match=match):
        errors.define_many(table, **kwargs)  # type: ignore[arg-type]


async def test_define_many_works_in_openapi_and_error_formatter() -> None:
    @http.get("/domain/{item_id}", errors=tuple(DomainErrors.values()))
    async def read_domain(item_id: int) -> dict[str, int]:
        if item_id == 0:
            raise DomainErrors.not_found()
        raise DomainErrors["already_used"](details=RowDetail(reason="locked"))

    seen: list[ErrorEvent] = []

    def formatter(event: ErrorEvent) -> Response | None:
        seen.append(event)
        return None

    app = Hinoki(include=[read_domain], error_formatter=formatter)
    async with ASGIClient(app, strict_errors=True) as client:
        r404 = await client.get("/domain/0")
        r409 = await client.get("/domain/1")

    assert (r404.status, r404.body["error"]) == (404, "not_found")
    assert (r409.status, r409.body["error"]) == (409, "already_used")
    assert r409.body["details"] == [{"reason": "locked"}]
    assert [(e.status, e.code) for e in seen] == [
        (404, "not_found"),
        (409, "already_used"),
    ]

    responses = app.openapi()["paths"]["/domain/{item_id}"]["get"]["responses"]
    enum_404 = responses["404"]["content"]["application/json"]["schema"]["allOf"][1][
        "properties"
    ]["error"]["enum"]
    assert set(enum_404) == {"not_found", "011_001"}
    assert "409" in responses


@pytest.fixture
async def commit_db(tmp_path: Path) -> AsyncIterator[tuple[Database, str]]:
    url = f"sqlite://{tmp_path / 'define-many.sqlite3'}"
    opened = await Database.connect(url, max_size=2)
    await opened.aexecute("CREATE TABLE dm_items (name text PRIMARY KEY)")
    try:
        with use_database(opened):
            yield opened, url
    finally:
        opened.close()


async def test_define_many_commit_default_and_override_in_atomic_action(
    commit_db: tuple[Database, str],
) -> None:
    database, url = commit_db

    @http.post("/dm/commit", atomic=True, errors=(DomainErrors.not_found,))
    async def commit_route() -> dict[str, str]:
        await current_database().aexecute(
            "INSERT INTO dm_items (name) VALUES (?)", "kept"
        )
        raise DomainErrors.not_found()

    @http.post("/dm/rollback", atomic=True, errors=(DomainErrors.already_used,))
    async def rollback_route() -> dict[str, str]:
        await current_database().aexecute(
            "INSERT INTO dm_items (name) VALUES (?)", "undone"
        )
        raise DomainErrors.already_used()

    app = Hinoki(include=[commit_route, rollback_route], modules=[DatabaseModule(url)])
    async with ASGIClient(app, strict_errors=True) as client:
        r_commit = await client.post("/dm/commit")
        r_rollback = await client.post("/dm/rollback")

    assert (r_commit.status, r_commit.body["error"]) == (404, "not_found")
    assert (r_rollback.status, r_rollback.body["error"]) == (409, "already_used")
    rows = await database.afetch("SELECT name FROM dm_items ORDER BY name")
    assert [row["name"] for row in rows] == ["kept"]
