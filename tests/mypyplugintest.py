"""The mypy plugin checks the keyword arguments of ``Model`` methods."""

from __future__ import annotations

from pathlib import Path

from mypy import api

SOURCE = """
from hinoki.orm import F, Model, field, pk


class Post(Model):
    id: int = pk()
    title: str = field(max_length=50)
    views: int = 0


async def main(anything: object, loose: dict[str, int]) -> None:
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
"""


def check(tmp_path: Path) -> list[str]:
    (tmp_path / "plugin_models.py").write_text(SOURCE, encoding="utf-8")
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
    assert {marks[number] for number in reported} == {"2", "3", "7", "9"}
    assert any('Unexpected field "titel" for "Post"' in line for line in errors)
    assert any('Argument "views" has incompatible type' in line for line in errors)
