"""Project doctor tests: output stability and non-invasive execution."""

from __future__ import annotations

import json
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from hinoki import (
    API,
    Access,
    Hinoki,
    Mount,
    Schema,
    __main__,
    admin,
    crud,
    db,
    errors,
    http,
)
from hinoki.ai.mcp import DevProject, tool_explain_action
from hinoki.crypto import ClaimsJWTAuth, JWTKey
from hinoki.errors import RegistrationError
from hinoki.http.cors import Cors
from hinoki.http.middleware import Middleware
from hinoki.idempotency import Idempotency
from hinoki.modules import ModuleContext
from hinoki.orm import Model, field, pk, uuid_pk
from hinoki.ratelimit import MemoryLimits, RateLimit
from hinoki.renderers import JSONRenderer, TextRenderer
from hinoki.resources import CrudErrors, RowScope, from_user, lookup_user
from hinoki.rules import RuleSet
from hinoki.settings import AppSettings


def test_doctor_without_target_reports_environment_and_skips_app(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    code = __main__.main(["doctor", "--format", "json"])
    result = json.loads(capsys.readouterr().out)

    assert code == 0
    assert result["schema_version"] == 1
    checks = {item["id"]: item for item in result["checks"]}
    assert checks["project.manifest"]["status"] == "skipped"
    assert checks["environment.python"]["status"] == "ok"
    assert checks["application.load"]["status"] == "skipped"
    assert checks["application.lanes"]["status"] == "skipped"
    assert "value" not in str(result)


def test_doctor_loads_manifest_default_and_generates_openapi(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "hinoki.toml").write_text(
        '[project]\napplication = "tests.projects.inherited:create_app"\n',
        encoding="utf-8",
    )
    code = __main__.main(["doctor"])
    output = capsys.readouterr().out

    assert code == 0
    assert "project.manifest" in output
    assert "application.routes" in output
    assert "application.openapi" in output


def test_doctor_invalid_manifest_does_not_import_default_target(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "hinoki.toml").write_text("invalid = [", encoding="utf-8")
    monkeypatch.setattr(
        "hinoki.cli.doctor.build_app",
        lambda _target: (_ for _ in ()).throw(AssertionError("must not import")),
    )

    code = __main__.main(["doctor"])
    output = capsys.readouterr().out

    assert code == 1
    assert "project.manifest" in output
    assert "manifest validation failed" in output


def test_doctor_explicit_target_reports_load_error_without_exception_details(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "hinoki.cli.doctor.build_app",
        lambda _target: (_ for _ in ()).throw(RuntimeError("secret setting value")),
    )

    code = __main__.main(["doctor", "missing:app", "--format", "json"])
    output = capsys.readouterr().out
    result = json.loads(output)
    check = next(item for item in result["checks"] if item["id"] == "application.load")

    assert code == 2
    assert check["status"] == "failed"
    assert "secret setting value" not in output
    assert "inspect it with `hinoki routes TARGET`" in check["remediation"]


def test_doctor_load_error_shows_hinoki_declaration_message(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "hinoki.cli.doctor.build_app",
        lambda _target: (_ for _ in ()).throw(
            RegistrationError("admin: no secret\nset <PREFIX>_ADMIN__SECRET")
        ),
    )

    code = __main__.main(["doctor", "missing:app", "--format", "json"])
    output = capsys.readouterr().out
    result = json.loads(output)
    check = next(item for item in result["checks"] if item["id"] == "application.load")

    assert code == 2
    assert "RegistrationError: admin: no secret set <PREFIX>_ADMIN__SECRET" in output
    assert "message above gives the cause" in check["remediation"]
    assert "inspect it with" not in check["remediation"]


def test_doctor_hides_the_message_of_a_chained_declaration_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def build(_target: str) -> None:
        try:
            raise ValueError("secret setting value")
        except ValueError as cause:
            raise RegistrationError("bad declaration") from cause

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("hinoki.cli.doctor.build_app", build)

    code = __main__.main(["doctor", "missing:app", "--format", "json"])
    output = capsys.readouterr().out
    checks = json.loads(output)["checks"]
    check = next(item for item in checks if item["id"] == "application.load")

    assert code == 2
    assert "secret setting value" not in output
    assert "bad declaration" not in output
    assert "inspect it with `hinoki routes TARGET`" in check["remediation"]


def test_doctor_does_not_connect_or_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("doctor must not connect or write")

    monkeypatch.setattr("hinoki.db.Database.connect", forbidden)
    monkeypatch.setattr("pathlib.Path.write_text", forbidden)
    code = __main__.main(["doctor", "tests.projects.inherited:create_app"])

    assert code == 0
    assert "Database" in capsys.readouterr().out


def test_doctor_does_not_start_application_hooks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = 0

    def startup(_context: ModuleContext) -> None:
        nonlocal calls
        calls += 1

    def build(_target: str) -> Hinoki:
        return Hinoki(on_startup=[startup])

    monkeypatch.setattr("hinoki.cli.doctor.build_app", build)
    code = __main__.main(["doctor", "example:app"])

    assert code == 0
    assert calls == 0
    capsys.readouterr()


def test_doctor_reports_typed_settings_without_exposing_values(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def build(_target: str) -> Hinoki:
        return Hinoki(settings=AppSettings())

    monkeypatch.setattr("hinoki.cli.doctor.build_app", build)
    code = __main__.main(["doctor", "example:app", "--format", "json"])
    output = capsys.readouterr().out
    result = json.loads(output)
    settings = next(
        item for item in result["checks"] if item["id"] == "application.settings"
    )

    assert code == 0
    assert settings["status"] == "ok"
    assert "timezone" not in output


def test_doctor_warns_when_granian_is_not_installed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    def missing(_name: str) -> str:
        raise PackageNotFoundError

    monkeypatch.setattr("hinoki.cli.doctor.importlib.metadata.version", missing)
    code = __main__.main(
        ["doctor", "tests.projects.inherited:create_app", "--format", "json"]
    )
    result = json.loads(capsys.readouterr().out)
    check = next(
        item for item in result["checks"] if item["id"] == "environment.server"
    )

    assert code == 0
    assert check["status"] == "warning"
    assert "granian extra" in check["remediation"]


def test_doctor_reports_openapi_generation_failure_without_details(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    def broken(_self: Hinoki) -> dict[str, object]:
        raise RuntimeError("secret schema detail")

    monkeypatch.setattr(Hinoki, "openapi", broken)
    code = __main__.main(
        ["doctor", "tests.projects.inherited:create_app", "--format", "json"]
    )
    output = capsys.readouterr().out
    result = json.loads(output)
    check = next(
        item for item in result["checks"] if item["id"] == "application.openapi"
    )

    assert code == 1
    assert check["status"] == "failed"
    assert "secret schema detail" not in output


def test_doctor_warns_for_non_hinoki_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    app = SimpleNamespace(settings=object(), routes=[], openapi=lambda: {})
    monkeypatch.setattr("hinoki.cli.doctor.build_app", lambda _target: app)

    code = __main__.main(["doctor", "example:app", "--format", "json"])
    result = json.loads(capsys.readouterr().out)
    check = next(
        item for item in result["checks"] if item["id"] == "application.settings"
    )

    assert code == 0
    assert check["status"] == "warning"


def _action_test_app() -> Hinoki:
    class Account(Model, table="doctor_accounts"):
        id: int = pk()
        subject: str = field(unique=True)
        tenant_id: str

    class Note(Model, table="doctor_notes"):
        id: UUID = uuid_pk()
        title: str
        tenant_id: str

    class NoteOut(Schema):
        id: UUID
        title: str

    class NoteIn(Schema):
        title: str

    class AccountTokens(ClaimsJWTAuth):
        keys = (JWTKey("k1", "HS256", b"0123456789abcdef0123456789abcdef"),)

    member = Access(
        auth=AccountTokens(),
        permissions=["notes:read"],
        user=lookup_user(Account, "subject"),
    )
    Conflict = errors.define(
        "Conflict", code="note_conflict", status=409, message="conflict"
    )
    scope: RowScope[Note, Account] = RowScope.by(
        Note, "tenant_id", from_user("tenant_id")
    )

    @http.get("/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    @http.get(
        "/probe",
        check_host=False,
        security_headers=False,
        request_id=False,
        renderers=(JSONRenderer(), TextRenderer()),
    )
    def probe() -> str:
        return "ok"

    class Orders(
        API,
        path="/orders",
        access=member,
        atomic=True,
        tags=("Orders",),
        errors=(Conflict,),
    ):
        @http.post("")
        async def create_order(self) -> dict[str, bool]:
            return {"created": True}

    @crud(
        Note,
        path="/notes",
        read=NoteOut,
        create=NoteIn,
        access=member,
        scope=scope,
        errors=CrudErrors(duplicate=Conflict),
    )
    class Notes(API):
        pass

    return Hinoki(include=[ping, probe, Orders, Notes])


def test_doctor_action_inspects_native_python_inherited_and_crud_routes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = _action_test_app()
    monkeypatch.setattr("hinoki.cli.doctor.build_app", lambda _target: app)

    # Native lane route
    assert __main__.main(["doctor", "app:app", "--action", "GET:/ping"]) == 0
    out_ping = capsys.readouterr().out
    assert "Action GET /ping" in out_ping
    assert "native (Rust-driven async handler)" in out_ping

    # Python lane route with opt-outs and custom renderers
    assert (
        __main__.main(
            ["doctor", "app:app", "--action", "get:/probe", "--format", "json"]
        )
        == 0
    )
    probe = json.loads(capsys.readouterr().out)["action"]
    assert probe["lane"] == "python"
    assert "plain `def` handler" in probe["lane_summary"]
    assert probe["check_host"] is False
    assert probe["security_headers"] is False
    assert probe["request_id"] is False
    assert probe["renderer_names"] == ["JSONRenderer", "TextRenderer"]

    # Class defaults inherited
    assert (
        __main__.main(
            ["doctor", "app:app", "--action", "POST:/orders", "--format", "json"]
        )
        == 0
    )
    order = json.loads(capsys.readouterr().out)["action"]
    assert order["access_inherited"] is True
    assert order["atomic"] is True
    assert order["tags"] == ["Orders"]
    assert order["errors"] == ["Conflict"]
    assert order["user_resolver"] == "lookup_user(Account, 'subject')"

    # @crud route with RowScope and CrudErrors
    assert __main__.main(["doctor", "app:app", "--action", "GET:/notes"]) == 0
    out_notes = capsys.readouterr().out
    assert "crud:             Note.list" in out_notes
    assert (
        "row_scope:        Note.tenant_id (source=user, key=from_user('tenant_id'))"
        in out_notes
    )
    assert "crud_errors:      duplicate=Conflict" in out_notes


def test_doctor_action_handles_bad_selector_and_missing_route(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = _action_test_app()
    monkeypatch.setattr("hinoki.cli.doctor.build_app", lambda _target: app)

    assert __main__.main(["doctor", "app:app", "--action", "badselector"]) == 2
    assert "expected METHOD:/path" in capsys.readouterr().err

    assert __main__.main(["doctor", "app:app", "--action", "GET:/missing"]) == 1
    assert "no action matching" in capsys.readouterr().err


def test_doctor_action_reports_extended_policy_fields_and_mcp_picks_them_up(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Account(Model, table="doctor_policy_accounts"):
        id: int = pk()
        subject: str = field(unique=True)

    class Tokens(ClaimsJWTAuth):
        keys = (JWTKey("k1", "HS256", b"0123456789abcdef0123456789abcdef"),)

    access = Access(
        auth=Tokens(),
        user=lookup_user(Account, "subject"),
        user_timing="after_binding",
    )

    @http.post(
        "/payments",
        access=access,
        atomic=db.NoTransaction("waits for remote payment provider"),
        cors=Cors(origins=("https://app.example.com",), credentials=True),
        idempotent=Idempotency(required=True, ttl=3600),
        rate_limit=RateLimit(5, 60, key="caller", storage=MemoryLimits()),
        middleware=(Middleware(), Middleware()),
    )
    async def pay() -> dict[str, bool]:
        return {"paid": True}

    @http.get("/report", head=False)
    async def report() -> dict[str, bool]:
        return {"ok": True}

    app = Hinoki(include=[pay, report])
    monkeypatch.setattr("hinoki.cli.doctor.build_app", lambda _target: app)

    assert (
        __main__.main(
            ["doctor", "app:app", "--action", "POST:/payments", "--format", "json"]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 1
    action = payload["action"]
    assert action["user_timing"] == "after_binding"
    assert action["no_transaction_reason"] == "waits for remote payment provider"
    assert action["cors"] == {
        "origins": ["https://app.example.com"],
        "credentials": True,
        "methods": ["GET", "POST", "PUT", "PATCH", "DELETE", "QUERY"],
    }
    assert action["idempotent"] == {
        "header": "Idempotency-Key",
        "required": True,
        "scope": "caller",
        "ttl": 3600,
    }
    assert action["rate_limit"] == {
        "limit": 5,
        "window": 60.0,
        "key": "caller",
        "scope": None,
        "on_error": "closed",
    }
    assert action["middleware_count"] == 2
    assert action["head"] is None

    assert __main__.main(["doctor", "app:app", "--action", "POST:/payments"]) == 0
    text = capsys.readouterr().out
    assert "user_timing:      after_binding" in text
    assert "no_transaction:   waits for remote payment provider" in text
    assert "cors:             https://app.example.com (credentials)" in text
    assert (
        "idempotent:       Idempotency-Key (scope=caller, ttl=3600s, required)" in text
    )
    assert "rate_limit:       5/60s (key=caller, on_error=closed)" in text
    assert "middleware:       2" in text

    assert (
        __main__.main(
            ["doctor", "app:app", "--action", "GET:/report", "--format", "json"]
        )
        == 0
    )
    report_action = json.loads(capsys.readouterr().out)["action"]
    assert report_action["head"] is False

    assert __main__.main(["doctor", "app:app", "--action", "GET:/report"]) == 0
    assert "head:             False" in capsys.readouterr().out

    # MCP explain_action picks up the new policy keys automatically.
    project = DevProject(app=app, rules=RuleSet())
    explained = tool_explain_action(project, {"action": "POST:/payments"})
    assert explained["user_timing"] == "after_binding"
    assert explained["no_transaction_reason"] == "waits for remote payment provider"
    assert explained["middleware_count"] == 2
    assert explained["cors"]["origins"] == ["https://app.example.com"]
    assert explained["idempotent"]["required"] is True
    assert explained["rate_limit"]["limit"] == 5


def test_doctor_warns_when_crud_row_scope_model_is_unscoped_in_admin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class ScopedDoc(Model, table="doc_scoped_items"):
        id: int = field(primary_key=True)
        owner_id: str
        title: str

    class DocOut(Schema):
        id: int
        title: str

    class DocAuth(ClaimsJWTAuth):
        keys = (JWTKey("k1", "HS256", b"0123456789abcdef0123456789abcdef"),)

    api_resource = crud(
        ScopedDoc,
        path="/scoped-docs",
        read=DocOut,
        access=Access(auth=DocAuth()),
        scope=RowScope.by_caller(ScopedDoc, "owner_id"),
    )
    site = admin.Admin(secret="s" * 32)
    site.register(ScopedDoc)
    app = Hinoki(include=[api_resource, Mount("/admin", site)])
    monkeypatch.setattr("hinoki.cli.doctor.build_app", lambda _target: app)

    assert __main__.main(["doctor", "app:app", "--format", "json"]) == 0
    checks = {
        item["id"]: item for item in json.loads(capsys.readouterr().out)["checks"]
    }
    assert checks["application.admin_scope"]["status"] == "warning"
    assert "ScopedDoc" in checks["application.admin_scope"]["message"]
