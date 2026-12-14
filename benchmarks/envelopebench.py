"""Alternating A/B of a list route answering with the ``ItemsPage`` envelope or a
dictionary callback, on one Kiso worker.

Needs ``oha`` and a disposable PostgreSQL database named by
``ENVELOPE_DATABASE_URL``. Each variant is ``label:VARIANT[:PYTHONPATH]``; a
``PYTHONPATH`` runs that variant on another copy of the Python sources over the
same native extension, which is how a change is compared with its baseline.

    uv run --no-sync python benchmarks/envelopebench.py \\
        before:typed:/tmp/before after:typed dict:dict --samples 7 --seconds 3
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import subprocess
import sys
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from envelopeapp import DATABASE_URL, Reseller  # noqa: E402

from hinoki.db import Database  # noqa: E402
from hinoki.orm import use_database, uuid7  # noqa: E402
from hinoki.orm.migrations import create_table_sql, table_state  # noqa: E402

BASE_PORT = 58200


async def seed(rows: int) -> None:
    database = await Database.connect(DATABASE_URL, max_size=1, wait=1)
    try:
        await database.aexecute(f"drop table if exists {Reseller.__table__}")
        await database.aexecute(
            create_table_sql(Reseller.__table__, table_state(Reseller), "postgres")
        )
        with use_database(database):
            now = datetime.now(UTC)
            for n in range(rows):
                await Reseller.acreate(
                    id=uuid7(),
                    name=f"reseller {n}",
                    description="synthetic",
                    external_code=f"code-{n}",
                    created_at=now,
                    updated_at=now,
                )
    finally:
        database.close()


def start(label: str, variant: str, path: str | None, port: int, exe: str):
    env = os.environ.copy()
    env["VARIANT"] = variant
    parts = [str(HERE)] + ([path] if path else [])
    env["PYTHONPATH"] = os.pathsep.join(parts if not path else [path, str(HERE)])
    process = subprocess.Popen(
        [
            exe,
            "serve",
            "envelopeapp:app",
            "--server",
            "kiso",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--workers",
            "1",
        ],
        env=env,
        cwd=HERE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    for _ in range(120):
        try:
            if urllib.request.urlopen(url + "/resellers", timeout=1).status == 200:
                return process, url
        except OSError:
            time.sleep(0.25)
    process.terminate()
    raise RuntimeError(f"{label} did not answer")


def oha(url: str, seconds: int, concurrency: int) -> dict[str, float]:
    run = subprocess.run(
        [
            "oha",
            "--no-tui",
            "--output-format",
            "json",
            "-z",
            f"{seconds}s",
            "-c",
            str(concurrency),
            url + "/resellers",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    report = json.loads(run.stdout)
    ok = report["statusCodeDistribution"].get("200", 0)
    total = sum(report["statusCodeDistribution"].values())
    return {
        "rps": report["summary"]["requestsPerSec"],
        "p50_ms": report["latencyPercentiles"]["p50"] * 1000,
        "p95_ms": report["latencyPercentiles"]["p95"] * 1000,
        "errors": total - ok,
    }


def summarize(label: str, samples: list[dict[str, float]]) -> dict[str, object]:
    rps = [s["rps"] for s in samples]
    mean = statistics.fmean(rps)
    return {
        "label": label,
        "median_rps": round(statistics.median(rps), 1),
        "cv_percent": round(100 * statistics.pstdev(rps) / mean, 2),
        "min_rps": round(min(rps), 1),
        "max_rps": round(max(rps), 1),
        "median_p95_ms": round(statistics.median(s["p95_ms"] for s in samples), 3),
        "max_p95_ms": round(max(s["p95_ms"] for s in samples), 3),
        "errors": int(sum(s["errors"] for s in samples)),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("variants", nargs="+", help="label:VARIANT[:PYTHONPATH]")
    parser.add_argument("--samples", type=int, default=7)
    parser.add_argument("--seconds", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--rows", type=int, default=2)
    parser.add_argument("--exe", default=str(Path(sys.executable).with_name("hinoki")))
    args = parser.parse_args()
    asyncio.run(seed(args.rows))
    servers = []
    try:
        for index, spec in enumerate(args.variants):
            label, variant, *rest = spec.split(":")
            process, url = start(
                label, variant, rest[0] if rest else None, BASE_PORT + index, args.exe
            )
            servers.append((label, process, url))
        for _, _, url in servers:
            oha(url, 1, args.concurrency)
        results: dict[str, list[dict[str, float]]] = {
            label: [] for label, _, _ in servers
        }
        for round_index in range(args.samples):
            order = (
                servers[round_index % len(servers) :]
                + servers[: round_index % len(servers)]
            )
            for label, _, url in order:
                results[label].append(oha(url, args.seconds, args.concurrency))
    finally:
        for _, process, _ in servers:
            process.terminate()
            process.wait(timeout=10)
    print(
        json.dumps(
            {
                "rows": args.rows,
                "concurrency": args.concurrency,
                "seconds": args.seconds,
                "samples": args.samples,
                "results": [summarize(label, s) for label, s in results.items()],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
