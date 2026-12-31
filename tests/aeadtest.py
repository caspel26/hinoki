"""``aead_encrypt``: the layout other readers rely on."""

import pytest

from hinoki.crypto import aead_decrypt, aead_encrypt

# GCM test cases 2, 8 and 14 of McGrew and Viega: zero key, nonce and block.
VECTORS = {
    16: "0388dace60b6a392f328c2b971b2fe78ab6e47d42cec13bdf53a67b21257bddf",
    24: "98e7247c07f0fe411c267e4384b0f6002ff58d80033927ab8ef4d4587514f0fb",
    32: "cea7403d4d606b6e074ec5d3baf39d18d0d1c8a799996bf0265b98b5d48ab919",
}


@pytest.mark.parametrize("size", VECTORS)
def test_it_opens_the_published_vectors(size: int) -> None:
    sealed = bytes(12) + bytes.fromhex(VECTORS[size])
    assert aead_decrypt(bytes(size), sealed) == bytes(16)


@pytest.mark.parametrize("size", VECTORS)
def test_a_round_trip_has_a_new_nonce_each_time(size: int) -> None:
    key = bytes(range(size))
    first, second = (aead_encrypt(key, b"text", aad=b"who") for _ in range(2))
    assert first[:12] != second[:12]
    assert len(first) == 12 + 4 + 16
    assert aead_decrypt(key, first, aad=b"who") == b"text"


@pytest.mark.parametrize("change", ["key", "aad", "nonce", "tag", "short"])
def test_every_refusal_is_the_same(change: str) -> None:
    key = bytes(32)
    sealed = bytearray(aead_encrypt(key, b"secret text", aad=b"a"))
    aad = b"b" if change == "aad" else b"a"
    if change == "key":
        key = b"\x01" * 32
    if change in {"nonce", "tag"}:
        sealed[0 if change == "nonce" else -1] ^= 1
    if change == "short":
        del sealed[20:]
    with pytest.raises(ValueError, match="does not open") as refused:
        aead_decrypt(key, bytes(sealed), aad=aad)
    assert "secret" not in str(refused.value)


def test_key_and_size_limits() -> None:
    for size in (0, 15, 20, 33, 64):
        with pytest.raises(ValueError, match="16, 24 or 32"):
            aead_encrypt(bytes(size), b"")
    assert aead_decrypt(bytes(16), aead_encrypt(bytes(16), bytes(1 << 20)))
    with pytest.raises(ValueError, match="too long"):
        aead_encrypt(bytes(16), bytes((1 << 20) + 1))
    with pytest.raises(ValueError, match="aad is too long"):
        aead_encrypt(bytes(16), b"", aad=bytes((1 << 20) + 1))
    with pytest.raises(ValueError, match="payload is too long"):
        aead_decrypt(bytes(16), bytes((1 << 20) + 29))
