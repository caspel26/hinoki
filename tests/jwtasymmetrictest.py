"""RS256 and ES256 verification from public keys given as JWK.

Oracles: the tokens and keys of RFC 7515 appendix A.2 and A.3, and tokens signed
once with those published keys by OpenSSL (``fixtures/jwt``).
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, ClassVar

import pytest

from hinoki import Access, Caller, Hinoki, core, http
from hinoki.crypto import ClaimsJWTAuth, JWTAuth, JWTKey, KeySet
from hinoki.runtime.crudplan import claims_access_is_plain
from hinoki.runtime.kiso import KisoWorker
from hinoki.runtime.servercore import route_auth_of
from tests.harness import Pool
from tests.kisoservertest import Received, fetch

FIXTURES = Path(__file__).parent / "fixtures" / "jwt"
RFC = json.loads((FIXTURES / "rfc7515.json").read_text())
SIGNED = json.loads((FIXTURES / "asymmetric.json").read_text())
SEED = bytes(range(32))
ISSUER = "https://issuer.example"


def tampered(token: str) -> str:
    head, body, signature = token.split(".")
    raw = bytearray(base64.urlsafe_b64decode(signature + "=="))
    raw[-3] ^= 1
    return f"{head}.{body}.{base64.urlsafe_b64encode(raw).rstrip(b'=').decode()}"


def key(name: str) -> JWTKey:
    return JWTKey.from_jwk(SIGNED[name]["jwk"])


class Asymmetric(ClaimsJWTAuth):
    keys = (key("RS256"), key("ES256"))
    issuer = ISSUER
    audience = "api"


@http.get("/me", access=Access(Asymmetric(), permissions=["posts:read"]))
async def me(who: Caller[None]) -> dict[str, str]:
    return {"id": who.id}


class Joe(JWTAuth[str]):
    """The RFC tokens carry no ``sub``; their issuer is the caller."""

    keys = (JWTKey.from_jwk(RFC["RS256"]["jwk"]),)

    def now(self) -> int:
        return 1_300_000_000

    async def resolve_claims(self, claims: dict[str, Any]) -> Caller[str]:
        return Caller(claims["iss"], claims["iss"])


@pytest.mark.parametrize("name", ["RS256", "ES256"])
async def test_the_rfc_7515_token_authenticates_and_a_change_does_not(
    name: str,
) -> None:
    class Provider(Joe):
        keys = (JWTKey.from_jwk(RFC[name]["jwk"]),)

    caller = await Provider().resolve_token(RFC[name]["token"])
    assert caller is not None
    assert caller.id == "joe"
    assert await Provider().resolve_token(tampered(RFC[name]["token"])) is None


async def test_the_rfc_7515_token_has_expired_by_the_real_clock() -> None:
    class Real(Joe):
        now = JWTAuth.now

    assert await Real().resolve_token(RFC["RS256"]["token"]) is None


@pytest.mark.parametrize("name", ["RS256", "ES256"])
async def test_a_claims_provider_guards_an_action(pool: Pool, name: str) -> None:
    client = await pool.start(Hinoki(include=[me]))
    token = SIGNED[name]["token"]
    good = await client.request(
        "GET", "/me", headers={"authorization": f"Bearer {token}"}
    )
    assert (good.status, good.body) == (200, {"id": "ada"})
    bad = await client.request(
        "GET", "/me", headers={"authorization": f"Bearer {tampered(token)}"}
    )
    assert bad.status == 401


async def answers(native: bool) -> list[tuple[int, bytes]]:
    app = Hinoki(include=[me])
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=native)
    port = await worker.start()
    found: list[Received] = []
    try:
        for name in ("RS256", "ES256"):
            token = SIGNED[name]["token"]
            for value in (token, tampered(token), RFC[name]["token"]):
                header = f"authorization: Bearer {value}\r\n"
                found.append(await fetch(port, "GET", "/me", header))
    finally:
        await worker.stop()
    return [
        (one.status, one.body if one.status == 200 else b"refused") for one in found
    ]


async def test_static_asymmetric_keys_answer_the_same_on_the_native_path() -> None:
    expected = [(200, b'{"id":"ada"}'), (401, b"refused"), (401, b"refused")] * 2
    assert await answers(native=True) == expected
    assert await answers(native=False) == expected


async def test_rust_authenticates_an_unmodified_provider_with_asymmetric_keys() -> None:
    app = Hinoki(include=[me])
    worker = KisoWorker(app, "127.0.0.1", 0)
    await worker.start()
    try:
        assert len(route_auth_of(worker.pipeline)) == 1
    finally:
        await worker.stop()
    assert claims_access_is_plain(Access(Asymmetric()))


@pytest.mark.parametrize("name", ["RS256", "ES256"])
def test_a_public_jwk_becomes_a_verify_only_key(name: str) -> None:
    built = key(name)
    assert (built.algorithm, built.public) == (name, True)
    assert built.kid == SIGNED[name]["jwk"]["kid"]
    assert built.public_jwk() == SIGNED[name]["jwk"]
    assert "AQAB" not in repr(built)
    assert JWTKey(built.kid, name, built.material(), public=True).spec() == (
        built.spec()
    )


def test_an_ed25519_key_publishes_and_reads_its_public_jwk() -> None:
    signer = JWTKey("ed", "EdDSA", SEED)
    published = signer.public_jwk()
    assert published["kty"] == "OKP"
    assert "d" not in published
    again = JWTKey.from_jwk(published)
    assert (again.kid, again.public) == ("ed", True)
    assert again.public_jwk() == published


def test_hmac_keys_have_no_public_jwk() -> None:
    with pytest.raises(ValueError, match="no public JWK"):
        JWTKey("k", "HS256", b"k" * 32).public_jwk()


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"d": "AQAB"}, "private or symmetric"),
        ({"kty": "oct", "k": "AAAA"}, "private or symmetric"),
        ({"kty": "oct"}, "unsupported key type"),
        ({"use": "enc"}, "signature verification"),
        ({"key_ops": ["encrypt"]}, "signature verification"),
        ({"alg": "RS512"}, "algorithm not allowed"),
        ({"kid": ""}, "unusable kid"),
        ({"n": "***"}, "badly encoded"),
        ({"e": "AQ"}, "size or exponent"),
    ],
)
def test_an_unusable_jwk_says_why(changes: dict[str, object], reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        JWTKey.from_jwk({**SIGNED["RS256"]["jwk"], **changes})


def test_a_1024_bit_rsa_key_is_refused() -> None:
    with pytest.raises(ValueError, match="size or exponent"):
        JWTKey.from_jwk(SIGNED["RSA1024"]["jwk"])


@pytest.mark.parametrize(
    "algorithms", [(), ("HS256",), ("RS256", "HS256"), ("PS256",), "RS256"]
)
def test_only_asymmetric_algorithms_can_be_allowed(algorithms: Any) -> None:
    with pytest.raises(ValueError, match=r"algorithms|symmetric"):
        JWTKey.from_jwk(SIGNED["RS256"]["jwk"], algorithms=algorithms)


def test_the_allow_list_narrows_the_keys_read() -> None:
    with pytest.raises(ValueError, match="algorithm not allowed"):
        JWTKey.from_jwk(SIGNED["RS256"]["jwk"], algorithms=["ES256"])


@pytest.mark.parametrize("name", ["RS256", "ES256"])
def test_asymmetric_keys_are_built_from_public_material_only(name: str) -> None:
    material = key(name).material()
    with pytest.raises(ValueError, match="verify only"):
        JWTKey("k", name, material)
    with pytest.raises(ValueError, match="canonical"):
        JWTKey("k", name, material[1:], public=True)


def test_kids_up_to_255_characters_are_accepted() -> None:
    assert JWTKey.from_jwk({**SIGNED["ES256"]["jwk"], "kid": "k" * 255}).kid
    with pytest.raises(ValueError, match="kid"):
        JWTKey("k" * 256, "HS256", b"k" * 32)


def test_a_provider_with_asymmetric_keys_cannot_issue() -> None:
    with pytest.raises(RuntimeError, match="no signing key"):
        Asymmetric().issue({"sub": "ada"})
    with pytest.raises(ValueError, match="key"):
        core.jwt_encode(b"{}", key("RS256").spec())


def test_a_key_set_reads_the_usable_keys_of_a_document() -> None:
    document = {
        "keys": [SIGNED["RS256"]["jwk"], SIGNED["ES256"]["jwk"], {"kty": "oct"}]
    }
    both = KeySet.from_jwks(document, algorithms=["RS256", "ES256"], issuer=ISSUER)
    assert [one.algorithm for one in both.keys] == ["RS256", "ES256"]
    assert both.issuer == ISSUER
    assert both.has_kid("rsa-test")
    assert not both.has_kid("other")
    assert not both.has_kid(None)
    raw = json.dumps(document).encode()
    one = KeySet.from_jwks(raw, algorithms=["ES256"])
    assert one.has_kid(None)
    assert "AQAB" not in repr(both)


@pytest.mark.parametrize(
    ("document", "reason"),
    [
        (b"[]", "not a JSON object"),
        (b"{", "not a JSON object"),
        (b'{"keys":[],"keys":[]}', "not a JSON object"),
        (b"{}", "no keys array"),
        (b'{"keys":[]}', "keys array is empty"),
        (b'{"keys":[{"kty":"oct","k":"AAAA"}]}', "private or symmetric"),
        (b'{"keys":[1,2,3]}', "too many keys"),
        (b" " * (1024 * 1024 + 1), "too large"),
    ],
)
def test_an_unusable_document_is_refused(document: bytes, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        KeySet.from_jwks(document, algorithms=["RS256"], max_keys=2)


class StaticAndHook(ClaimsJWTAuth):
    keys: ClassVar[tuple[JWTKey, ...]] = (key("RS256"),)

    def keys_for(self, token: Any, credentials: Any) -> None:
        return None


def test_static_keys_and_a_hook_cannot_be_combined() -> None:
    with pytest.raises(ValueError, match="not both"):
        StaticAndHook()
