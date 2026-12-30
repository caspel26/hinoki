"""Encryption with rotating keys, HMAC and one-time codes, all computed in Rust.

``KeyRing`` seals values with AES-256-GCM; ``aead_encrypt`` writes the bare
``nonce || ciphertext || tag`` other readers expect; ``hmac_sign`` and
``hmac_verify`` are HMAC-SHA256; the ``totp_`` functions are RFC 6238 as
authenticator apps implement it (HMAC-SHA1, 6 digits, 30 seconds). Nothing here
reads settings or keeps state: you pass the keys, and you store whatever must be
remembered.

A sealed value is ``v1.<key id>.<base64url(nonce || ciphertext || tag)>``,
authenticated together with the context it was sealed for, so a value copied
somewhere else does not open.
"""

from __future__ import annotations

import base64
import binascii
import re
import secrets
import time
from collections.abc import Sequence
from typing import ClassVar, Literal, Self

from hinoki import core
from hinoki.fields import Secret, secret_bytes

KEY_BYTES = 32
KEY_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")
VERSION = "v1"
_PARTS = 3
MAX_PLAINTEXT = 65536  # bytes one value may hold; the core refuses more
# Base64 characters of the longest sealed value: plaintext, nonce and tag.
_MAX_BODY = (MAX_PLAINTEXT + 28) * 4 // 3 + 1
_MAX_TIME = 1e12  # far past any clock; a step still fits the core's integer

TOTP_STEP_SECONDS = 30
TOTP_SECRET_BYTES = 20  # the 160 bits RFC 4226 recommends
TOTP_MAX_SECRET = 128
TOTP_MAX_WINDOW = 5
TOTP_MIN_DIGITS = 6
TOTP_MAX_DIGITS = 8
TOTP_MIN_PERIOD = 10
TOTP_MAX_PERIOD = 300
TotpAlgorithm = Literal["SHA1", "SHA256", "SHA512"]


class KeyRingError(Exception):
    """A sealed value cannot be opened: unknown format, key id not in the ring, or
    the key, the context or the data changed. The message never holds a key."""


class KeyRing:
    """Keys that seal and open values: the first seals, all of them open.

    Each entry is a ``Secret`` shaped ``<key id>:<32 random bytes, URL-safe
    base64>``, for example ``k1:`` followed by ``secrets.token_urlsafe(32)``. To
    rotate, put the new key first and keep the old one until nothing sealed with
    it remains.
    """

    _name: ClassVar[str] = "key ring"
    _entry: ClassVar[str] = "a key ring entry"
    _error: ClassVar[type[KeyRingError]] = KeyRingError
    _unknown_format: ClassVar[str] = "a sealed value has an unknown format"
    _unknown_key: ClassVar[str] = "the key {kid!r} is not in the key ring"
    _unopened: ClassVar[str] = (
        "a sealed value does not open: the key, the context or the data changed"
    )

    def __init__(self, keys: Sequence[tuple[str, bytes]]) -> None:
        if not keys:
            raise ValueError("a key ring needs at least one key")
        ids = [kid for kid, _ in keys]
        if len(set(ids)) != len(ids):
            raise ValueError(f"the {self._name} key ids must be unique")
        for kid, key in keys:
            self._check_key(kid, key)
        self._keys = dict(keys)
        self.active = ids[0]

    def __repr__(self) -> str:
        return f"{type(self).__name__}({', '.join(map(repr, self._keys))})"

    @classmethod
    def parse(cls, value: Secret | Sequence[Secret]) -> Self:
        items = (value,) if isinstance(value, Secret) else tuple(value)
        return cls([cls._decode_key(item) for item in items])

    @classmethod
    def _decode_key(cls, item: Secret | str | bytes) -> tuple[str, bytes]:
        text = item.reveal() if isinstance(item, Secret) else item
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        kid, separator, material = text.partition(":")
        if not separator or not KEY_ID.fullmatch(kid):
            raise cls._malformed_entry()  # never echoed: it may be the key itself
        try:
            key = base64.urlsafe_b64decode(material + "=" * (-len(material) % 4))
        except (binascii.Error, ValueError):
            key = b""
        cls._check_key(kid, key)
        return kid, key

    @classmethod
    def _check_key(cls, kid: str, key: bytes) -> None:
        if not KEY_ID.fullmatch(kid):
            raise cls._malformed_entry()
        if len(key) != KEY_BYTES:
            raise ValueError(
                f"the {cls._name} key {kid!r} must be 32 bytes in URL-safe base64"
            )

    @classmethod
    def _malformed_entry(cls) -> ValueError:
        return ValueError(
            f"{cls._entry} is '<key id>:<key>' with a key id of 1 to 32 "
            "letters, digits, '-' or '_'"
        )

    def seal(self, plaintext: str | bytes, context: str | bytes) -> str:
        """Encrypt at most 65536 bytes for ``context``, which opening must repeat."""
        data = plaintext.encode() if isinstance(plaintext, str) else plaintext
        sealed = core.aead_seal(self._keys[self.active], _context(context), data)
        body = base64.urlsafe_b64encode(sealed).decode().rstrip("=")
        return f"{VERSION}.{self.active}.{body}"

    def keyed_hashes(self, value: str, context: str) -> list[str]:
        """The hex HMAC-SHA256 of ``value`` bound to ``context`` under every key,
        the first key's first: what a lookup of an exact value compares with."""
        message = f"{len(context)}:{context}{value}"  # no two pairs read alike
        return [hmac_sign(key, message) for key in self._keys.values()]

    @staticmethod
    def key_id_of(token: str) -> str:
        """The id of the key that sealed ``token``, or ``""`` for another format."""
        parts = token.split(".")
        return parts[1] if len(parts) == _PARTS and parts[0] == VERSION else ""

    def open(self, token: str, context: str | bytes) -> bytes:
        """The bytes ``seal`` was given, or ``KeyRingError``."""
        bound = _context(context)
        parts = token.split(".")
        if (
            len(parts) != _PARTS
            or parts[0] != VERSION
            or not KEY_ID.fullmatch(parts[1])
            or len(parts[2]) > _MAX_BODY
        ):
            raise self._error(self._unknown_format)
        key = self._keys.get(parts[1])
        if key is None:
            raise self._error(self._unknown_key.format(kid=parts[1]))
        try:
            sealed = _decode_body(parts[2])
            return core.aead_open(key, bound, sealed)
        except (binascii.Error, ValueError):
            raise self._error(self._unopened) from None

    def open_text(self, token: str, context: str | bytes) -> str:
        """``open`` for a value that was sealed from a ``str``."""
        try:
            return self.open(token, context).decode()
        except UnicodeDecodeError:
            raise self._error("a sealed value is not text") from None


def _decode_body(body: str) -> bytes:
    """Only the exact text ``seal`` wrote: the decoder alone skips other characters
    and ignores spare bits, so one value would have several spellings."""
    data = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    if base64.urlsafe_b64encode(data).decode().rstrip("=") != body:
        raise ValueError("not canonical base64")
    return data


def _context(context: str | bytes) -> bytes:
    if not context:
        raise ValueError("a key ring needs a context that says what the value is")
    return context.encode() if isinstance(context, str) else context


def _hmac_key(key: Secret | str | bytes) -> bytes:
    data = secret_bytes(key)
    if not data:
        raise ValueError("an HMAC key must not be empty")
    return data


def _message(message: str | bytes) -> bytes:
    return message.encode() if isinstance(message, str) else message


def aead_encrypt(key: bytes, plaintext: bytes, *, aad: bytes = b"") -> bytes:
    """``nonce (12) || ciphertext || tag (16)``: AES-GCM with a new random nonce,
    for a payload whose readers already fix this layout. The key's length (16,
    24 or 32 bytes) picks the AES size. ``aad`` is authenticated, not stored.
    For values only your application reads, use ``KeyRing``: it rotates keys."""
    return core.gcm_encrypt(key, plaintext, aad)


def aead_decrypt(key: bytes, sealed: bytes, *, aad: bytes = b"") -> bytes:
    """The plaintext of ``aead_encrypt``'s layout; a wrong key or ``aad`` and an
    altered or short payload are the same ``ValueError``."""
    return core.gcm_decrypt(key, sealed, aad)


def hmac_sign(key: Secret | str | bytes, message: str | bytes) -> str:
    """The HMAC-SHA256 of ``message``, in lowercase hex."""
    return core.hmac_sha256_hex(_hmac_key(key), _message(message))


def hmac_verify(key: Secret | str | bytes, message: str | bytes, mac: str) -> bool:
    """Whether ``mac`` is ``hmac_sign(key, message)``, compared in constant time."""
    secret = _hmac_key(key)
    return mac.isascii() and core.hmac_sha256_verify(secret, _message(message), mac)


def totp_secret() -> bytes:
    """A new random secret to share with one authenticator app."""
    return secrets.token_bytes(TOTP_SECRET_BYTES)


def _totp_step(secret: bytes, at: float | None, period: int, digits: int) -> int:
    # Checked here: Rust would raise OverflowError for what does not fit a u32.
    if not TOTP_MIN_DIGITS <= digits <= TOTP_MAX_DIGITS:
        raise ValueError(
            f"a TOTP code has {TOTP_MIN_DIGITS} to {TOTP_MAX_DIGITS} digits"
        )
    if not 0 < len(secret) <= TOTP_MAX_SECRET:
        raise ValueError(f"a TOTP secret is 1 to {TOTP_MAX_SECRET} bytes")
    now = time.time() if at is None else at
    if not 0 <= now < _MAX_TIME:
        raise ValueError("a TOTP time is a Unix time in seconds, not negative")
    if not TOTP_MIN_PERIOD <= period <= TOTP_MAX_PERIOD:
        raise ValueError(
            f"a TOTP period is {TOTP_MIN_PERIOD} to {TOTP_MAX_PERIOD} seconds"
        )
    return int(now) // period


def totp_code(
    secret: bytes,
    *,
    at: float | None = None,
    digits: int = 6,
    period: int = TOTP_STEP_SECONDS,
    algorithm: TotpAlgorithm = "SHA1",
) -> str:
    """The code of ``secret`` at ``at`` (Unix seconds; default now).

    ``digits`` (6 to 8), ``period`` (10 to 300 seconds) and ``algorithm`` must be
    what the authenticator was enrolled with; the defaults are what most apps
    assume."""
    step = _totp_step(secret, at, period, digits)
    return core.totp_code(secret, step, digits, algorithm)


def totp_verify(  # noqa: PLR0913 - the code and how it was made
    secret: bytes,
    code: str,
    *,
    at: float | None = None,
    window: int = 1,
    after: int | None = None,
    digits: int = 6,
    period: int = TOTP_STEP_SECONDS,
    algorithm: TotpAlgorithm = "SHA1",
) -> int | None:
    """The time step ``code`` belongs to, within ``window`` steps of ``at``, or
    ``None``. A code stays valid while its step is in the window: store the step
    returned and pass it as ``after`` next time, so a code is accepted once."""
    if not 0 <= window <= TOTP_MAX_WINDOW:
        raise ValueError(f"a TOTP window is 0 to {TOTP_MAX_WINDOW} steps")
    now_step = _totp_step(secret, at, period, digits)
    # A lone surrogate cannot cross into Rust; an empty code matches nothing
    # and still has the other arguments checked.
    given = code if code.isascii() else ""
    step = core.totp_match(secret, now_step, window, given, digits, algorithm)
    return None if step is None or (after is not None and step <= after) else step


__all__ = [
    "KeyRing",
    "KeyRingError",
    "hmac_sign",
    "hmac_verify",
    "totp_code",
    "totp_secret",
    "totp_verify",
]
