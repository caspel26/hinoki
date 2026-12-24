"""Pagination: page-number and keyset (cursor) parameters, strategies and pages."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal, Self, cast

from hinoki import core
from hinoki.errors import ErrorDetail, ValidationError
from hinoki.schema import Coerce, Schema, encode

__all__ = [
    "MAX_NUMBER",
    "CursorPage",
    "CursorPagination",
    "CursorParams",
    "ItemsPage",
    "LimitOffsetPagination",
    "OffsetPage",
    "OffsetParams",
    "Page",
    "PageNumberPagination",
    "PageParams",
    "Pagination",
]

MIN_SECRET = 32  # bytes; the Rust codec enforces the same floor
MAX_LOOSE = 64  # characters; a longer value is never converted
DEFAULT_PAGE_SIZE = 20
MAX_NUMBER = 1_000_000_000  # the largest page number accepted
MAX_SQL_OFFSET = (1 << 63) - 1  # signed 64-bit SQL OFFSET ceiling
MAX_DIGITS = 18
DEFAULT_MAX_PAGE_SIZE = 100
OverflowAction = Literal["reject", "clamp"]
RepeatedAction = Literal["reject", "last"]


class ItemsPage[T](Schema):
    """Standard ``{"items": [...], "count": N}`` pagination envelope."""

    items: list[T]
    count: int

    @classmethod
    def from_page(cls, page: Page[Any] | OffsetPage[Any]) -> Self:
        return cls(items=page.items, count=page.total)


def _strip_integral_decimal(text: str) -> str:
    head, sep, frac = text.partition(".")
    if sep != "." or not frac or not all(ch == "0" for ch in frac):
        return text
    digits = head[1:] if head.startswith("-") else head
    return head if digits.isascii() and digits.isdigit() else text


def _canonicalize_lax_int(text: str, *, lax: bool, integral_decimal: bool) -> str:
    if (
        (lax or integral_decimal)
        and text.startswith("-")
        and len(text) > 1
        and all(ch == "0" for ch in text[1:])
    ):
        return "0"
    if lax and text.isascii() and text.isdigit():
        return text.lstrip("0") or "0"
    return text


def _normalize_query_int(raw: str, *, lax: bool, integral_decimal: bool) -> str:
    """Normalize bounded query integer text for ``Coerce.LAX`` and
    ``integral_decimal=True`` without evaluating arbitrary integers."""
    if len(raw) > MAX_LOOSE:
        return raw
    text = raw.strip() if lax else raw
    if (
        lax
        and text.startswith("+")
        and len(text) > 1
        and text[1].isascii()
        and text[1].isdigit()
    ):
        text = text[1:]
    if integral_decimal:
        text = _strip_integral_decimal(text)
    return _canonicalize_lax_int(text, lax=lax, integral_decimal=integral_decimal)


def loose_integer(raw: str) -> str:
    """``raw`` as plain digits when a lax ``Schema`` reads an integer in it,
    else unchanged, for the strict checks to refuse."""
    return _normalize_query_int(raw, lax=True, integral_decimal=False)


def read_query(
    query: dict[str, list[str]],
    names: tuple[str, ...],
    coerce: Coerce,
    *,
    integral_decimal: bool = False,
) -> dict[str, list[str]]:
    lax = coerce is Coerce.LAX
    if not lax and not integral_decimal:
        return query
    normalized = {
        name: [
            _normalize_query_int(raw, lax=lax, integral_decimal=integral_decimal)
            for raw in query[name]
        ]
        for name in names
        if name in query
    }
    return {**query, **normalized}


def check_coerce(coerce: object) -> None:
    if type(coerce) is not Coerce:
        raise TypeError("coerce must be a Coerce member")


def check_bool(name: str, value: object) -> None:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a bool")


def check_overflow(value: object) -> None:
    if not isinstance(value, str):
        raise TypeError("on_overflow must be 'reject' or 'clamp'")
    if value not in {"reject", "clamp"}:
        raise ValueError("on_overflow must be 'reject' or 'clamp'")


def check_repeated(value: object) -> None:
    if not isinstance(value, str):
        raise TypeError("repeated must be 'reject' or 'last'")
    if value not in {"reject", "last"}:
        raise ValueError("repeated must be 'reject' or 'last'")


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
    overflow: bool = False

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
    ``on_overflow="clamp"`` clamps ``page_size`` above ``max_page_size`` to
    ``max_page_size`` and answers an empty ``200`` page when ``page`` exceeds
    ``max_number`` without sending an overflowing offset to the database.
    ``stable=False`` leaves the queryset's ``ORDER BY`` as-is instead of
    appending the primary key as a tie-breaker. ``coerce=Coerce.LAX`` also
    reads the integers a lax ``Schema`` reads, such as ``" 2 "`` and ``"+2"``.
    """

    page_size: int | None = None
    max_page_size: int | None = None
    cap_page_size: bool = False
    envelope: Callable[[Page[Any]], object] | type[ItemsPage[Any]] | None = None
    coerce: Coerce = Coerce.STRICT
    stable: bool = True
    max_number: int = MAX_NUMBER
    on_overflow: OverflowAction = "reject"
    repeated: RepeatedAction = "reject"
    integral_decimal: bool = False
    names: ClassVar[tuple[str, ...]] = ("page", "page_size")

    def __post_init__(self) -> None:
        check_coerce(self.coerce)
        check_bool("stable", self.stable)
        check_bool("integral_decimal", self.integral_decimal)
        check_overflow(self.on_overflow)
        check_repeated(self.repeated)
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
            on_overflow=self.on_overflow,
            repeated=self.repeated,
            integral_decimal=self.integral_decimal,
        )

    def parse(self, query: dict[str, list[str]]) -> PageParams:
        """Read and validate the query; every problem is reported at once."""
        default_size, upper = self.sizes()
        clamp = self.on_overflow == "clamp"
        parse_upper = MAX_NUMBER if self.cap_page_size and not clamp else upper
        query = read_query(
            query,
            self.names,
            self.coerce,
            integral_decimal=self.integral_decimal,
        )
        if (
            not clamp
            and self.max_number == MAX_NUMBER
            and self.repeated == "reject"
            and not self.integral_decimal
        ):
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
            overflow = False
        else:
            details: list[ErrorDetail] = []
            page, overflow = _parse_bounded(
                query,
                "page",
                1,
                (1, self.max_number),
                details,
                clamp=clamp,
                repeated=self.repeated,
            )
            size, _ = _parse_bounded(
                query,
                "page_size",
                default_size,
                (1, parse_upper),
                details,
                clamp=clamp,
                repeated=self.repeated,
            )
            if details:
                raise ValidationError(details)
        if (self.cap_page_size or clamp) and size > upper:
            size = upper
        return PageParams(page, size, stable=self.stable, overflow=overflow)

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
            raise ValidationError(
                [
                    query_problem(
                        *err,
                        minimum=1,
                        upper=upper if err[0] == "limit" else MAX_TOKEN,
                    )
                    for err in errors
                ]
            )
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
    overflow: bool = False

    @property
    def page_size(self) -> int:
        return self.limit


def _eval_envelope(
    envelope: Callable[[Any], object] | type[Schema],
    page: Page[Any] | OffsetPage[Any],
) -> object:
    if isinstance(envelope, type) and issubclass(envelope, Schema):
        if envelope.is_generic():
            return {"items": page.items, "count": page.total}
        from_page = getattr(envelope, "from_page", None)
        if callable(from_page):
            return from_page(page)
    return cast("Callable[[Any], object]", envelope)(page)


@dataclass(frozen=True, slots=True)
class OffsetPage[T]:
    """One limit/offset slice of results plus the total row count."""

    items: list[T]
    limit: int
    offset: int
    total: int
    envelope: Callable[[OffsetPage[Any]], object] | type[ItemsPage[Any]] | None = None

    def map[U](self, convert: Callable[[T], U]) -> OffsetPage[U]:
        items = [convert(item) for item in self.items]
        return OffsetPage(items, self.limit, self.offset, self.total, self.envelope)

    def _build_envelope(self) -> object:
        assert self.envelope is not None  # noqa: S101 - caller checks
        return _eval_envelope(self.envelope, self)

    def dump(self) -> object:
        if self.envelope is not None:
            return encode(self._build_envelope())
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
            return self._build_envelope()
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
    to ``MAX_NUMBER``). ``on_overflow="clamp"`` clamps ``limit`` above
    ``max_limit`` to ``max_limit`` and answers an empty ``200`` page when
    ``offset`` exceeds ``max_number`` without sending an overflowing offset to
    the database. ``stable=False`` preserves the queryset's ``ORDER BY``
    without appending a primary-key tie-breaker. ``coerce=Coerce.LAX`` as in
    ``PageNumberPagination``.
    """

    limit: int | None = None
    max_limit: int | None = None
    cap_limit: bool = False
    envelope: Callable[[OffsetPage[Any]], object] | type[ItemsPage[Any]] | None = None
    coerce: Coerce = Coerce.STRICT
    stable: bool = True
    max_number: int = MAX_NUMBER
    on_overflow: OverflowAction = "reject"
    repeated: RepeatedAction = "reject"
    integral_decimal: bool = False
    names: ClassVar[tuple[str, ...]] = ("limit", "offset")

    def __post_init__(self) -> None:
        check_coerce(self.coerce)
        check_bool("stable", self.stable)
        check_bool("integral_decimal", self.integral_decimal)
        check_overflow(self.on_overflow)
        check_repeated(self.repeated)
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
            on_overflow=self.on_overflow,
            repeated=self.repeated,
            integral_decimal=self.integral_decimal,
        )

    def parse(self, query: dict[str, list[str]]) -> OffsetParams:
        default_size, upper = self.sizes()
        errors: list[ErrorDetail] = []
        clamp = self.on_overflow == "clamp"
        limit_upper = MAX_NUMBER if self.cap_limit and not clamp else upper
        query = read_query(
            query,
            self.names,
            self.coerce,
            integral_decimal=self.integral_decimal,
        )
        limit, _ = _parse_bounded(
            query,
            "limit",
            default_size,
            (1, limit_upper),
            errors,
            clamp=clamp,
            repeated=self.repeated,
        )
        offset, overflow = _parse_bounded(
            query,
            "offset",
            0,
            (0, self.max_number),
            errors,
            clamp=clamp,
            repeated=self.repeated,
        )
        if errors:
            raise ValidationError(errors)
        if (self.cap_limit or clamp) and limit > upper:
            limit = upper
        return OffsetParams(limit, offset, stable=self.stable, overflow=overflow)


def _is_negative_int(raw: str) -> bool:
    return (
        raw.startswith("-")
        and len(raw) > 1
        and raw[1:].isascii()
        and raw[1:].isdigit()
        and any(ch != "0" for ch in raw[1:])
    )


def _wrong_arity_problem(
    name: str, count: int, minimum: int, upper: int
) -> ErrorDetail:
    expected = (
        "expected a positive integer"
        if minimum == 1
        else "expected a non-negative integer"
    )
    code, msg = (
        ("duplicate", "given more than once") if count > 1 else ("type", expected)
    )
    return query_problem(name, code, msg, minimum=minimum, upper=upper)


def _parse_bounded_raw(
    raw: str,
    name: str,
    default: int,
    upper: int,
    errors: list[ErrorDetail],
    *,
    minimum: int,
    clamp: bool,
) -> tuple[int, bool]:
    digits = raw.isascii() and raw.isdigit()
    short = digits and len(raw) <= MAX_DIGITS
    if _is_negative_int(raw) or (short and int(raw) < minimum):
        errors.append(
            query_problem(
                name, "ge", f"must be at least {minimum}", minimum=minimum, upper=upper
            )
        )
        return default, False
    if not digits:
        expected = (
            "expected a positive integer"
            if minimum == 1
            else "expected a non-negative integer"
        )
        errors.append(
            query_problem(name, "type", expected, minimum=minimum, upper=upper)
        )
        return default, False
    if not short or int(raw) > upper:
        if not clamp:
            errors.append(
                query_problem(
                    name, "le", f"must be at most {upper}", minimum=minimum, upper=upper
                )
            )
        return (upper, True) if clamp else (default, False)
    return int(raw), False


def _parse_bounded(
    query: dict[str, list[str]],
    name: str,
    default: int,
    bounds: tuple[int, int],
    errors: list[ErrorDetail],
    *,
    clamp: bool,
    repeated: RepeatedAction = "reject",
) -> tuple[int, bool]:
    minimum, upper = bounds
    values = query.get(name)
    if values is None:
        return default, False
    if len(values) == 0:
        errors.append(_wrong_arity_problem(name, 0, minimum, upper))
        return default, False
    if len(values) > 1 and repeated == "reject":
        errors.append(_wrong_arity_problem(name, len(values), minimum, upper))
        return default, False
    return _parse_bounded_raw(
        values[-1], name, default, upper, errors, minimum=minimum, clamp=clamp
    )


def _non_negative_number(
    query: dict[str, list[str]],
    name: str,
    default: int,
    upper: int,
    errors: list[ErrorDetail],
) -> int:
    value, _ = _parse_bounded(query, name, default, (0, upper), errors, clamp=False)
    return value


@dataclass(frozen=True, slots=True)
class Page[T]:
    """One page of results plus the totals needed to navigate."""

    items: list[T]
    page: int
    page_size: int
    total: int
    envelope: Callable[[Page[Any]], object] | type[ItemsPage[Any]] | None = None

    @property
    def pages(self) -> int:
        """Number of pages; 0 for an empty collection."""
        return -(-self.total // self.page_size)

    @classmethod
    def of(cls, rows: Sequence[T], params: PageParams) -> Page[T]:
        """Slice an in-memory sequence. Pages past the end are empty."""
        if params.overflow:
            return cls([], params.page, params.page_size, len(rows))
        window = rows[params.offset : params.offset + params.page_size]
        return cls(list(window), params.page, params.page_size, len(rows))

    def map[U](self, convert: Callable[[T], U]) -> Page[U]:
        items = [convert(item) for item in self.items]
        return Page(items, self.page, self.page_size, self.total, self.envelope)

    def _build_envelope(self) -> object:
        assert self.envelope is not None  # noqa: S101 - caller checks
        return _eval_envelope(self.envelope, self)

    def dump(self) -> object:
        if self.envelope is not None:
            return encode(self._build_envelope())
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
            return self._build_envelope()
        return {
            "items": self.items,
            "page": self.page,
            "page_size": self.page_size,
            "total": self.total,
            "pages": self.pages,
        }


Pagination = PageNumberPagination | LimitOffsetPagination | CursorPagination
