"""An ``@site.action`` takes files as parameters marked with ``admin.File``."""

import re
from pathlib import Path
from typing import Annotated, Any

import pytest

from hinoki import Access, Hinoki, admin
from hinoki.admin.uploads import size_text
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.http import UploadedFile
from hinoki.schema import Schema
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET, Open

BOUNDARY = "hinokiboundary"
IMPORT = "/admin/users/import"
AVATAR = "/admin/users/avatar"

Csv = Annotated[UploadedFile, admin.File(max_bytes=2048, accept=(".csv", ".tsv"))]


class Options(Schema):
    note: str


def application(url: str, calls: list[Any], **site_options: Any) -> Hinoki:
    options = {"access": Access(auth=Open(), permissions=[]), **site_options}
    site = admin.Admin(secret=SECRET, **options)

    @site.page("/users", title="Users")
    async def users(page: admin.PageRequest[None]) -> admin.Page:
        return admin.Page(
            page.action_form(import_users, Options, submit="Import"),
            page.action_form(set_avatar, submit="Upload"),
        )

    @site.action("/users/import", form=Options)
    async def import_users(
        action: admin.ActionRequest[Options], file: Csv
    ) -> admin.Redirect:
        assert action.data is not None
        if action.data.note == "refuse":
            raise admin.FormError({"file": "No rows."})
        calls.append((action.data.note, file.filename, file.content))
        return admin.Redirect(to=action.admin_url("users"))

    @site.action("/users/avatar")
    async def set_avatar(
        action: admin.ActionRequest[None],
        picture: Annotated[UploadedFile, admin.File()] | None = None,
    ) -> admin.Redirect:
        calls.append(None if picture is None else picture.filename)
        return admin.Redirect(to=action.admin_url("users"))

    return Hinoki(include=[site], modules=[DatabaseModule(url)])


@pytest.fixture
async def database(tmp_path: Path) -> str:
    url = f"sqlite://{tmp_path / 'upload.sqlite3'}"
    opened = await Database.connect(url)
    opened.close()
    return url


def multipart(fields: dict[str, str], files: list[tuple[str, str, bytes]]) -> bytes:
    parts = [
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
        f"{value}\r\n".encode()
        for name, value in fields.items()
    ]
    parts += [
        f"--{BOUNDARY}\r\nContent-Disposition: form-data; "
        f'name="{name}"; filename="{filename}"\r\n'
        "Content-Type: text/csv\r\n\r\n".encode()
        + content
        + b"\r\n"
        for name, filename, content in files
    ]
    return b"".join(parts) + f"--{BOUNDARY}--\r\n".encode()


async def post(
    app: Hinoki,
    path: str,
    fields: dict[str, str] | None = None,
    files: list[tuple[str, str, bytes]] | None = None,
    *,
    token: str | None = None,
) -> Any:
    async with ASGIClient(app) as client:
        shown = await client.get("/admin/users")
        found = re.search(r'name="csrf" value="([^"]+)"', shown.raw.decode())
        assert found is not None
        sent = {"csrf": found[1] if token is None else token, **(fields or {})}
        return await client.post(
            path,
            body=multipart(sent, files or []),
            headers={
                "content-type": f"multipart/form-data; boundary={BOUNDARY}",
                "cookie": f"hinoki_csrf={found[1]}",
            },
        )


FORM = {"_form": "Import", "note": "first"}


async def test_the_page_shows_a_multipart_form(database: str) -> None:
    async with ASGIClient(application(database, [])) as client:
        html = (await client.get("/admin/users")).raw.decode()

    assert html.count('enctype="multipart/form-data"') == 2
    assert '<input type="file" accept=".csv,.tsv"' in html
    assert re.search(r'<input type="file" id="f-\d+-picture" name="picture">', html)


async def test_the_handler_receives_the_file_and_the_form(database: str) -> None:
    calls: list[Any] = []

    reply = await post(
        application(database, calls), IMPORT, FORM, [("file", "A.CSV", b"a,b\n")]
    )

    assert reply.status == 303, reply.raw
    assert calls == [("first", "A.CSV", b"a,b\n")]


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ([], "Choose a file."),
        ([("file", "", b"")], "Choose a file."),
        ([("file", "a.exe", b"x")], "Choose a file ending in .csv or .tsv."),
        ([("file", "a.csv.exe", b"x")], "Choose a file ending in .csv or .tsv."),
        ([("file", "a.csv", b"x" * 2049)], "The file is larger than 2 KiB."),
        ([("file", "a.csv", b"x"), ("file", "b.csv", b"y")], "Choose one file."),
        ([("other", "a.csv", b"x")], "Choose a file."),
    ],
)
async def test_a_refused_file_shows_the_form_again(
    database: str, files: list[tuple[str, str, bytes]], message: str
) -> None:
    calls: list[Any] = []

    reply = await post(application(database, calls), IMPORT, FORM, files)

    html = reply.raw.decode()
    assert reply.status == 422, html
    assert message in html
    assert "Choose the file again." in html
    assert 'enctype="multipart/form-data"' in html
    assert "first" in html
    assert calls == []


async def test_the_size_limit_is_inclusive(database: str) -> None:
    calls: list[Any] = []

    reply = await post(
        application(database, calls), IMPORT, FORM, [("file", "a.csv", b"x" * 2048)]
    )

    assert reply.status == 303, reply.raw
    assert len(calls) == 1


async def test_a_request_above_the_body_limit_is_413(database: str) -> None:
    calls: list[Any] = []

    reply = await post(
        application(database, calls),
        AVATAR,
        {},
        [("picture", "a.png", b"x" * (1024 * 1024 + 1))],
    )

    assert reply.status == 413, reply.raw
    assert calls == []


@pytest.mark.parametrize("token", ["", "forged"])
async def test_a_bad_csrf_token_never_reaches_the_handler(
    database: str, token: str
) -> None:
    calls: list[Any] = []

    reply = await post(
        application(database, calls),
        IMPORT,
        FORM,
        [("file", "a.csv", b"x")],
        token=token,
    )

    assert reply.status == 403
    assert calls == []


async def test_a_caller_without_the_permission_gets_404(database: str) -> None:
    calls: list[Any] = []
    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    @site.action("/users/secret", permission="users:change")
    async def secret(action: admin.ActionRequest[None], file: Csv) -> admin.Redirect:
        calls.append(file.filename)
        return admin.Redirect(to=action.admin_url())

    @site.page("/users", title="Users")
    async def users(page: admin.PageRequest[None]) -> admin.Page:
        return admin.Page(page.action_form(secret))

    app = Hinoki(include=[site], modules=[DatabaseModule(database)])
    async with ASGIClient(app) as client:
        html = (await client.get("/admin/users")).raw.decode()
        reply = await client.post(
            "/admin/users/secret",
            body=multipart({}, [("file", "a.csv", b"x")]),
            headers={"content-type": f"multipart/form-data; boundary={BOUNDARY}"},
        )

    assert 'type="file"' not in html
    assert reply.status == 404
    assert calls == []


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ([], None),
        ([("picture", "", b"")], None),
        ([("picture", "p.png", b"x")], "p.png"),
    ],
)
async def test_an_optional_file_may_be_left_out(
    database: str, files: list[tuple[str, str, bytes]], expected: str | None
) -> None:
    calls: list[Any] = []

    reply = await post(application(database, calls), AVATAR, {}, files)

    assert reply.status == 303, reply.raw
    assert calls == [expected]


async def test_an_urlencoded_post_still_works_without_a_file(database: str) -> None:
    calls: list[Any] = []
    async with ASGIClient(application(database, calls)) as client:
        shown = await client.get("/admin/users")
        found = re.search(r'name="csrf" value="([^"]+)"', shown.raw.decode())
        assert found is not None
        reply = await client.post(
            AVATAR,
            body=f"csrf={found[1]}".encode(),
            headers={
                "content-type": "application/x-www-form-urlencoded",
                "cookie": f"hinoki_csrf={found[1]}",
            },
        )

    assert reply.status == 303, reply.raw
    assert calls == [None]


async def test_a_form_error_on_the_file_shows_the_form_again(database: str) -> None:
    reply = await post(
        application(database, []),
        IMPORT,
        {"_form": "Import", "note": "refuse"},
        [("file", "a.csv", b"x")],
    )

    assert reply.status == 422, reply.raw
    assert "No rows." in reply.raw.decode()


async def test_without_the_form_marker_the_problem_is_plain(database: str) -> None:
    reply = await post(application(database, []), IMPORT, {"note": "x"})

    assert reply.status == 422
    assert "Choose a file." in reply.raw.decode()
    assert 'type="file"' not in reply.raw.decode()


async def test_an_action_without_files_does_not_read_multipart(
    database: str,
) -> None:
    """Even a valid token is not seen, so the post fails the CSRF check."""
    calls: list[Any] = []
    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    @site.action("/users/plain")
    async def plain(action: admin.ActionRequest[None]) -> admin.Redirect:
        calls.append(True)
        return admin.Redirect(to=action.admin_url())

    @site.page("/users", title="Users")
    async def users(page: admin.PageRequest[None]) -> admin.Page:
        return admin.Page(page.button("Go", plain))

    app = Hinoki(include=[site], modules=[DatabaseModule(database)])

    reply = await post(app, "/admin/users/plain")

    assert reply.status == 403, reply.raw
    assert calls == []


@pytest.mark.parametrize(
    "annotation",
    [
        UploadedFile,
        Annotated[str, admin.File()],
        Annotated[list[UploadedFile], admin.File()],
        Annotated[Annotated[UploadedFile, admin.File()], admin.File()],
    ],
)
def test_a_badly_declared_file_is_refused(annotation: Any) -> None:
    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    async def take(action: admin.ActionRequest[None], file: Any) -> admin.Redirect:
        raise AssertionError

    take.__annotations__["file"] = annotation

    with pytest.raises(RegistrationError, match="Annotated\\[UploadedFile"):
        site.action("/take")(take)


@pytest.mark.parametrize("name", ["csrf", "note", "return_to", "_form"])
def test_a_file_cannot_take_a_name_the_form_posts(name: str) -> None:
    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    namespace: dict[str, Any] = {"Csv": Csv}
    exec(f"async def take(action, {name}: Csv): pass", namespace)  # noqa: S102

    with pytest.raises(RegistrationError, match="does not already use"):
        site.action("/take", form=Options)(namespace["take"])


@pytest.mark.parametrize(
    "options",
    [
        {"max_bytes": 0},
        {"accept": ".csv"},
        {"accept": ("csv",)},
        {"accept": ('.c"sv',)},
    ],
)
def test_bad_limits_are_refused(options: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="File "):
        admin.File(**options)


async def test_action_form_without_a_schema_needs_a_file(database: str) -> None:
    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    @site.action("/users/plain")
    async def plain(action: admin.ActionRequest[None]) -> admin.Redirect:
        return admin.Redirect(to=action.admin_url())

    @site.page("/users", title="Users")
    async def users(page: admin.PageRequest[None]) -> admin.Page:
        with pytest.raises(TypeError, match="takes no form and no file"):
            page.action_form(plain)
        return admin.Page(admin.Text("checked"))

    app = Hinoki(include=[site], modules=[DatabaseModule(database)])
    async with ASGIClient(app) as client:
        reply = await client.get("/admin/users")

    assert "checked" in reply.raw.decode()


def test_a_custom_form_template_needs_the_enctype(
    database: str, tmp_path: Path
) -> None:
    components = tmp_path / "theme" / "components"
    components.mkdir(parents=True)
    (components / "form.html").write_text(
        '<form method="post" action="{{ action }}">'
        '<input type="hidden" name="csrf" value="{{ csrf }}">{{{ fields }}}</form>'
    )

    with pytest.raises(RegistrationError, match="enctype"):
        application(database, [], templates=tmp_path / "theme")


def test_a_file_cannot_be_the_first_parameter() -> None:
    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    async def take(file: Csv, action: Any = None) -> admin.Redirect:
        raise AssertionError

    with pytest.raises(RegistrationError, match="first parameter"):
        site.action("/take")(take)


async def test_an_unresolved_return_type_does_not_hide_the_file(
    database: str,
) -> None:
    calls: list[Any] = []
    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    async def take(action: Any, file: Any) -> Any:
        calls.append(file.filename)
        return admin.Redirect(to=action.admin_url())

    take.__annotations__ = {"file": "Csv", "return": "OnlyForTypeCheckers"}
    site.action("/users/take")(take)

    @site.page("/users", title="Users")
    async def users(page: admin.PageRequest[None]) -> admin.Page:
        return admin.Page(page.action_form(take))

    app = Hinoki(include=[site], modules=[DatabaseModule(database)])

    reply = await post(app, "/admin/users/take", {}, [("file", "a.csv", b"x")])

    assert reply.status == 303, reply.raw
    assert calls == ["a.csv"]


def test_an_unresolved_file_annotation_is_refused() -> None:
    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    async def take(action: Any, file: Any) -> Any:
        raise AssertionError

    take.__annotations__ = {"file": "Annotated[UploadedFile, Missing()]"}

    with pytest.raises(RegistrationError, match="cannot be resolved"):
        site.action("/take")(take)


def test_an_unresolved_annotation_that_names_no_file_is_ignored() -> None:
    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    async def take(action: Any, other: Any = None) -> Any:
        raise AssertionError

    take.__annotations__ = {"other": "OnlyForTypeCheckers"}
    site.action("/take")(take)

    assert site.actions["take"].files == ()


@pytest.mark.parametrize(
    ("size", "text"),
    [(500, "500 bytes"), (2048, "2 KiB"), (3 * 1024 * 1024, "3 MiB")],
)
def test_a_size_limit_reads_in_its_unit(size: int, text: str) -> None:
    assert size_text(size) == text
