"""Benchmark: page templates, component construction and two page renders.

Micro cases (isolated calls, no I/O):

* ``admin_navitem``: ``Templates.render("navitem", ...)`` (``core.AdminTemplate``);
* ``admin_shell``: ``Templates.render("shell", ...)`` with nine values;
* ``ui_template``: ``core.UiTemplate.render`` with two values;
* ``mail_for_20`` and ``mail_for_50``: ``core.MailTemplate.render`` of a ``for``
  loop over 20 and 50 dict rows (the cost of converting Python values);
* ``schema_build``, ``dataclass_build``, ``legacy_component_build``: building
  a two-field ``Schema``, a frozen dataclass and a decorated ``ui.Component``.

Page probes (in-process ``ASGIClient`` over SQLite, no network): ``GET
/admin/usage`` and ``GET /p`` render the same blocks, a section with one
component and a 50-row table whose cells hold a ``Link`` and a component.

A case whose engine no longer exists is reported as skipped, so the script can
be run on later revisions. Build the extension in release mode first. To
compare two revisions use a separate Cargo target directory per side; see
``benchmarks/README.md``.

Run: ``uv run --locked python benchmarks/templatebench.py --output out.json``.
"""

import argparse
import asyncio
import dataclasses
import functools
import json
import platform
import statistics
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import hinoki
from hinoki import Access, Hinoki, Schema, core, http, ui
from hinoki.admin import Admin, Page, PageRequest, Section, Table
from hinoki.auth import BaseAuth, Caller
from hinoki.db import DatabaseModule
from hinoki.testing import ASGIClient
from hinoki.ui.templates import Raw, Templates

SAMPLES = 7
MICRO_LOOPS = 20000
PAGE_REQUESTS = 200
ROWS = 50
HTTP_OK = 200


class Open(BaseAuth[str]):
    async def authenticate(self, credentials: object) -> Caller[str]:  # noqa: ARG002
        return Caller(id="ops", user="ops", permissions=frozenset({"*"}))


class Point(Schema):
    label: str
    value: int


@dataclasses.dataclass(frozen=True)
class Plain:
    label: str
    value: int


@dataclasses.dataclass(frozen=True)
class Meter(ui.Component):
    template = '<span class="meter">{{ label }}: <b>{{ value }}</b>%</span>'
    label: str
    value: int


def micro_cases() -> dict[str, Callable[[], object]]:
    """Name to zero-argument callable; a case that cannot be built is left out."""
    templates = Templates(None, "studio")
    cases: dict[str, Callable[[], object]] = {}
    navitem = {
        "href": "/admin/posts",
        "current": Raw(' aria-current="page"'),
        "icon": "file",
        "label": "Posts",
        "count": Raw('<span class="hn-count">12</span>'),
    }
    cases["admin_navitem"] = lambda: templates.render("navitem", **navitem)
    shell = {
        "edit": "drawer",
        "layout": "sidebar",
        "list_style": "table",
        "sidebar": Raw("<aside>" + "x" * 800 + "</aside>"),
        "topbar": Raw("<header>" + "x" * 300 + "</header>"),
        "header": Raw("<div>" + "x" * 200 + "</div>"),
        "notice": Raw(""),
        "content": Raw("<table>" + "x" * 5000 + "</table>"),
        "drawer": Raw(""),
    }
    cases["admin_shell"] = lambda: templates.render("shell", **shell)
    ui_template = getattr(core, "UiTemplate", None)
    if ui_template is not None:
        compiled = ui_template('<p class="a">{{ name }} <b>{{ other }}</b></p>')
        values = {"name": "Ann <x>", "other": "42"}
        cases["ui_template"] = lambda: compiled.render(values, Raw)
    mail_source = (
        "<ul>{% for r in rows %}<li>{{ r.name }} {{ r.n }}</li>{% endfor %}</ul>"
    )
    mail = core.MailTemplate("bench", "subject", mail_source)
    for count in (20, ROWS):
        rows = {"rows": [{"name": f"n{i}", "n": i} for i in range(count)]}
        cases[f"mail_for_{count}"] = functools.partial(mail.render, rows)
    cases["schema_build"] = lambda: Point(label="Used", value=40)
    cases["dataclass_build"] = lambda: Plain(label="Used", value=40)
    cases["legacy_component_build"] = lambda: Meter("Used", 40)
    return cases


def blocks() -> list[ui.Block]:
    rows = [(ui.Link(f"user {i}", f"/u/{i}"), Meter("quota", i)) for i in range(ROWS)]
    return [Section("Quota", Meter("disk", 40)), Table(("User", "Quota"), rows)]


def page_app(directory: Path) -> Hinoki:
    site = Admin(access=Access(auth=Open(), permissions=[]), secret="s" * 40)

    @site.page("/usage", title="Usage")
    async def usage(page: PageRequest[None]) -> Page:
        return Page(*blocks())

    pages = ui.PageRenderer(site="Bench")

    @http.get("/p", renderers=[pages])
    async def probe() -> ui.Page:
        return ui.Page(*blocks(), title="Probe")

    return Hinoki(
        include=[site, pages, probe],
        modules=[DatabaseModule(f"sqlite://{directory / 'bench.sqlite3'}")],
    )


def summary(samples: list[float]) -> dict[str, Any]:
    mean = statistics.mean(samples)
    cv = statistics.stdev(samples) / mean * 100 if len(samples) > 1 else 0.0
    return {
        "samples_us": samples,
        "median_us": statistics.median(samples),
        "cv_percent": cv,
    }


def sample_micro(fn: Callable[[], object], loops: int) -> float:
    start = time.perf_counter()
    for _ in range(loops):
        fn()
    return (time.perf_counter() - start) / loops * 1e6


async def sample_page(client: ASGIClient, path: str, requests: int) -> float:
    start = time.perf_counter()
    for _ in range(requests):
        reply = await client.get(path)
        assert reply.status == HTTP_OK, (path, reply.status)
    return (time.perf_counter() - start) / requests * 1e6


async def run_pages(samples: int, requests: int) -> dict[str, Any]:
    results: dict[str, Any] = {}
    with tempfile.TemporaryDirectory() as directory:
        app = page_app(Path(directory))
        async with ASGIClient(app, strict_errors=False) as client:
            for name, path in (("page_admin_usage", "/admin/usage"), ("page_ui", "/p")):
                await sample_page(client, path, 20)
                data = [
                    await sample_page(client, path, requests) for _ in range(samples)
                ]
                results[name] = summary(data)
    return results


def run(samples: int, loops: int, requests: int, run_pages_too: bool) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for name, fn in micro_cases().items():
        sample_micro(fn, max(loops // 10, 1))
        results[name] = summary([sample_micro(fn, loops) for _ in range(samples)])
    if run_pages_too:
        results.update(asyncio.run(run_pages(samples, requests)))
    return results


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=SAMPLES)
    parser.add_argument("--loops", type=int, default=MICRO_LOOPS)
    parser.add_argument("--requests", type=int, default=PAGE_REQUESTS)
    parser.add_argument("--no-pages", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    results = run(args.samples, args.loops, args.requests, not args.no_pages)
    for name, data in results.items():
        print(f"{name:24} {data['median_us']:10.3f} us  cv {data['cv_percent']:5.1f}%")
    if args.output:
        output = {
            "environment": {
                "python": sys.version,
                "platform": platform.platform(),
                "processor": platform.processor(),
                "hinoki": hinoki.__version__,
            },
            "parameters": {
                "samples": args.samples,
                "micro_loops": args.loops,
                "page_requests": args.requests,
                "rows": ROWS,
            },
            "results": results,
        }
        args.output.write_text(json.dumps(output, indent=2) + "\n")


if __name__ == "__main__":
    main()
