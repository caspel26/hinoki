"""OpenAPI 3.2 (or 3.1) document generated from the registered routes and schemas.

Everything comes from declarations that already exist (paths, handler
signatures, ``Schema`` fields, return annotations, docstrings); nothing is
written twice. Not exposed yet: examples and response validation against the
annotation.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable
from decimal import Decimal
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast, get_args, get_origin

from hinoki.docsui.brand import apply_info as apply_brand
from hinoki.errors import MAX_RETRY_AFTER, APIError, RegistrationError, TooManyRequests
from hinoki.fieldtypes import NULL_MEMBERS, FieldType, is_union, python_only_fields
from hinoki.filters import (
    MAX_IN_ITEMS,
    MAX_SEARCH_CHARS,
    MAX_TEXT_CHARS,
    FilterField,
    FilterSet,
)
from hinoki.http.answer import Answer
from hinoki.http.response import HTML, Redirect, Response
from hinoki.http.stream import EventStream, Streamed
from hinoki.jsonvalue import JsonObject
from hinoki.pagination import (
    MAX_NUMBER,
    MAX_TOKEN,
    CursorPage,
    CursorPagination,
    LimitOffsetPagination,
    OffsetPage,
    Page,
    Pagination,
)
from hinoki.ratelimit import RateLimit
from hinoki.renderers import BytesRenderer, RedirectRenderer, Renderer
from hinoki.runtime.binding import Binding, Param
from hinoki.runtime.inputerrors import mapped_classes
from hinoki.runtime.queryparams import VALUE
from hinoki.runtime.responsecheck import union_arms
from hinoki.schema import Coerce, Schema, SchemaExtra
from hinoki.schema.base import schema_computed_fields, schema_fields
from hinoki.tagmeta import tag_objects

if TYPE_CHECKING:
    from hinoki.access import Access
    from hinoki.app import Hinoki
    from hinoki.routing import Route

SCALAR_TYPES: dict[type, dict[str, Any]] = {
    str: {"type": "string"},
    int: {"type": "integer"},
    float: {"type": "number"},
    bool: {"type": "boolean"},
}


def _renderer_schema(renderer: Renderer, default: dict[str, Any]) -> dict[str, Any]:
    if isinstance(renderer, BytesRenderer):
        return {"type": "string", "format": "binary"}
    return default


KIND_SCHEMAS: dict[str, dict[str, Any]] = {
    "str": {"type": "string"},
    "int": {"type": "integer"},
    "float": {"type": "number"},
    "bool": {"type": "boolean"},
    "uuid": {"type": "string", "format": "uuid"},
    "datetime": {"type": "string", "format": "date-time"},
    "date": {"type": "string", "format": "date"},
    "time": {"type": "string", "format": "time"},
    "timedelta": {"type": "string", "format": "duration"},
    "decimal": {
        "type": "string",
        "format": "decimal",
        "pattern": "^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$",
    },
    "bytes": {"type": "string", "format": "byte", "contentEncoding": "base64"},
    "ipv4": {"type": "string", "format": "ipv4"},
    "ipv6": {"type": "string", "format": "ipv6"},
    "ipv4network": {"type": "string", "format": "ipv4network"},
    "ipv6network": {"type": "string", "format": "ipv6network"},
    "path": {"type": "string", "format": "path"},
    "secret": {"type": "string", "format": "password", "writeOnly": True},
}
# Not keywords of the document: digit counts are enforced, not described, and
# the length and the pattern of a ``bytes`` field count decoded bytes, not base64
# characters; normalisation happens before the constraints, which describe its
# result.
UNDESCRIBED = {
    "decimal": frozenset({"max_digits", "decimal_places", "multiple_of"}),
    "bytes": frozenset({"min_length", "max_length", "pattern"}),
    "str": frozenset({"strip", "lower", "upper"}),
}
CONSTRAINT_KEYWORDS = {
    "min_length": None,  # depends on the kind (string vs array)
    "max_length": None,
    "pattern": "pattern",
    "ge": "minimum",
    "le": "maximum",
    "gt": "exclusiveMinimum",
    "lt": "exclusiveMaximum",
    "one_of": "enum",
    "multiple_of": "multipleOf",
}
DECIMAL_BOUNDS = {
    "ge": "x-minimum",
    "le": "x-maximum",
    "gt": "x-exclusiveMinimum",
    "lt": "x-exclusiveMaximum",
}
LENGTH_KEYWORDS = {
    "string": ("minLength", "maxLength"),
    "array": ("minItems", "maxItems"),
    "object": ("minProperties", "maxProperties"),
}
VALIDATION_ERROR = "ValidationError"
ERROR = "Error"
DICT_ARGS = 2
SIMPLE_DEFAULTS = (str, int, float, bool)
INPUTS = {"path", "query", "page", "queryschema", "filters"}
# The ``openapi`` field of each version the document can be written as.
SPEC_VERSIONS = {"3.1": "3.1.0", "3.2": "3.2.0"}
DEFAULT_SPEC_VERSION = "3.2"
BODYLESS_STATUSES = {HTTPStatus.NO_CONTENT, HTTPStatus.NOT_MODIFIED}


def documented(route: Route) -> bool:
    """Whether the OpenAPI document lists ``route``. Leaving it out changes only
    the document: the action is still served and its access still applies."""
    if getattr(route.owner, "hide_from_docs", False):
        return False  # HTML pages (the admin) are not part of the API contract
    return route.include_in_schema


def labels(route: Route) -> dict[str, Any]:
    """The ``tags`` and ``deprecated`` keys an operation declares."""
    found: dict[str, Any] = {}
    if route.tags:
        found["tags"] = list(route.tags)
    if route.deprecated:
        found["deprecated"] = True
    return found


def operation_key(method: str, spec_version: str = DEFAULT_SPEC_VERSION) -> str:
    """The path item field holding a method's operation. OpenAPI 3.2 has a
    ``query`` operation (section 4.9, Path Item Object); 3.1 has none, so there
    QUERY uses the ``x-query`` extension field with the same operation object."""
    if method == "QUERY" and spec_version == "3.1":
        return "x-query"
    return method.lower()


def operation_of(item: dict[str, Any], method: str) -> Any:
    """The operation a path item holds for a lower-case ``method``. QUERY is
    ``query`` in OpenAPI 3.2 and ``x-query`` in a document written as 3.1."""
    found = item.get(method)
    return item.get("x-query") if found is None and method == "query" else found


def component_name(schema: type[Schema]) -> str:
    """The component key: ``Envelope[User]`` becomes ``Envelope_User_``."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", schema.__name__)


def generated_doc(schema: type[Schema]) -> bool:
    """True for the signature a dataclass puts in ``__doc__`` when none is written."""
    doc = schema.__doc__ or ""
    return doc.startswith(f"{schema.__name__}(") and "\n" not in doc


def ref(name: str) -> dict[str, str]:
    return {"$ref": f"#/components/schemas/{name}"}


def error_body(
    code_field: str | None,
    codes: list[str],
    details_field: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The schema of one declared error variant: the shared ``Error`` body, with
    the possible codes listed under ``code_field`` (none when it is ``None``) and,
    for a typed error, ``details`` (the schema of the field ``details_field``)."""
    properties: dict[str, Any] = {}
    if code_field is not None:
        properties[code_field] = {"enum": codes}
    if details_field is not None and details is not None:
        properties[details_field] = details
    if not properties:
        return ref(ERROR)
    return {"allOf": [ref(ERROR), {"type": "object", "properties": properties}]}


class OpenAPIBuilder:
    """Builds one document; create a new builder per document."""

    def __init__(
        self,
        app: Hinoki,
        title: str,
        version: str,
        spec_version: str = DEFAULT_SPEC_VERSION,
    ) -> None:
        if spec_version not in SPEC_VERSIONS:
            raise ValueError(
                f"openapi_version must be one of {sorted(SPEC_VERSIONS)}, "
                f"not {spec_version!r}"
            )
        self.app = app
        self.title = title
        self.version = version
        self.spec_version = spec_version
        self.components: dict[str, dict[str, Any]] = {}
        # A component name's owner: a ``Schema`` class or a page envelope.
        self.owners: dict[str, object] = {}
        self.schema_names: dict[type[Schema], str] = {}
        self.operation_ids: set[str] = {
            route.operation_id
            for route in app.routes
            if route.operation_id and documented(route)
        }
        # Actions that more than one class mounts: only these are named per class.
        mounted: dict[str, set[type]] = {}
        for route in app.routes:
            if route.owner is not None and documented(route):
                mounted.setdefault(route.name, set()).add(route.owner)
        self.shared_names = {
            name for name, owners in mounted.items() if len(owners) > 1
        }
        self.security_schemes: dict[str, dict[str, Any]] = {}

    def build(self) -> dict[str, Any]:
        paths: dict[str, dict[str, Any]] = {}
        for binding in self.app.bindings:
            route = binding.route
            if not documented(route):
                continue
            path = paths.setdefault(route.path, {})
            key = operation_key(route.method, self.spec_version)
            path[key] = self.operation(binding)
        document: dict[str, Any] = {
            "openapi": SPEC_VERSIONS[self.spec_version],
            "info": {"title": self.title, "version": self.version},
            "paths": paths,
        }
        apply_brand(document["info"], self.app.docs_brand)
        if self.app.tag_metadata:
            document["tags"] = tag_objects(
                self.app.tag_metadata, spec_version=self.spec_version
            )
        if self.app.websockets:
            document["x-hinoki-websockets"] = self.websockets()
        components: dict[str, Any] = {}
        if self.components:
            components["schemas"] = dict(sorted(self.components.items()))
        if self.security_schemes:
            components["securitySchemes"] = self.security_schemes
        if components:
            document["components"] = components
        return document

    def websockets(self) -> dict[str, Any]:
        """OpenAPI 3.1 and 3.2 have no WebSocket operation, so the actions are
        described under a vendor extension: the handshake is an HTTP GET, the
        messages are the ``Schema`` the route declares."""
        described: dict[str, Any] = {}
        for route in self.app.websockets:
            entry: dict[str, Any] = {"operationId": route.name}
            summary, description = split_docstring(route.handler)
            if summary:
                entry["summary"] = summary
            if description:
                entry["description"] = description
            if route.message is not None:
                entry["message"] = self.component(route.message)
            if route.reply is not None:
                entry["reply"] = self.component(route.reply)
            if route.subprotocols:
                entry["subprotocols"] = [name for name, _ in route.subprotocols]
            if route.origins:
                entry["origins"] = list(route.origins)
            if route.access is not None:
                handshake: dict[str, Any] = {"responses": {}}
                self.secure(handshake, route.access)
                entry["handshake"] = handshake
            described[route.path] = entry
        return described

    def operation(self, binding: Binding) -> dict[str, Any]:
        route = binding.route
        operation: dict[str, Any] = {"operationId": self.operation_id(binding)}
        operation.update(labels(route))
        summary, description = split_docstring(route.handler)
        if summary:
            operation["summary"] = summary
        if description:
            operation["description"] = description
        parameters = [
            entry
            for p in binding.params
            if p.source in INPUTS
            for entry in self.parameter(p)
        ]
        if parameters:
            operation["parameters"] = parameters
        request_body = self.request_body(binding)
        if request_body is not None:
            operation["requestBody"] = request_body
        operation["responses"] = self.responses(binding)
        if route.access is not None:
            self.secure(operation, route.access)
        # The classes ``input_errors`` answers with carry the problems as details.
        mapped, _ = mapped_classes(binding)
        db_mapped = route.db_errors.classes if route.db_errors is not None else ()
        self.declare_errors(
            operation["responses"],
            tuple(dict.fromkeys((*route.errors, *mapped, *db_mapped))),
            problems=(route.validation_mapped or bool(mapped))
            and self.app.errors.contract is None,
        )
        if isinstance(route.rate_limit, RateLimit):
            self.document_rate_limit(operation["responses"], route.rate_limit)
        if route.idempotent is not None:
            params = operation.setdefault("parameters", [])
            params.append(
                {
                    "name": route.idempotent.header,
                    "in": "header",
                    "required": route.idempotent.required,
                    "schema": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": route.idempotent.max_key_length,
                    },
                    "description": "Idempotency key preventing duplicate mutations.",
                }
            )
        return operation

    def request_body(self, binding: Binding) -> dict[str, Any] | None:
        """The body: the ``Schema`` in each parsed media type, or a multipart
        form of the file parameters (with a ``Form[...]`` body's fields)."""
        file_params = [p for p in binding.params if p.source == "file"]
        body = next((p for p in binding.params if p.source == "body"), None)
        if file_params:
            return self.multipart_body(file_params, body)
        if body is None or body.schema is None:
            return None
        return {
            "required": True,
            "content": {
                parser.media_type: {"schema": self.component(body.schema)}
                for parser in binding.route.parsers
            },
        }

    def multipart_body(
        self, file_params: list[Param], body: Param | None
    ) -> dict[str, Any]:
        properties = {
            param.name: self.file_schema(param.file_mode == "many")
            for param in file_params
        }
        required = [p.name for p in file_params if p.file_mode != "optional"]
        schema: dict[str, Any] = {"type": "object", "properties": properties}
        if body is not None and body.schema is not None:
            # One object, not ``allOf``: a closed form schema would refuse the
            # file properties that the other branch declares.
            schema = self.object_schema(body.schema)
            schema["properties"] = {**schema["properties"], **properties}
            required = [*schema.get("required", ()), *required]
        if required:
            schema["required"] = required
        return {
            "required": bool(required) or body is not None,
            "content": {"multipart/form-data": {"schema": schema}},
        }

    @staticmethod
    def document_rate_limit(responses: dict[str, Any], limit: RateLimit) -> None:
        """The built-in limiter's 429, and with ``headers=True`` its optional
        ``RateLimit-*`` headers on every answer that is not an error."""
        refused = responses.setdefault("429", {"description": "Too many requests"})
        refused.setdefault("headers", {}).update(
            retry_after_header([TooManyRequests]).get("headers", {})
        )
        if not limit.headers:
            return
        refused["headers"].update(RATE_LIMIT_HEADERS)
        for status, response in responses.items():
            if status.startswith("2"):
                response.setdefault("headers", {}).update(RATE_LIMIT_HEADERS)

    @staticmethod
    def file_schema(many: bool) -> dict[str, Any]:
        """OpenAPI's binary file shape, optionally repeated as an array."""
        binary: dict[str, Any] = {"type": "string", "format": "binary"}
        return {"type": "array", "items": binary} if many else binary

    def declare_errors(
        self,
        responses: dict[str, Any],
        errors: tuple[type[APIError], ...],
        problems: bool = False,
    ) -> None:
        """One response per declared status: the shared ``Error`` body with the
        possible ``error`` codes listed. Errors sharing a status are merged.
        ``problems``: a mapped validation class answers with the validation
        problems as ``details``, documented on the untyped variant."""
        if not errors:
            return
        contract = self.app.errors.contract
        code_field = contract.code_field if contract else "error"
        details_field = contract.details_field if contract else "details"
        self.components.setdefault(ERROR, self.error_component())
        by_status: dict[str, list[type[APIError]]] = {}
        for error in errors:
            by_status.setdefault(str(int(error.status)), []).append(error)
        for status, group in by_status.items():
            messages = " / ".join(dict.fromkeys(e.message for e in group))
            known = responses.get(status)
            description = f"{known['description']}; {messages}" if known else messages
            schema = self.error_variants(
                group, code_field, details_field, problems=problems
            )
            if known is not None and is_validation_response(known):
                # Never replace the documented validation answer: both can happen.
                schema = {"oneOf": [ref(VALIDATION_ERROR), schema]}
            responses[status] = {
                "description": description,
                **retry_after_header(group),
                "content": {"application/json": {"schema": schema}},
            }

    def error_variants(
        self,
        group: list[type[APIError]],
        code_field: str | None,
        details_field: str | None,
        problems: bool = False,
    ) -> dict[str, Any]:
        """The body of the errors sharing one status: one schema when none has a
        ``details_schema`` (or the contract does not say where details go), else an
        ``anyOf`` with one variant per typed error and one for the untyped codes
        (``anyOf``: a body without details can match several variants).
        ``problems`` adds the validation problems as ``details`` of the untyped
        variant, where a mapped validation class (never typed) is."""
        problem_schema = details_schema() if problems else None
        typed = {
            (e.code, e.details_schema): e
            for e in group
            if e.details_schema is not None and details_field is not None
        }
        untyped = sorted({e.code for e in group} - {code for code, _ in typed})
        if not typed:
            return error_body(code_field, untyped, details_field, problem_schema)
        variants = [
            error_body(
                code_field,
                [code],
                details_field,
                {"type": "array", "items": self.component(cast(Any, kind))},
            )
            for code, kind in sorted(typed, key=lambda key: key[0])
        ]
        if untyped:
            variants.append(
                error_body(code_field, untyped, details_field, problem_schema)
            )
        return variants[0] if len(variants) == 1 else {"anyOf": variants}

    def error_component(self) -> dict[str, Any]:
        """The ``Error`` component: the app's ``ErrorContract`` body if it
        declared one, else Hinoki's default body."""
        contract = self.app.errors.contract
        if contract is None:
            return error_schema()
        return self.object_schema(contract.body)

    def validation_component(self) -> dict[str, Any]:
        """The ``ValidationError`` component, likewise."""
        contract = self.app.errors.contract
        if contract is None or contract.validation_body is None:
            return validation_error_schema()
        return self.object_schema(contract.validation_body)

    def secure(self, operation: dict[str, Any], access: Access) -> None:
        """Document the policy: security requirement plus its 401/403 answers."""
        scopes = sorted(access.permissions)
        requirements: list[dict[str, list[str]]] = []
        for base, scheme in access.auth.openapi_schemes():
            name = unique_name(self.security_schemes, base, scheme)
            self.security_schemes[name] = scheme
            if {name: scopes} not in requirements:
                requirements.append({name: scopes})
        if requirements:
            operation["security"] = requirements
        responses = operation["responses"]
        responses["401"] = {"description": "Missing or invalid credentials"}
        if access.permissions:
            responses["403"] = {"description": "Missing required scope"}

    def operation_id(self, binding: Binding) -> str:
        if binding.route.operation_id:
            return binding.route.operation_id
        route = binding.route
        name = route.name
        if route.owner is not None and name in self.shared_names:
            # an action mounted by two classes is named for each class
            name = f"{route.owner.__qualname__}.{name.rpartition('.')[2]}"
        base = re.sub(r"\W+", "_", name.replace("<locals>.", "")).strip("_")
        candidate, number = base, 2
        while candidate in self.operation_ids:
            candidate, number = f"{base}_{number}", number + 1
        self.operation_ids.add(candidate)
        return candidate

    def parameter(self, param: Param) -> list[dict[str, Any]]:
        if param.source == "page" and param.strategy is not None:
            return page_parameters(param.strategy)
        if param.source == "filters" and param.filters is not None:
            return filter_parameters(param.filters)
        if param.source == "queryschema" and param.schema is not None:
            return [
                {
                    "name": spec.wire_name,
                    "in": "query",
                    "required": spec.required,
                    "schema": self.field(spec.ftype),
                }
                for spec in schema_fields(param.schema).values()
            ]
        return [self.single_parameter(param)]

    def single_parameter(self, param: Param) -> dict[str, Any]:
        required = param.source == "path" or param.default is inspect.Parameter.empty
        schema = (
            dict(KIND_SCHEMAS[param.kind])
            if param.bound is None
            else self.field(schema_fields(param.bound)[VALUE].ftype)
        )
        if not required and isinstance(param.default, SIMPLE_DEFAULTS):
            schema["default"] = param.default
        return {
            "name": param.name,
            "in": param.source,
            "required": required,
            "schema": schema,
        }

    def responses(self, binding: Binding) -> dict[str, Any]:
        route = binding.route
        annotation = binding.return_hint
        if binding.page_envelope is not None:
            annotation = binding.page_envelope_return
        empty = annotation in {None, type(None)} or route.status in BODYLESS_STATUSES
        status = 204 if empty and route.status == HTTPStatus.OK else route.status
        success: dict[str, Any] = {"description": "Successful response"}
        if binding.streams:
            success["content"] = {
                **streamed_content(annotation),
                **self.plain_content(binding, annotation),
            }
        elif not empty:
            schema = self.annotation(annotation)
            body_renderers = [
                r for r in route.renderers if not isinstance(r, RedirectRenderer)
            ]
            if body_renderers:
                success["content"] = {
                    renderer.media_type: {"schema": _renderer_schema(renderer, schema)}
                    for renderer in body_renderers
                }
        responses: dict[str, Any] = {str(status): success}
        self.document_redirect_and_html(annotation, str(status), responses)
        self.document_renderer_redirects(route, responses)
        self.document_answers(binding, responses)
        # A generated action whose ``crud(errors=...)`` maps validation, or whose
        # ``input_errors`` map every input source, documents those classes
        # instead of the default answer.
        _, has_inputs = mapped_classes(binding)
        if has_inputs and not route.validation_mapped:
            self.components.setdefault(VALIDATION_ERROR, self.validation_component())
            contract = self.app.errors.contract
            invalid = 422 if contract is None else contract.validation_status
            responses[str(invalid)] = {
                "description": "Validation error",
                "content": {"application/json": {"schema": ref(VALIDATION_ERROR)}},
            }
        return responses

    def document_answers(self, binding: Binding, responses: dict[str, Any]) -> None:
        """The statuses of ``responses=``: their bodies under the route's media
        types, their headers and descriptions; the declared status gains its
        headers and description."""
        for status, spec in binding.route.responses:
            entry = responses.setdefault(
                str(status), {"description": HTTPStatus(status).phrase}
            )
            if spec.description is not None:
                entry["description"] = spec.description
            if spec.body is not None:
                schema = self.component(spec.body)
                entry["content"] = {
                    renderer.media_type: {"schema": schema}
                    for renderer in binding.route.renderers
                }
            if spec.headers:
                entry["headers"] = {
                    name: {"description": text, "schema": {"type": "string"}}
                    for name, text in spec.headers.items()
                }

    @staticmethod
    def document_renderer_redirects(route: Route, responses: dict[str, Any]) -> None:
        """Document 3xx redirect responses from ``RedirectRenderer`` entries
        and ``on_not_acceptable``."""
        statuses: list[int] = [
            r.status for r in route.renderers if isinstance(r, RedirectRenderer)
        ]
        if route.on_not_acceptable is not None:
            statuses.append(route.on_not_acceptable.status)
        for code in statuses:
            responses.setdefault(
                str(code),
                {
                    "description": HTTPStatus(code).phrase,
                    "headers": {
                        "Location": {
                            "description": "Redirect target.",
                            "schema": {"type": "string", "format": "uri-reference"},
                        }
                    },
                },
            )

    @staticmethod
    def document_redirect_and_html(
        annotation: object, status: str, responses: dict[str, Any]
    ) -> None:
        """``Redirect`` is a ``3XX`` with a ``Location`` header and no body;
        ``HTML`` is ``text/html``. Both replace the generic success entry when
        they are the whole annotation, and sit beside it in a union."""
        arms = [arm for arm in union_arms(annotation) if arm is not type(None)]
        redirect = any(is_class_of(arm, Redirect) for arm in arms)
        html = any(is_class_of(arm, HTML) for arm in arms)
        if html:
            responses[status]["content"] = {"text/html": {"schema": {"type": "string"}}}
        if redirect:
            responses["3XX"] = {
                "description": "Redirect",
                "headers": {
                    "Location": {"schema": {"type": "string"}, "required": True}
                },
            }
        if all(is_class_of(arm, Redirect) for arm in arms) and redirect:
            del responses[status]

    def plain_content(self, binding: Binding, annotation: object) -> dict[str, Any]:
        """The bodies of the arms that are not streamed (``Stream | NoteOut``),
        under the media types of the route's renderers."""
        schemas = [
            self.annotation(arm)
            for arm in union_arms(annotation)
            if arm not in {Response, None, type(None)}
            and not is_class_of(arm, (HTML, Redirect, Answer))
            and not (isinstance(arm, type) and issubclass(arm, Streamed))
        ]
        if not schemas:
            return {}
        schema = schemas[0] if len(schemas) == 1 else {"anyOf": schemas}
        return {
            renderer.media_type: {"schema": _renderer_schema(renderer, schema)}
            for renderer in binding.route.renderers
        }

    def annotation(self, annotation: object) -> dict[str, Any]:
        """JSON schema of a handler return annotation."""
        if isinstance(annotation, type) and issubclass(annotation, Schema):
            return self.component(annotation)
        if is_union(annotation):
            return self.union_annotation(annotation)
        generic = self.generic(get_origin(annotation), get_args(annotation))
        if generic is not None:
            return generic
        return (
            {"type": "object", "additionalProperties": True}
            if annotation is JsonObject
            else dict(SCALAR_TYPES.get(annotation, {}))  # type: ignore[call-overload]
        )

    def union_annotation(self, annotation: object) -> dict[str, Any]:
        typed = [
            arm
            for arm in union_arms(annotation)
            if arm is not Response and not is_class_of(arm, (HTML, Redirect, Answer))
        ]
        if len(typed) == 1:  # ``T | Response``: a Response documents itself
            return self.annotation(typed[0])
        if not typed:  # ``HTML | Redirect``: documented by their own entries
            return {}
        raise RegistrationError(
            "bare union return annotations are unsupported; use a wrapper Schema"
        )

    def generic(self, origin: object, args: tuple[Any, ...]) -> dict[str, Any] | None:
        if origin is list and args:
            return {"type": "array", "items": self.annotation(args[0])}
        page_builders: dict[object, Callable[[object], dict[str, Any]]] = {
            Page: self.page_schema,
            OffsetPage: self.offset_page_schema,
            CursorPage: self.cursor_page_schema,
        }
        builder = page_builders.get(origin)
        if builder is not None and args:
            return builder(args[0])
        if origin is dict and len(args) == DICT_ARGS:
            return {"type": "object", "additionalProperties": self.annotation(args[1])}
        return None

    def cursor_page_schema(self, item: object) -> dict[str, Any]:
        items = self.annotation(item)
        cursor: dict[str, Any] = {"type": ["string", "null"]}
        page = {
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": items},
                "next": cursor,
                "previous": cursor,
                "page_size": {"type": "integer"},
            },
            "required": ["items", "next", "previous", "page_size"],
        }
        return self.page_component("CursorPage_", items, page)

    def offset_page_schema(self, item: object) -> dict[str, Any]:
        items = self.annotation(item)
        integer: dict[str, Any] = {"type": "integer"}
        page = {
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": items},
                "limit": integer,
                "offset": integer,
                "total": integer,
            },
            "required": ["items", "limit", "offset", "total"],
        }
        return self.page_component("OffsetPage_", items, page)

    def page_schema(self, item: object) -> dict[str, Any]:
        items = self.annotation(item)
        integer: dict[str, Any] = {"type": "integer"}
        page = {
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": items},
                "page": integer,
                "page_size": integer,
                "total": integer,
                "pages": integer,
            },
            "required": ["items", "page", "page_size", "total", "pages"],
        }
        return self.page_component("Page_", items, page)

    def page_component(
        self, prefix: str, items: dict[str, Any], page: dict[str, Any]
    ) -> dict[str, str]:
        """A page envelope named after its items (``Page_Book``, ``Page_integer``,
        ``Page_date``), suffixed when another item type took that name."""
        name = self.claim(prefix + item_label(items), page)
        self.components[name] = page
        return ref(name)

    def claim(self, name: str, owner: object) -> str:
        """A component name for ``owner``: ``name`` unless something else holds
        it, then ``name_2``... Two schemas with one name are an error."""
        known = self.owners.get(name)
        if isinstance(known, type) and isinstance(owner, type) and known is not owner:
            raise RegistrationError(f"two different schemas are both named {name!r}")
        name = unique_name(self.owners, name, owner)
        self.owners[name] = owner
        return name

    def component(self, schema: type[Schema]) -> dict[str, str]:
        name = self.schema_names.get(schema)
        if name is None:
            name = self.claim(component_name(schema), schema)
            self.schema_names[schema] = name
            self.components[name] = {}  # placeholder: breaks recursion
            # Replaces the placeholder.
            self.components[name] = self.object_schema(schema)  # NOSONAR
        return ref(name)

    def object_schema(self, schema: type[Schema]) -> dict[str, Any]:
        block_fields = python_only_fields(schema)
        if block_fields:
            raise RegistrationError(
                f"{schema.__name__} holds ui.Block fields ({', '.join(block_fields)}); "
                "JSON Schema cannot describe them"
            )
        specs = schema_fields(schema)
        result: dict[str, Any] = {
            "type": "object",
            "properties": {s.wire_name: self.field(s.ftype) for s in specs.values()},
            "additionalProperties": schema.__schema_config__.extra
            is SchemaExtra.IGNORE,
        }
        for computed in schema_computed_fields(schema).values():
            result["properties"][computed.wire_name] = self.computed(schema, computed)
        required = [s.wire_name for s in specs.values() if s.required]
        if required:
            result["required"] = required
        if schema.__schema_config__.extra is SchemaExtra.IGNORE:
            alias_pairs = [
                {"not": {"required": [spec.wire_name, spec.name]}}
                for spec in specs.values()
                if spec.alias is not None and spec.wire_name != spec.name
            ]
            if alias_pairs:
                result["allOf"] = alias_pairs
        if schema.__schema_config__.coerce is Coerce.LAX:
            result["x-hinoki-coerce"] = "lax"
        if schema.__doc__ and not generated_doc(schema):
            result["description"] = inspect.cleandoc(schema.__doc__).split("\n\n")[0]
        return result

    def computed(self, schema: type[Schema], spec: Any) -> dict[str, Any]:
        """A computed field: output only, so it is read-only and never required."""
        result = dict(self.field(spec.field_type(schema)))
        result["readOnly"] = True
        if spec.description is not None:
            result["description"] = spec.description
        if spec.examples:
            result["examples"] = list(spec.examples)
        return result

    def shape(self, ftype: FieldType) -> dict[str, Any]:
        """The JSON Schema of a field type before its constraints are added."""
        if ftype.kind == "anyof":
            return {"anyOf": [self.field(child) for child in ftype.items]}
        if ftype.item is not None or ftype.kind == "tuple":
            return self.container(ftype, ftype.item)
        if ftype.kind in {"schema", "union"}:
            return self.reference(ftype)
        return dict(KIND_SCHEMAS.get(ftype.kind, {}))

    def reference(self, ftype: FieldType) -> dict[str, Any]:
        if ftype.kind == "schema" and ftype.schema is not None:
            return self.component(ftype.schema)
        return self.union(ftype)

    def container(self, ftype: FieldType, item: FieldType | None) -> dict[str, Any]:
        """A list, set or tuple as an array; a dict as an object whose property
        names follow the key type and whose values follow the value type."""
        if item is None:
            return {
                "type": "array",
                "prefixItems": [self.field(child) for child in ftype.items],
                "items": False,
            }
        if ftype.kind == "dict" and ftype.key is not None:
            return {
                "type": "object",
                "additionalProperties": self.field(item),
                "propertyNames": self.field(ftype.key),
            }
        array: dict[str, Any] = {"type": "array", "items": self.field(item)}
        if ftype.collection in {"set", "frozenset"}:
            array["uniqueItems"] = True
        return array

    def union(self, ftype: FieldType) -> dict[str, Any]:
        variants = [(tag, self.component(schema)) for tag, schema in ftype.variants]
        return {
            "oneOf": [reference for _, reference in variants],
            "discriminator": {
                "propertyName": ftype.discriminator_wire_name,
                "mapping": {tag: reference["$ref"] for tag, reference in variants},
            },
        }

    def field(self, ftype: FieldType) -> dict[str, Any]:
        described = self.constrained(ftype)
        if ftype.kind not in NULL_MEMBERS and ftype.nullable:
            described = {"anyOf": [described, {"type": "null"}]}
        notes = {k: document_value(v) for k, v in ftype.info.notes().items()}
        return {**described, **notes}

    def constrained(self, ftype: FieldType) -> dict[str, Any]:
        base = self.shape(ftype)
        if ftype.kind == "any":
            return base
        skipped = UNDESCRIBED.get(ftype.kind, frozenset())
        for name, value in ftype.info.constraints().items():
            if name in skipped:
                continue
            if ftype.kind == "decimal" and name in DECIMAL_BOUNDS:
                # The value is a string on the wire: numeric keywords do not
                # apply to it, so the bounds are extensions holding the text.
                base[DECIMAL_BOUNDS[name]] = str(document_value(value))
                continue
            keyword = constraint_keyword(name, base)
            if keyword is not None:
                base[keyword] = constraint_value(value)
            elif name == "pattern":
                # JSON Schema patterns are unanchored; the runtime matches fully.
                base["pattern"] = f"^(?:{value})$"
        return base


def is_class_of(arm: object, kinds: type | tuple[type, ...]) -> bool:
    return isinstance(arm, type) and issubclass(arm, kinds)


def streamed_content(annotation: object) -> dict[str, Any]:
    """The response content of an action that returns a ``Stream``,
    ``EventStream`` or ``File``: the media type is known only for an event
    stream; the others document the bytes of the body."""
    arms = [
        arm
        for arm in union_arms(annotation)
        if isinstance(arm, type) and issubclass(arm, Streamed)
    ]
    if arms and all(issubclass(arm, EventStream) for arm in arms):
        return {"text/event-stream": {"schema": {"type": "string"}}}
    return {
        "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
    }


def document_value(value: object) -> object:
    """A value as the JSON it is on the wire: a tuple as a list, a ``Decimal`` as
    its text, inside lists and objects too."""
    if isinstance(value, tuple | list):
        return [document_value(item) for item in value]
    if isinstance(value, dict):
        return {key: document_value(item) for key, item in value.items()}
    return format(value, "f") if isinstance(value, Decimal) else value


def constraint_value(value: object) -> object:
    """A keyword value: a ``Decimal`` bound of a number as a number."""
    return float(value) if isinstance(value, Decimal) else document_value(value)


def constraint_keyword(name: str, schema: dict[str, Any]) -> str | None:
    fixed = CONSTRAINT_KEYWORDS[name]
    if name == "pattern":
        return None  # anchored form is added by the caller
    if fixed is not None:
        return fixed
    low, high = LENGTH_KEYWORDS[schema["type"]]
    return low if name == "min_length" else high


def filter_value_schema(item: FilterField) -> dict[str, Any]:
    schema = dict(KIND_SCHEMAS[item.kind])
    if item.choices:
        schema["enum"] = list(item.choices)
    elif item.kind == "str":
        schema["maxLength"] = MAX_TEXT_CHARS
    return schema


def query_parameter(
    name: str, schema: dict[str, Any], description: str = ""
) -> dict[str, Any]:
    found: dict[str, Any] = {
        "name": name,
        "in": "query",
        "required": False,
        "schema": schema,
    }
    if description:
        found["description"] = description
    return found


def list_parameter(
    name: str, items: dict[str, Any], description: str, limit: int
) -> dict[str, Any]:
    """A comma-separated list: ``?name=a,b``."""
    found = query_parameter(
        name,
        {"type": "array", "items": items, "minItems": 1, "maxItems": limit},
        description,
    )
    return {**found, "style": "form", "explode": False}


def field_parameters(item: FilterField) -> list[dict[str, Any]]:
    value = filter_value_schema(item)
    if item.shape == "in":
        found = [
            list_parameter(
                item.param_name,
                value,
                "Comma-separated values; any may match.",
                MAX_IN_ITEMS,
            )
        ]
    elif item.shape == "range":
        found = [
            query_parameter(item.from_name, value, "Inclusive lower bound."),
            query_parameter(item.to_name, value, "Inclusive upper bound."),
        ]
    else:
        found = [query_parameter(item.param_name, value)]
    if item.nullable:
        found.append(
            query_parameter(
                item.null_name,
                {"type": "boolean"},
                "`true` for rows without a value, `false` for rows with one.",
            )
        )
    return found


def filter_parameters(filters: type[FilterSet]) -> list[dict[str, Any]]:
    """The typed query parameters one ``FilterSet`` accepts."""
    found = [param for item in filters.fields for param in field_parameters(item)]
    if filters.search is not None:
        columns = ", ".join(filters.search.columns)
        found.append(
            query_parameter(
                "search",
                {"type": "string", "minLength": 1, "maxLength": MAX_SEARCH_CHARS},
                f"Case-insensitive text contained in any of: {columns}.",
            )
        )
    if filters.select is not None and filters.select.names:
        found.append(
            list_parameter(
                "fields",
                {"type": "string", "enum": list(filters.select.names)},
                "Comma-separated output fields; the rest of the schema is left out.",
                len(filters.select.names),
            )
        )
    if filters.ordering:
        names = [*filters.ordering, *(f"-{name}" for name in filters.ordering)]
        found.append(
            list_parameter(
                "ordering",
                {"type": "string", "enum": names},
                "Comma-separated sort keys; a leading `-` sorts descending.",
                len(filters.ordering),
            )
        )
    return found


def page_parameters(strategy: Pagination) -> list[dict[str, Any]]:
    if isinstance(strategy, CursorPagination):
        size, upper = strategy.limits
        return [
            {
                "name": "cursor",
                "in": "query",
                "required": False,
                "description": "Opaque cursor from `next` or `previous`.",
                "schema": {"type": "string", "minLength": 1, "maxLength": MAX_TOKEN},
            },
            {
                "name": "limit",
                "in": "query",
                "required": False,
                "schema": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": upper,
                    "default": size,
                },
            },
        ]
    if isinstance(strategy, LimitOffsetPagination):
        size, upper = strategy.sizes()
        clamp = strategy.on_overflow == "clamp"
        limit_schema: dict[str, Any] = {
            "type": "integer",
            "minimum": 1,
            "default": size,
        }
        if not clamp:
            limit_schema["maximum"] = MAX_NUMBER if strategy.cap_limit else upper
        offset_schema: dict[str, Any] = {"type": "integer", "minimum": 0, "default": 0}
        if not clamp:
            offset_schema["maximum"] = strategy.max_number
        return [
            {
                "name": "limit",
                "in": "query",
                "required": False,
                "schema": limit_schema,
            },
            {
                "name": "offset",
                "in": "query",
                "required": False,
                "schema": offset_schema,
            },
        ]
    clamp = strategy.on_overflow == "clamp"
    page_schema: dict[str, Any] = {"type": "integer", "minimum": 1, "default": 1}
    if not clamp:
        page_schema["maximum"] = strategy.max_number
    size_schema: dict[str, Any] = {
        "type": "integer",
        "minimum": 1,
        "default": strategy.sizes()[0],
    }
    if not clamp:
        size_schema["maximum"] = (
            MAX_NUMBER if strategy.cap_page_size else strategy.sizes()[1]
        )
    return [
        {
            "name": "page",
            "in": "query",
            "required": False,
            "schema": page_schema,
        },
        {
            "name": "page_size",
            "in": "query",
            "required": False,
            "schema": size_schema,
        },
    ]


def split_docstring(handler: object) -> tuple[str, str]:
    doc = inspect.getdoc(handler) or ""
    summary, _, rest = doc.partition("\n")
    return summary.strip(), rest.strip()


RATE_LIMIT_HEADERS: dict[str, Any] = {
    "RateLimit-Limit": {
        "description": "The quota of the route's limiter.",
        "required": False,
        "schema": {"type": "integer", "minimum": 1},
    },
    "RateLimit-Remaining": {
        "description": "Requests left before a refusal.",
        "required": False,
        "schema": {"type": "integer", "minimum": 0},
    },
    "RateLimit-Reset": {
        "description": "Seconds until the quota is whole again.",
        "required": False,
        "schema": {"type": "integer", "minimum": 0},
    },
}


def retry_after_header(group: list[type[APIError]]) -> dict[str, Any]:
    """``Retry-After`` as a required whole number of seconds on a rate-limit 429."""
    if not any(issubclass(error, TooManyRequests) for error in group):
        return {}
    return {
        "headers": {
            "Retry-After": {
                "description": "Seconds to wait before trying again.",
                "required": True,
                "schema": {"type": "integer", "minimum": 1, "maximum": MAX_RETRY_AFTER},
            }
        }
    }


def is_validation_response(response: dict[str, Any]) -> bool:
    """Whether ``response`` is the documented validation answer."""
    content = response.get("content", {}).get("application/json", {})
    return bool(content.get("schema") == ref(VALIDATION_ERROR))


def error_schema() -> dict[str, Any]:
    """The body every ``APIError`` answers with."""
    return {
        "type": "object",
        "properties": {
            "error": {"type": "string", "description": "Stable error code"},
            "message": {"type": "string"},
            "request_id": {"type": "string"},
        },
        "required": ["error", "request_id"],
    }


def details_schema() -> dict[str, Any]:
    detail = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "code": {"type": "string"},
            "message": {"type": "string"},
        },
        "required": ["path", "code", "message"],
    }
    return {"type": "array", "items": detail}


def validation_error_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "error": {"type": "string"},
            "details": details_schema(),
        },
        "required": ["error", "details"],
    }


def unique_name(taken: dict[str, Any], name: str, value: object) -> str:
    """``name``, or ``name_2``, ``name_3``... until it is free or already holds
    the same value: two distinct definitions never share a component name."""
    candidate, number = name, 2
    while candidate in taken and taken[candidate] != value:
        candidate, number = f"{name}_{number}", number + 1
    return candidate


def item_label(items: dict[str, Any]) -> str:
    """The name part of a page component: the item's ``$ref`` name, else its
    ``format`` or a plain ``type``."""
    if "$ref" in items:
        return str(items["$ref"]).rsplit("/", 1)[-1]
    kind = items.get("format", items.get("type"))
    return kind if isinstance(kind, str) else "item"
