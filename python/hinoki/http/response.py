"""An explicit HTTP answer: ``return Response(303, headers={"location": "/x"})``.

A handler returns a ``Response`` when it needs a status, headers (redirects,
cookies) or a body of its own; it bypasses the renderers. Everything is
validated when the ``Response`` is built, so a bad header fails in the handler
(a 500 with a request id) instead of corrupting the response.

An answer that signals failure should be an exception, not a ``Response``: an
``atomic=True`` action commits when the handler returns, whatever the status of
the ``Response``. Raise an ``APIError(..., commit=True)`` when the writes must be
kept and the error answered.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from copy import copy
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime, formatdate
from typing import Literal, Self

from hinoki import core
from hinoki.runtime.responses import BODYLESS
from hinoki.settings import CookieFormat

RESERVED = {"content-length", "transfer-encoding", "connection", "x-request-id"}
SAME_SITE = {"Strict", "Lax", "None"}
MIN_STATUS, MAX_STATUS = 200, 599
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
EPOCH = "Thu, 01 Jan 1970 00:00:00 GMT"

ResponseHeaders = Mapping[str, str] | Sequence[tuple[str, str]]


def encode_header(name: str, value: str) -> tuple[bytes, bytes]:
    return core.encode_header(name, value)


@dataclass(frozen=True, slots=True)
class Cookie:
    """One cookie set on a ``Response``: the header at ``index`` is written from
    it, so the app's ``wire.cookie_format`` can write it again."""

    index: int
    name: str
    value: str
    path: str
    domain: str | None
    max_age: int | None
    expires: str | None
    secure: bool
    http_only: bool
    same_site: str | None

    def header(self, django: bool) -> tuple[bytes, bytes]:
        expires = self.expires
        if django and expires is None and self.max_age is not None:
            expires = formatdate(time.time() + self.max_age, usegmt=True)
        name, value = core.set_cookie_header(
            self.name,
            self.value,
            path=self.path,
            max_age=self.max_age,
            http_only=self.http_only,
            secure=self.secure,
            same_site=self.same_site,
            domain=self.domain,
            expires=expires,
            django=django,
        )
        return encode_header(name, value)


def http_date(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("expires must be a timezone-aware datetime")
    return format_datetime(moment.astimezone(UTC), usegmt=True)


class Response:
    """Status, headers and body chosen by the handler."""

    __slots__ = ("body", "cookies", "headers", "status")

    def __init__(
        self,
        status: int = 200,
        body: bytes | str = b"",
        headers: ResponseHeaders = (),
        content_type: str | None = None,
    ) -> None:
        if not MIN_STATUS <= status <= MAX_STATUS:
            raise ValueError(f"invalid HTTP status {status}")
        raw = body.encode() if isinstance(body, str) else bytes(body)
        if raw and status in BODYLESS:
            raise ValueError(f"status {status} cannot have a body")
        items = list(headers.items() if isinstance(headers, Mapping) else headers)
        if content_type is not None:
            items.append(("content-type", content_type))
        self.status = status
        self.body = raw
        self.cookies: tuple[Cookie, ...] = ()
        self.headers = [encode_header(name, value) for name, value in items]

    @classmethod
    def raw(
        cls, status: int, body: bytes, headers: Sequence[tuple[bytes, bytes]]
    ) -> Response:
        """A response from encoded parts, checked like one built from text: a
        framing or server header, a bad name or a CR/LF in a value raise
        ``ValueError``. Header names are lowercased."""
        if not MIN_STATUS <= status <= MAX_STATUS:
            raise ValueError(f"invalid HTTP status {status}")
        if body and status in BODYLESS:
            raise ValueError(f"status {status} cannot have a body")
        response = cls.__new__(cls)
        response.status = status
        response.body = bytes(body)
        response.cookies = ()
        response.headers = [
            encode_header(name.decode("latin-1"), value.decode("latin-1"))
            for name, value in headers
        ]
        return response

    def with_header(self, name: str, value: str) -> Response:
        """A copy with one more header. It keeps the class and, for a streamed
        answer, the source of the body."""
        header = encode_header(name, value)
        duplicate = copy(self)
        duplicate.headers = [*self.headers, header]
        return duplicate

    def set_cookie(  # noqa: PLR0913 - one keyword per cookie attribute
        self,
        name: str,
        value: str,
        *,
        max_age: int | None = None,
        expires: datetime | None = None,
        path: str = "/",
        domain: str | None = None,
        secure: bool = True,
        http_only: bool = True,
        same_site: Literal["Strict", "Lax", "None"] | None = "Lax",
    ) -> Self:
        """A copy with one more ``Set-Cookie`` header; calling it again for the
        same name keeps every header (a browser keeps the last).

        The name must be a token and the value cookie-safe (no space, quote,
        comma, semicolon or backslash); an empty value is allowed. ``expires``
        must be timezone-aware. ``same_site="None"`` requires ``secure``. A bad
        value raises ``ValueError`` here, in the handler."""
        cookie = Cookie(
            len(self.headers),
            name,
            value,
            path,
            domain,
            None if max_age is None else int(max_age),
            None if expires is None else http_date(expires),
            secure,
            http_only,
            same_site,
        )
        return self._with_cookie(cookie)

    def delete_cookie(
        self,
        name: str,
        *,
        path: str = "/",
        domain: str | None = None,
        same_site: Literal["Strict", "Lax", "None"] | None = None,
        secure: bool = False,
    ) -> Self:
        """A copy that tells the browser to drop the cookie: an empty value, an
        expiry in 1970 and ``Max-Age=0``. ``path`` and ``domain`` must match
        the ones the cookie was set with."""
        cookie = Cookie(
            len(self.headers),
            name,
            "",
            path,
            domain,
            0,
            EPOCH,
            secure,
            name.startswith(("__Http-", "__Host-Http-")),
            same_site,
        )
        return self._with_cookie(cookie)

    def _with_cookie(self, cookie: Cookie) -> Self:
        duplicate = copy(self)
        duplicate.headers = [*self.headers, cookie.header(False)]
        duplicate.cookies = (*self.cookies, cookie)
        return duplicate

    def headers_in(self, cookie_format: CookieFormat) -> list[tuple[bytes, bytes]]:
        """The headers with every cookie written in ``cookie_format``; the
        stored list itself when there is nothing to rewrite."""
        if not self.cookies or cookie_format is CookieFormat.STANDARD:
            return self.headers
        headers = list(self.headers)
        for cookie in self.cookies:
            headers[cookie.index] = cookie.header(True)
        return headers


class Redirect(Response):
    """A redirect: ``return Redirect("/login", status=303)``.

    ``status`` is 301, 302, 303, 307 or 308. By default the target must be a
    relative reference (``/path``, ``path``, ``?query``, ``#fragment``): a
    scheme, a host, ``//host``, a backslash, a space or a control character
    raises ``ValueError``, so a redirect built from user input cannot leave the
    site. Pass ``allow_external=True`` to send the browser to an ``http://``,
    ``https://`` or ``//host`` URL you chose yourself; even then, spaces and
    control characters (header injection) are refused."""

    __slots__ = ()

    def __init__(
        self,
        url: str,
        status: int = 302,
        *,
        allow_external: bool = False,
        headers: ResponseHeaders = (),
    ) -> None:
        if status not in REDIRECT_STATUSES:
            raise ValueError("redirect status must be 301, 302, 303, 307 or 308")
        check_redirect_target(url, allow_external)
        items = list(headers.items() if isinstance(headers, Mapping) else headers)
        if any(name.lower() == "location" for name, _ in items):
            raise ValueError("redirect headers cannot include Location")
        super().__init__(status, b"", [("location", url), *items])


def check_redirect_target(url: str, allow_external: bool) -> None:
    if not url or any(ch <= " " or ch in "\x7f\\" for ch in url):
        raise ValueError(
            "redirect url must not be empty or hold a space, backslash or control "
            "character (percent-encode it)"
        )
    if url.startswith("//") or url.lower().startswith(("http://", "https://")):
        if not allow_external:
            raise ValueError(
                "redirect url must be relative; pass allow_external=True to "
                "leave the site"
            )
    elif ":" in url.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]:
        raise ValueError("redirect url must be relative or http(s)")


class HTML(Response):
    """An HTML page: ``return HTML("<!doctype html><p>Done.</p>")``, with
    ``Content-Type: text/html; charset=utf-8``. The body is sent as it is:
    escape any user text yourself."""

    __slots__ = ()

    def __init__(
        self, body: str, status: int = 200, headers: ResponseHeaders = ()
    ) -> None:
        items = list(headers.items() if isinstance(headers, Mapping) else headers)
        if any(name.lower() == "content-type" for name, _ in items):
            raise ValueError("HTML headers cannot include Content-Type")
        super().__init__(status, body, items, content_type="text/html; charset=utf-8")


def set_cookie(
    name: str,
    value: str,
    *,
    path: str = "/",
    max_age: int | None = None,
    http_only: bool = True,
    secure: bool = True,
    same_site: str = "Lax",
) -> tuple[str, str]:
    """A ``("set-cookie", ...)`` header for ``Response(headers=[...])``. The name
    must be a token and the value cookie-safe (no space, quote, comma,
    semicolon or backslash); encode richer data yourself."""
    return core.set_cookie_header(
        name,
        value,
        path=path,
        max_age=None if max_age is None else int(max_age),
        http_only=http_only,
        secure=secure,
        same_site=same_site,
    )


__all__ = ["HTML", "Redirect", "Response", "ResponseHeaders", "set_cookie"]
