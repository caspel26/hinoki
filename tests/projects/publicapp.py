"""One public action with a reason, one protected, one bare: for the Public tests."""

from hinoki import Access, Hinoki, Public, http
from hinoki.http import Request
from hinoki.rules import Actions, RuleSet
from tests.providers import TokenAuth

editor = Access(auth=TokenAuth(), permissions=["posts:write"])


@http.get("/info", access=Public("discovery is read before sign-in"))
def info(request: Request) -> dict[str, str]:
    return {}


@http.get("/secret", access=editor)
def secret(request: Request) -> dict[str, str]:
    return {}


@http.get("/bare")
def bare(request: Request) -> dict[str, str]:
    return {}


rules = RuleSet(Actions.require_access(), Actions.require_permissions())


def create_app() -> Hinoki:
    app = Hinoki()
    app.include(info, secret, bare)
    return app
