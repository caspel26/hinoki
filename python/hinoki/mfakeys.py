"""The key ring that encrypts the admin's TOTP secrets at rest.

Each key is a ``Secret`` shaped ``<key id>:<32 random bytes, URL-safe base64>``,
for example ``k1:`` followed by ``secrets.token_urlsafe(32)``
(43 characters of base64 are 32 bytes). The first key encrypts new values; every
key decrypts, so rotation is: put the new key first, keep the old one until
``hinoki admin mfa-reencrypt`` has moved every stored secret, then drop it.

A stored value is ``v1.<key id>.<base64url(nonce || ciphertext || tag)>`` (AES-256-GCM
from the native core), authenticated together with the context it belongs to, so a
value copied to another row does not decrypt. A key id that is no longer in the ring
fails closed with ``MfaKeyError``; nothing falls back to another key.
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Sequence

from hinoki import core
from hinoki.fields import Secret

KEY_BYTES = 32
KEY_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")
VERSION = "v1"
_PARTS = 3


class MfaKeyError(Exception):
    """The key ring cannot serve this value: not configured, key id unknown, or the
    value does not decrypt. The message names the problem, never a key; the admin
    answers 503 and signs nobody in on it."""


def decode_key(item: Secret | str | bytes) -> tuple[str, bytes]:
    text = item.reveal() if isinstance(item, Secret) else item
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    kid, _, material = text.partition(":")
    if not KEY_ID.fullmatch(kid):
        raise ValueError(
            "an admin.mfa_keys entry is '<key id>:<key>' with a key id of 1 to 32 "
            "letters, digits, '-' or '_'"
        )
    try:
        key = base64.urlsafe_b64decode(material + "=" * (-len(material) % 4))
    except (binascii.Error, ValueError):
        key = b""
    if len(key) != KEY_BYTES:
        raise ValueError(
            f"the admin.mfa_keys key {kid!r} must be 32 bytes in URL-safe base64"
        )
    return kid, key


class KeyRing:
    """The first key encrypts, all of them decrypt."""

    def __init__(self, keys: Sequence[tuple[str, bytes]]) -> None:
        if not keys:
            raise ValueError("a key ring needs at least one key")
        ids = [kid for kid, _ in keys]
        if len(set(ids)) != len(ids):
            raise ValueError("the admin.mfa_keys key ids must be unique")
        self.keys = dict(keys)
        self.active = ids[0]

    @classmethod
    def parse(cls, value: Secret | Sequence[Secret]) -> KeyRing:
        items = (value,) if isinstance(value, Secret) else tuple(value)
        return cls([decode_key(item) for item in items])

    def seal(self, plaintext: bytes, context: bytes) -> str:
        sealed = core.aead_seal(self.keys[self.active], context, plaintext)
        body = base64.urlsafe_b64encode(sealed).decode().rstrip("=")
        return f"{VERSION}.{self.active}.{body}"

    @staticmethod
    def key_id_of(token: str) -> str:
        parts = token.split(".")
        return parts[1] if len(parts) == _PARTS and parts[0] == VERSION else ""

    def open(self, token: str, context: bytes) -> bytes:
        parts = token.split(".")
        if len(parts) != _PARTS or parts[0] != VERSION:
            raise MfaKeyError("a stored second-factor secret has an unknown format")
        key = self.keys.get(parts[1])
        if key is None:
            raise MfaKeyError(
                f"the admin.mfa_keys key {parts[1]!r} that encrypted a second-factor "
                "secret is not in the key ring; add it back or reset the user's MFA"
            )
        try:
            sealed = base64.urlsafe_b64decode(parts[2] + "=" * (-len(parts[2]) % 4))
            return core.aead_open(key, context, sealed)
        except (binascii.Error, ValueError):
            raise MfaKeyError(
                "a stored second-factor secret does not decrypt with its key; "
                "the key or the data changed"
            ) from None


__all__ = ["KeyRing", "MfaKeyError", "decode_key"]
