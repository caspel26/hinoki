"""Resolve proxy metadata only when the immediate peer is explicitly trusted.

Parsing and CIDR matching live in Rust (``hinoki.core.ProxyPolicy`` and
``hinoki.core.inbound_request_id``, backed by ``kiso``) so Kiso and Granian
share one policy implementation.
"""

from __future__ import annotations

import functools
import ipaddress
import logging
from collections.abc import Iterable, MutableMapping
from typing import Any, Protocol, cast

from hinoki import core

Scope = MutableMapping[str, Any]
Header = tuple[bytes, bytes]
ProxyNetworks = tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
MAX_FORWARDED_HOPS = 32
MAX_REQUEST_ID_BYTES = 128
# Set on the scope a trusted peer's unacceptable ``Forwarded`` header produced.
BAD_FORWARDED = "hinoki.bad_forwarded"
log = logging.getLogger("hinoki.runtime")


class NativeProxyPolicy(Protocol):
    """Compiled Rust proxy network matcher (``hinoki.core.ProxyPolicy``)."""

    def __init__(
        self,
        networks: list[str],
        forwarded_host: bool = False,
        family: str = "x-forwarded",
    ) -> None: ...
    def reads_forwarded(self) -> bool: ...
    def is_empty(self) -> bool: ...
    def trusts(self, peer: str) -> bool: ...
    def forwarded_client(self, raw: bytes, peer: str) -> str | None: ...
    def resolve(
        self, peer: str | None, headers: Iterable[tuple[bytes, bytes]]
    ) -> tuple[bool, str | None, str | None, str | None, str | None]: ...
    def trusts_forwarded_host(self) -> bool: ...
    def resolve_host(
        self, peer: str | None, headers: Iterable[tuple[bytes, bytes]]
    ) -> tuple[str | None, str | None]: ...
    def resolve_client(
        self, peer: str | None, headers: Iterable[tuple[bytes, bytes]]
    ) -> tuple[bool, str | None, str | None]: ...


class _InboundRequestId(Protocol):
    def __call__(
        self, headers: Iterable[tuple[bytes, bytes]], name: bytes
    ) -> tuple[str | None, bool]: ...


_native = cast("Any", core)
_ProxyPolicyCls = cast("type[NativeProxyPolicy]", _native.ProxyPolicy)
_inbound_request_id = cast("_InboundRequestId", _native.inbound_request_id)


def build_proxy_policy(
    networks: ProxyNetworks | Iterable[str],
    *,
    forwarded_host: bool = False,
    family: str = "x-forwarded",
) -> NativeProxyPolicy:
    """Compile trusted proxy networks once for reuse across requests.
    ``forwarded_host`` lets a trusted peer's forwarded host replace ``Host``.
    ``family`` picks the header family a trusted peer is read from:
    ``"x-forwarded"`` (``X-Forwarded-*``) or ``"forwarded"`` (RFC 7239)."""
    return _ProxyPolicyCls(
        [str(network) for network in networks], forwarded_host, family
    )


@functools.lru_cache(maxsize=32)
def _cached_policy(networks: ProxyNetworks) -> NativeProxyPolicy:
    return build_proxy_policy(networks)


def _as_policy(networks: ProxyNetworks | NativeProxyPolicy) -> NativeProxyPolicy:
    if isinstance(networks, tuple):
        return _cached_policy(networks)
    return networks


def _warn_forwarded(header: str, kind: str | None) -> None:
    if kind is not None:
        log.warning("ignored %s %s from trusted proxy", kind, header)


def _warn_client(policy: NativeProxyPolicy, kind: str | None) -> None:
    """Log an ignored ``X-Forwarded-For``; ``Forwarded`` is refused, not ignored."""
    if not policy.reads_forwarded():
        _warn_forwarded("X-Forwarded-For", kind)


def forwarded_refused(scope: Scope) -> bool:
    """Whether a trusted peer sent a ``Forwarded`` header to refuse (``400``)."""
    return bool(scope.get(BAD_FORWARDED))


def _peer_host(scope: Scope) -> str | None:
    client = scope.get("client")
    if not client or not client[0]:
        return None
    return str(client[0])


def trusted_peer(scope: Scope, networks: ProxyNetworks | NativeProxyPolicy) -> bool:
    """Whether the ASGI socket peer belongs to a configured proxy network."""
    peer = _peer_host(scope)
    if peer is None:
        return False
    return _as_policy(networks).trusts(peer)


def _with_host(headers: Iterable[tuple[bytes, bytes]], host: str) -> list[Header]:
    """The headers with ``Host`` replaced by the effective host."""
    kept = [pair for pair in headers if pair[0].lower() != b"host"]
    kept.append((b"host", host.encode("ascii")))
    return kept


def effective_scope(
    scope: Scope,
    networks: ProxyNetworks | NativeProxyPolicy,
) -> tuple[Scope, bool]:
    """Copy a scope and apply valid forwarded proto/client values from a trusted peer.

    The headers are preserved, except that a policy built with
    ``forwarded_host`` replaces ``Host`` by a trusted peer's single valid
    ``X-Forwarded-Host``: every later reader of the host (the host policy,
    the HTTPS redirect, the origin checks, ``Request.host``) then sees the
    effective host. Forwarded values are accepted only once; malformed or
    ambiguous values leave their corresponding socket value intact.
    """
    policy = _as_policy(networks)
    peer = _peer_host(scope)
    if policy.is_empty() or peer is None:
        return scope, False
    headers: Iterable[tuple[bytes, bytes]] = scope.get("headers", ())
    trusted, proto, client, proto_warn, for_warn = policy.resolve(peer, headers)
    if not trusted:
        return scope, False
    resolved: Scope = dict(scope)
    if policy.reads_forwarded() and proto_warn is not None:
        log.warning("refused invalid Forwarded from trusted proxy")
        resolved[BAD_FORWARDED] = True
        return resolved, True
    if not policy.reads_forwarded():
        _warn_forwarded("X-Forwarded-Proto", proto_warn)
        _warn_forwarded("X-Forwarded-For", for_warn)
    if proto is not None:
        resolved["scheme"] = proto
    if client is not None:
        resolved["client"] = (client, 0)
    _apply_host(resolved, policy, peer, headers)
    return resolved, True


def _apply_host(
    resolved: Scope,
    policy: NativeProxyPolicy,
    peer: str,
    headers: Iterable[tuple[bytes, bytes]],
) -> None:
    """Replace ``Host`` by the forwarded host a trusting policy accepts."""
    if not policy.trusts_forwarded_host():
        return
    host, host_warn = policy.resolve_host(peer, headers)
    if not policy.reads_forwarded():
        _warn_forwarded("X-Forwarded-Host", host_warn)
    if host is not None:
        resolved["headers"] = _with_host(headers, host)


def effective_client(
    client: tuple[str, int] | None,
    headers: Iterable[tuple[bytes, bytes]],
    networks: ProxyNetworks | NativeProxyPolicy,
) -> tuple[str, int] | None:
    """The client ``effective_scope`` would resolve for this socket peer and
    these headers, for a transport that has no scope to copy. ``None`` when a
    trusted peer sent a ``Forwarded`` header that is not acceptable."""
    policy = _as_policy(networks)
    if client is None or not client[0] or policy.is_empty():
        return client
    trusted, resolved, for_warn = policy.resolve_client(client[0], headers)
    if not trusted:
        return client
    _warn_client(policy, for_warn)
    if resolved is not None:
        return (resolved, 0)
    # An unacceptable ``Forwarded`` is refused, never attributed to the proxy.
    refused = policy.reads_forwarded() and for_warn is not None
    return None if refused else client


def trusted_client(
    peer: tuple[str, int],
    headers: Iterable[tuple[bytes, bytes]],
    networks: ProxyNetworks | NativeProxyPolicy,
) -> tuple[str, int]:
    """The forwarded client of a trusted peer, or the peer on ambiguity."""
    policy = _as_policy(networks)
    _, resolved, for_warn = policy.resolve_client(peer[0], headers)
    _warn_client(policy, for_warn)
    return peer if resolved is None else (resolved, 0)


def forwarded_client(
    raw: bytes,
    networks: ProxyNetworks | NativeProxyPolicy,
    peer: str,
) -> str | None:
    """Walk an X-Forwarded-For chain from the trusted peer toward the client."""
    return _as_policy(networks).forwarded_client(raw, peer)


def inbound_request_id_checked(
    headers: Iterable[tuple[bytes, bytes]], name: bytes
) -> tuple[str | None, bool]:
    """Single-pass request ID check returning ``(valid_id, saw_header)``."""
    return _inbound_request_id(headers, name)


def inbound_request_id(headers: Iterable[tuple[bytes, bytes]], name: str) -> str | None:
    """Accept one bounded, visible ASCII request ID; reject ambiguous values."""
    value, _ = _inbound_request_id(headers, name.encode("ascii"))
    return value
