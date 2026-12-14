"""Cost of accepting ``limit``/``offset`` per policy, apart from the response.

    .venv/bin/python benchmarks/paginationparsebench.py

Parses the same synthetic query strings with the default (strict) policy and with
the opt-in legacy policy; prints the median and p95 of 7 alternating samples in
nanoseconds per parse.
"""

from __future__ import annotations

import contextlib
import statistics
import time

from hinoki.pagination import ItemsPage, LimitOffsetPagination
from hinoki.schema import Coerce

STRICT = LimitOffsetPagination(limit=10, max_limit=100)
LEGACY = LimitOffsetPagination(
    limit=10,
    max_limit=100,
    coerce=Coerce.LAX,
    integral_decimal=True,
    repeated="last",
    on_overflow="clamp",
    stable=False,
    envelope=ItemsPage,
)
QUERIES = {
    "plain": {"limit": ["20"], "offset": ["40"]},
    "defaults": {},
    "decimal": {"limit": ["20.0"], "offset": ["40.0"]},
    "repeated": {"limit": ["5", "20"], "offset": ["0"]},
    "overflow": {"limit": ["5000000000"], "offset": ["9223372036854775808"]},
}
LOOPS = 20_000


def sample(policy: LimitOffsetPagination, query: dict[str, list[str]]) -> float:
    start = time.perf_counter_ns()
    for _ in range(LOOPS):
        with contextlib.suppress(Exception):  # strict rejects legacy-only inputs
            policy.parse(query)
    return (time.perf_counter_ns() - start) / LOOPS


def main() -> None:
    print(f"{'query':10} {'policy':7} {'median ns':>10} {'p95 ns':>8} {'cv %':>6}")
    for name, query in QUERIES.items():
        runs: dict[str, list[float]] = {"strict": [], "legacy": []}
        for _ in range(7):
            runs["strict"].append(sample(STRICT, query))
            runs["legacy"].append(sample(LEGACY, query))
        for policy, values in runs.items():
            values.sort()
            median = statistics.median(values)
            cv = statistics.pstdev(values) / median * 100
            print(f"{name:10} {policy:7} {median:10.0f} {values[-1]:8.0f} {cv:6.1f}")


if __name__ == "__main__":
    main()
