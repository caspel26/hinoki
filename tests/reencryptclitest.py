"""``hinoki db reencrypt``."""

import asyncio
import base64
from argparse import Namespace
from collections.abc import Iterator
from pathlib import Path

import pytest

from hinoki import Hinoki
from hinoki.__main__ import parser
from hinoki.cli import reencrypt as command
from hinoki.crypto import KeyRing
from hinoki.db import Database, DatabaseModule
from hinoki.fields import Secret
from hinoki.modules import ModuleContext

MODELS = """
from hinoki.orm import Model, field


class CliSecret(Model, table="cli_secret"):
    id: int = field(primary_key=True)
    value: str = field(encrypted=True)


class CliOrphan(Model, table="cli_orphan"):
    id: int = field(primary_key=True)
    value: str = field(encrypted=True)


class CliPlain(Model, table="cli_plain"):
    id: int = field(primary_key=True)
"""


def key(kid: str, byte: int) -> Secret:
    material = base64.urlsafe_b64encode(bytes([byte]) * 32).decode().rstrip("=")
    return Secret(f"{kid}:{material}")


OLD = KeyRing.parse(key("k1", 1))
NEW = KeyRing.parse((key("k2", 2), key("k1", 1)))


@pytest.fixture(scope="module")
def models(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    folder = tmp_path_factory.mktemp("cli")
    (folder / "reencryptcli_models.py").write_text(MODELS, encoding="utf-8")
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(folder))
        yield "reencryptcli_models"


async def seed(url: str, tables: tuple[str, ...]) -> None:
    database = await Database.connect(url)
    try:
        for table in tables:
            await database.aexecute(
                f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
            )
        sealed = OLD.seal("hidden", "cli_secret.value")
        await database.aexecute("INSERT INTO cli_secret VALUES (1, ?)", sealed)
    finally:
        database.close()


async def stored(url: str) -> str:
    database = await Database.connect(url)
    try:
        (row,) = await database.afetch("SELECT value FROM cli_secret")
        return str(row["value"])
    finally:
        database.close()


def invoke(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app: Hinoki,
    models: list[str] | None,
    batch_size: int = 500,
) -> int:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(command, "build_app", lambda _target: app)
    return command.run(
        Namespace(target="app:app", models=models, batch_size=batch_size)
    )


def application(url: str, events: list[str]) -> Hinoki:
    async def hook(_ctx: ModuleContext) -> None:
        events.append("hook")

    module = DatabaseModule(url, keyring=NEW)
    return Hinoki(modules=[module], on_startup=[hook], on_shutdown=[hook])


def test_it_moves_every_model_and_runs_no_application_hooks(
    models: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    url = f"sqlite://{tmp_path}/move.db"
    asyncio.run(seed(url, ("cli_secret", "cli_orphan")))
    events: list[str] = []
    app = application(url, events)

    assert invoke(monkeypatch, tmp_path, app, [models]) == 0

    out = capsys.readouterr().out
    assert "CliSecret (cli_secret): 1 row(s) moved" in out
    assert "CliOrphan (cli_orphan): 0 row(s) moved" in out
    assert "CliPlain" not in out
    assert asyncio.run(stored(url)).startswith("v1.k2.")
    assert events == []


def test_a_model_that_fails_does_not_stop_the_others(
    models: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    url = f"sqlite://{tmp_path}/partial.db"
    asyncio.run(seed(url, ("cli_secret",)))  # no table for CliOrphan

    assert invoke(monkeypatch, tmp_path, application(url, []), [models]) == 1

    printed = capsys.readouterr()
    assert "error: CliOrphan (cli_orphan):" in printed.err
    assert "CliSecret (cli_secret): 1 row(s) moved" in printed.out
    assert "hidden" not in printed.out + printed.err


@pytest.mark.parametrize(
    ("with_models", "batch_size", "message"),
    [(False, 500, "--models"), (True, 0, "--batch-size")],
)
def test_it_refuses_bad_arguments(
    models: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    with_models: bool,
    batch_size: int,
    message: str,
) -> None:
    selected = [models] if with_models else None

    assert invoke(monkeypatch, tmp_path, Hinoki(), selected, batch_size) == 2
    assert message in capsys.readouterr().err


def test_it_needs_a_database(
    models: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert invoke(monkeypatch, tmp_path, Hinoki(), [models]) == 2
    assert "no database" in capsys.readouterr().err


def test_it_says_when_nothing_is_encrypted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "plain_models.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    assert invoke(monkeypatch, tmp_path, Hinoki(), ["plain_models"]) == 0
    assert "no model has encrypted columns" in capsys.readouterr().out


def test_the_command_takes_a_target_models_and_a_batch_size() -> None:
    args = parser().parse_args(
        ["db", "reencrypt", "a.main:app", "--models", "m", "--batch-size", "9"]
    )

    assert (args.group, args.action) == ("db", "reencrypt")
    assert (args.target, args.models, args.batch_size) == ("a.main:app", ["m"], 9)


def test_two_apps_may_name_a_model_alike(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    modules = ["reencryptcli_first", "reencryptcli_second"]
    for module in modules:
        table = module.removeprefix("reencryptcli_")
        (tmp_path / f"{module}.py").write_text(
            "from hinoki.orm import Model, field\n\n\n"
            f'class Twin(Model, table="cli_{table}"):\n'
            "    id: int = field(primary_key=True)\n"
            "    value: str = field(encrypted=True)\n",
            encoding="utf-8",
        )
    monkeypatch.syspath_prepend(str(tmp_path))
    url = f"sqlite://{tmp_path}/twins.db"
    asyncio.run(seed(url, ("cli_secret", "cli_first", "cli_second")))

    assert invoke(monkeypatch, tmp_path, application(url, []), modules * 2) == 0

    out = capsys.readouterr().out
    assert out.count("Twin (cli_first): 0") == 1
    assert out.count("Twin (cli_second): 0") == 1


def test_it_names_a_module_that_does_not_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert invoke(monkeypatch, tmp_path, Hinoki(), ["no_such_models"]) == 2
    assert "cannot load model module 'no_such_models'" in capsys.readouterr().err
