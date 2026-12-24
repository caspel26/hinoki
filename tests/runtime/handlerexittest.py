"""A handler that ends with ``SystemExit``, a ``CancelledError`` of its own or
another ``BaseException`` is a 500 on every path that runs handlers, and the
worker goes on serving. Real server processes: before this was so, the first
such request ended the event loop, which would take the test run with it."""

import contextlib
import http.client
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from hinoki.runtime.nativelane import lane_refusal
from tests.runtime.handlerexitapp import app
from tests.runtime.harness import free_port, wait_ready

ROOT = Path(__file__).resolve().parents[2]
TARGET = "tests.runtime.handlerexitapp"
KISO = [sys.executable, "-m", "hinoki.runtime.kiso", f"{TARGET}:app"]
WSGI = [sys.executable, "-m", "hinoki", "serve", "--interface", "wsgi"]
GRANIAN = [sys.executable, "-m", "granian", "--workers", "1"]
COMMANDS = {
    "kiso": KISO,
    "kiso-inline": [*KISO, "--inline-dispatch"],
    "kiso-asyncio": KISO,
    "granian": [*GRANIAN, "--interface", "asgi", f"{TARGET}:app"],
    "wsgi-adapter": [*WSGI, f"{TARGET}:wrapped"],
    "wsgi-adapter-granian": [*GRANIAN, "--interface", "wsgi", f"{TARGET}:wrapped"],
}
CLOSE_1011 = b"\x88\x10\x03\xf3internal error"
ENDINGS = ("exit", "cancel", "custom")
LANE = {
    "/direct-exit",
    "/direct-custom",
    "/direct/{kind}",
    "/shown-exit",
    "/shown/{kind}",
    "/shown-list/{kind}",
    "/shown-guarded/{kind}",
    "/waited/{kind}",
    "/guarded/{kind}",
    "/guard",
    "/slow-guard",
    "/body",
    "/atomic",
    "/callback",
    "/ran",
}
pytestmark = pytest.mark.runtime


@dataclass
class Served:
    process: subprocess.Popen[bytes]
    port: int
    database: Path
    mark: Path
    output: Path
    headers: dict[str, str] = field(default_factory=dict)

    def ask(
        self, method: str, path: str, body: str = "", **headers: str
    ) -> tuple[int, dict[str, str], bytes]:
        link = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        sent = {"content-type": "application/json"} if body else {}
        sent |= {name.replace("_", "-"): value for name, value in headers.items()}
        try:
            link.request(method, path, body or None, sent)
            reply = link.getresponse()
            found = {name.lower(): value for name, value in reply.getheaders()}
            return reply.status, found, reply.read()
        finally:
            link.close()

    def stop(self) -> int:
        self.process.send_signal(signal.SIGTERM)
        return self.process.wait(timeout=15)

    def log(self) -> str:
        return self.output.read_text()


@contextlib.contextmanager
def serving(command: list[str], folder: Path, ready: str = "/ok") -> Iterator[Served]:
    port = free_port()
    database = folder / "exits.sqlite3"
    mark, output = folder / "mark", folder / "output"
    environment = {
        **os.environ,
        "EXP_DATABASE": f"sqlite://{database}",
        "EXP_LOG": str(mark),
        "PYTHONUNBUFFERED": "1",
    }
    with output.open("wb") as stream:
        process = subprocess.Popen(
            [*command, "--port", str(port)],
            cwd=ROOT,
            env=environment,
            stdout=stream,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        wait_ready(port, ready)
        yield Served(process, port, database, mark, output)
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


@pytest.fixture(scope="module", params=list(COMMANDS))
def served(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Served]:
    folder = tmp_path_factory.mktemp("exits")
    with pytest.MonkeyPatch.context() as patch:
        if request.param == "kiso-asyncio":
            patch.setenv("SERVER__NATIVE_DISPATCH", "false")
        with serving(COMMANDS[request.param], folder) as running:
            yield running


def check_500(served: Served, found: tuple[int, dict[str, str], bytes]) -> None:
    status, headers, body = found
    assert status == 500, body
    assert b'"internal_error"' in body and headers["x-request-id"].encode() in body
    assert served.ask("GET", "/ok")[0] == 200


def test_the_routes_cover_the_native_lane() -> None:
    driven = {b.route.path for b in app.bindings if lane_refusal(b) is None}
    assert driven - {"/ok", "/rows"} == LANE


@pytest.mark.parametrize("kind", ENDINGS)
@pytest.mark.parametrize("place", ["sync", "direct", "waited", "foreign", "request"])
def test_a_handler_that_ends_abnormally_is_a_500(
    served: Served, place: str, kind: str
) -> None:
    found = served.ask("GET", f"/{place}/{kind}")
    check_500(served, found)
    if place == "request":
        assert found[1]["x-passed"] == "500"  # the middleware got an answer


@pytest.mark.parametrize(
    "path", ["/direct-exit", "/direct-cancel", "/direct-custom", "/foreign/child"]
)
def test_a_handler_without_arguments_or_with_a_cancelled_child_is_a_500(
    served: Served, path: str
) -> None:
    check_500(served, served.ask("GET", path))


@pytest.mark.parametrize("kind", ENDINGS)
def test_guards_and_guarded_handlers_are_a_500(served: Served, kind: str) -> None:
    sent = f'{{"kind":"{kind}"}}'
    check_500(served, served.ask("GET", f"/guarded/{kind}", authorization="Bearer t"))
    check_500(served, served.ask("POST", "/body", sent, authorization="Bearer t"))
    for guard in ("/guard", "/slow-guard"):
        check_500(served, served.ask("GET", guard, authorization=f"Bearer {kind}"))


@pytest.mark.parametrize("kind", ENDINGS)
def test_a_computed_field_that_ends_abnormally_is_a_500(
    served: Served, kind: str
) -> None:
    for place in ("shown", "shown-list", "shown-guarded", "shown-request"):
        found = served.ask("GET", f"/{place}/{kind}", authorization="Bearer t")
        check_500(served, found)
    check_500(served, served.ask("GET", "/shown-exit"))


@pytest.mark.parametrize("kind", ENDINGS)
@pytest.mark.parametrize("place", ["atomic", "atomic-sync"])
def test_an_atomic_action_is_rolled_back(served: Served, place: str, kind: str) -> None:
    check_500(served, served.ask("POST", f"/{place}", f'{{"kind":"{kind}"}}'))
    with contextlib.closing(sqlite3.connect(served.database)) as link:
        assert link.execute("select count(*) from exits").fetchone() == (0,)


@pytest.mark.parametrize("kind", ENDINGS)
@pytest.mark.parametrize("place", ["hooked", "hooked-atomic", "emitted-inside"])
def test_what_a_sync_handler_calls_is_a_500_and_rolled_back(
    served: Served, place: str, kind: str
) -> None:
    """The hook or the handler runs in a task ``run_sync`` gave to the loop."""
    check_500(served, served.ask("POST", f"/{place}/{kind}"))
    with contextlib.closing(sqlite3.connect(served.database)) as link:
        assert link.execute("select count(*) from exits").fetchone() == (0,)
        assert link.execute("select count(*) from hooked_exits").fetchone() == (0,)


@pytest.mark.parametrize("kind", ENDINGS)
def test_what_fails_after_the_commit_does_not_change_the_answer(
    served: Served, kind: str
) -> None:
    """The later callback and the later handler still run."""
    assert served.ask("POST", "/callback", f'{{"kind":"{kind}"}}')[0] == 200
    assert served.ask("POST", f"/callback-task/{kind}")[0] == 200
    assert served.ask("POST", f"/emitted-after/{kind}")[0] == 200
    ran = served.ask("GET", "/ran")[2].decode()
    for place in ("callback", "task", "event"):
        assert f'"{place}-{kind}"' in ran


def test_a_crud_error_function_that_exits_leaves_the_default_answer(
    served: Served,
) -> None:
    assert served.ask("POST", "/named", '{"id":1,"name":"a"}')[0] == 201
    status, _, body = served.ask("POST", "/named", '{"id":2,"name":"a"}')
    assert (status, b'"unique_conflict"' in body) == (409, True)
    assert "the duplicate mapping raised SystemExit" in served.log()
    assert served.ask("GET", "/ok")[0] == 200


@pytest.mark.parametrize("kind", ENDINGS)
def test_an_idempotency_key_is_free_again(served: Served, kind: str) -> None:
    for _ in range(2):  # a claim left in flight would answer 409
        found = served.ask("POST", f"/idempotent/{kind}", idempotency_key=kind)
        check_500(served, found)


@pytest.fixture(scope="module", params=["kiso", "granian"])
def streaming(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Served]:
    with serving(COMMANDS[request.param], tmp_path_factory.mktemp("streams")) as found:
        yield found


@pytest.mark.parametrize("kind", ENDINGS)
@pytest.mark.parametrize("place", ["stream", "stream-sync", "events"])
def test_a_stream_that_ends_abnormally_is_cut(
    streaming: Served, place: str, kind: str
) -> None:
    with pytest.raises((http.client.IncompleteRead, ConnectionError)):
        streaming.ask("GET", f"/{place}/{kind}")
    assert streaming.ask("GET", "/ok")[0] == 200
    assert "a streamed body failed" in streaming.log()


def answered(received: bytes) -> bool:
    """Whether the close frame arrived, or a whole head that is no upgrade."""
    refused = not received.startswith(b"HTTP/1.1 101")
    return CLOSE_1011 in received or (refused and b"\r\n\r\n" in received)


def handshake(port: int, path: str, *headers: str) -> bytes:
    """What the server sends for a WebSocket handshake until it closes."""
    lines = [
        f"GET {path} HTTP/1.1",
        f"host: 127.0.0.1:{port}",
        "connection: upgrade",
        "upgrade: websocket",
        "sec-websocket-version: 13",
        "sec-websocket-key: dGhlIHNhbXBsZSBub25jZQ==",
        *headers,
    ]
    received = b""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as link:
        link.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        while not answered(received) and (piece := link.recv(4096)):
            received += piece
    return received


@pytest.mark.parametrize("kind", ENDINGS)
def test_a_websocket_handler_that_ends_abnormally_closes_with_1011(
    streaming: Served, kind: str
) -> None:
    received = handshake(streaming.port, f"/socket/{kind}")
    assert received.startswith(b"HTTP/1.1 101")
    assert CLOSE_1011 in received
    assert streaming.ask("GET", "/ok")[0] == 200


@pytest.mark.parametrize("kind", ENDINGS)
def test_a_websocket_guard_that_ends_abnormally_refuses(
    streaming: Served, kind: str
) -> None:
    received = handshake(
        streaming.port, "/socket-guard", f"authorization: Bearer {kind}"
    )
    # An ASGI server answers a refused handshake with its own 403.
    assert received.split()[1] in {b"500", b"403"}
    assert streaming.ask("GET", "/ok")[0] == 200


@pytest.mark.parametrize("kind", ENDINGS)
def test_a_plain_wsgi_callable_that_ends_abnormally_keeps_its_worker(
    tmp_path: Path, kind: str
) -> None:
    with serving([*WSGI, f"{TARGET}:plain_wsgi"], tmp_path) as running:
        assert running.ask("GET", f"/call/{kind}")[0] == 500
        with pytest.raises((http.client.IncompleteRead, ConnectionError)):
            running.ask("GET", f"/body/{kind}")
        assert running.ask("GET", "/ok")[2] == b"first"
        assert running.process.poll() is None
        assert running.stop() == 0


@pytest.mark.parametrize("name", ["kiso", "wsgi-adapter"])
def test_a_worker_still_stops_cleanly_afterwards(tmp_path: Path, name: str) -> None:
    with serving(COMMANDS[name], tmp_path) as running:
        assert running.ask("GET", "/sync/exit")[0] == 500
        assert "SystemExit: 3" in running.log()  # the cause is in the log
        assert running.stop() == 0
        assert running.mark.read_text() == "closed\n"


@pytest.mark.parametrize("name", ["kiso", "granian"])
def test_a_formatter_that_exits_leaves_the_default_answer(
    tmp_path: Path, name: str
) -> None:
    command = [part.replace(":app", ":formatted") for part in COMMANDS[name]]
    with serving(command, tmp_path) as running:
        for path in ("/sync/exit", "/direct/exit", "/missing"):
            status, _, body = running.ask("GET", path)
            assert (status, b'"error"' in body) == (
                404 if "miss" in path else 500,
                True,
            )
        assert running.ask("GET", "/ok")[0] == 200


@pytest.mark.parametrize("path", ["/sync/interrupt", "/direct/interrupt"])
def test_a_keyboard_interrupt_still_ends_the_worker(
    tmp_path: Path, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIFECYCLE__SHUTDOWN_TIMEOUT", "1")
    with serving(KISO, tmp_path) as running:
        with contextlib.suppress(OSError, http.client.HTTPException):
            running.ask("GET", path)
        assert running.process.wait(timeout=15) != 0
        assert running.mark.read_text() == "closed\n"


def test_an_exit_in_a_task_of_the_application_ends_the_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """asyncio raises it out of the loop: the worker ends instead of hanging."""
    monkeypatch.setenv("LIFECYCLE__SHUTDOWN_TIMEOUT", "1")
    with serving(KISO, tmp_path) as running:
        with contextlib.suppress(OSError, http.client.HTTPException):
            running.ask("GET", "/task-exit")
        assert running.process.wait(timeout=15) == 3
        assert running.mark.read_text() == "closed\n"


def test_an_exit_in_a_task_does_not_end_the_wsgi_loop(tmp_path: Path) -> None:
    with serving(COMMANDS["wsgi-adapter"], tmp_path) as running:
        assert running.ask("GET", "/task-exit")[2] == b'"True"'
        assert running.ask("GET", "/ok")[0] == 200
        assert running.stop() == 0


def test_a_shutdown_still_drops_a_cancelled_request(tmp_path: Path) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LIFECYCLE__SHUTDOWN_TIMEOUT", "0.5")
        with serving(KISO, tmp_path) as running:
            link = http.client.HTTPConnection("127.0.0.1", running.port, timeout=10)
            link.request("GET", "/hang")
            time.sleep(0.3)
            running.process.send_signal(signal.SIGTERM)
            with pytest.raises((ConnectionError, http.client.HTTPException)):
                link.getresponse()
            link.close()
            assert running.process.wait(timeout=15) == 0
            assert "HandlerAborted" not in running.log()


@pytest.mark.parametrize("path", ["/callback", "/callback-task/slow"])
def test_a_shutdown_during_an_after_commit_callback_drops_the_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setenv("LIFECYCLE__SHUTDOWN_TIMEOUT", "0.5")
    with serving(KISO, tmp_path) as running:
        link = http.client.HTTPConnection("127.0.0.1", running.port, timeout=10)
        sent = {"content-type": "application/json"}
        link.request("POST", path, '{"kind":"slow"}', sent)
        time.sleep(0.3)
        running.process.send_signal(signal.SIGTERM)
        with pytest.raises((ConnectionError, http.client.HTTPException)):
            link.getresponse()
        link.close()
        assert running.process.wait(timeout=15) == 0
        assert "HandlerAborted" not in running.log()
        with contextlib.closing(sqlite3.connect(running.database)) as rows:
            assert rows.execute("select count(*) from ran_exits").fetchone() == (0,)


def test_a_deadline_is_still_a_504(tmp_path: Path) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("EXECUTION__REQUEST_TIMEOUT", "0.3")
        with serving(KISO, tmp_path) as running:
            assert running.ask("GET", "/hang")[0] == 504


@pytest.mark.parametrize("path", ["/callback", "/callback-task/slow"])
def test_a_deadline_during_an_after_commit_callback_is_still_a_504(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setenv("EXECUTION__REQUEST_TIMEOUT", "0.3")
    with serving(KISO, tmp_path) as running:
        assert running.ask("POST", path, '{"kind":"slow"}')[0] == 504
        with contextlib.closing(sqlite3.connect(running.database)) as link:
            assert link.execute("select count(*) from ran_exits").fetchone() == (0,)
