"""Small shared checks for browser request-origin signals."""

from __future__ import annotations

from hinoki import core


def same_site_origin(
    origin: str | None,
    fetch_site: str,
    host: str,
    scheme: str,
) -> bool:
    """Compare browser Origin with Host after case and default-port normalization."""
    return core.same_site_origin(origin, fetch_site, host, scheme)


def normalized_origin(origin: str) -> str:
    """``origin`` in lower case without its scheme's default port, so that two
    spellings of one origin compare equal."""
    lowered = origin.lower()
    port = ":443" if lowered.startswith("https://") else ":80"
    return lowered.removesuffix(port)
