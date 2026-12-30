"""Password hashing (Argon2id), JWT authentication and random tokens, in Rust.

* ``PasswordHasher``: Argon2id with PHC strings, run on a small bounded thread
  pool with the GIL released, so hashing never stalls the event loop.
* ``JWTAuth``: a bearer-token provider that verifies compact JWTs against keys
  *you* configure; the token's ``alg`` is compared with the key's algorithm and
  never chooses it. ``HS256/384/512``, ``EdDSA`` (Ed25519), ``RS256`` and
  ``ES256``.
* ``JWKSSource`` and ``JWKSCache``: keys read from JWKS endpoints you name,
  cached with bounded refreshing.
* ``random_token``: URL-safe text from the operating system's CSPRNG.
* ``KeyRing``, ``hmac_sign``/``hmac_verify`` and ``totp_code``/``totp_verify``:
  encryption with rotating keys, HMAC and one-time codes (``hinoki.keyring``).

Secrets come from your settings or environment; nothing here has defaults for
keys. Failure reasons are logged at debug level (never with the token) and never
reach the client, who only sees 401 ``Invalid credentials``.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import inspect
import logging
import math
import re
import threading
import time
import types
import weakref
from abc import abstractmethod
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from typing import Any, ClassVar, Self, TypedDict, Unpack, cast

from hinoki import core
from hinoki.auth import BearerAuth, Caller, Credentials
from hinoki.blocking import call_hook, is_coroutine_hook
from hinoki.errors import APIError, Unauthorized
from hinoki.fields import Secret, secret_bytes
from hinoki.http.clients import HTTPClient, Retry, Timeouts
from hinoki.keyring import (
    KeyRing,
    KeyRingError,
    aead_decrypt,
    aead_encrypt,
    hmac_sign,
    hmac_verify,
    totp_code,
    totp_secret,
    totp_verify,
)

__all__ = [
    "ClaimsJWTAuth",
    "HashingBusy",
    "JWKSCache",
    "JWKSSource",
    "JWTAuth",
    "JWTKey",
    "KeyRing",
    "KeyRingError",
    "KeySet",
    "KeysUnavailable",
    "PasswordHasher",
    "UnverifiedToken",
    "aead_decrypt",
    "aead_encrypt",
    "hmac_sign",
    "hmac_verify",
    "random_token",
    "totp_code",
    "totp_secret",
    "totp_verify",
]

log = logging.getLogger("hinoki.crypto")

MIN_MEMORY_KIB = 19 * 1024  # OWASP floor for Argon2id with t=2, p=1
MIN_TIME_COST = 2
HS_MIN_BYTES = {"HS256": 32, "HS384": 48, "HS512": 64}
JWK_ALGORITHMS = ("RS256", "ES256", "EdDSA")
"""The algorithms whose public keys can be read from a JWK."""
ALGORITHMS = (*HS_MIN_BYTES, "EdDSA", "RS256", "ES256")
ED25519_BYTES = 32
MAX_KID = 255
MAX_JWKS_KEYS = 256
MAX_TTL = 366 * 24 * 3600  # a year


class HashingBusy(APIError):
    """Too many password hashes are waiting (HTTP 503)."""

    status = 503
    code = "overloaded"
    message = "The server is busy; try again shortly."


class KeysUnavailable(APIError):
    """No usable verification keys: the JWKS endpoint cannot be read (HTTP 503)."""

    status = 503
    code = "auth_unavailable"
    message = "Authentication is temporarily unavailable."


class PasswordHasher:
    """Argon2id hashes in PHC format, computed off the event loop.

    Parameters below the OWASP floor are refused unless ``allow_weak=True``
    (tests only). ``workers`` bounds concurrent hashing, ``max_pending`` the
    queue; beyond that ``ahash``/``averify`` raise ``HashingBusy`` (503). A task
    cancelled while its hash runs frees its slot but the thread finishes, so at
    most ``workers`` extra hashes can be in flight; ``hash``/``verify``
    are not bounded. Only argon2id hashes are verified. For unknown users, verify
    against a fixed dummy hash so timing does not reveal who exists.

    The thread pool starts with the first ``ahash``/``averify`` and stops with
    ``close()`` (or at the end of a ``with``/``async with`` block); a closed
    hasher starts a new pool when it is used again. A hasher that is never
    closed stops its pool when it is garbage-collected.
    """

    def __init__(
        self,
        *,
        memory_kib: int = MIN_MEMORY_KIB,
        time_cost: int = MIN_TIME_COST,
        lanes: int = 1,
        workers: int = 2,
        max_pending: int = 64,
        allow_weak: bool = False,
    ) -> None:
        if not allow_weak and (
            memory_kib < MIN_MEMORY_KIB or time_cost < MIN_TIME_COST
        ):
            raise ValueError(
                f"Argon2id parameters below memory_kib={MIN_MEMORY_KIB}, "
                f"time_cost={MIN_TIME_COST} are refused"
            )
        if workers < 1 or max_pending < 1 or lanes < 1:
            raise ValueError("workers, max_pending and lanes must be at least 1")
        self.memory_kib = memory_kib
        self.time_cost = time_cost
        self.lanes = lanes
        self.max_pending = max_pending
        self.workers = workers
        self.pending = 0
        self._pool: ThreadPoolExecutor | None = None
        self._finalizer: weakref.finalize[Any, Any] | None = None
        self._pool_lock = threading.Lock()

    @property
    def pool(self) -> ThreadPoolExecutor:
        """The hashing threads, started on first use."""
        with self._pool_lock:
            if self._pool is None:
                pool = ThreadPoolExecutor(
                    self.workers, thread_name_prefix="hinoki-hash"
                )
                self._pool = pool
                self._finalizer = weakref.finalize(
                    self, pool.shutdown, wait=False, cancel_futures=True
                )
            return self._pool

    def hash(self, password: str) -> str:
        """Blocking hash (for scripts and sync handlers)."""
        return core.hash_password(password, self.memory_kib, self.time_cost, self.lanes)

    def verify(self, password: str, stored: str) -> bool:
        """``False`` for a wrong password; ``ValueError`` for a malformed hash."""
        return core.verify_password(password, stored)

    async def run(self, work: Any, *arguments: Any) -> Any:
        if self.pending >= self.max_pending:
            raise HashingBusy
        self.pending += 1
        try:
            return await asyncio.get_running_loop().run_in_executor(
                self.pool, work, *arguments
            )
        finally:
            self.pending -= 1

    async def ahash(self, password: str) -> str:
        return str(await self.run(self.hash, password))

    async def averify(self, password: str, stored: str) -> bool:
        return bool(await self.run(self.verify, password, stored))

    def needs_rehash(self, stored: str) -> bool:
        """True when ``stored`` was made with other parameters than these."""
        return core.password_needs_rehash(
            stored, self.memory_kib, self.time_cost, self.lanes
        )

    def close(self) -> None:
        """Stop the hashing threads; queued work is cancelled. Idempotent."""
        with self._pool_lock:
            pool, self._pool = self._pool, None
            finalizer, self._finalizer = self._finalizer, None
        if finalizer is not None:
            finalizer.detach()
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self.close()


def random_token(size: int = 32) -> str:
    """``size`` random bytes (1 to 1024) as URL-safe text, from the OS CSPRNG."""
    return core.make_token(size)


@dataclasses.dataclass(frozen=True, slots=True)
class JWTKey:
    """One verification (and optionally signing) key.

    HMAC secrets must be at least as long as the hash (32/48/64 bytes). For
    ``EdDSA`` the key is the 32-byte private seed, or with ``public=True`` the
    32-byte public key of a verify-only deployment. ``RS256`` and ``ES256`` keys
    come from ``from_pem`` (private, signing, or public) or ``from_jwk``
    (public). ``key`` is
    bytes, text or a ``Secret`` (such as a ``Settings`` field). ``kid`` is
    required when several keys are configured. The key is excluded from
    ``repr``.
    """

    kid: str | None
    algorithm: str
    key: bytes | str | Secret = dataclasses.field(repr=False)  # never printed
    public: bool = False

    def __post_init__(self) -> None:
        if self.algorithm not in ALGORITHMS:
            raise ValueError(f"algorithm must be one of {ALGORITHMS}")
        self._check_material()
        if self.kid is not None and (
            not self.kid or len(self.kid) > MAX_KID or not self.kid.isprintable()
        ):
            raise ValueError(f"kid must be 1 to {MAX_KID} printable characters")

    def _check_material(self) -> None:
        material = self.material()
        if self.algorithm in HS_MIN_BYTES:
            if self.public or len(material) < HS_MIN_BYTES[self.algorithm]:
                raise ValueError(
                    f"{self.algorithm} needs a secret of at least "
                    f"{HS_MIN_BYTES[self.algorithm]} bytes"
                )
        elif self.algorithm == "EdDSA" and len(material) != ED25519_BYTES:
            raise ValueError("EdDSA keys are 32 bytes")
        elif self.algorithm != "EdDSA" or self.public:
            core._jwt_check_key(self.spec())

    @classmethod
    def from_pem(
        cls,
        kid: str | None,
        pem: bytes | str | Secret,
        *,
        algorithm: str | None = None,
    ) -> JWTKey:
        """A key from one PEM block: a ``PRIVATE KEY`` (PKCS#8) or ``RSA PRIVATE
        KEY`` signs and verifies, a ``PUBLIC KEY`` only verifies. The key says
        its algorithm, ``RS256``, ``ES256`` or ``EdDSA``; ``algorithm`` asserts
        it. ``ValueError`` says why a block is refused, never echoing it."""
        found, material, public = core._pem_key(
            secret_bytes(pem).decode("ascii", "replace")
        )
        if algorithm not in (None, found):
            raise ValueError(f"this is an {found} key, not {algorithm}")
        return cls(kid, found, material, public=public)

    @classmethod
    def verify_only(cls, kid: str | None, public_key: bytes) -> JWTKey:
        """An Ed25519 *public* key (32 bytes) that can verify but never sign. Use
        this, not the plain constructor, wherever you hold only the public key:
        a public key passed as a seed would let anyone who knows it forge tokens."""
        return cls(kid, "EdDSA", public_key, public=True)

    @classmethod
    def from_jwk(
        cls,
        jwk: Mapping[str, object],
        *,
        algorithms: Collection[str] = JWK_ALGORITHMS,
    ) -> JWTKey:
        """A verify-only key from a public JWK: ``RSA`` (2048 to 8192 bits),
        ``EC`` on ``P-256`` or ``OKP`` ``Ed25519``. ``ValueError`` says why a key
        is refused: private or symmetric material always is."""
        kid, algorithm, material = core._jwk_key(
            core.encode_json(dict(jwk)), _jwk_algorithms(algorithms)
        )
        return cls(kid, algorithm, material, public=True)

    def public_jwk(self) -> dict[str, object]:
        """The public JWK of an ``RS256``, ``ES256`` or ``EdDSA`` key, to publish
        in a JWKS. HMAC keys have none (``ValueError``)."""
        document = core._jwk_public(self.spec())
        return cast("dict[str, object]", core.decode_json(document.encode()))

    def material(self) -> bytes:
        return secret_bytes(self.key)

    def spec(self) -> tuple[str | None, str, bytes, bool]:
        return (self.kid, self.algorithm, self.material(), self.public)


MAX_LEEWAY = 120  # seconds; the Rust verifier enforces the same bound


def check_key_set(keys: Sequence[JWTKey]) -> None:
    """Fail when the provider is built, not on the first request."""
    if not keys:
        raise ValueError("a JWT provider needs at least one key")
    kids = [k.kid for k in keys]
    if len(keys) > 1 and (None in kids or len(set(kids)) != len(kids)):
        raise ValueError("with several keys every key needs a distinct kid")


def _jwk_algorithms(algorithms: Collection[str]) -> list[str]:
    if isinstance(algorithms, str):
        raise ValueError("algorithms is a list of names, not one string")
    names = sorted(set(algorithms))
    if any(name in HS_MIN_BYTES for name in names):
        raise ValueError("symmetric keys never come from a JWKS")
    if not names or not set(names) <= set(JWK_ALGORITHMS):
        raise ValueError(f"algorithms must name some of {JWK_ALGORITHMS}")
    return names


def _check_range(name: str, value: float, low: float, high: float) -> None:
    if not low <= value <= high:  # also refuses NaN
        raise ValueError(f"{name} must be between {low} and {high}, not {value}")


def _read_jwks(
    document: bytes, algorithms: list[str], max_keys: int
) -> tuple[list[JWTKey], list[str]]:
    """The usable keys of a JWKS document, and why the others were skipped."""
    found, skipped = core._jwks_keys(document, algorithms, max_keys)
    reasons = sorted(set(skipped))
    if not found:
        why = ", ".join(reasons) or "the keys array is empty"
        raise ValueError(f"the JWKS holds no usable key: {why}")
    return [JWTKey(kid, alg, key, public=True) for kid, alg, key in found], reasons


@dataclasses.dataclass(frozen=True, init=False, eq=False)
class KeySet:
    """Immutable verification keys, with the ``issuer`` and ``audience`` their
    tokens must carry. ``None`` leaves the provider's own setting in force."""

    keys: tuple[JWTKey, ...]
    issuer: str | None
    audience: str | None
    verifier: core._JWTVerifier = dataclasses.field(init=False, repr=False)
    """The compiled native verifier of these keys."""

    def __init__(
        self,
        keys: Sequence[JWTKey],
        issuer: str | None = None,
        audience: str | None = None,
    ) -> None:
        stored = tuple(keys)
        check_key_set(stored)
        object.__setattr__(self, "keys", stored)
        object.__setattr__(self, "issuer", issuer)
        object.__setattr__(self, "audience", audience)
        verifier = core._JWTVerifier([key.spec() for key in stored])
        object.__setattr__(self, "verifier", verifier)

    @classmethod
    def from_jwks(
        cls,
        document: bytes | Mapping[str, object],
        *,
        algorithms: Collection[str],
        issuer: str | None = None,
        audience: str | None = None,
        max_keys: int = 64,
    ) -> KeySet:
        """The usable public keys of a JWKS document (``{"keys": [...]}``) for
        the allowed ``algorithms``. ``ValueError`` when the document is invalid
        or holds no usable key."""
        _check_range("max_keys", max_keys, 1, MAX_JWKS_KEYS)
        raw = (
            document
            if isinstance(document, bytes)
            else core.encode_json(dict(document))
        )
        keys, _ = _read_jwks(raw, _jwk_algorithms(algorithms), max_keys)
        return cls(keys, issuer, audience)

    def has_kid(self, kid: str | None) -> bool:
        """Whether a token with this ``kid`` has a key here: a matching ``kid``,
        or no ``kid`` and exactly one key."""
        if kid is None:
            return len(self.keys) == 1
        return any(key.kid == kid for key in self.keys)


_JWKS_URL = re.compile(
    r"(https?)://(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]+)(?::([0-9]{1,5}))?(?:[/?][!$-~]*)?",
    re.ASCII,
)
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "[::1]"})
_MAX_PORT = 65535
_BUDGET_WINDOW = 60.0  # seconds
_MAX_FETCH_SECONDS = 60
_JWKS_TIMEOUTS = Timeouts(connect=2.0, read=5.0, total=5.0)


def _check_jwks_url(url: str, client: HTTPClient) -> None:
    """Refuse a URL an attacker on the network could answer. The error does not
    repeat the URL, whose query may be private."""
    found = _JWKS_URL.fullmatch(url)
    if found is None or int(found[3] or 0) > _MAX_PORT:
        raise ValueError(
            "a JWKS URL is an absolute https URL without user information or fragment"
        )
    if found[2] not in _LOOPBACK:
        if found[1] != "https":
            raise ValueError("a JWKS URL must use https (http only for loopback)")
        if not client.tls.verify:
            raise ValueError("a JWKS client must verify server certificates")
    if client.headers or client.tls.cert is not None:
        raise ValueError(
            "a JWKS client sends no default headers and no client certificate: "
            "use a dedicated HTTPClient"
        )
    core.prepare_request(None, url, [], [])


class _Budget:
    """At most ``limit`` takes in each minute of ``clock``; shared by threads."""

    def __init__(self, limit: int, clock: Callable[[], float]) -> None:
        self.limit = limit
        self.clock = clock
        self._start = -math.inf
        self._used = 0
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            now = self.clock()
            if now - self._start >= _BUDGET_WINDOW:
                self._start, self._used = now, 0
            if self._used >= self.limit:
                return False
            self._used += 1
            return True


class JWKSOptions(TypedDict, total=False):
    """The settings ``JWKSCache`` passes to each of its sources."""

    ttl: float
    min_refresh: float
    stale_for: float
    max_keys: int
    max_bytes: int
    timeouts: Timeouts
    clock: Callable[[], float]


@dataclasses.dataclass(slots=True, eq=False)
class _Fetch:
    """The running fetch of one event loop and the requests waiting for it."""

    task: asyncio.Task[None]
    started: float
    previous_attempt: float
    waiters: int = 0


class JWKSSource:
    """The keys of one JWKS URL, fetched with ``client`` and cached.

    Keys are served for ``ttl`` seconds. After that, or for a ``kid`` they do
    not hold, they are fetched again, at most once every ``min_refresh`` seconds
    whatever tokens arrive; requests that arrive meanwhile on the same event loop
    wait for that one fetch. When fetching fails, keys are used for up to
    ``stale_for`` seconds past ``ttl``; without usable keys requests are answered
    ``503`` (``KeysUnavailable``).

    Building a source performs no I/O. The fetch is one ``GET`` without retries
    or redirects, bounded by ``timeouts`` (at most 60 s in total) and
    ``max_bytes``. It runs in its own task, which requests wait for: cancelling
    one of them leaves it to the others, and cancelling the last one cancels it.
    A fetch cancelled like this before it answers does not count against
    ``min_refresh`` when there were no fresh keys; one for an unknown ``kid`` does.
    The source does not own ``client``: give it to ``ClientsModule`` so it
    closes at shutdown.
    """

    def __init__(  # noqa: PLR0913 - the source's keyword-only settings
        self,
        url: str,
        *,
        client: HTTPClient,
        algorithms: Collection[str],
        issuer: str | None = None,
        audience: str | None = None,
        ttl: float = 300.0,
        min_refresh: float = 30.0,
        stale_for: float = 3600.0,
        max_keys: int = 64,
        max_bytes: int = 65536,
        timeouts: Timeouts = _JWKS_TIMEOUTS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(client, HTTPClient):
            raise TypeError("client must be an HTTPClient")
        _check_jwks_url(url, client)
        _check_range("ttl", ttl, 30, 86400)
        _check_range("min_refresh", min_refresh, 1, min(3600, ttl))
        _check_range("stale_for", stale_for, 0, 86400)
        _check_range("max_keys", max_keys, 1, MAX_JWKS_KEYS)
        _check_range("max_bytes", max_bytes, 1024, 1024 * 1024)
        total = timeouts.as_ms()[2] / 1000  # refuses non-positive timeouts now
        _check_range("timeouts.total", total, 0.001, _MAX_FETCH_SECONDS)
        self.url = url
        self.client = client
        self.algorithms = tuple(_jwk_algorithms(algorithms))
        self.issuer = issuer
        self.audience = audience
        self.ttl = ttl
        self.min_refresh = min_refresh
        self.stale_for = stale_for
        self.max_keys = max_keys
        self.max_bytes = max_bytes
        self.timeouts = timeouts
        self.clock = clock
        self._budget: _Budget | None = None
        self._kid_budget: _Budget | None = None
        self._current: tuple[KeySet, float] | None = None
        self._last_attempt = -math.inf
        self._inflight: dict[asyncio.AbstractEventLoop, _Fetch] = {}
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"JWKSSource({core.redact_url_text(self.url)!r})"

    async def key_set(self, kid: str | None) -> KeySet:
        """Keys to verify a token naming ``kid``, refreshed when due. They may
        not hold ``kid``: verification then refuses the token. Raises
        ``KeysUnavailable`` when there are no usable keys at all."""
        current = self._current
        fresh = current is not None and self.clock() - current[1] < self.ttl
        if current is not None and fresh and current[0].has_kid(kid):
            return current[0]
        loop = asyncio.get_running_loop()
        # A token naming an unknown kid is unauthenticated input: its refetches
        # draw on their own budget, never on the one cold and expired sources need.
        fetch = self._join(loop, unknown_kid=fresh)
        if fetch is not None:
            try:
                # Neither cancels the fetch nor raises what happened to it.
                await asyncio.wait((fetch.task,))
            finally:
                self._leave(loop, fetch)
        current = self._current
        if current is None or self.clock() - current[1] >= self.ttl + self.stale_for:
            raise KeysUnavailable
        return current[0]

    def _join(
        self, loop: asyncio.AbstractEventLoop, *, unknown_kid: bool
    ) -> _Fetch | None:
        """Wait for a fetch on ``loop``: the running one, a new one when one is
        allowed now, else none."""
        with self._lock:
            fetch = self._inflight.get(loop)
            if fetch is None or fetch.task.done():
                now = self.clock()
                if now - self._last_attempt < self.min_refresh and not (
                    self._current is None and self._fetching_elsewhere()
                ):
                    return None
                budget = self._kid_budget if unknown_kid else self._budget
                if budget is not None and not budget.take():
                    return None
                # What an abandoned fetch restores: nothing for an unknown kid, or
                # requests that give up at once would fetch without limit.
                previous = now if unknown_kid else self._last_attempt
                self._last_attempt = now
                # An empty context: the fetch belongs to no single request.
                fetch = _Fetch(
                    loop.create_task(self._refresh(now), context=contextvars.Context()),
                    now,
                    previous,
                )
                self._inflight[loop] = fetch
            fetch.waiters += 1
            return fetch

    def _fetching_elsewhere(self) -> bool:
        """A cold source has a fetch running on another event loop: this loop
        starts its own rather than answer ``503`` for a fetch it cannot await."""
        return any(not fetch.task.done() for fetch in self._inflight.values())

    def _leave(self, loop: asyncio.AbstractEventLoop, fetch: _Fetch) -> None:
        """The last waiter to leave forgets the fetch, and cancels it if it is
        still running, so it never outlives the requests that need it."""
        with self._lock:
            fetch.waiters -= 1
            if fetch.waiters:
                return
            if self._inflight.get(loop) is fetch:
                del self._inflight[loop]
            if not fetch.task.done() and self._last_attempt == fetch.started:
                # Cancelled before it answered: it must not use up min_refresh,
                # or a caller who gives up at once could starve the next one.
                self._last_attempt = fetch.previous_attempt
        fetch.task.cancel()  # no effect on a finished fetch

    async def _refresh(self, started: float) -> None:
        try:
            response = await self.client.aget(
                self.url,
                headers={"accept": "application/json"},
                timeouts=self.timeouts,
                retry=Retry(attempts=1),
                follow_redirects=False,
                max_response_bytes=self.max_bytes,
            )
        except Exception as exc:  # a client may raise its own mapped error
            self._failed(type(exc).__name__)
            return
        if response.status != HTTPStatus.OK:
            self._failed(f"status {response.status}")
            return
        try:
            keys, skipped = _read_jwks(
                response.body, list(self.algorithms), self.max_keys
            )
            found = KeySet(keys, self.issuer, self.audience)
        except ValueError as reason:  # static texts, never document content
            self._failed(str(reason))
            return
        if skipped:
            log.debug("JWKS keys skipped: %s", ", ".join(skipped))
        self._current = (found, started)

    def _failed(self, reason: str) -> None:
        log.warning(
            "JWKS refresh from %s failed: %s",
            core.redact_url_text(self.url),
            reason,
        )


class JWKSCache:
    """``JWKSSource`` objects for many issuers, such as the tenants of a database
    table. At most ``max_sources`` are kept (the least recently used leaves
    first) and together they fetch at most ``fetches_per_minute`` times a minute.
    Every other setting is that of ``JWKSSource`` and applies to each source."""

    def __init__(
        self,
        *,
        client: HTTPClient,
        algorithms: Collection[str],
        max_sources: int = 128,
        fetches_per_minute: int = 60,
        **options: Unpack[JWKSOptions],
    ) -> None:
        _check_range("max_sources", max_sources, 1, 10000)
        _check_range("fetches_per_minute", fetches_per_minute, 1, 600)
        # Refuses bad settings now rather than on the first request.
        probe = JWKSSource(
            "https://probe.invalid/", client=client, algorithms=algorithms, **options
        )
        self.client = client
        self.algorithms = probe.algorithms
        self.max_sources = max_sources
        self._options = options
        self._budget = _Budget(fetches_per_minute, probe.clock)
        self._kid_budget = _Budget(max(1, fetches_per_minute // 4), probe.clock)
        self._sources: OrderedDict[tuple[str, str, str | None], JWKSSource] = (
            OrderedDict()
        )
        # What the evicted sources had fetched, so that coming back costs no fetch.
        self._evicted: OrderedDict[
            tuple[str, str, str | None], tuple[tuple[KeySet, float] | None, float]
        ] = OrderedDict()
        self._lock = threading.Lock()

    def source(
        self, url: str, *, issuer: str, audience: str | None = None
    ) -> JWKSSource:
        """The source of ``url`` whose tokens must name ``issuer``: the same
        object for the same arguments while it is kept. ``url`` and ``issuer``
        must come from your own trusted data, never from a token."""
        if not isinstance(issuer, str) or not issuer:
            raise ValueError("a cached source needs the issuer its tokens must name")
        wanted = (url, issuer, audience)
        with self._lock:
            found = self._sources.get(wanted)
            if found is None:
                found = JWKSSource(
                    url,
                    client=self.client,
                    algorithms=self.algorithms,
                    issuer=issuer,
                    audience=audience,
                    **self._options,
                )
                found._budget = self._budget
                found._kid_budget = self._kid_budget
                kept = self._evicted.pop(wanted, None)
                if kept is not None:
                    found._current, found._last_attempt = kept
                self._sources[wanted] = found
                if len(self._sources) > self.max_sources:
                    gone, source = self._sources.popitem(last=False)
                    self._evicted[gone] = (source._current, source._last_attempt)
                    if len(self._evicted) > self.max_sources:
                        self._evicted.popitem(last=False)
            self._sources.move_to_end(wanted)
            return found


@dataclasses.dataclass(frozen=True, slots=True)
class UnverifiedToken:
    """Header and claims of a token whose signature has NOT been checked. Use
    them only to choose keys, never to authorize: anyone can write them."""

    algorithm: str
    kid: str | None
    claims: Mapping[str, object]

    @property
    def issuer(self) -> str | None:
        """The ``iss`` claim when it is a string. Unverified."""
        value = self.claims.get("iss")
        return value if isinstance(value, str) else None


# The credentials of the request a key-resolving provider is authenticating, so
# that ``keys_for`` gets them through any override of ``resolve_token``.
_request_credentials: contextvars.ContextVar[tuple[object, Credentials] | None] = (
    contextvars.ContextVar("hinoki_jwt_credentials", default=None)
)


def _keys_match(keys: Sequence[JWTKey], snapshot: tuple[JWTKey, ...]) -> bool:
    if len(keys) != len(snapshot):
        return False
    return all(item is snapshot[index] for index, item in enumerate(keys))


_CREDENTIALS_ARITY = 2


def _accepts_credentials(fn: object, *, bound: bool) -> bool:
    """Whether ``resolve_claims`` accepts a second positional ``credentials`` arg."""
    if not callable(fn):
        return False
    try:
        params = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return False
    if not bound and params:
        params = params[1:]
    positional = 0
    for param in params:
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            return True
        if param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            positional += 1
    return positional >= _CREDENTIALS_ARITY


class JWTAuth[T](BearerAuth[T]):
    """Bearer-token provider for JWTs. Subclass, set ``keys`` (and usually
    ``issuer`` and ``audience``) and implement ``resolve_claims``::

        class Tokens(JWTAuth[User]):
            keys = [JWTKey("2026-11", "HS256", settings.jwt_secret)]
            issuer = "https://api.example.com"
            audience = "blog"

            async def resolve_claims(self, claims):
                subject, raw = claims.get("sub"), claims.get("scopes", [])
                if not isinstance(subject, str) or not isinstance(raw, list):
                    return None  # claims are signed, but still untyped JSON
                try:
                    user = await User.aget_or_none(id=UUID(subject))
                except ValueError:  # a signed token can still carry any text
                    return None
                if user is None:
                    return None
                scopes = frozenset(s for s in raw if isinstance(s, str))
                return Caller(subject, user, scopes)

    Instead of ``keys``, set ``jwks`` to a ``JWKSSource``, or override
    ``keys_for`` to choose keys for each token.
    """

    keys: ClassVar[Sequence[JWTKey]] = ()
    jwks: ClassVar[JWKSSource | None] = None
    issuer: ClassVar[str | None] = None
    audience: ClassVar[str | None] = None
    leeway: ClassVar[int] = 0
    require_exp: ClassVar[bool] = True
    cookie: ClassVar[str | None] = None
    challenge: str | None = "Bearer"
    _resolve_claims_fn: ClassVar[object] = None
    _resolve_claims_is_async: ClassVar[bool] = False
    _resolve_claims_takes_credentials: ClassVar[bool] = False
    _verifier_entry: tuple[tuple[JWTKey, ...], core._JWTVerifier] | None = None

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        cls._resolve_claims_fn = cls.resolve_claims
        cls._resolve_claims_is_async = is_coroutine_hook(cls.resolve_claims)
        cls._resolve_claims_takes_credentials = _accepts_credentials(
            cls.resolve_claims, bound=False
        )
        if cls.cookie is not None and "challenge" not in cls.__dict__:
            cls.challenge = None

    def __init__(self) -> None:
        if not self._resolves_keys():
            check_key_set(self.keys)
        elif self.keys:
            raise ValueError("set keys or jwks/keys_for, not both")
        if not 0 <= self.leeway <= MAX_LEEWAY:
            raise ValueError(
                f"leeway must be between 0 and {MAX_LEEWAY} seconds, not {self.leeway}"
            )
        if self.cookie is not None and (
            not self.cookie
            or not self.cookie.isascii()
            or any(ch in ";= \t\r\n" for ch in self.cookie)
        ):
            raise ValueError(f"invalid cookie name: {self.cookie!r}")

    def _verifier(self) -> core._JWTVerifier:
        keys = self.keys
        entry = self._verifier_entry
        if entry is not None:
            snapshot, verifier = entry
            if keys is snapshot or _keys_match(keys, snapshot):
                return verifier
        specs = [k.spec() for k in keys]
        verifier = core._JWTVerifier(specs)
        snapshot = keys if type(keys) is tuple else tuple(keys)
        self._verifier_entry = (snapshot, verifier)
        return verifier

    def openapi_scheme(self) -> dict[str, object] | None:
        if self.cookie is not None:
            return {"type": "apiKey", "in": "cookie", "name": self.cookie}
        return {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}

    def keys_for(
        self,
        token: UnverifiedToken,  # noqa: ARG002 - for overrides
        credentials: Credentials | None,  # noqa: ARG002
    ) -> KeySet | JWKSSource | Awaitable[KeySet | JWKSSource | None] | None:
        """The keys to verify ``token``, or ``None`` to refuse it (``401``);
        ``async def`` or plain ``def``. The default is ``jwks``. ``token`` is
        unverified. ``credentials`` are the request's, or ``None`` when your code
        calls ``resolve_token`` itself."""
        return self.jwks

    def _overrides_keys_for(self) -> bool:
        return (
            type(self).keys_for is not JWTAuth.keys_for or "keys_for" in self.__dict__
        )

    def _resolves_keys(self) -> bool:
        """Whether keys are found per token rather than taken from ``keys``."""
        return self.jwks is not None or self._overrides_keys_for()

    def _passes_credentials(self) -> bool:
        cls = type(self)
        if (
            cls.resolve_claims is cls._resolve_claims_fn
            and "resolve_claims" not in self.__dict__
        ):
            return cls._resolve_claims_takes_credentials
        return _accepts_credentials(self.resolve_claims, bound=True)

    async def authenticate(self, credentials: Credentials) -> Caller[T] | None:
        if not self._resolves_keys() and not self._passes_credentials():
            return await self._read_request(credentials)
        marker = _request_credentials.set((self, credentials))
        try:
            return await self._read_request(credentials)
        finally:
            _request_credentials.reset(marker)

    def _read_request(self, credentials: Credentials) -> Awaitable[Caller[T] | None]:
        """Read the token from the header or the cookie and resolve it."""
        if self.cookie is None:
            return super().authenticate(credentials)
        return self._authenticate_cookie(credentials, self.cookie)

    async def _authenticate_cookie(
        self, credentials: Credentials, cookie: str
    ) -> Caller[T] | None:
        header = credentials.headers.get("cookie", "")
        token = core.extract_cookie(header, cookie) if header else None
        if token is None:
            return None
        caller = await self.resolve_token(token)
        if caller is None:
            raise Unauthorized("Invalid credentials.")
        return caller

    def now(self) -> int:
        """The clock (override in tests)."""
        return int(time.time())

    @abstractmethod
    def resolve_claims(
        self, claims: dict[str, Any]
    ) -> Caller[T] | Awaitable[Caller[T] | None] | None:
        """The principal for verified claims, or ``None`` to refuse; ``async def``
        or plain ``def``."""

    async def resolve_token(self, token: str) -> Caller[T] | None:
        cls = type(self)
        if self._resolves_keys():
            claims = await self._resolved_claims(token)
        else:
            claims = self._verified(self._verifier(), token, self.issuer, self.audience)
        if claims is None:
            return None
        args: tuple[Any, ...]
        if self._passes_credentials():
            request = _request_credentials.get()
            credentials = (
                request[1] if request is not None and request[0] is self else None
            )
            args = (claims, credentials)
        else:
            args = (claims,)
        if (
            cls._resolve_claims_is_async
            and cls.resolve_claims is cls._resolve_claims_fn
            and "resolve_claims" not in self.__dict__
        ):
            return await cast("Awaitable[Caller[T] | None]", self.resolve_claims(*args))
        found: Caller[T] | None = await call_hook(self.resolve_claims, *args)
        return found

    def _verified(
        self,
        verifier: core._JWTVerifier,
        token: str,
        issuer: str | None,
        audience: str | None,
    ) -> dict[str, Any] | None:
        """The claims of a token these keys and rules accept, else ``None``."""
        try:
            if type(self).now is JWTAuth.now and "now" not in self.__dict__:
                return verifier.verify_claims_now(
                    token, self.leeway, issuer, audience, self.require_exp
                )
            rules = (self.now(), self.leeway, issuer, audience, self.require_exp)
            return verifier.verify_claims(token, rules)
        except ValueError as reason:
            log.debug("token rejected: %s", reason)
            return None

    async def _resolved_claims(self, token: str) -> dict[str, Any] | None:
        """Verify with the keys ``jwks`` or ``keys_for`` give for this token."""
        try:
            algorithm, kid, claims = core._jwt_unverified(token)
        except ValueError as reason:
            log.debug("token rejected: %s", reason)
            return None
        unverified = UnverifiedToken(algorithm, kid, types.MappingProxyType(claims))
        found = await self._find_keys(unverified)
        if found is None:
            log.debug("token rejected: no keys for it")
            return None
        if isinstance(found, JWKSSource):
            found = await found.key_set(kid)
        elif not isinstance(found, KeySet):
            raise TypeError("keys_for returns a KeySet, a JWKSSource or None")
        return self._verified(
            found.verifier,
            token,
            self.issuer if found.issuer is None else found.issuer,
            self.audience if found.audience is None else found.audience,
        )

    async def _find_keys(self, token: UnverifiedToken) -> object:
        if not self._overrides_keys_for():
            return self.jwks
        request = _request_credentials.get()
        credentials = request[1] if request is not None and request[0] is self else None
        return await call_hook(self.keys_for, token, credentials)

    def issue(self, claims: dict[str, Any], ttl: int = 900) -> str:
        """A signed token for ``claims`` valid for ``ttl`` seconds, signed with the
        first non-public key. ``iat`` and ``exp`` are always set by the server (a
        value in ``claims`` is replaced); ``iss`` and ``aud`` are added when
        configured, unless ``claims`` already has them."""
        signer = next((k for k in self.keys if not k.public), None)
        if signer is None:
            raise RuntimeError("no signing key is configured")
        if not 1 <= ttl <= MAX_TTL:
            raise ValueError(f"ttl must be between 1 and {MAX_TTL} seconds")
        now = self.now()
        body: dict[str, Any] = {**claims, "iat": now, "exp": now + ttl}  # server wins
        if self.issuer is not None:
            body.setdefault("iss", self.issuer)
        if self.audience is not None:
            body.setdefault("aud", self.audience)
        return core.jwt_encode(core.encode_json(body), signer.spec())


class ClaimsJWTAuth(JWTAuth[None]):
    """A JWT provider whose caller comes from the signed claims alone.

    Subclass it and set ``keys`` (and usually ``issuer`` and ``audience``)::

        class Tokens(ClaimsJWTAuth):
            keys = [JWTKey("2026-11", "HS256", settings.jwt_secret)]

    ``Caller.id`` is the non-empty string claim ``sub``, ``Caller.user`` is
    ``None`` and ``Caller.permissions`` are the strings in the list claim named
    by ``scope_claim`` (none when it is absent). A token without a usable
    ``sub``, or whose scope claim is not a list, is refused. Nothing is loaded
    from a database, so a token stays valid until it expires; use ``JWTAuth``
    when a revoked or deleted account must be refused immediately.

    Because it runs no application code, the Rust server can authenticate
    generated CRUD routes that use it without entering Python. Overriding any
    method keeps the routes on the Python request pipeline.
    """

    scope_claim: ClassVar[str] = "scopes"

    def resolve_claims(self, claims: dict[str, Any]) -> Caller[None] | None:
        subject, raw = claims.get("sub"), claims.get(self.scope_claim, [])
        if not isinstance(subject, str) or not subject or not isinstance(raw, list):
            return None
        return Caller(
            subject,
            None,
            frozenset(s for s in raw if isinstance(s, str)),
            claims=claims,
        )
