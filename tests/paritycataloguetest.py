"""Loading, validating and resolving a parity catalogue."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from hinoki.parity.catalogue import (
    Catalogue,
    CatalogueError,
    EnvRef,
    build_request,
)

TOML = """
version = 1

[defaults]
headers = { host = "tenant.example.test" }
timeout = 10

[headers]
ignore = ["date"]
properties = { "x-request-id" = "present" }

[[case]]
id = "me"
source = "users module"
method = "GET"
path = "/api/me"
query = { fields = "id,plan", n = 3 }
headers = { authorization = { env = "T_TOKEN", prefix = "Bearer " } }
unordered = ["$.items"]
body_properties = { "$.id" = "uuid7" }

[[case]]
id = "create"
method = "POST"
path = "/api/things"
json = { name = "x" }

[[divergence]]
case = "create"
id = "GAP-1"
reason = "different error page"
aspects = ["status", "header:content-type"]
"""


def write(tmp_path: Path, text: str, name: str = "p.toml") -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


def minimal(**case: object) -> dict[str, object]:
    base: dict[str, object] = {"id": "a", "method": "GET", "path": "/x"}
    base.update(case)
    return {"version": 1, "case": [base]}


def test_toml_and_json_load_to_the_same_catalogue(tmp_path: Path) -> None:
    from_toml = Catalogue.load(write(tmp_path, TOML))
    document = json.dumps(tomllib.loads(TOML))
    from_json = Catalogue.load(write(tmp_path, document, "p.json"))
    assert from_toml == from_json
    assert [c.id for c in from_toml.cases] == ["me", "create"]
    me = from_toml.cases[0]
    assert me.headers == (("authorization", EnvRef("T_TOKEN", "Bearer ")),)
    assert me.query == (("fields", "id,plan"), ("n", 3))
    assert from_toml.divergences[0].aspects == ("status", "header:content-type")


def test_yaml_and_unknown_extensions_are_refused(tmp_path: Path) -> None:
    for name in ("p.yaml", "p.yml", "p.txt"):
        with pytest.raises(CatalogueError, match="TOML or JSON"):
            Catalogue.load(write(tmp_path, "version: 1", name))


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"version": 1, "cases": []}, "unknown key"),
        ({"version": 2, "case": []}, "version"),
        (minimal(typo=1), "unknown key"),
        (minimal(method="TRACE"), "method"),
        (minimal(path="x"), "path"),
        (minimal(path="/a\r\nb"), "path"),
        (minimal(path="/a?b=1"), "path"),
        (minimal(timeout=0), "timeout"),
        (minimal(timeout=121), "timeout"),
        (minimal(id="bad id"), "id"),
        (minimal(json={"a": 1}, body="x"), "json"),
        (minimal(unordered=["items"]), "path"),
        (minimal(body_properties={"$.a": "magic"}), "property"),
        (minimal(headers={"authorization": "Bearer abc"}), "env"),
        (minimal(headers={"Cookie": "a=b"}), "env"),
        (minimal(headers={"x-api-key": "k"}), "env"),
        (minimal(headers={"proxy-authorization": "k"}), "env"),
        (minimal(query={"token": "abc"}), "env"),
        (minimal(headers={"bad name": "v"}), "header"),
        (minimal(headers={"x": "a\r\nb"}), "header"),
        (minimal(headers={"x": {"env": "A", "other": 1}}), "env"),
        (minimal(db={"query": "delete from t"}), "select"),
        ({"version": 1, "case": [{"id": "a"}]}, "method"),
    ],
)
def test_validation_errors(data: dict[str, object], message: str) -> None:
    with pytest.raises(CatalogueError, match=message):
        Catalogue.parse(data)


def test_duplicate_ids_and_divergence_rules() -> None:
    twice = {"version": 1, "case": [minimal()["case"][0], minimal()["case"][0]]}  # type: ignore[index]
    with pytest.raises(CatalogueError, match="duplicate"):
        Catalogue.parse(twice)
    base = minimal()
    entry = {"case": "zzz", "id": "G", "reason": "r", "aspects": ["status"]}
    with pytest.raises(CatalogueError, match="unknown case"):
        Catalogue.parse({**base, "divergence": [entry]})
    good = {**entry, "case": "a"}
    with pytest.raises(CatalogueError, match="more than one"):
        Catalogue.parse({**base, "divergence": [good, {**good, "id": "H"}]})
    with pytest.raises(CatalogueError, match="aspect"):
        Catalogue.parse({**base, "divergence": [{**good, "aspects": ["nope"]}]})
    with pytest.raises(CatalogueError, match="reason"):
        Catalogue.parse({**base, "divergence": [{**good, "reason": ""}]})


def test_limits(tmp_path: Path) -> None:
    many = {
        "version": 1,
        "case": [{"id": f"c{i}", "method": "GET", "path": "/x"} for i in range(10_001)],
    }
    with pytest.raises(CatalogueError, match="10000"):
        Catalogue.parse(many)
    big = write(tmp_path, "#" + "x" * (4 * 1024 * 1024 + 1), "big.toml")
    with pytest.raises(CatalogueError, match="larger"):
        Catalogue.load(big)
    with pytest.raises(CatalogueError, match="body"):
        Catalogue.parse(minimal(method="POST", body="x" * (1024 * 1024 + 1)))
    with pytest.raises(CatalogueError, match="not valid"):
        Catalogue.load(write(tmp_path, "version = ", "bad.toml"))
    with pytest.raises(CatalogueError, match="duplicate"):
        Catalogue.load(write(tmp_path, '{"version": 1, "version": 1}', "d.json"))
    with pytest.raises(CatalogueError, match="cannot read"):
        Catalogue.load(tmp_path / "missing.toml")


def test_env_references_resolve_and_a_missing_one_is_an_error(tmp_path: Path) -> None:
    catalogue = Catalogue.load(write(tmp_path, TOML))
    with pytest.raises(CatalogueError, match="T_TOKEN"):
        catalogue.secrets({})
    with pytest.raises(CatalogueError, match="T_TOKEN"):
        catalogue.secrets({"T_TOKEN": ""})
    secrets = catalogue.secrets({"T_TOKEN": "s3cr3t-value"})
    assert secrets == {"T_TOKEN": "s3cr3t-value"}


def test_build_request_merges_defaults_and_encodes(tmp_path: Path) -> None:
    catalogue = Catalogue.load(write(tmp_path, TOML))
    request = build_request(catalogue, catalogue.cases[0], {"T_TOKEN": "abc"})
    assert request.method == "GET"
    assert request.target == "/api/me?fields=id%2Cplan&n=3"
    assert request.host == "tenant.example.test"
    assert dict(request.headers) == {"authorization": "Bearer abc"}
    assert request.body is None
    post = build_request(catalogue, catalogue.cases[1], {})
    assert post.body == b'{"name":"x"}'
    assert ("content-type", "application/json") in post.headers
    assert post.timeout == 10


def test_json_body_may_carry_env_references() -> None:
    catalogue = Catalogue.parse(
        minimal(method="POST", json={"password": {"env": "PW"}, "n": [1, True]})
    )
    assert catalogue.secrets({"PW": "pw-value"}) == {"PW": "pw-value"}
    request = build_request(catalogue, catalogue.cases[0], {"PW": "pw-value"})
    assert request.body == b'{"password":"pw-value","n":[1,true]}'


def test_skip_and_display_path() -> None:
    catalogue = Catalogue.parse(
        minimal(
            skip="needs a value for id", query={"access_token": {"env": "A"}, "q": "1"}
        )
    )
    case = catalogue.cases[0]
    assert case.skip == "needs a value for id"
    assert repr(EnvRef("A", "Bearer ")) == "EnvRef('A')"


@pytest.mark.parametrize(
    "header", ["X-HTTP-Method-Override", "x-hTtP-mEtHoD", "X-Method-Override"]
)
def test_method_override_headers_are_rejected_in_defaults_and_cases(
    header: str,
) -> None:
    for catalogue in (
        minimal(headers={header: "DELETE"}),
        {**minimal(), "defaults": {"headers": {header: {"env": "METHOD"}}}},
    ):
        with pytest.raises(CatalogueError, match="method override header"):
            Catalogue.parse(catalogue)
