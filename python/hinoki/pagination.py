"""Pagination: page-number and keyset (cursor) parameters, strategies and pages."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar

from hinoki import core
from hinoki.errors import ErrorDetail, ValidationError
from hinoki.schema import Coerce, Schema, SchemaConfig, encode

MIN_SECRET = 32  # bytes; the Rust codec enforces the same floor
MAX_LOOSE = 64  # characters; a longer value is never converted
DEFAULT_PAGE_SIZE = 20
MAX_NUMBER = 1_000_000_000  # the largest page number accepted
MAX_DIGITS = 18
DEFAULT_MAX_PAGE_SIZE = 100


class _LooseInteger(Schema, config=SchemaConfig(coerce=Coerce.LAX)):
    value: int


def loose_integer(raw: str) -> str:
    """``raw`` as plain digits when a lax ``Schema`` reads an integer in it,
    else unchanged, for the strict checks to refuse."""
    if len(raw) > MAX_LOOSE:
        return raw
    try:
        return str(_LooseInteger.validate({"value": raw}).value)
    except ValidationError:
        return raw


def read_query(
    query: dict[str, list[str]], names: tuple[str, ...], coerce: Coerce
) -> dict[str, list[str]]:
    if coerce is Coerce.STRICT:
        return query
    loose = {
        name: [loose_integer(raw) for raw in query[name]]
        for name in names
        if name in query
    }
    return {**query, **loose}


def check_coerce(coerce: object) -> None:
    if type(coerce) is not Coerce:
        raise TypeError("coerce must be a Coerce member")


def check_bool(name: str, value: object) -> None:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a bool")


def check_positive_int(name: str, value: object, *, upper: int = MAX_NUMBER) -> None:
    if type(value) is not int:
        raise TypeError(f"{name} must be an int")
    if not 1 <= value <= upper:
        raise ValueError(f"need 1 <= {name} <= {upper}")


def query_problem(
    name: str, code: str, message: str, *, minimum: int, upper: int
) -> ErrorDetail:
    """A pagination problem with what an ``error_formatter`` describes it by:
    the query source, the integer type that failed to parse, or the bound broken
    (``minimum`` or ``upper``). The default response body does not carry them."""
    loc = ("query", name)
    if code == "type":
        return ErrorDetail(name, code, message, expected="int", got="string", loc=loc)
    bound = {"ge": minimum, "le": upper}.get(code)
    ctx = None if bound is None else {code: bound}
    return ErrorDetail(name, code, message, ctx=ctx, loc=loc)


@dataclass(frozen=True, slots=True)
class PageParams:
    """Validated request for one page (1-based)."""

    page: int
    page_size: int
    stable: bool = True

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.page_size


@dataclass(frozen=True, slots=True)
class PageNumberPagination:
    """Strategy: ``?page=N&page_size=M`` with a hard upper bound on the size.

    A size left out (``None``) comes from the application's ``pagination``
    settings when the action is included, and from 20 / 100 without settings.
    A size given here always wins; pass ``max_page_size=MAX_NUMBER`` to lift
    the size ceiling to the engine's integer limit (1 000 000 000).
    ``max_number`` bounds ``page`` (defaults to ``MAX_NUMBER``).
    ``stable=False`` leaves the queryset's ``ORDER BY`` as-is instead of
    appending the primary key as a tie-breaker. ``coerce=Coerce.LAX`` also
    reads the integers a lax ``Schema`` reads, such as ``" 2 "`` and ``"+2"``.
    """

    page_size: int | None = None
    max_page_size: int | None = None
    cap_page_size: bool = False
    envelope: Callable[[Page[Any]], object] | None = None
    coerce: Coerce = Coerce.STRICT
    stable: bool = True
    max_number: int = MAX_NUMBER
    names: ClassVar[tuple[str, ...]] = ("page", "page_size")

    def __post_init__(self) -> None:
        check_coerce(self.coerce)
        check_bool("stable", self.stable)
        check_positive_int("max_number", self.max_number)
        if self.page_size is not None:
            check_positive_int("page_size", self.page_size)
        if self.max_page_size is not None:
            check_positive_int("max_page_size", self.max_page_size)
        if self.page_size is not None and self.max_page_size is not None:
            self.check(self.page_size, self.max_page_size)

    @staticmethod
    def check(page_size: int, max_page_size: int) -> None:
        if not 1 <= page_size <= max_page_size <= MAX_NUMBER:
            raise ValueError("need 1 <= page_size <= max_page_size")

    def sizes(self) -> tuple[int, int]:
        """``(page_size, max_page_size)`` with the framework defaults filled in."""
        return self.resolved().limits

    @property
    def limits(self) -> tuple[int, int]:
        size = DEFAULT_PAGE_SIZE if self.page_size is None else self.page_size
        upper = (
            DEFAULT_MAX_PAGE_SIZE if self.max_page_size is None else self.max_page_size
        )
        return size, upper

    def resolved(
        self,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_page_size: int = DEFAULT_MAX_PAGE_SIZE,
    ) -> PageNumberPagination:
        """This strategy with every size left out filled from the defaults given;
        sizes set on it are kept. Raises ``ValueError`` when the result is invalid."""
        size = page_size if self.page_size is None else self.page_size
        upper = max_page_size if self.max_page_size is None else self.max_page_size
        self.check(size, upper)
        return PageNumberPagination(
            size,
            upper,
            cap_page_size=self.cap_page_size,
            envelope=self.envelope,
            coerce=self.coerce,
            stable=self.stable,
            max_number=self.max_number,
        )

    def parse(self, query: dict[str, list[str]]) -> PageParams:
        """Read and validate the query; every problem is reported at once."""
        default_size, upper = self.sizes()
        parse_upper = MAX_NUMBER if self.cap_page_size else upper
        query = read_query(query, self.names, self.coerce)
        if self.max_number == MAX_NUMBER:
            page, size, errors = core.parse_page_params(
                query, default_size, parse_upper
            )
            if errors:
                raise ValidationError(
                    [
                        query_problem(
                            *err,
                            minimum=1,
                            upper=self.max_number if err[0] == "page" else parse_upper,
                        )
                        for err in errors
                    ]
                )
        else:
            details: list[ErrorDetail] = []
            page = self.number(query, "page", 1, self.max_number, details)
            size = self.number(query, "page_size", default_size, parse_upper, details)
            if details:
                raise ValidationError(details)
        if self.cap_page_size and size > upper:
            size = upper
        return PageParams(page, size, stable=self.stable)

    @staticmethod
    def number(
        query: dict[str, list[str]],
        name: str,
        default: int,
        upper: int | None,
        errors: list[ErrorDetail],
    ) -> int:
        values = query.get(name)
        if values is None:
            return default
        limit = MAX_NUMBER if upper is None else upper
        if len(values) != 1:
            code, msg = (
                ("duplicate", "given more than once")
                if len(values) > 1
                else ("type", "expected a positive integer")
            )
            errors.append(query_problem(name, code, msg, minimum=1, upper=limit))
            return default
        raw = values[0]
        digits = raw.isascii() and raw.isdigit()
        short = (
            digits and len(raw) <= MAX_DIGITS
        )  # no giant int(), no u64 offset overflow
        if _is_negative_int(raw) or (short and int(raw) < 1):
            errors.append(
                query_problem(name, "ge", "must be at least 1", minimum=1, upper=limit)
            )
        elif not digits:
            errors.append(
                query_problem(
                    name, "type", "expected a positive integer", minimum=1, upper=limit
                )
            )
        elif not short or int(raw) > limit:
            errors.append(
                query_problem(
                    name, "le", f"must be at most {limit}", minimum=1, upper=limit
                )
            )
        else:
            return int(raw)
        return default


MAX_TOKEN = core.CURSOR_MAX_TOKEN  # characters; shared with the Rust cursor codec


@dataclass(frozen=True, slots=True)
class CursorParams:
    """Validated request for one keyset page: the size and the raw token.

    The token is only decoded when the query runs, because the signature binds
    it to the ordering of that query."""

    limit: int
    token: str | None
    strategy: CursorPagination


@dataclass(frozen=True, slots=True)
class CursorPagination:
    """Strategy: ``?cursor=TOKEN&limit=N``, keyset pages with signed cursors.

    The cursor is signed with ``secret`` (at least 32 bytes) and bound to the
    table, the ordering and the client filters of the query, so a changed or
    foreign token is a 422, never a 500. It is signed, not encrypted: it
    carries the sort-key values of the boundary row in readable form, so do
    not order by a column whose value must stay private. Clients should treat it
    as opaque. ``ttl`` (seconds) makes cursors expire. Anything left
    out comes from the application's ``pagination`` settings when the action is
    included; values given here win."""

    page_size: int | None = None
    max_page_size: int | None = None
    secret: str | None = field(default=None, repr=False)
    ttl: int | None = None
    names: ClassVar[tuple[str, ...]] = ("cursor", "limit")

    def __post_init__(self) -> None:
        if self.page_size is not None:
            check_positive_int("page_size", self.page_size)
        if self.max_page_size is not None:
            check_positive_int("max_page_size", self.max_page_size)
        if self.page_size is not None and self.max_page_size is not None:
            PageNumberPagination.check(self.page_size, self.max_page_size)
        if self.secret is not None and len(self.secret.encode()) < MIN_SECRET:
            raise ValueError(f"secret needs at least {MIN_SECRET} bytes")
        if self.ttl is not None and self.ttl < 1:
            raise ValueError("ttl must be positive")

    def resolved(
        self,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_page_size: int = DEFAULT_MAX_PAGE_SIZE,
        secret: str | None = None,
        ttl: int | None = None,
    ) -> CursorPagination:
        """This strategy with everything left out filled from the defaults given.
        Raises ``ValueError`` when the result is invalid or has no secret."""
        size = page_size if self.page_size is None else self.page_size
        upper = max_page_size if self.max_page_size is None else self.max_page_size
        key = secret if self.secret is None else self.secret
        if key is None:
            raise ValueError(
                "cursor pagination needs a secret: set CursorPagination(secret=...) "
                "or pagination.cursor_secret in the settings"
            )
        PageNumberPagination.check(size, upper)
        return CursorPagination(size, upper, key, ttl if self.ttl is None else self.ttl)

    @property
    def limits(self) -> tuple[int, int]:
        size = DEFAULT_PAGE_SIZE if self.page_size is None else self.page_size
        upper = (
            DEFAULT_MAX_PAGE_SIZE if self.max_page_size is None else self.max_page_size
        )
        return size, upper

    def parse(self, query: dict[str, list[str]]) -> CursorParams:
        default_size, upper = self.limits
        size, token, errors = core.parse_cursor_params(query, default_size, upper)
        if errors:
            raise ValidationError([ErrorDetail(*err) for err in errors])
        return CursorParams(size, token, self)

    @staticmethod
    def token(query: dict[str, list[str]], errors: list[ErrorDetail]) -> str | None:
        values = query.get("cursor")
        if values is None:
            return None
        if len(values) != 1 or not 0 < len(values[0]) <= MAX_TOKEN:
            errors.append(ErrorDetail("cursor", "invalid", "invalid cursor"))
            return None
        return values[0]

    def codec(self, fingerprint: bytes) -> core._CursorCodec:
        if self.secret is None:
            raise ValueError("an unresolved CursorPagination has no secret")
        return core._CursorCodec(self.secret.encode(), fingerprint, self.ttl)


@dataclass(frozen=True, slots=True)
class CursorPage[T]:
    """One keyset page: ``next``/``previous`` are cursors, or ``None`` at an end."""

    items: list[T]
    next: str | None
    previous: str | None
    page_size: int

    def map[U](self, convert: Callable[[T], U]) -> CursorPage[U]:
        items = [convert(item) for item in self.items]
        return CursorPage(items, self.next, self.previous, self.page_size)

    def dump(self) -> dict[str, object]:
        return {
            "items": [encode(item) for item in self.items],
            "next": self.next,
            "previous": self.previous,
            "page_size": self.page_size,
        }

    def wire_form(self) -> dict[str, object]:
        """What ``dump()`` shows with the items left as objects: the JSON
        encoder writes them itself, so its wire options reach their datetimes."""
        return {
            "items": self.items,
            "next": self.next,
            "previous": self.previous,
            "page_size": self.page_size,
        }


@dataclass(frozen=True, slots=True)
class OffsetParams:
    """Validated request for one limit/offset window."""

    limit: int
    offset: int
    stable: bool = True

    @property
    def page_size(self) -> int:
        return self.limit


@dataclass(frozen=True, slots=True)
class OffsetPage[T]:
    """One limit/offset slice of results plus the total row count."""

    items: list[T]
    limit: int
    offset: int
    total: int
    envelope: Callable[[OffsetPage[Any]], object] | None = None

    def map[U](self, convert: Callable[[T], U]) -> OffsetPage[U]:
        items = [convert(item) for item in self.items]
        return OffsetPage(items, self.limit, self.offset, self.total, self.envelope)

    def dump(self) -> object:
        if self.envelope is not None:
            return encode(self.envelope(self))
        return {
            "items": [encode(item) for item in self.items],
            "limit": self.limit,
            "offset": self.offset,
            "total": self.total,
        }

    def wire_form(self) -> object:
        """What ``dump()`` shows with the items left as objects: the JSON
        encoder writes them itself, so its wire options reach their datetimes."""
        if self.envelope is not None:
            return self.envelope(self)
        return {
            "items": self.items,
            "limit": self.limit,
            "offset": self.offset,
            "total": self.total,
        }


@dataclass(frozen=True, slots=True)
class LimitOffsetPagination:
    """Strategy: ``?limit=N&offset=M`` with an upper bound on ``limit``.

    Pass ``max_limit=MAX_NUMBER`` to lift the limit ceiling to the engine's
    integer limit (1 000 000 000). ``max_number`` bounds ``offset`` (defaults
    to ``MAX_NUMBER``). ``stable=False`` preserves the queryset's ``ORDER BY``
    without appending a primary-key tie-breaker. ``coerce=Coerce.LAX`` as in
    ``PageNumberPagination``.
    """

    limit: int | None = None
    max_limit: int | None = None
    cap_limit: bool = False
    envelope: Callable[[OffsetPage[Any]], object] | None = None
    coerce: Coerce = Coerce.STRICT
    stable: bool = True
    max_number: int = MAX_NUMBER
    names: ClassVar[tuple[str, ...]] = ("limit", "offset")

    def __post_init__(self) -> None:
        check_coerce(self.coerce)
        check_bool("stable", self.stable)
        check_positive_int("max_number", self.max_number)
        if self.limit is not None:
            check_positive_int("limit", self.limit)
        if self.max_limit is not None:
            check_positive_int("max_limit", self.max_limit)
        if self.limit is not None and self.max_limit is not None:
            PageNumberPagination.check(self.limit, self.max_limit)

    @property
    def limits(self) -> tuple[int, int]:
        size = DEFAULT_PAGE_SIZE if self.limit is None else self.limit
        upper = DEFAULT_MAX_PAGE_SIZE if self.max_limit is None else self.max_limit
        return size, upper

    def sizes(self) -> tuple[int, int]:
        return self.resolved().limits

    def resolved(
        self,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_page_size: int = DEFAULT_MAX_PAGE_SIZE,
    ) -> LimitOffsetPagination:
        size = page_size if self.limit is None else self.limit
        upper = max_page_size if self.max_limit is None else self.max_limit
        PageNumberPagination.check(size, upper)
        return LimitOffsetPagination(
            size,
            upper,
            cap_limit=self.cap_limit,
            envelope=self.envelope,
            coerce=self.coerce,
            stable=self.stable,
            max_number=self.max_number,
        )

    def parse(self, query: dict[str, list[str]]) -> OffsetParams:
        default_size, upper = self.sizes()
        errors: list[ErrorDetail] = []
        limit_upper = MAX_NUMBER if self.cap_limit else upper
        query = read_query(query, self.names, self.coerce)
        limit = PageNumberPagination.number(
            query, "limit", default_size, limit_upper, errors
        )
        offset = _non_negative_number(query, "offset", 0, self.max_number, errors)
        if errors:
            raise ValidationError(errors)
        if self.cap_limit and limit > upper:
            limit = upper
        return OffsetParams(limit, offset, stable=self.stable)


def _is_negative_int(raw: str) -> bool:
    return (
        raw.startswith("-")
        and len(raw) > 1
        and raw[1:].isascii()
        and raw[1:].isdigit()
        and any(ch != "0" for ch in raw[1:])
    )


def _non_negative_number(
    query: dict[str, list[str]],
    name: str,
    default: int,
    upper: int,
    errors: list[ErrorDetail],
) -> int:
    values = query.get(name)
    if values is None:
        return default
    if len(values) != 1:
        code, msg = (
            ("duplicate", "given more than once")
            if len(values) > 1
            else ("type", "expected a non-negative integer")
        )
        errors.append(query_problem(name, code, msg, minimum=0, upper=upper))
        return default
    raw = values[0]
    digits = raw.isascii() and raw.isdigit()
    short = digits and len(raw) <= MAX_DIGITS
    if _is_negative_int(raw):
        errors.append(
            query_problem(name, "ge", "must be at least 0", minimum=0, upper=upper)
        )
    elif not digits:
        errors.append(
            query_problem(
                name, "type", "expected a non-negative integer", minimum=0, upper=upper
            )
        )
    elif not short or int(raw) > upper:
        errors.append(
            query_problem(
                name, "le", f"must be at most {upper}", minimum=0, upper=upper
            )
        )
    else:
        return int(raw)
    return default


@dataclass(frozen=True, slots=True)
class Page[T]:
    """One page of results plus the totals needed to navigate."""

    items: list[T]
    page: int
    page_size: int
    total: int
    envelope: Callable[[Page[Any]], object] | None = None

    @property
    def pages(self) -> int:
        """Number of pages; 0 for an empty collection."""
        return -(-self.total // self.page_size)

    @classmethod
    def of(cls, rows: Sequence[T], params: PageParams) -> Page[T]:
        """Slice an in-memory sequence. Pages past the end are empty."""
        window = rows[params.offset : params.offset + params.page_size]
        return cls(list(window), params.page, params.page_size, len(rows))

    def map[U](self, convert: Callable[[T], U]) -> Page[U]:
        items = [convert(item) for item in self.items]
        return Page(items, self.page, self.page_size, self.total, self.envelope)

    def dump(self) -> object:
        if self.envelope is not None:
            return encode(self.envelope(self))
        return {
            "items": [encode(item) for item in self.items],
            "page": self.page,
            "page_size": self.page_size,
            "total": self.total,
            "pages": self.pages,
        }

    def wire_form(self) -> object:
        """What ``dump()`` shows with the items left as objects: the JSON
        encoder writes them itself, so its wire options reach their datetimes."""
        if self.envelope is not None:
            return self.envelope(self)
        return {
            "items": self.items,
            "page": self.page,
            "page_size": self.page_size,
            "total": self.total,
            "pages": self.pages,
        }


Pagination = PageNumberPagination | LimitOffsetPagination | CursorPagination
