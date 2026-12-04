"""The typed error catalogue: ``details_schema``, ``ErrorEvent.error``, the OpenAPI
variants and the ``HNK-API-004`` consistency rule."""

import io
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any
from uuid import UUID

import jsonschema  # type: ignore[import-untyped]
import pytest

from hinoki import Access, Hinoki, Schema, errors, http
from hinoki.ai.openapidiff import breaking_changes
from hinoki.errors import ErrorContract, ErrorEvent
from hinoki.fields import Field
from hinoki.http import Response
from hinoki.rules import Actions, Project, RuleSet
from hinoki.runtime.kiso import KisoWorker
from hinoki.testing import ASGIClient
from hinoki.wsgi import WSGIAdapter
from tests.kisoservertest import fetch
from tests.providers import TokenAuth

INVOICE = UUID("8e0c1c2e-0000-4000-8000-000000000001")


class LockInfo(Schema):
    invoice_id: UUID
    locked_by: Annotated[str, Field(max_length=64, alias="lockedBy")]


class LockSubclass(LockInfo):
    extra: int = 0


class OtherInfo(Schema):
    note: Annotated[str, Field(max_length=10)]


class InvoiceLocked(errors.Conflict):
    code = "invoice_locked"
    message = "The invoice is locked by another update."
    details_schema = LockInfo


Busy = errors.define(
    "Busy", code="busy", status=409, message="Busy.", details=OtherInfo
)


def lock() -> LockInfo:
    return LockInfo(invoice_id=INVOICE, locked_by="billing-job")


def test_typed_details_accept_one_instance_a_list_or_none() -> None:
    one = InvoiceLocked(details=lock())
    assert one.details == [{"invoice_id": str(INVOICE), "lockedBy": "billing-job"}]
    assert InvoiceLocked(details=[lock(), lock()]).details == one.details * 2
    assert InvoiceLocked(details=(lock(),)).details == one.details
    assert InvoiceLocked(details=[]).details == []
    assert InvoiceLocked().details is None


@pytest.mark.parametrize(
    "details",
    [
        {"invoice_id": "x"},
        [{"invoice_id": "x"}],
        OtherInfo(note="n"),
        LockSubclass(invoice_id=INVOICE, locked_by="a"),
        [lock(), OtherInfo(note="n")],
        "text",
    ],
)
def test_typed_details_refuse_anything_but_the_exact_schema(details: Any) -> None:
    with pytest.raises(TypeError, match="LockInfo"):
        InvoiceLocked(details=details)


def test_an_untyped_error_keeps_its_details_as_given() -> None:
    assert errors.Conflict(details=[{"a": 1}]).details == [{"a": 1}]


def test_details_schema_must_be_a_schema() -> None:
    with pytest.raises(TypeError, match="details_schema"):

        class Bad(errors.Conflict):
            details_schema = dict  # type: ignore[assignment]

    with pytest.raises(TypeError, match="details_schema"):
        errors.define("Bad", code="b", status=409, message="m", details=dict)  # type: ignore[arg-type]
    assert Busy.details_schema is OtherInfo
    assert Busy(details=OtherInfo(note="n")).details == [{"note": "n"}]


@http.post("/invoices/{invoice_id}/send", errors=(errors.NotFound, InvoiceLocked))
async def send_invoice(invoice_id: UUID) -> dict[str, str]:
    raise InvoiceLocked(details=lock())


@http.post("/bad-details", errors=(InvoiceLocked,))
async def bad_details() -> dict[str, str]:
    raise InvoiceLocked(details={"invoice_id": "secret internals"})  # type: ignore[arg-type]


async def test_a_typed_error_answers_with_dumped_details_and_a_bad_one_is_a_500() -> (
    None
):
    async with ASGIClient(
        Hinoki(include=[send_invoice, bad_details]), strict_errors=True
    ) as client:
        reply = await client.post(f"/invoices/{INVOICE}/send")
        broken = await client.post("/bad-details")
    assert reply.status == 409
    assert reply.body["error"] == "invoice_locked"
    assert reply.body["details"] == [
        {"invoice_id": str(INVOICE), "lockedBy": "billing-job"}
    ]
    assert broken.status == 500
    assert broken.body["error"] == "internal_error"
    assert "secret" not in json.dumps(broken.body)


def violations(
    document: dict[str, Any], schema: dict[str, Any], body: Any
) -> list[str]:
    """What is wrong with ``body`` against the response ``schema`` of ``document``
    (empty when it conforms)."""
    root = {"components": document["components"], **schema}
    validator = jsonschema.Draft202012Validator(root)
    return [error.message for error in validator.iter_errors(body)]


def responses_of(app: Hinoki, path: str) -> dict[str, Any]:
    return app.openapi()["paths"][path]["post"]["responses"]  # type: ignore[no-any-return]


def test_a_typed_error_alone_is_one_variant_with_its_details() -> None:
    app = Hinoki(include=[send_invoice])
    document = app.openapi()
    schema = responses_of(app, "/invoices/{invoice_id}/send")["409"]["content"][
        "application/json"
    ]["schema"]
    assert schema == {
        "allOf": [
            {"$ref": "#/components/schemas/Error"},
            {
                "type": "object",
                "properties": {
                    "error": {"enum": ["invoice_locked"]},
                    "details": {
                        "type": "array",
                        "items": {"$ref": "#/components/schemas/LockInfo"},
                    },
                },
            },
        ]
    }
    assert "lockedBy" in document["components"]["schemas"]["LockInfo"]["properties"]


@http.post("/mixed", errors=(InvoiceLocked, errors.Conflict, Busy))
async def mixed() -> dict[str, str]:
    return {}


def test_a_mixed_status_group_is_an_any_of_of_variants() -> None:
    app = Hinoki(include=[mixed])
    schema = responses_of(app, "/mixed")["409"]["content"]["application/json"]["schema"]
    variants = schema["anyOf"]
    assert [v["allOf"][1]["properties"]["error"]["enum"] for v in variants] == [
        ["busy"],
        ["invoice_locked"],
        ["conflict"],
    ]
    assert "details" not in variants[2]["allOf"][1]["properties"]


@http.post("/plain", errors=(errors.NotFound, errors.Conflict))
async def plain() -> dict[str, str]:
    return {}


def test_documents_without_typed_errors_do_not_change() -> None:
    app = Hinoki(include=[plain])
    document = app.openapi()
    assert document["components"]["schemas"]["Error"]["properties"].keys() == {
        "error",
        "message",
        "request_id",
    }
    conflict = responses_of(app, "/plain")["409"]["content"]["application/json"]
    assert conflict["schema"] == {
        "allOf": [
            {"$ref": "#/components/schemas/Error"},
            {"type": "object", "properties": {"error": {"enum": ["conflict"]}}},
        ]
    }


@pytest.mark.parametrize("version", ["3.1", "3.2"])
def test_the_variants_are_documented_in_every_openapi_version(version: str) -> None:
    app = Hinoki(include=[mixed], openapi_version=version)  # type: ignore[arg-type]
    schema = responses_of(app, "/mixed")["409"]["content"]["application/json"]["schema"]
    assert len(schema["anyOf"]) == 3


def test_a_breaking_check_does_not_compare_error_bodies() -> None:
    """``breaking_changes`` reads request input and success responses only: a
    change to a typed details contract, or to the error variants, is not seen."""
    typed = Hinoki(include=[send_invoice]).openapi()
    plain_route = Hinoki(include=[send_untyped()]).openapi()
    reshaped = Hinoki(include=[reshaped_send()]).openapi()
    assert breaking_changes(typed, plain_route) == []
    assert breaking_changes(plain_route, typed) == []
    assert breaking_changes(typed, reshaped) == []


def reshaped_send() -> Any:
    @http.post("/invoices/{invoice_id}/send", errors=(errors.NotFound, Reshaped))
    async def send_invoice(invoice_id: UUID) -> dict[str, str]:
        return {}

    return send_invoice


def send_untyped() -> Any:
    @http.post("/invoices/{invoice_id}/send", errors=(errors.NotFound, errors.Conflict))
    async def send_invoice(invoice_id: UUID) -> dict[str, str]:
        return {}

    return send_invoice


class Reference(Schema):
    error_id: Annotated[str, Field(max_length=16)]
    where: list[dict[str, str]] | None = None


def test_a_contract_documents_typed_details_only_under_its_details_field() -> None:
    named = ErrorContract(body=Reference, code_field="error_id", details_field="where")
    app = Hinoki(include=[send_invoice], error_contract=named)
    schema = responses_of(app, "/invoices/{invoice_id}/send")["409"]["content"][
        "application/json"
    ]["schema"]
    assert schema["allOf"][1]["properties"] == {
        "error_id": {"enum": ["invoice_locked"]},
        "where": {"type": "array", "items": {"$ref": "#/components/schemas/LockInfo"}},
    }
    bare = ErrorContract(body=Reference, code_field="error_id")
    other = Hinoki(include=[send_invoice], error_contract=bare)
    again = responses_of(other, "/invoices/{invoice_id}/send")["409"]["content"][
        "application/json"
    ]["schema"]
    assert again["allOf"][1]["properties"] == {"error_id": {"enum": ["invoice_locked"]}}
    with pytest.raises(ValueError, match="details_field 'nope'"):
        ErrorContract(body=Reference, code_field="error_id", details_field="nope")


@http.post("/same-code", errors=(Busy,))
async def same_code() -> dict[str, str]:
    return {}


Elsewhere = errors.define("Elsewhere", code="busy", status=503, message="Busy.")
Reshaped = errors.define(
    "Reshaped", code="invoice_locked", status=409, message="m", details=OtherInfo
)


@http.post("/elsewhere", errors=(Elsewhere,))
async def elsewhere() -> dict[str, str]:
    return {}


@http.post("/reshaped", errors=(Reshaped,))
async def reshaped() -> dict[str, str]:
    return {}


def project(*items: object) -> Project:
    app = Hinoki()
    app.include(*items)  # type: ignore[arg-type]
    return Project(app)


def test_the_consistency_rule_names_both_classes_and_routes() -> None:
    rules = RuleSet(Actions.require_consistent_errors())
    found = rules.run(project(same_code, elsewhere, send_invoice, reshaped))
    assert [d.rule_id for d in found] == ["HNK-API-004", "HNK-API-004"]
    first, second = (d.message for d in found)
    assert "'busy'" in first
    assert "Busy" in first
    assert "Elsewhere" in first
    assert "POST /same-code" in first
    assert "POST /elsewhere" in first
    assert "'invoice_locked'" in second
    assert "LockInfo" in second
    assert "OtherInfo" in second


def test_the_consistency_rule_passes_for_equal_declarations() -> None:
    rules = RuleSet(Actions.require_consistent_errors())
    assert rules.run(project(same_code, send_invoice, mixed, plain)) == []
    again = errors.define(
        "BusyAgain", code="busy", status=409, message="Busy.", details=OtherInfo
    )

    @http.post("/again", errors=(again,))
    async def route() -> dict[str, str]:
        return {}

    assert rules.run(project(same_code, route)) == []


class Account(Schema):
    name: str


class Failure(Exception):
    pass


def formatter_app(seen: list[ErrorEvent]) -> Hinoki:
    def formatter(event: ErrorEvent) -> Response | None:
        seen.append(event)
        return None

    guarded = Access(auth=TokenAuth(), permissions=("posts:write",))

    @http.get("/raised")
    async def raised() -> dict[str, str]:
        raise InvoiceLocked(details=lock())

    @http.get("/translated")
    async def translated() -> dict[str, str]:
        raise Failure("original")

    @http.get("/missing-row")
    async def missing_row() -> dict[str, str]:
        raise errors.ObjectNotFound("row")

    @http.post("/validated")
    async def validated(body: Account) -> dict[str, str]:
        return {}

    @http.get("/boom")
    async def boom() -> dict[str, str]:
        raise RuntimeError("x")

    @http.get("/guarded", access=guarded)
    async def guard() -> dict[str, str]:
        return {}

    app = Hinoki(
        include=[raised, translated, missing_row, validated, boom, guard],
        error_formatter=formatter,
    )

    @app.error_handler(Failure)
    def translate(exc: Failure) -> errors.APIError:
        return Busy(details=OtherInfo(note="n"))

    return app


async def test_event_error_is_the_answered_apierror_and_none_for_framework_bodies() -> (
    None
):
    seen: list[ErrorEvent] = []
    async with ASGIClient(formatter_app(seen)) as client:
        await client.get("/raised")
        await client.get("/translated")
        await client.get("/missing-row")
        await client.get("/guarded")
        await client.get("/guarded", headers={"authorization": "Bearer reader-token"})
        await client.post("/validated", json={})
        await client.get("/nowhere")
        await client.delete("/raised")
        await client.get("/boom")
    by_code = {e.code: e for e in seen if e.path != "/nowhere"}
    raised = by_code["invoice_locked"]
    assert isinstance(raised.error, InvoiceLocked)
    assert raised.error is raised.exc
    assert raised.details == [{"invoice_id": str(INVOICE), "lockedBy": "billing-job"}]
    translated = by_code["busy"]
    assert isinstance(translated.error, Busy)
    assert isinstance(translated.exc, Failure)
    assert isinstance(by_code["not_found"].error, errors.NotFound)
    assert isinstance(by_code["unauthorized"].error, errors.Unauthorized)
    assert isinstance(by_code["forbidden"].error, errors.Forbidden)
    for code in ("validation_error", "internal_error"):
        assert by_code[code].error is None
    unmatched = [e for e in seen if e.path == "/nowhere" or e.status == 405]
    assert [e.status for e in unmatched] == [404, 405]
    assert [e.error for e in unmatched] == [None, None]


@asynccontextmanager
async def kiso_port(app: Hinoki) -> AsyncIterator[int]:
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        yield port
    finally:
        await worker.stop()


async def test_kiso_pre_rendered_401_and_403_carry_their_apierror() -> None:
    seen: list[ErrorEvent] = []
    app = formatter_app(seen)
    async with kiso_port(app) as port:
        startup = {e.code: e for e in seen if e.method == ""}
        reply = await fetch(port, "GET", "/guarded", host="localhost")
        forbidden = await fetch(
            port,
            "GET",
            "/guarded",
            extra="authorization: Bearer reader-token\r\n",
            host="localhost",
        )
    assert (reply.status, forbidden.status) == (401, 403)
    assert json.loads(reply.body)["error"] == "unauthorized"
    assert isinstance(startup["unauthorized"].error, errors.Unauthorized)
    assert isinstance(startup["forbidden"].error, errors.Forbidden)
    framework = [startup[code] for code in ("invalid_query", "not_acceptable")]
    assert [e.error for e in framework] == [None, None]


def test_a_details_field_must_be_a_list_or_untyped() -> None:
    class Wire(Schema):
        error_id: str
        detail: str
        where: list[dict[str, str]] | None = None
        free: Any = None
        mapping: dict[str, str] | None = None

    for field_name in ("where", "free"):
        ErrorContract(body=Wire, code_field="error_id", details_field=field_name)
    for field_name in ("detail", "mapping"):
        with pytest.raises(ValueError, match="must be a list field"):
            ErrorContract(body=Wire, code_field="error_id", details_field=field_name)


def test_details_are_typed_for_mypy_and_a_schema_needs_a_details_schema() -> None:
    with pytest.raises(TypeError, match="no details_schema"):
        errors.Conflict(details=lock())
    assert errors.Conflict(details=[{"a": 1}]).details == [{"a": 1}]
    errors.Conflict(details="text")  # type: ignore[arg-type]  # the static guard


class Loose(Schema):
    data: dict[str, Any]


class LooseError(errors.Conflict):
    code = "loose"
    details_schema = Loose


class Short(Schema):
    who: Annotated[str, Field(max_length=4)]


class ShortError(errors.Conflict):
    code = "short"
    details_schema = Short


def test_a_details_item_that_cannot_be_written_is_a_type_error() -> None:
    with pytest.raises(TypeError, match="cannot be written as JSON") as info:
        LooseError(details=Loose(data={"x": object()}))
    assert isinstance(info.value.__cause__, TypeError)
    assert LooseError(details=Loose(data={"x": 1})).details == [{"data": {"x": 1}}]


@http.get("/loose", errors=(LooseError,))
async def loose_route() -> dict[str, str]:
    raise LooseError(details=Loose(data={"x": object()}))


@http.get("/short", errors=(ShortError,))
async def short_route(who: Annotated[str, Field(max_length=100)]) -> dict[str, str]:
    raise ShortError(details=Short(who=who))


async def test_details_that_fail_to_build_or_write_answer_a_clean_500() -> None:
    app = Hinoki(include=[loose_route, short_route])
    async with ASGIClient(app) as client:
        loose = await client.get("/loose")
        short = await client.get("/short", query="who=abcdefgh")
    assert (loose.status, loose.body["error"]) == (500, "internal_error")
    assert "object" not in json.dumps(loose.body)
    # building the item from input is the handler's own call: its ValidationError
    # is answered as any other validation failure (documented), not as an APIError
    assert short.status == 422
    async with kiso_port(Hinoki(include=[loose_route])) as port:
        reply = await fetch(port, "GET", "/loose", host="localhost")
    assert reply.status == 500
    assert json.loads(reply.body)["error"] == "internal_error"


def test_typed_bodies_match_their_generated_schema() -> None:
    app = Hinoki(include=[send_invoice, mixed])
    document = app.openapi()
    send = responses_of(app, "/invoices/{invoice_id}/send")["409"]["content"][
        "application/json"
    ]["schema"]
    body = {
        "error": "invoice_locked",
        "message": "m",
        "request_id": "r",
        "details": [{"invoice_id": str(INVOICE), "lockedBy": "billing-job"}],
    }
    assert violations(document, send, body) == []
    assert violations(document, send, {**body, "details": [{"path": "x"}]}) != []


@http.post("/mixed-shared", errors=(InvoiceLocked, errors.Conflict))
async def mixed_shared() -> dict[str, str]:
    return {}


def test_a_body_without_details_may_match_several_variants() -> None:
    app = Hinoki(include=[mixed_shared])
    document = app.openapi()
    schema = responses_of(app, "/mixed-shared")["409"]["content"]["application/json"][
        "schema"
    ]
    assert "anyOf" in schema
    plain_body = {"error": "conflict", "message": "m", "request_id": "r"}
    assert violations(document, schema, plain_body) == []


def answered(event: ErrorEvent) -> tuple[Any, ...]:
    return (
        event.status,
        event.code,
        event.details,
        type(event.error),
        type(event.exc),
        event.problems,
    )


def without_request_id(body: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in body.items() if key != "request_id"}


def wsgi_get(app: Hinoki, path: str) -> tuple[int, dict[str, Any]]:
    adapter = WSGIAdapter(app)
    sent: dict[str, Any] = {}

    def start_response(status: str, headers: list[tuple[str, str]]) -> None:
        sent["status"] = int(status.split(maxsplit=1)[0])

    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "SERVER_PROTOCOL": "HTTP/1.1",
        "SERVER_NAME": "example.test",
        "SERVER_PORT": "80",
        "REMOTE_ADDR": "127.0.0.1",
        "wsgi.url_scheme": "http",
        "wsgi.input": io.BytesIO(),
        "CONTENT_LENGTH": "0",
    }
    try:
        body = b"".join(adapter(environ, start_response))
    finally:
        adapter.close()
    return sent["status"], json.loads(body)


async def test_a_typed_error_answers_alike_on_asgi_wsgi_and_kiso() -> None:
    seen_asgi: list[ErrorEvent] = []
    async with ASGIClient(formatter_app(seen_asgi)) as client:
        asgi = await client.get("/raised")
    seen_wsgi: list[ErrorEvent] = []
    wsgi_status, wsgi_body = wsgi_get(formatter_app(seen_wsgi), "/raised")
    seen_kiso: list[ErrorEvent] = []
    async with kiso_port(formatter_app(seen_kiso)) as port:
        kiso = await fetch(port, "GET", "/raised", host="localhost")
    expected = without_request_id(asgi.body)
    assert expected["details"] == [
        {"invoice_id": str(INVOICE), "lockedBy": "billing-job"}
    ]
    assert (asgi.status, wsgi_status, kiso.status) == (409, 409, 409)
    assert without_request_id(wsgi_body) == expected
    assert without_request_id(json.loads(kiso.body)) == expected
    last = {
        lane: [e for e in seen if e.path == "/raised"][-1]
        for lane, seen in (
            ("asgi", seen_asgi),
            ("wsgi", seen_wsgi),
            ("kiso", seen_kiso),
        )
    }
    assert isinstance(last["asgi"].error, InvoiceLocked)
    assert answered(last["wsgi"]) == answered(last["asgi"])
    assert answered(last["kiso"]) == answered(last["asgi"])
