# Phone numbers

`hinoki.phone` parses and validates phone numbers with the rules and metadata of
Google's libphonenumber, compiled into Hinoki. It needs no other package.

```python
from hinoki import phone

number = phone.parse("+39 347 123 4567")
assert (number.country_code, number.national_number) == (39, "3471234567")
assert number.e164 == "+393471234567"
assert number.valid

# A number as dialled in a country needs the region.
assert phone.is_valid("020 7183 8750", region="GB")
assert not phone.is_valid("+39 1")
```

* `parse(text, region=None)` returns a `PhoneNumber` or raises `ValueError`.
  Without `region` the text starts with `+` and the country code; `region` is a
  two letter country code such as `IT`. A country without numbers of its own
  (`AQ`, `BV`, `GS`, `HM`, `PN`, `TF`, `UM`) gives no default; any other
  unknown code raises `ValueError`, in `is_valid` too.
* Parsing is not validation: `number.valid` says whether the number lies in a
  range in use. `is_valid(text, region=None)` does both.
* `national_number` is text, and keeps the leading zeros that belong to the
  number (Italian fixed lines start with `0`).
* Neither the error message nor `repr(number)` holds the number.
* An extension is read and dropped.
* The metadata is fixed per Hinoki release: a range opened later reads as
  invalid until you update. Do not reject a number for good on `valid` alone
  where a confirmation by SMS or call is possible.

There is no formatting other than E.164, and no carrier or location lookup.

A Schema field stays `str`: validate it in the handler or in a
[validator](https://hinoki.caspel.dev/dev/errors-validation.md), and store `number.e164` to compare numbers. Store it only when `number.valid`
is true: an invalid number can be longer than the 15 digits of E.164.
