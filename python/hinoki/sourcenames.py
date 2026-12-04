"""Identifier, literal and comment helpers for source code Hinoki generates.

Everything here treats its input as hostile (a database name, an OpenAPI
document): names come out as ASCII identifiers that are neither keywords nor
builtins, string literals are escaped character by character, and comment text
cannot contain a line break, a NUL or a bidirectional control. The generators
that use it (``hinoki db introspect``, ``hinoki import openapi``) never
interpolate raw text into source.
"""

from __future__ import annotations

import builtins
import hashlib
import keyword
import math
import re
import unicodedata
from collections.abc import Collection

MAX_NAME = 64
MAX_COMMENT = 300
MIN_IES = 4
_LATIN1 = 0x100
_BMP = 0x10000
_HASH_KEEP = MAX_NAME - 9
_WORDS = re.compile(r"[^A-Za-z0-9]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_BUILTINS = frozenset(dir(builtins))
_ESCAPES = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}
_DROPPED = frozenset({"Cc", "Cf", "Zl", "Zp"})


def words(text: str) -> list[str]:
    """ASCII alphanumeric runs of ``text``; every other character, non-ASCII
    letters included, is a separator, so no look-alike identifier can appear."""
    return [word for word in _WORDS.split(text) if word]


def singularise(word: str) -> str:
    if word.endswith("ies") and len(word) > MIN_IES:
        return word[:-3] + "y"
    if word.endswith(("sses", "ches", "shes", "xes", "zes")):
        return word[:-2]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def usable_identifier(name: str, reserved: Collection[str] = ()) -> bool:
    """Whether ``name`` can be used as is: ASCII, not a keyword, not reserved."""
    return (
        bool(_IDENTIFIER.match(name))
        and not keyword.iskeyword(name)
        and name not in reserved
    )


def _shorten(name: str, original: str) -> str:
    if len(name) <= MAX_NAME:
        return name
    digest = hashlib.sha256(original.encode("utf-8", "surrogatepass")).hexdigest()
    return f"{name[:_HASH_KEEP]}_{digest[:8]}"


def _free(name: str, taken: Collection[str]) -> str:
    candidate, number = name, 2
    while candidate in taken:
        candidate, number = f"{name}{number}", number + 1
    return candidate


def class_name(
    text: str,
    taken: Collection[str],
    *,
    singular: bool = False,
    fallback: str = "Item",
    reserved: Collection[str] = (),
) -> str:
    """A PascalCase class name for ``text`` that is not in ``taken``."""
    parts = words(text)
    if parts and singular:
        parts[-1] = singularise(parts[-1])
    name = "".join(p[:1].upper() + p[1:] for p in parts) or fallback
    if not name[0].isalpha() or keyword.iskeyword(name) or name in reserved:
        name = f"T{name}"
    return _free(_shorten(name, text), taken)


def snake_name(
    text: str,
    taken: Collection[str],
    *,
    fallback: str,
    reserved: Collection[str] = (),
    builtins: bool = False,
) -> str:
    """A snake_case name (function, field, module) that is not in ``taken``.
    ``builtins=True`` allows a builtin's name, for attributes that cannot
    shadow it where it is used."""
    parts = [w.lower() for part in words(text) for w in _CAMEL.split(part)]
    name = "_".join(parts) or fallback
    if not name[0].isalpha():
        name = f"{fallback}_{name}"
    if (
        keyword.iskeyword(name)
        or keyword.issoftkeyword(name)
        or (name in _BUILTINS and not builtins)
        or name in reserved
    ):
        name = f"{name}_"
    return _free(_shorten(name, text), taken)


def _escape(char: str) -> str:
    if char in _ESCAPES:
        return _ESCAPES[char]
    if char.isprintable():
        return char
    code = ord(char)
    if code < _LATIN1:
        return f"\\x{code:02x}"
    return f"\\u{code:04x}" if code < _BMP else f"\\U{code:08x}"


def visible(text: str) -> str:
    """``text`` with every unprintable character (a terminal escape, a line
    break) written as a backslash escape, for a message about a database name."""
    return "".join(char if char.isprintable() else _escape(char) for char in text)


def literal(value: str | int | float | bool | None) -> str:
    """Source for a plain scalar. A string is written character by character as
    a double-quoted literal: ``json.dumps`` would write a non-BMP character as
    two surrogates, which Python reads back as two characters."""
    if isinstance(value, str):
        return '"' + "".join(_escape(char) for char in value) + '"'
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("literal() needs a finite number")
    if value is None or isinstance(value, bool | int | float):
        return repr(value)
    raise TypeError(f"literal() takes str, int, float, bool or None, not {value!r}")


def comment(value: object) -> str:
    """Single-line comment text: line breaks become a space, every other control,
    format (bidi) or separator character is dropped, and the text is capped."""
    kept: list[str] = []
    for char in str(value):
        if unicodedata.category(char) not in _DROPPED:
            kept.append(char)
        elif char.isspace() or char in "\x85":
            kept.append(" ")
    text = re.sub(r" {2,}", " ", "".join(kept))
    return text[:MAX_COMMENT]
