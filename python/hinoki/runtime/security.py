"""Response security headers and an opt-in canonical HTTPS redirect.

Header assembly and redirect URL construction delegate to Rust
(``hinoki.core.security_headers`` and ``hinoki.core.redirect_location``, backed
by ``kiso::redirect``) so Kiso and Granian share one implementation.
"""

from __future__ import annotations

from typing import Any, NamedTuple, Protocol, cast

from hinoki import core
from hinoki.runtime.requests import Scope
from hinoki.runtime.responses import Response
from hinoki.settings import (
    AppSettings,
    FrameOptions,
    SecurityHeader,
    SecuritySettings,
)

type Header = tuple[bytes, bytes]
# ``((http, https), (http, https))``: a scope's full and bare policies.
type PolicyPairs = tuple[
    tuple[list[Header], list[Header]], tuple[list[Header], list[Header]]
]

FRAME = b"x-frame-options"
REFERRER = b"referrer-policy"
NOSNIFF = b"x-content-type-options"
HSTS = b"strict-transport-security"
POLICY_HEADERS = frozenset({FRAME, REFERRER, NOSNIFF, HSTS})
# What a route with ``security_headers=False`` leaves out.
ROUTE_DROPPED = frozenset({FRAME, REFERRER})


class RouteAnswer(NamedTuple):
    """The header opt-outs of one route (``None`` elsewhere means no opt-out)
    and the exclusion of its nearest ``Mount`` (``None``: the global one)."""

    security_headers: bool
    request_id: bool
    excluded: frozenset[bytes] | None = None
    host_refusal: bool = False


def names_of(headers: tuple[SecurityHeader, ...]) -> frozenset[bytes]:
    """The wire names of ``SecurityHeader`` values."""
    return frozenset(header.value.encode("ascii") for header in headers)


class HeaderScopes:
    """Which security headers each answer carries. The nearest scope that
    names an exclusion decides what the policy for the answer's scheme leaves
    out: ``security.host_refusal_excluded_headers`` on ``400 disallowed_host``,
    else a ``security.status_exclusions`` status, else the route's ``Mount``,
    else ``security.excluded_headers``. A route with ``security_headers=False``
    also leaves out ``X-Frame-Options`` and ``Referrer-Policy``."""

    def __init__(self, settings: SecuritySettings) -> None:
        self.base = {
            secure: headers_for(settings, "https" if secure else "")
            for secure in (True, False)
        }
        self.default = names_of(settings.excluded_headers)
        status_names = names_of(settings.status_excluded_headers)
        self.statuses = dict.fromkeys(settings.status_exclusions, status_names)
        self.host_refusal: frozenset[bytes] | None = (
            names_of(settings.host_refusal_excluded_headers)
            if settings.host_refusal_excluded_headers
            else None
        )
        # At most two schemes times the subsets of four names.
        self._built: dict[tuple[bool, frozenset[bytes]], list[Header]] = {}

    def dropped(
        self,
        keeps_policy: bool,
        excluded: frozenset[bytes] | None,
        status: int | None,
        *,
        host_refusal: bool = False,
    ) -> frozenset[bytes]:
        """The names an answer leaves out."""
        if host_refusal and self.host_refusal is not None:
            scope: frozenset[bytes] | None = self.host_refusal
        else:
            scope = None if status is None else self.statuses.get(status)
        if scope is None:
            scope = self.default if excluded is None else excluded
        return scope if keeps_policy else scope | ROUTE_DROPPED

    def host_refusal_headers(self) -> tuple[list[Header], list[Header]] | None:
        """The ``(http, https)`` policy headers for ``400 disallowed_host``,
        or ``None`` when ``security.host_refusal_excluded_headers`` is empty."""
        if self.host_refusal is None:
            return None
        return (
            self.headers(False, self.host_refusal),
            self.headers(True, self.host_refusal),
        )

    def headers(self, https: bool, dropped: frozenset[bytes]) -> list[Header]:
        """The policy for a scheme without the ``dropped`` names."""
        key = (https, dropped)
        found = self._built.get(key)
        if found is None:
            found = [h for h in self.base[https] if h[0] not in dropped]
            self._built[key] = found
        return found

    def pairs(
        self, excluded: frozenset[bytes] | None, status: int | None
    ) -> PolicyPairs:
        """The full policy of a scope and the one of a route with
        ``security_headers=False``, for the server."""
        full, bare = (
            (
                self.headers(False, self.dropped(keeps, excluded, status)),
                self.headers(True, self.dropped(keeps, excluded, status)),
            )
            for keeps in (True, False)
        )
        return full, bare


class _RedirectLocationFn(Protocol):
    def __call__(self, host: str, path: bytes, query: bytes) -> bytes | None: ...


class _HeaderSafeFn(Protocol):
    def __call__(self, host: str) -> bool: ...


class _SecurityHeadersFn(Protocol):
    def __call__(
        self,
        frame_options: str,
        referrer_policy: str,
        hsts_seconds: int,
        hsts_include_subdomains: bool,
        hsts_preload: bool,
        scheme: str,
    ) -> list[tuple[bytes, bytes]]: ...


_native = cast("Any", core)
_redirect_location = cast("_RedirectLocationFn", _native.redirect_location)
_header_safe = cast("_HeaderSafeFn", _native.header_safe)
_security_headers = cast("_SecurityHeadersFn", _native.security_headers)


def headers_for(settings: SecuritySettings, scheme: str) -> list[tuple[bytes, bytes]]:
    """Return the framework-owned policy headers for one effective scheme.
    ``frame_options=None`` leaves ``X-Frame-Options`` out of every answer."""
    headers = _security_headers(
        (settings.frame_options or FrameOptions.SAMEORIGIN).value,
        settings.referrer_policy.value,
        settings.hsts_seconds,
        settings.hsts_include_subdomains,
        settings.hsts_preload,
        scheme,
    )
    if settings.frame_options is None:
        return [header for header in headers if header[0] != FRAME]
    return headers


def https_redirect(
    scope: Scope,
    request_headers: dict[str, str],
    app_settings: AppSettings | None,
) -> Response | None:
    """Build a method-preserving redirect only for known plain HTTP requests."""
    if (
        app_settings is None
        or not app_settings.security.redirect_https
        or scope.get("scheme") != "http"
    ):
        return None
    host = request_headers.get("host", "")
    raw_path = scope.get("raw_path")
    path_bytes = (
        scope.get("path", "/").encode("utf-8") if raw_path is None else raw_path
    )
    query: bytes = scope.get("query_string", b"")
    target = _redirect_location(host, path_bytes, query)
    if target is None:
        return None
    return Response(308, b"", [(b"location", target)])


def header_safe(host: str) -> bool:
    """A non-empty value of visible ASCII characters only."""
    return _header_safe(host)
