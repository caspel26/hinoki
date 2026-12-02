"""The intermediate model: everything the generated package contains, as data."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from hinoki import core
from hinoki.openapiimport.names import NameBook
from hinoki.openapiimport.security import (
    SecurityBuilder,
    SecurityPlan,
    public_expr,
)
from hinoki.openapiimport.spec import (
    REDIRECT,
    SUCCESS,
    Operation,
    Spec,
    SpecError,
)
from hinoki.openapiimport.typeexpr import (
    ClassDef,
    Converter,
    Definition,
)
from hinoki.scaffold import RESERVED_NAMES
from hinoki.sourcenames import class_name, comment, literal, snake_name

WRITE_METHODS = frozenset({"post", "put", "patch", "delete"})
DECORATED = frozenset({"get", "post", "put", "patch", "delete", "query"})
PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
MODULE_RESERVED = RESERVED_NAMES | {
    "errors",
    "schemas",
    "security",
    "routes",
    "http",
    "api",
}
CODE_FIELDS = ("code", "error", "error_id", "type")
PARAM_RESERVED = frozenset({"request", "query", "body", "form", "self"})
QUERY_CLASS_RESERVED = frozenset(
    {"Schema", "Field", "Unset", "UNSET", "UUID", "Literal", "Annotated"}
)
ERROR_ENUM_CAP = 200
MIN_ERROR = 400
OK = 200
NO_CONTENT = 204
MAX_STATUS = 599
DOC_LIMIT = 2000
IMPORT_NAMES = ("UUID", "date", "datetime", "Public")
DEFAULT_MODULE = "default"
JSON_TYPES = ("application/json",)
PATH_TYPES = {"uuid": "UUID"}
SCALARS = {"integer": "int", "number": "float", "boolean": "bool", "string": "str"}


@dataclass(slots=True)
class OpPlan:
    key: str
    method: str
    path: str  # as in the document
    path_out: str  # as written (parameters renamed)
    module: str
    func: str
    operation_id: str
    doc: str  # a string literal, or ""
    args: list[str] = field(default_factory=list)  # extra decorator arguments
    params: list[str] = field(default_factory=list)
    ret: str = "None"
    notes: list[str] = field(default_factory=list)  # TODO lines inside the body
    skipped: str = ""  # why the operation is emitted commented out
    statuses: list[int] = field(default_factory=list)  # numeric, from the document
    excluded: list[int] = field(default_factory=list)  # listed as TODO
    error_statuses: list[int] = field(default_factory=list)
    errors: tuple[str, ...] = ()
    renames: dict[str, str] = field(default_factory=dict)
    not_bound: list[str] = field(default_factory=list)
    has_body: bool = False
    media: list[str] = field(default_factory=list)
    needs: set[str] = field(default_factory=set)


@dataclass(slots=True)
class ErrorDef:
    py: str
    code: str
    status: int
    message: str
    todo: bool


@dataclass(slots=True)
class ErrorPlan:
    defs: list[ErrorDef] = field(default_factory=list)
    contract_body: str = ""
    code_field: str = ""
    notes: list[str] = field(default_factory=list)

    def for_status(self, status: int) -> list[str]:
        return [d.py for d in self.defs if d.status == status]


@dataclass(slots=True)
class ModulePlan:
    py: str
    tag: str | None
    access: str | None = None
    ops: list[OpPlan] = field(default_factory=list)


@dataclass(slots=True)
class Model:
    spec_sha: str
    definitions: list[Definition]
    errors: ErrorPlan
    security: SecurityPlan
    modules: dict[str, ModulePlan]
    names: NameBook
    todos: list[str]
    schema_module: str = "hinoki"  # where the generated classes import Schema from

    @property
    def ops(self) -> list[OpPlan]:
        return [op for module in self.modules.values() for op in module.ops]


def valid_route(method: str, path: str) -> bool:
    try:
        core.Router().add(method.upper(), path, 0)
    except ValueError:
        return False
    return True


def media_of(
    content: object, wanted: tuple[str, ...]
) -> tuple[str, dict[str, Any]] | None:
    if not isinstance(content, dict):
        return None
    for name in sorted(content):
        base = str(name).split(";")[0].strip().lower()
        if base in wanted or (wanted == JSON_TYPES and base.endswith("+json")):
            entry = content[name]
            return base, entry if isinstance(entry, dict) else {}
    return None


class Builder:
    def __init__(self, spec: Spec, names: NameBook, package: str) -> None:
        self.spec = spec
        self.names = names
        self.package = package
        self.todos: list[str] = []
        self.conv = Converter(spec, names, self.todos)
        self.security = SecurityBuilder(spec, names, self.todos)
        self.modules: dict[str, ModulePlan] = {}
        self.errors = ErrorPlan()
        self.seen_ids: dict[str, str] = {}
        self.root_access: str | None = None

    def todo(self, where: str, kind: str, text: str) -> None:
        self.todos.append(f"TODO({kind}): {comment(where)}: {comment(text)}")

    def snake(
        self,
        scope: str,
        original: str,
        text: str,
        fallback: str,
        reserved: frozenset[str] | set[str],
        avoid: frozenset[str] = frozenset(),
    ) -> str:
        """``reserved`` is fixed for the scope; ``avoid`` depends on the
        document and only steers new names."""
        return self.names.get(
            scope,
            original,
            lambda taken: snake_name(
                text, taken, fallback=fallback, reserved=reserved | avoid
            ),
            reserved,
        )

    # -- entry -----------------------------------------------------------

    def build(self) -> Model:
        self.conv.build_all()
        operations = self.spec.operations()
        self.allocate_modules(operations)
        self.root_access = self.security.policy(
            self.spec.doc.get("security"), "root security"
        )
        for module in self.modules.values():
            module.access = self.root_access
        self.conv.prefix = "schemas."
        plans = [self.plan(op) for op in self.order(operations)]
        self.build_errors(plans)
        for plan in plans:
            plan.errors = tuple(
                py
                for status in plan.error_statuses
                for py in self.errors.for_status(status)
            )
        return Model(
            self.spec.sha256,
            self.conv.defs,
            self.errors,
            self.security.plan,
            self.modules,
            self.names,
            sorted(set(self.todos)),
        )

    def module_tag(self, op: Operation) -> str | None:
        tags = op.node.get("tags")
        if isinstance(tags, list) and tags and isinstance(tags[0], str) and tags[0]:
            return tags[0]
        return None

    def allocate_modules(self, operations: list[Operation]) -> None:
        tags = sorted(
            {t for op in operations if (t := self.module_tag(op)) is not None}
        )
        for tag in [*tags, None]:
            if tag is None and not any(self.module_tag(o) is None for o in operations):
                continue
            original = tag if tag is not None else "<untagged>"
            py = self.snake(
                "module", original, tag or DEFAULT_MODULE, "api", MODULE_RESERVED
            )
            self.modules[py] = ModulePlan(py, tag)

    def module_for(self, op: Operation) -> ModulePlan:
        tag = self.module_tag(op)
        original = tag if tag is not None else "<untagged>"
        return self.modules[self.names.maps["module"][original]]

    def order(self, operations: list[Operation]) -> list[Operation]:
        return sorted(
            operations, key=lambda o: (self.module_for(o).py, o.path, o.method)
        )

    # -- one operation -----------------------------------------------------

    def plan(self, op: Operation) -> OpPlan:
        module = self.module_for(op)
        key = f"{op.method.upper()} {op.path}"
        original = self.operation_text(op)
        reserved = MODULE_RESERVED | {module.py, *IMPORT_NAMES, "RouteGroup", "Field"}
        func = self.snake(f"func:{module.py}", key, original, "operation", reserved)
        plan = OpPlan(key, op.method, op.path, op.path, module.py, func, "", "")
        plan.operation_id = self.operation_id(op, plan)
        plan.doc = self.docstring(op)
        self.fill(op, plan, module)
        module.ops.append(plan)
        return plan

    @staticmethod
    def operation_text(op: Operation) -> str:
        found = op.node.get("operationId")
        if isinstance(found, str) and found.strip():
            return found
        return f"{op.method} {op.path}"

    def operation_id(self, op: Operation, plan: OpPlan) -> str:
        """The id written as ``operation_id=``; Hinoki refuses a repeated one,
        so a document that repeats an id is an error, before anything is written."""
        found = op.node.get("operationId")
        if not isinstance(found, str) or not found.strip():
            found = plan.func
            plan.notes.append(
                "TODO(operation_id): the document has none; one was derived"
            )
            self.todo(
                plan.key, "operation_id", "missing operationId; derived from the path"
            )
        if found in self.seen_ids:
            raise SpecError(
                f"operationId {found[:80]!r} is used by {self.seen_ids[found]} "
                f"and {plan.key}; Hinoki needs unique ids"
            )
        self.seen_ids[found] = plan.key
        return found

    @staticmethod
    def docstring(op: Operation) -> str:
        parts = [op.node.get("summary"), op.node.get("description")]
        text = "\n\n".join(p.strip() for p in parts if isinstance(p, str) and p.strip())
        return literal(text[:DOC_LIMIT]) if text else ""

    def fill(self, op: Operation, plan: OpPlan, module: ModulePlan) -> None:
        self.parameters(op, plan)
        self.body(op, plan)
        self.responses(op, plan)
        self.access(op, plan, module)
        tags = op.node.get("tags")
        extra = [
            t
            for t in (tags[1:] if isinstance(tags, list) else [])
            if isinstance(t, str)
        ]
        if extra:
            plan.args.append("tags=(" + ", ".join(literal(t) for t in extra) + ",)")
        if op.node.get("deprecated") is True:
            plan.args.append("deprecated=True")
        if op.method in WRITE_METHODS:
            plan.args.append("atomic=True")
        if op.method not in DECORATED:
            plan.skipped = f"{op.method.upper()} has no decorator"
        elif not valid_route(op.method, plan.path_out):
            plan.skipped = "the router refuses this path"
        if plan.skipped:
            self.todo(
                plan.key, "path" if "router" in plan.skipped else "method", plan.skipped
            )

    # -- parameters --------------------------------------------------------

    def parameters(self, op: Operation, plan: OpPlan) -> None:
        by_place: dict[str, list[dict[str, Any]]] = {}
        for param in op.parameters:
            by_place.setdefault(str(param.get("in")), []).append(param)
        self.path_params(op, plan, by_place.get("path", []))
        query = by_place.get("query", [])
        if query:
            self.query_class(plan, query)
        for place in ("header", "cookie"):
            self.unbound(plan, place, by_place.get(place, []))

    def path_params(
        self, op: Operation, plan: OpPlan, declared: list[dict[str, Any]]
    ) -> None:
        types = {str(p.get("name")): p.get("schema") for p in declared}
        for name in dict.fromkeys(PLACEHOLDER.findall(op.path)):
            modules = frozenset(self.names.maps.get("module", {}).values())
            py = self.snake(
                f"param:{plan.key}", name, name, "param", PARAM_RESERVED, modules
            )
            if py != name:
                plan.renames[name] = py
            plan.params.append(f"{py}: {self.path_type(types.get(name), plan)}")
        plan.path_out = PLACEHOLDER.sub(
            lambda match: "{" + plan.renames.get(match[1], match[1]) + "}", plan.path
        )

    def path_type(self, schema: object, plan: OpPlan) -> str:
        node = self.spec.resolve(schema).node or {}
        kind = node.get("type")
        format_ = node.get("format")
        if kind == "string" and isinstance(format_, str) and format_ in PATH_TYPES:
            found = PATH_TYPES[format_]
            plan.needs.add(found)
            return found
        if (
            isinstance(kind, str)
            and kind in SCALARS
            and (kind != "string" or "format" not in node)
        ):
            return SCALARS[kind]
        if kind == "string":
            if format_ in ("date", "date-time"):
                self.todo(
                    plan.key,
                    "param",
                    "a date path parameter is typed str (no date binding)",
                )
            return "str"
        self.todo(
            plan.key, "param", "a path parameter without a scalar type is typed str"
        )
        return "str"

    def query_class(self, plan: OpPlan, params: list[dict[str, Any]]) -> None:
        key = f"query:{plan.key}"
        py = self.names.get(
            "class",
            key,
            lambda taken: class_name(
                f"{plan.func} query", taken, reserved=QUERY_CLASS_RESERVED
            ),
            QUERY_CLASS_RESERVED,
        )
        definition = ClassDef(py)
        previous, self.conv.prefix = self.conv.prefix, ""
        try:
            for param in sorted(params, key=lambda p: str(p.get("name"))):
                wire = param.get("name")
                if not isinstance(wire, str):
                    continue
                schema = self.param_schema(param)
                self.conv.add_field(
                    definition,
                    wire,
                    schema,
                    param.get("required") is True,
                    f"{plan.key} query",
                )
        finally:
            self.conv.prefix = previous
        self.conv.defs.append(definition)
        plan.params.append(f"query: http.Query[schemas.{py}]")

    def param_schema(self, param: dict[str, Any]) -> object:
        if "schema" in param:
            return param["schema"]
        content = param.get("content")
        found = media_of(content, JSON_TYPES)
        return found[1].get("schema", {}) if found else {}

    def unbound(self, plan: OpPlan, place: str, params: list[dict[str, Any]]) -> None:
        for param in sorted(params, key=lambda p: str(p.get("name"))):
            name = str(param.get("name"))
            plan.not_bound.append(f"{place}:{name}")
            accessor = "headers" if place == "header" else "cookies"
            shown = literal(name.lower() if place == "header" else name)
            plan.notes.append(
                f"TODO({place}): read request.{accessor}[{comment(shown)}]"
            )
        if params and not any(p.startswith("request:") for p in plan.params):
            plan.params.insert(0, "request: http.Request")

    # -- body ------------------------------------------------------------

    def body(self, op: Operation, plan: OpPlan) -> None:
        raw = op.node.get("requestBody")
        found = self.spec.resolve(raw).node if raw is not None else None
        if not found:
            return
        content = found.get("content")
        plan.has_body = True
        if not isinstance(content, dict) or not content:
            return
        plan.media = sorted({str(m).split(";")[0].strip().lower() for m in content})
        required = found.get("required") is True
        for wanted, wrap in (
            (JSON_TYPES, ""),
            (("application/x-www-form-urlencoded",), "http.Form"),
            (("application/xml", "text/xml"), "http.XML"),
        ):
            entry = media_of(content, wanted)
            if entry is not None:
                self.object_body(plan, entry[1].get("schema", {}), wrap, required)
                return
        entry = media_of(content, ("multipart/form-data",))
        if entry is not None:
            self.multipart(plan, entry[1].get("schema", {}))
            return
        self.raw_request(plan, f"request body of type {plan.media[0]} is not bound")

    def raw_request(self, plan: OpPlan, text: str) -> None:
        if not any(p.startswith("request:") for p in plan.params):
            plan.params.insert(0, "request: http.Request")
        plan.notes.append(f"TODO(body): {comment(text)}")
        plan.media = []
        self.todo(plan.key, "body", text)

    def object_body(
        self, plan: OpPlan, schema: object, wrap: str, required: bool
    ) -> None:
        typed = self.conv.typed(schema, f"{plan.key} request body")
        if typed.kind != "class":
            self.raw_request(
                plan, "the request body is not an object; read it from request"
            )
            return
        text = f"{wrap}[{typed.render()}]" if wrap else typed.render()
        name = "form" if wrap == "http.Form" else "body"
        plan.params.append(
            f"{name}: {text}" if required else f"{name}: {text} | None = None"
        )

    def multipart(self, plan: OpPlan, schema: object) -> None:
        node = self.spec.resolve(schema).node or {}
        raw = node.get("properties")
        props: dict[str, Any] = raw if isinstance(raw, dict) else {}
        files = [n for n, s in props.items() if self.is_binary(s)]
        text = {n: s for n, s in props.items() if n not in files}
        for name in files:
            py = self.snake(
                f"param:{plan.key}", f"file:{name}", name, "file", PARAM_RESERVED
            )
            plan.params.append(f"{py}: http.UploadedFile")
            plan.notes.append(
                f"TODO(body): multipart file field {comment(literal(name))}"
            )
        if text:
            listed = (
                [r for r in node.get("required", []) if r in text]
                if isinstance(node.get("required"), list)
                else []
            )
            synthetic = {"type": "object", "properties": text, "required": listed}
            typed = self.conv.typed(synthetic, f"{plan.key} multipart form")
            plan.params.append(f"form: http.Form[{typed.render()}]")
        if not files and not text:
            self.raw_request(plan, "multipart body without properties")

    def is_binary(self, schema: object) -> bool:
        node = self.spec.resolve(schema).node or {}
        return node.get("type") == "string" and node.get("format") == "binary"

    # -- responses ---------------------------------------------------------

    def responses(self, op: Operation, plan: OpPlan) -> None:
        raw = op.node.get("responses")
        responses = raw if isinstance(raw, dict) else {}
        codes = {str(c): self.spec.resolve(r).node or {} for c, r in responses.items()}
        numeric = sorted(int(c) for c in codes if re.fullmatch(r"[1-5]\d\d", c))
        plan.statuses = numeric
        plan.error_statuses = [c for c in numeric if c >= MIN_ERROR]
        odd = [c for c in codes if not re.fullmatch(r"[1-5]\d\d", c)]
        for code in odd:
            self.todo(plan.key, "response", f"response {comment(code)} is not modelled")
        plan.excluded = [c for c in numeric if c in REDIRECT]
        for status in plan.excluded:
            self.todo(plan.key, "response", f"response {status} is not modelled")
        successes = [c for c in numeric if c in SUCCESS]
        if successes:
            self.success(plan, successes, codes)

    def success(
        self, plan: OpPlan, successes: list[int], codes: dict[str, dict[str, Any]]
    ) -> None:
        status = successes[0]
        if status != OK:
            plan.args.insert(0, f"status={status}")
        for extra in successes[1:]:
            plan.excluded.append(extra)
            self.todo(
                plan.key, "response", f"extra success response {extra} is not modelled"
            )
        content = codes[str(status)].get("content")
        if status == NO_CONTENT:
            return
        if not content:
            self.untyped(plan, status)
            return
        found = media_of(content, JSON_TYPES)
        if found is None:
            plan.ret = "http.Response"
            plan.notes.append(
                "TODO(response): non-JSON response; build an http.Response"
            )
            self.todo(plan.key, "response", "non-JSON success response")
            return
        typed = self.conv.typed(found[1].get("schema", {}), f"{plan.key} response")
        if typed.union:
            plan.notes.append(
                "TODO(response): a bare union cannot be returned; wrap it"
            )
            self.todo(plan.key, "response", "union response is not annotated")
            plan.ret = "http.Response"
            return
        plan.ret = typed.render()

    @staticmethod
    def untyped(plan: OpPlan, status: int) -> None:
        """A 200 without a body would be documented as 204 for ``-> None``."""
        if status == OK:
            plan.ret = "http.Response"

    # -- access ----------------------------------------------------------

    def access(self, op: Operation, plan: OpPlan, module: ModulePlan) -> None:
        if "security" not in op.node:
            return
        requirements = op.node["security"]
        if requirements == []:
            plan.args.append(f"access={public_expr()}")
            plan.needs.add("Public")
            return
        expr = self.security.policy(requirements, plan.key)
        if expr is None:
            self.todo(
                plan.key, "security", "no usable security requirement; inheriting"
            )
        elif expr != module.access:
            plan.args.append(f"access={expr}")

    # -- errors ----------------------------------------------------------

    def build_errors(self, plans: list[OpPlan]) -> None:
        bodies: dict[int, dict[str, Any]] = {}
        shapes: set[str] = set()
        descriptions: dict[int, str] = {}
        for op in self.spec.operations():
            responses = op.node.get("responses")
            for code, raw in responses.items() if isinstance(responses, dict) else ():
                self.note_error(str(code), raw, bodies, shapes, descriptions)
        statuses = sorted({s for p in plans for s in p.error_statuses})
        contract = self.contract(bodies, shapes)
        values = contract[2] if contract else ()
        literal_codes = bool(values) and len(statuses) == 1
        self.define_errors(statuses, descriptions, values if literal_codes else ())
        if contract:
            self.errors.contract_body, self.errors.code_field = contract[0], contract[1]
            if values and not literal_codes:
                listed = ", ".join(values)
                self.errors.notes.append(
                    f"TODO(code): the document lists the codes: {listed}"
                )

    def define_errors(
        self, statuses: list[int], descriptions: dict[int, str], values: tuple[str, ...]
    ) -> None:
        """One class per status; one per code when a single status has a code list."""
        for status in statuses:
            message = descriptions.get(status) or f"Error {status}."
            for value in values[:ERROR_ENUM_CAP]:
                label = f"http {status} {value}"
                self.add_error(
                    status, value, message, False, f"{status}:{value}", label
                )
            if not values:
                code = f"http_{status}"
                self.add_error(
                    status, code, message, True, str(status), f"http {status}"
                )

    def note_error(
        self,
        code: str,
        raw: object,
        bodies: dict[int, dict[str, Any]],
        shapes: set[str],
        descriptions: dict[int, str],
    ) -> None:
        if not re.fullmatch(r"[45]\d\d", code):
            return
        node = self.spec.resolve(raw).node or {}
        status = int(code)
        text = node.get("description")
        if isinstance(text, str) and text.strip():
            descriptions.setdefault(status, text.strip()[:200])
        found = media_of(node.get("content"), JSON_TYPES)
        schema = found[1].get("schema") if found else None
        if schema is None:
            shapes.add("<none>")
            return
        resolved = self.spec.resolve(schema)
        shapes.add(
            resolved.pointer
            or str(sorted(resolved.node or {}))[:200] + str(resolved.node)
        )
        bodies.setdefault(status, schema)

    def contract(
        self, bodies: dict[int, dict[str, Any]], shapes: set[str]
    ) -> tuple[str, str, tuple[str, ...]] | None:
        if len(shapes) != 1 or "<none>" in shapes or not bodies:
            if bodies:
                self.errors.notes.append(
                    "TODO(contract): error bodies differ; no ErrorContract"
                )
                self.todo("errors", "contract", "error bodies differ; no ErrorContract")
            return None
        schema = bodies[min(bodies)]
        typed = self.conv.typed(schema, "error body")
        if typed.cls is None:
            return None
        for name in CODE_FIELDS:
            found = next(
                (f for f in typed.cls.fields if f.wire == name and f.required), None
            )
            if found is not None and found.typed.kind in ("str", "literal"):
                if found.typed.kind == "literal" and not found.typed.values:
                    continue
                return typed.base, name, found.typed.values
        self.errors.notes.append(
            "TODO(contract): no code field was found; no ErrorContract was generated"
        )
        self.todo(
            "errors", "contract", "no required string code field; no ErrorContract"
        )
        return None

    def add_error(
        self, status: int, code: str, message: str, todo: bool, key: str, label: str
    ) -> None:
        py = self.names.get(
            "error",
            key,
            lambda taken: class_name(label, taken, fallback="HttpError"),
        )
        self.errors.defs.append(ErrorDef(py, code, status, message, todo))


def build(spec: Spec, names: NameBook, package: str) -> Model:
    try:
        return Builder(spec, names, package).build()
    except RecursionError as error:
        raise SpecError("the document nests schemas too deeply to import") from error
