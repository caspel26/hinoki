"""Schema objects -> Python type expressions and ``Schema`` classes (as data).

Nothing here produces source text for a whole file; ``render`` does that. This
module only decides types, constraints and names. Each function handles one
schema family so the dispatch stays flat.
"""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, cast

from hinoki import core
from hinoki.openapiimport.names import NameBook
from hinoki.openapiimport.spec import MAX_DEPTH, Spec, SpecError
from hinoki.schema import Schema
from hinoki.sourcenames import class_name, comment, literal, snake_name

MAX_TYPE_VISITS = 20_000
MAX_TYPE_TEXT = 64 * 1024 * 1024
COMPONENT = "#/components/schemas/"
IMPORTED = frozenset(
    {
        "str", "int", "float", "bool", "bytes", "list", "dict", "UUID", "datetime",
        "date", "Decimal", "Literal", "Annotated", "Field", "Schema", "Unset",
        "UNSET", "Any", "None",
    }
)  # fmt: skip
RESERVED_FIELDS = frozenset(dir(Schema)) | IMPORTED
RESERVED_CLASSES = IMPORTED
UNSUPPORTED = (
    "not", "if", "then", "else", "dependentSchemas", "dependentRequired",
    "patternProperties", "propertyNames", "unevaluatedProperties",
    "unevaluatedItems", "prefixItems", "contains", "minProperties",
    "maxProperties", "readOnly", "writeOnly", "xml", "externalDocs",
    "callbacks", "links",
)  # fmt: skip
STRING_FORMATS = {
    "uuid": ("UUID", "UUID"),
    "date-time": ("datetime", "datetime"),
    "date": ("date", "date"),
    "binary": ("bytes", ""),
}
SCALARS = {"integer": "int", "number": "float", "boolean": "bool", "string": "str"}
STRING_LIMITS = {"minLength": "min_length", "maxLength": "max_length"}
NUMBER_LIMITS = {"minimum": "ge", "maximum": "le"}
EXCLUSIVE = {
    "exclusiveMinimum": ("minimum", "ge", "gt"),
    "exclusiveMaximum": ("maximum", "le", "lt"),
}


@dataclass(slots=True)
class Typed:
    """One schema as a type: base expression, ``Field`` options, nullability."""

    base: str
    options: dict[str, str] = field(default_factory=dict)
    nullable: bool = False
    default: str | None = None
    values: tuple[str, ...] = ()  # string enum values, for the error code field
    single_literal: bool = False
    union: bool = False
    kind: str = ""  # "str", "int", ... for a scalar; "class" for a ref to a class
    cls: ClassDef | None = None

    def render(self, extra: dict[str, str] | None = None) -> str:
        options = {**self.options, **(extra or {})}
        text = self.base
        if options:
            args = ", ".join(f"{k}={v}" for k, v in options.items())
            text = f"Annotated[{text}, Field({args})]"
        return f"{text} | None" if self.nullable else text


@dataclass(slots=True)
class FieldDef:
    py: str
    wire: str
    line: str
    typed: Typed
    required: bool


@dataclass(slots=True)
class ClassDef:
    py: str
    base: str = "Schema"
    fields: list[FieldDef] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class AliasDef:
    py: str
    expr: str
    typed: Typed


Definition = ClassDef | AliasDef


def alias_ok(wire: str) -> bool:
    return (
        bool(wire)
        and not any(char in wire for char in ".[]")
        and not any(unicodedata.category(char) == "Cc" for char in wire)
    )


def pattern_ok(source: object) -> bool:
    if not isinstance(source, str):
        return False
    try:
        core.check_pattern(source)
    except ValueError:
        return False
    return True


def is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def finite(value: object) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def schema_list(node: dict[str, Any], key: str, where: str) -> list[object]:
    values = node.get(key, [])
    if not isinstance(values, list):
        raise SpecError(f"{comment(where)}: {key} must be an array")
    return values


def component_name(pointer: str | None) -> str | None:
    if pointer is None or not pointer.startswith(COMPONENT):
        return None
    rest = pointer[len(COMPONENT) :]
    if "/" in rest:
        return None
    return rest.replace("~1", "/").replace("~0", "~")


def refs_in(node: object) -> Iterable[str]:
    """Component names referenced inside ``node`` (iterative, never follows refs)."""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            ref = current.get("$ref")
            if isinstance(ref, str) and (name := component_name(ref)) is not None:
                yield name
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)


class Converter:
    def __init__(self, spec: Spec, names: NameBook, todos: list[str]) -> None:
        self.spec = spec
        self.names = names
        self.todos = todos
        self.defs: list[Definition] = []  # emission order, dependencies first
        self.components: dict[str, Definition] = {}
        self.building: set[str] = set()
        self.trail: list[str] = []
        self.prefix = ""
        self.visits_left = MAX_TYPE_VISITS
        self.type_text_left = MAX_TYPE_TEXT
        self.schemas: dict[str, Any] = {}
        raw = spec.doc.get("components", {})
        found = raw.get("schemas", {}) if isinstance(raw, dict) else {}
        self.schemas = found if isinstance(found, dict) else {}

    # -- bookkeeping -----------------------------------------------------

    def todo(self, where: str, kind: str, text: str) -> None:
        self.todos.append(f"TODO({kind}): {comment(where)}: {comment(text)}")

    def build_all(self) -> None:
        """Convert every component, dependencies first; names are allocated in
        sorted order so they do not depend on the order of the document."""
        for name in sorted(self.schemas):
            self._class_py(f"component:{name}", name)
        for name in self.order():
            self.component(name)

    def order(self) -> list[str]:
        """Postorder over the component graph, iterative; back edges are ignored."""
        done: list[str] = []
        state: dict[str, int] = {}
        for start in sorted(self.schemas):
            if start in state:
                continue
            stack = [(start, iter(sorted(set(refs_in(self.schemas[start])))))]
            state[start] = 1
            while stack:
                name, pending = stack[-1]
                for dep in pending:
                    if dep in self.schemas and dep not in state:
                        state[dep] = 1
                        deps = sorted(set(refs_in(self.schemas[dep])))
                        stack.append((dep, iter(deps)))
                        break
                else:
                    stack.pop()
                    done.append(name)
        return done

    def _class_py(self, key: str, label: str) -> str:
        return self.names.get(
            "class",
            key,
            lambda taken: class_name(label, taken, reserved=RESERVED_CLASSES),
            RESERVED_CLASSES,
        )

    def inline_scope(self) -> str:
        previous, self.prefix = self.prefix, ""
        return previous

    # -- components ------------------------------------------------------

    def component(self, name: str) -> Definition | None:
        if name in self.components:
            return self.components[name]
        if name in self.building or name not in self.schemas:
            return None
        self.building.add(name)
        previous = self.inline_scope()
        try:
            definition = self._define(name)
        finally:
            self.prefix = previous
            self.building.discard(name)
        self.components[name] = definition
        self.defs.append(definition)
        return definition

    def _define(self, name: str) -> Definition:
        node = self.spec.resolve(self.schemas[name]).node or {}
        py = self._class_py(f"component:{name}", name)
        where = f"components.schemas.{name}"
        if self.object_like(node):
            return self.build_class(py, node, where)
        typed = self.typed(node, where)
        return AliasDef(py, typed.render(), typed)

    @staticmethod
    def object_like(node: dict[str, Any]) -> bool:
        kind = node.get("type")
        if kind not in (None, "object") or node.get("enum") or "oneOf" in node:
            return False
        if "anyOf" in node or "const" in node:
            return False
        if "properties" in node or "allOf" in node:
            return True
        return kind == "object" and not isinstance(
            node.get("additionalProperties"), dict
        )

    # -- types -----------------------------------------------------------

    def visit(self) -> None:
        if self.visits_left == 0:
            raise SpecError(f"schema expansion exceeds {MAX_TYPE_VISITS} visits")
        self.visits_left -= 1

    def charge_text(self, length: int) -> None:
        self.type_text_left -= length
        if self.type_text_left < 0:
            raise SpecError(f"schema expansion exceeds {MAX_TYPE_TEXT} characters")

    def typed(self, node: object, where: str, depth: int = 0) -> Typed:
        self.visit()
        if depth > MAX_DEPTH:
            return self.fallback(where, "nesting is too deep")
        found = self.spec.resolve(node)
        if found.node is None:
            return self.fallback(where, found.problem)
        name = component_name(found.pointer)
        if name is not None:
            return self.ref(name, where)
        result = self.expand(found.node, found.pointer, where, depth)
        self.charge_text(len(result.base) + len(result.default or ""))
        for option in result.options.values():
            self.charge_text(len(option))
        return result

    def expand(
        self, node: dict[str, Any], pointer: str | None, where: str, depth: int
    ) -> Typed:
        """An inline schema, or one reached through a non-component ``$ref``."""
        if pointer is None:
            return self.dispatch(node, where, depth)
        if pointer in self.trail:
            return self.fallback(where, f"recursive $ref {pointer}")
        if len(self.trail) >= MAX_DEPTH:
            return self.fallback(where, "nesting is too deep")
        self.trail.append(pointer)
        try:
            return self.dispatch(node, where, depth)
        finally:
            self.trail.pop()

    def fallback(self, where: str, why: str) -> Typed:
        self.todo(where, "schema", f"{why}; typed as str")
        return Typed("str", kind="str")

    def ref(self, name: str, where: str) -> Typed:
        definition = self.component(name)
        if definition is None:
            return self.fallback(where, f"recursive $ref to {name}")
        if isinstance(definition, AliasDef):
            return Typed(
                self.prefix + definition.py,
                kind="alias",
                union=definition.typed.union,
            )
        return Typed(self.prefix + definition.py, kind="class", cls=definition)

    def dispatch(self, node: dict[str, Any], where: str, depth: int) -> Typed:
        unsupported = [key for key in UNSUPPORTED if key in node]
        if unsupported:
            self.todo(where, "schema", f"{', '.join(unsupported)} not supported")
        if "const" in node or "enum" in node:
            result = self.enum(node, where)
        elif "allOf" in node:
            result = self.all_of(node, where, depth)
        elif "oneOf" in node or "anyOf" in node:
            result = self.union(node, where, depth)
        else:
            result = self.by_type(node, where, depth)
        if node.get("nullable") is True:
            result.nullable = True
        return result

    def by_type(self, node: dict[str, Any], where: str, depth: int) -> Typed:
        raw = node.get("type")
        kinds = (
            [raw]
            if isinstance(raw, str)
            else list(raw)
            if isinstance(raw, list)
            else []
        )
        nullable = "null" in kinds
        kinds = [k for k in kinds if isinstance(k, str) and k != "null"]
        if not kinds:
            kinds = [self.guess(node)] if raw is None else []
        parts = [self.one_type(node, k, where, depth) for k in kinds]
        if not parts:
            parts = [Typed("None")] if nullable else [Typed("str", kind="str")]
            nullable = nullable and parts[0].base != "None"
        result = parts[0]
        if len(parts) > 1:
            result = Typed(" | ".join(dict.fromkeys(p.render() for p in parts)))
        result.nullable = result.nullable or nullable
        return result

    @staticmethod
    def guess(node: dict[str, Any]) -> str:
        if "properties" in node or "additionalProperties" in node:
            return "object"
        return "array" if "items" in node else "untyped"

    def one_type(
        self, node: dict[str, Any], kind: str, where: str, depth: int
    ) -> Typed:
        if kind == "array":
            return self.array(node, where, depth)
        if kind == "object":
            return self.obj(node, where, depth)
        if kind in SCALARS:
            return self.scalar(node, kind, where)
        self.todo(
            where,
            "schema",
            f"type {comment(str(kind))!r} is not supported; typed as str",
        )
        return Typed("str", kind="str")

    def array(self, node: dict[str, Any], where: str, depth: int) -> Typed:
        if "items" not in node:
            self.todo(where, "schema", "array without items; list[str]")
            return Typed("list[str]")
        item = self.typed(node["items"], f"{where}[]", depth + 1)
        return Typed(f"list[{item.render()}]", union=item.union)

    def obj(self, node: dict[str, Any], where: str, depth: int) -> Typed:
        extra = node.get("additionalProperties")
        if "properties" in node:
            py = self._class_py(f"inline:{where}", where)
            previous = self.inline_scope()
            try:
                definition = self.build_class(py, node, where)
            finally:
                self.prefix = previous
            self.defs.append(definition)
            return Typed(self.prefix + py, kind="class", cls=definition)
        if isinstance(extra, dict):
            value = self.typed(extra, where + "{}", depth + 1)
            return Typed(f"dict[str, {value.render()}]", union=value.union)
        self.todo(where, "schema", "free-form object; dict[str, str]")
        return Typed("dict[str, str]")

    # -- scalars ---------------------------------------------------------

    def scalar(self, node: dict[str, Any], kind: str, where: str) -> Typed:
        base = SCALARS[kind]
        if kind == "string":
            base = STRING_FORMATS.get(str(node.get("format")), (base, ""))[0]
        result = Typed(base, kind=base)
        if base == "str":
            self.string_options(node, result, where)
        elif kind in ("integer", "number"):
            self.number_options(node, result, where)
        self.default(node, result)
        return result

    def string_options(self, node: dict[str, Any], out: Typed, where: str) -> None:
        self.string_lengths(node, out, where)
        if "pattern" in node:
            if pattern_ok(node["pattern"]):
                out.options["pattern"] = literal(node["pattern"])
            else:
                self.todo(
                    where,
                    "pattern",
                    "the pattern is not supported by the Rust regex engine; dropped",
                )
        if node.get("format") == "email" and "pattern" not in out.options:
            out.options["format"] = literal("email")

    def string_lengths(self, node: dict[str, Any], out: Typed, where: str) -> None:
        lengths: dict[str, int] = {}
        for key, option in STRING_LIMITS.items():
            if key not in node:
                continue
            value = node[key]
            if type(value) is int and 0 <= value <= 2**62:
                lengths[option] = value
            else:
                self.todo(
                    where,
                    "schema",
                    f"{key} must be a non-negative integer up to 2**62; dropped",
                )
        if lengths.get("min_length", 0) > lengths.get("max_length", math.inf):
            self.todo(where, "schema", "minLength exceeds maxLength; both dropped")
            return
        out.options.update(
            (option, literal(value)) for option, value in lengths.items()
        )

    def number_options(self, node: dict[str, Any], out: Typed, where: str) -> None:
        for key, option in NUMBER_LIMITS.items():
            if finite(node.get(key)):
                out.options[option] = literal(node[key])
        for key, (bound, inclusive, exclusive) in EXCLUSIVE.items():
            self.exclusive(node, out, key, bound, inclusive, exclusive)
        step = node.get("multipleOf")
        if out.kind == "int" and type(step) is int and step > 0:
            out.options["multiple_of"] = literal(step)
        elif "multipleOf" in node:
            self.todo(
                where,
                "schema",
                "multipleOf needs an integer schema and a positive step; dropped",
            )

    @staticmethod
    def exclusive(
        node: dict[str, Any],
        out: Typed,
        key: str,
        bound: str,
        inclusive: str,
        exclusive: str,
    ) -> None:
        value = node.get(key)
        if value is True and finite(node.get(bound)):
            out.options.pop(inclusive, None)
            out.options[exclusive] = literal(node[bound])
        elif finite(value):
            out.options[exclusive] = literal(value)

    @staticmethod
    def default(node: dict[str, Any], out: Typed) -> None:
        value = node.get("default")
        matches: dict[str, type | tuple[type, ...]] = {
            "str": str,
            "int": int,
            "float": (int, float),
            "bool": bool,
        }
        wanted = matches.get(out.kind)
        if (
            wanted
            and isinstance(value, wanted)
            and (out.kind == "bool") == isinstance(value, bool)
            and (not isinstance(value, float) or finite(value))
        ):
            out.default = literal(cast("str | int | float | bool", value))

    # -- enum and composition ---------------------------------------------

    def enum(self, node: dict[str, Any], where: str) -> Typed:
        values = (
            [node["const"]] if "const" in node else schema_list(node, "enum", where)
        )
        nullable = any(v is None for v in values)
        values = [v for v in values if v is not None]
        kinds = {type(v) for v in values}
        if not values or not kinds <= {str, int, bool} or len(kinds) > 1:
            self.todo(
                where, "schema", "enum values are not one scalar type; typed from type"
            )
            result = self.by_type(
                {k: v for k, v in node.items() if k not in ("enum", "const")}, where, 0
            )
            result.nullable = result.nullable or nullable
            return result
        unique = list(dict.fromkeys(cast("list[str | int | bool]", values)))
        self.charge_text(sum(len(value) for value in unique if isinstance(value, str)))
        result = Typed(
            f"Literal[{', '.join(literal(v) for v in unique)}]",
            nullable=nullable,
            kind="literal",
            single_literal=len(unique) == 1,
        )
        result.values = tuple(v for v in unique if isinstance(v, str))
        if type(node.get("default")) is type(unique[0]) and node["default"] in unique:
            result.default = literal(node["default"])
        return result

    def all_of(self, node: dict[str, Any], where: str, depth: int) -> Typed:
        members = [
            member
            for member in schema_list(node, "allOf", where)
            if isinstance(member, dict)
        ]
        extras = {
            k for k in node if k in ("properties", "required", "additionalProperties")
        }
        if len(members) == 1 and not extras:
            return self.typed(members[0], where, depth + 1)
        py = self._class_py(f"inline:{where}", where)
        previous = self.inline_scope()
        try:
            definition = self.build_class(py, node, where)
        finally:
            self.prefix = previous
        self.defs.append(definition)
        return Typed(self.prefix + py, kind="class", cls=definition)

    def union(self, node: dict[str, Any], where: str, depth: int) -> Typed:
        key = "oneOf" if "oneOf" in node else "anyOf"
        arms: list[Typed] = []
        nullable = False
        for index, member in enumerate(schema_list(node, key, where)):
            found = self.spec.resolve(member).node
            if found is not None and found.get("type") == "null":
                self.visit()
                nullable = True
                continue
            arms.append(self.typed(member, f"{where}.{key}[{index}]", depth + 1))
        if not arms:
            return Typed("None") if nullable else Typed("str", kind="str")
        rendered = dict.fromkeys(a.render() for a in arms)
        result = arms[0] if len(arms) == 1 else Typed(" | ".join(rendered))
        result.nullable = result.nullable or nullable
        result.union = len(arms) > 1
        if len(arms) > 1:
            self.discriminate(node, arms, result, where)
        return result

    def discriminate(
        self, node: dict[str, Any], arms: list[Typed], out: Typed, where: str
    ) -> None:
        info = node.get("discriminator")
        if not isinstance(info, dict) or not isinstance(info.get("propertyName"), str):
            return
        prop: str = info["propertyName"]
        if info.get("mapping"):
            self.todo(
                where, "schema", "discriminator.mapping is not supported; ignored"
            )
        if all(
            a.cls
            and any(f.wire == prop and f.typed.single_literal for f in a.cls.fields)
            for a in arms
        ):
            out.options["discriminator"] = literal(prop)
        else:
            self.todo(
                where,
                "schema",
                f"discriminator {prop!r} needs one-value literals; dropped",
            )

    # -- classes ---------------------------------------------------------

    def build_class(self, py: str, node: dict[str, Any], where: str) -> ClassDef:
        definition = ClassDef(py)
        props: dict[str, tuple[Any, bool]] = {}
        bases: list[ClassDef] = []
        self.collect(node, where, props, bases, definition, 0)
        if len(bases) == 1 and not any(f.wire in props for f in bases[0].fields):
            definition.base = bases[0].py
            definition.fields = []
        else:
            self.copy_fields(bases, definition, where)
        for wire, (schema, required) in props.items():
            self.add_field(definition, wire, schema, required, where)
        return definition

    def copy_fields(self, bases: list[ClassDef], out: ClassDef, where: str) -> None:
        for base in bases:
            for found in base.fields:
                existing = next((f for f in out.fields if f.wire == found.wire), None)
                if existing is None:
                    out.fields.append(found)
                elif existing.typed.render() != found.typed.render():
                    self.todo(
                        where,
                        "allOf",
                        f"property {found.wire!r} has conflicting types; kept one",
                    )

    def collect(
        self,
        node: dict[str, Any],
        where: str,
        props: dict[str, tuple[Any, bool]],
        bases: list[ClassDef],
        out: ClassDef,
        depth: int,
    ) -> None:
        self.visit()
        if depth > MAX_DEPTH:
            self.todo(where, "allOf", "allOf nesting is too deep")
            return
        required = (
            {r for r in node.get("required", []) if isinstance(r, str)}
            if isinstance(node.get("required"), list)
            else set()
        )
        for member in schema_list(node, "allOf", where):
            self.collect_member(member, where, props, bases, out, depth)
        own = node.get("properties")
        if isinstance(own, dict):
            for wire, schema in own.items():
                known = props.get(wire)
                if known is not None and self.differs(known[0], schema):
                    self.todo(
                        where,
                        "allOf",
                        f"property {wire!r} has conflicting types; kept the first",
                    )
                    continue
                props.setdefault(wire, (schema, False))
        for wire in required:
            if wire in props:
                props[wire] = (props[wire][0], True)

    def differs(self, first: object, second: object) -> bool:
        return self.spec.resolve(first).node != self.spec.resolve(second).node

    def collect_member(
        self,
        member: object,
        where: str,
        props: dict[str, tuple[Any, bool]],
        bases: list[ClassDef],
        out: ClassDef,
        depth: int,
    ) -> None:
        self.visit()
        found = self.spec.resolve(member)
        name = component_name(found.pointer)
        if name is not None:
            definition = self.component(name)
            if isinstance(definition, ClassDef):
                bases.append(definition)
            else:
                self.todo(where, "allOf", f"{name} is not an object; ignored")
            return
        if found.node is None:
            self.todo(where, "allOf", found.problem + "; ignored")
            return
        self.collect(found.node, where, props, bases, out, depth + 1)

    def add_field(
        self, out: ClassDef, wire: str, schema: object, required: bool, where: str
    ) -> None:
        origin = f"{where}.{wire}"
        if not alias_ok(wire):
            self.todo(
                origin,
                "field",
                "the property name cannot be a wire alias; field omitted",
            )
            out.notes.append(
                f"TODO(field): property {comment(wire)!r} cannot be an alias; omitted"
            )
            return
        typed = self.typed(schema, origin)
        py = self.names.get(
            f"field:{out.py}",
            wire,
            lambda taken: snake_name(
                wire,
                taken,
                fallback="field",
                reserved=RESERVED_FIELDS,
                builtins=True,
            ),
            RESERVED_FIELDS,
        )
        out.fields.append(
            FieldDef(
                py, wire, self.field_line(py, wire, typed, required), typed, required
            )
        )

    @staticmethod
    def field_line(py: str, wire: str, typed: Typed, required: bool) -> str:
        extra = {"alias": literal(wire)} if py != wire else None
        annotation = typed.render(extra)
        if required:
            return f"{py}: {annotation}"
        if typed.default is not None:
            return f"{py}: {annotation} = {typed.default}"
        return f"{py}: {annotation} | Unset = UNSET"
