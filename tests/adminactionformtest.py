"""``page.action_form`` puts several forms on a page, each posting to its own
action, and ``admin.Choices`` fills a select from a loader."""

import re
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode
from uuid import UUID

import pytest

from hinoki import Access, Caller, Hinoki, admin
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.schema import Field, Schema
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET, Open

FORM = {"content-type": "application/x-www-form-urlencoded"}
BASIC = UUID(int=1)
PRO = UUID(int=2)
HIDDEN = UUID(int=3)


async def load_plans(principal: Caller[Any]) -> list[tuple[UUID, str]]:
    assert principal is not None
    return [(BASIC, "Basic"), (PRO, "Pro <annual>")]


class ChangePlan(Schema):
    plan_id: Annotated[UUID, admin.Choices(load_plans)]
    reason: str


class Rename(Schema):
    reason: str


class OptionalPlan(Schema):
    plan_id: Annotated[UUID, admin.Choices(load_plans)] | None = None


def application(url: str, calls: list[Any]) -> Hinoki:
    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    @site.page("/users", title="Users")
    async def users(page: admin.PageRequest[None]) -> admin.Page:
        return admin.Page(
            page.action_form(change_plan, ChangePlan, submit="Change", key=7),
            admin.Section(
                "Name",
                page.action_form(
                    rename, Rename, submit="Rename", initial={"reason": "typo"}, key=7
                ),
            ),
        )

    @site.action("/users/{key}/plan", form=ChangePlan)
    async def change_plan(
        action: admin.ActionRequest[ChangePlan], key: int
    ) -> admin.Redirect:
        assert action.data is not None
        if action.data.reason == "refuse":
            raise admin.FormError({"reason": "Not that reason."})
        calls.append((key, action.data.plan_id, action.data.reason))
        return admin.Redirect(to=action.return_to(action.admin_url("users")))

    @site.action("/users/{key}/name", form=Rename)
    async def rename(action: admin.ActionRequest[Rename], key: int) -> admin.Redirect:
        assert action.data is not None
        calls.append((key, action.data.reason))
        return admin.Redirect(to=action.admin_url("users"))

    @site.page("/signup", title="Sign up", form=OptionalPlan)
    async def signup(page: admin.PageRequest[OptionalPlan]) -> admin.Page:
        if page.data is not None:
            calls.append(page.data.plan_id)
        return admin.Page(admin.Form("Join"))

    return Hinoki(include=[site], modules=[DatabaseModule(url)])


@pytest.fixture
async def database(tmp_path: Path) -> str:
    url = f"sqlite://{tmp_path / 'forms.sqlite3'}"
    opened = await Database.connect(url)
    opened.close()
    return url


async def get(app: Hinoki, path: str) -> str:
    async with ASGIClient(app) as client:
        reply = await client.get(path)
    assert reply.status == 200, reply.raw
    return reply.raw.decode()


async def post(app: Hinoki, path: str, data: dict[str, str]) -> Any:
    async with ASGIClient(app) as client:
        shown = await client.get("/admin/signup")
        csrf = re.search(r'name="csrf" value="([^"]+)"', shown.raw.decode())
        assert csrf is not None
        return await client.post(
            path,
            body=urlencode({"csrf": csrf[1], **data}).encode(),
            headers={**FORM, "cookie": f"hinoki_csrf={csrf[1]}"},
        )


PLAN = "/admin/users/7/plan"
BACK = {"_form": "Change", "return_to": "/admin/users"}


async def test_a_page_holds_a_form_for_each_action(database: str) -> None:
    html = await get(application(database, []), "/admin/users")

    assert f'action="{PLAN}"' in html
    assert 'action="/admin/users/7/name"' in html
    assert f'<option value="{BASIC}">Basic</option>' in html
    assert "Pro &lt;annual&gt;" in html
    assert ">Change</button>" in html and ">Rename</button>" in html
    assert "typo" in html
    ids = re.findall(r' id="(f-[^"]+)"', html)
    assert len(ids) == len(set(ids)) == 3
    assert sorted(ids) == sorted(re.findall(r'<label for="(f-[^"]+)"', html))


async def test_submitting_one_runs_its_action(database: str) -> None:
    calls: list[Any] = []

    reply = await post(
        application(database, calls),
        PLAN,
        {**BACK, "plan_id": str(PRO), "reason": "upgrade"},
    )

    assert reply.status == 303, reply.raw
    assert dict(reply.headers)["location"] == "/admin/users"
    assert calls == [(7, PRO, "upgrade")]


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"plan_id": str(HIDDEN), "reason": "x"}, "That choice is not available."),
        ({"plan_id": "nonsense", "reason": "x"}, "UUID"),
        ({"reason": "x"}, "required"),
        ({"plan_id": str(PRO), "reason": "refuse"}, "Not that reason."),
    ],
)
async def test_a_refused_form_is_shown_again(
    database: str, data: dict[str, str], message: str
) -> None:
    calls: list[Any] = []

    reply = await post(application(database, calls), PLAN, {**BACK, **data})

    html = reply.raw.decode()
    assert reply.status == 422, html
    assert message.lower() in html.lower()
    assert f'action="{PLAN}"' in html and ">Change</button>" in html
    assert data["reason"] in html
    assert 'name="return_to" value="/admin/users"' in html
    assert calls == []


async def test_a_choice_is_checked_without_the_form_marker(database: str) -> None:
    calls: list[Any] = []
    data = {"plan_id": str(HIDDEN), "reason": "x"}

    reply = await post(application(database, calls), PLAN, data)

    assert reply.status == 422
    assert calls == []


async def test_a_page_form_loads_and_checks_choices(database: str) -> None:
    calls: list[Any] = []
    app = application(database, calls)
    assert "Basic</option>" in await get(app, "/admin/signup")

    refused = await post(app, "/admin/signup", {"plan_id": str(HIDDEN)})
    assert refused.status == 422
    assert "That choice is not available." in refused.raw.decode()
    assert calls == []

    for sent in (str(BASIC), ""):
        assert (await post(app, "/admin/signup", {"plan_id": sent})).status == 200
    assert calls == [BASIC, None]


async def test_too_many_choices_is_an_error(database: str) -> None:
    async def endless(principal: Caller[Any]) -> list[tuple[int, str]]:
        return [(n, str(n)) for n in range(501)]

    class Pick(Schema):
        number: Annotated[int, admin.Choices(endless)]

    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    @site.page("/pick", title="Pick", form=Pick)
    async def pick(page: admin.PageRequest[Any]) -> admin.Page:
        return admin.Page(admin.Form())

    async with ASGIClient(
        Hinoki(include=[site], modules=[DatabaseModule(database)])
    ) as client:
        assert (await client.get("/admin/pick")).status == 500


def not_async(principal: Caller[Any]) -> list[tuple[int, str]]:
    return []


@pytest.mark.parametrize(
    ("annotation", "loader"), [(int, not_async), (bool, load_plans)]
)
def test_choices_that_cannot_work_are_refused(annotation: Any, loader: Any) -> None:
    class Bad(Schema):
        value: Annotated[annotation, admin.Choices(loader)]

    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    with pytest.raises(RegistrationError, match="Choices"):

        @site.page("/bad", title="Bad", form=Bad)
        async def bad(page: admin.PageRequest[Any]) -> admin.Page:
            return admin.Page()


async def test_a_form_for_another_schema_is_refused(database: str) -> None:
    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    @site.action("/rename", form=Rename)
    async def rename(action: admin.ActionRequest[Rename]) -> admin.Redirect:
        return admin.Redirect(to="/admin")

    @site.page("/wrong", title="Wrong")
    async def wrong(page: admin.PageRequest[None]) -> admin.Page:
        with pytest.raises(TypeError, match="Rename"):
            page.action_form(rename, ChangePlan)
        return admin.Page()

    app = Hinoki(include=[site], modules=[DatabaseModule(database)])

    await get(app, "/admin/wrong")


async def load_roles(principal: Caller[Any]) -> list[tuple[str, str]]:
    return [("viewer", "Viewer"), ("editor", "Editor")]


class Role(Schema):
    role: Annotated[str, admin.Choices(load_roles)]


class DefaultRole(Schema):
    role: Annotated[str, admin.Choices(load_roles)] = "viewer"


@pytest.mark.parametrize(
    ("form", "status", "received"),
    [(Role, 422, []), (DefaultRole, 303, ["viewer"])],
)
async def test_an_empty_text_choice_is_not_a_value(
    database: str, form: type[Schema], status: int, received: list[str]
) -> None:
    calls: list[str] = []
    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    @site.action("/role", form=form)
    async def role(action: admin.ActionRequest[Any]) -> admin.Redirect:
        assert action.data is not None
        calls.append(action.data.role)
        return admin.Redirect(to="/admin")

    @site.page("/signup", title="Sign up")
    async def signup(page: admin.PageRequest[None]) -> admin.Page:
        return admin.Page(page.action_form(role, form))

    app = Hinoki(include=[site], modules=[DatabaseModule(database)])

    reply = await post(app, "/admin/role", {"role": ""})

    assert reply.status == status, reply.raw
    assert calls == received


@pytest.mark.parametrize("name", ["_confirm", "_form", "_label", "_tone"])
def test_a_field_with_a_name_the_admin_posts_is_refused(name: str) -> None:
    class Taken(Schema):
        value: Annotated[str, Field(alias=name)]

    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    with pytest.raises(RegistrationError, match=name):

        @site.action("/taken", form=Taken)
        async def taken(action: admin.ActionRequest[Any]) -> admin.Redirect:
            return admin.Redirect(to="/admin")


async def test_a_caller_who_may_not_run_the_action_sees_no_form(
    database: str,
) -> None:
    loaded: list[str] = []

    async def secret_plans(principal: Caller[Any]) -> list[tuple[int, str]]:
        loaded.append("yes")
        return [(1, "Secret plan")]

    class Pick(Schema):
        plan: Annotated[int, admin.Choices(secret_plans)]

    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    @site.action("/pick", form=Pick, permission="plans:change")
    async def pick(action: admin.ActionRequest[Pick]) -> admin.Redirect:
        return admin.Redirect(to="/admin")

    @site.page("/open", title="Open")
    async def open_page(page: admin.PageRequest[None]) -> admin.Page:
        return admin.Page(page.action_form(pick, Pick, submit="Pick it"))

    app = Hinoki(include=[site], modules=[DatabaseModule(database)])

    html = await get(app, "/admin/open")

    assert "Secret plan" not in html and "Pick it" not in html
    assert loaded == []


async def test_a_form_for_an_unknown_action_says_so(database: str) -> None:
    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    @site.page("/broken", title="Broken")
    async def broken(page: admin.PageRequest[None]) -> admin.Page:
        return admin.Page(admin.ActionForm("nope", "/admin/nope"))

    async with ASGIClient(
        Hinoki(include=[site], modules=[DatabaseModule(database)])
    ) as client:
        assert (await client.get("/admin/broken")).status == 500
