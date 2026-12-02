"""``hinoki parity run`` against two real local servers.

Both servers are stdlib ``ThreadingHTTPServer`` threads on 127.0.0.1 with canned
answers, so every difference below is deliberate and every request the runner
makes is observable.
"""

from __future__ import annotations

import asyncio
import json
import socket
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import pytest

from hinoki.__main__ import main
from hinoki.parity import Catalogue, CatalogueError, Runner

SECRET = "tok-9f3c1d-SECRET-VALUE"  # noqa: S105 - a synthetic secret the tests hunt for
type Answer = tuple[int, list[tuple[str, str]], bytes]
type Route = Callable[[BaseHTTPRequestHandler], Answer] | Answer
type Routes = dict[tuple[str, str], Route]
type Servers = Callable[[Routes, Routes], tuple[Fake, Fake]]
JSON = ("content-type", "application/json")


def ok(body: object, *extra: tuple[str, str], status: int = 200) -> Answer:
    return status, [JSON, *extra], json.dumps(body).encode()


@dataclass
class Fake:
    """A server whose answers are ``routes[(method, path)]``; records requests."""

    routes: Routes
    seen: list[tuple[str, str, dict[str, str]]] = field(default_factory=list)
    delay: dict[str, float] = field(default_factory=dict)
    url: str = ""

    def start(self) -> Fake:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def handle_any(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                if length:
                    self.rfile.read(length)
                path = self.path.partition("?")[0]
                fake.seen.append(
                    (
                        self.command,
                        self.path,
                        {k.lower(): v for k, v in self.headers.items()},
                    )
                )
                time.sleep(fake.delay.get(path, 0))
                route = fake.routes.get((self.command, path))
                answer = route(self) if callable(route) else route
                status, headers, body = answer or (404, [JSON], b'{"detail":"nope"}')
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = handle_any

            def log_message(self, format: str, *args: object) -> None:
                return None

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def paths(self) -> list[str]:
        return [path for _, path, _ in self.seen]


@pytest.fixture
def servers() -> Iterator[Servers]:
    started: list[Fake] = []

    def make(ref: Routes, cand: Routes) -> tuple[Fake, Fake]:
        pair = (Fake(ref).start(), Fake(cand).start())
        started.extend(pair)
        return pair

    yield make
    for fake in started:
        fake.stop()


def catalogue_file(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "parity.toml"
    path.write_text("version = 1\n" + text)
    return path


def run(
    tmp_path: Path, catalogue: Path, ref: Fake | str, cand: Fake | str, *extra: str
) -> tuple[int, dict[str, Any], str]:
    report, matrix = tmp_path / "report.json", tmp_path / "matrix.md"
    code = main(
        [
            "parity",
            "run",
            str(catalogue),
            "--ref",
            ref if isinstance(ref, str) else ref.url,
            "--cand",
            cand if isinstance(cand, str) else cand.url,
            "--report",
            str(report),
            "--matrix",
            str(matrix),
            *extra,
        ]
    )
    document = json.loads(report.read_text()) if report.exists() else {}
    return code, document, matrix.read_text() if matrix.exists() else ""


def outcomes(document: dict[str, Any]) -> dict[str, str]:
    return {c["id"]: c["outcome"] for c in document["cases"]}


def aspects(document: dict[str, Any], case_id: str) -> list[str]:
    case = next(c for c in document["cases"] if c["id"] == case_id)
    return [d["aspect"] for d in case["differences"]]


GETS = """
[[case]]
id = "one"
method = "GET"
path = "/one"

[[case]]
id = "two"
method = "GET"
path = "/two"
query = { page = 2 }
"""


def same_routes() -> Routes:
    return {
        ("GET", "/one"): ok(
            {"id": 1, "name": "a"}, ("x-version", "7"), ("date", "now")
        ),
        ("GET", "/two"): ok({"items": [1, 2, 3]}),
    }


def test_equal_servers_give_exit_0_and_an_all_green_matrix(
    servers: Servers, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ref, cand = servers(same_routes(), same_routes())
    cand.routes[("GET", "/one")] = ok(
        {"id": 1, "name": "a"}, ("x-version", "7"), ("date", "later")
    )
    code, document, matrix = run(tmp_path, catalogue_file(tmp_path, GETS), ref, cand)
    assert code == 0
    assert outcomes(document) == {"one": "equal", "two": "equal"}
    assert document["totals"]["equal"] == 2
    assert document["totals"]["interrupted"] is False
    assert matrix.count("| equal |") == 2
    assert "2 cases: 2 equal" in capsys.readouterr().out
    assert ref.paths() == ["/one", "/two?page=2"]


def test_each_kind_of_difference_is_detected_with_its_aspect(
    servers: Servers, tmp_path: Path
) -> None:
    ref, cand = servers(
        {
            ("GET", "/order"): ok({"b": 1, "a": 2}),
            ("GET", "/flag"): ok({"v": 1}),
            ("GET", "/status"): ok({"x": 1}),
            ("GET", "/header"): ok({}, ("x-foo", "1")),
            ("GET", "/same"): ok({"x": 1}),
        },
        {
            ("GET", "/order"): ok({"a": 2, "b": 1}),
            ("GET", "/flag"): ok({"v": True}),
            ("GET", "/status"): ok({"x": 1}, status=404),
            ("GET", "/header"): ok({}, ("x-foo", "2")),
            ("GET", "/same"): ok({"x": 1}),
        },
    )
    text = "".join(
        f'\n[[case]]\nid = "{name}"\nmethod = "GET"\npath = "/{name}"\n'
        for name in ("order", "flag", "status", "header", "same")
    )
    code, document, matrix = run(tmp_path, catalogue_file(tmp_path, text), ref, cand)
    assert code == 1
    assert outcomes(document) == {
        "order": "diverged",
        "flag": "diverged",
        "status": "diverged",
        "header": "diverged",
        "same": "equal",
    }
    assert aspects(document, "order") == ["body-key-order"]
    assert aspects(document, "flag") == ["body"]
    assert aspects(document, "status") == ["status"]
    assert aspects(document, "header") == ["header:x-foo"]
    assert "body-key-order" in matrix
    assert document["cases"][2]["statuses"] == [200, 404]


def test_a_known_divergence_is_expected_until_it_is_fixed(
    servers: Servers, tmp_path: Path
) -> None:
    routes: Routes = {("GET", "/one"): ok({"id": 1})}
    differing: Routes = {("GET", "/one"): ok({"id": 1}, status=405)}
    text = """
[[case]]
id = "one"
method = "GET"
path = "/one"

[[divergence]]
case = "one"
id = "GAP-1"
reason = "the reference answers 405 here"
aspects = ["status"]
"""
    ref, cand = servers(routes, differing)
    code, document, _ = run(tmp_path, catalogue_file(tmp_path, text), ref, cand)
    case = document["cases"][0]
    assert (code, case["outcome"]) == (0, "expected")
    assert case["divergence"] == {
        "id": "GAP-1",
        "reason": "the reference answers 405 here",
    }
    # a difference outside the listed aspects is a real divergence
    cand.routes[("GET", "/one")] = ok({"id": 2}, status=405)
    code, document, _ = run(tmp_path, catalogue_file(tmp_path, text), ref, cand)
    assert (code, outcomes(document)) == (1, {"one": "diverged"})
    # the divergence disappears: strict xfail, exit 1
    cand.routes[("GET", "/one")] = ok({"id": 1})
    code, document, matrix = run(tmp_path, catalogue_file(tmp_path, text), ref, cand)
    assert (code, outcomes(document)) == (1, {"one": "fixed"})
    assert "fixed" in matrix


def test_a_secret_from_the_environment_appears_in_no_output(
    servers: Servers,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PARITY_TOKEN", SECRET)
    monkeypatch.setenv("PARITY_PW", f"{SECRET}-pw")

    def echo(suffix: str) -> Callable[[BaseHTTPRequestHandler], Answer]:
        def answer(handler: BaseHTTPRequestHandler) -> Answer:
            auth = handler.headers.get("authorization", "")
            return ok(
                {"auth": auth + suffix, "path": handler.path},
                ("x-echo", auth + suffix),
                ("set-cookie", f"sid={SECRET}{suffix}; Path=/"),
            )

        return answer

    ref, cand = servers({("GET", "/me"): echo("")}, {("GET", "/me"): echo("!")})
    text = """
[[case]]
id = "me"
method = "GET"
path = "/me"
query = { access_token = { env = "PARITY_TOKEN" }, q = "1" }
headers = { authorization = { env = "PARITY_TOKEN", prefix = "Bearer " } }
"""
    code, document, matrix = run(tmp_path, catalogue_file(tmp_path, text), ref, cand)
    assert code == 1
    assert ref.seen[0][2]["authorization"] == f"Bearer {SECRET}"  # it was really sent
    streams = capsys.readouterr()
    everything = [
        streams.out,
        streams.err,
        matrix,
        (tmp_path / "report.json").read_text(),
        json.dumps(document),
    ]
    assert all(SECRET not in text for text in everything)
    assert "[env:PARITY_TOKEN]" in (tmp_path / "report.json").read_text()
    assert "access_token=[env:PARITY_TOKEN]" in matrix
    assert "sid=[redacted sha256:" in matrix + (tmp_path / "report.json").read_text()


def test_a_missing_environment_variable_is_a_usage_error_and_nothing_is_sent(
    servers: Servers,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("PARITY_ABSENT", raising=False)
    ref, cand = servers(same_routes(), same_routes())
    text = GETS + '\nheaders = { authorization = { env = "PARITY_ABSENT" } }\n'
    code, _, _ = run(tmp_path, catalogue_file(tmp_path, text), ref, cand)
    assert code == 2
    assert "PARITY_ABSENT" in capsys.readouterr().err
    assert ref.seen == [] and cand.seen == []


POST = """
[[case]]
id = "create"
method = "POST"
path = "/things"
json = { name = "x" }
"""


def test_mutations_are_refused_without_the_flag_and_never_sent(
    servers: Servers, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ref, cand = servers({("POST", "/things"): ok({})}, {("POST", "/things"): ok({})})
    code, _, _ = run(tmp_path, catalogue_file(tmp_path, GETS + POST), ref, cand)
    assert code == 2
    assert "--allow-mutations" in capsys.readouterr().err
    assert ref.seen == [] and cand.seen == []


def test_mutations_run_with_the_flag_and_can_be_skipped_explicitly(
    servers: Servers, tmp_path: Path
) -> None:
    routes: Routes = {**same_routes(), ("POST", "/things"): ok({"id": 1}, status=201)}
    ref, cand = servers(routes, dict(routes))
    path = catalogue_file(tmp_path, GETS + POST)
    code, document, _ = run(tmp_path, path, ref, cand, "--allow-mutations")
    assert code == 0 and outcomes(document)["create"] == "equal"
    assert [m for m, _, _ in ref.seen].count("POST") == 1
    ref.seen.clear()
    code, document, matrix = run(tmp_path, path, ref, cand, "--skip-mutations")
    assert code == 0 and outcomes(document)["create"] == "skipped"
    assert "needs --allow-mutations" in matrix
    assert "POST" not in [m for m, _, _ in ref.seen]


def test_redirects_are_compared_not_followed(servers: Servers, tmp_path: Path) -> None:
    ref, cand = servers(
        {
            ("GET", "/go"): (302, [("location", "/landing-a")], b""),
            ("GET", "/landing-a"): ok({}),
        },
        {
            ("GET", "/go"): (302, [("location", "/landing-b")], b""),
            ("GET", "/landing-b"): ok({}),
        },
    )
    text = '[[case]]\nid = "go"\nmethod = "GET"\npath = "/go"\n'
    code, document, _ = run(tmp_path, catalogue_file(tmp_path, text), ref, cand)
    assert code == 1
    assert document["cases"][0]["statuses"] == [302, 302]
    assert aspects(document, "go") == ["header:location"]
    assert ref.paths() == ["/go"] and cand.paths() == ["/go"]


def test_a_timeout_and_an_unreachable_server_are_exit_3_with_the_rest_intact(
    servers: Servers, tmp_path: Path
) -> None:
    ref, cand = servers(
        {**same_routes(), ("GET", "/slow"): ok({})},
        {**same_routes(), ("GET", "/slow"): ok({})},
    )
    cand.delay["/slow"] = 3
    text = (
        GETS + '\n[[case]]\nid = "slow"\nmethod = "GET"\npath = "/slow"\ntimeout = 1\n'
    )
    started = time.monotonic()
    code, document, matrix = run(tmp_path, catalogue_file(tmp_path, text), ref, cand)
    assert time.monotonic() - started < 10
    assert code == 3
    assert outcomes(document) == {"one": "equal", "two": "equal", "slow": "error"}
    slow = document["cases"][2]
    assert slow["statuses"] == [200, None]
    assert "cand:" in slow["detail"]
    assert "error" in matrix
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        dead = f"http://127.0.0.1:{probe.getsockname()[1]}"
    code, document, _ = run(tmp_path, catalogue_file(tmp_path, GETS), ref, dead)
    assert code == 3
    assert set(outcomes(document).values()) == {"error"}
    assert document["cases"][0]["statuses"] == [200, None]


def test_the_error_exit_beats_a_divergence(servers: Servers, tmp_path: Path) -> None:
    ref, cand = servers(
        {("GET", "/a"): ok({"v": 1}), ("GET", "/b"): ok({})},
        {("GET", "/a"): ok({"v": 2}), ("GET", "/b"): ok({})},
    )
    cand.delay["/b"] = 3
    text = (
        '[[case]]\nid = "a"\nmethod = "GET"\npath = "/a"\n'
        '[[case]]\nid = "b"\nmethod = "GET"\npath = "/b"\ntimeout = 1\n'
    )
    code, document, _ = run(tmp_path, catalogue_file(tmp_path, text), ref, cand)
    assert outcomes(document) == {"a": "diverged", "b": "error"}
    assert code == 3


def test_host_override_reaches_the_server_and_a_bad_host_is_refused(
    servers: Servers, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def host_echo(handler: BaseHTTPRequestHandler) -> Answer:
        return ok({"host": handler.headers.get("host")})

    ref, cand = servers({("GET", "/h"): host_echo}, {("GET", "/h"): host_echo})
    good = (
        '[defaults]\nheaders = { host = "tenant.example.test" }\n'
        '[[case]]\nid = "h"\nmethod = "GET"\npath = "/h"\n'
    )
    code, _, _ = run(tmp_path, catalogue_file(tmp_path, good), ref, cand)
    assert code == 0
    assert ref.seen[0][2]["host"] == "tenant.example.test"
    ref.seen.clear()
    for bad in ('"a\\r\\nX-Injected: 1"', '"a b"', '"user@host"'):
        text = good.replace('"tenant.example.test"', bad)
        code, _, _ = run(tmp_path, catalogue_file(tmp_path, text), ref, cand)
        assert code == 2, bad
    assert "host" in capsys.readouterr().err.lower()
    assert ref.seen == []


def test_repeated_set_cookie_headers_are_all_compared(
    servers: Servers, tmp_path: Path
) -> None:
    both = ok({}, ("set-cookie", "a=1; Path=/"), ("set-cookie", "b=2; Path=/"))
    swapped = ok({}, ("set-cookie", "b=2; Path=/"), ("set-cookie", "a=1; Path=/"))
    fewer = ok({}, ("set-cookie", "a=1; Path=/"))
    text = '[[case]]\nid = "c"\nmethod = "GET"\npath = "/c"\n'
    ref, cand = servers({("GET", "/c"): both}, {("GET", "/c"): swapped})
    code, document, _ = run(tmp_path, catalogue_file(tmp_path, text), ref, cand)
    assert code == 0
    cand.routes[("GET", "/c")] = fewer
    code, document, _ = run(tmp_path, catalogue_file(tmp_path, text), ref, cand)
    assert code == 1
    assert aspects(document, "c") == ["header:set-cookie"]


def test_usage_errors(
    servers: Servers, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ref, cand = servers(same_routes(), same_routes())
    path = catalogue_file(tmp_path, GETS)
    assert main(["parity", "run", str(path), "--ref", ref.url, "--cand", ref.url]) == 2
    assert (
        main(["parity", "run", str(path), "--ref", "ftp://x", "--cand", cand.url]) == 2
    )
    assert (
        main(["parity", "run", str(path), "--ref", "http://u:p@h", "--cand", cand.url])
        == 2
    )
    assert (
        main(
            [
                "parity",
                "run",
                str(path),
                "--ref",
                ref.url,
                "--cand",
                cand.url,
                "--concurrency",
                "17",
            ]
        )
        == 2
    )
    assert (
        main(
            [
                "parity",
                "run",
                str(tmp_path / "none.toml"),
                "--ref",
                ref.url,
                "--cand",
                cand.url,
            ]
        )
        == 2
    )
    (tmp_path / "bad.yaml").write_text("version: 1")
    assert (
        main(
            [
                "parity",
                "run",
                str(tmp_path / "bad.yaml"),
                "--ref",
                ref.url,
                "--cand",
                cand.url,
            ]
        )
        == 2
    )
    capsys.readouterr()
    assert ref.seen == []


def test_concurrency_is_allowed_for_gets_and_refused_with_writes(
    servers: Servers, tmp_path: Path
) -> None:
    ref, cand = servers(same_routes(), same_routes())
    path = catalogue_file(tmp_path, GETS)
    code, document, _ = run(tmp_path, path, ref, cand, "--concurrency", "4")
    assert code == 0 and len(document["cases"]) == 2
    mixed = catalogue_file(tmp_path, GETS + POST)
    code, _, _ = run(
        tmp_path, mixed, ref, cand, "--concurrency", "4", "--allow-mutations"
    )
    assert code == 2


def test_the_deadline_marks_unrun_cases_as_errors(
    servers: Servers, tmp_path: Path
) -> None:
    ref, cand = servers(same_routes(), same_routes())
    ref.delay["/one"] = 2
    code, document, _ = run(
        tmp_path, catalogue_file(tmp_path, GETS), ref, cand, "--deadline", "0.5"
    )
    assert code == 3
    assert set(outcomes(document).values()) == {"error"}
    assert "deadline" in document["cases"][1]["detail"]


def test_the_report_is_deterministic(servers: Servers, tmp_path: Path) -> None:
    ref, cand = servers(same_routes(), same_routes())
    path = catalogue_file(tmp_path, GETS)
    run(tmp_path, path, ref, cand)
    first = (tmp_path / "report.json").read_bytes()
    run(tmp_path, path, ref, cand)
    assert (tmp_path / "report.json").read_bytes() == first


async def test_library_form_and_partial_report_on_cancellation(
    servers: Servers, tmp_path: Path
) -> None:
    ref, cand = servers(same_routes(), same_routes())
    ref.delay["/two"] = 5
    catalogue = Catalogue.load(catalogue_file(tmp_path, GETS))
    async with Runner(ref=ref.url, cand=cand.url, catalogue=catalogue) as runner:
        first = await runner.arun_case(catalogue.cases[0])
        assert first.ok and first.explain().startswith("one: equal")
        task = asyncio.create_task(runner.arun_all())
        await asyncio.sleep(0.8)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        report = runner.partial_report()
    assert report.interrupted
    assert report.exit_code == 3
    assert [r.outcome for r in report.results] == ["equal", "error"]
    assert '"interrupted": true' in report.to_json()


def test_runner_repr_and_construction_errors(tmp_path: Path) -> None:
    catalogue = Catalogue.load(catalogue_file(tmp_path, GETS))
    with pytest.raises(CatalogueError, match="same server"):
        Runner(ref="http://a:1", cand="http://a:1/", catalogue=catalogue)
    runner = Runner(ref="http://a:1", cand="http://b:1", catalogue=catalogue)
    assert repr(runner) == "Runner(2 cases)"


def make_db(path: Path, rows: list[tuple[int, str]]) -> str:
    with sqlite3.connect(path) as connection:
        connection.execute("create table t (id integer primary key, name text)")
        connection.executemany("insert into t values (?, ?)", rows)
    return f"sqlite://{path}"


DB_CASE = """
[[case]]
id = "rows"
method = "GET"
path = "/one"
db = { query = "select id, name from t where id >= $1 order by id", params = [1] }
"""


def test_db_rows_are_compared_and_differences_reported(
    servers: Servers, tmp_path: Path
) -> None:
    ref, cand = servers(same_routes(), same_routes())
    left = make_db(tmp_path / "a.db", [(1, "a"), (2, "b")])
    same = make_db(tmp_path / "b.db", [(1, "a"), (2, "b")])
    other = make_db(tmp_path / "c.db", [(1, "a"), (2, "X")])
    path = catalogue_file(tmp_path, DB_CASE)
    code, document, _ = run(
        tmp_path, path, ref, cand, "--ref-db", left, "--cand-db", same
    )
    assert (code, outcomes(document)) == (0, {"rows": "equal"})
    code, document, matrix = run(
        tmp_path, path, ref, cand, "--ref-db", left, "--cand-db", other
    )
    assert (code, outcomes(document)) == (1, {"rows": "diverged"})
    assert aspects(document, "rows") == ["db"]
    assert "[1].name" in matrix
    code, document, _ = run(tmp_path, path, ref, cand)
    assert (code, outcomes(document)) == (0, {"rows": "skipped"})
    code, _, _ = run(tmp_path, path, ref, cand, "--ref-db", left)
    assert code == 2


def test_the_database_password_is_never_printed(
    servers: Servers, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ref, cand = servers(same_routes(), same_routes())
    dsn = "postgres://parity:pw-s3cret-dsn@127.0.0.1:1/none"
    code, document, matrix = run(
        tmp_path, catalogue_file(tmp_path, DB_CASE), ref, cand,
        "--ref-db", dsn, "--cand-db", dsn.replace("none", "other"),
    )  # fmt: skip
    assert code == 3
    streams = capsys.readouterr()
    for text in (streams.out, streams.err, matrix, json.dumps(document)):
        assert "pw-s3cret-dsn" not in text


def test_recorders_compare_outbound_calls(servers: Servers, tmp_path: Path) -> None:
    ref, cand = servers(same_routes(), same_routes())
    calls_ref = [
        {
            "seq": 1,
            "method": "POST",
            "url": "https://idp.test/token",
            "headers": [["content-type", "application/json"]],
            "body": '{"a":1}',
        }
    ]
    calls_cand = [{**calls_ref[0], "body": '{"a":2}'}]
    recorder_ref, recorder_cand = servers(
        {("GET", "/calls"): lambda _h: ok({"calls": calls_ref if ref.seen else []})},
        {("GET", "/calls"): lambda _h: ok({"calls": calls_cand if cand.seen else []})},
    )
    code, document, _ = run(
        tmp_path, catalogue_file(tmp_path, GETS), ref, cand,
        "--ref-recorder", recorder_ref.url + "/calls",
        "--cand-recorder", recorder_cand.url + "/calls",
    )  # fmt: skip
    assert code == 1
    assert aspects(document, "one")[0] == "outbound"
    assert aspects(document, "two") == []
    code, _, _ = run(
        tmp_path,
        catalogue_file(tmp_path, GETS),
        ref,
        cand,
        "--ref-recorder",
        "http://x",
    )
    assert code == 2


def test_extra_redactions_apply_to_every_output(
    servers: Servers, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ref, cand = servers(
        {("GET", "/s"): ok({"q": "?token=abc"}, ("x-session", "session-one-1234"))},
        {("GET", "/s"): ok({"q": "?token=abd"}, ("x-session", "session-two-5678"))},
    )
    text = '[[case]]\nid = "s"\nmethod = "GET"\npath = "/s"\n'
    code, document, matrix = run(
        tmp_path,
        catalogue_file(tmp_path, text),
        ref,
        cand,
        "--redact-header",
        "x-session",
    )
    assert code == 1
    streams = capsys.readouterr()
    for output in (streams.out, matrix, json.dumps(document)):
        assert "session-one-1234" not in output
        assert "session-two-5678" not in output
    assert "[REDACTED]" in json.dumps(document)


def test_blocking_twins_open_their_own_clients(
    servers: Servers, tmp_path: Path
) -> None:
    ref, cand = servers(same_routes(), same_routes())
    catalogue = Catalogue.load(catalogue_file(tmp_path, GETS))
    runner = Runner(ref=ref.url, cand=cand.url, catalogue=catalogue)
    assert runner.run_case(catalogue.cases[0]).outcome == "equal"
    report = runner.run_all()
    assert [r.outcome for r in report.results] == ["equal", "equal"]
    assert report.exit_code == 0


async def test_blocking_twins_refuse_the_event_loop(
    servers: Servers, tmp_path: Path
) -> None:
    ref, cand = servers(same_routes(), same_routes())
    catalogue = Catalogue.load(catalogue_file(tmp_path, GETS))
    runner = Runner(ref=ref.url, cand=cand.url, catalogue=catalogue)
    with pytest.raises(RuntimeError, match="event loop"):
        runner.run_all()


TRICKY = 'a+b/c=d"e f&g%h'  # characters that every encoding rewrites


def test_a_secret_is_masked_in_its_encoded_forms_too(
    servers: Servers,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PARITY_TRICKY", TRICKY)

    def echo(suffix: str) -> Callable[[BaseHTTPRequestHandler], Answer]:
        def answer(handler: BaseHTTPRequestHandler) -> Answer:
            auth = handler.headers.get("authorization", "")
            return ok(
                {"path": handler.path + suffix, "auth": auth + suffix},
                ("location", f"/cb?token={handler.path.split('=')[1][:20]}"),
                ("x-echo", handler.path.partition("?")[2] + suffix),
            )

        return answer

    ref, cand = servers({("GET", "/t"): echo("")}, {("GET", "/t"): echo("!")})
    text = """
[[case]]
id = "t"
method = "GET"
path = "/t"
query = { access_token = { env = "PARITY_TRICKY" } }
headers = { authorization = { env = "PARITY_TRICKY", prefix = "Bearer " } }
"""
    code, document, matrix = run(tmp_path, catalogue_file(tmp_path, text), ref, cand)
    assert code == 1
    streams = capsys.readouterr()
    outputs = " ".join(
        [streams.out, streams.err, matrix, (tmp_path / "report.json").read_text()]
    )
    forms = {
        TRICKY,
        quote(TRICKY, safe=""),
        quote_plus(TRICKY),
        json.dumps(TRICKY)[1:-1],
        json.dumps(TRICKY, ensure_ascii=False)[1:-1],
    }
    for form in forms:
        assert form not in outputs, form
    assert len(document["cases"][0]["differences"]) >= 2


def test_parity_refuses_override_headers_before_sending_requests(
    servers: Servers, tmp_path: Path
) -> None:
    ref, cand = servers(same_routes(), same_routes())
    text = '[defaults]\nheaders = { "X-HTTP-Method-Override" = "DELETE" }\n' + GETS
    code, _, _ = run(
        tmp_path, catalogue_file(tmp_path, text), ref, cand, "--concurrency", "2"
    )
    assert code == 2
    assert ref.seen == cand.seen == []


def test_encoded_dsn_password_and_its_decoded_form_are_masked_in_reports(
    servers: Servers,
    tmp_path: Path,
) -> None:
    password = "Synthetic:/Password"  # noqa: S105 - synthetic fixture
    encoded = quote(password, safe="")
    lower_escapes = "Synthetic%3a%2fPassword"
    route: Routes = {("GET", "/one"): ok({"echo": [password, encoded, lower_escapes]})}
    ref, cand = servers(route, {("GET", "/one"): ok({"echo": ["a", "b", "c"]})})
    url = f"postgres://parity:{encoded}@127.0.0.1:1/unused"
    code, document, matrix = run(
        tmp_path,
        catalogue_file(tmp_path, GETS),
        ref,
        cand,
        "--ref-db",
        url,
        "--cand-db",
        url,
    )
    assert code == 1
    text = matrix + json.dumps(document)
    assert "[password]" in text
    assert all(value not in text for value in (password, encoded, lower_escapes))
