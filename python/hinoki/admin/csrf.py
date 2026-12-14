"""CSRF protection for the admin's forms.

A token is ``<nonce>.<mac>`` where the MAC is HMAC-SHA256 over the signed-in
subject and the nonce, keyed by a server secret. It travels twice, in a hidden
form field and in a ``hinoki_csrf`` cookie (``SameSite=Strict``, ``HttpOnly``).
A POST is accepted only when the field equals the cookie, the MAC verifies for
the *current* subject, and the browser's ``Origin`` / ``Sec-Fetch-Site`` (when
sent) say the request came from this site. A token invented by an attacker, for
example through a cookie set from a sibling subdomain, fails the MAC.

Before sign-in the subject is the constant ``!sign-in``, so the MAC proves only that
the server issued the token, not whose browser it was issued to: anyone can fetch a
valid pair from the sign-in page. What stops a forged sign-in is that the request must
also carry the matching cookie, which ``SameSite=Strict`` keeps cross-site pages from
sending, and the ``Origin`` / ``Sec-Fetch-Site`` check. The worst a forged sign-in
can do is sign the victim in as the attacker (login CSRF).
"""

from __future__ import annotations

import hmac
import time
from typing import Literal

from hinoki import core
from hinoki.fields import SecretInput, secret_keys
from hinoki.http.request import Request
from hinoki.http.response import set_cookie
from hinoki.http.security import same_site_origin

COOKIE = "hinoki_csrf"
FIELD = "csrf"
CONFIRM_FIELD = "_confirmed"
CONFIRM_TTL = 600
CONFIRM_INVALID = "The confirmation is invalid. Reload and try again."
CONFIRM_EXPIRED = "The confirmation expired; confirm again."
CONFIRM_USED = "This confirmation has already been used. Submit the form again."
MIN_SECRET = 32
_CONFIRM_PARTS = 3


def csrf_nonce(token: str) -> str:
    """The nonce prefix of a ``<nonce>.<mac>`` CSRF token."""
    return token.partition(".")[0]


class Csrf:
    """Token issue and verification for one admin."""

    def __init__(self, secret: SecretInput, cookie: str = COOKIE) -> None:
        self.cookie = cookie
        self.keys = secret_keys(secret, min_bytes=MIN_SECRET, label="the admin secret")
        self.key = self.keys[0]

    def mac(self, subject: str, nonce: str) -> str:
        return core.csrf_mac(self.key, subject, nonce)

    def mint(self, subject: str) -> str:
        return core.csrf_mint(self.key, subject)

    def genuine(self, token: str, subject: str) -> bool:
        return any(core.csrf_verify(key, token, subject) for key in self.keys)

    def issue(self, request: Request, subject: str) -> tuple[str, bool]:
        """``(token, is_new)``: reuse a cookie signed by the active key, else mint."""
        existing = request.COOKIES.get(self.cookie, "")
        if core.csrf_verify(self.key, existing, subject):
            return existing, False
        return self.mint(subject), True

    def valid(self, request: Request, subject: str) -> bool:
        """Cookie equals field, the MAC is ours for this subject, same site."""
        cookie = request.COOKIES.get(self.cookie, "")
        sent = request.POST.get(FIELD, "")
        return (
            same_site(request)
            and hmac.compare_digest(cookie.encode(), sent.encode())
            and self.genuine(cookie, subject)
        )

    def confirm_token(self, subject: str, nonce: str, purpose: str) -> str:
        """Signed confirmation token ``v1.<exp>.<mac>`` for subject, nonce, purpose."""
        exp = int(time.time()) + CONFIRM_TTL
        payload = (
            f"hinoki-confirm\x00{subject}\x00{nonce}\x00{purpose}\x00{exp}"
        ).encode()
        mac = core.hmac_sha256_hex(self.key, payload)
        return f"v1.{exp}.{mac}"

    def confirm_check(
        self, token: str, subject: str, nonce: str, purpose: str
    ) -> Literal["ok", "expired", "invalid"]:
        """Verify MAC against all keys before checking the 10-minute expiry."""
        parts = token.split(".")
        if len(parts) != _CONFIRM_PARTS:
            return "invalid"
        version, exp_text, mac = parts
        valid_shape = (
            version == "v1"
            and bool(exp_text)
            and exp_text.isascii()
            and exp_text.isdigit()
            and bool(mac)
        )
        payload = (
            f"hinoki-confirm\x00{subject}\x00{nonce}\x00{purpose}\x00{exp_text}"
        ).encode()
        if not valid_shape or not any(
            core.hmac_sha256_verify(key, payload, mac) for key in self.keys
        ):
            return "invalid"
        return "expired" if int(time.time()) >= int(exp_text) else "ok"


def same_site(request: Request) -> bool:
    """Refuse requests the browser says are cross-site; absent headers pass (the
    MAC check still applies)."""
    return same_site_origin(
        request.headers.get("origin"),
        request.headers.get("sec-fetch-site", ""),
        request.host,
        request.scheme,
    )


def cookie_header(
    request: Request,
    token: str,
    prefix: str,
    *,
    secure: bool | None = None,
    name: str = COOKIE,
) -> tuple[str, str]:
    """The ``set-cookie`` header; ``secure=None`` follows the request scheme (set
    it explicitly behind a TLS-terminating proxy)."""
    return set_cookie(
        name,
        token,
        path=prefix or "/",
        http_only=True,
        secure=request.scheme == "https" if secure is None else secure,
        same_site="Strict",
    )
