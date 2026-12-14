"""Shared, sanitized formatting for CLI application-loading errors."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from hinoki.errors import RegistrationError
from hinoki.project import ProjectError

UNPARSEABLE = "<unparseable URL>"
DEFAULT_MESSAGE_LIMIT = 300
FRAMEWORK_LOAD_ERRORS = (
    RegistrationError,
    ProjectError,
    ValueError,
    TypeError,
    ImportError,
    AttributeError,
)
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*\Z")
_URL_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+")
_TRAILING_PUNCTUATION = ".,;:'\")]}!?"
_SECRET_PAIR = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization)"
    r"(\s*[=:]\s*)('[^']*'|\"[^\"]*\"|\S+)"
)
_AUTH_SCHEME = re.compile(r"(?i)\b(Bearer|Basic)\s+\S+")


def redacted_url(url: str) -> str:
    """The URL with everything before its last ``@`` and its options masked.

    Text that does not parse cleanly is not echoed at all.
    """
    scheme, separator, rest = url.partition("://")
    if not separator or not _SCHEME.match(scheme):
        return UNPARSEABLE
    if any(char.isspace() for char in rest):
        return f"{scheme}://{UNPARSEABLE}"
    _credentials, at, location = rest.rpartition("@")
    try:
        parts = urlsplit(f"{scheme}://{location}")
        _ = parts.port
    except ValueError:
        return f"{scheme}://{UNPARSEABLE}"
    masked = "***@" if at else ""
    options = "?..." if parts.query or parts.fragment else ""
    return f"{scheme}://{masked}{parts.netloc}{parts.path}{options}"


def _redact_url_match(match: re.Match[str]) -> str:
    token = match.group(0)
    stripped = token.rstrip(_TRAILING_PUNCTUATION)
    suffix = token[len(stripped) :]
    return f"{redacted_url(stripped)}{suffix}"


def sanitize_error_message(
    error: BaseException, *, limit: int = DEFAULT_MESSAGE_LIMIT
) -> str:
    """Collapse ``error`` to one line, mask URL credentials/secrets, and cap length."""
    text = " ".join(str(error).split())
    text = _URL_TOKEN.sub(_redact_url_match, text)
    text = _AUTH_SCHEME.sub(r"\1 ***", text)
    text = _SECRET_PAIR.sub(r"\1\2***", text)
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def describe_load_error(
    error: BaseException, *, limit: int = DEFAULT_MESSAGE_LIMIT
) -> tuple[str, bool]:
    """Return ``(summary, has_message)`` for an application-load failure.

    Framework errors (``RegistrationError``, ``ProjectError``, ``ValueError``,
    ``TypeError``, ``ImportError`` and their subclasses) with no chained cause
    include their sanitized message after the exception class name; all other
    errors show only the class name.
    """
    kind = type(error).__name__
    if not isinstance(error, FRAMEWORK_LOAD_ERRORS) or error.__cause__ is not None:
        return kind, False
    shown = sanitize_error_message(error, limit=limit)
    if not shown:
        return kind, False
    return f"{kind}: {shown}", True


def format_load_error(
    error: BaseException, *, limit: int = DEFAULT_MESSAGE_LIMIT
) -> str:
    """Format an application-load failure consistently across CLI commands."""
    summary, _ = describe_load_error(error, limit=limit)
    return summary
