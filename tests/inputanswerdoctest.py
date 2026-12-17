"""The answer function of the errors guide works as written."""

import re
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from hinoki import Hinoki
from tests.inputerrorstest import LANES, call

GUIDE = Path(__file__).parent.parent / "docs" / "errors-validation.md"
HEADING = "### Decide the answer from all the problems"


def guide_module() -> ModuleType:
    section = GUIDE.read_text().split(HEADING, 1)[1]
    found = re.search(r"```python\n(.*?)```", section, re.DOTALL)
    assert found is not None
    module = ModuleType("orders_guide")
    exec(compile(found.group(1), str(GUIDE), "exec"), module.__dict__)  # noqa: S102
    return module


def paths(body: Any) -> list[str]:
    return sorted(".".join(map(str, d["loc"][1:])) for d in body["details"])


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize(
    ("target", "payload", "status", "code", "found"),
    [
        ("/orders", {"name": ""}, 422, "invalid_request", ["order.count"]),
        (
            "/orders",
            {"count": 1, "name": "", "kind": "c"},
            400,
            "invalid_payload",
            ["order.kind", "order.name"],
        ),
        (
            "/orders?limit=0",
            {"count": 1, "name": ""},
            422,
            "invalid_request",
            ["limit"],
        ),
        ("/orders", {"count": 1, "name": "ab"}, 200, None, None),
    ],
)
async def test_the_guide_answer_splits_one_body(
    lane: str,
    target: str,
    payload: object,
    status: int,
    code: str | None,
    found: list[str] | None,
) -> None:
    app = Hinoki(include=[guide_module().orders])
    got, body, _ = await call(app, lane, "POST", target, payload)
    assert got == status
    if code is not None:
        assert (body["error"], paths(body)) == (code, found)
