"""``ui.Component`` and ``ui.Link`` blocks on admin pages."""

from __future__ import annotations

import dataclasses
from pathlib import Path

from hinoki import Access, Hinoki, ui
from hinoki.admin import (
    ActionButton,
    Admin,
    Details,
    Link,
    Page,
    PageRequest,
    Section,
    Table,
)
from hinoki.admin.site import CSP
from hinoki.auth import BaseAuth, Caller
from hinoki.db import DatabaseModule
from hinoki.testing import ASGIClient

SECRET = "s" * 40


class Open(BaseAuth[str]):
    async def authenticate(self, credentials: object) -> Caller[str]:
        return Caller(id="ops", user="ops", permissions=frozenset({"*"}))


@dataclasses.dataclass(frozen=True)
class Meter(ui.Component):
    template = '<span class="meter">{{ label }}: <b>{{ value }}</b>%</span>'
    label: str
    value: int


@dataclasses.dataclass(frozen=True)
class Panel(ui.Component):
    template = '<div class="panel"><a href="{{ link }}">more</a>{{{ body }}}</div>'
    link: str
    body: tuple[ui.Block, ...] = ()


def site_with(*blocks: ui.Block) -> Admin:
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    @site.page("/usage", title="Usage")
    async def usage(page: PageRequest[None]) -> Page:
        return Page(*blocks)

    return site


async def fetch(tmp_path: Path, *blocks: ui.Block) -> tuple[int, str, str | None]:
    app = Hinoki(
        include=[site_with(*blocks)],
        modules=[DatabaseModule(f"sqlite://{tmp_path / 'admin.sqlite3'}")],
    )
    async with ASGIClient(app, strict_errors=False) as client:
        reply = await client.get("/admin/usage")
    return reply.status, str(reply.body), reply.headers.get("content-security-policy")


async def test_a_component_in_a_section_a_cell_and_details(tmp_path: Path) -> None:
    status, body, policy = await fetch(
        tmp_path,
        Section(
            "Quota <x>",
            Meter(label="Disk <b>", value=40),
            Table(("User", "Quota"), [("ann", Meter(label="q", value=1))]),
            Details({"Mail": Meter(label="m", value=2)}),
        ),
    )
    assert status == 200
    assert '<span class="meter">Disk &lt;b&gt;: <b>40</b>%</span>' in body
    assert '<td><span class="meter">q: <b>1</b>%</span></td>' in body
    assert '<dd><span class="meter">m: <b>2</b>%</span></dd>' in body
    assert policy == CSP  # the admin's policy is unchanged


async def test_a_link_is_a_block_and_an_unsafe_one_is_text(tmp_path: Path) -> None:
    status, body, _ = await fetch(
        tmp_path,
        Link("Docs", "/docs"),
        Section("More", Link("Bad <i>", "javascript:alert(1)")),
    )
    assert status == 200
    assert (
        '<p class="hn-page-link"><a class="hn-rowlink" href="/docs">Docs</a></p>'
        in body
    )
    assert '<p class="hn-page-link">Bad &lt;i&gt;</p>' in body
    assert "javascript:" not in body


async def test_a_slot_renders_blocks_and_checks_the_url(tmp_path: Path) -> None:
    status, body, _ = await fetch(
        tmp_path,
        Panel(link="javascript:x", body=(ui.Text("inside"), Meter(label="n", value=3))),
    )
    assert status == 200
    assert '<a href="about:invalid">more</a>' in body
    assert '<p class="hn-page-text">inside</p>' in body


async def test_an_action_button_in_a_slot_is_refused(tmp_path: Path) -> None:
    status, _, _ = await fetch(
        tmp_path, Panel(link="/", body=(ActionButton("Go", "go"),))
    )
    assert status == 500


def test_a_ui_page_takes_a_link_as_a_block_and_in_a_cell() -> None:
    page = ui.Page(
        ui.Link("Home", "/"), ui.Table(("L",), [(ui.Link("x", "/x"),)]), title="T"
    )
    assert isinstance(page.blocks[0], ui.Block)
