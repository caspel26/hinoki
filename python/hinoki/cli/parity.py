"""``hinoki parity``: run one request catalogue against two servers and compare.

Exit codes: 0 every case equal (or an expected, listed divergence, or skipped),
1 a case diverged or a listed divergence was fixed, 2 usage or catalogue error,
3 results incomplete (a transport error, a timeout, the deadline or Ctrl-C).
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import os
import sys
from pathlib import Path

from hinoki.openapiimport.spec import SpecError
from hinoki.parity import fromopenapi
from hinoki.parity.catalogue import Catalogue, CatalogueError
from hinoki.parity.dbrows import DbError
from hinoki.parity.report import EXIT_USAGE, Report
from hinoki.parity.runner import DEFAULT_DEADLINE, MAX_CONCURRENCY, Runner
from hinoki.terminal import Style

DB_VARIABLES = ("HINOKI_PARITY_REF_DB", "HINOKI_PARITY_CAND_DB")


def add_arguments(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    group = commands.add_parser(
        "parity",
        help="send one request catalogue to two servers and compare the answers",
        description="Differential runner for a port: the same requests go to a "
        "reference and a candidate server and status, headers and body are "
        'compared. Secrets only through { env = "NAME" } in the catalogue.',
    )
    actions = group.add_subparsers(dest="action", required=True)
    runner = actions.add_parser(
        "run",
        help="run a catalogue against --ref and --cand",
        description="Only GET cases run by default; other methods need "
        "--allow-mutations (or --skip-mutations to leave them out). Exit: 0 equal, "
        "1 diverged or fixed, 2 usage, 3 incomplete.",
    )
    runner.add_argument("catalogue", type=Path, help="parity.toml or parity.json")
    runner.add_argument("--ref", required=True, help="reference server base URL")
    runner.add_argument("--cand", required=True, help="candidate server base URL")
    runner.add_argument("--report", type=Path, help="write the JSON report here")
    runner.add_argument("--matrix", type=Path, help="write the Markdown matrix here")
    modes = runner.add_mutually_exclusive_group()
    modes.add_argument(
        "--allow-mutations",
        action="store_true",
        help="also send HEAD, OPTIONS, QUERY and write methods (run serially)",
    )
    modes.add_argument(
        "--skip-mutations",
        action="store_true",
        help="skip the cases that need --allow-mutations instead of refusing the run",
    )
    runner.add_argument(
        "--ref-db",
        help="read-only DSN of the reference database (or HINOKI_PARITY_REF_DB)",
    )
    runner.add_argument(
        "--cand-db",
        help="read-only DSN of the candidate database (or HINOKI_PARITY_CAND_DB)",
    )
    runner.add_argument(
        "--ref-recorder", help="URL listing the reference's outbound calls"
    )
    runner.add_argument(
        "--cand-recorder", help="URL listing the candidate's outbound calls"
    )
    runner.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help=f"1-{MAX_CONCURRENCY} cases at once (GET-only catalogues, default 1)",
    )
    runner.add_argument(
        "--deadline",
        type=float,
        default=DEFAULT_DEADLINE,
        help="seconds for the whole run (default 1800)",
    )
    runner.add_argument(
        "--redact-header",
        action="append",
        default=[],
        metavar="NAME",
        help="also mask this header's value in every output (repeatable)",
    )
    runner.add_argument(
        "--redact-query",
        action="append",
        default=[],
        metavar="NAME",
        help="also mask this query parameter's value (repeatable)",
    )
    init = actions.add_parser(
        "init",
        help="write a starter catalogue",
        description="Write a catalogue of GET cases from an OpenAPI JSON document. "
        "Never overwrites a file.",
    )
    init.add_argument("--from-openapi", required=True, type=Path, metavar="SPEC")
    init.add_argument("--output", required=True, type=Path)


def check_mutations(args: argparse.Namespace, catalogue: Catalogue) -> None:
    """Refuse a run that would silently leave out or send unsafe methods."""
    unsafe = [c for c in catalogue.cases if c.method != "GET" and not c.skip]
    if unsafe and not (args.allow_mutations or args.skip_mutations):
        raise CatalogueError(
            f"{len(unsafe)} case(s) use a method other than GET (first: "
            f"{unsafe[0].id}); pass --allow-mutations to send them or "
            "--skip-mutations to leave them out. Nothing was sent."
        )


def build_runner(args: argparse.Namespace) -> Runner:
    catalogue = Catalogue.load(args.catalogue)
    check_mutations(args, catalogue)
    return Runner(
        ref=args.ref,
        cand=args.cand,
        catalogue=catalogue,
        allow_mutations=args.allow_mutations,
        ref_db=args.ref_db or os.environ.get(DB_VARIABLES[0]),
        cand_db=args.cand_db or os.environ.get(DB_VARIABLES[1]),
        ref_recorder=args.ref_recorder,
        cand_recorder=args.cand_recorder,
        concurrency=args.concurrency,
        deadline=args.deadline,
        redact_headers=args.redact_header,
        redact_queries=args.redact_query,
    )


async def aexecute(runner: Runner) -> Report:
    async with runner:
        return await runner.arun_all()


def write_outputs(args: argparse.Namespace, report: Report) -> None:
    sys.stdout.write(report.matrix(Style.detect(sys.stdout)))
    for path, text in (
        (args.report, report.to_json()),
        (args.matrix, report.matrix()),
    ):
        if path is not None:
            path.write_text(text, encoding="utf-8")


def run_catalogue(args: argparse.Namespace) -> int:
    runner = build_runner(args)
    try:
        report = asyncio.run(aexecute(runner))
    except KeyboardInterrupt:
        report = dataclasses.replace(runner.partial_report(), interrupted=True)
    write_outputs(args, report)
    return report.exit_code


def init_catalogue(args: argparse.Namespace) -> int:
    count = fromopenapi.write(args.from_openapi, args.output)
    print(f"wrote {args.output} ({count} GET cases)", file=sys.stderr)
    return 0


def run(args: argparse.Namespace) -> int:
    try:
        if args.action == "init":
            return init_catalogue(args)
        return run_catalogue(args)
    except (CatalogueError, SpecError, DbError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_USAGE
