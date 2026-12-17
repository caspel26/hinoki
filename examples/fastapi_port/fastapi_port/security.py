# hinoki import openapi: spec sha256=3590c2bc8f99859299263fec7913aa61e2699b145dc2e52eb8f1b0bd39046e96; do not edit, regenerated
import hmac

from hinoki import Access
from hinoki.auth import (  # noqa: F401
    AnyOf,
    BaseAuth,
    BearerAuth,
    Caller,
    Credentials,
    HeaderAuth,
    Permission,
)

DEMO_TOKEN = b"demo-token"  # synthetic: the old application's token check goes here


class HTTPBearer(BearerAuth[None]):
    def resolve_token(self, token: str) -> Caller[None] | None:
        if hmac.compare_digest(token.encode(), DEMO_TOKEN):
            return Caller(id="pantry-client", user=None)
        return None


httpbearer_access = Access(auth=HTTPBearer())
