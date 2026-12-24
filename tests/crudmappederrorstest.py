"""``crud(errors=CrudErrors(...))``: a resource chooses its own answers to
duplicate, validation, not-found and foreign-key failures."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from hinoki import (
    API,
    Access,
    Caller,
    Field,
    Hinoki,
    Schema,
    Unset,
    core,
    crud,
    errors,
    http,
)
from hinoki.auth import BearerAuth
from hinoki.cli.routes import lanes_of
from hinoki.db import Database, DatabaseModule
from hinoki.errors import (
    APIError,
    ErrorContract,
    ErrorDetail,
    ErrorEvent,
    RegistrationError,
    TooManyRequests,
    ValidationError,
)
from hinoki.fields import UNSET
from hinoki.http import Response
from hinoki.orm import Model, OnDelete, QuerySet, field, foreign_key
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.resources import CrudErrors, CrudFailure
from hinoki.runtime.crudfailures import crud_error_plan
from hinoki.runtime.kiso import KisoWorker
from hinoki.runtime.pipeline import Pipeline
from hinoki.testing import ASGIClient
from tests.errorcataloguetest import INVOICE, responses_of, send_invoice, violations
from tests.kisoservertest import fetch

ReferenceTaken = errors.define(
    "ReferenceTaken",
    code="invoice_reference_taken",
    status=409,
    message="This invoice reference is already in use.",
)
InvalidInvoice = errors.define(
    "InvalidInvoice",
    code="invalid_invoice",
    status=400,
    message="The invoice is invalid.",
)
UnknownInvoice = errors.define(
    "UnknownInvoice", code="invoice_not_found", status=404, message="No such invoice."
)
UnknownCustomer = errors.define(
    "UnknownCustomer",
    code="unknown_customer",
    status=400,
    message="The customer does not exist.",
)
CustomerInUse = errors.define(
    "CustomerInUse",
    code="customer_in_use",
    status=409,
    message="The customer still has invoices.",
)


class Customer(Model, table="mapped_customers"):
    id: int = field(primary_key=True)
    name: str


class Invoice(Model, table="mapped_invoices"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    reference: str = field(unique=True)
    customer_id: int = foreign_key(
        Customer, on_delete=OnDelete.RESTRICT, enforce="python"
    )
    total: int = 0


class CustomerOut(Schema):
    id: int
    name: str


class CustomerIn(Schema):
    id: int
    name: str


class InvoiceOut(Schema):
    id: UUID
    reference: str
    customer_id: int
    total: int


class InvoiceIn(Schema):
    reference: str
    customer_id: int
    total: int = 0


class InvoicePatch(Schema):
    reference: str | Unset = UNSET
    total: int | Unset = UNSET


ALL_MAPPED = CrudErrors(
    duplicate=ReferenceTaken,
    validation=InvalidInvoice,
    not_found=UnknownInvoice,
    reference=UnknownCustomer,
)


def invoices(path: str, name: str, **options: Any) -> Any:
    return crud(
        Invoice,
        path=path,
        name=name,
        read=InvoiceOut,
        create=InvoiceIn,
        update=InvoicePatch,
        delete=True,
        public_writes=True,
        **options,
    )


Mapped = invoices("/invoices", "MappedInvoices", errors=ALL_MAPPED).api()
Plain = invoices("/plain-invoices", "PlainInvoices").api()
Customers = crud(
    Customer,
    path="/customers",
    name="MappedCustomers",
    read=CustomerOut,
    create=CustomerIn,
    delete=True,
    public_writes=True,
    errors=CrudErrors(reference=CustomerInUse),
).api()
# Only the kinds the native lane keeps: duplicate, not-found and reference.
NativeKinds = invoices(
    "/native-invoices",
    "NativeInvoices",
    errors=CrudErrors(
        duplicate=ReferenceTaken, not_found=UnknownInvoice, reference=UnknownCustomer
    ),
).api()
ValidationOnly = invoices(
    "/validated-invoices",
    "ValidatedInvoices",
    errors=CrudErrors(validation=InvalidInvoice),
).api()


class Note(Model, table="mapped_notes"):
    id: int = field(primary_key=True)
    title: str = field(constraints=Field(min_length=3))


class NoteOut(Schema):
    id: int
    title: str


class NoteIn(Schema):
    id: int
    title: str


Notes = crud(
    Note,
    path="/notes",
    read=NoteOut,
    create=NoteIn,
    public_writes=True,
    errors=CrudErrors(validation=InvalidInvoice),
).api()
PlainNotes = crud(
    Note,
    path="/plain-notes",
    name="PlainNotes",
    read=NoteOut,
    create=NoteIn,
    public_writes=True,
).api()

MODELS = (Customer, Invoice, Note)
ROUTES = [Mapped, Plain, Customers, NativeKinds, ValidationOnly, Notes, PlainNotes]


@pytest.fixture
async def url(tmp_path: Path) -> str:
    url = f"sqlite:///{tmp_path / 'mapped.db'}"
    database = await Database.connect(url, max_size=1, wait=1)
    for model in MODELS:
        await database.aexecute(
            create_table_sql(model.__table__, table_state(model), "sqlite")
        )
    await database.aexecute(
        "INSERT INTO mapped_customers (id, name) VALUES ($1, $2)", 1, "Acme"
    )
    database.close()
    return url


def make_app(url: str, *routes: Any, **options: Any) -> Hinoki:
    return Hinoki(
        modules=[DatabaseModule(url)], include=list(routes or ROUTES), **options
    )


def body_of(reply: Any) -> dict[str, Any]:
    body: dict[str, Any] = dict(reply.body)
    body.pop("request_id", None)
    return body


async def make_invoice(client: ASGIClient, path: str, reference: str = "A-1") -> str:
    reply = await client.post(path, json={"reference": reference, "customer_id": 1})
    assert reply.status == 201, reply.body
    return str(reply.body["id"])


async def test_framework_codes_cover_the_generated_crud_answers(url: str) -> None:
    """strict_errors accepts the default 409 and 404 of an unmapped resource."""
    async with ASGIClient(make_app(url), strict_errors=True) as client:
        first = await make_invoice(client, "/plain-invoices")
        duplicate = await client.post(
            "/plain-invoices", json={"reference": "A-1", "customer_id": 1}
        )
        missing = await client.get(f"/plain-invoices/{uuid4()}")
        assert first
    assert (duplicate.status, duplicate.body["error"]) == (409, "unique_conflict")
    assert (missing.status, missing.body["error"]) == (404, "not_found")


async def test_each_kind_is_mapped_by_class(url: str) -> None:
    async with ASGIClient(make_app(url), strict_errors=True) as client:
        row = await make_invoice(client, "/invoices")
        other = await make_invoice(client, "/invoices", "B-2")
        created = await client.post(
            "/invoices", json={"reference": "A-1", "customer_id": 1}
        )
        updated = await client.patch(f"/invoices/{other}", json={"reference": "A-1"})
        bad_body = await client.post("/invoices", json={"reference": 5})
        bad_path = await client.patch("/invoices/not-a-uuid", json={"total": 1})
        retrieve = await client.get(f"/invoices/{uuid4()}")
        patch = await client.patch(f"/invoices/{uuid4()}", json={"total": 1})
        delete = await client.delete(f"/invoices/{uuid4()}")
        foreign = await client.post(
            "/invoices", json={"reference": "C-3", "customer_id": 99}
        )
        in_use = await client.delete("/customers/1")
        bad_retrieve = await client.get("/invoices/not-a-uuid")
        assert row
    for reply, status, code in (
        (created, 409, "invoice_reference_taken"),
        (updated, 409, "invoice_reference_taken"),
        (bad_body, 400, "invalid_invoice"),
        (bad_path, 400, "invalid_invoice"),
        (retrieve, 404, "invoice_not_found"),
        (patch, 404, "invoice_not_found"),
        (delete, 404, "invoice_not_found"),
        (foreign, 400, "unknown_customer"),
        (in_use, 409, "customer_in_use"),
        # a path id that is not an id is binding on retrieve, which is not mapped
        (bad_retrieve, 422, "validation_error"),
    ):
        assert (reply.status, reply.body["error"]) == (status, code), reply.body
    assert created.body["message"] == "This invoice reference is already in use."
    paths = {d["path"] for d in bad_body.body["details"]}
    assert "data.reference" in paths
    assert set(bad_body.body["details"][0]) == {"path", "code", "message"}
    assert "5" not in str(bad_body.body["details"])


async def test_a_resource_without_errors_keeps_the_default_answers(url: str) -> None:
    async with ASGIClient(make_app(url)) as client:
        await make_invoice(client, "/plain-invoices")
        duplicate = await client.post(
            "/plain-invoices", json={"reference": "A-1", "customer_id": 1}
        )
        invalid = await client.post("/plain-invoices", json={"reference": 5})
        missing = await client.get(f"/plain-invoices/{uuid4()}")
        foreign = await client.post(
            "/plain-invoices", json={"reference": "Z", "customer_id": 99}
        )
    assert duplicate.status == 409
    assert body_of(duplicate)["error"] == "unique_conflict"
    assert invalid.status == 422
    assert body_of(invalid)["error"] == "validation_error"
    assert "message" not in invalid.body
    assert missing.status == 404
    assert body_of(missing)["error"] == "not_found"
    assert foreign.status == 500


async def test_a_function_chooses_per_failure_and_none_keeps_the_default(
    url: str,
) -> None:
    seen: list[CrudFailure] = []

    def duplicate(failure: CrudFailure) -> APIError | None:
        seen.append(failure)
        return ReferenceTaken() if failure.action == "update" else None

    routes = invoices(
        "/fn-invoices",
        "FunctionInvoices",
        errors=CrudErrors(duplicate=duplicate, declares=(ReferenceTaken,)),
    ).api()
    async with ASGIClient(make_app(url, routes), strict_errors=True) as client:
        await make_invoice(client, "/fn-invoices")
        other = await make_invoice(client, "/fn-invoices", "B-2")
        created = await client.post(
            "/fn-invoices", json={"reference": "A-1", "customer_id": 1}
        )
        updated = await client.patch(f"/fn-invoices/{other}", json={"reference": "A-1"})
    assert (created.status, created.body["error"]) == (409, "unique_conflict")
    assert (updated.status, updated.body["error"]) == (409, "invoice_reference_taken")
    assert [(f.kind, f.action, f.model) for f in seen] == [
        ("duplicate", "create", Invoice),
        ("duplicate", "update", Invoice),
    ]
    assert all(isinstance(f.error, core.UniqueViolation) for f in seen)
    assert all(f.constraint is None for f in seen)  # SQLite names no constraint


class NotClient(APIError):
    status = 200
    code = "ok_error"


class Committing(APIError):
    status = 409
    code = "committing"


def raising(_failure: CrudFailure) -> APIError:
    raise RuntimeError("the secret text of the failure")


def leaving(_failure: CrudFailure) -> APIError:
    raise SystemExit("the secret text of the failure")


def cancelling(_failure: CrudFailure) -> APIError:
    raise asyncio.CancelledError("the secret text of the failure")


@pytest.mark.parametrize(
    "mapping",
    [
        raising,
        leaving,
        cancelling,
        lambda _failure: "not an error",
        lambda _failure: NotClient(),
        lambda _failure: APIError("boom", status=500, code="server"),
        lambda _failure: APIError("kept", status=409, code="kept", commit=True),
    ],
    ids=["raises", "exits", "cancels", "junk", "status-200", "status-500", "commit"],
)
async def test_a_failing_mapping_falls_back_with_one_warning(
    url: str, mapping: Callable[[CrudFailure], Any], caplog: pytest.LogCaptureFixture
) -> None:
    routes = invoices(
        "/bad-invoices", "BadInvoices", errors=CrudErrors(duplicate=mapping)
    ).api()
    async with ASGIClient(make_app(url, routes)) as client:
        await make_invoice(client, "/bad-invoices")
        with caplog.at_level(logging.WARNING, logger="hinoki.runtime"):
            reply = await client.post(
                "/bad-invoices", json={"reference": "A-1", "customer_id": 1}
            )
    assert (reply.status, reply.body["error"]) == (409, "unique_conflict")
    records = [r for r in caplog.records if "crud errors" in r.getMessage()]
    assert len(records) == 1
    assert "secret text" not in caplog.text
    assert "secret text" not in reply.raw.decode()


async def test_the_resource_wins_over_an_app_handler_on_its_own_routes(
    url: str,
) -> None:
    app = make_app(url)

    @app.error_handler(core.UniqueViolation)
    def taken(_error: core.UniqueViolation) -> APIError:
        return APIError("app wide", status=409, code="app_taken")

    async with ASGIClient(app) as client:
        await make_invoice(client, "/invoices")
        await make_invoice(client, "/plain-invoices", "P-1")
        mapped = await client.post(
            "/invoices", json={"reference": "A-1", "customer_id": 1}
        )
        plain = await client.post(
            "/plain-invoices", json={"reference": "P-1", "customer_id": 1}
        )
    assert mapped.body["error"] == "invoice_reference_taken"
    assert plain.body["error"] == "app_taken"


async def test_a_handwritten_action_and_another_model_are_not_mapped(
    url: str,
) -> None:
    @crud(
        Invoice,
        path="/hooked",
        read=InvoiceOut,
        create=InvoiceIn,
        public_writes=True,
        errors=ALL_MAPPED,
    )
    class Hooked(API):
        async def store(self, values: dict[str, Any], principal: Any) -> Any:
            if values["reference"] == "other-model":
                raise Customer.NotFound("another model's row")
            return await Invoice.acreate(**values)

        @http.post("/duplicate")
        async def duplicate(self) -> None:
            raise core.UniqueViolation("handwritten")

        @http.get("/missing")
        async def missing(self) -> None:
            raise Invoice.NotFound("handwritten")

    async with ASGIClient(make_app(url, Hooked)) as client:
        other = await client.post(
            "/hooked", json={"reference": "other-model", "customer_id": 1}
        )
        duplicate = await client.post("/hooked/duplicate")
        missing = await client.get("/hooked/missing")
    assert (other.status, other.body["error"]) == (404, "not_found")
    assert (duplicate.status, duplicate.body["error"]) == (409, "unique_conflict")
    assert (missing.status, missing.body["error"]) == (404, "not_found")


async def test_a_mapped_failure_leaves_no_write_behind(url: str) -> None:
    @crud(
        Invoice,
        path="/rolled",
        read=InvoiceOut,
        create=InvoiceIn,
        public_writes=True,
        errors=ALL_MAPPED,
    )
    class Rolled(API):
        async def store(self, values: dict[str, Any], principal: Any) -> Any:
            await Customer.acreate(id=7, name="written first")
            return await Invoice.acreate(**values)

    async with ASGIClient(make_app(url, Rolled, Mapped)) as client:
        await make_invoice(client, "/invoices")
        reply = await client.post(
            "/rolled", json={"reference": "A-1", "customer_id": 1}
        )
        assert reply.body["error"] == "invoice_reference_taken"
        gone = await client.delete("/customers/7")
    assert gone.body["error"] == "not_found"


async def test_not_found_is_identical_for_a_missing_and_a_hidden_row(
    url: str,
) -> None:
    @crud(
        Invoice,
        path="/scoped",
        read=InvoiceOut,
        update=InvoicePatch,
        public_writes=True,
        errors=CrudErrors(not_found=UnknownInvoice),
    )
    class Scoped(API):
        def get_queryset(self, principal: Any) -> QuerySet[Invoice]:
            return Invoice.filter(total__lt=1000)

    plain = invoices("/hidden", "HiddenInvoices").api()
    async with ASGIClient(make_app(url, Scoped, Mapped, plain)) as client:
        reply = await client.post(
            "/invoices", json={"reference": "big", "customer_id": 1, "total": 5000}
        )
        hidden_id = reply.body["id"]
        answers = [
            await client.get(f"/scoped/{hidden_id}"),
            await client.get(f"/scoped/{uuid4()}"),
            await client.patch(f"/scoped/{hidden_id}", json={"total": 1}),
            await client.patch(f"/scoped/{uuid4()}", json={"total": 1}),
        ]
    assert {r.status for r in answers} == {404}
    assert len({str(body_of(r)) for r in answers}) == 1
    assert body_of(answers[0]) == {
        "error": "invoice_not_found",
        "message": "No such invoice.",
    }


class ValidatingAuth(BearerAuth[str]):
    async def resolve_token(self, token: str) -> Caller[str] | None:
        raise ValidationError([ErrorDetail("token", "bad", "provider says no")])


async def test_a_validation_error_in_an_access_provider_is_not_remapped(
    url: str,
) -> None:
    guarded = crud(
        Invoice,
        path="/guarded",
        name="GuardedInvoices",
        read=InvoiceOut,
        create=InvoiceIn,
        access=Access(auth=ValidatingAuth()),
        errors=CrudErrors(validation=InvalidInvoice),
    ).api()
    async with ASGIClient(make_app(url, guarded)) as client:
        reply = await client.post(
            "/guarded",
            json={"reference": "A", "customer_id": 1},
            headers={"authorization": "Bearer x"},
        )
    assert (reply.status, reply.body["error"]) == (422, "validation_error")


async def test_a_formatter_sees_the_mapped_answer_problems_and_cause(
    url: str,
) -> None:
    events: list[ErrorEvent] = []

    def format_error(event: ErrorEvent) -> Response | None:
        events.append(event)
        if not event.problems:
            return None
        body = {"problems": errors.pydantic_entries(event.problems)}
        return Response(event.status, json.dumps(body), content_type="application/json")

    async with ASGIClient(make_app(url, error_formatter=format_error)) as client:
        mapped = await client.post("/invoices", json={"reference": 5})
        plain = await client.post("/plain-invoices", json={"reference": 5})
        duplicate = await make_invoice(client, "/invoices")
        taken = await client.post(
            "/invoices", json={"reference": "A-1", "customer_id": 1}
        )
        assert duplicate
    assert mapped.status == 400
    assert plain.status == 422
    assert mapped.body["problems"] == plain.body["problems"]
    first = events[0]
    assert (first.status, first.code) == (400, "invalid_invoice")
    assert first.problems
    assert isinstance(first.error, InvalidInvoice)
    assert isinstance(first.exc, ValidationError)
    assert (events[-1].status, events[-1].code) == (409, "invoice_reference_taken")
    assert isinstance(events[-1].error, ReferenceTaken)
    assert isinstance(events[-1].exc, core.UniqueViolation)
    assert taken.status == 409


async def test_a_raised_from_chain_does_not_change_the_event_cause(
    url: str,
) -> None:
    """Only the mapping's own marker reports the original exception."""
    events: list[ErrorEvent] = []

    def format_error(event: ErrorEvent) -> Response | None:
        events.append(event)
        return None

    @http.get("/chained")
    async def chained() -> None:
        try:
            raise ValidationError([ErrorDetail("x", "bad", "bad")])
        except ValidationError as exc:
            raise UnknownInvoice() from exc

    async with ASGIClient(
        make_app(url, chained, error_formatter=format_error)
    ) as client:
        reply = await client.get("/chained")
    assert reply.status == 404
    assert isinstance(events[0].exc, UnknownInvoice)
    assert events[0].problems == ()


class InvalidInfo(Schema):
    field: str


TypedInvalid = errors.define(
    "TypedInvalid", code="typed_invalid", status=400, message="x", details=InvalidInfo
)


async def test_declaration_negatives() -> None:
    def refused(match: str, **kwargs: Any) -> None:
        with pytest.raises(RegistrationError, match=match):
            invoices("/x", "X", **kwargs)

    async def coroutine(_failure: CrudFailure) -> None:
        return None

    class NeedsArgument(APIError):
        status = 400
        code = "needs"

        def __init__(self, required: str) -> None:
            super().__init__(required)

    ServerSide = errors.define("ServerSide", code="server", status=500, message="x")
    Committed = errors.define(
        "Committed", code="committed", status=409, message="x", commit=True
    )
    Unprocessable = errors.define("Unprocessable", code="u", status=422, message="x")
    refused("takes CrudErrors", errors=(ReferenceTaken,))
    refused("takes CrudErrors", errors=ReferenceTaken)
    refused("APIError subclass or a function", errors=CrudErrors(duplicate="no"))  # type: ignore[arg-type]
    refused("APIError subclass or a function", errors=CrudErrors(duplicate=ValueError))  # type: ignore[arg-type]
    refused("synchronous", errors=CrudErrors(duplicate=coroutine))  # type: ignore[arg-type]
    refused("4xx", errors=CrudErrors(duplicate=ServerSide))
    refused("commit", errors=CrudErrors(duplicate=Committed))
    refused("without arguments", errors=CrudErrors(duplicate=NeedsArgument))
    refused("422", errors=CrudErrors(duplicate=Unprocessable))
    refused("details_schema", errors=CrudErrors(validation=TypedInvalid))
    refused("takes a tuple", errors=CrudErrors(declares=[ReferenceTaken]))  # type: ignore[arg-type]
    refused("takes a tuple", errors=CrudErrors(declares=(ValueError,)))  # type: ignore[arg-type]
    refused("422 class", errors=CrudErrors(declares=(Unprocessable,)))
    refused(
        "422 class",
        errors=CrudErrors(validation=lambda _f: None, declares=(Unprocessable,)),
    )
    refused(
        "needs a generated create or update",
        omit=["create", "update"],
        errors=CrudErrors(validation=InvalidInvoice),
    )
    refused(
        "needs a generated retrieve or update or delete",
        omit=["retrieve", "update", "delete"],
        errors=CrudErrors(not_found=UnknownInvoice),
    )
    invoices("/ok", "Ok", errors=CrudErrors(validation=Unprocessable))
    invoices(
        "/ok2",
        "Ok2",
        errors=CrudErrors(declares=(Unprocessable,), validation=InvalidInvoice),
    )


def test_a_kind_needs_a_really_generated_action_in_the_class_form() -> None:
    with pytest.raises(RegistrationError, match="needs a generated create or update"):

        @crud(
            Invoice,
            path="/by-hand",
            omit=["create", "update"],
            read=InvoiceOut,
            create=InvoiceIn,
            update=InvoicePatch,
            public_writes=True,
            errors=CrudErrors(validation=InvalidInvoice),
        )
        class ByHand(API):
            @http.post("/", access=None)
            async def create(self, body: InvoiceIn) -> InvoiceOut:
                raise NotImplementedError

            @http.patch("/{item_id}", access=None)
            async def update(self, item_id: UUID, body: InvoicePatch) -> InvoiceOut:
                raise NotImplementedError


async def test_openapi_documents_the_mapped_classes(url: str) -> None:
    paths = make_app(url).openapi()["paths"]

    def responses(path: str, method: str) -> dict[str, Any]:
        found: dict[str, Any] = paths[path][method]["responses"]
        return found

    def codes(path: str, method: str, status: str) -> list[str]:
        schema = responses(path, method)[status]["content"]["application/json"]
        return list(schema["schema"]["allOf"][1]["properties"]["error"]["enum"])

    create = responses("/invoices", "post")
    assert codes("/invoices", "post", "409") == ["invoice_reference_taken"]
    assert codes("/invoices", "post", "400") == ["invalid_invoice", "unknown_customer"]
    assert "422" not in create
    assert "422" not in responses("/invoices/{item_id}", "patch")
    assert codes("/invoices/{item_id}", "get", "404") == ["invoice_not_found"]
    assert "422" in responses("/invoices/{item_id}", "get")  # path id, unmapped
    assert "404" in responses("/invoices/{item_id}", "delete")
    assert "409" not in responses("/invoices", "get")
    plain_create = responses("/plain-invoices", "post")
    assert set(plain_create) == {"201", "422"}
    assert set(responses("/plain-invoices/{item_id}", "get")) == {"200", "422"}
    # a class for another kind leaves the validation answer documented
    assert "422" in responses("/native-invoices", "post")
    assert "422" not in responses("/validated-invoices", "post")


class WireError(Schema):
    error: str


async def test_a_mapped_class_never_replaces_the_validation_response(url: str) -> None:
    """With a contract that answers invalid input 400, a mapped 400 class of
    another kind shares that status: both bodies are documented."""
    contract = ErrorContract(body=WireError, validation_status=400)
    app = make_app(url, NativeKinds, error_contract=contract)
    schema = app.openapi()["paths"]["/native-invoices"]["post"]["responses"]["400"][
        "content"
    ]["application/json"]["schema"]
    assert schema["oneOf"][0] == {"$ref": "#/components/schemas/ValidationError"}
    codes = schema["oneOf"][1]["allOf"][1]["properties"]["error"]["enum"]
    assert codes == ["unknown_customer"]


async def test_a_mapped_validation_documents_its_details_not_the_error_component(
    url: str,
) -> None:
    """The problems are the ``details`` of the mapped route's own answer: the
    shared ``Error`` component never carries them, so a typed error elsewhere in
    the document keeps a body that matches its schema."""
    app = make_app(url, ValidationOnly, NativeKinds)
    document = app.openapi()
    assert "details" not in document["components"]["schemas"]["Error"]["properties"]
    post = document["paths"]["/validated-invoices"]["post"]["responses"]
    schema = post["400"]["content"]["application/json"]["schema"]
    assert schema["allOf"][1]["properties"]["details"]["type"] == "array"
    other = document["paths"]["/native-invoices"]["post"]["responses"]["400"]
    other_schema = other["content"]["application/json"]["schema"]
    assert "details" not in other_schema["allOf"][1]["properties"]
    async with ASGIClient(app) as client:
        reply = await client.post("/validated-invoices", json={"reference": 5})
    assert reply.status == 400
    assert violations(document, schema, reply.body) == []


def test_a_typed_error_stays_valid_beside_a_mapped_validation_elsewhere() -> None:
    app = Hinoki(include=[send_invoice, ValidationOnly])
    document = app.openapi()
    assert "details" not in document["components"]["schemas"]["Error"]["properties"]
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


def test_the_plan_is_built_only_for_generated_actions_of_a_mapping_resource() -> None:
    app = Hinoki(include=[Mapped, Plain])
    plans = {
        (b.route.path.startswith("/plain"), b.route.handler.__name__): crud_error_plan(
            b.route
        )
        for b in app.bindings
    }
    assert all(plan is None for (plain, _), plan in plans.items() if plain)
    assert {a for (plain, a), plan in plans.items() if plan is not None} == {
        "list",
        "retrieve",
        "create",
        "update",
        "delete",
    }


# Lane parity -------------------------------------------------------------------


async def raw(port: int, method: str, target: str, body: bytes = b"") -> Any:
    reply = await fetch(
        port,
        method,
        target,
        "content-type: application/json\r\n"
        f"content-length: {len(body)}\r\n"
        "x-request-id: 00000000000000000000000000000001\r\n",
        body=body,
    )
    return reply.status, core.decode_json(reply.body) if reply.body else None


@pytest.fixture
async def worker(url: str) -> AsyncIterator[KisoWorker]:
    started = KisoWorker(make_app(url), "127.0.0.1", 0)
    await started.start()
    try:
        yield started
    finally:
        await started.stop()


def reasons(worker: KisoWorker, prefix: str) -> dict[str, str]:
    found = {}
    for binding, reason in zip(
        worker.pipeline.bindings, worker.pipeline.crud_plan_reasons, strict=True
    ):
        path = binding.route.path
        if path.startswith(prefix) and reason != "not_generated_crud_action":
            found[binding.route.handler.__name__] = reason
    return found


async def test_lane_reasons_follow_the_mapped_kinds(worker: KisoWorker) -> None:
    assert set(reasons(worker, "/plain-invoices").values()) == {"eligible"}
    assert set(reasons(worker, "/native-invoices").values()) == {"eligible"}
    validated = reasons(worker, "/validated-invoices")
    assert validated["create"] == "crud_validation_errors"
    assert validated["update"] == "crud_validation_errors"
    assert {validated[a] for a in ("list", "retrieve", "delete")} == {"eligible"}
    assert reasons(worker, "/invoices")["create"] == "crud_validation_errors"


async def test_native_and_python_lanes_answer_the_same(
    worker: KisoWorker, url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first run is native (no Python hook runs), the second is forced to
    Python; the customer delete is Python on both (``python_on_delete``)."""
    monkeypatch.setattr(worker, "_check_crud_snapshots", lambda: None)
    port = worker.address[1]
    missing = uuid4()
    sequence = [
        ("POST", "/native-invoices", b'{"reference":"A-1","customer_id":1}'),
        ("POST", "/native-invoices", b'{"reference":"A-1","customer_id":1}'),
        ("POST", "/native-invoices", b'{"reference":"B","customer_id":99}'),
        ("GET", f"/native-invoices/{missing}", b""),
        ("PATCH", f"/native-invoices/{missing}", b'{"total":1}'),
        ("DELETE", f"/native-invoices/{missing}", b""),
        ("DELETE", "/customers/1", b""),
    ]

    async def run() -> list[Any]:
        return [await raw(port, *step) for step in sequence]

    selected = {
        s.action
        for s in worker.pipeline.crud_plan_selections
        if s is not None and s.binding.route.path.startswith("/native-invoices")
    }
    assert {"create", "update", "delete", "retrieve"} <= selected
    originals = {
        name: getattr(NativeKinds, name) for name in ("store", "change", "remove")
    }
    for name in originals:
        monkeypatch.setattr(
            NativeKinds,
            name,
            lambda *_a, **_k: (_ for _ in ()).throw(
                AssertionError("the native lane called a Python hook")
            ),
        )
    native = await run()
    for name, value in originals.items():
        monkeypatch.setattr(NativeKinds, name, value)
    database = await Database.connect(url, max_size=1, wait=1)
    await database.aexecute("DELETE FROM mapped_invoices")
    database.close()
    worker.core._disarm_crud_plans()
    python = await run()

    def masked(answers: list[Any]) -> list[Any]:
        return [
            (
                status,
                None
                if body is None
                else {k: v for k, v in body.items() if k not in {"request_id", "id"}},
            )
            for status, body in answers
        ]

    assert masked(native) == masked(python)
    assert [status for status, _ in native] == [201, 409, 400, 404, 404, 404, 409]
    assert [body["error"] for _, body in native[1:]] == [
        "invoice_reference_taken",
        "unknown_customer",
        "invoice_not_found",
        "invoice_not_found",
        "invoice_not_found",
        "customer_in_use",
    ]


async def test_a_mapped_validation_answers_on_the_python_lane(
    worker: KisoWorker,
) -> None:
    port = worker.address[1]
    status, body = await raw(port, "POST", "/validated-invoices", b'{"reference":5}')
    assert (status, body["error"]) == (400, "invalid_invoice")
    assert body["details"]
    status, body = await raw(port, "POST", "/plain-invoices", b'{"reference":5}')
    assert (status, body["error"]) == (422, "validation_error")


async def test_a_class_mapping_answers_a_native_failure_without_a_coroutine(
    worker: KisoWorker,
) -> None:
    action = next(
        index
        for index, binding in enumerate(worker.pipeline.bindings)
        if binding.route.path == "/native-invoices"
        and binding.route.handler.__name__ == "create"
    )
    failure = ("unique", "duplicate key", "mapped_invoices_reference_key", None, None)
    reply = worker.pipeline.crud_failure_now(
        action, "00000000000000000000000000000001", failure
    )
    assert reply is not None
    assert reply.status == 409
    assert b"invoice_reference_taken" in reply.body
    assert asyncio.get_running_loop()


async def test_a_model_validation_error_follows_validation(url: str) -> None:
    """The schema accepts the title; the model's own constraint refuses it."""
    async with ASGIClient(make_app(url)) as client:
        mapped = await client.post("/notes", json={"id": 1, "title": "ab"})
        plain = await client.post("/plain-notes", json={"id": 2, "title": "ab"})
    assert (mapped.status, mapped.body["error"]) == (400, "invalid_invoice")
    assert mapped.body["details"] == plain.body["details"]
    assert (plain.status, plain.body["error"]) == (422, "validation_error")


def test_routes_lanes_shows_the_validation_reason(tmp_path: Path) -> None:
    app = make_app(f"sqlite:///{tmp_path / 'lanes.db'}")
    lanes = {
        (b.route.path, b.route.method): lanes_of(app)[id(b.route)]
        for b in Pipeline(app).bindings
    }
    assert lanes[("/validated-invoices", "POST")] == (
        "python",
        "crud_validation_errors",
    )
    assert lanes[("/validated-invoices/{item_id}", "PATCH")][1] == (
        "crud_validation_errors"
    )
    assert lanes[("/validated-invoices", "GET")] == ("native", "eligible")
    assert lanes[("/native-invoices", "POST")] == ("native", "eligible")


class NeedsArgument(APIError):
    status = 400
    code = "needs_argument"

    def __init__(self, required: str) -> None:
        super().__init__(required)
        self.required = required


@pytest.mark.parametrize(
    ("mapping", "status", "code"),
    [
        (lambda _f: TooManyRequests(5), 429, "rate_limited"),
        (lambda _f: NeedsArgument("hello"), 400, "needs_argument"),
    ],
    ids=["retry-after", "required-argument"],
)
async def test_an_answer_whose_constructor_takes_arguments_is_still_sent(
    url: str, mapping: Callable[[CrudFailure], Any], status: int, code: str
) -> None:
    routes = invoices(
        "/args", "ArgInvoices", errors=CrudErrors(duplicate=mapping)
    ).api()
    async with ASGIClient(make_app(url, routes)) as client:
        await make_invoice(client, "/args")
        reply = await client.post("/args", json={"reference": "A-1", "customer_id": 1})
    assert (reply.status, reply.body["error"]) == (status, code)
    if status == 429:
        assert reply.headers["retry-after"] == "5"
