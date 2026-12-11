"""Public static mounts declared in hinoki.toml as ``[[static]]`` tables."""

import importlib
import sys
from pathlib import Path

import pytest

from hinoki import Hinoki, http
from hinoki.errors import RegistrationError
from hinoki.project import ProjectError, load_manifest, manifest_static
from hinoki.testing import ASGIClient

MANIFEST = """[project]
application = "{package}.app:app"
routes = "{package}.routes:routes"

[[static]]
path = "/static"
directory = "{package}/static"
"""
ROUTES = """from hinoki import http


@http.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


routes = [health]
"""
APP = """from hinoki import Hinoki

app = Hinoki()
"""
CSS = b"body{color:#123}"


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    package = f"staticproject{abs(hash(tmp_path)) % 10**8}"
    write(tmp_path / "hinoki.toml", MANIFEST.format(package=package))
    write(tmp_path / package / "__init__.py", "")
    write(tmp_path / package / "routes.py", ROUTES)
    write(tmp_path / package / "app.py", APP)
    (tmp_path / package / "static").mkdir()
    (tmp_path / package / "static" / "app.css").write_bytes(CSS)
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in [key for key in sys.modules if key.startswith(package)]:
        monkeypatch.delitem(sys.modules, name)
    return tmp_path, package


def manifest_with(root: Path, static: str) -> Path:
    path = root / "hinoki.toml"
    write(path, static + '\n[project]\napplication = "pkg.app:app"\n')
    return path


async def test_the_app_serves_the_manifest_mounts_from_the_manifest_directory(
    project: tuple[Path, str], tmp_path_factory: pytest.TempPathFactory
) -> None:
    _, package = project
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(elsewhere)  # the directory is the manifest's, not the cwd's
        app = importlib.import_module(f"{package}.app").app
        async with ASGIClient(app) as client:
            found = await client.get("/static/app.css")
            health = await client.get("/health")
    assert [route.path for route in app.routes] == ["/health", "/static/{*path}"]
    assert found.status == 200
    assert found.body == CSS.decode()
    assert found.headers["content-type"].startswith("text/css")
    assert health.status == 200


def test_an_explicit_include_takes_no_manifest_mount(
    project: tuple[Path, str],
) -> None:
    root, package = project
    write(root / package / "app.py", APP.replace("Hinoki()", "Hinoki(include=[])"))
    assert importlib.import_module(f"{package}.app").app.routes == ()


def test_manifest_static_builds_the_mounts_for_an_explicit_include(
    project: tuple[Path, str],
) -> None:
    root, package = project
    [mount] = manifest_static(root)
    assert mount.prefix == "/static"
    assert Path(mount.directory) == root / package / "static"
    assert mount.access is None


def test_an_absolute_directory_is_kept(tmp_path: Path) -> None:
    served = tmp_path / "served"
    path = manifest_with(
        tmp_path, f'[[static]]\npath = "/files"\ndirectory = "{served.as_posix()}"\n'
    )
    [mount] = load_manifest(path).static_mounts()
    assert Path(mount.directory) == served


@pytest.mark.parametrize(
    ("static", "message"),
    [
        ('static = "x"\n', "array of [[static]] tables"),
        ("static = [1]\n", "must be a [[static]] table"),
        (
            '[[static]]\npath = "/s"\ndirectory = "d"\naccess = "staff"\n',
            "mounts are public; declare a protected mount in Python",
        ),
        (
            '[[static]]\npath = "/s"\ndirectory = "d"\ncache = true\n',
            "unknown key 'cache'",
        ),
        ('[[static]]\ndirectory = "d"\n', "needs a path"),
        ('[[static]]\npath = "/s"\n', "path '/s' needs a directory"),
        ('[[static]]\npath = "/s"\ndirectory = ""\n', "needs a directory"),
        ('[[static]]\npath = "/"\ndirectory = "d"\n', "[[static]] path: Static prefix"),
        ('[[static]]\npath = "static"\ndirectory = "d"\n', "[[static]] path"),
        (
            '[[static]]\npath = "/s"\ndirectory = "a"\n\n'
            '[[static]]\npath = "/s"\ndirectory = "b"\n',
            "'/s' is declared twice",
        ),
    ],
)
def test_a_bad_static_table_is_refused(
    tmp_path: Path, static: str, message: str
) -> None:
    with pytest.raises(ProjectError) as caught:
        load_manifest(manifest_with(tmp_path, static))
    assert message in str(caught.value)


def test_the_same_prefix_in_the_manifest_and_in_python_is_refused(
    project: tuple[Path, str],
) -> None:
    root, package = project
    write(
        root / package / "routes.py",
        ROUTES.replace(
            "routes = [health]",
            'routes = [health, http.Static("/static", "elsewhere")]',
        ),
    )
    with pytest.raises(RegistrationError) as caught:
        importlib.import_module(f"{package}.app")
    message = str(caught.value)
    assert "the http.Static prefix /static is declared twice" in message
    assert "in Python" in message
    assert "from [[static]] in hinoki.toml" in message


def test_two_python_mounts_at_one_prefix_are_refused(tmp_path: Path) -> None:
    with pytest.raises(RegistrationError, match="declared twice"):
        Hinoki(include=[http.Static("/s", tmp_path), http.Static("/s", tmp_path)])


async def test_a_missing_manifest_directory_stops_startup(
    project: tuple[Path, str],
) -> None:
    root, package = project
    (root / package / "static" / "app.css").unlink()
    (root / package / "static").rmdir()
    app = importlib.import_module(f"{package}.app").app
    with pytest.raises(RegistrationError, match=r"http\.Static\('/static'"):
        async with ASGIClient(app):
            pass
