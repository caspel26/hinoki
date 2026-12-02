"""``hinoki parity init --from-openapi``: a starter catalogue of GET cases."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hinoki.__main__ import main
from hinoki.parity import Catalogue

SPEC = {
    "openapi": "3.1.0",
    "info": {"title": "t", "version": "1"},
    "paths": {
        "/users/{user_id}": {
            "get": {
                "operationId": "getUser",
                "parameters": [
                    {
                        "name": "user_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                        "example": "a/b c",
                    }
                ],
            },
            "delete": {"operationId": "deleteUser"},
        },
        "/items": {
            "get": {
                "operationId": "listItems",
                "parameters": [
                    {
                        "name": "kind",
                        "in": "query",
                        "required": True,
                        "schema": {"default": "a"},
                    },
                    {"name": "limit", "in": "query", "schema": {"default": 5}},
                    {
                        "name": "flag",
                        "in": "query",
                        "required": True,
                        "examples": {"x": {"value": True}},
                    },
                ],
            },
            "post": {"operationId": "createItem"},
        },
        "/widgets/{wid}": {
            "get": {
                "operationId": "getWidget",
                "parameters": [{"name": "wid", "in": "path", "required": True}],
            }
        },
        "/secure": {
            "get": {
                "operationId": "getUser",
                "parameters": [
                    {
                        "name": "x-tenant",
                        "in": "header",
                        "required": True,
                        "example": "t",
                    }
                ],
            }
        },
    },
}


def init(
    tmp_path: Path, spec: object = SPEC, name: str = "spec.json"
) -> tuple[int, Path]:
    source = tmp_path / name
    source.write_text(json.dumps(spec))
    output = tmp_path / "parity.toml"
    return main(
        ["parity", "init", "--from-openapi", str(source), "--output", str(output)]
    ), output


def test_get_operations_become_cases(tmp_path: Path) -> None:
    code, output = init(tmp_path)
    assert code == 0
    catalogue = Catalogue.load(output)
    cases = {case.id: case for case in catalogue.cases}
    assert set(cases) == {"getUser", "listItems", "getWidget", "getUser_2"}
    assert all(case.method == "GET" for case in catalogue.cases)
    assert cases["getUser_2"].path == "/users/a%2Fb%20c"
    assert cases["getUser_2"].skip is None
    assert cases["listItems"].query == (("kind", "a"), ("flag", True))
    assert cases["getWidget"].skip == "needs a value for wid"
    assert cases["getUser"].path == "/secure"
    assert cases["getUser"].skip == "needs a value for x-tenant"


def test_an_existing_file_is_never_overwritten(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, output = init(tmp_path)
    first = output.read_text()
    code = main(
        [
            "parity",
            "init",
            "--from-openapi",
            str(tmp_path / "spec.json"),
            "--output",
            str(output),
        ]
    )
    assert code == 2
    assert "exists" in capsys.readouterr().err
    assert output.read_text() == first


def test_yaml_and_invalid_documents_are_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "spec.yaml").write_text("openapi: 3.1.0")
    out = tmp_path / "p.toml"
    assert (
        main(
            [
                "parity",
                "init",
                "--from-openapi",
                str(tmp_path / "spec.yaml"),
                "--output",
                str(out),
            ]
        )
        == 2
    )
    assert "JSON only" in capsys.readouterr().err
    code, _ = init(tmp_path, {"swagger": "2.0"}, "old.json")
    assert code == 2
    assert not out.exists()


def test_the_command_is_listed_in_the_top_level_help(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        main(["--help"])
    assert "parity" in capsys.readouterr().out
