"""Authentication providers, principals and policy enforcement.

Endpoints are public unless an action names an ``Access`` policy. A provider
turns request credentials into a ``Caller``; permissions are application
rules checked after authentication (401 -> no/invalid credentials,
403 -> valid caller without the required permission).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, fields
from enum import StrEnum
from types import FunctionType, MappingProxyType, MethodType
from typing import Any, ClassVar, Literal, cast

from hinoki import core
from hinoki.blocking import call_hook, is_coroutine_hook
from hinoki.errors import Unauthorized

__all__ = [
    "APIKeyAuth",
    "Access",
    "AnyOf",
    "BaseAuth",
    "BearerAuth",
    "Caller",
    "Credentials",
    "HeaderAuth",
    "Permission",
    "Public",
]

_EMPTY_FROZENSET: frozenset[str] = frozenset()
_BASE_FIELDS = ("id", "permissions", "claims")
_EMPTY_CLAIMS: Mapping[str, Any] = MappingProxyType({})


class Permission(StrEnum):
    """Base for an application's typed permission names.

    Subclass it with the permissions your application uses::

        class BlogPermission(Permission):
            WRITE = "posts:write"

    Members compare and serialize as their string values.
    """


@dataclass(frozen=True, slots=True, init=False)
class Caller[T]:
    """Who is making the request, as decided by authentication.

    ``id`` is a stable string, ``user`` is your own object (the user row, a
    service account) and ``permissions`` is what the caller may do::

        Caller(id="u1", user=user, permissions=frozenset({"posts:write"}))
    """

    id: str
    user: T
    permissions: frozenset[str]
    claims: Mapping[str, Any]

    def __init__(
        self,
        id: str,
        user: T,
        permissions: Iterable[str] = (),
        claims: Mapping[str, Any] = _EMPTY_CLAIMS,
    ) -> None:
        object.__setattr__(self, "id", id)
        object.__setattr__(self, "user", user)
        if isinstance(permissions, str | bytes):
            raise TypeError("permissions is a list of names, not one string")
        resolved_permissions = (
            frozenset(str(p) for p in permissions) if permissions else _EMPTY_FROZENSET
        )
        # Plain strings, as ``Access`` stores them: a ``Permission`` member
        # equals its value, so checks match either way.
        object.__setattr__(self, "permissions", resolved_permissions)
        resolved_claims = MappingProxyType(dict(claims)) if claims else _EMPTY_CLAIMS
        object.__setattr__(self, "claims", resolved_claims)

    def _with_user[U](self, user: U) -> Caller[U]:
        """The same caller carrying ``user``. Everything else is already final,
        so it is shared, not copied: this is how ``Access(user=...)`` admits."""
        cls: type[Caller[Any]] = type(self)
        admitted: Caller[U] = object.__new__(cls)
        object.__setattr__(admitted, "user", user)
        # A subclass keeps its type and any fields it adds.
        names = _BASE_FIELDS if cls is Caller else [f.name for f in fields(cls)]
        for name in names:
            if name != "user":
                object.__setattr__(admitted, name, getattr(self, name))
        return admitted


class _LazyHeaders(Mapping[str, str]):
    """Read-only mapping backed by ``PreparedRequest`` that resolves single
    header lookups in Rust and materializes ``header_dict`` only when iterated
    or measured."""

    __slots__ = ("_dict", "_request")
    __hash__ = None  # type: ignore[assignment]

    def __init__(self, request: core.PreparedRequest) -> None:
        self._request = request
        self._dict: dict[str, str] | None = None

    def _materialize(self) -> dict[str, str]:
        if self._dict is None:
            self._dict = self._request.header_dict
        return self._dict

    def get(self, key: str, default: Any = None) -> Any:
        if self._dict is not None:
            return self._dict.get(key, default)
        value = self._request.header(key)
        return default if value is None else value

    def __getitem__(self, key: str) -> str:
        if self._dict is not None:
            return self._dict[key]
        value = self._request.header(key)
        if value is None:
            raise KeyError(key)
        return value

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        if self._dict is not None:
            return key in self._dict
        return self._request.header(key) is not None

    def __iter__(self) -> Iterator[str]:
        return iter(self._materialize())

    def __len__(self) -> int:
        return len(self._materialize())

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _LazyHeaders):
            return self._materialize() == other._materialize()
        if isinstance(other, Mapping):
            return self._materialize() == other
        return NotImplemented

    def __repr__(self) -> str:
        return repr(self._materialize())


@dataclass(frozen=True, slots=True)
class Credentials:
    """The parts of a request a provider may inspect."""

    headers: Mapping[str, str]
    query: dict[str, list[str]]
    session: object | None = None
    _cookies: dict[str, str] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    @property
    def cookies(self) -> Mapping[str, str]:
        """The request's cookies, parsed on first use: the first value of a
        repeated name, surrounding quotes removed."""
        cookies = self._cookies
        if cookies is None:
            raw = self.headers.get("cookie", "")
            cookies = core.parse_cookie_header(raw) if raw else {}
            object.__setattr__(self, "_cookies", cookies)
        return cookies


class BaseAuth[T](ABC):
    """Base class of providers.

    ``authenticate`` returns a principal, ``None`` when the request carries no
    credentials, and raises ``Unauthorized`` when credentials are present but
    invalid. Providers hold no per-request state.
    """

    challenge: str | None = None
    uses_session: bool = False
    """``True`` for a provider that reads ``Credentials.session``. The request
    is then given its application session before authentication, and unsafe
    methods carrying a session cookie must pass the session CSRF check. A
    provider that holds others (as attributes, or in a list or tuple) uses the
    session when any of them does."""
    uses_cookie: bool = False
    """Set ``True`` when this provider reads authentication from a cookie.
    Unsafe HTTP requests then require same-origin browser evidence."""

    def openapi_scheme(self) -> dict[str, object] | None:
        """OpenAPI security scheme describing this provider, if it has one."""
        return None

    def openapi_schemes(self) -> list[tuple[str, dict[str, object]]]:
        """The alternative security schemes of this provider as ``(name, scheme)``
        pairs: one per scheme, so a composition lists each of its members."""
        scheme = self.openapi_scheme()
        return [] if scheme is None else [(type(self).__name__, scheme)]

    @abstractmethod
    def authenticate(
        self, credentials: Credentials
    ) -> Caller[T] | Awaitable[Caller[T] | None] | None:
        """``async def`` or plain ``def`` (a plain one runs on the sync executor)."""


MAX_AUTH_NESTING = 8


def session_auth(auth: object, depth: int = 0) -> bool:
    """Whether ``auth``, or a provider it is composed of, reads the session."""
    if getattr(auth, "uses_session", False) is True:
        return True
    # Providers written before ``uses_session`` existed.
    if getattr(auth, "__hinoki_session_auth__", False) is True:
        return True
    if depth >= MAX_AUTH_NESTING:
        return False
    return any(session_auth(part, depth + 1) for part in _composed(auth))


def cookie_auth(auth: object, depth: int = 0) -> bool:
    """Whether ``auth``, or a provider it is composed of, reads a cookie.

    Cookie backed credentials need an origin check on unsafe methods even when
    they do not use Hinoki's server side session and its CSRF token.
    """
    if (
        getattr(auth, "uses_cookie", False) is True
        or getattr(auth, "cookie", None) is not None
    ):
        return True
    if depth >= MAX_AUTH_NESTING:
        return False
    return any(cookie_auth(part, depth + 1) for part in _composed(auth))


def cookie_auth_present(auth: object, cookie_header: str, depth: int = 0) -> bool:
    """Whether ``cookie_header`` carries a cookie that ``auth`` (or a composed
    provider) reads for authentication."""
    if not cookie_header:
        return False
    name = getattr(auth, "cookie", None)
    direct = (
        core.extract_cookie(cookie_header, name) is not None
        if isinstance(name, str) and name
        else getattr(auth, "uses_cookie", False) is True
    )
    if direct:
        return True
    if depth >= MAX_AUTH_NESTING:
        return False
    return any(
        cookie_auth_present(part, cookie_header, depth + 1) for part in _composed(auth)
    )


def _slot_names(cls: type) -> Iterator[str]:
    for klass in cls.__mro__:
        slots = klass.__dict__.get("__slots__", ())
        names = (slots,) if isinstance(slots, str) else slots
        yield from (name for name in names if name not in _SLOT_INTERNALS)


_SLOT_INTERNALS = frozenset({"__dict__", "__weakref__"})


def _attribute_values(auth: object) -> list[object]:
    """Instance attribute values, from ``__dict__`` and from ``__slots__``."""
    values = list(getattr(auth, "__dict__", {}).values())
    values.extend(getattr(auth, name, None) for name in _slot_names(type(auth)))
    return values


def _composed(auth: object) -> list[BaseAuth[object]]:
    """The providers held directly as attributes, sequence items or mapping values."""
    values = _attribute_values(auth)
    found: list[BaseAuth[object]] = []
    for value in values:
        if isinstance(value, BaseAuth):
            found.append(value)
        elif isinstance(value, Mapping):
            found.extend(item for item in value.values() if isinstance(item, BaseAuth))
        elif isinstance(value, list | tuple | set | frozenset):
            found.extend(item for item in value if isinstance(item, BaseAuth))
    return found


class HeaderAuth[T](BaseAuth[T]):
    """Credential carried in a named header; subclasses implement ``resolve``."""

    header = "authorization"
    _header_lower: ClassVar[str] = "authorization"
    _resolve_fn: ClassVar[object] = None
    _resolve_is_async: ClassVar[bool] = False

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        cls._header_lower = cls.header.lower()
        cls._resolve_fn = cls.resolve
        cls._resolve_is_async = is_coroutine_hook(cls.resolve)

    def openapi_scheme(self) -> dict[str, object] | None:
        return {"type": "apiKey", "in": "header", "name": self.header}

    @abstractmethod
    def resolve(self, value: str) -> Caller[T] | Awaitable[Caller[T] | None] | None:
        """The principal for a header value or ``None`` if invalid; ``async def``
        or plain ``def``."""

    async def authenticate(self, credentials: Credentials) -> Caller[T] | None:
        cls = type(self)
        header_name = (
            cls._header_lower if self.header == cls.header else self.header.lower()
        )
        value = credentials.headers.get(header_name)
        if value is None:
            return None
        if (
            cls._resolve_is_async
            and cls.resolve is cls._resolve_fn
            and "resolve" not in self.__dict__
        ):
            principal = await cast("Awaitable[Caller[T] | None]", self.resolve(value))
        else:
            principal = await call_hook(self.resolve, value)
        if principal is None:
            raise Unauthorized("Invalid credentials.", headers=self.headers())
        return principal

    def headers(self) -> dict[str, str]:
        return {"www-authenticate": self.challenge} if self.challenge else {}


class APIKeyAuth[T](HeaderAuth[T]):
    """API key in ``x-api-key`` (override ``header`` to change it)."""

    header = "x-api-key"
    challenge = "ApiKey"


class BearerAuth[T](HeaderAuth[T]):
    """``Authorization: Bearer <token>``; subclasses implement ``resolve_token``."""

    challenge: str | None = "Bearer"
    _resolve_token_fn: ClassVar[object] = None
    _resolve_token_is_async: ClassVar[bool] = False

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        cls._resolve_token_fn = cls.resolve_token
        cls._resolve_token_is_async = is_coroutine_hook(cls.resolve_token)

    def openapi_scheme(self) -> dict[str, object] | None:
        return {"type": "http", "scheme": "bearer"}

    @abstractmethod
    def resolve_token(
        self, token: str
    ) -> Caller[T] | Awaitable[Caller[T] | None] | None:
        """``async def`` or plain ``def``, as ``resolve``."""

    async def resolve(self, value: str) -> Caller[T] | None:
        scheme, _, token = value.partition(" ")
        stripped = token.strip()
        if scheme.lower() != "bearer" or not stripped:
            return None
        cls = type(self)
        if (
            cls._resolve_token_is_async
            and cls.resolve_token is cls._resolve_token_fn
            and "resolve_token" not in self.__dict__
        ):
            return await cast(
                "Awaitable[Caller[T] | None]", self.resolve_token(stripped)
            )
        found: Caller[T] | None = await call_hook(self.resolve_token, stripped)
        return found


MAX_ANY_OF = 8


class AnyOf[T](BaseAuth[T]):
    """Several providers for one action: the first that authenticates wins.

    ``AnyOf(HeaderToken(), CookieSession())`` tries them in order. A provider
    that returns ``None`` (no credential of its kind) passes the request on; one
    that raises ``Unauthorized`` (a credential that is wrong) stops the chain and
    answers 401, unless ``on_invalid="continue"``, which tries the next provider
    and refuses with the first rejection only if none accepts. When no provider
    finds a credential the answer is one 401 whose ``WWW-Authenticate`` is
    ``challenge``, else the first challenge a member declares.
    """

    def __init__(
        self,
        *providers: BaseAuth[T],
        challenge: str | None = None,
        on_invalid: Literal["stop", "continue"] = "stop",
    ) -> None:
        if not providers:
            raise TypeError("AnyOf needs at least one provider")
        if len(providers) > MAX_ANY_OF:
            raise ValueError(f"AnyOf takes at most {MAX_ANY_OF} providers")
        if not all(isinstance(p, BaseAuth) for p in providers):
            raise TypeError("AnyOf takes BaseAuth providers")
        if on_invalid not in ("stop", "continue"):
            raise ValueError("on_invalid is 'stop' or 'continue'")
        self.providers = providers
        self.on_invalid = on_invalid
        self.challenge = challenge or next(
            (p.challenge for p in providers if p.challenge), None
        )

    def openapi_schemes(self) -> list[tuple[str, dict[str, object]]]:
        return [pair for p in self.providers for pair in p.openapi_schemes()]

    async def authenticate(self, credentials: Credentials) -> Caller[T] | None:
        first_invalid: Unauthorized | None = None
        for provider in self.providers:
            try:
                found = await call_hook(provider.authenticate, credentials)
            except Unauthorized as exc:
                if self.on_invalid == "stop":
                    raise
                first_invalid = first_invalid or exc
                continue
            if found is not None:
                return cast("Caller[T]", found)
        if first_invalid is not None:
            raise first_invalid
        return None


MIN_PUBLIC_REASON = 8
MAX_PUBLIC_REASON = 200


@dataclass(frozen=True, slots=True)
class Public:
    """An action that is public on purpose: ``access=Public("why")``.

    The reason (8-200 characters, one line) is kept on the route, shown by
    ``hinoki check`` and ``hinoki routes``, and satisfies ``HNK-ACC-001``. The
    action runs with no authentication, exactly as with ``access=None``.
    """

    reason: str

    def __post_init__(self) -> None:
        reason = self.reason
        if (
            not isinstance(reason, str)
            or not MIN_PUBLIC_REASON <= len(reason.strip()) <= MAX_PUBLIC_REASON
            or len(reason.splitlines()) != 1
        ):
            raise ValueError(
                f"Public(reason) needs a one-line reason of {MIN_PUBLIC_REASON}-"
                f"{MAX_PUBLIC_REASON} characters"
            )


type UserResolver = Callable[[Caller[Any]], Awaitable[object | None] | object | None]


def _checked_resolver(user: UserResolver | None) -> UserResolver | None:
    if user is None:
        return None
    if not callable(user):
        raise TypeError("Access(user=...) needs a callable that returns the user")
    try:
        hash(user)
    except TypeError:
        raise TypeError(
            "Access(user=...) needs a hashable callable: an Access is hashable"
        ) from None
    return user


def _resolver_is_async(user: UserResolver | None) -> bool:
    if user is None:
        return False
    if isinstance(user, FunctionType | MethodType):
        return is_coroutine_hook(user)
    return is_coroutine_hook(user) or is_coroutine_hook(type(user).__call__)


@dataclass(frozen=True, slots=True)
class Access:
    """Which provider authenticates an action and which permissions it requires.

    ``Access(auth=tokens, permissions=["posts:write"])``.

    ``user=`` names a resolver, called once per request with the verified
    ``Caller`` after the permission check. It returns the application's user
    object (or ``None`` when there is none: the request is refused with
    ``403 unknown_user``), and the ``Caller`` every consumer receives carries it
    as ``Caller.user``. The resolver may be ``async def``, a plain ``def`` or a
    hashable callable object such as ``lookup_user(Account, "subject")``.

    Declaring an ``Access`` does not protect anything by itself: only actions
    that name it are protected. Enforcement belongs to the request pipeline.
    """

    auth: BaseAuth[Any]
    permissions: frozenset[str] = field(default_factory=frozenset)
    user: UserResolver | None = None
    user_timing: Literal["before_binding", "after_binding"] = "before_binding"
    _auth_fn: object = field(init=False, repr=False, compare=False)
    _auth_is_async: bool = field(init=False, repr=False, compare=False)
    _user_is_async: bool = field(init=False, repr=False, compare=False)

    def __init__(
        self,
        auth: BaseAuth[Any] | list[Any] | tuple[Any, ...],
        permissions: Iterable[str] = (),
        *,
        user: UserResolver | None = None,
        user_timing: Literal["before_binding", "after_binding"] = "before_binding",
    ) -> None:
        if user_timing not in ("before_binding", "after_binding"):
            raise ValueError("user_timing must be 'before_binding' or 'after_binding'")
        if user_timing == "after_binding" and user is None:
            raise ValueError("user_timing='after_binding' requires user=...")
        if isinstance(auth, list | tuple):
            auth = AnyOf(*auth)  # alternatives: the first that authenticates wins
        if not isinstance(auth, BaseAuth):
            raise TypeError("Access(auth=...) needs a BaseAuth provider")
        object.__setattr__(self, "auth", auth)
        object.__setattr__(self, "_auth_fn", type(auth).authenticate)
        object.__setattr__(self, "_auth_is_async", is_coroutine_hook(auth.authenticate))
        object.__setattr__(self, "user", _checked_resolver(user))
        object.__setattr__(self, "_user_is_async", _resolver_is_async(user))
        object.__setattr__(self, "user_timing", user_timing)
        if isinstance(permissions, str | bytes):
            raise TypeError("permissions is a list of names, not one string")
        if not permissions:
            object.__setattr__(self, "permissions", _EMPTY_FROZENSET)
            return
        object.__setattr__(self, "permissions", frozenset(str(p) for p in permissions))
