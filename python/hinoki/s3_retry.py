"""Bounded standard retry policy for S3 requests."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from hinoki.core import ClientResponseTooLargeError, HTTPClientError
from hinoki.http.clients import ClientResponse
from hinoki.s3_types import _parse_xml, _xml_str
from hinoki.storage import FileTooLarge, StorageUnavailable

RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
RETRYABLE_CODES = frozenset(
    {
        "RequestTimeout",
        "SlowDown",
        "InternalError",
        "ServiceUnavailable",
        "Throttling",
        "ThrottlingException",
    }
)
SAFE_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS"})
_RNG = random.SystemRandom()


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Standard bounded retry policy with exponential backoff and full jitter."""

    max_attempts: int = 2
    base_delay: float = 0.1
    max_delay: float = 5.0
    total_deadline: float = 30.0

    def is_idempotent(self, method: str, *, idempotent: bool = False) -> bool:
        return idempotent or method.upper() in SAFE_METHODS

    def should_retry_response(self, response: ClientResponse) -> bool:
        if response.status in RETRYABLE_STATUSES:
            return True
        if response.body and (response.status >= 400 or b"<Error>" in response.body):  # noqa: PLR2004
            code = _error_code(response.body)
            return code in RETRYABLE_CODES
        return False

    def backoff_seconds(self, attempt_index: int, remaining: float) -> float:
        cap = min(self.max_delay, self.base_delay * (2**attempt_index))
        delay = _RNG.uniform(0.0, cap)
        return min(delay, max(0.0, remaining))


def _error_code(body: bytes) -> str:
    if b"<Code>" not in body:
        return ""
    try:
        parsed = _parse_xml(body)
    except Exception:
        return ""
    return _xml_str(parsed, "Code")


async def _send_attempt(
    send_once: Callable[[], Awaitable[ClientResponse]],
    remaining: float,
    *,
    too_large_is_unavailable: bool,
) -> ClientResponse | None:
    try:
        async with asyncio.timeout(remaining):
            return await send_once()
    except ClientResponseTooLargeError:
        if too_large_is_unavailable:
            raise StorageUnavailable from None
        raise FileTooLarge from None
    except (HTTPClientError, TimeoutError):
        return None


async def run_with_retry(
    policy: RetryPolicy,
    method: str,
    send_once: Callable[[], Awaitable[ClientResponse]],
    *,
    idempotent: bool = False,
    too_large_is_unavailable: bool = False,
) -> ClientResponse:
    """Execute ``send_once`` with bounded retries and a total deadline."""
    allow_retry = policy.is_idempotent(method, idempotent=idempotent)
    attempts = policy.max_attempts if allow_retry else 1
    deadline = time.monotonic() + policy.total_deadline

    for attempt in range(attempts):
        last_attempt = attempt + 1 >= attempts
        remaining = max(0.001, deadline - time.monotonic())
        response = await _send_attempt(
            send_once,
            remaining,
            too_large_is_unavailable=too_large_is_unavailable,
        )
        if response is None:
            if last_attempt or time.monotonic() >= deadline:
                raise StorageUnavailable from None
            await _sleep_backoff(policy, attempt, deadline)
            continue

        if last_attempt or not policy.should_retry_response(response):
            return response
        if time.monotonic() >= deadline:
            return response
        await _sleep_backoff(policy, attempt, deadline)

    raise StorageUnavailable  # pragma: no cover


async def _sleep_backoff(policy: RetryPolicy, attempt: int, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return
    delay = policy.backoff_seconds(attempt, remaining)
    if delay > 0:
        await asyncio.sleep(delay)
