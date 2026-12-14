"""``hinoki diff-contract``: compare two OpenAPI documents, optionally sample live GETs.

Exit codes: 0 no unapproved difference, 1 a difference or an unused allowlist
entry, 2 usage error, 3 incomplete (a live sample failed).
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import sys
import tomllib
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

from hinoki import jsontext
from hinoki.cli.check import USAGE_ERRORS, build_app
from hinoki.http.clients import HTTPClient, HTTPClientError, Retry, Timeouts
from hinoki.openapiimport.spec import MAX_SPEC_BYTES, Spec, SpecError, load, parse
from hinoki.parity import fromopenapi
from hinoki.parity.catalogue import Catalogue, CatalogueError
from hinoki.parity.contract import (
    ContractReport,
    Finding,
    apply_allowlist,
    diff_documents,
    load_allowlist,
)
from hinoki.parity.dbrows import DbError
from hinoki.parity.redact import Redactor
from hinoki.parity.report import EXIT_USAGE
from hinoki.parity.runner import DEFAULT_DEADLINE, MAX_CONCURRENCY, Runner

OPENAPI_PATH = "/openapi.json"
FETCH_TIMEOUT = 15.0


def add_arguments(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    command = commands.add_parser(
        "diff-contract",
        help="compare two OpenAPI documents and, optionally, live GET answers",
        description="Each side is an OpenAPI JSON file, the URL of a running app "
        "(http://host:port or its /openapi.json) or a module:app target. Exit: 0 no "
        "unapproved difference, 1 differences, 2 usage, 3 incomplete.",
    )
    command.add_argument("ref", help="reference document, URL or module:app")
    command.add_argument("cand", help="candidate document, URL or module:app")
    command.add_argument("--report", type=Path, help="write the JSON report here")
    command.add_argument(
        "--allowlist", type=Path, help="TOML file of approved differences"
    )
    command.add_argument(
        "--allow-unused",
        action="store_true",
        help="do not fail on allowlist entries that matched nothing",
    )
    command.add_argument(
        "--key-order",
        action="store_true",
        help="also report a different property order in response objects",
    )
    command.add_argument(
        "--sample",
        action="store_true",
        help="also send the GET operations to both running apps",
    )
    command.add_argument("--ref-base", help="reference base URL for --sample")
    command.add_argument("--cand-base", help="candidate base URL for --sample")
    command.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help=f"1-{MAX_CONCURRENCY} live samples at once (default 1)",
    )
    command.add_argument(
        "--deadline",
        type=float,
        default=DEFAULT_DEADLINE,
        help="seconds for the live samples (default 1800)",
    )
    command.add_argument(
        "--header",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="for --sample: send this header to both apps (Host, Cookie, a tenant "
        "header; repeatable); a secret value is redacted in the report",
    )
    command.add_argument("--redact-header", action="append", default=[], metavar="NAME")
    command.add_argument("--redact-query", action="append", default=[], metavar="NAME")


def is_url(source: str) -> bool:
    return source.startswith(("http://", "https://"))


def split_url(source: str) -> tuple[str, str]:
    """``(base, document URL)`` of an app URL or of its ``.json`` document URL."""
    parts = urlsplit(source)
    if parts.username or parts.password or parts.query or parts.fragment:
        raise CatalogueError(
            "a URL must not carry userinfo, a query or a fragment: "
            f"{parts.scheme}://{parts.hostname}"
        )
    path = parts.path.rstrip("/")
    root = f"{parts.scheme}://{parts.netloc}"
    if path.endswith(".json"):
        return root + path.rsplit("/", 1)[0], root + path
    return root + path, root + path + OPENAPI_PATH


async def afetch(url: str) -> bytes:
    async with HTTPClient(allow_private_addresses=True) as client:
        response = await client.aget(
            url,
            timeouts=Timeouts(connect=5.0, read=FETCH_TIMEOUT, total=FETCH_TIMEOUT),
            retry=Retry(attempts=1),
            follow_redirects=False,
            max_response_bytes=MAX_SPEC_BYTES,
        )
    if response.status != HTTPStatus.OK:
        raise SpecError(f"{url} answered {response.status}, not 200")
    return response.body


def fetch(url: str) -> Spec:
    try:
        return parse(asyncio.run(afetch(url)))
    except HTTPClientError as error:
        raise SpecError(f"{url}: {type(error).__name__}: {error}") from None


def load_source(source: str) -> Spec:
    if is_url(source):
        return fetch(split_url(source)[1])
    if Path(source).is_file() or ":" not in source:
        return load(Path(source))
    return parse(jsontext.dumps(build_app(source).openapi()).encode())


def base_url(source: str, explicit: str | None, label: str) -> str:
    if explicit:
        return explicit
    if is_url(source):
        return split_url(source)[0]
    raise CatalogueError(f"--sample needs {label} when {source!r} is not a URL")


def sample_headers(items: list[str]) -> tuple[tuple[str, str], ...]:
    """``NAME=VALUE`` options as header pairs."""
    pairs = []
    for item in items:
        name, separator, value = item.partition("=")
        if not separator or not name.strip():
            raise CatalogueError(f"--header {name!r} is not NAME=VALUE")
        pairs.append((name.strip().lower(), value))
    return tuple(pairs)


def sample(args: argparse.Namespace, spec: Spec) -> ContractReport:
    """Run the document's GET operations against both apps; findings plus errors."""
    catalogue = Catalogue.parse(tomllib.loads(fromopenapi.starter(spec)))
    catalogue = dataclasses.replace(
        catalogue,
        default_headers=catalogue.default_headers + sample_headers(args.header),
    )
    runner = Runner(
        ref=base_url(args.ref, args.ref_base, "--ref-base"),
        cand=base_url(args.cand, args.cand_base, "--cand-base"),
        catalogue=catalogue,
        concurrency=args.concurrency,
        deadline=args.deadline,
        redact_headers=args.redact_header,
        redact_queries=args.redact_query,
    )
    report = runner.run_all()
    findings = [
        Finding(d.aspect, r.case.source, d.where, d.ref, d.cand, "live")
        for r in report.results
        for d in r.differences
    ]
    problems = tuple(
        f"{r.case.source}: {r.detail}" for r in report.results if r.outcome == "error"
    )
    sampled = sum(r.outcome not in {"skipped", "error"} for r in report.results)
    if report.interrupted:
        problems += ("interrupted",)
    return ContractReport(
        report.ref,
        report.cand,
        tuple(findings),
        incomplete=problems,
        sampled=sampled,
        redactor=runner.redactor,
    )


def build_report(args: argparse.Namespace) -> ContractReport:
    allowlist = load_allowlist(args.allowlist) if args.allowlist else ()
    ref, cand = load_source(args.ref), load_source(args.cand)
    findings = diff_documents(ref, cand, key_order=args.key_order)
    redactor = Redactor(headers=args.redact_header, queries=args.redact_query)
    incomplete: tuple[str, ...] = ()
    sampled = 0
    if args.sample:
        live = sample(args, ref)
        findings += live.findings
        incomplete, sampled, redactor = live.incomplete, live.sampled, live.redactor
    open_, approved, unused = apply_allowlist(findings, allowlist)
    return ContractReport(
        args.ref,
        args.cand,
        open_,
        approved,
        unused,
        incomplete,
        sampled,
        redactor,
        args.allow_unused,
    )


def run(args: argparse.Namespace) -> int:
    if not 1 <= args.concurrency <= MAX_CONCURRENCY:
        print(f"error: --concurrency must be 1-{MAX_CONCURRENCY}", file=sys.stderr)
        return EXIT_USAGE
    try:
        report = build_report(args)
        if args.report is not None:
            args.report.write_text(report.to_json(), encoding="utf-8")
    except (
        CatalogueError,
        SpecError,
        DbError,
        OSError,
        *USAGE_ERRORS,
        SystemExit,
    ) as error:
        print(f"error: {Redactor().urlish(str(error))}", file=sys.stderr)
        return EXIT_USAGE
    sys.stdout.write(report.table())
    return report.exit_code
