"""Outbound calls of the two servers, read from operator-run recorders.

A recorder is a small service next to each server that answers ``GET URL``
with ``{"calls": [{"seq", "method", "url", "headers": [[k, v], ...], "body"}]}``.
The runner reads it before and after each case and compares the new calls.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from hinoki.http.clients import HTTPClient, Retry, Timeouts
from hinoki.parity.compare import (
    BodyRules,
    Difference,
    HeaderRules,
    Reply,
    compare_replies,
    parse_json,
)
from hinoki.parity.redact import Redactor

MAX_CALLS = 10_000
HTTP_OK = 200


class RecorderError(Exception):
    """A recorder did not answer with the documented document."""


@dataclass(frozen=True, slots=True)
class Call:
    seq: int
    method: str
    url: str
    headers: tuple[tuple[str, str], ...]
    body: str


def _call(raw: Any) -> Call:
    if not isinstance(raw, dict):
        raise RecorderError("a recorded call must be an object")
    headers = raw.get("headers", [])
    try:
        pairs = tuple((str(k), str(v)) for k, v in headers)
        return Call(
            int(raw.get("seq", 0)),
            str(raw["method"]).upper(),
            str(raw["url"]),
            pairs,
            str(raw.get("body", "")),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise RecorderError("a recorded call lacks method, url or headers") from error


async def aread_calls(client: HTTPClient, url: str, timeout: float) -> list[Call]:
    """All calls the recorder holds now."""
    response = await client.arequest(
        "GET",
        url,
        timeouts=Timeouts(connect=min(timeout, 5), read=timeout, total=timeout),
        retry=Retry(attempts=1),
        follow_redirects=False,
        max_response_bytes=8 * 1024 * 1024,
    )
    if response.status != HTTP_OK:
        raise RecorderError(f"the recorder answered {response.status}")
    try:
        document = parse_json(response.body).value
        raw = document["calls"]
    except (ValueError, KeyError, TypeError) as error:
        raise RecorderError('the recorder did not answer {"calls": [...]}') from error
    if not isinstance(raw, list) or len(raw) > MAX_CALLS:
        raise RecorderError("the recorder's calls are not a list within the limit")
    return [_call(item) for item in raw]


def new_calls(before: list[Call], after: list[Call]) -> list[Call]:
    """What the recorder gained between two reads (by ``seq`` when it has one)."""
    last = max((c.seq for c in before), default=0)
    if any(c.seq for c in after):
        return [c for c in after if c.seq > last]
    return after[len(before) :]


def _as_reply(call: Call) -> Reply:
    return Reply(0, call.headers, call.body.encode("utf-8"))


def compare_calls(
    ref: list[Call],
    cand: list[Call],
    headers: HeaderRules,
    redactor: Redactor,
) -> list[Difference]:
    """Differences between the calls each server made during one case."""
    found: list[Difference] = []
    if len(ref) != len(cand):
        found.append(
            Difference("outbound", "calls", f"{len(ref)} calls", f"{len(cand)} calls")
        )
    for index, (ours, theirs) in enumerate(zip(ref, cand, strict=False)):
        where = f"call[{index}]"
        if (ours.method, ours.url) != (theirs.method, theirs.url):
            found.append(
                Difference(
                    "outbound",
                    f"{where} request",
                    redactor.shown(f"{ours.method} {redactor.urlish(ours.url)}"),
                    redactor.shown(f"{theirs.method} {redactor.urlish(theirs.url)}"),
                )
            )
        found.extend(
            Difference("outbound", f"{where} {d.where}", d.ref, d.cand)
            for d in compare_replies(
                _as_reply(ours), _as_reply(theirs), headers, BodyRules(), redactor
            )
        )
    return found
