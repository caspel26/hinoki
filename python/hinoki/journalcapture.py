"""What a journal entry keeps of a request: sanitized, bounded and synthetic.

Secrets never reach the journal. Sensitive headers and keys are replaced by
placeholders, emails and long digit strings by synthetic values; the replay
generated from an entry therefore carries invented values, not real ones.
Free text a client sent that looks like none of these is kept as it is, so
enable a journal in tests and development only.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from itertools import islice
from typing import Any
from urllib.parse import parse_qsl, urlencode

from hinoki.errors import INPUT_SOURCES
from hinoki.journal import Entry
from hinoki.parity.redact import Redactor

MAX_BODY_BYTES = 16_384
MAX_TEXT = 200
MAX_ITEMS = 50
MAX_DEPTH = 6
ERROR_STATUS = 400
VALIDATION_STATUS = 422
REDACTED = "[REDACTED]"
SECRET_KEY = re.compile(
    r"password|passwd|secret|token|authori[sz]ation|api[-_]?key|cookie|credential"
    r"|signature|\bssn\b|card[-_]?number|iban|cvv",
    re.IGNORECASE,
)
CREDENTIAL_HEADER = re.compile(r"(?:^|[-_])(?:key|auth|session|sid)$", re.IGNORECASE)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
DIGITS = re.compile(r"\d{9,}")
TOKEN = re.compile(r"(?<![\w-])[A-Za-z0-9_-]{32,}(?![\w-])")
KEPT_HEADERS = frozenset({"content-type", "accept", "accept-language", "if-match"})
REDACTOR = Redactor()


def clean_text(value: str) -> str:
    """``value`` with emails, long digit runs and token-like strings replaced
    by synthetic stand-ins, cut to ``MAX_TEXT`` characters."""
    value = EMAIL.sub("user@example.test", value)
    value = DIGITS.sub(lambda m: "0" * len(m[0]), value)
    value = TOKEN.sub("synthetic-token", value)
    return value[:MAX_TEXT]


def clean_json(value: Any, depth: int = 0) -> Any:
    """A JSON value with secrets (by key name) and personal data replaced;
    containers are bounded in depth and size."""
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, Mapping):
        return clean_container(value.items(), depth, mapping=True)
    if isinstance(value, Sequence) and not isinstance(value, bytes):
        return clean_container(enumerate(value), depth, mapping=False)
    return value


def clean_container(
    items: Iterable[tuple[Any, Any]], depth: int, *, mapping: bool
) -> Any:
    if depth >= MAX_DEPTH:
        return "[truncated]"
    kept = list(islice(items, MAX_ITEMS))
    if not mapping:
        return [clean_json(item, depth + 1) for _, item in kept]
    return {
        str(key)[:MAX_TEXT]: "synthetic-secret"
        if SECRET_KEY.search(str(key))
        else clean_json(item, depth + 1)
        for key, item in kept
    }


def clean_query(query: str) -> str:
    pairs = [
        (key, "synthetic" if SECRET_KEY.search(key) else clean_text(value))
        for key, value in parse_qsl(query, keep_blank_values=True)[:MAX_ITEMS]
    ]
    return urlencode(pairs)


def cookie_names(value: str) -> str:
    """A ``Cookie`` header with every value redacted and the names kept."""
    names = [pair.partition("=")[0].strip() for pair in value.split(";")]
    return "; ".join(f"{name}={REDACTED}" for name in names if name)


def clean_headers(headers: Sequence[tuple[str, str]]) -> dict[str, str]:
    """Header names with sanitized values; a secret one keeps only its name."""
    kept: dict[str, str] = {}
    for name, value in headers:
        lower = name.lower()
        if lower in ("content-length", "x-request-id"):
            continue
        if lower == "cookie":
            kept[lower] = cookie_names(value)
            continue
        sensitive = (
            REDACTOR.header(lower, value) == REDACTED
            or SECRET_KEY.search(lower)
            or CREDENTIAL_HEADER.search(lower)
        )
        kept[lower] = REDACTED if sensitive else clean_text(value)
    return kept


def clean_body(raw: bytes, headers: Mapping[str, str]) -> tuple[Any, str]:
    """``(body, state)``: the sanitized JSON body and ``captured``, or ``None``
    with why it was left out (``none``, ``too_large``, ``not_json``)."""
    kind = headers.get("content-type", "").split(";")[0].strip()
    if not raw or len(raw) > MAX_BODY_BYTES or not kind.endswith("json"):
        state = (
            "none"
            if not raw
            else "too_large"
            if len(raw) > MAX_BODY_BYTES
            else "not_json"
        )
        return None, state
    try:
        return clean_json(json.loads(raw)), "captured"
    except ValueError:
        return None, "not_json"


def open_entry(
    method: str,
    path: str,
    query: str,
    headers: Sequence[tuple[str, str]],
    body: bytes,
) -> Entry:
    """A new entry holding the sanitized request."""
    shown = clean_headers(headers)
    parsed, state = clean_body(body, shown)
    return Entry(
        method=method,
        path=clean_text(path),
        query=clean_query(query),
        request={"headers": shown, "body": parsed, "body_state": state},
    )


def param_sources(
    document: Mapping[str, Any], route_path: str, method: str
) -> dict[str, str]:
    """Where each declared parameter of an operation is read from (``path``,
    ``query`` or ``header``), from the OpenAPI document."""
    operation = document.get("paths", {}).get(route_path, {}).get(method.lower(), {})
    return {
        item["name"]: item["in"]
        for item in operation.get("parameters", ())
        if isinstance(item, dict) and "name" in item and "in" in item
    }


def source_of(path: str, sources: Mapping[str, str]) -> tuple[str, str]:
    """``(source, loc)`` of a validation detail path such as ``data.title``
    (``body``, unless the first segment is a declared parameter)."""
    head, _, rest = path.partition(".")
    if head in INPUT_SOURCES:
        return head, rest
    if head in sources:
        return sources[head], rest or head
    return "body", path


def record_answer(
    entry: Entry,
    status: int,
    headers: Mapping[str, str],
    body: Any,
    sources: Mapping[str, str],
) -> None:
    """Fill in what the response says: status, request id, error code and the
    validation problems with their source and location."""
    entry.status = int(status)
    entry.request_id = headers.get("x-request-id") or (
        body.get("request_id") if isinstance(body, dict) else None
    )
    if status < ERROR_STATUS or not isinstance(body, dict):
        return
    code = body.get("error")
    if isinstance(code, str):
        message = body.get("message")
        entry.error = {
            "code": code,
            "message": clean_text(message) if isinstance(message, str) else "",
        }
    details = body.get("details")
    if status == VALIDATION_STATUS and isinstance(details, list):
        for item in details[:MAX_ITEMS]:
            if isinstance(item, dict):
                source, loc = source_of(str(item.get("path", "")), sources)
                entry.validation.append(
                    {
                        "source": source,
                        "loc": loc,
                        "kind": str(item.get("code", "")),
                        "message": clean_text(str(item.get("message", ""))),
                    }
                )
