"""The mypy plugin checks the keyword arguments of ``Model`` methods."""

from __future__ import annotations

from pathlib import Path

from mypy import api

SOURCE = """
from typing import Any

from hinoki import errors
from hinoki.orm import F, Model, field, pk


class Keyed(Model, abstract=True):
    id: int = pk()


class Post(Keyed):
    title: str = field(max_length=50)
    views: int = 0


async def generic_helper(model: type[Model]) -> None:
    await model.acreate(id=1, title="dynamic")  # 10
    await model.aget_or_none(id=1)  # 11


async def keyed_helper(model: type[Keyed]) -> None:
    await model.aget(id=1)  # 12
    await model.aget(id="bad")  # 13


def build_errors() -> list[errors.APIError]:
    return [
        errors.APIError(
            "bad", code="022_001", status=400, details={"__all__": ["dup"]}
        ),  # 14
        errors.APIError(
            "bad", code="022_001", status=400, details=["invalid date"]
        ),  # 15
        errors.APIError("bad", code="022_001", status=400, details="not-valid"),  # 16
    ]


async def main(
    anything: object, loose: dict[str, int], maybe: str | None
) -> None:
    await Post.acreate(title="ok", views=1)  # 1
    await Post.acreate(titel="x")  # 2
    await Post.acreate(views="many")  # 3
    await Post.aupdate(views=F("views") + 1, returning=False)  # 4
    await Post.aupdate(views=anything)  # 5
    await Post.aget(title="ok")  # 6
    await Post.aget(title=3)  # 7
    Post.filter(title__contains="a", comments=1)  # 8
    post = await Post.aget(id=1)
    post.assign(titel="x")  # 9
    await Post.filter(title=maybe).afirst()  # 17
    await Post.adelete(title=None)  # 18
    await Post.acreate(title=maybe)  # 19
"""


def check(tmp_path: Path, *, toml: bool = False) -> list[str]:
    (tmp_path / "plugin_models.py").write_text(SOURCE, encoding="utf-8")
    if toml:
        config = tmp_path / "pyproject.toml"
        config.write_text(
            '[tool.mypy]\nplugins = ["hinoki.mypy_plugin"]\n', encoding="utf-8"
        )
    else:
        config = tmp_path / "mypy.ini"
        config.write_text("[mypy]\nplugins = hinoki.mypy_plugin\n", encoding="utf-8")
    out, _, _ = api.run(
        [
            "--config-file",
            str(config),
            "--cache-dir",
            str(tmp_path / "cache"),
            str(tmp_path / "plugin_models.py"),
        ]
    )
    return [line for line in out.splitlines() if "error:" in line]


def test_misspelled_fields_and_wrong_value_types_are_reported(tmp_path: Path) -> None:
    errors = check(tmp_path)
    reported = {int(line.split(":")[1]) for line in errors}
    marks = {
        number: line.rsplit("# ", 1)[1]
        for number, line in enumerate(SOURCE.splitlines(), start=1)
        if "# " in line
    }
    assert {marks[number] for number in reported} == {
        "2",
        "3",
        "7",
        "9",
        "13",
        "16",
        "19",
    }
    assert any('Unexpected field "titel" for "Post"' in line for line in errors)
    assert any('Argument "views" has incompatible type' in line for line in errors)


def test_findings_carry_the_standard_error_codes(tmp_path: Path) -> None:
    errors = check(tmp_path)
    assert any(
        '"titel" for "Post"' in line and line.endswith("[call-arg]") for line in errors
    )
    assert any(
        'Argument "views"' in line and line.endswith("[arg-type]") for line in errors
    )


def test_plugin_loads_from_pyproject_toml(tmp_path: Path) -> None:
    errors = check(tmp_path, toml=True)
    assert any('Unexpected field "titel" for "Post"' in line for line in errors)
