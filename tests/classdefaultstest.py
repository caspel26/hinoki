"""Class-level and group-level defaults: ``class X(API, access=..., atomic=...)``."""

import asyncio
import dataclasses
import inspect
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest

from hinoki import API, Access, Hinoki, Public, RouteGroup, crud, errors, http
from hinoki.__main__ import main
from hinoki.admin import Admin
from hinoki.cli.actioninfo import describe_action_detail, render_action_text
from hinoki.cli.routes import lanes_of
from hinoki.db import DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.renderers import JSONRenderer
from hinoki.resources import CrudAccess
from hinoki.routing import ActionDefaults, Route, route_of
from hinoki.rules import Actions, Project, RuleSet, Transactions
from hinoki.runtime.kiso import KisoWorker
from hinoki.testing import ASGIClient
from tests.crudtest import Memo, MemoOut, writer
from tests.providers import TokenAuth

staff = Access(auth=TokenAuth(), permissions=["staff"])
other = Access(auth=TokenAuth(), permissions=["other"])
REASON = "rates are public data"


class Missing(errors.APIError):
    status = 404
    code = "missing"


class Paid(errors.APIError):
    status = 409
    code = "already_paid"


class Invoices(
    API,
    path="/invoices",
    access=staff,
    atomic=True,
    errors=(Missing,),
    tags=("invoices",),
):
    @http.get("/{item_id}")
    async def detail(self, item_id: int) -> dict[str, int]:
        return {"id": item_id}

    @http.post("/{item_id}/pay", errors=(Paid,), tags=("billing",))
    async def pay(self, item_id: int) -> dict[str, int]:
        return {"id": item_id}

    @http.post("/{item_id}/preview", atomic=False, access=other)
    async def preview(self, item_id: int) -> dict[str, int]:
        return {"id": item_id}

    @http.get("/rates", access=Public(REASON))
    async def rates(self) -> dict[str, int]:
        return {}

    @http.get("/open", access=None)
    async def opened(self) -> dict[str, int]:
        return {}


def by_name(cls: type[API]) -> dict[str, Route]:
    return {route.handler.__name__: route for route in cls.routes()}


def test_class_defaults_reach_the_actions_that_did_not_state_them() -> None:
    found = by_name(Invoices)
    detail, pay = found["detail"], found["pay"]
    assert (detail.access, detail.atomic, detail.errors) == (staff, False, (Missing,))
    assert detail.tags == ("invoices",)
    assert detail.inherited == ("access", "errors", "tags")
    assert (pay.access, pay.atomic) == (staff, True)
    assert pay.errors == (Missing, Paid)
    assert pay.tags == ("invoices", "billing")
    assert pay.inherited == ("access", "atomic", "errors", "tags")


def test_an_action_overrides_each_default_on_its_own() -> None:
    found = by_name(Invoices)
    preview, rates, opened = found["preview"], found["rates"], found["opened"]
    assert (preview.access, preview.atomic) == (other, False)
    assert {"access", "atomic"} <= preview.explicit
    assert "access" not in preview.inherited
    assert (rates.access, rates.public_reason) == (None, REASON)
    assert (opened.access, opened.access_explicit) == (None, True)


def test_query_and_get_stay_non_atomic_under_an_atomic_class() -> None:
    class Search(API, path="/search", atomic=True):
        @http.query("/")
        async def run(self) -> dict[str, int]:
            return {}

        @http.put("/{item_id}")
        async def put(self, item_id: int) -> dict[str, int]:
            return {}

    found = by_name(Search)
    assert (found["run"].atomic, found["put"].atomic) == (False, True)


def test_cors_and_include_in_schema_defaults_and_overrides() -> None:
    cors = http.Cors(origins=("https://a.example",))

    class Hidden(API, path="/hidden", include_in_schema=False, cors=cors):
        @http.get("/a")
        async def a(self) -> dict[str, int]:
            return {}

        @http.get("/b", include_in_schema=True, cors=None)
        async def b(self) -> dict[str, int]:
            return {}

    found = by_name(Hidden)
    assert (found["a"].include_in_schema, found["a"].cors) == (False, cors)
    assert (found["b"].include_in_schema, found["b"].cors) == (True, None)


def test_a_class_without_keywords_mounts_the_route_unchanged() -> None:
    class Plain(API, path="/plain"):
        @http.post("/x", atomic=True, tags=("t",))
        async def x(self) -> dict[str, int]:
            return {}

    assert Plain.__action_defaults__ == ActionDefaults()
    (route,) = Plain.routes()
    raw = Plain.declared_route("x", inspect.getattr_static(Plain, "x"))
    assert raw is not None
    assert route == Plain.place(raw)
    assert route.inherited == ()


def test_module_decorators_record_what_was_stated() -> None:
    @http.post("/a")
    async def plain() -> None: ...

    @http.post("/b", atomic=False, include_in_schema=True, cors=None)
    async def stated() -> None: ...

    a, b = route_of(plain), route_of(stated)
    assert a is not None
    assert b is not None
    assert (a.atomic, a.include_in_schema, a.cors, a.explicit) == (
        False,
        True,
        None,
        frozenset(),
    )
    assert b.explicit == {"atomic", "include_in_schema", "cors"}


def test_a_subclass_inherits_and_replaces_one_default() -> None:
    class Base(API, access=staff, atomic=True, errors=(Missing,), tags=("a",)):
        pass

    class Credits(Base, path="/credits", tags=("b",), atomic=False):
        @http.post("/")
        async def create(self) -> dict[str, int]:
            return {}

    (route,) = Credits.routes()
    assert (route.access, route.atomic) == (staff, False)
    assert (route.errors, route.tags) == ((Missing,), ("b",))
    assert Base.__action_defaults__.atomic is True


def test_a_base_without_a_path_shares_defaults_and_resolves_per_class() -> None:
    class Shared(API, access=staff, atomic=True):
        @http.post("/ping")
        async def ping(self) -> dict[str, int]:
            return {}

    class First(Shared, path="/first"): ...

    class Second(Shared, path="/second", access=other): ...

    assert by_name(First)["ping"].access == staff
    assert by_name(Second)["ping"].access == other
    assert by_name(First)["ping"].path == "/first/ping"


def test_a_subclass_cannot_drop_an_inherited_access_default() -> None:
    class Base(API, access=staff): ...

    with pytest.raises(RegistrationError, match="would make the actions"):

        class Child(Base, access=None): ...

    class Open(API, access=None): ...  # nothing to drop: no default

    assert Open.__action_defaults__.access is None


def test_public_is_refused_as_a_class_default() -> None:
    with pytest.raises(
        RegistrationError, match=r"Public\(\.\.\.\) is only for actions"
    ):

        class Bad(API, access=Public(REASON)): ...


def test_invalid_class_defaults_fail_when_the_class_is_created() -> None:
    with pytest.raises(ValueError, match=r"errors=\.\.\. takes APIError"):

        class A(API, errors=(ValueError,)): ...  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="takes a list of names"):

        class B(API, tags="x"): ...

    with pytest.raises(ValueError, match="takes True or False"):

        class C(API, atomic="yes"): ...  # type: ignore[arg-type]

    with pytest.raises(TypeError):

        class D(API, acess=staff): ...


def test_the_rules_read_the_effective_values() -> None:
    app = Hinoki(include=[Invoices])
    atomic = RuleSet(Transactions.require_atomic()).run(Project(app))
    assert [(d.rule_id, d.subject.split(".")[-1]) for d in atomic] == [
        ("HNK-TXN-001", "preview")
    ]
    assert "declares atomic=False, overriding its class/group default" in (
        atomic[0].message
    )
    access = RuleSet(Actions.require_access()).run(Project(app))
    assert [d.subject.split(".")[-1] for d in access] == ["opened"]


def test_a_class_default_does_not_hide_an_explicit_access_none_from_the_rule() -> None:
    class Guarded(API, path="/g", access=staff):
        @http.get("/a", access=None)
        async def a(self) -> dict[str, int]:
            return {}

    found = RuleSet(Actions.require_access()).run(Project(Hinoki(include=[Guarded])))
    assert len(found) == 1


def test_a_rule_waiver_still_matches_the_same_subject() -> None:
    app = Hinoki(include=[Invoices])
    found = RuleSet(Transactions.require_atomic(except_=["*.Invoices.preview"])).run(
        Project(app)
    )
    assert found == []


async def test_a_socket_action_inherits_the_class_access() -> None:
    class Rooms(API, path="/rooms", access=staff):
        @http.websocket("/a")
        async def inherits(self, socket: http.WebSocket) -> None:
            await socket.close()

        @http.websocket("/b", access=other)
        async def own(self, socket: http.WebSocket) -> None:
            await socket.close()

    found = {ws.handler.__name__: ws.access for ws in Rooms.websockets()}
    assert found == {"inherits": staff, "own": other}


def test_inherited_actions_get_one_operation_id_per_mounting_class() -> None:
    class Base(API):
        @http.get("/x")
        async def x(self) -> dict[str, int]:
            return {}

    class One(Base, path="/one"): ...

    class Two(Base, path="/two"): ...

    ids = Hinoki(include=[One, Two]).openapi()["paths"]
    found = {p: ids[p]["get"]["operationId"] for p in ids}
    assert found["/one/x"].endswith("_One_x")
    assert found["/two/x"].endswith("_Two_x")


def test_an_inherited_action_keeps_its_operation_id_when_one_class_mounts_it() -> None:
    class Base(API):
        @http.get("/y")
        async def y(self) -> dict[str, int]:
            return {}

    class Only(Base, path="/only"): ...

    ids = Hinoki(include=[Only]).openapi()["paths"]
    assert ids["/only/y"]["get"]["operationId"].endswith("_Base_y")


def test_a_user_attribute_named_defaults_still_works() -> None:
    class Paged(API, path="/paged", atomic=True):
        defaults: ClassVar[dict[str, int]] = {"page": 1}

        @http.post("/x")
        async def x(self) -> dict[str, int]:
            return dict(self.defaults)

    assert Paged.defaults == {"page": 1}
    assert Paged.routes()[0].atomic is True


def test_two_api_bases_both_contribute_their_defaults() -> None:
    class Tagged(API, tags=("t",)): ...

    class Secured(API, access=staff, atomic=True): ...

    class Both(Tagged, Secured, path="/both"):
        @http.post("/x")
        async def x(self) -> dict[str, int]:
            return {}

    (route,) = Both.routes()
    assert (route.access, route.atomic, route.tags) == (staff, True, ("t",))


def test_two_bases_that_set_one_option_differently_are_refused() -> None:
    class One(API, atomic=True): ...

    class Two(API, atomic=False): ...

    with pytest.raises(RegistrationError, match="atomic"):

        class Both(One, Two): ...

    class Shared(API, access=staff): ...

    class Left(Shared): ...

    class Right(Shared): ...

    class Diamond(Left, Right): ...  # one origin, one value: no conflict


def test_an_explicit_operation_id_is_unchanged() -> None:
    class Named(API, path="/n", atomic=True):
        @http.post("/", operation_id="make_named")
        async def make(self) -> dict[str, int]:
            return {}

    doc = Hinoki(include=[Named]).openapi()
    assert doc["paths"]["/n"]["post"]["operationId"] == "make_named"


def test_group_errors_and_tags_merge_with_the_group_first_without_repeats() -> None:
    group = RouteGroup("/g", errors=(Missing,), tags=("a",))

    @group.get("/x", errors=(Missing, Paid), tags=("a", "b"))
    async def x() -> dict[str, int]:
        return {}

    (route,) = Hinoki(include=[group]).routes
    assert route.errors == (Missing, Paid)
    assert route.tags == ("a", "b")
    assert group.defaults.errors == (Missing,)
    assert (group.access, group.atomic, group.tags) == (None, False, ("a",))


def test_group_rules_and_inherited_are_reported() -> None:
    group = RouteGroup("/g", access=staff, atomic=True)

    @group.post("/x")
    async def x() -> dict[str, int]:
        return {}

    (route,) = Hinoki(include=[group]).routes
    assert (route.access, route.atomic) == (staff, True)
    assert route.inherited == ("access", "atomic")
    assert not route.access_explicit


def test_a_group_refuses_public_like_before() -> None:
    with pytest.raises(
        RegistrationError, match=r"Public\(\.\.\.\) is only for actions"
    ):
        RouteGroup("/g", access=Public(REASON))  # type: ignore[arg-type]


def test_a_crud_class_default_access_covers_handwritten_actions_only() -> None:
    @crud(Memo, path="/memos", read=MemoOut, access=writer)
    class Memos(API, access=staff):
        @http.get("/extra")
        async def extra(self) -> dict[str, int]:
            return {}

    found = by_name(Memos)
    assert found["extra"].access == staff
    generated = found["listing"] if "listing" in found else found["list"]
    assert generated.access == writer
    assert generated.inherited == ()
    assert Memos.__action_defaults__.access == staff


def test_a_protected_crud_without_a_class_access_still_refuses_handwritten() -> None:
    with pytest.raises(RegistrationError, match=r"Bare\.extra.*access="):

        @crud(Memo, path="/bare", read=MemoOut, access=writer)
        class Bare(API, atomic=True):
            @http.get("/extra")
            async def extra(self) -> dict[str, int]:
                return {}


def test_generated_crud_routes_ignore_class_defaults() -> None:
    @crud(
        Memo,
        path="/m2",
        read=MemoOut,
        access=CrudAccess(list=writer, retrieve=writer),
        tags=("memos",),
    )
    class Plain(API): ...

    @crud(
        Memo,
        path="/m2",
        read=MemoOut,
        access=CrudAccess(list=writer, retrieve=writer),
        tags=("memos",),
    )
    class Defaulted(API, atomic=True, errors=(Missing,), tags=("x",), cors=None): ...

    def strip(cls: Any) -> list[dict[str, Any]]:
        return [
            {
                f.name: getattr(r, f.name)
                for f in dataclasses.fields(r)
                if f.name not in {"handler", "owner", "explicit", "inherited"}
            }
            for r in cls.routes()
        ]

    assert strip(Plain) == strip(Defaulted)
    assert all(r.inherited == () for r in Defaulted.routes())


def test_the_admin_site_routes_are_unchanged_by_the_defaults_machinery() -> None:
    site = Admin(access=staff, secret="s" * 32)
    cls = site.api()
    assert cls.__action_defaults__ == ActionDefaults()
    raw = [
        cls.declared_route(name, inspect.getattr_static(cls, name))
        for name in cls.member_names()
    ]
    expected = [cls.place(r) for r in raw if r is not None]
    assert cls.routes() == expected
    assert all(r.inherited == () for r in cls.routes())
    # Literal values as the admin had them before class defaults existed: the
    # access policy on the views, none on the static assets, atomic on the writes.
    found = sorted(
        (
            r.method,
            r.path,
            r.access is not None,
            r.atomic,
            r.include_in_schema,
            r.cors,
        )
        for r in cls.routes()
    )
    assert found == sorted(
        [
            ("GET", "/admin", True, False, True, None),
            ("GET", "/admin/search", True, False, True, None),
            ("GET", "/admin/static/admin.css", False, False, True, None),
            ("GET", "/admin/static/admin.js", False, False, True, None),
            ("GET", "/admin/static/assets/{*path}", False, False, True, None),
            ("GET", "/admin/{model}", True, False, True, None),
            ("GET", "/admin/{model}/add", True, False, True, None),
            ("GET", "/admin/{model}/export.csv", True, False, True, None),
            ("POST", "/admin/{model}/add", True, True, True, None),
            ("POST", "/admin/{model}/bulk", True, True, True, None),
            ("GET", "/admin/{model}/{key}", True, False, True, None),
            ("POST", "/admin/{model}/{key}", True, True, True, None),
            ("GET", "/admin/{model}/{key}/delete", True, False, True, None),
            ("GET", "/admin/{model}/{key}/history", True, False, True, None),
            ("POST", "/admin/{model}/{key}/delete", True, True, True, None),
        ]
    )


def parity_pair() -> tuple[type[API], type[API]]:
    class Defaulted(API, path="/p", access=staff, atomic=True, tags=("t",)):
        @http.get("/a")
        async def a(self) -> dict[str, int]:
            return {}

        @http.post("/b")
        async def b(self) -> dict[str, int]:
            return {}

    class Written(API, path="/p"):
        @http.get("/a", access=staff, tags=("t",))
        async def a(self) -> dict[str, int]:
            return {}

        @http.post("/b", access=staff, atomic=True, tags=("t",))
        async def b(self) -> dict[str, int]:
            return {}

    return Defaulted, Written


def test_defaults_on_the_class_equal_options_written_on_each_action() -> None:
    defaulted, written = parity_pair()

    def strip(route: Route) -> dict[str, Any]:
        skipped = {"handler", "owner", "explicit", "inherited", "access_explicit"}
        return {
            f.name: getattr(route, f.name)
            for f in dataclasses.fields(route)
            if f.name not in skipped
        }

    assert [strip(r) for r in defaulted.routes()] == [
        strip(r) for r in written.routes()
    ]
    apps = [Hinoki(include=[cls]) for cls in (defaulted, written)]
    lanes = [
        [lanes_of(app)[id(r)] for r in sorted(app.routes, key=lambda r: r.path)]
        for app in apps
    ]
    assert lanes[0] == lanes[1]


async def test_both_variants_answer_alike_unauthenticated(tmp_path: Path) -> None:
    answers = []
    for cls in parity_pair():
        app = Hinoki(
            include=[cls], modules=[DatabaseModule(f"sqlite://{tmp_path / 'p.db'}")]
        )
        async with ASGIClient(app) as client:
            denied = await client.get("/p/a")
            wrong = await client.post("/p/b", json={})
        answers.append((denied.status, wrong.status))
    assert answers[0] == answers[1]
    assert answers[0][0] == 401


async def raw_get(port: int, target: str) -> tuple[int, dict[str, str], bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"GET {target} HTTP/1.1\r\nhost: test\r\n\r\n".encode("latin-1"))
    await writer.drain()
    block = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    lines = block.decode("latin-1").split("\r\n")
    headers = dict(line.split(": ", 1) for line in lines[1:] if line)
    body = await asyncio.wait_for(
        reader.readexactly(int(headers.get("content-length", 0))), 5
    )
    writer.close()
    await writer.wait_closed()
    return int(lines[0].split()[1]), headers, body


async def test_a_defaulted_route_answers_alike_on_the_native_and_asgi_lanes(
    tmp_path: Path,
) -> None:
    defaulted, _ = parity_pair()
    app = Hinoki(
        include=[defaulted], modules=[DatabaseModule(f"sqlite://{tmp_path / 'n.db'}")]
    )
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        status, headers, body = await raw_get(port, "/p/a")
    finally:
        await worker.stop()
    async with ASGIClient(app) as client:
        reply = await client.get("/p/a")
    volatile = {"date", "x-request-id", "content-length", "server"}
    assert status == reply.status == 401
    assert json.loads(body) == reply.body
    assert {k: v for k, v in headers.items() if k not in volatile} == {
        k: v for k, v in reply.headers.items() if k not in volatile
    }


def routes_app() -> Hinoki:
    return Hinoki(include=[Invoices])


def test_routes_json_lists_atomic_tags_and_inherited(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert (
        main(["routes", "tests.classdefaultstest:routes_app", "--format", "json"]) == 0
    )
    found = {
        item["path"] + " " + item["method"]: item
        for item in json.loads(capsys.readouterr().out)
    }
    pay = found["/invoices/{item_id}/pay POST"]
    assert pay["atomic"] is True
    assert pay["tags"] == ["invoices", "billing"]
    assert pay["inherited"] == ["access", "atomic", "errors", "tags"]
    assert found["/invoices/rates GET"]["inherited"] == ["errors", "tags"]


def test_routes_text_output_names_no_new_columns(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["routes", "tests.classdefaultstest:routes_app"]) == 0
    out = capsys.readouterr().out
    assert "inherited" not in out
    assert "/invoices" in out


async def test_api_class_renderers_inherit_override_and_conflict() -> None:
    z_renderer = JSONRenderer(datetime_utc="Z")
    plain_renderer = JSONRenderer()

    class BaseItems(API, renderers=[z_renderer]):
        @http.get("/inherited")
        async def inherited(self) -> dict[str, datetime]:
            return {"at": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)}

        @http.get("/overridden", renderers=[plain_renderer])
        async def overridden(self) -> dict[str, datetime]:
            return {"at": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)}

    class ChildItems(BaseItems, path="/items"): ...

    # App-level renderers do not overwrite class-level renderers.
    app = Hinoki(include=[ChildItems], renderers=[plain_renderer])
    async with ASGIClient(app) as client:
        assert (await client.get("/items/inherited")).body == {
            "at": "2026-01-02T03:04:05Z"
        }
        assert (await client.get("/items/overridden")).body == {
            "at": "2026-01-02T03:04:05+00:00"
        }

    by_path = {r.path: r for r in app.routes}
    inherited_route = by_path["/items/inherited"]
    overridden_route = by_path["/items/overridden"]
    assert "renderers" in inherited_route.inherited
    assert "renderers" in overridden_route.overrode

    inherited_info = describe_action_detail(app, inherited_route)
    assert inherited_info["renderers_inherited"] is True
    assert inherited_info["renderers_from"] == "BaseItems"
    inherited_text = render_action_text(inherited_info)
    assert "JSONRenderer (application/json) (inherited)" in inherited_text
    assert "renderers from:   BaseItems" in inherited_text

    overridden_info = describe_action_detail(app, overridden_route)
    assert overridden_info["renderers_inherited"] is False
    assert overridden_info["renderers_from"] is None
    assert "overrode:         renderers" in render_action_text(overridden_info)

    class OtherBase(API, renderers=[JSONRenderer(indent=2)]): ...

    with pytest.raises(RegistrationError, match="renderers="):

        class Conflict(BaseItems, OtherBase, path="/conflict"): ...


async def test_generated_actions_without_a_policy_inherit_the_class_access() -> None:
    @crud(Memo, path="/inherit", read=MemoOut)
    class Inherited(API, access=staff): ...

    assert all(r.access is staff for r in Inherited.routes())
    assert all("access" in r.inherited for r in Inherited.routes())
    async with ASGIClient(Hinoki(include=[Inherited])) as client:
        assert (await client.get("/inherit")).status == 401


def test_explicit_crud_policies_win_over_the_class_access() -> None:
    @crud(Memo, path="/open", read=MemoOut, access=Public(REASON))
    class Open(API, access=staff): ...

    @crud(
        Memo,
        path="/mixed",
        read=MemoOut,
        access=CrudAccess(list=None),
    )
    class Mixed(API, access=staff): ...

    assert all(r.access is None for r in Open.routes())
    found = {r.handler.__name__: r.access for r in Mixed.routes()}
    assert found["list"] is None
    assert found["retrieve"] is staff
