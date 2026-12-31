"""``hinoki.qr``: the matrix and its SVG."""

import hashlib
import xml.etree.ElementTree as ET

import pytest

from hinoki import qr

# Matrices of the reference Python implementation of the encoder (Nayuki 1.8).
HELLO = "e5395d7a0fb74b1e1b0b752cbb72ee155a5ad7b4cbd2023fe17384aa002230b1"
OTPAUTH = "7f03cdbe7da5a8ce6a5ba33ea8b47c085894d119d2a096649ed503fd4606c0d8"
DIGITS = "cf53d6c681b50ca17734c4ef6eb16408290d286035e05a449b18d928b51e349e"
MATRICES = [
    ("HELLO WORLD", "Q", 21, HELLO),
    ("otpauth://totp/a?secret=JBSWY3DPEHPK3PXP", "H", 37, OTPAUTH),
    ("31415926535897932384", "L", 21, DIGITS),
]


def digest(code: qr.QrCode) -> str:
    return hashlib.sha256(bytes(c for row in code.rows for c in row)).hexdigest()


@pytest.mark.parametrize(("text", "level", "size", "expected"), MATRICES)
def test_the_matrix_is_the_reference_one(
    text: str, level: qr.Level, size: int, expected: str
) -> None:
    code = qr.encode(text, level)
    assert (code.size, digest(code)) == (size, expected)


def test_the_level_is_raised_when_it_is_free() -> None:
    assert qr.encode("1", "L").level == "H"


def test_bytes_and_modules_outside_the_square() -> None:
    code = qr.encode(b"\x00\xff" * 10)
    assert code.module(0, 0)
    for x, y in [(-1, 0), (0, -1), (code.size, 0), (0, code.size)]:
        assert not code.module(x, y)


def test_the_svg_draws_every_dark_module() -> None:
    code = qr.encode("svg")
    root = ET.fromstring(code.svg(border=2, dark="#123", light="#ffffff00"))  # noqa: S314
    side = code.size + 4
    assert root.get("viewBox") == f"0 0 {side} {side}"
    background, path = list(root)
    assert background.get("fill") == "#ffffff00"
    assert path.get("fill") == "#123"
    assert (path.get("d") or "").count("M") == sum(map(sum, code.rows))


@pytest.mark.parametrize("colour", ["red", "#12", "#12345g", '#000"/><script>', ""])
def test_a_colour_that_is_not_hex_is_refused(colour: str) -> None:
    code = qr.encode("x")
    with pytest.raises(ValueError, match="colour"):
        code.svg(dark=colour)
    with pytest.raises(ValueError, match="colour"):
        code.svg(light=colour)


def test_limits_and_secrecy() -> None:
    secret = "s3cret" * 2000
    for data in (secret, secret.encode(), secret[:3000]):
        with pytest.raises(ValueError, match="does not fit") as refused:
            qr.encode(data, "H")
        assert "s3cret" not in str(refused.value)
    with pytest.raises(ValueError, match="L, M, Q or H"):
        qr.encode("x", "X")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="border"):
        qr.encode("x").svg(border=-1)
    assert "rows" not in repr(qr.encode("x"))


def test_text_that_is_not_unicode_is_refused_without_holding_it() -> None:
    with pytest.raises(ValueError, match="not valid Unicode") as refused:
        qr.encode("otpauth://totp/a?secret=JBSWY3DP\ud800")
    assert type(refused.value) is ValueError
    assert refused.value.__context__ is None
