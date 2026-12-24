"""``app.blocking()`` and the services a command, hook or shell cell sees."""

from __future__ import annotations

import ast
import asyncio
import os
import signal
import subprocess
import sys
import textwrap
import threading
from argparse import Namespace
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from hinoki import Hinoki, context, db
from hinoki.cache import CacheModule, DatabaseCache, current_cache, migrations_path
from hinoki.cli.shellrun import ShellRuntime
from hinoki.db import Database, DatabaseModule
from hinoki.errors import ShutdownError, StartupError
from hinoki.management import Command, CommandContext
from hinoki.modules import Module, ModuleContext
from hinoki.orm import Model, current_database, field
from hinoki.runtime.management import run_command
from hinoki.testing import ASGIClient

ROOT = Path(__file__).resolve().parents[1]


class ScriptNote(Model, table="script_note"):
    id: int = field(primary_key=True)
    title: str


async def prepare(url: str) -> None:
    database = await Database.connect(url)
    try:
        await database.aexecute(
            "CREATE TABLE script_note (id INTEGER PRIMARY KEY, title TEXT NOT NULL)"
        )
        migration = (migrations_path() / "0001-initial.sql").read_text()
        sql = "\n".join(x for x in migration.splitlines() if not x.startswith("--"))
        for statement in sql.split(";"):
            if statement.strip():
                await database.aexecute(statement)
    finally:
        database.close()


@pytest.fixture
def url(tmp_path: Path) -> str:
    url = f"sqlite:///{tmp_path / 'script.db'}"
    asyncio.run(prepare(url))
    return url


@db.atomic
def create_then_fail() -> None:
    ScriptNote.create(id=3, title="rolled back")
    raise LookupError


def application(url: str, *extra: Module) -> Hinoki:
    return Hinoki(modules=[DatabaseModule(url), CacheModule(DatabaseCache()), *extra])


def test_a_script_uses_models_transactions_and_the_cache(url: str) -> None:
    app = application(url)
    with app.blocking():
        ScriptNote.create(id=1, title="first")
        with db.atomic():
            ScriptNote.create(id=2, title="second")
        with pytest.raises(LookupError):
            create_then_fail()
        current_cache().set_bytes("seen", b"1", ttl=60)
        assert current_cache().get_bytes("seen") == b"1"
        assert [note.id for note in ScriptNote.all().order_by("id").list()] == [1, 2]
    assert context.event_loop.get() is None
    with pytest.raises(RuntimeError, match="no database is active"):
        current_database()


def test_a_blocking_call_after_the_session_is_refused(url: str) -> None:
    with application(url).blocking():
        pass
    with pytest.raises(RuntimeError, match=r"app\.blocking\(\)"):
        ScriptNote.get(id=1)


def test_a_nested_session_is_refused(url: str) -> None:
    app = application(url)
    with (
        app.blocking(),
        pytest.raises(RuntimeError, match="already has a Hinoki sync context"),
        app.blocking(),
    ):
        pass


async def test_a_session_on_a_running_loop_is_refused() -> None:
    with (
        pytest.raises(RuntimeError, match="on a running event loop"),
        Hinoki().blocking(),
    ):
        pass


class Broken(Module):
    name = "broken"

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        raise OSError("unreachable")
        yield


class BrokenClose(Module):
    name = "broken-close"

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        yield
        raise OSError("not closed")


def loop_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if "blocking-session" in t.name]


def test_a_startup_failure_leaves_no_thread() -> None:
    with pytest.raises(StartupError), Hinoki(modules=[Broken()]).blocking():
        pass
    assert loop_threads() == []
    assert context.event_loop.get() is None


def test_a_shutdown_failure_is_raised() -> None:
    with pytest.raises(ShutdownError), Hinoki(modules=[BrokenClose()]).blocking():
        pass
    assert loop_threads() == []


def test_the_body_error_wins_over_a_shutdown_error() -> None:
    with (
        pytest.raises(LookupError) as raised,
        Hinoki(modules=[BrokenClose()]).blocking(),
    ):
        raise LookupError("body")
    assert "shutdown finished with errors" in "".join(raised.value.__notes__)
    assert loop_threads() == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_an_interrupt_cancels_the_call_and_closes() -> None:
    script = textwrap.dedent(
        """
        import asyncio
        from hinoki import Hinoki
        from hinoki.blocking import run_sync

        async def stuck():
            print("waiting", flush=True)
            try:
                await asyncio.sleep(30)
            finally:
                print("cancelled", flush=True)

        try:
            with Hinoki().blocking():
                run_sync(stuck())
        except KeyboardInterrupt:
            print("interrupted", flush=True)
        """
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    try:
        assert process.stdout.readline() == "waiting\n"
        process.send_signal(signal.SIGINT)
        output, _ = process.communicate(timeout=20)
    finally:
        process.kill()
    assert output.split() == ["cancelled", "interrupted"]
    assert process.returncode == 0


class UseServices(Command):
    name = "use-services"
    requires = (DatabaseModule, CacheModule)

    def handle(self, context: CommandContext, _args: Namespace) -> None:
        ScriptNote.create(id=9, title="from a command")
        current_cache().set_bytes("command", b"1", ttl=60)
        assert current_cache().get_bytes("command") == b"1"


async def test_a_command_uses_models_and_the_cache(url: str) -> None:
    command = UseServices()
    app = Hinoki(
        modules=[DatabaseModule(url), CacheModule(DatabaseCache())],
        commands=[command],
    )
    assert await run_command(app, command, Namespace()) == 0


async def test_a_sync_startup_hook_uses_the_cache(url: str) -> None:
    seen: list[bytes | None] = []

    def warm(_ctx: ModuleContext) -> None:
        current_cache().set_bytes("warm", b"1", ttl=60)
        seen.append(current_cache().get_bytes("warm"))

    app = Hinoki(
        modules=[DatabaseModule(url), CacheModule(DatabaseCache())], on_startup=[warm]
    )
    async with ASGIClient(app):
        pass
    assert seen == [b"1"]


def test_a_shell_cell_finds_the_database_and_cache(url: str) -> None:
    runtime = ShellRuntime(application(url))
    namespace: dict[str, object] = {"current_cache": current_cache}
    runtime.start(namespace)
    try:
        cell = "await current_cache().aset_bytes('shell', b'1', ttl=60)"
        flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
        runtime.run_cell(compile(cell, "<cell>", "exec", flags=flags))
    finally:
        runtime.close()


class Leaving(Model, table="script_note"):
    """Its hook ends as its title says."""

    id: int = field(primary_key=True)
    title: str

    def before_save(self) -> None:
        if self.title == "exit":
            sys.exit(3)


@db.atomic
def create_then_leave() -> None:
    ScriptNote.create(id=1, title="rolled back")
    Leaving.create(id=2, title="exit")


def test_an_exit_in_a_hook_reaches_the_script(url: str) -> None:
    """As from a plain call; the loop behind the session goes on."""
    with application(url).blocking():
        with pytest.raises(SystemExit) as leaving:
            create_then_leave()
        assert leaving.value.code == 3
        assert ScriptNote.all().count() == 0


def test_an_exit_in_a_hook_is_the_exit_code_of_a_sync_command(url: str) -> None:
    closed: list[str] = []

    class Closing(Module):
        name = "closing"
        requires = (DatabaseModule,)

        @asynccontextmanager
        async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
            yield
            closed.append("closed")

    class Leave(Command):
        name = "leave"
        requires = (DatabaseModule, Closing)

        def handle(self, context: CommandContext, args: Namespace) -> None:
            Leaving.create(id=2, title="exit")

    app = application(url, Closing())
    with pytest.raises(SystemExit) as leaving:
        asyncio.run(run_command(app, Leave(), Namespace()))
    assert leaving.value.code == 3
    assert closed == ["closed"]
