"""CSV export building blocks: ``spreadsheet_text`` and ``StreamDownload``."""

from __future__ import annotations

import csv
import io
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from hinoki import Access, Hinoki
from hinoki.admin import (
    Admin,
    ModelAdmin,
    PageRequest,
    StreamDownload,
    spreadsheet_text,
)
from hinoki.admin.users import migrations_path
from hinoki.db import Database, DatabaseModule
from hinoki.orm import Model, field, migrator, soft_delete, use_database
from hinoki.testing import ASGIClient
from tests.adminactionstest import login_with_grants, text
from tests.adminpagestest import SECRET, Open
from tests.adminusersuitest import accounts

OPEN = Access(auth=Open(), permissions=[])


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("=1+1", "'=1+1"),
        ("+cmd", "'+cmd"),
        ("-1+2", "'-1+2"),
        ("@SUM(A1:A2)", "'@SUM(A1:A2)"),
        ("\tcmd", "'\tcmd"),
        ("\rcmd", "'\rcmd"),
        ("\ncmd", "'\ncmd"),
        (" +SUM(A1)", "' +SUM(A1)"),
        ("\n=1", "'\n=1"),
        ("\t@x", "'\t@x"),
        ("  \x00=1+1", "'  \x00=1+1"),
        ("\u200b=1+1", "'\u200b=1+1"),
        ("   hello", "   hello"),
        ("hello\nworld", "hello\nworld"),
        ("   ", "   "),
        ("'=1+1", "'=1+1"),
        ("\uff1d1+1", "'\uff1d1+1"),
        ("\uff0bcmd", "'\uff0bcmd"),
        ("\uff0d1", "'\uff0d1"),
        ("\uff20SUM(A1)", "'\uff20SUM(A1)"),
        ("hello", "hello"),
        ("a=b+c", "a=b+c"),
        ("", ""),
        (None, ""),
        (42, "42"),
    ],
)
def test_spreadsheet_text_escapes_formula_prefixes(raw: object, expected: str) -> None:
    assert spreadsheet_text(raw) == expected


def test_stream_download_validates_chunks_filename_and_media_type() -> None:
    async def gen() -> AsyncIterator[str]:
        yield "a,b\n"

    for bad_name in ("../evil.csv", "dir/file.csv", 'bad"name.csv', ""):
        with pytest.raises(ValueError, match="filename"):
            StreamDownload(gen(), bad_name)

    for bad_type in ("text/html", "application/javascript", "text/csv; foo=bar"):
        with pytest.raises(ValueError, match="media_type"):
            StreamDownload(gen(), "ok.csv", bad_type)

    with pytest.raises(TypeError, match="async iterable"):
        StreamDownload(["not", "async"], "ok.csv")  # type: ignore[arg-type]


async def test_custom_page_returning_stream_download_streams_large_set(
    tmp_path: Path,
) -> None:
    admin = Admin(access=OPEN, secret=SECRET)

    @admin.page("/export-rows", title="Export rows", atomic=False)
    async def export_rows(page: PageRequest[None]) -> StreamDownload:
        async def chunks() -> AsyncIterator[bytes | str]:
            yield "id,label\n"
            for batch_start in range(0, 2000, 200):
                yield "".join(
                    f"{i},{spreadsheet_text('=row' if i == 0 else f'row-{i}')}\n"
                    for i in range(batch_start, batch_start + 200)
                ).encode("utf-8")

        return StreamDownload(chunks(), "rows.csv", "text/csv; charset=utf-8")

    app = Hinoki(
        include=[admin],
        modules=[DatabaseModule(f"sqlite://{tmp_path / 'export.sqlite3'}")],
    )
    async with ASGIClient(app) as client:
        res = await client.get("/admin/export-rows")

    assert res.status == 200
    assert res.headers["content-type"] == "text/csv; charset=utf-8"
    assert res.headers["content-disposition"] == 'attachment; filename="rows.csv"'
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["x-frame-options"] == "SAMEORIGIN"
    lines = res.raw.decode("utf-8").splitlines()
    assert len(lines) == 2001
    assert lines[0] == "id,label"
    assert lines[1] == "0,'=row"
    assert lines[-1] == "1999,row-1999"


@soft_delete()
class ExportItem(Model, table="export_items"):
    id: int = field(primary_key=True, default=0)
    owner: str
    title: str
    secret_token: str = ""
    deleted_at: datetime | None = None


async def _seed_export_items() -> None:
    await ExportItem.acreate(id=1, owner="alice", title="=1+1", secret_token="S-1")  # noqa: S106
    await ExportItem.acreate(id=2, owner="alice", title="masked", secret_token="S-2")  # noqa: S106
    await ExportItem.acreate(id=3, owner="bob", title="bob-only", secret_token="S-3")  # noqa: S106
    soft_row = await ExportItem.acreate(
        id=4,
        owner="alice",
        title="soft-deleted",
        secret_token="S-4",  # noqa: S106
    )
    await soft_row.asoft_delete()
    for idx in range(5, 606):
        await ExportItem.acreate(
            id=idx,
            owner="alice",
            title=f"row-{idx}",
            secret_token=f"S-{idx}",
        )


async def test_model_export_csv_scope_secrets_escaping_permissions_and_chunks(
    tmp_path: Path,
) -> None:
    class ExportItemAdmin(ModelAdmin[ExportItem]):
        slug = "items"
        columns = ("id", "owner", "title", "secret_token")
        exclude = ("secret_token",)
        export = True

        def queryset(self, principal: Any) -> Any:
            if principal.user.username == "alice":
                return super().queryset(principal).filter(owner="alice")
            return super().queryset(principal)

        def display_for(self, principal: Any, row: ExportItem, column: str) -> Any:
            if column == "title" and row.title == "masked":
                return "[redacted]"
            return super().display_for(principal, row, column)

    class NoExportAdmin(ModelAdmin[ExportItem]):
        slug = "hidden-export"
        columns = ("id", "title")
        export = False

    site = Admin(users=accounts(), secret=SECRET)
    site.register(ExportItemAdmin)
    site.register(NoExportAdmin)
    url = f"sqlite://{tmp_path / 'model_export.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await migrator.apply(database, migrations_path(), namespace="admin")
    await database.aexecute(
        "CREATE TABLE export_items ("
        "id integer PRIMARY KEY, owner text NOT NULL, "
        "title text NOT NULL, secret_token text NOT NULL, deleted_at text)"
    )
    app = Hinoki(include=[site], modules=[DatabaseModule(url, max_size=2)])
    try:
        async with ASGIClient(app) as client:
            with use_database(database):
                await _seed_export_items()

                alice_headers = await login_with_grants(
                    client, site, "alice", [("items", "view")]
                )
                no_view_headers = await login_with_grants(
                    client, site, "outsider", [("hidden-export", "view")]
                )

            list_res = await client.get("/admin/items", headers=alice_headers)
            assert list_res.status == 200
            assert "/admin/items/export.csv" in text(list_res)

            no_exp_list = await client.get(
                "/admin/hidden-export", headers=no_view_headers
            )
            assert no_exp_list.status == 200
            assert "export.csv" not in text(no_exp_list)

            denied = await client.get(
                "/admin/items/export.csv", headers=no_view_headers
            )
            assert denied.status == 404
            disabled = await client.get(
                "/admin/hidden-export/export.csv", headers=no_view_headers
            )
            assert disabled.status == 404

            # Exported CSV: headers, escaping, display_for, active_scope, >500 rows
            res = await client.get("/admin/items/export.csv", headers=alice_headers)
            assert res.status == 200
            assert res.headers["content-type"] == "text/csv; charset=utf-8"
            assert (
                res.headers["content-disposition"] == 'attachment; filename="items.csv"'
            )
            assert res.headers["x-content-type-options"] == "nosniff"
            assert res.headers["x-frame-options"] == "SAMEORIGIN"

            body = res.raw.decode("utf-8")
            lines = body.splitlines()
            assert lines[0] == "id,owner,title"
            assert "secret_token" not in lines[0]
            assert "S-1" not in body
            assert "bob-only" not in body
            assert "soft-deleted" not in body
            assert lines[1] == "1,alice,'=1+1"
            assert lines[2] == "2,alice,[redacted]"
            assert lines[-1] == "605,alice,row-605"
            assert len(lines) == 604
    finally:
        database.close()


async def test_custom_page_stream_download_keeps_database_active(
    tmp_path: Path,
) -> None:
    admin = Admin(access=OPEN, secret=SECRET)

    @admin.page("/export-db", title="Export DB", atomic=False)
    async def export_db(page: PageRequest[None]) -> StreamDownload:
        async def chunks() -> AsyncIterator[bytes]:
            yield b"id,title\n"
            for row in await ExportItem.all().order_by("id"):
                yield f"{row.id},{spreadsheet_text(row.title)}\n".encode()

        return StreamDownload(chunks(), "db.csv", "text/csv; charset=utf-8")

    url = f"sqlite://{tmp_path / 'custom_stream_db.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await database.aexecute(
        "CREATE TABLE export_items ("
        "id integer PRIMARY KEY, owner text NOT NULL, "
        "title text NOT NULL, secret_token text NOT NULL, deleted_at text)"
    )
    app = Hinoki(include=[admin], modules=[DatabaseModule(url, max_size=2)])
    try:
        async with ASGIClient(app) as client:
            with use_database(database):
                await ExportItem.acreate(
                    id=1,
                    owner="alice",
                    title="=one",
                    secret_token="S-1",  # noqa: S106
                )
                await ExportItem.acreate(
                    id=2,
                    owner="bob",
                    title="two",
                    secret_token="S-2",  # noqa: S106
                )
            res = await client.get("/admin/export-db")
            assert res.status == 200
            lines = res.raw.decode("utf-8").splitlines()
            assert lines == ["id,title", "1,'=one", "2,two"]
    finally:
        database.close()


async def test_model_export_csv_escapes_leading_whitespace_and_control_formulas(
    tmp_path: Path,
) -> None:
    class ExportItemAdmin(ModelAdmin[ExportItem]):
        slug = "items"
        columns = ("id", "title")
        export = True

    site = Admin(users=accounts(), secret=SECRET)
    site.register(ExportItemAdmin)
    url = f"sqlite://{tmp_path / 'model_export_ws.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await migrator.apply(database, migrations_path(), namespace="admin")
    await database.aexecute(
        "CREATE TABLE export_items ("
        "id integer PRIMARY KEY, owner text NOT NULL, "
        "title text NOT NULL, secret_token text NOT NULL, deleted_at text)"
    )
    app = Hinoki(include=[site], modules=[DatabaseModule(url, max_size=2)])
    try:
        async with ASGIClient(app) as client:
            with use_database(database):
                for idx, title in enumerate(
                    (" +SUM(A1)", "\n=1", "\t@x", "   neutral"), start=1
                ):
                    await ExportItem.acreate(
                        id=idx,
                        owner="alice",
                        title=title,
                        secret_token="",
                    )
                headers = await login_with_grants(
                    client, site, "alice", [("items", "view")]
                )

            res = await client.get("/admin/items/export.csv", headers=headers)
            assert res.status == 200
            rows = list(csv.reader(io.StringIO(res.raw.decode("utf-8"))))
            assert rows == [
                ["id", "title"],
                ["1", "' +SUM(A1)"],
                ["2", "'\n=1"],
                ["3", "'\t@x"],
                ["4", "   neutral"],
            ]
    finally:
        database.close()
