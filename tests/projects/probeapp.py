"""One ``check_host=False`` action beside an ordinary one, for the CLI reports."""

from hinoki import Hinoki, Public, http


@http.get("/health", access=Public("probed by the load balancer"), check_host=False)
async def health() -> dict[str, str]:
    return {"status": "ok"}


@http.get("/info")
async def info() -> dict[str, str]:
    return {}


def create_app() -> Hinoki:
    return Hinoki(include=[health, info])
