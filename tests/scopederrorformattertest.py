"""Scoped error_formatter behaviour across Kiso, ASGI, WSGI and lane planning."""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path
from typing import Any

import pytest

from hinoki import Hinoki, Schema, crud, errors, http
from hinoki.__main__ import main as cli_main
from hinoki.db import DatabaseModule
from hinoki.errors import ErrorEvent, formatter_statuses
from hinoki.http import Response
from hinoki.orm import Model, field, pk
from hinoki.profiles import Profile
from hinoki.runtime.crudplan import select_crud_plan
from hinoki.runtime.kiso import KisoWorker
from hinoki.runtime.pipeline import Pipeline
from hinoki.runtime.servercore import build_server_core, static_blockers
from hinoki.settings import AppSettings, CookieFormat, ResponseSettings
from hinoki.testing import ASGIClient
from hinoki.wsgi import WSGIAdapter
from tests.kisoservertest import fetch


class ScopedWidget(Model):
    id: int = pk()
    name: str = field(max_length=50)

    class Meta:
        ordering = ("id",)


class WidgetIn(Schema):
    id: int
    name: str


class WidgetOut(Schema):
    id: int
    name: str


def _format_405(event: ErrorEvent) -> Response | None:
    payload = {
        "scoped": True,
        "status": event.status,
        "method": event.method,
        "path": event.path,
    }
    return Response(
        event.status,
        json.dumps(payload),
        headers=event.headers,
        content_type="application/json",
    )


def _make_app(
    formatter: Any = None, *, response: ResponseSettings | None = None
) -> Hinoki:
    settings = AppSettings(response=response) if response is not None else None
    app = Hinoki(settings=settings, error_formatter=formatter)

    @http.get("/ping")
    async def ping() -> dict[str, str]:
        return {"ok": "yes"}

    app.include(ping)
    return app


def _make_routes_app(tmp_path: Path, formatter: Any) -> Hinoki:
    static_dir = tmp_path / "static"
    static_dir.mkdir(exist_ok=True)
    (static_dir / "app.txt").write_text("hello", encoding="utf-8")

    app = Hinoki(
        modules=(DatabaseModule(f"sqlite:///{tmp_path / 'scoped.db'}"),),
        error_formatter=formatter,
    )
    app.include(
        crud(
            ScopedWidget,
            path="/widgets",
            read=WidgetOut,
            create=WidgetIn,
            public_writes=True,
        ),
        http.Static("/static", static_dir),
    )
    return app


@asynccontextmanager
async def _kiso(app: Hinoki) -> AsyncIterator[int]:
    worker = KisoWorker(app, host="127.0.0.1", port=0)
    port = await worker.start()
    try:
        yield port
    finally:
        await worker.stop()


def _wsgi_call(
    adapter: WSGIAdapter, method: str, path: str
) -> tuple[int, dict[str, str], bytes]:
    seen: list[tuple[str, list[tuple[str, str]]]] = []
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "wsgi.input": io.BytesIO(b""),
    }
    body = b"".join(adapter(environ, lambda s, h: seen.append((s, h))))
    status_line, headers = seen[-1]
    return int(status_line.split(" ", 1)[0]), {k.lower(): v for k, v in headers}, body


def test_scoped_validates_formatter_and_statuses() -> None:
    async def bad_async(_event: ErrorEvent) -> Response | None:
        return None

    with pytest.raises(TypeError):
        errors.scoped(None, (405,))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        errors.scoped(bad_async, (405,))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        errors.scoped(_format_405, "405")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="not be empty"):
        errors.scoped(_format_405, ())
    with pytest.raises(ValueError, match="100 to 599"):
        errors.scoped(_format_405, (True,))
    with pytest.raises(ValueError, match="100 to 599"):
        errors.scoped(_format_405, (99,))
    with pytest.raises(ValueError, match="100 to 599"):
        errors.scoped(_format_405, (600,))

    scoped = errors.scoped(_format_405, (HTTPStatus.METHOD_NOT_ALLOWED,))
    assert formatter_statuses(scoped) == frozenset({405})
    nested = errors.scoped(errors.scoped(_format_405, (404, 405)), (405,))
    assert formatter_statuses(nested) == frozenset({405})
    assert formatter_statuses(None) == frozenset()
    assert formatter_statuses(_format_405) is None


def test_scoped_usable_with_set_formatter_and_profile() -> None:
    scoped = errors.scoped(_format_405, (405,))
    app = Hinoki()
    app.errors.set_formatter(scoped)
    assert formatter_statuses(app.errors.formatter) == frozenset({405})

    profile = Profile(name="custom", error_formatter=scoped)
    app2 = Hinoki(profile=profile)
    assert formatter_statuses(app2.errors.formatter) == frozenset({405})


def test_wrapped_formatter_keeps_scope() -> None:
    scoped = errors.scoped(_format_405, (405,))
    app = _make_app(
        scoped,
        response=ResponseSettings(
            json_separators="spaced",
            cookie_format=CookieFormat.DJANGO,
        ),
    )
    assert formatter_statuses(app.errors.formatter) == frozenset({405})


def test_routes_json_shows_crud_and_static_without_error_formatter_blocker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = _make_routes_app(tmp_path, errors.scoped(_format_405, (405,)))
    monkeypatch.setattr(
        "tests.scopederrorformattertest._routes_app", app, raising=False
    )
    assert (
        cli_main(
            [
                "routes",
                "tests.scopederrorformattertest:_routes_app",
                "--format",
                "json",
            ]
        )
        == 0
    )
    rows = json.loads(capsys.readouterr().out)
    crud_rows = [row for row in rows if row["path"].startswith("/widgets")]
    static_rows = [row for row in rows if row["path"].startswith("/static")]
    assert crud_rows
    assert static_rows
    for row in [*crud_rows, *static_rows]:
        blocker_codes = [b["code"] for b in row.get("lane_blockers", ())]
        assert "error_formatter" not in blocker_codes
    assert any(r["lane"] == "native" and r["lane_mode"] == "crud" for r in crud_rows)
    assert all(
        r["lane"] == "native" and r["lane_mode"] == "static" for r in static_rows
    )


def test_scoped_404_still_blocks_crud_and_static(tmp_path: Path) -> None:
    app = _make_routes_app(tmp_path, errors.scoped(_format_405, (404,)))
    pipeline = Pipeline(app)
    build_server_core(pipeline)
    assert any(reason == "error_formatter" for reason in pipeline.crud_plan_reasons)
    static_binding = next(
        b for b in pipeline.bindings if b.route.path.startswith("/static")
    )
    assert ("error_formatter", "") in static_blockers(static_binding, pipeline)


def test_scoped_415_keeps_crud_off_native_lane_with_error_formatter(
    tmp_path: Path,
) -> None:
    app = _make_routes_app(tmp_path, errors.scoped(_format_405, {415}))
    pipeline = Pipeline(app)
    crud_bindings = [
        b for b in pipeline.bindings if b.route.path.startswith("/widgets")
    ]
    assert crud_bindings
    for binding in crud_bindings:
        selection, reason = select_crud_plan(binding, pipeline)
        assert selection is None
        assert reason == "error_formatter"
    static_binding = next(
        b for b in pipeline.bindings if b.route.path.startswith("/static")
    )
    assert ("error_formatter", "") not in static_blockers(static_binding, pipeline)


def test_server_core_answers_unmatched_404_natively_and_queues_405() -> None:
    app = _make_app(errors.scoped(_format_405, (405,)))
    pipeline = Pipeline(app)
    sc = build_server_core(pipeline)
    sc.set_ready(True)

    decision_404 = sc.submit("GET", "/missing", b"", [])
    assert decision_404.early is not None
    assert decision_404.early[0] == 404

    decision_405 = sc.submit("POST", "/ping", b"", [])
    assert decision_405.early is None


def test_startup_probe_respects_formatter_scope() -> None:
    app_404 = Hinoki(
        startup_url="/ready",
        error_formatter=errors.scoped(_format_405, (404,)),
    )
    sc_404 = build_server_core(Pipeline(app_404))
    sc_404.set_ready(True)
    probe_404 = sc_404.submit("POST", "/ready", b"", [])
    assert probe_404.early is not None
    assert probe_404.early[0] == 405

    app_405 = Hinoki(
        startup_url="/ready",
        error_formatter=errors.scoped(_format_405, (405,)),
    )
    sc_405 = build_server_core(Pipeline(app_405))
    sc_405.set_ready(True)
    assert sc_405.submit("POST", "/ready", b"", []).early is None


@pytest.mark.asyncio
async def test_scoped_formatter_parity_across_kiso_asgi_and_wsgi() -> None:
    calls: list[int] = []

    def tracking_formatter(event: ErrorEvent) -> Response | None:
        calls.append(event.status)
        return _format_405(event)

    app = _make_app(errors.scoped(tracking_formatter, (405,)))

    async with ASGIClient(app) as client:
        r404 = await client.get("/missing")
        assert r404.status == 404
        assert r404.body["error"] == "not_found"
        assert calls == []

        r405 = await client.post("/ping")
        assert r405.status == 405
        assert r405.body["scoped"] is True
        assert calls == [405]

    calls.clear()
    adapter = WSGIAdapter(app)
    try:
        st404, _h404, b404 = _wsgi_call(adapter, "GET", "/missing")
        assert st404 == 404
        assert json.loads(b404)["error"] == "not_found"
        assert calls == []

        st405, _h405, b405 = _wsgi_call(adapter, "POST", "/ping")
        assert st405 == 405
        assert json.loads(b405)["scoped"] is True
        assert calls == [405]
    finally:
        adapter.close()

    async with _kiso(app) as port:
        calls.clear()
        k404 = await fetch(port, "GET", "/missing")
        assert k404.status == 404
        assert json.loads(k404.body)["error"] == "not_found"
        assert calls == []

        k405 = await fetch(port, "POST", "/ping")
        assert k405.status == 405
        assert json.loads(k405.body)["scoped"] is True
        assert calls == [405]
