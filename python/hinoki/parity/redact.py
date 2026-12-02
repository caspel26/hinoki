"""Redaction for everything a parity run prints or writes.

One :class:`Redactor` is built per run from the values behind ``{env=...}``
references and the DSNs; every difference, report cell, log line and error text
goes through it before it leaves the process.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from urllib.parse import quote

from hinoki.core import redact_outbound_header

DEFAULT_QUERY_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "code",
        "state",
        "password",
        "secret",
        "client_secret",
        "api_key",
    }
)
TRUNCATE_AT = 300
SHORT_HASH = 8
URLISH_HEADERS = frozenset({"location", "link", "content-location", "referer"})
_PERCENT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")


def forms_of(value: str) -> set[str]:
    """A secret as it can appear on the wire: raw, percent-encoded, form-encoded
    and as the inside of a JSON string, so an echoed copy is masked too."""
    if not value:
        return set()
    encoded = quote(value, safe="")
    lower_escapes = _PERCENT_ESCAPE.sub(lambda match: match[0].lower(), encoded)
    return {
        value,
        encoded,
        encoded.replace("%20", "+"),
        lower_escapes,
        lower_escapes.replace("%20", "+"),
        json.dumps(value)[1:-1],
        json.dumps(value, ensure_ascii=False)[1:-1],
    }


def short_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:SHORT_HASH]


class Redactor:
    """Replaces secrets by labels; the secrets are never stored in a repr."""

    def __init__(
        self,
        replacements: Mapping[str, str] | None = None,
        *,
        headers: Iterable[str] = (),
        queries: Iterable[str] = (),
    ) -> None:
        pairs = {
            form: label
            for value, label in (replacements or {}).items()
            for form in forms_of(value)
        }
        self._pairs = sorted(pairs.items(), key=lambda pair: -len(pair[0]))
        self._headers = frozenset(h.lower() for h in headers)
        keys = DEFAULT_QUERY_KEYS | {q.lower() for q in queries}
        self._query_keys = keys
        escaped = "|".join(re.escape(k) for k in sorted(keys))
        self._query = re.compile(rf"([?&;])({escaped})=[^&#\s\"']*", re.IGNORECASE)

    def __repr__(self) -> str:
        return f"Redactor({len(self._pairs)} values)"

    def text(self, value: str) -> str:
        for secret, label in self._pairs:
            value = value.replace(secret, label)
        return value

    def shown(self, value: str) -> str:
        """``text`` cut to the length a report cell may have."""
        value = self.text(value)
        if len(value) > TRUNCATE_AT:
            return f"{value[:TRUNCATE_AT]}...[{len(value) - TRUNCATE_AT} more]"
        return value

    def query_value(self, key: str, value: str) -> str:
        if key.lower() in self._query_keys:
            return "[redacted]"
        return self.text(value)

    def urlish(self, value: str) -> str:
        return self._query.sub(r"\1\2=[redacted]", self.text(value))

    def header(self, name: str, value: str) -> str:
        lower = name.lower()
        if lower == "set-cookie":
            cookie, _, _ = value.partition(";")
            label, equals, _ = cookie.partition("=")
            masked = f"[redacted sha256:{short_hash(value)}]"
            return f"{self.text(label.strip())}={masked}" if equals else masked
        if lower in self._headers or redact_outbound_header(lower, "x") != "x":
            return "[REDACTED]"
        if lower in URLISH_HEADERS:
            return self.urlish(value)
        return self.text(value)
