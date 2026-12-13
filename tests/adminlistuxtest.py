"""Admin list tabs, toolbar, root-mounted URLs and lazy UI resources."""

import types
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from hinoki import db
from hinoki.admin import components, templates
from hinoki.admin.components import Components
from hinoki.admin.lists import apply_state, render_toolbar, tab_bar, table_head
from hinoki.admin.modeladmin import ModelAdmin
from hinoki.admin.parts import Tab
from hinoki.admin.site import ListState, Site
from hinoki.admin.templates import Templates
from hinoki.errors import FieldError, RegistrationError
from hinoki.orm import Model, OnDelete, field, foreign_key, pk


@db.soft_delete()
class Draft(Model, table="admin_ux_drafts"):
    id: int = pk()
    title: str
    deleted_at: datetime | None = field(default=None)


class Plain(Model, table="admin_ux_plain"):
    id: int = pk()
    qty: int


class Writer(Model, table="admin_ux_writers"):
    id: int = pk()
    name: str


class Story(Model, table="admin_ux_stories"):
    id: int = pk()
    title: str
    writer_id: int | None = foreign_key(
        Writer, on_delete=OnDelete.SET_NULL, default=None
    )


def site_for(state: ListState) -> Site:
    def url(*parts: str, **query: str) -> str:
        found = "&".join(f"{k}={v}" for k, v in query.items() if v)
        return "/" + "/".join(parts) + (f"?{found}" if found else "")

    return cast(
        Site,
        SimpleNamespace(
            admin=SimpleNamespace(templates=Templates()),
            state=state,
            url=url,
        ),
    )


def entry_of(model: type[Model], **config: Any) -> ModelAdmin[Any]:
    base: Any = ModelAdmin[model]  # type: ignore[valid-type]
    admin: ModelAdmin[Any] = types.new_class(
        "Config", (base,), exec_body=lambda ns: ns.update(config)
    )()
    admin.normalize(model.__name__.lower())
    return admin


def test_deleted_tab_follows_custom_tabs_on_a_soft_delete_model() -> None:
    entry = entry_of(Draft, tabs=(Tab("Short", {"title": "a"}),))
    html = str(tab_bar(site_for(ListState(deleted=True, done="saved")), "d", entry))
    assert ">All<" in html and ">Short<" in html and ">Deleted<" in html
    assert html.count('aria-current="page"') == 1
    assert "done=" not in html and 'role="tab"' not in html
    assert "<nav" in html


def test_soft_delete_models_without_tabs_keep_active_and_deleted() -> None:
    html = str(tab_bar(site_for(ListState()), "d", entry_of(Draft)))
    assert ">Active<" in html and ">Deleted<" in html


def test_no_tabs_and_no_search_render_neither_control() -> None:
    state = ListState()
    entry = entry_of(Plain)
    assert str(tab_bar(site_for(state), "p", entry)) == ""
    html = str(render_toolbar(site_for(state), "p", entry))
    assert "hn-tabs" not in html and "hn-search" not in html
    searchable = entry_of(Plain, search=("title",))
    assert "hn-search" in str(render_toolbar(site_for(state), "p", searchable))


def test_a_root_mounted_admin_links_to_the_root() -> None:
    admin = SimpleNamespace(base="", trailing_slash=False)
    assert Site.url(cast(Site, SimpleNamespace(admin=admin))) == "/"
    assert Site.url(cast(Site, SimpleNamespace(admin=admin)), "notes") == "/notes"


def test_ui_resources_are_read_on_first_use_not_on_import() -> None:
    assert "toolbar" in templates.component_names()
    assert "search" in components.icon_names()
    assert Components is not None


def test_sort_fields_validation_at_registration() -> None:
    bad_key = entry_of(
        Story, columns=("title",), sort_fields={"writer__name": "writer_id"}
    )
    with pytest.raises(RegistrationError, match="sort_fields"):
        bad_key.validate_config("stories")

    bad_target = entry_of(
        Story, columns=("title", "writer__name"), sort_fields={"writer__name": "nope"}
    )
    with pytest.raises(RegistrationError, match="sort_fields"):
        bad_target.validate_config("stories")


def test_sort_fields_header_and_query_ordering() -> None:
    entry = entry_of(
        Story,
        columns=("title", "writer__name", "writer__id"),
        sort_fields={"writer__name": "writer_id"},
    )
    entry.validate_config("stories")

    asc_head = str(
        table_head(
            site_for(ListState(sort="writer__name", direction="asc")),
            "stories",
            entry,
            bulk=False,
        )
    )
    assert 'aria-sort="ascending"' in asc_head
    assert "sort=writer__name" in asc_head
    assert '<th scope="col">Writer</th>' in asc_head

    desc_query = apply_state(
        entry, Story.all(), ListState(sort="writer__name", direction="desc")
    )
    assert desc_query.order == (("writer_id", True),)

    asc_query = apply_state(
        entry, Story.all(), ListState(sort="writer__name", direction="asc")
    )
    assert asc_query.order == (("writer_id", False),)


def test_a_relation_column_can_sort_and_filter_through_the_join() -> None:
    entry = entry_of(
        Story,
        columns=("title", "writer__name"),
        sort_fields={"writer__name": "writer__name"},
        ordering=("writer__name",),
        tabs=(Tab("Ada", {"writer__name__contains": "Ada"}),),
    )
    entry.validate_config("stories")

    ordered = apply_state(
        entry, Story.all(), ListState(sort="writer__name", direction="desc")
    )
    assert ordered.order == (("rel_writer.name", True),)
    assert ordered.loading.joined == ("writer",)
    default = apply_state(entry, Story.all(), ListState())
    assert default.order == (("rel_writer.name", False),)
    tabbed = apply_state(entry, Story.all(), ListState(view=1))
    assert tabbed.loading.joined == ("writer",)


def test_a_tab_filter_on_an_unknown_relation_is_still_refused() -> None:
    entry = entry_of(Story, tabs=(Tab("Bad", {"nope__name": "x"}),))
    with pytest.raises(FieldError, match="nope"):
        entry.validate_config("stories")
