"""The public key ring, HMAC and TOTP helpers, checked against independent oracles."""

import base64
import hashlib
import hmac
import struct

import pytest

from hinoki import core
from hinoki.crypto import (
    KeyRing,
    KeyRingError,
    hmac_sign,
    hmac_verify,
    totp_code,
    totp_secret,
    totp_verify,
)
from hinoki.fields import Secret
from hinoki.mfakeys import MfaKeyError

RFC_SECRET = b"12345678901234567890"
NOW = 1_234_567_890.0
STEP = int(NOW) // 30


def key(kid: str, byte: int) -> Secret:
    material = base64.urlsafe_b64encode(bytes([byte]) * 32).decode().rstrip("=")
    return Secret(f"{kid}:{material}")


def oracle_totp(secret: bytes, step: int) -> str:
    digest = hmac.new(secret, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"


def test_a_sealed_value_opens_with_the_same_context_only() -> None:
    ring = KeyRing.parse(key("k1", 1))
    token = ring.seal("città ✓", "patients.ssn")

    assert token.startswith("v1.k1.")
    assert "citt" not in token
    assert ring.open_text(token, "patients.ssn") == "città ✓"
    assert ring.open(token, b"patients.ssn") == "città ✓".encode()
    assert ring.seal("città ✓", "patients.ssn") != token
    with pytest.raises(KeyRingError):
        ring.open(token, "patients.name")


def test_rotation_seals_with_the_first_key_and_opens_with_all() -> None:
    old = KeyRing.parse(key("k1", 1))
    both = KeyRing.parse((key("k2", 2), key("k1", 1)))
    token = old.seal(b"x", "c")

    assert both.open(token, "c") == b"x"
    assert both.key_id_of(token) == "k1"
    assert both.key_id_of(both.seal(b"x", "c")) == "k2"
    with pytest.raises(KeyRingError, match="'k2'"):
        old.open(both.seal(b"x", "c"), "c")


@pytest.mark.parametrize("token", ["", "plain", "v1.k1.!!", "v2.k1.AAAA", "v1.k1.AAAA"])
def test_a_malformed_token_is_a_key_ring_error(token: str) -> None:
    with pytest.raises(KeyRingError):
        KeyRing.parse(key("k1", 1)).open(token, "c")


def test_opening_text_that_is_not_utf8_is_a_key_ring_error() -> None:
    ring = KeyRing.parse(key("k1", 1))

    with pytest.raises(KeyRingError):
        ring.open_text(ring.seal(b"\xff", "c"), "c")


def test_the_context_is_required_and_the_plaintext_is_bounded() -> None:
    ring = KeyRing.parse(key("k1", 1))

    with pytest.raises(ValueError, match="context"):
        ring.seal("x", "")
    assert ring.open(ring.seal(b"a" * 65536, "c"), "c") == b"a" * 65536
    with pytest.raises(ValueError, match="too long"):
        ring.seal(b"a" * 65537, "c")


def test_key_ring_problems_never_show_key_material() -> None:
    with pytest.raises(ValueError, match="'k1'") as problem:
        KeyRing.parse(Secret("k1:c2hvcnQ"))
    assert "c2hvcnQ" not in str(problem.value)
    assert "admin" not in str(problem.value)
    assert repr(KeyRing.parse(key("k1", 1))) == "KeyRing('k1')"


def test_the_admin_error_is_a_key_ring_error() -> None:
    assert issubclass(MfaKeyError, KeyRingError)


def test_hmac_matches_the_standard_library() -> None:
    expected = hmac.new(b"secret", b"body", hashlib.sha256).hexdigest()

    assert hmac_sign(b"secret", b"body") == expected
    assert hmac_sign(Secret("secret"), "body") == expected
    assert hmac_verify("secret", b"body", expected)
    assert not hmac_verify("secret", b"other", expected)
    assert not hmac_verify("secret", b"body", "é")
    with pytest.raises(ValueError, match="empty"):
        hmac_sign(b"", b"body")
    with pytest.raises(ValueError, match="empty"):
        hmac_verify("", b"body", expected)


def test_totp_codes_match_an_independent_implementation() -> None:
    assert totp_code(RFC_SECRET, at=59) == "287082"  # RFC 6238 appendix B
    assert totp_code(RFC_SECRET, at=NOW) == oracle_totp(RFC_SECRET, STEP)
    assert core.totp_code(RFC_SECRET, STEP) == totp_code(RFC_SECRET, at=NOW)


def test_totp_verify_returns_the_step_and_refuses_a_replay() -> None:
    code = oracle_totp(RFC_SECRET, STEP - 1)

    assert totp_verify(RFC_SECRET, code, at=NOW) == STEP - 1
    assert totp_verify(RFC_SECRET, code, at=NOW, window=0) is None
    assert totp_verify(RFC_SECRET, code, at=NOW, after=STEP - 1) is None
    assert totp_verify(RFC_SECRET, code, at=NOW, after=STEP - 2) == STEP - 1
    assert totp_verify(RFC_SECRET, "abc", at=NOW) is None


@pytest.mark.parametrize(
    ("secret", "window"), [(b"", 1), (b"a" * 129, 1), (RFC_SECRET, 6), (b"a", -1)]
)
def test_totp_refuses_what_it_could_never_match(secret: bytes, window: int) -> None:
    with pytest.raises(ValueError, match="TOTP"):
        totp_verify(secret, "000000", window=window, at=NOW)


def test_a_new_totp_secret_is_random() -> None:
    assert len(totp_secret()) == 20
    assert totp_secret() != totp_secret()


def test_a_ring_needs_a_key_and_takes_bytes_entries() -> None:
    with pytest.raises(ValueError, match="at least one"):
        KeyRing.parse(())
    entry = key("k1", 1).reveal()
    assert KeyRing._decode_key(entry.encode()) == KeyRing._decode_key(entry)


@pytest.mark.parametrize(
    "entry", ["supersecretpassword", "not.an.id:c2hvcnQ", "Zm9vYmFyYmF6cXV4MTIzNA"]
)
def test_an_entry_without_a_key_id_is_never_echoed(entry: str) -> None:
    with pytest.raises(ValueError, match="'<key id>:<key>'") as problem:
        KeyRing.parse(Secret(entry))
    assert entry.partition(":")[0] not in str(problem.value)


def test_an_altered_token_text_does_not_open() -> None:
    ring = KeyRing.parse(key("k1", 1))
    token = ring.seal("x", "c")
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    others = [token[:-1] + last for last in alphabet if last != token[-1]]

    for altered in [token + "!!", token[:12] + "\n$ " + token[12:], *others]:
        with pytest.raises(KeyRingError):
            ring.open(altered, "c")


@pytest.mark.parametrize(
    "token", ["v1." + "a" * 100_000 + ".x", "v1.k1." + "A" * 100_000]
)
def test_a_huge_token_is_refused_with_a_short_message(token: str) -> None:
    with pytest.raises(KeyRingError) as problem:
        KeyRing.parse(key("k1", 1)).open(token, "c")
    assert len(str(problem.value)) < 100


def test_text_no_key_or_code_can_be_is_refused_without_raising() -> None:
    assert not hmac_verify("secret", b"body", "\ud800")
    assert totp_verify(RFC_SECRET, "\ud800", at=NOW) is None


@pytest.mark.parametrize("at", [-1.0, float("inf"), float("nan"), 1e30])
def test_an_impossible_time_is_a_value_error(at: float) -> None:
    with pytest.raises(ValueError, match="TOTP time"):
        totp_code(RFC_SECRET, at=at)
