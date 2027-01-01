"""``hinoki.phone``: parts and validity, checked against libphonenumber."""

import pytest

from hinoki import phone

# (region, text, country code, national number, valid), as the Python port of
# libphonenumber 9.0.46 answers.
CASES = [
    (None, "+39 347 123 4567", 39, "3471234567", True),
    (None, "+39 06 1234 5678", 39, "0612345678", True),
    ("IT", "347 123 4567", 39, "3471234567", True),
    ("it", "06 12345678", 39, "0612345678", True),
    (None, "+1 (650) 253-0000 ext. 12", 1, "6502530000", True),
    ("GB", "020 7183 8750", 44, "2071838750", True),
    (None, "+12644612", 1, "2644612", False),
    ("BY", "8 801 123 4567", 375, "8011234567", True),
    (None, "+376312345123", 376, "312345123", False),
    (None, "+39 1", 39, "1", False),
]


@pytest.mark.parametrize(("region", "text", "code", "national", "valid"), CASES)
def test_parts_and_validity(
    region: str | None, text: str, code: int, national: str, valid: bool
) -> None:
    if len(national) < 2:
        assert not phone.is_valid(text, region)
        return
    number = phone.parse(text, region)
    assert (number.country_code, number.national_number) == (code, national)
    assert number.valid is valid
    assert phone.is_valid(text, region) is valid
    assert number.e164 == f"+{code}{national}"
    assert national not in repr(number)


@pytest.mark.parametrize(
    "text", ["", "+", "abc", "347 123 4567", "+000123", "+" + "1" * 400]
)
def test_text_that_is_not_a_number(text: str) -> None:
    assert not phone.is_valid(text)
    with pytest.raises(ValueError, match="not a phone number"):
        phone.parse(text)


@pytest.mark.parametrize("region", ["XX", "ITA", "1"])
def test_an_unknown_region_is_refused(region: str) -> None:
    with pytest.raises(ValueError, match="two letter"):
        phone.parse("347 123 4567", region)


def test_text_that_is_not_unicode_is_not_a_number() -> None:
    number = "+393471234567\ud800"
    assert not phone.is_valid(number)
    with pytest.raises(ValueError, match=r"^not a phone number$") as refused:
        phone.parse(number)
    assert refused.value.__context__ is None


@pytest.mark.parametrize("region", ["AQ", "BV", "GS", "HM", "PN", "TF", "UM"])
def test_a_country_without_numbers_gives_no_default_region(region: str) -> None:
    assert phone.is_valid("+39 347 123 4567", region)
    assert not phone.is_valid("347 123 4567", region)
