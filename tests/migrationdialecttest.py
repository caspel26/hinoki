"""Tests for offline dialect selection in ``hinoki migrations plan``."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

from hinoki import __main__


def _write_project(tmp_path: Path, package_name: str) -> Path:
    pkg = tmp_path / package_name
    migrations = pkg / "migrations"
    migrations.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (migrations / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "models.py").write_text(
        "from datetime import datetime\n"
        "from uuid import UUID\n"
        "from hinoki.orm import Model, field, uuid_pk\n\n"
        "class Item(Model, table='dialect_items'):\n"
        "    id: UUID = uuid_pk()\n"
        "    active: bool = field(default=True)\n"
        "    created_at: datetime\n",
        encoding="utf-8",
    )
    (tmp_path / "hinoki.toml").write_text(
        "[project]\n"
        f'name = "{package_name}"\n'
        f'application = "{package_name}.missing:app"\n\n'
        "[[apps]]\n"
        'name = "items"\n'
        f'models = "{package_name}.models"\n'
        f'migrations = "{package_name}.migrations"\n',
        encoding="utf-8",
    )
    return migrations


def _use_project(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delenv("HINOKI_DATABASE_URL", raising=False)
    importlib.invalidate_caches()


def _cleanup_module(package_name: str) -> None:
    for name in list(sys.modules):
        if name == package_name or name.startswith(f"{package_name}."):
            sys.modules.pop(name, None)


def test_plan_with_postgres_database_url_plans_postgres_sql_offline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Prove ``plan --database postgres://plan@unused/x`` already works offline."""
    pkg = "dialect_offline_url_pkg"
    migrations = _write_project(tmp_path, pkg)
    _use_project(monkeypatch, tmp_path)

    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("migrations plan must not open a database connection")

    monkeypatch.setattr("hinoki.db.Database.connect", forbidden)
    try:
        code = __main__.main(
            ["migrations", "plan", "--database", "postgres://plan@unused/x"]
        )
        assert code == 0
        sql_files = list(migrations.glob("0001-*.sql"))
        assert len(sql_files) == 1
        sql = sql_files[0].read_text(encoding="utf-8")
        assert "uuid" in sql
        assert "timestamptz" in sql
        assert "boolean" in sql
        assert "database: postgres://***@unused/x" in capsys.readouterr().err
    finally:
        _cleanup_module(pkg)


@pytest.mark.parametrize(
    ("dialect", "expected_sql"),
    [
        ("postgres", '"id" uuid PRIMARY KEY'),
        ("sqlite", '"id" UUID PRIMARY KEY'),
        ("mysql", "binary(16)"),
        ("mariadb", "binary(16)"),
    ],
)
def test_plan_dialect_flag_plans_target_sql_offline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    dialect: str,
    expected_sql: str,
) -> None:
    pkg = f"dialect_flag_{dialect}_pkg"
    migrations = _write_project(tmp_path, pkg)
    _use_project(monkeypatch, tmp_path)

    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("migrations plan --dialect must not connect")

    monkeypatch.setattr("hinoki.db.Database.connect", forbidden)
    try:
        code = __main__.main(["migrations", "plan", "--dialect", dialect])
        assert code == 0
        sql_files = list(migrations.glob("0001-*.sql"))
        assert len(sql_files) == 1
        sql = sql_files[0].read_text(encoding="utf-8")
        assert expected_sql in sql
        assert f"dialect: {dialect} (from --dialect)" in capsys.readouterr().err
    finally:
        _cleanup_module(pkg)


def test_plan_dialect_and_database_are_mutually_exclusive(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc:
        __main__.main(
            [
                "migrations",
                "plan",
                "--dialect",
                "postgres",
                "--database",
                "sqlite://./local.sqlite3",
            ]
        )
    assert exc.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


def test_plan_without_dialect_keeps_default_database_resolution(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg = "dialect_default_pkg"
    migrations = _write_project(tmp_path, pkg)
    (tmp_path / pkg / "main.py").write_text(
        "from hinoki import Hinoki\napp = Hinoki()\n",
        encoding="utf-8",
    )
    (tmp_path / "hinoki.toml").write_text(
        "[project]\n"
        f'name = "{pkg}"\n'
        f'application = "{pkg}.main:app"\n\n'
        "[[apps]]\n"
        'name = "items"\n'
        f'models = "{pkg}.models"\n'
        f'migrations = "{pkg}.migrations"\n',
        encoding="utf-8",
    )
    _use_project(monkeypatch, tmp_path)
    try:
        code = __main__.main(["migrations", "plan"])
        assert code == 0
        sql_files = list(migrations.glob("0001-*.sql"))
        assert len(sql_files) == 1
        assert '"id" UUID PRIMARY KEY' in sql_files[0].read_text(encoding="utf-8")
        assert "database: sqlite://" in capsys.readouterr().err
    finally:
        _cleanup_module(pkg)
