"""Phone numbers, checked with libphonenumber's rules in Rust.

The rules and ranges are those of the metadata compiled into this release, so a
range opened afterwards reads as invalid until Hinoki is updated. A number is
personal data: no error message or ``repr`` holds it.
"""

from __future__ import annotations

import dataclasses

from hinoki import core

__all__ = ["PhoneNumber", "is_valid", "parse"]


@dataclasses.dataclass(frozen=True, slots=True)
class PhoneNumber:
    """``national_number`` keeps the leading zeros that belong to the number."""

    country_code: int
    national_number: str = dataclasses.field(repr=False)
    valid: bool

    @property
    def e164(self) -> str:
        """``+`` country code and national number, without spaces."""
        return f"+{self.country_code}{self.national_number}"


def _read(number: str, region: str | None) -> tuple[int, str, bool] | None:
    try:
        return core.phone_parse(number, region.upper() if region else None)
    except UnicodeEncodeError:  # a lone surrogate; the exception holds the text
        return None


def parse(number: str, region: str | None = None) -> PhoneNumber:
    """The parts of ``number``; ``ValueError`` when it is not a phone number.

    Without ``region`` the number must start with ``+`` and the country code.
    With one (``"IT"``), a number as dialled there is read too. Parsing is not
    validation: check ``valid``."""
    found = _read(number, region)
    if found is None:
        raise ValueError("not a phone number")
    return PhoneNumber(*found)


def is_valid(number: str, region: str | None = None) -> bool:
    """Whether ``number`` parses and lies in a range in use."""
    found = _read(number, region)
    return found is not None and found[2]
