"""The admin's Users section: a superuser manages the other users."""

import asyncio
import os
import re
import weakref
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import urlencode
from uuid import uuid4

import pytest

from hinoki import Access, Hinoki, Mount
from hinoki.admin import ActionRequest, Admin, Page, PageRequest, Redirect
from hinoki.admin.core import slash_redirect_view
from hinoki.admin.users import (
    AdminAccounts,
    AdminGrant,
    AdminSession,
    AdminUser,
    AdminUserError,
    migrations_path,
)
from hinoki.admin.users.useradmin import UserAdmin
from hinoki.auth import BaseAuth, Caller
from hinoki.crypto import PasswordHasher
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.orm import Model, migrator, pk, queryset, use_database
from hinoki.orm.migrations import statements
from hinoki.settings import AdminSettings, AppSettings, Secret
from hinoki.testing import ASGIClient, Response

PASSWORD = "correct horse battery"  # noqa: S105 - a fixture, not a credential
OTHER = "another long password"
FORM = {"content-type": "application/x-www-form-urlencoded"}


class Nobody(BaseAuth[str]):
    async def authenticate(self, credentials: object) -> None:
        return None


class UiNote(Model, table="ui_notes"):
    id: int = pk()
    title: str


def accounts() -> AdminAccounts:
    return AdminAccounts(
        hasher=PasswordHasher(memory_kib=64, time_cost=1, allow_weak=True)
    )


def cookie_of(reply: Response, name: str) -> str:
    match = re.match(rf"{name}=([^;]*)", reply.headers.get("set-cookie", ""))
    return match.group(1) if match else ""


def token_of(reply: Response) -> str:
    found = re.search(r'name="csrf" value="([^"]+)"', str(reply.body))
    return found.group(1) if found else ""


@asynccontextmanager
async def serve(
    tmp_path: Path,
    *,
    trailing_slash: bool = False,
    setup: Callable[[Admin], None] | None = None,
) -> AsyncIterator[tuple[ASGIClient, Database]]:
    url = f"sqlite://{tmp_path / 'ui.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await migrator.apply(database, migrations_path(), namespace="admin")
    await database.aexecute(
        "CREATE TABLE ui_notes (id integer PRIMARY KEY, title text NOT NULL)"
    )
    site = Admin(users=accounts(), trailing_slash=trailing_slash)
    site.register(UiNote)
    if setup is not None:
        setup(site)
    app = Hinoki(
        settings=AppSettings(admin=AdminSettings(secret=Secret("s" * 40))),
        include=[site],
        modules=[DatabaseModule(url, max_size=2)],
    )
    with use_database(database):
        async with ASGIClient(app) as client:
            yield client, database
    database.close()


@pytest.fixture
async def world(tmp_path: Path) -> AsyncIterator[tuple[ASGIClient, Database]]:
    async with serve(tmp_path) as found:
        yield found


async def sign_in(
    client: ASGIClient, username: str, password: str = PASSWORD, login: str = ""
) -> dict[str, str]:
    login = login or "/admin/login"
    page = await client.get(login)
    csrf = token_of(page)
    reply = await client.post(
        login,
        body=urlencode(
            {"username": username, "password": password, "csrf": csrf}
        ).encode(),
        headers={**FORM, "cookie": f"hinoki_csrf={csrf}"},
    )
    assert reply.status == 303, reply.body
    return {
        "cookie": f"hinoki_admin_session={cookie_of(reply, 'hinoki_admin_session')}"
    }


async def post(
    client: ASGIClient,
    path: str,
    headers: dict[str, str],
    page_path: str,
    *pairs: tuple[str, str],
) -> Response:
    """POST a form with the CSRF token (and any confirmation token) of ``page_path``."""
    page = await client.get(page_path, headers=headers)
    csrf = token_of(page)
    fields = [("csrf", csrf), *pairs]
    confirmed = re.search(r'name="_confirmed" value="([^"]+)"', str(page.body))
    if confirmed is not None and not any(name == "_confirmed" for name, _ in pairs):
        fields.append(("_confirmed", confirmed[1]))
    return await client.post(
        path,
        body=urlencode(fields).encode(),
        headers={**FORM, "cookie": f"{headers['cookie']}; hinoki_csrf={csrf}"},
    )


async def test_only_a_superuser_sees_and_opens_the_users_section(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    service = accounts()
    await service.create_user("root", PASSWORD, superuser=True)
    staff = await service.create_user("staff", PASSWORD)
    await service.set_grants(
        staff, {("users", "view"), ("users", "change"), ("ui-notes", "view")}
    )

    root = await sign_in(client, "root")
    member = await sign_in(client, "staff")

    home = await client.get("/admin", headers=root)
    assert "/admin/users" in str(home.body)
    assert (await client.get("/admin/users", headers=root)).status == 200
    assert "/admin/users" not in str((await client.get("/admin", headers=member)).body)
    for path in ("/admin/users", "/admin/users/add"):
        assert (
            await client.get(path, headers=member)
        ).status == 404  # a grant is not enough


async def test_the_users_section_is_titled_in_the_plural(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    await accounts().create_user("root", PASSWORD, superuser=True)
    root = await sign_in(client, "root")

    page = str((await client.get("/admin/users", headers=root)).body)

    assert re.search(r"<h1[^>]*>\s*Users\s*</h1>", page), page


async def test_the_form_asks_for_a_password_and_lists_the_permissions_of_other_models(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    await accounts().create_user("root", PASSWORD, superuser=True)
    root = await sign_in(client, "root")

    page = (await client.get("/admin/users/add", headers=root)).body

    assert 'type="password"' in page and 'autocomplete="new-password"' in page
    for action in ("view", "add", "change", "delete"):
        assert f'value="ui-notes:{action}"' in page
    assert 'value="users:' not in page  # users are not delegated
    assert "password_hash" not in page


async def test_a_superuser_creates_a_user_with_permissions(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    await accounts().create_user("root", PASSWORD, superuser=True)
    root = await sign_in(client, "root")

    created = await post(
        client,
        "/admin/users/add",
        root,
        "/admin/users/add",
        ("username", "Bob"),
        ("password", OTHER),
        ("is_active", "on"),
        ("grants", "ui-notes:view"),
        ("grants", "ui-notes:add"),
    )

    assert created.status == 303
    bob = await AdminUser.aget(username="bob")
    assert (bob.is_active, bob.is_superuser) == (True, False)
    assert await accounts().grants(bob.id) == {
        ("ui-notes", "view"),
        ("ui-notes", "add"),
    }
    member = await sign_in(client, "bob", OTHER)
    assert (await client.get("/admin/ui-notes", headers=member)).status == 200
    assert (await client.get("/admin/ui-notes/add", headers=member)).status == 200
    assert (await client.get("/admin/users", headers=member)).status == 404


@pytest.mark.parametrize(
    ("pairs", "field", "message"),
    [
        ((("username", "bob"),), "password", "required"),
        ((("username", "bob"), ("password", "short")), "password", "at least 12"),
        ((("username", "bad name"), ("password", OTHER)), "username", "username is"),
        ((("username", "root"), ("password", OTHER)), "username", "already taken"),
    ],
)
async def test_creating_a_user_reports_what_is_wrong_and_creates_nothing(
    world: tuple[ASGIClient, Database],
    pairs: tuple[tuple[str, str], ...],
    field: str,
    message: str,
) -> None:
    client, _ = world
    await accounts().create_user("root", PASSWORD, superuser=True)
    root = await sign_in(client, "root")

    reply = await post(client, "/admin/users/add", root, "/admin/users/add", *pairs)

    assert reply.status == 422 and message in str(reply.body)
    assert await AdminUser.all().acount() == 1
    assert OTHER not in str(reply.body)  # a password is never written back


async def test_editing_keeps_the_password_unless_one_is_typed(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    service = accounts()
    await service.create_user("root", PASSWORD, superuser=True)
    bob = await service.create_user("bob", PASSWORD)
    await service.set_grants(bob, {("ui-notes", "view")})
    bob_session = await service.open_session(bob)
    root = await sign_in(client, "root")
    page = f"/admin/users/{bob.id}"

    kept = await post(
        client,
        page,
        root,
        page,
        ("username", "bob"),
        ("is_active", "on"),
        ("grants", "ui-notes:view"),
        ("grants", "ui-notes:change"),
    )
    assert kept.status == 303
    assert await service.grants(bob.id) == {
        ("ui-notes", "view"),
        ("ui-notes", "change"),
    }
    assert await service.verify("bob", PASSWORD) is not None
    assert await service.user_for(bob_session) is not None

    changed = await post(
        client,
        page,
        root,
        page,
        ("username", "bob"),
        ("is_active", "on"),
        ("password", OTHER),
        ("grants", "ui-notes:view"),
        ("grants", "ui-notes:change"),
    )
    assert changed.status == 303
    assert await service.verify("bob", PASSWORD) is None
    assert await service.verify("bob", OTHER) is not None
    assert (
        await service.user_for(bob_session) is None
    )  # a new password ends the sessions


async def test_deactivating_ends_the_sessions_and_blocks_sign_in(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    service = accounts()
    await service.create_user("root", PASSWORD, superuser=True)
    bob = await service.create_user("bob", PASSWORD)
    bob_session = await service.open_session(bob)
    root = await sign_in(client, "root")
    page = f"/admin/users/{bob.id}"

    reply = await post(
        client, page, root, page, ("username", "bob")
    )  # is_active unchecked

    assert reply.status == 303
    assert await service.user_for(bob_session) is None
    assert await service.verify("bob", PASSWORD) is None


async def test_a_superuser_cannot_lock_itself_out(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    me = await accounts().create_user("root", PASSWORD, superuser=True)
    root = await sign_in(client, "root")
    page = f"/admin/users/{me.id}"

    reply = await post(
        client, page, root, page, ("username", "root")
    )  # inactive, staff

    assert reply.status == 422
    assert "cannot deactivate yourself" in str(reply.body)
    assert "your own superuser status" in str(reply.body)
    stored = await AdminUser.aget(id=me.id)
    assert (stored.is_active, stored.is_superuser) == (True, True)


async def test_deleting_a_user_removes_its_sessions_and_grants_but_never_yourself(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    service = accounts()
    me = await service.create_user("root", PASSWORD, superuser=True)
    bob = await service.create_user("bob", PASSWORD)
    await service.set_grants(bob, {("ui-notes", "view")})
    await service.open_session(bob)
    root = await sign_in(client, "root")

    refused = await post(
        client, f"/admin/users/{me.id}/delete", root, f"/admin/users/{me.id}/delete"
    )
    gone = await post(
        client, f"/admin/users/{bob.id}/delete", root, f"/admin/users/{bob.id}/delete"
    )

    assert refused.status == 409 and "cannot delete yourself" in str(refused.body)
    assert gone.status == 303
    assert await AdminUser.filter(username="bob").acount() == 0
    assert await AdminGrant.all().acount() == 0
    assert await AdminSession.all().acount() == 1  # only root's own session is left


async def test_a_forged_form_changes_nothing(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    await accounts().create_user("root", PASSWORD, superuser=True)
    root = await sign_in(client, "root")

    reply = await client.post(
        "/admin/users/add",
        body=urlencode(
            {"csrf": "forged", "username": "eve", "password": OTHER}
        ).encode(),
        headers={**FORM, **root},
    )

    assert reply.status == 403 and await AdminUser.all().acount() == 1


async def test_the_admin_can_hide_the_users_section(tmp_path: Path) -> None:
    site = Admin(users=accounts(), manage_users=False, secret="s" * 40)
    site.api()

    assert "users" not in site.models


async def test_an_oversized_password_and_a_forged_permission_are_refused(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    await accounts().create_user("root", PASSWORD, superuser=True)
    root = await sign_in(client, "root")

    huge = await post(
        client,
        "/admin/users/add",
        root,
        "/admin/users/add",
        ("username", "bob"),
        ("password", "x" * 1200),
    )
    forged = await post(
        client,
        "/admin/users/add",
        root,
        "/admin/users/add",
        ("username", "bob"),
        ("password", OTHER),
        ("grants", "users:change"),  # not an offered choice
    )

    assert huge.status == 422 and "too long" in str(huge.body)
    assert forged.status == 422 and "only from the options" in str(forged.body)
    assert await AdminUser.all().acount() == 1


async def test_renaming_a_user_normalises_the_name_and_keeps_the_account(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    service = accounts()
    await service.create_user("root", PASSWORD, superuser=True)
    bob = await service.create_user("bob", PASSWORD)
    root = await sign_in(client, "root")
    page = f"/admin/users/{bob.id}"

    reply = await post(
        client, page, root, page, ("username", "  Robert "), ("is_active", "on")
    )

    assert reply.status == 303
    assert (await AdminUser.aget(id=bob.id)).username == "robert"
    assert await service.verify("robert", PASSWORD) is not None


def test_the_admin_account_tables_cannot_be_registered_as_plain_models() -> None:
    from hinoki.admin.users.models import (  # noqa: PLC0415
        AdminGrant,
        AdminMfa,
        AdminPendingSession,
        AdminRecoveryCode,
        AdminSession,
    )

    site = Admin(users=accounts(), secret="s" * 40)

    for model in (
        AdminUser,
        AdminSession,
        AdminGrant,
        AdminMfa,
        AdminPendingSession,
        AdminRecoveryCode,
    ):
        with pytest.raises(RegistrationError, match="managed by the Users section"):
            site.register(model)
    # an own site with its own identity is not affected
    plain = Admin(access=Access(auth=Nobody()), secret="s" * 40)
    plain.register(AdminUser)


async def test_the_last_active_superuser_cannot_be_demoted_deleted_or_deactivated(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    service = accounts()
    first = await service.create_user("root", PASSWORD, superuser=True)
    second = await service.create_user("second", PASSWORD, superuser=True)
    root = await sign_in(client, "root")
    page = f"/admin/users/{second.id}"

    demote = await post(
        client, page, root, page, ("username", "second"), ("is_active", "on")
    )
    assert demote.status == 303  # one superuser (root) remains
    await AdminUser.aupdate(id=second.id, is_superuser=True, returning=False)

    other = await sign_in(client, "second")
    # deactivating root is fine while another superuser exists; the last one stays
    first_page = f"/admin/users/{first.id}"
    one = await post(
        client,
        first_page,
        other,
        first_page,
        ("username", "root"),
        ("is_superuser", "on"),
    )
    assert one.status == 303 and (await AdminUser.aget(id=first.id)).is_active is False
    self_page = f"/admin/users/{second.id}"
    refused = await post(
        client, self_page, other, self_page, ("username", "second"), ("is_active", "on")
    )
    assert refused.status == 422  # you cannot demote yourself
    assert await AdminUser.filter(is_superuser=True, is_active=True).acount() == 1


def test_a_user_repr_never_carries_the_password_hash() -> None:
    user = AdminUser(username="ada", password_hash="$argon2id$secret-hash")  # noqa: S106 - a fixture

    assert "secret-hash" not in repr(user) and "ada" in repr(user)


async def test_users_forms_hash_before_the_write_and_hold_no_route_connection() -> None:
    site = Admin(users=accounts(), secret="s" * 40)
    app = Hinoki(include=[site])
    routes = {(r.method, r.path): r for r in app.routes}

    assert routes[("POST", "/admin/{model}/add")].atomic is False
    assert routes[("POST", "/admin/{model}/{key}")].atomic is False
    assert routes[("POST", "/admin/{model}/bulk")].atomic is True


async def test_the_guard_refuses_a_write_that_would_leave_no_active_superuser(
    world: tuple[ASGIClient, Database],
) -> None:
    _ = world
    only = await accounts().create_user("only", PASSWORD, superuser=True)
    await UserAdmin.keep_a_superuser()  # one active superuser: fine

    await accounts().set_active(only, False)  # what two racing admins could leave

    with pytest.raises(AdminUserError, match="at least one active superuser"):
        await UserAdmin.keep_a_superuser()


def is_checked(page: str, name: str) -> bool:
    tag = re.search(rf'<input type="checkbox"[^>]*name="{name}"[^>]*>', page)
    assert tag is not None
    return " checked" in tag.group(0)


async def test_the_add_form_shows_the_model_defaults_and_keeps_privileges_off(
    world: tuple[ASGIClient, Database],
) -> None:
    client, _ = world
    await accounts().create_user("root", PASSWORD, superuser=True)
    root = await sign_in(client, "root")

    page = str((await client.get("/admin/users/add", headers=root)).body)

    assert is_checked(page, "is_active")
    assert not is_checked(page, "is_superuser")


@pytest.mark.parametrize(("uncheck", "active"), [(False, True), (True, False)])
async def test_the_users_add_form_creates_an_active_user_unless_unchecked(
    world: tuple[ASGIClient, Database], uncheck: bool, active: bool
) -> None:
    client, _ = world
    await accounts().create_user("root", PASSWORD, superuser=True)
    root = await sign_in(client, "root")
    page = str((await client.get("/admin/users/add", headers=root)).body)
    pairs = [("username", "carol"), ("password", OTHER)]
    # A browser sends the boxes that are checked and leaves the others out.
    if is_checked(page, "is_active") and not uncheck:
        pairs.append(("is_active", "on"))

    reply = await post(client, "/admin/users/add", root, "/admin/users/add", *pairs)

    assert reply.status == 303
    carol = await AdminUser.aget(username="carol")
    assert (carol.is_active, carol.is_superuser) == (active, False)


ADMIN_LINK = re.compile(r'(?:href|action)="(/admin[^"]*)"')


def admin_links(reply: Response) -> list[str]:
    """The admin paths a page links to or posts to, without their query."""
    return [
        found.split("?")[0].replace("&amp;", "&")
        for found in ADMIN_LINK.findall(str(reply.body))
    ]


def lookup_page(site: Admin) -> None:
    @site.page("/lookup", title="Lookup", permission="ui-notes:view")
    async def lookup(page: PageRequest[None]) -> Page:
        return Page(page.button("Ping", "/ping"))

    @site.action("/ping", permission="ui-notes:change")
    async def ping(action: ActionRequest[None]) -> Redirect:
        return Redirect(to=action.return_to(action.admin_url("ui-notes")))


async def test_trailing_slash_serves_every_admin_page_only_at_its_slash_path(
    tmp_path: Path,
) -> None:
    async with serve(tmp_path, trailing_slash=True, setup=lookup_page) as (
        client,
        database,
    ):
        await accounts().create_user("root", PASSWORD, superuser=True)
        await database.aexecute("INSERT INTO ui_notes (id, title) VALUES (1, 'a')")

        login = await client.get("/admin/login/")
        assert login.status == 200
        assert 'action="/admin/login/"' in str(login.body)
        bare_login = await client.get("/admin/login")
        assert (bare_login.status, bare_login.headers["location"]) == (
            308,
            "/admin/login/",
        )
        bare_root = await client.get("/admin")
        assert (bare_root.status, bare_root.headers["location"]) == (308, "/admin/")
        away = await client.get("/admin/")
        assert (away.status, away.headers["location"]) == (303, "/admin/login/")

        csrf = token_of(login)
        sent = urlencode({"username": "root", "password": PASSWORD, "csrf": csrf})
        cookie = {**FORM, "cookie": f"hinoki_csrf={csrf}"}
        slashless = await client.post(
            "/admin/login", body=sent.encode(), headers=cookie
        )
        assert slashless.status == 405
        signed = await client.post("/admin/login/", body=sent.encode(), headers=cookie)
        assert (signed.status, signed.headers["location"]) == (303, "/admin/")
        assert "Path=/admin;" in signed.headers["set-cookie"]
        root = {
            "cookie": "hinoki_admin_session="
            + cookie_of(signed, "hinoki_admin_session")
        }

        links: set[str] = set()
        pages = ("/admin/", "/admin/ui-notes/", "/admin/ui-notes/1/delete/")
        for path in (*pages, "/admin/lookup/"):
            reply = await client.get(path, headers=root)
            assert reply.status == 200, path
            links.update(admin_links(reply))
        assert {
            "/admin/",
            "/admin/ui-notes/",
            "/admin/ui-notes/1/",
            "/admin/ui-notes/add/",
            "/admin/ui-notes/1/delete/",
            "/admin/password/",
            "/admin/logout/",
            "/admin/users/",
            "/admin/lookup/",
            "/admin/ping/",
        } <= links
        assert [
            link
            for link in links
            if not link.endswith("/") and not link.startswith("/admin/static/")
        ] == []
        bare_list = await client.get("/admin/ui-notes", headers=root)
        assert (bare_list.status, bare_list.headers["location"]) == (
            308,
            "/admin/ui-notes/",
        )

        home = str((await client.get("/admin/", headers=root)).body)
        css = re.search(r'href="(/admin/static/admin\.css\?v=[^"]+)"', home)
        assert css is not None
        assert (await client.get(css[1].split("?")[0])).status == 200

        added = await post(
            client,
            "/admin/ui-notes/add/",
            root,
            "/admin/ui-notes/add/",
            ("id", "2"),
            ("title", "b"),
        )
        assert (added.status, added.headers["location"]) == (
            303,
            "/admin/ui-notes/?done=created",
        )
        bare_lookup = await client.get("/admin/lookup", headers=root)
        assert (bare_lookup.status, bare_lookup.headers["location"]) == (
            308,
            "/admin/lookup/",
        )
        assert (await client.post("/admin/ping", headers=root)).status == 405
        pinged = await post(
            client, "/admin/ping/", root, "/admin/lookup/", ("return_to", "")
        )
        assert (pinged.status, pinged.headers["location"]) == (303, "/admin/ui-notes/")
        out = await post(client, "/admin/logout/", root, "/admin/")
        assert (out.status, out.headers["location"]) == (303, "/admin/login/")


async def test_trailing_slash_sign_in_and_routes_for_a_prefixless_admin() -> None:
    site = Admin(users=accounts(), secret="s" * 32, prefix="", trailing_slash=True)
    paths = {route.path for route in site.api().routes()}
    assert {
        "/",
        "/login/",
        "/login",
        "/{model}/{key}/",
        "/{model}/{key}",
        "/static/assets/{*path}",
    } <= paths


async def test_trailing_slash_under_mount_serves_slash_paths_and_redirects_slashless(
    tmp_path: Path,
) -> None:
    url = f"sqlite://{tmp_path / 'mounted-slash.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await migrator.apply(database, migrations_path(), namespace="admin")
    await database.aexecute(
        "CREATE TABLE ui_notes (id integer PRIMARY KEY, title text NOT NULL)"
    )
    await database.aexecute("INSERT INTO ui_notes (id, title) VALUES (1, 'a')")
    for prefix in (None, ""):
        site = Admin(users=accounts(), prefix=prefix, trailing_slash=True)
        site.register(UiNote)
        lookup_page(site)
        with pytest.raises(ValueError, match="does not end"):
            Mount("/admin/", site)
        app = Hinoki(
            settings=AppSettings(admin=AdminSettings(secret=Secret("s" * 40))),
            include=[Mount("/admin", site)],
            modules=[DatabaseModule(url, max_size=2)],
        )
        with use_database(database):
            async with ASGIClient(app) as client:
                if prefix is None:
                    await accounts().create_user("root", PASSWORD, superuser=True)
                # Exact trailing-slash paths answer directly (no slash redirect).
                login = await client.get("/admin/login/")
                assert login.status == 200
                away = await client.get("/admin/")
                assert (away.status, away.headers["location"]) == (303, "/admin/login/")

                # Slashless paths redirect coherently (308), preserving query string.
                bare_root = await client.get("/admin")
                assert (bare_root.status, bare_root.headers["location"]) == (
                    308,
                    "/admin/",
                )
                bare_login = await client.get(
                    "/admin/login", query="next=/admin/ui-notes/"
                )
                assert (bare_login.status, bare_login.headers["location"]) == (
                    308,
                    "/admin/login/?next=%2Fadmin%2Fui-notes%2F",
                )

                root = await sign_in(client, "root", login="/admin/login/")
                assert (await client.get("/admin/", headers=root)).status == 200
                list_res = await client.get("/admin/ui-notes/", headers=root)
                assert list_res.status == 200
                bare_list = await client.get("/admin/ui-notes", headers=root)
                assert (bare_list.status, bare_list.headers["location"]) == (
                    308,
                    "/admin/ui-notes/",
                )
                bare_page = await client.get("/admin/lookup", query="q=1", headers=root)
                assert (bare_page.status, bare_page.headers["location"]) == (
                    308,
                    "/admin/lookup/?q=1",
                )
    database.close()


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("//evil.com", "/evil.com/"),
        ("/\\evil.com", "/%5Cevil.com/"),
        ("/notes/\u2713", "/notes/%E2%9C%93/"),
        ("/notes/a?b", "/notes/a%3Fb/"),
    ],
)
async def test_slash_redirect_never_leaves_the_site_or_breaks_the_header(
    path: str, expected: str
) -> None:
    view = slash_redirect_view(())
    request = SimpleNamespace(path=path, GET={})
    response = await view(None, cast(Any, request))
    assert response.status == 308
    assert dict(response.headers)[b"location"] == expected.encode()


async def test_concurrent_demotions_preserve_a_superuser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = os.getenv("HINOKI_TEST_DATABASE_URL")
    if not url or not url.startswith(("postgres:", "postgresql:")):
        pytest.skip("needs PostgreSQL")
    table = "demote_" + uuid4().hex
    sql = statements((migrations_path() / "0001-initial.sql").read_text())[0]
    db = await Database.connect(url)
    other = await Database.connect(url)
    try:
        await db.aexecute(sql.replace(AdminUser.__table__, table))
        monkeypatch.setattr(AdminUser, "__table__", table)
        # Compiled SQL is cached by model, so it still names the old table.
        for cache in ("_SELECT_SQL_CACHE", "_SIMPLE_GET_SQL_CACHE"):
            monkeypatch.setattr(queryset, cache, weakref.WeakKeyDictionary())
        with use_database(db):
            await racing_demotions(db, other)
    finally:
        await db.aexecute(f"DROP TABLE IF EXISTS {table}")
        other.close()
        db.close()


async def racing_demotions(db: Database, other: Database) -> None:
    service = accounts()
    admin = UserAdmin()
    admin.site = Admin(users=service)
    a = await service.create_user("one", PASSWORD, superuser=True)
    b = await service.create_user("two", PASSWORD, superuser=True)

    async def second() -> None:
        with use_database(other):
            await admin.save({"is_superuser": False}, Caller(str(b.id), b), a)

    async with db.atomic():
        await admin.save({"is_superuser": False}, Caller(str(a.id), a), b)
        task = asyncio.create_task(second())
        # The second write must wait for the first transaction to commit.
        await asyncio.wait({task}, timeout=0.25)
    with pytest.raises(AdminUserError, match="at least one active"):
        await asyncio.wait_for(task, 5)
    assert await AdminUser.filter(is_superuser=True, is_active=True).acount() == 1


async def test_nul_username_never_reaches_a_text_comparison(
    world: tuple[ASGIClient, Database],
) -> None:
    client, database = world
    # SQLite accepts NUL. A stored name containing it must still be unusable.
    user = await accounts().create_user("guest", PASSWORD)
    await database.aexecute(
        "UPDATE hinoki_admin_users SET username = ? WHERE username = ?",
        "a\x00b",
        user.username,
    )
    page = await client.get("/admin/login")
    csrf = token_of(page)
    reply = await client.post(
        "/admin/login",
        body=urlencode(
            {"username": "a\x00b", "password": PASSWORD, "csrf": csrf}
        ).encode(),
        headers={**FORM, "cookie": f"hinoki_csrf={csrf}"},
    )
    assert reply.status == 401
