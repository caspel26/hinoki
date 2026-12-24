"""Binding of handler signatures to request data.

Rules, checked once when a route is included (never per request):

* a parameter named in the path template is a path parameter;
* a ``Schema`` parameter is the JSON body (one per action, POST/PUT/PATCH);
* any other supported scalar is a query parameter (optional if it has a default;
  ``X | None = None`` and ``Field(...)`` constraints are accepted);
* anything else is ambiguous and rejected.

Handlers must be callable by keyword, and an ``API`` class must be
constructible without arguments.
"""

from __future__ import annotations

import collections.abc
import dataclasses
import inspect
import re
import typing
from collections.abc import Callable
from dataclasses import dataclass, field
from types import NoneType, UnionType
from uuid import UUID

from hinoki import core
from hinoki.auth import Caller, session_auth
from hinoki.errors import (
    ErrorDetail,
    InvalidBody,
    RegistrationError,
    ValidationError,
)
from hinoki.filters import FilterSet
from hinoki.handlerhints import hints_of, signature_of
from hinoki.http.request import Request
from hinoki.http.response import Response
from hinoki.http.stream import Streamed
from hinoki.modules import Resource
from hinoki.orm.model import Model
from hinoki.pagination import (
    CursorPage,
    CursorPagination,
    CursorParams,
    LimitOffsetPagination,
    OffsetPage,
    OffsetParams,
    Page,
    PageNumberPagination,
    PageParams,
    Pagination,
)
from hinoki.parsers import MultiPartParser, Parser, UploadedFile, XMLParser
from hinoki.renderers import is_default_json_renderer
from hinoki.routing import Route
from hinoki.runtime.answers import check_answers
from hinoki.runtime.deprecation import header_of
from hinoki.runtime.inputerrors import check_forbidden_reads, forbidden_problems
from hinoki.runtime.queryparams import (
    check_default,
    check_value,
    constraint_schema,
    field_marks,
    lax_converter,
    optional_arm,
    refuse_field_default,
)
from hinoki.runtime.responsecheck import (
    NO_ANNOTATION,
    SIMPLE_RESPONSE_TYPES,
    AliasError,
    Check,
    compile_response_check_arms,
    read_alias_value,
    reject_model_response,
    reject_python_only_parameters,
    union_arms,
    unwrap,
)
from hinoki.runtime.responses import BODYLESS
from hinoki.schema import Schema
from hinoki.schemaconfig import Coerce
from hinoki.sources import Deferred, TextSource

if typing.TYPE_CHECKING:
    from hinoki.runtime.rowplan import RowWireSelection

# ``{name}``, or the ``{*name}`` tail that only ``http.Static`` declares: both
# bind ``name``.
PATH_PARAM = re.compile(r"\{\*?([^{}]+)\}")
INTEGER = re.compile(r"-?[0-9]+")
DECIMAL = re.compile(r"-?[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+)?")
KEYWORD_KINDS = {
    inspect.Parameter.POSITIONAL_OR_KEYWORD,
    inspect.Parameter.KEYWORD_ONLY,
}
BODY_METHODS = {"POST", "PUT", "PATCH", "QUERY"}
EMPTY = inspect.Parameter.empty
MAX_FIELDS = 1000
MISSING = object()
OPTIONAL_UNION_ARITY = 2


def to_bool(raw: str) -> bool:
    return core.parse_bool(raw)


def to_int(raw: str) -> int:
    return core.parse_int(raw)


def to_float(raw: str) -> float:
    return core.parse_float(raw)


def to_uuid(raw: str) -> UUID:
    return core.parse_uuid(raw)


KINDS: dict[object, str] = {
    str: "str",
    int: "int",
    float: "float",
    bool: "bool",
    UUID: "uuid",
}

KINDS_BY_NAME = {kind: annotation for annotation, kind in KINDS.items()}

CONVERTERS: dict[object, Callable[[str], object]] = {
    str: str,
    int: to_int,
    float: to_float,
    bool: to_bool,
    UUID: to_uuid,
}


def parse_query(raw: bytes) -> dict[str, list[str]]:
    """Parse a query string (in Rust); malformed input raises ``InvalidBody``."""
    try:
        return core.parse_query_string(raw, MAX_FIELDS, core.lossy_query_enabled())
    except ValueError:
        raise InvalidBody("invalid_query", "malformed query string") from None


@dataclass(slots=True)
class RequestData:
    """Everything a binding may read from a request."""

    path: dict[str, str] = field(default_factory=dict)
    query: dict[str, list[str]] = field(default_factory=dict)
    body: object = MISSING
    principal: object = MISSING
    files: dict[str, list[UploadedFile]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class BodyFailure:
    """The error of reading the body, kept for a ``Deferred`` parameter."""

    error: Exception


@dataclass(frozen=True, slots=True)
class TypedBody:
    """A body parameter Rust already read and validated from the bytes."""

    value: object


def problem(
    path: str,
    code: str,
    message: str,
    *,
    expected: str | None = None,
    got: str | None = None,
    loc: tuple[str | int, ...] = (),
) -> ValidationError:
    return ValidationError(
        [ErrorDetail(path, code, message, expected=expected, got=got, loc=loc)]
    )


@dataclass(frozen=True, slots=True)
class Param:
    """One handler parameter and where its value comes from."""

    name: str
    source: str  # request data, principal, resource or pagination
    convert: Callable[[str], object] | None = None
    schema: type[Schema] | None = None
    default: object = EMPTY
    kind: str = "str"
    strategy: Pagination | None = None
    file_mode: str = ""
    text: bool = False  # a Schema read from a text source, converted before checking
    filters: type[FilterSet] | None = None
    resource_type: type[Resource] | None = None
    bound: type[Schema] | None = None  # checks the constraints of a query scalar
    lax: bool = False  # a query scalar read with ``query_coerce=Coerce.LAX``
    deferred: bool = False  # a ``Deferred[Schema]`` body the action checks itself
    defer_codes: frozenset[str] = frozenset()  # two-phase: codes deferred to value()
    tail: bool = False  # the ``{*name}`` file path of a static mount

    def extract(self, request: RequestData) -> object:
        """Value for this parameter, from the part of the request it belongs to."""
        return getattr(self, f"from_{self.source}")(request)

    def from_principal(self, request: RequestData) -> object:
        return request.principal

    def from_filters(self, request: RequestData) -> object:
        if self.filters is None:
            raise TypeError("filters parameter without a FilterSet")
        reserved = self.strategy.names if self.strategy is not None else ()
        return self.filters.parse(request.query, reserved)

    def from_page(self, request: RequestData) -> object:
        if self.strategy is None:
            raise TypeError("page parameter without a pagination strategy")
        return self.strategy.parse(request.query)

    def from_path(self, request: RequestData) -> object:
        return self.convert_text(request.path[self.name])

    def convert_text(self, raw: str) -> object:
        assert self.convert is not None  # noqa: S101 - set for path/query params
        try:
            # A static tail is only looked up in a manifest: it answers 404.
            if "\x00" in raw and not self.tail:
                raise ValueError
            return self.convert(raw)
        except ValueError:
            raise problem(
                self.name,
                "type",
                "invalid value",
                expected=self.kind,
                got="string",
                loc=(self.source, self.name),
            ) from None

    def from_query(self, request: RequestData) -> object:
        values = request.query.get(self.name)
        if values is None:
            if self.default is EMPTY:
                raise problem(
                    self.name,
                    "required",
                    "query parameter is required",
                    loc=(self.source, self.name),
                )
            return self.default
        if len(values) > 1:
            raise problem(
                self.name,
                "duplicate",
                "given more than once",
                loc=(self.source, self.name),
            )
        value = self.convert_text(values[0])
        if self.bound is None:
            return value
        # a UUID is checked from its text, as a Schema field receives it
        return check_value(
            self.bound, self.name, values[0] if self.kind == "uuid" else value
        )

    def from_body(self, request: RequestData) -> object:
        if self.deferred:
            if self.defer_codes:
                return self.checked_two_phase(request.body)
            return Deferred(lambda: self.checked_later(request.body))
        if type(request.body) is TypedBody:
            return request.body.value
        return self.checked(request.body, "body")

    def checked_two_phase(self, data: object) -> Deferred[object]:
        """Phase 1: validate structure/types eagerly; defer ``defer_codes`` to
        ``Deferred.value()`` (Phase 2)."""
        try:
            value = self.checked(data, "body")
        except ValidationError as exc:
            eager = [d for d in exc.details if d.code not in self.defer_codes]
            if eager:
                raise ValidationError(eager) from None
            later = list(exc.details)

            def _raise_deferred() -> object:
                raise ValidationError(later)

            return Deferred(_raise_deferred)
        return Deferred(lambda: value)

    def checked_later(self, data: object) -> object:
        """The body of a ``Deferred`` parameter, or what reading it raised."""
        if type(data) is BodyFailure:
            raise data.error
        return self.checked(data, "body")

    def from_queryschema(self, request: RequestData) -> object:
        query = request.query
        if self.strategy is not None:
            reserved = self.strategy.names
            query = {k: v for k, v in query.items() if k not in reserved}
        return self.checked(query, "query")

    def checked(self, data: object, source: str) -> object:
        assert self.schema is not None  # noqa: S101 - set for Schema params
        try:
            if self.text:
                return self.schema.validate_text(data)
            return self.schema.validate(data)
        except ValidationError as exc:
            prefixed = [d.under(self.name, source) for d in exc.details]
            raise ValidationError(prefixed) from None

    def from_file(self, request: RequestData) -> object:
        """Return the uploaded file value or a field-specific validation error."""
        files = request.files.get(self.name, [])
        if self.file_mode == "many":
            if not files:
                raise problem(self.name, "required", "at least one file is required")
            return files
        if not files and self.file_mode == "optional":
            return None
        if not files:
            raise problem(self.name, "required", "file is required")
        if len(files) > 1:
            raise problem(self.name, "duplicate", "given more than once")
        return files[0]


def filled_default(param: Param) -> bool:
    """Whether an omitted query parameter's default can be put back beside the
    values Rust converted: ``None`` or a value of the parameter's own type."""
    return param.default is None or type(param.default) is KINDS_BY_NAME.get(param.kind)


@dataclass(frozen=True, slots=True)
class Binding:
    route: Route
    params: tuple[Param, ...]
    takes_request: bool = True  # False: the action did not declare `Request`
    needs_body: bool = False  # a parameter binds the body; decided once in `bind`
    response_schema: type[Schema] | None = None
    response_check: Check | None = field(default=None, repr=False, compare=False)
    response_annotation: str = field(default="", repr=False, compare=False)
    row_wire: RowWireSelection | None = field(default=None, repr=False, compare=False)
    streams: bool = False  # the return annotation names Stream, EventStream or File
    # S when the return type is `list[S]`, `Page[S]`, `CursorPage[S]` or `S | None`
    narrow_schema: type[Schema] | None = None
    # any other return annotation that holds a Schema (`dict[str, S]`,
    # `tuple[S, ...]`, `list[list[S]]`, a `TypedDict`...): its native guide
    narrow_guide: core._ReturnGuide | None = None
    stream_capable: bool = False  # Response may be a stream, including FileStorage
    # The handler's resolved return hint (``hints_of(handler).get("return")``,
    # ``None`` when it has none), kept so the OpenAPI document does not resolve
    # every annotation of the handler again.
    return_hint: object = field(default=None, repr=False, compare=False)
    is_async: bool = field(init=False, repr=False, compare=False)
    native_input_names: tuple[str, ...] = field(init=False, repr=False, compare=False)
    body_param: Param | None = field(init=False, repr=False, compare=False)
    principal_name: str | None = field(init=False, repr=False, compare=False)
    default_json: bool = field(init=False, repr=False, compare=False)
    # A JSON renderer with wire options: a narrowed result stays an object view
    # for it (``dump()`` would have written its datetimes as text already).
    wire_view: bool = field(init=False, repr=False, compare=False)
    fused_check: bool = field(init=False, repr=False, compare=False)
    # the response check and the narrowing scan of a `list[S]` in one native pass
    response_scan: Callable[[object], int] | None = field(
        init=False, repr=False, compare=False
    )
    native_defaults: tuple[tuple[str, object], ...] = field(
        init=False, repr=False, compare=False
    )
    has_files: bool = field(init=False, repr=False, compare=False)
    takes_text: bool = field(init=False, repr=False, compare=False)
    needs_request: bool = field(init=False, repr=False, compare=False)
    resource_params: tuple[Param, ...] = field(init=False, repr=False, compare=False)
    session_params: tuple[Param, ...] = field(init=False, repr=False, compare=False)
    needs_session: bool = field(init=False, repr=False, compare=False)
    is_unsafe_method: bool = field(init=False, repr=False, compare=False)
    page_envelope: Callable[[object], object] | None = field(
        init=False, repr=False, compare=False
    )
    page_envelope_return: object = field(init=False, repr=False, compare=False)
    page_envelope_check: Check | None = field(init=False, repr=False, compare=False)
    page_envelope_annotation: str = field(init=False, repr=False, compare=False)
    page_envelope_schema: type[Schema] | None = field(
        init=False, repr=False, compare=False
    )
    page_envelope_guide: core._ReturnGuide | None = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Freeze handler execution shape with the request binding plan."""
        object.__setattr__(
            self, "is_async", inspect.iscoroutinefunction(self.route.handler)
        )
        object.__setattr__(
            self,
            "native_input_names",
            tuple(
                p.name for p in self.params if p.source not in {"resource", "session"}
            ),
        )
        renderers = self.route.renderers
        object.__setattr__(
            self,
            "default_json",
            len(renderers) == 1 and is_default_json_renderer(renderers[0]),
        )
        object.__setattr__(
            self,
            "wire_view",
            any(getattr(r, "wire", None) is not None for r in renderers),
        )
        object.__setattr__(
            self,
            "fused_check",
            self.default_json
            and self.response_schema is None
            and isinstance(self.response_check, core._ResponseObjectList)
            and self.route.status not in BODYLESS,
        )
        object.__setattr__(
            self,
            "response_scan",
            getattr(self.response_check, "scan", None) if self.narrow_schema else None,
        )
        principals = [p.name for p in self.params if p.source == "principal"]
        object.__setattr__(
            self, "principal_name", principals[0] if len(principals) == 1 else None
        )
        has_files = any(p.source == "file" for p in self.params)
        object.__setattr__(self, "has_files", has_files)
        object.__setattr__(
            self,
            "resource_params",
            tuple(p for p in self.params if p.source == "resource"),
        )
        object.__setattr__(
            self,
            "session_params",
            tuple(p for p in self.params if p.source == "session"),
        )
        object.__setattr__(
            self,
            "needs_session",
            bool(self.session_params) or _uses_session_auth(self.route.access),
        )
        object.__setattr__(
            self,
            "is_unsafe_method",
            self.route.method not in {"GET", "HEAD", "OPTIONS"},
        )
        (
            envelope,
            envelope_return,
            envelope_check,
            envelope_annotation,
            envelope_schema,
            envelope_guide,
        ) = page_envelope_contract(self.route)
        object.__setattr__(self, "page_envelope", envelope)
        object.__setattr__(self, "page_envelope_return", envelope_return)
        object.__setattr__(self, "page_envelope_check", envelope_check)
        object.__setattr__(self, "page_envelope_annotation", envelope_annotation)
        object.__setattr__(self, "page_envelope_schema", envelope_schema)
        object.__setattr__(self, "page_envelope_guide", envelope_guide)
        object.__setattr__(
            self,
            "takes_text",
            any(p.text and p.source == "body" for p in self.params),
        )
        # The Request object is built only for an action that can read it: it
        # asked for it, binds the body or files, or may render with a custom
        # renderer. Everything else binds from the parsed values alone.
        object.__setattr__(
            self,
            "needs_request",
            self.takes_request
            or self.needs_body
            or has_files
            or self.needs_session
            or not self.default_json
            or self.route.on_not_acceptable is not None,
        )
        bodies = [p for p in self.params if p.source == "body"]
        only_body = len(bodies) == 1 and not has_files
        object.__setattr__(self, "body_param", bodies[0] if only_body else None)
        object.__setattr__(
            self,
            "native_defaults",
            tuple(
                (p.name, p.default)
                for p in self.params
                if p.source == "query" and filled_default(p)
            ),
        )

    def complete_native_args(
        self, supplied: dict[str, object], body: tuple[str, object] | None = None
    ) -> dict[str, object]:
        """Restore omitted query defaults, and place the validated body, in
        declaration order."""
        if not self.native_defaults and body is None:
            return supplied
        defaults = dict(self.native_defaults)
        if body is not None:
            defaults[body[0]] = body[1]
        return {
            name: supplied[name] if name in supplied else defaults[name]
            for name in self.native_input_names
        }

    @property
    def owner_headers(self) -> tuple[tuple[str, str], ...]:
        """The owner's response headers, read per request: they may change
        after startup. A deprecated action adds its ``Deprecation`` header."""
        headers = tuple(getattr(self.route.owner, "response_headers", ()))
        notice = header_of(self.route.deprecated)
        return headers if notice is None else (*headers, notice)

    @property
    def query_param(self) -> Param | None:
        return next((p for p in self.params if p.source == "queryschema"), None)

    @property
    def constrains_query(self) -> bool:
        """Whether a query scalar carries ``Field(...)`` constraints."""
        return any(param.bound is not None for param in self.params)

    @property
    def requires_files(self) -> bool:
        return any(
            param.source == "file" and param.file_mode != "optional"
            for param in self.params
        )

    def collect(self, request: RequestData) -> dict[str, object]:
        """Keyword arguments for the handler; raises ``ValidationError`` with
        every problem found."""
        values: dict[str, object] = {}
        errors: list[ErrorDetail] = []
        for param in self.params:
            if param.source in {"resource", "session"}:
                continue
            try:
                values[param.name] = param.extract(request)
            except ValidationError as exc:
                errors.extend(exc.details)
        if self.route.forbidden_query:
            errors.extend(forbidden_problems(self.route, request.query))
        if errors:
            raise ValidationError(errors)
        return values


def _resolve_envelope(
    route: Route, raw_envelope: object, handler_annotation: object
) -> tuple[Callable[[object], object], object]:
    """Turn a pagination ``envelope=`` (callable, generic ``ItemsPage``, or
    concrete ``Schema`` with ``from_page``) into ``(callable, return_annotation)``."""
    if isinstance(raw_envelope, type) and issubclass(raw_envelope, Schema):
        if raw_envelope.is_generic():
            args = typing.get_args(unwrap(handler_annotation))
            if len(args) != 1:
                raise RegistrationError(
                    f"{route.name}: generic pagination envelope "
                    f"{raw_envelope.__name__} requires a Page[T] or OffsetPage[T] "
                    "return annotation"
                )
            try:
                concrete = raw_envelope.__class_getitem__(args[0])
            except TypeError as exc:
                raise RegistrationError(f"{route.name}: {exc}") from exc
        else:
            concrete = raw_envelope
        from_page = getattr(concrete, "from_page", None)
        if not callable(from_page):
            raise RegistrationError(
                f"{route.name}: envelope class {raw_envelope.__name__} must "
                "define from_page(cls, page)"
            )
        return typing.cast("Callable[[object], object]", from_page), concrete
    envelope_fn = typing.cast("Callable[[object], object]", raw_envelope)
    return envelope_fn, hints_of(envelope_fn).get("return", NO_ANNOTATION)


def page_envelope_contract(
    route: Route,
) -> tuple[
    Callable[[object], object] | None,
    object,
    Check | None,
    str,
    type[Schema] | None,
    core._ReturnGuide | None,
]:
    """Compile an optional pagination envelope's declared response contract."""
    raw_envelope = (
        getattr(route.pagination, "envelope", None)
        if route.pagination is not None
        else None
    )
    if raw_envelope is None:
        return None, NO_ANNOTATION, None, describe_annotation(NO_ANNOTATION), None, None
    handler_annotation = hints_of(route.handler).get("return", NO_ANNOTATION)
    if typing.get_origin(unwrap(handler_annotation)) not in {Page, OffsetPage}:
        raise RegistrationError(
            f"{route.name}: pagination envelopes require a direct "
            "Page[T] or OffsetPage[T] handler return annotation"
        )
    envelope, annotation = _resolve_envelope(route, raw_envelope, handler_annotation)
    check, arms = compile_response_check_arms(
        f"{route.name} pagination envelope", annotation
    )
    if type(None) in arms or Response in arms:
        raise RegistrationError(
            f"{route.name}: a pagination envelope must return a response value, "
            "not None or Response"
        )
    schema: type[Schema] | None
    guide: core._ReturnGuide | None
    if isinstance(annotation, type) and issubclass(annotation, Schema):
        schema, guide = annotation, None
    else:
        schema, guide = response_narrowing(annotation, None, arms)
    return envelope, annotation, check, describe_annotation(annotation), schema, guide


def handler_parameters(route: Route) -> list[inspect.Parameter]:
    """Every parameter after ``self``; the request is checked by ``bind``."""
    try:
        parameters = list(signature_of(route.handler).parameters.values())
    except (TypeError, ValueError) as exc:
        raise RegistrationError(
            f"{route.name}: cannot inspect signature: {exc}"
        ) from exc
    if route.owner is not None:
        parameters = parameters[1:]  # self
    for parameter in parameters:
        if parameter.kind not in KEYWORD_KINDS:
            raise RegistrationError(
                f"{route.name}: parameter {parameter.name!r} must be usable by "
                "keyword (no positional-only, *args or **kwargs)"
            )
    return parameters


def check_owner(route: Route) -> None:
    if route.owner is None:
        return
    required = [
        p.name
        for p in inspect.signature(route.owner).parameters.values()
        if p.default is EMPTY and p.kind in KEYWORD_KINDS
    ]
    if required:
        raise RegistrationError(
            f"{route.owner.__name__} is created without arguments per request; "
            f"its __init__ requires {required}"
        )


def is_principal(annotation: object) -> bool:
    return annotation is Caller or typing.get_origin(annotation) is Caller


def checked_pagination(route: Route, name: str, annotation: type) -> Pagination:
    """The route's strategy, which must be the one the parameter type needs."""
    if route.pagination is None:
        raise RegistrationError(
            f"{route.name}: {name!r} asks for {annotation.__name__} but the action "
            "has no pagination=... option"
        )
    if annotation is CursorParams:
        wanted: (
            type[PageNumberPagination]
            | type[LimitOffsetPagination]
            | type[CursorPagination]
        ) = CursorPagination
    elif annotation is OffsetParams:
        wanted = LimitOffsetPagination
    else:
        wanted = PageNumberPagination
    if not isinstance(route.pagination, wanted):
        raise RegistrationError(
            f"{route.name}: {name!r} is {annotation.__name__}, which needs "
            f"pagination={wanted.__name__}(...)"
        )
    return route.pagination


def listing_param(route: Route, name: str, annotation: object) -> Param | None:
    """The page and filter parameters of a list action."""
    if isinstance(annotation, type) and annotation in {
        PageParams,
        OffsetParams,
        CursorParams,
    }:
        return Param(name, "page", strategy=checked_pagination(route, name, annotation))
    if isinstance(annotation, type) and issubclass(annotation, FilterSet):
        return Param(name, "filters", strategy=route.pagination, filters=annotation)
    return None


def special_param(
    route: Route,
    parameter: inspect.Parameter,
    annotation: object,
) -> Param | None:
    """Parameters that are not plain request values."""
    if typing.get_origin(annotation) is Deferred:
        return deferred_param(route, parameter.name, annotation)
    session = session_param(route, parameter, annotation)
    if session is not None:
        return session
    return regular_special_param(route, parameter, annotation)


def _uses_session_auth(access: object | None) -> bool:
    auth = getattr(access, "auth", None)
    return auth is not None and session_auth(auth)


def regular_special_param(
    route: Route, parameter: inspect.Parameter, annotation: object
) -> Param | None:
    """Recognize non-session framework parameters."""
    name, where = parameter.name, route.name
    special = listing_param(route, name, annotation)
    if special is None:
        special = resource_param(route, parameter, annotation)
    if special is not None:
        return special
    if is_principal(annotation):
        if route.access is None:
            raise RegistrationError(
                f"{where}: {name!r} asks for the principal but the action has no "
                "access policy"
            )
        return Param(name, "principal")
    if isinstance(annotation, type) and issubclass(annotation, Schema):
        if name in PATH_PARAM.findall(route.path) or route.method not in BODY_METHODS:
            raise RegistrationError(
                f"{where}: schema parameter {name!r} must be a JSON body of a "
                "POST/PUT/PATCH/QUERY action, not a path or query parameter"
            )
        annotation.specs()  # unresolvable annotations fail now, not per request
        return Param(name, "body", schema=annotation)
    return None


def deferred_param(route: Route, name: str, annotation: object) -> Param:
    """``Deferred[Schema]``: the JSON body of a POST/PUT/PATCH/QUERY action,
    checked when the action asks for it."""
    (schema,) = typing.get_args(annotation)
    if (
        not (isinstance(schema, type) and issubclass(schema, Schema))
        or name in PATH_PARAM.findall(route.path)
        or route.method not in BODY_METHODS
    ):
        raise RegistrationError(
            f"{route.name}: Deferred[...] parameter {name!r} must wrap a Schema "
            "class and be the body of a POST/PUT/PATCH/QUERY action"
        )
    schema.specs()  # unresolvable annotations fail now, not per request
    defer_codes = (
        route.input_errors.defer_codes
        if route.input_errors is not None
        else frozenset()
    )
    return Param(name, "body", schema=schema, deferred=True, defer_codes=defer_codes)


def session_param(
    route: Route, parameter: inspect.Parameter, annotation: object
) -> Param | None:
    """Recognize request-scoped session parameters before generic Resources."""
    if not getattr(annotation, "__hinoki_session__", False):
        return None
    name = parameter.name
    if parameter.default is not EMPTY:
        raise RegistrationError(
            f"{route.name}: session parameter {name!r} cannot have a default"
        )
    if name in PATH_PARAM.findall(route.path):
        raise RegistrationError(
            f"{route.name}: session parameter {name!r} cannot also be a path parameter"
        )
    return Param(name, "session")


def resource_param(
    route: Route, parameter: inspect.Parameter, annotation: object
) -> Param | None:
    """Recognize a concrete worker resource and reject ambiguous declarations."""
    if not isinstance(annotation, type) or not issubclass(annotation, Resource):
        return None
    name = parameter.name
    if annotation is Resource or inspect.isabstract(annotation):
        raise RegistrationError(
            f"{route.name}: {name!r} must use a concrete Resource subclass"
        )
    if parameter.default is not EMPTY:
        raise RegistrationError(
            f"{route.name}: resource parameter {name!r} cannot have a default"
        )
    if name in PATH_PARAM.findall(route.path):
        raise RegistrationError(
            f"{route.name}: resource parameter {name!r} cannot also be a path parameter"
        )
    return Param(name, "resource", resource_type=annotation)


SOURCE_PARSERS = {
    "form": "form parsers (FormParser, MultiPartParser)",
    "xml": "XMLParser",
}


def accepts_source(source: TextSource, parser: Parser) -> bool:
    return isinstance(parser, XMLParser) if source.kind == "xml" else parser.forms


def text_body_param(
    route: Route,
    parameter: inspect.Parameter,
    annotation: object,
    source: TextSource,
) -> Param:
    """``Form[Schema]``/``XML[Schema]``: the Schema read from text, converted
    to its declared types first."""
    where, name = route.name, parameter.name
    if not (isinstance(annotation, type) and issubclass(annotation, Schema)):
        raise RegistrationError(
            f"{where}: {source.kind}[...] of {name!r} needs a Schema class"
        )
    if name in PATH_PARAM.findall(route.path):
        raise RegistrationError(
            f"{where}: {source.kind}[...] parameter {name!r} cannot be a path parameter"
        )
    annotation.specs()  # unresolvable annotations fail now, not per request
    if source.kind == "query":
        return Param(
            name,
            "queryschema",
            schema=annotation,
            text=True,
            strategy=route.pagination,
        )
    if route.method not in BODY_METHODS:
        raise RegistrationError(
            f"{where}: {source.kind}[...] parameter {name!r} must be the body of a "
            "POST/PUT/PATCH/QUERY action"
        )
    if not all(accepts_source(source, p) for p in route.parsers):
        raise RegistrationError(
            f"{where}: {source.kind}[...] parameters accept only "
            f"{SOURCE_PARSERS[source.kind]} in the action's parsers=...; omit "
            "parsers= to select the default, and use a plain Schema for JSON"
        )
    return Param(name, "body", schema=annotation, text=True)


def check_query_schema(route: Route, params: tuple[Param, ...]) -> None:
    """``Query[...]`` owns the query string (apart from disjoint pagination
    parameters): one per action, and no other scalar query parameters beside it."""
    whole = [p for p in params if p.source == "queryschema"]
    if len(whole) > 1:
        raise RegistrationError(f"{route.name}: at most one Query[...] parameter")
    if not whole:
        return
    if any(p.source == "query" for p in params):
        raise RegistrationError(
            f"{route.name}: Query[...] reads the whole query string; declare the "
            "other query values as fields of its Schema"
        )
    page_param = next((p for p in params if p.source == "page"), None)
    if page_param is None or page_param.strategy is None or whole[0].schema is None:
        return
    specs = whole[0].schema.specs()
    query_keys = set(specs) | {spec.wire_name for spec in specs.values()}
    overlap = sorted(query_keys & set(page_param.strategy.names))
    if overlap:
        raise RegistrationError(
            f"{route.name}: Query[{whole[0].schema.__name__}] conflicts with "
            f"pagination parameter(s) {overlap}; rename the conflicting field or "
            "remove it from the query schema"
        )


def check_filters(route: Route, params: tuple[Param, ...]) -> None:
    """A ``FilterSet`` reads the whole query string besides the pagination
    parameters: one per GET action, and no other query values beside it. Its
    produced names must not collide with the pagination parameters."""
    found = [p for p in params if p.source == "filters"]
    if not found:
        return
    if route.method != "GET":
        raise RegistrationError(
            f"{route.name}: a FilterSet parameter needs a GET action"
        )
    if len(found) > 1 or any(p.source in {"query", "queryschema"} for p in params):
        raise RegistrationError(
            f"{route.name}: a FilterSet reads the whole query string; declare the "
            "other query values as filters of that FilterSet"
        )
    reserved = route.pagination.names if route.pagination is not None else ()
    for param in found:
        if param.filters is not None:
            param.filters.check_reserved(reserved)


def check_body_and_files(
    route: Route, params: tuple[Param, ...], sources: dict[str, TextSource]
) -> None:
    """One body parameter at most; next to file parameters only ``Form[...]``,
    which reads the text fields of the same multipart body."""
    bodies = [p for p in params if p.source == "body"]
    if len(bodies) > 1:
        raise RegistrationError(f"{route.name}: at most one body parameter")
    if not bodies or not any(p.source == "file" for p in params):
        return
    source = sources.get(bodies[0].name)
    if source is None or source.kind != "form":
        raise RegistrationError(
            f"{route.name}: a Schema body next to file parameters must be "
            "declared Form[...]"
        )


def text_sources(route: Route) -> dict[str, TextSource]:
    """Parameters annotated with a text-source marker, by name. Annotations that
    cannot be resolved answer nothing here; ``bind`` reports them."""
    try:
        hints = hints_of(route.handler, include_extras=True)
    except (NameError, TypeError):
        return {}
    found: dict[str, TextSource] = {}
    for name, hint in hints.items():
        if typing.get_origin(hint) is typing.Annotated:
            marks = [m for m in hint.__metadata__ if isinstance(m, TextSource)]
            if marks:
                found[name] = marks[0]
    return found


def bind_constraints(route: Route, params: tuple[Param, ...]) -> tuple[Param, ...]:
    """Give each query parameter that carries a ``Field(...)`` the ``Schema``
    that enforces it. On a path parameter nothing would, so it is refused.
    ``bind`` has already resolved the annotations, so a failure here cannot
    happen."""
    scalars = {p.name for p in params if p.source in {"path", "query"}}
    try:
        written = route.handler.__annotations__
    except (
        NameError,
        TypeError,
    ):  # pragma: no cover - Python 3.14 evaluates annotations lazily
        written = {}
    if all(isinstance(written.get(name), type) for name in scalars):
        return params  # a plain class (`n: int`) cannot carry a `Field(...)`
    extras = hints_of(route.handler, include_extras=True)
    return tuple(
        constrained(route, param, extras.get(param.name))
        if param.name in scalars
        else param
        for param in params
    )


def constrained(route: Route, param: Param, hint: object) -> Param:
    marks = field_marks(hint)
    if not marks:
        return param
    if param.source == "path":
        raise RegistrationError(
            f"{route.name}: `Field(...)` on the path parameter {param.name!r} "
            "is not enforced, and its description and examples are not read "
            "either; remove it and check the value in the handler"
        )
    schema = constraint_schema(route.name, param.name, KINDS_BY_NAME[param.kind], marks)
    if param.default is not EMPTY and param.default is not None:
        check_default(route.name, schema, param.name, param.default)
    return dataclasses.replace(param, bound=schema)


def declared_source(route: Route) -> TextSource | None:
    """The text source a body action binds with ``Form[...]``/``XML[...]``, which
    decides the parsers it needs."""
    if route.method not in BODY_METHODS:
        return None
    marks = text_sources(route).values()
    return next((mark for mark in marks if mark.kind in SOURCE_PARSERS), None)


def file_parameter(
    route: Route, parameter: inspect.Parameter, annotation: object
) -> Param | None:
    """Recognize the closed set of required, optional and repeated upload types."""
    mode = file_mode(route, parameter, annotation)
    if not mode:
        return None
    check_file_parameter(route, parameter, mode)
    return Param(parameter.name, "file", default=parameter.default, file_mode=mode)


def upload_shape(annotation: object) -> str:
    """``required``, ``many`` or ``optional`` for an upload annotation, else empty."""
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if annotation is UploadedFile:
        return "required"
    if origin is list and args == (UploadedFile,):
        return "many"
    is_optional = (
        origin in {typing.Union, UnionType}
        and len(args) == OPTIONAL_UNION_ARITY
        and UploadedFile in args
        and NoneType in args
    )
    return "optional" if is_optional else ""


def file_mode(route: Route, parameter: inspect.Parameter, annotation: object) -> str:
    """The supported upload annotation shape, or empty for other parameters."""
    mode = upload_shape(annotation)
    if mode == "optional" and parameter.default is not None:
        raise RegistrationError(
            f"{route.name}: optional file parameter {parameter.name!r} "
            "must default to None"
        )
    return mode


def declares_upload(route: Route) -> bool:
    """Whether a body action binds an uploaded file, so it needs multipart.

    Unresolvable annotations answer ``False``; ``bind`` then reports them.
    """
    if route.method not in BODY_METHODS:
        return False
    parameters = handler_parameters(route)
    try:
        hints = hints_of(route.handler)
    except (NameError, TypeError):
        return False
    return any(upload_shape(hints.get(item.name)) for item in parameters)


def check_file_parameter(route: Route, parameter: inspect.Parameter, mode: str) -> None:
    """Validate route, field name, default and parser for an upload parameter."""
    if route.method not in BODY_METHODS:
        raise RegistrationError(
            f"{route.name}: file parameter {parameter.name!r} requires a "
            "POST/PUT/PATCH/QUERY action"
        )
    if parameter.name in PATH_PARAM.findall(route.path):
        raise RegistrationError(
            f"{route.name}: file parameter {parameter.name!r} cannot also be "
            "a path parameter"
        )
    if mode == "required" and parameter.default is not EMPTY:
        raise RegistrationError(
            f"{route.name}: required file parameter {parameter.name!r} cannot "
            "have a default"
        )
    if mode == "many" and parameter.default is not EMPTY:
        raise RegistrationError(
            f"{route.name}: repeated file parameter {parameter.name!r} cannot "
            "have a default"
        )
    if not any(isinstance(parser, MultiPartParser) for parser in route.parsers):
        raise RegistrationError(
            f"{route.name}: file parameters require MultiPartParser in the "
            "action's parsers=...; add it, or omit parsers= to select it "
            "automatically"
        )


def make_param(
    route: Route,
    parameter: inspect.Parameter,
    annotation: object,
    source: TextSource | None = None,
) -> Param:
    special = (
        text_body_param(route, parameter, annotation, source)
        if source is not None
        else special_param(route, parameter, annotation)
    )
    if special is not None:
        return special
    upload = file_parameter(route, parameter, annotation)
    if upload is not None:
        return upload
    return scalar_param(route, parameter, annotation)


def scalar_param(
    route: Route, parameter: inspect.Parameter, annotation: object
) -> Param:
    """A path or query value read from text: ``X``, or ``X | None = None`` for
    an optional query parameter."""
    name = parameter.name
    refuse_field_default(route.name, name, parameter.default)
    source = "path" if name in PATH_PARAM.findall(route.path) else "query"
    inner = optional_arm(annotation)
    if inner in CONVERTERS:
        check_optional(route, parameter, source)
        annotation = inner
    convert = CONVERTERS.get(annotation)
    if convert is None:
        raise RegistrationError(
            f"{route.name}: unsupported type for parameter {name!r}; a path or "
            "query parameter is str, int, float, bool or UUID (an optional query "
            f"parameter is `{name}: str | None = None`). For a list or another "
            "shape, declare a field of a `Schema` and take it as `Query[Schema]`"
        )
    lax = source == "query" and route.query_coerce is Coerce.LAX
    if lax:
        convert = lax_converter(annotation, convert)
    return Param(
        name,
        source,
        convert,
        default=parameter.default,
        kind=KINDS[annotation],
        lax=lax,
        tail=f"{{*{name}}}" in route.path,
    )


def check_optional(route: Route, parameter: inspect.Parameter, source: str) -> None:
    name = parameter.name
    if source == "path":
        raise RegistrationError(
            f"{route.name}: the path parameter {name!r} is always present; remove "
            "`| None`"
        )
    if parameter.default is EMPTY:
        raise RegistrationError(
            f"{route.name}: the optional query parameter {name!r} needs a default; "
            "add `= None`"
        )


def split_request(
    route: Route, parameters: list[inspect.Parameter], hints: dict[str, typing.Any]
) -> tuple[bool, list[inspect.Parameter]]:
    """Whether the action declares the request, and the remaining parameters.

    The request is optional: it is passed only to an action that annotates a
    parameter with ``Request``, and then it must be the first one (after
    ``self`` in an API class). Nothing else may be annotated with it, and a
    parameter called ``request`` that is not annotated is a mistake."""
    first = parameters[0] if parameters else None
    takes = first is not None and hints.get(first.name) is Request
    rest = parameters[1:] if takes else parameters
    if (
        takes
        and first is not None
        and first.kind is not inspect.Parameter.POSITIONAL_OR_KEYWORD
    ):
        raise RegistrationError(
            f"{route.name}: the request parameter must be usable by position"
        )
    for parameter in rest:
        if hints.get(parameter.name) is Request:
            raise RegistrationError(
                f"{route.name}: `{parameter.name}: Request` must be the first "
                "parameter (after `self` in an API class)"
            )
        if parameter.name == "request":  # named like the request, not annotated as it
            raise RegistrationError(
                f"{route.name}: annotate the `request` parameter with `Request`, "
                "or remove it: the request is optional and passed only when declared"
            )
    return takes, rest


def describe_annotation(annotation: object) -> str:
    """The return annotation as written, for error messages."""
    if annotation is NO_ANNOTATION:
        return "(none)"
    return getattr(annotation, "__name__", None) or str(annotation)


def bind(route: Route) -> Binding:
    try:
        return bind_checked(route)
    except AliasError as exc:
        # a PEP 695 alias in an annotation that cannot be resolved
        raise RegistrationError(f"{route.name}: {exc}") from exc


def bind_checked(route: Route) -> Binding:
    parameters = handler_parameters(route)
    check_owner(route)
    try:
        hints = hints_of(route.handler)
    except (NameError, TypeError) as exc:
        raise RegistrationError(
            f"{route.name}: cannot resolve annotations: {exc}"
        ) from exc
    takes_request, parameters = split_request(route, parameters, hints)
    names = {p.name for p in parameters}
    missing = set(PATH_PARAM.findall(route.path)) - names
    if missing:
        raise RegistrationError(
            f"{route.name}: path parameters not accepted by the handler: "
            f"{sorted(missing)}"
        )
    sources = text_sources(route)
    params = tuple(
        make_param(route, p, hints.get(p.name), sources.get(p.name)) for p in parameters
    )
    resource_types = [p.resource_type for p in params if p.source == "resource"]
    if len(resource_types) != len(set(resource_types)):
        raise RegistrationError(
            f"{route.name}: a Resource type may be requested only once per handler"
        )
    if sum(p.source == "session" for p in params) > 1:
        raise RegistrationError(
            f"{route.name}: a handler may request Session only once"
        )
    if route.pagination is not None and not any(p.source == "page" for p in params):
        raise RegistrationError(
            f"{route.name}: pagination=... needs a PageParams or CursorParams parameter"
        )
    params = bind_constraints(route, params)
    check_query_schema(route, params)
    check_filters(route, params)
    check_forbidden_reads(route, params)
    check_body_and_files(route, params, sources)
    needs_body = any(p.source in {"body", "file"} for p in params)
    response = hints.get("return")
    reject_model_response(route.name, response)
    reject_python_only_parameters(route.name, hints)
    streams, stream_capable = check_streaming(route, response)
    response_schema = (
        response
        if isinstance(response, type)
        and issubclass(response, Schema)
        and response is not Schema
        else None
    )
    if route.validate_response:
        response_check, response_arms = compile_response_check_arms(
            route.name, hints.get("return", NO_ANNOTATION)
        )
    else:
        response_check, response_arms = None, None
    narrow_schema, narrow_guide = response_narrowing(
        response, response_schema, response_arms
    )
    check_answers(route, response)
    return Binding(
        route,
        params,
        takes_request,
        needs_body,
        response_schema,
        response_check,
        describe_annotation(hints.get("return", NO_ANNOTATION)),
        streams=streams,
        stream_capable=stream_capable,
        return_hint=response,
        narrow_schema=narrow_schema,
        narrow_guide=narrow_guide,
    )


def is_plain_return(annotation: object) -> bool:
    """Whether ``annotation`` is a plain scalar, container class, ``Response``,
    ``Model``, ``None`` or ``Any``/``object`` that can hold no ``Schema``."""
    return (
        annotation is None
        or annotation is typing.Any
        or annotation is object
        or (
            isinstance(annotation, type)
            and (annotation in SIMPLE_RESPONSE_TYPES or issubclass(annotation, Model))
        )
    )


def response_narrowing(
    annotation: object,
    response_schema: type[Schema] | None,
    arms: list[object] | None = None,
) -> tuple[type[Schema] | None, core._ReturnGuide | None]:
    """How a result is narrowed to the return annotation: the Schema of a
    ``list[S]``, page or optional shape, else the guide of any other shape that
    holds a Schema (``None`` for both when there is nothing to do per request)."""
    if response_schema is not None or is_plain_return(annotation):
        return None, None
    narrow_schema = collection_narrow_schema(annotation, arms)
    if narrow_schema is not None:
        return narrow_schema, None
    spec = guide_spec(annotation, arms=arms)
    return None, None if spec is None else core._ReturnGuide(spec)


def collection_narrow_schema(
    annotation: object, arms: list[object] | None = None
) -> type[Schema] | None:
    """The Schema ``S`` that a result is narrowed to when the return annotation is
    ``list[S]``, ``Page[S]``, ``CursorPage[S]`` or ``S | None``; ``None`` for any
    other annotation (a bare ``S`` is ``response_schema``)."""
    resolved = union_arms(annotation) if arms is None else arms
    non_none = [arm for arm in resolved if arm is not NoneType]
    if len(non_none) != 1:
        return None
    arm = non_none[0]
    if typing.get_origin(arm) not in {list, Page, OffsetPage, CursorPage}:
        return arm if is_schema(arm) and arm is not unwrap(annotation) else None
    args = typing.get_args(arm)
    item = unwrap(args[0]) if len(args) == 1 else None
    return item if is_schema(item) else None


Spec = tuple[str, typing.Any]


SEQUENCE_ORIGINS = frozenset(
    {
        list,
        collections.abc.Sequence,
        collections.abc.MutableSequence,
        collections.abc.Collection,
        collections.abc.Iterable,
        collections.abc.Set,
        collections.abc.MutableSet,
        set,
        frozenset,
    }
)
MAPPING_ORIGINS = frozenset(
    {dict, collections.abc.Mapping, collections.abc.MutableMapping}
)
Visiting = tuple[object, ...]


def guide_spec(
    annotation: object,
    visiting: Visiting = (),
    arms: list[object] | None = None,
    recursive: set[object] | None = None,
) -> Spec | None:
    """The nested spec of ``core._ReturnGuide`` for the Schema positions of an
    annotation: ``S``, unions of them, ``list``, ``tuple``, ``dict[str, ...]``,
    ``set`` and ``frozenset``, their abstract forms (``Sequence``, ``Iterable``,
    ``Set``, ``Mapping``), a PEP 695
    alias of any of these and ``TypedDict`` containers; ``None`` when it holds
    none. A ``Page``, a dataclass or an ``Any`` position is not narrowed.
    ``visiting`` holds the aliases and ``TypedDict`` classes on the current path."""
    alias = alias_of(annotation)
    if alias is not None:
        if back_reference(alias, visiting, recursive):
            return None
        visiting = (*visiting, alias)
    classes: list[type[Schema]] = []
    others: list[Spec] = []
    for arm in union_arms(annotation) if arms is None else arms:
        if is_schema(arm):
            classes.append(arm)
        elif (spec := container_spec(arm, visiting, recursive)) is not None:
            others.append(spec)
    members: list[Spec] = ([("schema", classes)] if classes else []) + others
    if not members:
        return None
    if alias is not None and refers_to_itself(alias):
        raise AliasError(
            f"the recursive type alias {getattr(alias, '__name__', alias)} holds a "
            "Schema and cannot be narrowed; use a non-recursive type, or return "
            "only the declared class"
        )
    return members[0] if len(members) == 1 else ("union", members)


def refers_to_itself(alias: object) -> bool:
    """Whether the value of a PEP 695 alias reaches the alias again, through its
    arguments or through the value of another alias."""
    seen: set[int] = set()
    pending: list[object] = [
        read_alias_value(alias)
        if isinstance(alias, typing.TypeAliasType)
        else getattr(alias, "__value__", None)
    ]
    while pending:
        item = pending.pop()
        origin = typing.get_origin(item)
        named = origin if isinstance(origin, typing.TypeAliasType) else item
        if named is alias:
            return True
        if isinstance(named, typing.TypeAliasType):
            if id(named) in seen:
                continue
            seen.add(id(named))
            pending.append(read_alias_value(named))
        pending.extend(typing.get_args(item))
    return False


def alias_of(annotation: object) -> object | None:
    """The PEP 695 alias an annotation names, bare or subscripted: the key of a
    back-reference (``Tree[T]`` inside ``type Tree[T] = list[Tree[T]] | T``)."""
    origin = typing.get_origin(annotation)
    if isinstance(origin, typing.TypeAliasType):
        return origin
    return annotation if isinstance(annotation, typing.TypeAliasType) else None


def container_spec(
    arm: object, visiting: Visiting, recursive: set[object] | None
) -> Spec | None:
    if typing.is_typeddict(arm):
        return typeddict_spec(arm, visiting, recursive)
    args = typing.get_args(arm)
    origin = typing.get_origin(arm)
    if origin in MAPPING_ORIGINS and args:
        return wrapped("map", guide_spec(args[-1], visiting, recursive=recursive))
    if args and (origin in SEQUENCE_ORIGINS or origin is tuple):
        return sequence_spec(origin, args, visiting, recursive)
    return None


def sequence_spec(
    origin: object,
    args: tuple[object, ...],
    visiting: Visiting,
    recursive: set[object] | None,
) -> Spec | None:
    if origin is not tuple or args[1:] == (Ellipsis,):
        return wrapped("seq", guide_spec(args[0], visiting, recursive=recursive))
    specs = [guide_spec(item, visiting, recursive=recursive) for item in args]
    return ("tuple", specs) if any(specs) else None


def wrapped(kind: str, inner: Spec | None) -> Spec | None:
    return None if inner is None else (kind, inner)


def back_reference(
    annotation: object, visiting: Visiting, recursive: set[object] | None
) -> bool:
    """Record the members of a type cycle without marking its outer containers."""
    for index, ancestor in enumerate(visiting):
        if annotation is ancestor:
            if recursive is not None:
                recursive.update(visiting[index:])
            return True
    return False


def typeddict_spec(
    arm: object, visiting: Visiting, recursive: set[object] | None
) -> Spec | None:
    cycles: set[object] = set() if recursive is None else recursive
    if back_reference(arm, visiting, cycles):
        return None
    inside = (*visiting, arm)
    found = [
        (key, spec)
        for key, hint in typeddict_hints(arm).items()
        if (spec := guide_spec(hint, inside, recursive=cycles))
    ]
    if found and arm in cycles:
        raise AliasError(
            f"the recursive TypedDict {getattr(arm, '__name__', arm)} holds a "
            "Schema and cannot be narrowed; use a Schema for the recursive structure"
        )
    return ("keyed", found) if found else None


def typeddict_hints(arm: object) -> dict[str, object]:
    try:
        return typing.get_type_hints(arm)
    except NameError as exc:  # left whole it would be written with every key
        keys = [
            key
            for key, hint in getattr(arm, "__annotations__", {}).items()
            if str(exc.name) in str(getattr(hint, "__forward_arg__", hint))
        ]
        raise AliasError(
            f"the TypedDict {getattr(arm, '__name__', arm)} cannot be narrowed: "
            f"the annotation of key {', '.join(map(repr, keys)) or '(unknown)'} "
            f"does not resolve ({exc}); import the name outside TYPE_CHECKING "
            "or return a type whose annotations all resolve"
        ) from exc


def is_schema(candidate: object) -> typing.TypeGuard[type[Schema]]:
    return (
        isinstance(candidate, type)
        and issubclass(candidate, Schema)
        and candidate is not Schema
    )


def check_streaming(route: Route, annotation: object) -> tuple[bool, bool]:
    """Whether the action streams (its annotation names ``Stream``,
    ``EventStream`` or ``File``); ``RegistrationError`` for a declaration that
    cannot work with a stream."""
    handler = route.handler
    if inspect.isasyncgenfunction(handler) or inspect.isgeneratorfunction(handler):
        raise RegistrationError(
            f"{route.name}: a generator function cannot be the handler; "
            "return Stream(...) or EventStream(...) built from the generator, "
            "and annotate the action with it"
        )
    arms = union_arms(annotation)
    streams = any(isinstance(arm, type) and issubclass(arm, Streamed) for arm in arms)
    stream_capable = Response in arms or any(
        isinstance(arm, type) and issubclass(arm, Streamed) for arm in arms
    )
    if streams and route.atomic:
        raise RegistrationError(
            f"{route.name}: atomic=True cannot be combined with a streamed "
            "response; the transaction would stay open for the whole stream"
        )
    if streams and route.idempotent is not None:
        raise RegistrationError(
            f"{route.name}: idempotent= cannot be combined with a streamed response"
        )
    if streams and route.status in BODYLESS:
        raise RegistrationError(
            f"{route.name}: status {route.status} cannot have a body"
        )
    return streams, stream_capable
