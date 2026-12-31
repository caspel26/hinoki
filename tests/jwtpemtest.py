"""Signing with RS256 and ES256, and keys read from PEM.

The RSA and P-256 keys are throwaway keys made by ``openssl`` for each run, and
``openssl`` checks the signatures; the Ed25519 PEM is built from a synthetic seed.
"""

import base64
import shutil
import subprocess
from pathlib import Path

import pytest

from hinoki import Access, Caller, Hinoki, http
from hinoki.crypto import ClaimsJWTAuth, JWTKey
from hinoki.schema import Secret
from hinoki.testing import ASGIClient

OPENSSL = shutil.which("openssl")
pytestmark = pytest.mark.skipif(OPENSSL is None, reason="needs the openssl command")
SEED = bytes(range(32))
ED_PRIVATE = bytes.fromhex("302e020100300506032b657004220420")
ED_PUBLIC = bytes.fromhex("302a300506032b6570032100")


def openssl(*arguments: str, data: bytes = b"") -> bytes:
    assert OPENSSL is not None
    return subprocess.run(
        [OPENSSL, *arguments], input=data, capture_output=True, check=True
    ).stdout


def pem(label: str, der: bytes) -> str:
    body = base64.encodebytes(der).decode()
    return f"-----BEGIN {label}-----\n{body}-----END {label}-----\n"


def b64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@pytest.fixture(scope="module")
def keys(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """PEM text per kind of key, each with its public half under ``<kind>.pub``."""
    rsa = openssl("genrsa", "2048")
    ec = openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout")
    found = {
        "pkcs1": rsa,
        "rsa": openssl("pkcs8", "-topk8", "-nocrypt", data=rsa),
        "rsa.pub": openssl("rsa", "-pubout", data=rsa),
        "sec1": ec,
        "ec": openssl("pkcs8", "-topk8", "-nocrypt", data=ec),
        "ec.pub": openssl("ec", "-pubout", data=ec),
    }
    text = {name: value.decode() for name, value in found.items()}
    text["pkcs1.pub"] = text["rsa.pub"]
    public = b64(str(JWTKey("k", "EdDSA", SEED).public_jwk()["x"]))
    text["ed"] = pem("PRIVATE KEY", ED_PRIVATE + SEED)
    text["ed.pub"] = pem("PUBLIC KEY", ED_PUBLIC + public)
    return text


def tokens(key: JWTKey) -> ClaimsJWTAuth:
    class Tokens(ClaimsJWTAuth):
        keys = (key,)

    return Tokens()


async def status(key: JWTKey, token: str) -> int:
    provider = tokens(key)

    @http.get("/me", access=Access(auth=provider))
    async def me(caller: Caller[None]) -> dict[str, str]:
        return {"id": caller.id}

    async with ASGIClient(Hinoki(include=[me])) as client:
        reply = await client.get("/me", headers={"authorization": f"Bearer {token}"})
    return reply.status


@pytest.mark.parametrize(
    ("kind", "algorithm"),
    [("rsa", "RS256"), ("pkcs1", "RS256"), ("ec", "ES256"), ("ed", "EdDSA")],
)
async def test_a_private_pem_signs_what_its_public_half_verifies(
    keys: dict[str, str], kind: str, algorithm: str
) -> None:
    private = JWTKey.from_pem("k", keys[kind])
    public = JWTKey.from_pem("k", keys[f"{kind}.pub"])
    assert (private.algorithm, private.public) == (algorithm, False)
    assert (public.algorithm, public.public) == (algorithm, True)
    assert private.public_jwk() == public.public_jwk()
    assert "d" not in private.public_jwk()
    token = tokens(private).issue({"sub": "ada"})
    assert await status(public, token) == 200
    assert await status(private, token) == 200
    head, body, signature = token.split(".")
    other = "A" if body[5] != "A" else "B"
    forged = f"{head}.{body[:5]}{other}{body[6:]}.{signature}"
    assert await status(public, forged) == 401
    with pytest.raises(RuntimeError, match="no signing key"):
        tokens(public).issue({"sub": "ada"})


def der_integer(raw: bytes) -> bytes:
    raw = raw.lstrip(b"\x00") or b"\x00"
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return bytes([2, len(raw)]) + raw


@pytest.mark.parametrize("kind", ["rsa", "ec"])
def test_openssl_verifies_the_signature(
    keys: dict[str, str], kind: str, tmp_path: Path
) -> None:
    token = tokens(JWTKey.from_pem("k", keys[kind])).issue({"sub": "ada"})
    signed, _, signature = token.rpartition(".")
    raw = b64(signature)
    if kind == "ec":  # JWS carries r || s, openssl wants the DER pair
        pair = der_integer(raw[:32]) + der_integer(raw[32:])
        raw = bytes([0x30, len(pair)]) + pair
    (tmp_path / "pub.pem").write_text(keys[f"{kind}.pub"])
    (tmp_path / "sig").write_bytes(raw)
    openssl(
        "dgst",
        "-sha256",
        "-verify",
        str(tmp_path / "pub.pem"),
        "-signature",
        str(tmp_path / "sig"),
        data=signed.encode(),
    )


def test_pem_may_be_bytes_or_a_secret(keys: dict[str, str]) -> None:
    for text in (keys["ec"].encode(), Secret(keys["ec"])):
        assert JWTKey.from_pem("k", text).algorithm == "ES256"
    assert "BEGIN" not in repr(JWTKey.from_pem("k", keys["ec"]))


@pytest.mark.parametrize(
    ("kind", "algorithm", "message"),
    [
        ("rsa", "ES256", "RS256"),
        ("sec1", None, "pkcs8 -topk8"),
        ("ec", "HS256", "ES256"),
    ],
)
def test_a_key_that_does_not_fit_is_refused(
    keys: dict[str, str], kind: str, algorithm: str | None, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        JWTKey.from_pem("k", keys[kind], algorithm=algorithm)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "PEM"),
        ("not a key", "PEM"),
        (pem("ENCRYPTED PRIVATE KEY", b"x" * 64), "pkcs8 -topk8"),
        (pem("PRIVATE KEY", b"x" * 64), "PEM"),
        (pem("PUBLIC KEY", b"\x30\x03\x02\x01\x01"), "PEM"),
        (pem("CERTIFICATE", b"\x30\x00"), "PUBLIC KEY blocks"),
        (pem("PUBLIC KEY", ED_PUBLIC + SEED) * 2, "one"),
        ("-----BEGIN PUBLIC KEY-----\n!!!\n-----END PUBLIC KEY-----\n", "PEM"),
    ],
)
def test_text_that_is_not_one_usable_key_is_refused(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        JWTKey.from_pem("k", text)


@pytest.mark.parametrize("bits", ["1024"])
def test_a_small_rsa_key_is_refused(bits: str) -> None:
    rsa = openssl("genrsa", bits)
    private = openssl("pkcs8", "-topk8", "-nocrypt", data=rsa).decode()
    public = openssl("rsa", "-pubout", data=rsa).decode()
    for text in (private, public):
        with pytest.raises(ValueError, match="2048"):
            JWTKey.from_pem("k", text)


@pytest.mark.parametrize(
    "point",
    [bytes([2]) + bytes(31), bytes([1]) + bytes(31), bytes(32)],
    ids=["off-curve", "identity", "weak"],
)
def test_an_unusable_ed25519_public_key_is_refused_at_once(point: bytes) -> None:
    with pytest.raises(ValueError, match="Ed25519"):
        JWTKey.from_pem("k", pem("PUBLIC KEY", ED_PUBLIC + point))
    with pytest.raises(ValueError, match="Ed25519"):
        JWTKey.verify_only("k", point)


@pytest.mark.parametrize(
    "der",
    [
        ED_PRIVATE[:4] + bytes([99]) + ED_PRIVATE[5:] + SEED,
        bytes([0x30, 0x32]) + ED_PRIVATE[2:] + SEED + b"junk",
    ],
    ids=["version", "trailing"],
)
def test_a_malformed_ed25519_private_key_is_refused(der: bytes) -> None:
    with pytest.raises(ValueError, match="PEM"):
        JWTKey.from_pem("k", pem("PRIVATE KEY", der))


def test_the_label_of_an_unknown_block_is_not_quoted() -> None:
    with pytest.raises(ValueError, match="blocks") as refused:
        JWTKey.from_pem("k", pem("MIISECRET", b"x"))
    assert "MIISECRET" not in str(refused.value)


def test_a_p256_key_without_its_public_point_says_so() -> None:
    # PKCS#8 around an ECPrivateKey that holds only the synthetic scalar 1
    der = bytes.fromhex(
        "3041020100301306072a8648ce3d020106082a8648ce3d030107042730250201010420"
    ) + (1).to_bytes(32, "big")
    with pytest.raises(ValueError, match="public point"):
        JWTKey.from_pem("k", pem("PRIVATE KEY", der))


def test_an_rsa_size_that_cannot_sign_says_which_can() -> None:
    rsa = openssl("genrsa", "2560")
    text = openssl("pkcs8", "-topk8", "-nocrypt", data=rsa).decode()
    with pytest.raises(ValueError, match="2048, 3072 or 4096"):
        JWTKey.from_pem("k", text)


def test_an_rsa_key_that_cannot_sign_is_refused_when_read() -> None:
    rsa = openssl("genrsa", "2048")
    der = bytearray(openssl("rsa", "-outform", "DER", data=rsa))
    if der[7] == 0x30:  # some versions write PKCS#8: unwrap the PKCS#1 key inside
        der = der[26:]
    fields, at = [], 4  # after the outer SEQUENCE header
    while at < len(der):  # version, n, e, d, p, q, dP, dQ, qInv
        size, start = der[at + 1], at + 2
        if size & 0x80:
            count = size & 0x7F
            size = int.from_bytes(der[start : start + count], "big")
            start += count
        fields.append((start, size))
        at = start + size
    start, size = fields[6]
    der[start + size - 1] ^= 2  # dP
    with pytest.raises(ValueError, match="RS256"):
        JWTKey.from_pem("k", pem("RSA PRIVATE KEY", bytes(der)))
