"""An application handler for a Model rule answers it (``app.error_handler``)."""

from collections.abc import Awaitable, Callable

import pytest

from hinoki import Hinoki, Schema, core, http
from hinoki.db import Database, DatabaseModule
from hinoki.errors import (
    APIError,
    ModelError,
    ModelValidationError,
    UnknownLinkTarget,
    ValidationError,
)
from hinoki.fields import Field
from hinoki.orm import Model, field
from hinoki.runtime.kiso import KisoWorker
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch


class Tag(Model, table="rule_tag"):
    id: int = field(primary_key=True)
    name: str = field(constraints=Field(max_length=2))


class TagIn(Schema):
    name: str


@http.post("/rule")
async def rule() -> dict[str, str]:
    await Tag.acreate(id=1, name="too long")
    return {}


@http.post("/input")
async def typed(data: TagIn) -> dict[str, str]:
    return {}


@http.post("/subclass")
async def subclass() -> dict[str, str]:
    raise UnknownLinkTarget("tags", 0)


Handler = Callable[[Exception], APIError | Awaitable[APIError]]


class BadTag(APIError):
    status = 400
    code = "bad_tag"
    message = "Bad tag."


def answer(error: Exception) -> APIError:
    return BadTag()


async def answer_later(error: Exception) -> APIError:
    return BadTag()


@pytest.fixture
def url(tmp_path_factory: pytest.TempPathFactory) -> str:
    return f"sqlite://{tmp_path_factory.mktemp('rules')}/db"


def application(url: str) -> Hinoki:
    return Hinoki(include=[rule, typed, subclass], modules=[DatabaseModule(url)])


@pytest.fixture
async def table(url: str) -> str:
    database = await Database.connect(url)
    await database.aexecute("CREATE TABLE rule_tag (id INTEGER PRIMARY KEY, name TEXT)")
    database.close()
    return url


async def post(app: Hinoki, path: str, **options: object) -> tuple[int, str]:
    async with ASGIClient(app) as client:
        reply = await client.post(path, **options)
    return reply.status, reply.body["error"]


@pytest.mark.parametrize("handler", [answer, answer_later])
async def test_a_handler_for_a_model_rule_answers_it(
    table: str, handler: Handler
) -> None:
    app = application(table)
    app.error_handler(ModelValidationError)(handler)

    assert await post(app, "/rule") == (400, "bad_tag")
    assert await post(app, "/subclass") == (400, "bad_tag")
    assert await post(app, "/input", json={}) == (422, "validation_error")


async def test_a_handler_for_a_subclass_leaves_the_others(table: str) -> None:
    app = application(table)
    app.error_handler(UnknownLinkTarget)(answer)

    assert await post(app, "/subclass") == (400, "bad_tag")
    assert await post(app, "/rule") == (422, "validation_error")


@pytest.mark.parametrize("broad", [Exception, ModelError, ValidationError])
async def test_a_broader_handler_does_not_take_model_rules(
    table: str, broad: type[Exception]
) -> None:
    app = application(table)
    app.error_handler(broad)(answer)

    assert await post(app, "/rule") == (422, "validation_error")


async def test_the_handler_answers_on_kiso(table: str) -> None:
    app = application(table)
    app.error_handler(ModelValidationError)(answer)
    worker = KisoWorker(app, "127.0.0.1", 0)
    await worker.start()
    try:
        reply = await fetch(worker.address[1], "POST", "/rule", "content-length: 0\r\n")
    finally:
        await worker.stop()

    assert (reply.status, core.decode_json(reply.body)["error"]) == (400, "bad_tag")
