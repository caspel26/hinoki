"""Shared identifier and literal helpers for generated source."""

from __future__ import annotations

import ast
import builtins
import keyword
import unicodedata
from typing import Any, cast

import pytest

from hinoki.sourcenames import (
    MAX_NAME,
    class_name,
    comment,
    literal,
    snake_name,
    words,
)

HOSTILE = [
    "class",
    "__init__",
    "print",
    "type",
    "None",
    "\u540d\u524d",
    "\uff43\uff4c\uff41\uff53\uff53",
    "",
    "../../etc",
    "9lives",
    "a" * 10_000,
    '"); import os; ("',
    "__import__('os').system('x')",
    "\U0001f600",
    "match",
    "_",
]


def test_words_splits_on_non_ascii_alphanumerics() -> None:
    assert words("get-idp_by.id") == ["get", "idp", "by", "id"]
    assert words("\u540d\u524d") == []
    assert words("caf\u00e9") == ["caf"]


@pytest.mark.parametrize("original", HOSTILE)
def test_every_name_is_a_safe_identifier(original: str) -> None:
    for produced in (
        class_name(original, set()),
        snake_name(original, set(), fallback="item"),
    ):
        assert produced.isidentifier()
        assert produced.isascii()
        assert not keyword.iskeyword(produced)
        assert not keyword.issoftkeyword(produced)
        assert not (produced.startswith("__") and produced.endswith("__"))
        assert len(produced) <= MAX_NAME
        assert produced[0].isalpha()
    snake = snake_name(original, set(), fallback="item")
    assert snake not in vars(builtins)


def test_names_are_cut_without_collisions() -> None:
    first = snake_name("a" * 60 + "x", set(), fallback="item")
    second = snake_name("a" * 60 + "y", set(), fallback="item")
    assert first != second
    assert len(first) <= MAX_NAME
    assert len(second) <= MAX_NAME


def test_builtin_names_can_be_allowed_for_attributes() -> None:
    assert snake_name("id", set(), fallback="x") == "id_"
    assert snake_name("id", set(), fallback="x", builtins=True) == "id"
    assert snake_name("type", set(), fallback="x", builtins=True) == "type_"


def test_collisions_take_the_next_number_and_reserved_names_are_escaped() -> None:
    assert class_name("item", {"Item"}) == "Item2"
    assert class_name("settings", set(), singular=True) == "Setting"
    assert class_name("settings", set()) == "Settings"
    assert snake_name("datetime", set(), fallback="x", reserved={"datetime"}) != (
        "datetime"
    )
    assert snake_name("getIdp", set(), fallback="x") == "get_idp"
    assert snake_name("get_idp", {"get_idp"}, fallback="x") == "get_idp2"


@pytest.mark.parametrize(
    "value",
    [
        "\U0001f600",
        "a\x00b\u202ec\r\nd",
        "quote\"s' and \\ back",
        "\ud83d",
        "tab\there",
        "",
        "\u2028",
        "\x7f\x85",
        "plain",
    ],
)
def test_string_literals_round_trip(value: str) -> None:
    source = literal(value)
    assert ast.literal_eval(source) == value
    assert "\n" not in source
    assert "\u202e" not in source


def test_literal_accepts_only_plain_scalars() -> None:
    assert ast.literal_eval(literal(3)) == 3
    assert ast.literal_eval(literal(1.5)) == 1.5
    assert ast.literal_eval(literal(None)) is None
    assert ast.literal_eval(literal(True)) is True
    with pytest.raises(TypeError):
        literal(cast("Any", [1]))
    with pytest.raises(ValueError, match="finite"):
        literal(float("nan"))


def test_comment_drops_control_and_format_characters() -> None:
    cleaned = comment("a\x00b\u202ec\r\nd\u2028e\u2066")
    assert "\n" not in cleaned
    assert not any(unicodedata.category(c) in {"Cc", "Cf", "Zl", "Zp"} for c in cleaned)
    assert cleaned.startswith("ab")
    assert len(comment("x" * 1000)) == 300
