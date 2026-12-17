# hinoki import openapi: spec sha256=8e4ef1d51b1823b34645c63b327a7548e39a3d93c1e4c73352594fc69b11ee23; do not edit, regenerated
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


class HttpBearer(BearerAuth[None]):
    def resolve_token(self, token: str) -> Caller[None] | None:
        if hmac.compare_digest(token.encode(), DEMO_TOKEN):
            return Caller(id="library-client", user=None)
        return None


http_bearer_access = Access(auth=HttpBearer())
