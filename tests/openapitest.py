"""OpenAPI generation from declarations, validated against the 3.1 meta-schema."""

from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

import pytest
from openapi_spec_validator import validate

from hinoki import API, Access, Caller, Hinoki, Schema, http
from hinoki.auth import HeaderAuth
from hinoki.errors import Conflict, Forbidden, RegistrationError
from hinoki.http import Response
from hinoki.http.request import Request
from hinoki.openapi import OpenAPIBuilder
from hinoki.pagination import Page, PageNumberPagination, PageParams
from hinoki.schema import Field
from tests.harness import Pool
from tests.providers import TokenAuth


class AuthorOut(Schema):
    """Public author data."""

    id: UUID
    name: str


class PostCreate(Schema):
    """Input for creating a post."""

    title: Annotated[str, Field(min_length=1, max_length=160)]
    stars: Annotated[int, Field(ge=0, le=5)] = 0
    tags: Annotated[list[str], Field(max_length=3)] = Field(default_factory=list)
    subtitle: str | None = None


class PostOut(Schema):
    id: UUID
    title: str
    author: AuthorOut


class Tree(Schema):
    name: str
    children: list["Tree"] = Field(default_factory=list)


editor = Access(auth=TokenAuth(), permissions=["posts:write"])


@http.get("/health")
def health(request: Request) -> dict[str, str]:
    """Liveness probe.

    Always answers while the worker runs.
    """
    return {"status": "ok"}


class Posts(API, path="/posts"):
    @http.get("/")
    async def search(self, request: Request, q: str, limit: int = 10) -> list[PostOut]:
        return []

    @http.get("/{post_id}")
    def retrieve(self, request: Request, post_id: UUID) -> PostOut:
        raise NotImplementedError

    @http.post("/", status=201, access=editor)
    async def create(self, request: Request, data: PostCreate) -> PostOut:
        raise NotImplementedError

    @http.post("/{post_id}/publish")
    async def publish(self, request: Request, post_id: UUID) -> None: ...


@http.get("/tree")
def tree(request: Request) -> Tree:
    raise NotImplementedError


@http.get("/stats")
def stats(request: Request) -> dict[str, int]:
    return {}


def make_app(**options: Any) -> Hinoki:
    app = Hinoki(title="Blog", version="1.2.3", **options)
    app.include(health, Posts, tree, stats)
    return app


def test_document_is_valid_openapi_32() -> None:
    document = make_app().openapi()
    assert document["openapi"] == "3.2.0"
    assert document["info"] == {"title": "Blog", "version": "1.2.3"}
    validate(document)


def test_document_without_query_actions_is_the_same_in_both_versions() -> None:
    new = make_app().openapi()
    old = make_app(openapi_version="3.1").openapi()
    assert old.pop("openapi") == "3.1.0" and new.pop("openapi") == "3.2.0"
    assert old == new  # only the version differs: no route uses QUERY


def test_an_unknown_openapi_version_is_refused() -> None:
    with pytest.raises(ValueError, match="openapi_version must be one of"):
        Hinoki(openapi_version="3.3")  # type: ignore[arg-type]


def test_paths_methods_and_operation_ids_come_from_declarations() -> None:
    paths = make_app().openapi()["paths"]
    assert set(paths) == {
        "/health",
        "/posts",
        "/posts/{post_id}",
        "/posts/{post_id}/publish",
        "/tree",
        "/stats",
    }
    assert set(paths["/posts"]) == {"get", "post"}
    ids = [op["operationId"] for item in paths.values() for op in item.values()]
    assert len(ids) == len(set(ids))


def test_docstring_becomes_summary_and_description() -> None:
    health_op = make_app().openapi()["paths"]["/health"]["get"]
    assert health_op["summary"] == "Liveness probe."
    assert health_op["description"] == "Always answers while the worker runs."


def test_path_and_query_parameters() -> None:
    paths = make_app().openapi()["paths"]
    search = {p["name"]: p for p in paths["/posts"]["get"]["parameters"]}
    assert search["q"]["required"]
    assert search["q"]["in"] == "query"
    assert not search["limit"]["required"]
    assert search["limit"]["schema"] == {"type": "integer", "default": 10}
    retrieve = paths["/posts/{post_id}"]["get"]["parameters"][0]
    assert retrieve["in"] == "path"
    assert retrieve["schema"] == {"type": "string", "format": "uuid"}


def test_request_body_and_responses() -> None:
    create = make_app().openapi()["paths"]["/posts"]["post"]
    body = create["requestBody"]["content"]["application/json"]["schema"]
    assert body == {"$ref": "#/components/schemas/PostCreate"}
    assert set(create["responses"]) == {"201", "422", "401", "403"}
    ok = create["responses"]["201"]["content"]["application/json"]["schema"]
    assert ok == {"$ref": "#/components/schemas/PostOut"}
    assert create["security"] == [{"TokenAuth": ["posts:write"]}]
    assert {"401", "403"} <= set(create["responses"])


def test_security_scheme_is_described_from_the_provider() -> None:
    components = make_app().openapi()["components"]
    assert components["securitySchemes"] == {
        "TokenAuth": {"type": "http", "scheme": "bearer"}
    }


def test_a_response_arm_documents_the_typed_result() -> None:
    @http.get("/maybe")
    async def maybe() -> AuthorOut | Response:
        return Response(status=418)

    doc = Hinoki(include=[maybe]).openapi()
    ok = doc["paths"]["/maybe"]["get"]["responses"]["200"]
    schema = ok["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/AuthorOut"}
    validate(doc)


def test_none_return_has_no_content_and_lists_are_arrays() -> None:
    paths = make_app().openapi()["paths"]
    publish = paths["/posts/{post_id}/publish"]["post"]["responses"]["204"]
    assert "content" not in publish
    listing = paths["/posts"]["get"]["responses"]["200"]["content"]
    assert listing["application/json"]["schema"]["type"] == "array"
    stats_schema = paths["/stats"]["get"]["responses"]["200"]["content"]
    assert stats_schema["application/json"]["schema"] == {
        "type": "object",
        "additionalProperties": {"type": "integer"},
    }


def test_a_schema_without_a_docstring_has_no_description() -> None:
    class Bare(Schema):
        value: int

    class Documented(Schema):
        """Says what it is.

        More detail."""

        value: int

    app = Hinoki()

    @http.post("/bare")
    async def bare(data: Bare) -> Documented:
        return Documented(value=data.value)

    app.include(bare)
    schemas = app.openapi()["components"]["schemas"]
    assert "description" not in schemas["Bare"]
    assert schemas["Documented"]["description"] == "Says what it is."


def test_schema_components_carry_constraints_nullability_and_requirements() -> None:
    schemas = make_app().openapi()["components"]["schemas"]
    create = schemas["PostCreate"]
    assert create["required"] == ["title"]
    assert create["additionalProperties"] is False
    assert create["description"] == "Input for creating a post."
    assert create["properties"]["title"] == {
        "type": "string",
        "minLength": 1,
        "maxLength": 160,
    }
    assert create["properties"]["stars"] == {
        "type": "integer",
        "minimum": 0,
        "maximum": 5,
    }
    assert create["properties"]["tags"] == {
        "type": "array",
        "items": {"type": "string"},
        "maxItems": 3,
    }
    assert create["properties"]["subtitle"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}]
    }
    assert schemas["PostOut"]["properties"]["author"] == {
        "$ref": "#/components/schemas/AuthorOut"
    }
    assert "ValidationError" in schemas


def test_recursive_schemas_do_not_loop() -> None:
    tree_schema = make_app().openapi()["components"]["schemas"]["Tree"]
    assert tree_schema["properties"]["children"]["items"] == {
        "$ref": "#/components/schemas/Tree"
    }


def test_same_name_different_schemas_are_rejected() -> None:
    clash = type("PostOut", (Schema,), {"__annotations__": {"x": int}})

    @http.get("/clash")
    def other(request: Request) -> clash:  # type: ignore[valid-type]
        raise NotImplementedError

    app = make_app()
    app.include(other)
    with pytest.raises(RegistrationError, match="PostOut"):
        app.openapi()


async def test_document_is_served_when_a_url_is_configured(pool: Pool) -> None:
    client = await pool.start(make_app(openapi_url="/openapi.json"))
    reply = await client.request("GET", "/openapi.json")
    assert reply.status == 200
    assert reply.body["info"]["title"] == "Blog"


async def test_document_is_not_served_by_default(pool: Pool) -> None:
    client = await pool.start(make_app())
    assert (await client.request("GET", "/openapi.json")).status == 404


def test_document_url_cannot_shadow_a_route() -> None:
    with pytest.raises(RegistrationError, match="already used"):
        make_app(openapi_url="/health").asgi()


class Pattern(Schema):
    slug: Annotated[str, Field(pattern="[a-z]+")]


@http.get("/me", access=editor)
async def me(request: Request, principal: Caller[str]) -> None: ...


@http.get("/remove/{item}", status=200)
async def remove(request: Request, item: str) -> None: ...


@http.post("/pat")
async def pat(request: Request, data: Pattern) -> None: ...


def test_principal_is_not_documented_as_an_input() -> None:
    app = Hinoki()
    app.include(me)
    operation = app.openapi()["paths"]["/me"]["get"]
    assert "parameters" not in operation
    assert "422" not in operation["responses"]
    validate(app.openapi())


def test_none_returning_actions_are_documented_as_204() -> None:
    app = Hinoki()
    app.include(remove)
    responses = app.openapi()["paths"]["/remove/{item}"]["get"]["responses"]
    assert "204" in responses
    assert "200" not in responses


def test_patterns_are_documented_anchored_like_the_runtime_matches_them() -> None:
    app = Hinoki()
    app.include(pat)
    slug = app.openapi()["components"]["schemas"]["Pattern"]["properties"]["slug"]
    assert slug["pattern"] == "^(?:[a-z]+)$"


def test_declared_errors_become_responses_with_their_codes() -> None:
    class AlreadyDone(Conflict):
        code = "already_done"
        message = "It is already done."

    class Locked(Conflict):
        code = "locked"
        message = "The item is locked."

    @http.get("/x", errors=(AlreadyDone, Locked, Forbidden))
    def x() -> dict[str, str]:
        return {}

    app = Hinoki(openapi_url="/openapi.json")
    app.include(x)
    document = app.openapi()
    responses = document["paths"]["/x"]["get"]["responses"]
    conflict = responses["409"]
    assert "It is already done." in conflict["description"]
    codes = conflict["content"]["application/json"]["schema"]["allOf"][1]
    assert codes["properties"]["error"]["enum"] == ["already_done", "locked"]
    assert responses["403"]["content"]["application/json"]
    assert document["components"]["schemas"]["Error"]["required"] == [
        "error",
        "request_id",
    ]


def test_the_builder_refuses_an_unknown_openapi_version() -> None:
    with pytest.raises(ValueError, match="openapi_version must be one of"):
        OpenAPIBuilder(Hinoki(), "Api", "1", "3.3")


def test_a_websocket_action_documents_its_docstring() -> None:
    async def chat(socket: http.WebSocket) -> None:
        """Talk to the room.

        Messages are echoed to everyone.
        """

    async def quiet(socket: http.WebSocket) -> None:
        return None

    app = Hinoki()
    app.include(http.websocket("/chat")(chat), http.websocket("/quiet")(quiet))
    described = app.openapi()["x-hinoki-websockets"]
    assert described["/chat"]["summary"] == "Talk to the room."
    assert described["/chat"]["description"] == "Messages are echoed to everyone."
    assert "summary" not in described["/quiet"]
    assert "description" not in described["/quiet"]


class KeyAuth(HeaderAuth[str]):
    def __init__(self, header: str) -> None:
        self.header = header

    def resolve(self, value: str) -> Caller[str] | None:
        return None


def test_two_security_schemes_with_one_class_name_both_stay_documented() -> None:
    @http.get("/a", access=Access(KeyAuth("x-key")))
    async def a() -> None: ...

    @http.get("/b", access=Access(KeyAuth("x-other")))
    async def b() -> None: ...

    @http.get("/c", access=Access(KeyAuth("x-key")))
    async def c() -> None: ...

    document = Hinoki(include=[a, b, c]).openapi()
    validate(document)
    schemes = document["components"]["securitySchemes"]
    assert schemes["KeyAuth"]["name"] == "x-key"
    assert schemes["KeyAuth_2"]["name"] == "x-other"
    security = [document["paths"][p]["get"]["security"] for p in ("/a", "/b", "/c")]
    assert security == [[{"KeyAuth": []}], [{"KeyAuth_2": []}], [{"KeyAuth": []}]]


def test_pages_of_different_scalar_items_get_distinct_components() -> None:
    @http.get("/numbers", pagination=PageNumberPagination())
    async def numbers(page: PageParams) -> Page[int]:
        raise NotImplementedError

    @http.get("/words", pagination=PageNumberPagination())
    async def words(page: PageParams) -> Page[str]:
        raise NotImplementedError

    @http.get("/ratios", pagination=PageNumberPagination())
    async def ratios(page: PageParams) -> Page[float]:
        raise NotImplementedError

    @http.get("/pairs", pagination=PageNumberPagination())
    async def pairs(page: PageParams) -> Page[list[int]]:
        raise NotImplementedError

    @http.get("/names", pagination=PageNumberPagination())
    async def names(page: PageParams) -> Page[list[str]]:
        raise NotImplementedError

    document = Hinoki(include=[numbers, words, ratios, pairs, names]).openapi()
    validate(document)
    refs = {
        path: document["paths"][path]["get"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]["$ref"].rsplit("/", 1)[-1]
        for path in ("/numbers", "/words", "/ratios", "/pairs", "/names")
    }
    assert refs == {
        "/numbers": "Page_integer",
        "/words": "Page_string",
        "/ratios": "Page_number",
        "/pairs": "Page_array",
        "/names": "Page_array_2",
    }


class Priced(Schema):
    amount: Decimal = Field(
        description="a price", examples=[Decimal("9.90")], deprecated=True
    )
    limits: Annotated[list[Decimal], Field(examples=[[Decimal("1.5")]])] = Field(
        default_factory=list
    )


def test_field_notes_on_a_default_and_decimal_examples_are_documented() -> None:
    @http.post("/priced")
    async def priced(body: Priced) -> None: ...

    document = Hinoki(include=[priced]).openapi()
    validate(document)
    properties = document["components"]["schemas"]["Priced"]["properties"]
    assert properties["amount"]["description"] == "a price"
    assert properties["amount"]["examples"] == ["9.90"]
    assert properties["amount"]["deprecated"] is True
    assert properties["limits"]["examples"] == [["1.5"]]


class Book(Schema):
    title: str


class Page_Book(Schema):  # the name a Page[Book] envelope takes
    note: str


def test_a_schema_named_like_a_page_envelope_does_not_replace_it() -> None:
    @http.get("/books", pagination=PageNumberPagination())
    async def books(page: PageParams) -> Page[Book]:
        raise NotImplementedError

    @http.get("/note")
    async def note() -> Page_Book:
        raise NotImplementedError

    orders: list[list[Any]] = [[books, note], [note, books]]
    for include in orders:
        document = Hinoki(include=include).openapi()
        validate(document)
        schemas = document["components"]["schemas"]
        paths = document["paths"]
        refs = {
            path: paths[path]["get"]["responses"]["200"]["content"]["application/json"][
                "schema"
            ]["$ref"].rsplit("/", 1)[-1]
            for path in ("/books", "/note")
        }
        assert refs["/books"] != refs["/note"]
        assert "page" in schemas[refs["/books"]]["properties"]
        assert set(schemas[refs["/note"]]["properties"]) == {"note"}


@http.get("/later")
def later(request: Request) -> "Later":
    raise NotImplementedError


@http.get("/later/tagged")
def later_tagged(request: Request) -> Annotated["Later", "documented"]:
    raise NotImplementedError


@http.get("/later/all")
def later_all(request: Request) -> list["Later"]:
    return []


class Later(Schema):
    """Declared after the actions that return it."""

    name: str


@pytest.mark.parametrize("spec", ["3.1", "3.2"])
def test_forward_and_annotated_return_types_are_documented(spec: str) -> None:
    app = Hinoki(openapi_version=spec)  # type: ignore[arg-type]
    app.include(later, later_tagged, later_all)
    document = app.openapi()
    validate(document)
    later_ref = {"$ref": "#/components/schemas/Later"}
    paths = document["paths"]
    for path in ("/later", "/later/tagged"):
        ok = paths[path]["get"]["responses"]["200"]
        assert ok["content"]["application/json"]["schema"] == later_ref
    listed = paths["/later/all"]["get"]["responses"]["200"]["content"]
    assert listed["application/json"]["schema"] == {
        "type": "array",
        "items": later_ref,
    }
    assert document["components"]["schemas"]["Later"]["required"] == ["name"]


def test_each_document_is_an_independent_copy() -> None:
    app = make_app()
    first = app.openapi()
    expected = make_app().openapi()
    first["paths"]["/tree"]["get"]["responses"]["200"]["description"] = "changed"
    first["components"]["schemas"]["Tree"]["properties"].clear()
    first["paths"].pop("/health")
    second = app.openapi()
    assert second is not first
    assert second == expected
