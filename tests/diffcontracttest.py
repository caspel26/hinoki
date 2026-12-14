"""``hinoki diff-contract`` against synthetic documents and loopback fake servers."""

from __future__ import annotations

import json
import threading
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from hinoki.__main__ import main

CANARY = "tok-diff-CANARY-VALUE"  # a synthetic value the tests hunt for


def document(
    *,
    status: str = "200",
    kind: str = "integer",
    header: str | None = "x-rate",
    order: tuple[str, str] = ("id", "name"),
) -> dict[str, Any]:
    fields = {"id": {"type": kind}, "name": {"type": "string"}}
    properties = {name: fields[name] for name in order}
    headers = {header: {"schema": {"type": "integer"}}} if header else {}
    return {
        "openapi": "3.1.0",
        "info": {"title": "t", "version": "1"},
        "paths": {
            "/pets": {
                "get": {
                    "responses": {
                        status: {
                            "description": "ok",
                            "headers": headers,
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["id"],
                                        "properties": properties,
                                    }
                                }
                            },
                        }
                    }
                }
            }
        },
    }


def serve(
    spec: dict[str, Any],
    pets: dict[str, Any],
    seen: list[dict[str, str]] | None = None,
) -> Generator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if seen is not None and self.path != "/openapi.json":
                seen.append({k.lower(): v for k, v in self.headers.items()})
            body = json.dumps(spec if self.path == "/openapi.json" else pets).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return None

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def write(tmp_path: Path, name: str, spec: dict[str, Any]) -> str:
    path = tmp_path / name
    path.write_text(json.dumps(spec))
    return str(path)


def diff(
    tmp_path: Path, ref: str, cand: str, *extra: str
) -> tuple[int, dict[str, Any]]:
    report = tmp_path / "report.json"
    code = main(["diff-contract", ref, cand, "--report", str(report), *extra])
    return code, json.loads(report.read_text()) if report.exists() else {}


def test_identical_documents_exit_zero(tmp_path: Path) -> None:
    ref = write(tmp_path, "a.json", document())
    cand = write(tmp_path, "b.json", document())
    code, report = diff(tmp_path, ref, cand)
    assert code == 0
    assert report["totals"]["different"] == 0


@pytest.mark.parametrize(
    ("changed", "aspect", "where"),
    [
        ({"kind": "string"}, "body", "200 $.id"),
        ({"header": None}, "header:x-rate", "200 header x-rate"),
        ({"status": "201"}, "status", "response 200"),
    ],
)
def test_one_difference_fails_and_is_reported(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    changed: dict[str, Any],
    aspect: str,
    where: str,
) -> None:
    ref = write(tmp_path, "a.json", document())
    cand = write(tmp_path, "b.json", document(**changed))
    code, report = diff(tmp_path, ref, cand)
    assert code == 1
    assert (aspect, where) in {(d["aspect"], d["where"]) for d in report["differences"]}
    assert aspect in capsys.readouterr().out


def test_key_order_is_opt_in(tmp_path: Path) -> None:
    ref = write(tmp_path, "a.json", document())
    cand = write(tmp_path, "b.json", document(order=("name", "id")))
    assert diff(tmp_path, ref, cand)[0] == 0
    code, report = diff(tmp_path, ref, cand, "--key-order")
    assert code == 1
    assert report["differences"][0]["aspect"] == "body-key-order"


def test_allowlist_approves_and_reports_unused(tmp_path: Path) -> None:
    ref = write(tmp_path, "a.json", document())
    cand = write(tmp_path, "b.json", document(kind="string"))
    allow = tmp_path / "allow.toml"
    allow.write_text(
        '[[divergence]]\nid = "GAP-1"\nreason = "ids are strings now"\n'
        'operation = "GET /pets"\naspects = ["body"]\n'
    )
    code, report = diff(tmp_path, ref, cand, "--allowlist", str(allow))
    assert code == 0
    assert report["differences"][0]["allowlist"] == "GAP-1"
    code, report = diff(tmp_path, ref, ref, "--allowlist", str(allow))
    assert code == 1
    assert report["unused_allowlist"][0]["id"] == "GAP-1"
    assert diff(tmp_path, ref, ref, "--allowlist", str(allow), "--allow-unused")[0] == 0


@pytest.mark.parametrize(
    "text",
    [
        '[[divergence]]\nid = "A"\n',
        '[[divergence]]\nid = "A"\nreason = "r"\nextra = 1\n',
        "unknown = 1\n",
    ],
)
def test_allowlist_errors_are_usage_errors(tmp_path: Path, text: str) -> None:
    ref = write(tmp_path, "a.json", document())
    allow = tmp_path / "allow.toml"
    allow.write_text(text)
    assert main(["diff-contract", ref, ref, "--allowlist", str(allow)]) == 2


def test_live_apps_are_compared_and_secrets_are_masked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = document()
    ref_gen = serve(spec, {"id": 1, "name": "a"})
    cand_gen = serve(spec, {"id": 1, "name": "b"})
    ref, cand = next(ref_gen), next(cand_gen)
    try:
        assert diff(tmp_path, ref, cand)[0] == 0
        code, report = diff(tmp_path, ref, cand, "--sample")
        assert code == 1
        assert report["totals"]["sampled"] == 1
        live = [d for d in report["differences"] if d["origin"] == "live"]
        assert [d["operation"] for d in live] == ["GET /pets"]
        assert main(["diff-contract", f"{ref}?token={CANARY}", cand]) == 2
        assert CANARY not in capsys.readouterr().err
    finally:
        for generator in (ref_gen, cand_gen):
            generator.close()


def test_sample_sends_the_given_headers_to_both_apps(tmp_path: Path) -> None:
    spec = document()
    ref_seen: list[dict[str, str]] = []
    cand_seen: list[dict[str, str]] = []
    ref_gen = serve(spec, {"id": 1, "name": "a"}, ref_seen)
    cand_gen = serve(spec, {"id": 1, "name": "a"}, cand_seen)
    ref, cand = next(ref_gen), next(cand_gen)
    try:
        code, _ = diff(
            tmp_path,
            ref,
            cand,
            "--sample",
            "--header",
            "Host=tenant-a.example.test",
            "--header",
            "X-Tenant=a",
        )
    finally:
        for generator in (ref_gen, cand_gen):
            generator.close()
    assert code == 0
    for seen in (ref_seen, cand_seen):
        assert seen[0]["host"] == "tenant-a.example.test"
        assert seen[0]["x-tenant"] == "a"


def test_a_header_without_a_value_is_a_usage_error(tmp_path: Path) -> None:
    ref = write(tmp_path, "a.json", document())
    assert main(["diff-contract", ref, ref, "--sample", "--header", "nope"]) == 2


def test_sample_needs_a_base_for_files(tmp_path: Path) -> None:
    ref = write(tmp_path, "a.json", document())
    assert main(["diff-contract", ref, ref, "--sample"]) == 2


def test_missing_paths_operations_and_refs(tmp_path: Path) -> None:
    ref_doc = document()
    ref_doc["paths"]["/pets"]["post"] = {"responses": {"201": {"description": "ok"}}}
    ref_doc["paths"]["/owners"] = {"get": {"responses": {"200": {"description": "ok"}}}}
    ref_doc["components"] = {"schemas": {"Id": {"type": "integer"}}}
    ref_doc["paths"]["/pets"]["get"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]["properties"]["id"] = {"$ref": "#/components/schemas/Id"}
    ref = write(tmp_path, "a.json", ref_doc)
    cand = write(tmp_path, "b.json", document())
    code, report = diff(tmp_path, ref, cand)
    assert code == 1
    found = {(d["aspect"], d["operation"]) for d in report["differences"]}
    assert found == {("operation", "POST /pets"), ("path", "GET /owners")}


def test_union_cycle_through_all_of_terminates(tmp_path: Path) -> None:
    doc = document()
    doc["components"] = {
        "schemas": {
            "Pet": {"oneOf": [{"$ref": "#/components/schemas/Cat"}]},
            "Cat": {"allOf": [{"$ref": "#/components/schemas/Pet"}]},
        }
    }
    schema = doc["paths"]["/pets"]["get"]["responses"]["200"]["content"]
    schema["application/json"]["schema"] = {"$ref": "#/components/schemas/Pet"}
    path = write(tmp_path, "a.json", doc)
    assert diff(tmp_path, path, path)[0] == 0


def test_unreachable_server_is_a_usage_error_without_secrets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ref = write(tmp_path, "a.json", document())
    gen = serve({}, {})
    dead = next(gen)
    gen.close()
    assert main(["diff-contract", ref, dead]) == 2
    assert "error:" in capsys.readouterr().err
