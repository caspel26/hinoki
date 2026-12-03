"""``hinoki import openapi``: generate a Hinoki package from an OpenAPI document.

The document is data: it is never executed or fetched from, and the generated
code is only run by ``--verify``, in an isolated subprocess.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from hinoki.openapiimport import verify as verification
from hinoki.openapiimport import writer
from hinoki.openapiimport.model import build
from hinoki.openapiimport.names import NameBook
from hinoki.openapiimport.render import generated_files, module_files
from hinoki.openapiimport.spec import Spec, SpecError, load
from hinoki.scaffold import NAME, RESERVED_NAMES
from hinoki.sourcenames import snake_name

PREVIEW_PACKAGE = "app"
# --profile NAME: the module whose ``Schema`` the generated classes derive from.
PROFILE_SCHEMAS = {
    "django-ninja": "hinoki.porting.django_ninja",
    "django-rest-framework": "hinoki.porting.django_rest_framework",
    "fastapi": "hinoki.porting.fastapi",
    "litestar": "hinoki.porting.litestar",
}


def add_arguments(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    group = commands.add_parser(
        "import",
        help="turn an API description into a Hinoki package",
        description="Generate Hinoki source from an existing API description.",
    )
    actions = group.add_subparsers(dest="action", required=True)
    sub = actions.add_parser(
        "openapi",
        help="generate routes, schemas, errors and security stubs from OpenAPI JSON",
        description="Read an OpenAPI 3.x JSON document and write a package of "
        "routes whose handlers raise NotImplementedError. Re-runs never "
        "overwrite edited files.",
    )
    sub.add_argument("spec", type=Path, help="OpenAPI document (JSON only)")
    sub.add_argument("--output", type=Path, help="package directory (default: print)")
    sub.add_argument("--package", help="dotted import path of --output")
    sub.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if regeneration would change a file; writes nothing",
    )
    sub.add_argument(
        "--profile",
        choices=sorted(PROFILE_SCHEMAS),
        help="derive the generated schemas from that profile's Schema base",
    )
    sub.add_argument(
        "--verify",
        action="store_true",
        help="import the result in an isolated interpreter and compare its OpenAPI",
    )


def schema_module(args: argparse.Namespace) -> str:
    return PROFILE_SCHEMAS.get(args.profile, "hinoki")


def package_name(output: Path | None, given: str | None) -> str:
    name = given or (
        snake_name(output.name, set(), fallback="api", reserved=RESERVED_NAMES)
        if output is not None
        else PREVIEW_PACKAGE
    )
    for part in name.split("."):
        if not NAME.fullmatch(part) or part in RESERVED_NAMES:
            raise SpecError(f"{part!r} is not a usable package name; pass --package")
    return name


def preview(args: argparse.Namespace, package: str) -> int:
    spec = load(args.spec)
    model = build(spec, NameBook(), package)
    model.schema_module = schema_module(args)
    files = {**generated_files(model, package), **module_files(model, package)}
    for rel, text in files.items():
        if text:
            sys.stdout.write(f"# ---- {rel} ----\n{text}\n")
    return 0


def generate(args: argparse.Namespace) -> int:
    package = package_name(args.output, args.package)
    if args.output is None:
        if args.check or args.verify:
            raise SpecError("--check and --verify need --output")
        return preview(args, package)
    if args.check and args.verify:
        raise SpecError("use --check or --verify, not both")
    spec = load(args.spec)
    outcome = writer.run(
        spec, args.output, package, check=args.check, schema_module=schema_module(args)
    )
    for line in outcome.lines:
        print(line, file=sys.stderr)
    if args.verify and outcome.status == 0:
        return verified(spec, args.output, package)
    return outcome.status


def verified(spec: Spec, output: Path, package: str) -> int:
    problems = verification.verify(spec, output, package, writer.read_manifest(output))
    for problem in problems:
        print(f"verify: {problem}", file=sys.stderr)
    if not problems:
        print("verify: the regenerated OpenAPI matches the document", file=sys.stderr)
    return 1 if problems else 0


def run(args: argparse.Namespace) -> int:
    try:
        return generate(args)
    except SpecError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
