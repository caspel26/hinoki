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

from typing import ClassVar

from hinoki import keyring


class MfaKeyError(keyring.KeyRingError):
    """The key ring cannot serve this value: not configured, key id unknown, or the
    value does not decrypt. The message names the problem, never a key; the admin
    answers 503 and signs nobody in on it."""


class KeyRing(keyring.KeyRing):
    """``hinoki.keyring.KeyRing`` with the admin's messages."""

    _name: ClassVar[str] = "admin.mfa_keys"
    _entry: ClassVar[str] = "an admin.mfa_keys entry"
    _error: ClassVar[type[keyring.KeyRingError]] = MfaKeyError
    _unknown_format: ClassVar[str] = (
        "a stored second-factor secret has an unknown format"
    )
    _unknown_key: ClassVar[str] = (
        "the admin.mfa_keys key {kid!r} that encrypted a second-factor secret is "
        "not in the key ring; add it back or reset the user's MFA"
    )
    _unopened: ClassVar[str] = (
        "a stored second-factor secret does not decrypt with its key; "
        "the key or the data changed"
    )


__all__ = ["KeyRing", "MfaKeyError"]
