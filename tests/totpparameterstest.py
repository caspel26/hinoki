"""TOTP with other digits, periods and hashes (RFC 6238, appendix B)."""

from typing import Any

import pytest

from hinoki.crypto import totp_code, totp_verify
from hinoki.keyring import TotpAlgorithm

SEEDS = {
    "SHA1": b"1234567890" * 2,
    "SHA256": (b"1234567890" * 4)[:32],
    "SHA512": (b"1234567890" * 7)[:64],
}
TIMES = (59, 1111111109, 1111111111, 1234567890, 2000000000, 20000000000)
CODES = {
    "SHA1": "94287082 07081804 14050471 89005924 69279037 65353130",
    "SHA256": "46119246 68084774 67062674 91819424 90698825 77737706",
    "SHA512": "90693936 25091201 99943326 93441116 38618901 47863826",
}


@pytest.mark.parametrize("algorithm", SEEDS)
def test_codes_match_the_rfc_vectors(algorithm: TotpAlgorithm) -> None:
    for at, expected in zip(TIMES, CODES[algorithm].split(), strict=True):
        code = totp_code(SEEDS[algorithm], at=at, digits=8, algorithm=algorithm)
        assert code == expected, at
        step = totp_verify(
            SEEDS[algorithm], expected, at=at, digits=8, algorithm=algorithm
        )
        assert step == at // 30


def test_the_period_sets_the_step_and_the_replay_counter() -> None:
    secret = SEEDS["SHA1"]
    code = totp_code(secret, at=121, period=60)

    assert code == totp_code(secret, at=179, period=60)
    assert totp_verify(secret, code, at=121, period=60) == 2
    assert totp_verify(secret, code, at=121, period=60, after=2) is None


def test_the_defaults_are_unchanged() -> None:
    assert totp_code(SEEDS["SHA1"], at=59) == "287082"


@pytest.mark.parametrize("given", ["", "123456", "123456789", "1234567a", "\uff19" * 8])
def test_a_code_of_the_wrong_shape_never_matches(given: str) -> None:
    assert totp_verify(SEEDS["SHA1"], given, at=59, digits=8) is None


@pytest.mark.parametrize(
    "wrong",
    [
        {"digits": 5},
        {"digits": 9},
        {"digits": -1},
        {"digits": 2**40},
        {"period": 9},
        {"period": 301},
        {"algorithm": "MD5"},
        {"algorithm": "sha1"},
    ],
)
def test_parameters_out_of_range_are_refused(wrong: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="TOTP"):
        totp_code(SEEDS["SHA1"], at=59, **wrong)
    with pytest.raises(ValueError, match="TOTP"):
        totp_verify(SEEDS["SHA1"], "000000", at=59, **wrong)
