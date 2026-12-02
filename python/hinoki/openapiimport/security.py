"""OpenAPI security schemes -> fail-closed provider stubs and ``Access`` policies."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from hinoki import jsontext
from hinoki.openapiimport.names import NameBook
from hinoki.openapiimport.spec import Spec
from hinoki.sourcenames import class_name, comment, literal, snake_name

PROVIDER_RESERVED = frozenset(
    {
        "Access", "AnyOf", "BaseAuth", "BearerAuth", "HeaderAuth", "Permission",
        "Caller", "Credentials", "Scope",
    }
)  # fmt: skip
PUBLIC_REASON = "declared public by the imported OpenAPI document"


@dataclass(slots=True)
class Provider:
    py: str
    kind: str  # bearer | header | stub | and
    header: str = ""
    note: str = ""
    members: tuple[str, ...] = ()


@dataclass(slots=True)
class Policy:
    py: str
    expr: str


@dataclass(slots=True)
class SecurityPlan:
    providers: dict[str, Provider] = field(default_factory=dict)  # by py name
    scopes: dict[str, str] = field(default_factory=dict)  # member name -> value
    policies: dict[str, Policy] = field(default_factory=dict)  # by py name


class SecurityBuilder:
    def __init__(self, spec: Spec, names: NameBook, todos: list[str]) -> None:
        self.names = names
        self.todos = todos
        self.spec = spec
        self.plan = SecurityPlan()
        raw = spec.doc.get("components", {})
        found = raw.get("securitySchemes", {}) if isinstance(raw, dict) else {}
        self.schemes: dict[str, Any] = found if isinstance(found, dict) else {}

    def todo(self, where: str, text: str) -> None:
        self.todos.append(f"TODO(security): {comment(where)}: {comment(text)}")

    def provider(self, scheme: str) -> Provider:
        node = self.spec.resolve(self.schemes.get(scheme)).node or {}
        py = self.names.get(
            "provider",
            scheme,
            lambda taken: class_name(
                scheme, taken, fallback="Auth", reserved=PROVIDER_RESERVED
            ),
            PROVIDER_RESERVED,
        )
        if py in self.plan.providers:
            return self.plan.providers[py]
        made = self.classify(py, scheme, node)
        self.plan.providers[py] = made
        return made

    def classify(self, py: str, scheme: str, node: dict[str, Any]) -> Provider:
        kind, where = node.get("type"), f"securitySchemes.{scheme}"
        if kind == "http" and str(node.get("scheme", "")).lower() == "bearer":
            return Provider(py, "bearer")
        if kind == "apiKey" and node.get("in") == "header":
            name = node.get("name")
            if isinstance(name, str) and name.strip():
                return Provider(py, "header", header=name)
        note = f"{comment(str(kind))} security is not implemented"
        self.todo(where, note + "; the stub fails closed")
        return Provider(py, "stub", note=note)

    def requirement(
        self, item: object, where: str
    ) -> tuple[str, tuple[str, ...]] | None:
        """One alternative as ``(provider expression, scopes)``."""
        if not isinstance(item, dict) or not item:
            self.todo(
                where, "an anonymous alternative is ignored; add Public if intended"
            )
            return None
        schemes = sorted(str(name) for name in item)
        scopes = sorted({str(s) for name in schemes for s in _scopes(item.get(name))})
        if len(schemes) == 1:
            return f"{self.provider(schemes[0]).py}()", tuple(scopes)
        self.todo(
            where, f"{len(schemes)} schemes required together; the stub fails closed"
        )
        py = self.names.get(
            "provider",
            "and:" + "+".join(schemes),
            lambda taken: class_name(
                " and ".join(schemes),
                taken,
                fallback="Auth",
                reserved=PROVIDER_RESERVED,
            ),
            PROVIDER_RESERVED,
        )
        self.plan.providers.setdefault(
            py,
            Provider(
                py, "and", note="all of: " + ", ".join(schemes), members=tuple(schemes)
            ),
        )
        return f"{py}()", tuple(scopes)

    def policy(self, requirements: object, where: str) -> str | None:
        """The ``security.<name>`` expression for a requirement list, or ``None``."""
        if not isinstance(requirements, list) or not requirements:
            return None
        found = [self.requirement(item, where) for item in requirements]
        arms = [arm for arm in found if arm is not None]
        if not arms:
            return None
        key = jsontext.dumps(requirements, sort_keys=True)
        py = self.names.get(
            "access",
            key,
            lambda taken: snake_name(
                " ".join(
                    str(k)
                    for item in requirements
                    if isinstance(item, dict)
                    for k in sorted(item)
                )
                + " access",
                taken,
                fallback="access",
            ),
        )
        if py not in self.plan.policies:
            self.plan.policies[py] = Policy(py, self.access_expr(arms))
        return f"security.{py}"

    def access_expr(self, arms: list[tuple[str, tuple[str, ...]]]) -> str:
        auth = (
            arms[0][0] if len(arms) == 1 else f"AnyOf({', '.join(a[0] for a in arms)})"
        )
        scopes = sorted({s for arm in arms for s in arm[1]})
        if not scopes:
            return f"Access(auth={auth})"
        members = [self.scope(value) for value in scopes]
        listed = ", ".join("Scope." + m for m in members)
        return f"Access(auth={auth}, permissions=[{listed}])"

    def scope(self, value: str) -> str:
        member = self.names.get(
            "scope",
            value,
            lambda taken: snake_name(
                value, {t.lower() for t in taken}, fallback="scope"
            ).upper(),
        )
        self.plan.scopes[member] = value
        return member


def _scopes(value: object) -> list[str]:
    return [s for s in value if isinstance(s, str)] if isinstance(value, list) else []


def public_expr() -> str:
    return f"Public({literal(PUBLIC_REASON)})"
