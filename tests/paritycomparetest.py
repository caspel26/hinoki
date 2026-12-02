"""The differential comparison: typed JSON walk, headers, properties, redaction."""

from __future__ import annotations

import pytest

from hinoki.parity.compare import (
    BodyRules,
    Difference,
    HeaderRules,
    JsonError,
    Reply,
    compare_replies,
    parse_json,
)
from hinoki.parity.redact import Redactor

JSON = (("content-type", "application/json"),)


def reply(
    body: bytes = b"", status: int = 200, items: tuple[tuple[str, str], ...] = JSON
) -> Reply:
    return Reply(status, items, body)


def diff(
    ref: Reply,
    cand: Reply,
    *,
    body: BodyRules | None = None,
    headers: HeaderRules | None = None,
    redactor: Redactor | None = None,
) -> list[Difference]:
    return compare_replies(
        ref,
        cand,
        headers or HeaderRules(),
        body or BodyRules(),
        redactor or Redactor(),
    )


def aspects(found: list[Difference]) -> list[str]:
    return [d.aspect for d in found]


def test_equal_replies_have_no_difference() -> None:
    assert diff(reply(b'{"a": 1}'), reply(b'{"a":1}')) == []


@pytest.mark.parametrize(
    ("left", "right"),
    [(b'{"a": true}', b'{"a": 1}'), (b'{"a": 1}', b'{"a": 1.0}'), (b"[1]", b"[1.0]")],
)
def test_types_are_strict(left: bytes, right: bytes) -> None:
    found = diff(reply(left), reply(right))
    assert aspects(found) == ["body"]


def test_key_order_is_a_difference_unless_allowed() -> None:
    first, second = reply(b'{"b":1,"a":2}'), reply(b'{"a":2,"b":1}')
    found = diff(first, second)
    assert aspects(found) == ["body-key-order"]
    assert found[0].where == "$"
    assert diff(first, second, body=BodyRules(any_key_order=True)) == []


def test_nested_paths_are_reported() -> None:
    found = diff(
        reply(b'{"items":[{"n":"a"},{"n":"b"}]}'),
        reply(b'{"items":[{"n":"a"},{"n":"c"}]}'),
    )
    assert [(d.aspect, d.where) for d in found] == [("body", "$.items[1].n")]


def test_missing_key_and_list_length() -> None:
    found = diff(reply(b'{"a":1,"b":2}'), reply(b'{"a":1}'))
    assert [(d.aspect, d.where) for d in found] == [("body", "$.b")]
    found = diff(reply(b"[1,2,3]"), reply(b"[1,2]"))
    assert [(d.aspect, d.where) for d in found] == [("body", "$")]


def test_big_integers_survive() -> None:
    big = b'{"id": 12345678901234567890123456789}'
    assert diff(reply(big), reply(big)) == []
    other = b'{"id": 12345678901234567890123456788}'
    assert aspects(diff(reply(big), reply(other))) == ["body"]


def test_nan_is_refused_and_reported_as_a_decode_difference() -> None:
    found = diff(reply(b'{"a": NaN}'), reply(b'{"a": 1}'))
    assert aspects(found) == ["body-decode"]
    with pytest.raises(JsonError):
        parse_json(b"[Infinity]")
    with pytest.raises(JsonError):
        parse_json(b"[1e999]")


def test_duplicate_keys_are_detected() -> None:
    document = parse_json(b'{"a": 1, "a": 2, "b": {"c": 1, "c": 1}}')
    assert document.value == {"a": 2, "b": {"c": 1}}
    assert document.duplicates == ("$.a", "$.b.c")
    found = diff(reply(b'{"a": 1, "a": 2}'), reply(b'{"a": 2}'))
    assert aspects(found) == ["body-duplicate-keys"]


def test_equal_garbage_is_equal_and_different_garbage_is_a_decode_difference() -> None:
    assert diff(reply(b"{oops"), reply(b"{oops")) == []
    assert aspects(diff(reply(b"{oops"), reply(b"{oops!"))) == ["body-decode"]


def test_unordered_paths_compare_as_multisets() -> None:
    first = reply(b'{"items":[{"id":1},{"id":2},{"id":2}]}')
    second = reply(b'{"items":[{"id":2},{"id":1},{"id":2}]}')
    assert set(aspects(diff(first, second))) == {"body"}
    assert diff(first, second, body=BodyRules(unordered=("$.items",))) == []
    third = reply(b'{"items":[{"id":2},{"id":1},{"id":1}]}')
    found = diff(first, third, body=BodyRules(unordered=("$.items",)))
    assert [(d.aspect, d.where) for d in found] == [("body", "$.items")]
    one_not_array = reply(b'{"items":{"id":1}}')
    found = diff(first, one_not_array, body=BodyRules(unordered=("$.items",)))
    assert [(d.aspect, d.where) for d in found] == [("body", "$.items")]


def test_unordered_distinguishes_true_from_one() -> None:
    found = diff(
        reply(b"[true, 2]"), reply(b"[1, 2]"), body=BodyRules(unordered=("$",))
    )
    assert aspects(found) == ["body"]


def test_body_properties_are_checked_not_compared() -> None:
    rules = BodyRules(properties=(("$.id", "uuid7"), ("$.at", "rfc3339")))
    ref = reply(
        b'{"id":"019f4c3a-0000-7000-8000-000000000001","at":"2026-01-02T03:04:05Z"}'
    )
    cand = reply(
        b'{"id":"019f4c3a-9999-7abc-8000-0000000000ff","at":"2026-01-02T03:04:06.5+01:00"}'
    )
    assert diff(ref, cand, body=rules) == []
    bad = reply(b'{"id":"not-a-uuid","at":"2026-01-02T03:04:05Z"}')
    found = diff(ref, bad, body=rules)
    assert [(d.aspect, d.where) for d in found] == [("body-property", "$.id")]
    wild = BodyRules(properties=(("$.items[*].id", "int"),))
    assert (
        diff(
            reply(b'{"items":[{"id":1},{"id":2}]}'),
            reply(b'{"items":[{"id":7},{"id":8}]}'),
            body=wild,
        )
        == []
    )
    assert aspects(
        diff(
            reply(b'{"items":[{"id":1}]}'), reply(b'{"items":[{"id":true}]}'), body=wild
        )
    ) == ["body-property"]


def test_status_difference() -> None:
    found = diff(reply(b"{}"), reply(b"{}", status=404))
    assert [(d.aspect, d.ref, d.cand) for d in found] == [("status", "200", "404")]


def test_non_json_bodies_compare_as_text_then_bytes() -> None:
    plain = (("content-type", "text/plain"),)
    found = diff(reply(b"hello", items=plain), reply(b"hullo", items=plain))
    assert [(d.aspect, d.where) for d in found] == [("body", "$")]
    assert "hello" in found[0].ref
    binary = diff(reply(b"\xff\x00", items=plain), reply(b"\xfe\x00", items=plain))
    assert aspects(binary) == ["body"]
    assert "sha256" in binary[0].ref
    assert diff(reply(b'{"a":1}', items=plain), reply(b'{"a": 1}', items=plain)) != []


def test_raw_forces_bytes_for_json() -> None:
    found = diff(reply(b'{"a":1}'), reply(b'{"a": 1}'), body=BodyRules(raw=True))
    assert aspects(found) == ["body"]


def test_header_ignore_list_and_names_are_case_insensitive() -> None:
    ref = reply(b"{}", items=(*JSON, ("Date", "x"), ("X-Extra", "1")))
    cand = reply(b"{}", items=(*JSON, ("date", "y"), ("x-extra", "1")))
    assert diff(ref, cand) == []
    changed = reply(b"{}", items=(*JSON, ("x-extra", "2")))
    found = diff(ref, changed)
    assert [(d.aspect, d.where) for d in found] == [("header:x-extra", "x-extra")]


def test_header_allowlist_mode() -> None:
    ref = reply(b"{}", items=(*JSON, ("x-extra", "1"), ("allow", "GET")))
    cand = reply(b"{}", items=(*JSON, ("x-extra", "2"), ("allow", "POST")))
    found = diff(ref, cand, headers=HeaderRules(compare=frozenset({"allow"})))
    assert aspects(found) == ["header:allow"]


def test_repeated_headers_compare_as_multisets() -> None:
    ref = reply(b"{}", items=(*JSON, ("set-cookie", "a=1"), ("set-cookie", "b=2")))
    same = reply(b"{}", items=(*JSON, ("set-cookie", "b=2"), ("set-cookie", "a=1")))
    assert diff(ref, same) == []
    one = reply(b"{}", items=(*JSON, ("set-cookie", "a=1")))
    assert aspects(diff(ref, one)) == ["header:set-cookie"]


def test_set_cookie_expiry_noise_is_ignored_and_values_are_redacted() -> None:
    ref = reply(
        b"{}",
        items=(
            *JSON,
            ("set-cookie", "sid=AAAA; Expires=Mon, 01 Jan 2029 00:00:00 GMT; Path=/"),
        ),
    )
    cand = reply(
        b"{}",
        items=(
            *JSON,
            ("set-cookie", "sid=AAAA; Expires=Tue, 02 Jan 2029 00:00:00 GMT; Path=/"),
        ),
    )
    assert diff(ref, cand) == []
    other = reply(b"{}", items=(*JSON, ("set-cookie", "sid=SECRETVALUE; Path=/")))
    found = diff(ref, other)
    text = repr(found)
    assert "SECRETVALUE" not in text
    assert "AAAA" not in text
    assert "sid=[redacted sha256:" in found[0].ref


def test_header_properties_are_per_side_and_never_compared() -> None:
    rules = HeaderRules(properties={"x-request-id": "present"})
    ref = reply(b"{}", items=(*JSON, ("x-request-id", "a")))
    cand = reply(b"{}", items=(*JSON, ("x-request-id", "b")))
    assert diff(ref, cand, headers=rules) == []
    missing = diff(ref, reply(b"{}"), headers=rules)
    assert [(d.aspect, d.where) for d in missing] == [
        ("header-property:x-request-id", "x-request-id")
    ]


def test_secrets_never_appear_in_differences() -> None:
    redactor = Redactor({"hunter2-token": "[env:T]"})
    found = diff(
        reply(b'{"echo": "hunter2-token"}'),
        reply(b'{"echo": "other"}'),
        redactor=redactor,
    )
    assert "hunter2-token" not in repr(found)
    assert "[env:T]" in found[0].ref
    authorized = diff(
        reply(b"{}", items=(*JSON, ("authorization", "Bearer hunter2-token"))),
        reply(b"{}", items=(*JSON, ("authorization", "Bearer different"))),
        redactor=redactor,
    )
    assert "hunter2-token" not in repr(authorized)
    assert "different" not in repr(authorized)


def test_values_are_truncated() -> None:
    found = diff(reply(b'{"a":"' + b"x" * 1000 + b'"}'), reply(b'{"a":"y"}'))
    assert len(found[0].ref) <= 330


def test_reprs_do_not_hold_bodies_or_headers() -> None:
    answer = Reply(200, (("authorization", "Bearer LEAKME"),), b"LEAKME-body")
    assert "LEAKME" not in repr(answer)
    assert "LEAKME" not in repr(parse_json(b'{"k": "LEAKME"}'))
    assert "LEAKME" not in repr(Redactor({"LEAKME": "[env:X]"}))


def test_different_repeated_keys_are_not_equal() -> None:
    left = reply(b'{"items":[{"a":1,"a":2,"b":3}]}')
    right = reply(b'{"items":[{"a":2,"b":3,"b":3}]}')
    assert diff(left, right) == [
        Difference("body-duplicate-keys", "$", "$.items[0].a", "$.items[0].b")
    ]


def test_unordered_elements_compare_without_property_fields() -> None:
    rules = BodyRules(unordered=("$.items",), properties=(("$.items[*].id", "uuid"),))
    left = reply(
        b'{"items":[{"id":"12345678-1000-4000-8000-000000000001","n":1},{"id":"12345678-1000-4000-8000-000000000002","n":2}]}'
    )
    right = reply(
        b'{"items":[{"id":"12345678-2000-4000-8000-000000000001","n":2},{"id":"12345678-2000-4000-8000-000000000002","n":1}]}'
    )
    invalid = reply(right.body.replace(b"12345678", b"no-uuid", 1))
    changed = reply(right.body.replace(b'"n":1', b'"n":2'))
    assert diff(left, right, body=rules) == []
    assert aspects(diff(left, invalid, body=rules)) == ["body-property"]
    assert aspects(diff(left, changed, body=rules)) == ["body"]


def test_malformed_set_cookie_is_masked_in_differences() -> None:
    left = reply(b"{}", items=(*JSON, ("Set-Cookie", "unlabelled-secret; HttpOnly")))
    right = reply(b"{}", items=(*JSON, ("Set-Cookie", "sid=other; HttpOnly")))
    found = diff(left, right)
    assert aspects(found) == ["header:set-cookie"]
    assert "unlabelled-secret" not in repr(found)
    assert "[redacted sha256:" in found[0].ref


def test_integer_header_property_allows_one_minus_sign() -> None:
    rule = HeaderRules(properties={"x-count": "int"})
    valid = reply(b"{}", items=(*JSON, ("x-count", "-5")))
    invalid = reply(b"{}", items=(*JSON, ("x-count", "---5")))
    assert diff(valid, valid, headers=rule) == []
    assert aspects(diff(valid, invalid, headers=rule)) == ["header-property:x-count"]
