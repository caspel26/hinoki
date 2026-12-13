"""Application component overrides and static template accessibility checks."""

from pathlib import Path

import pytest

from hinoki import db
from hinoki.admin import Admin, ModelAdmin
from hinoki.admin.forms import FormField, render_field
from hinoki.admin.lists import table_head
from hinoki.admin.site import Site
from hinoki.admin.templates import UI, Raw, TemplateError, Templates
from hinoki.auth import Caller
from hinoki.http.request import Request
from hinoki.orm import Model, pk
from hinoki.settings import Secret

BUILT_IN = UI / "components"


def override(root: Path, name: str, source: str) -> Path:
    (root / "components").mkdir(exist_ok=True)
    (root / "components" / f"{name}.html").write_text(source, encoding="utf-8")
    return root


def test_an_override_that_keeps_its_placeholders_is_accepted(tmp_path: Path) -> None:
    source = (BUILT_IN / "form.html").read_text(encoding="utf-8")
    templates = Templates(override(tmp_path, "form", source + "<!-- mine -->"))
    assert "<!-- mine -->" in templates.sources["form"]


def test_an_override_may_drop_a_placeholder_that_is_not_csrf(tmp_path: Path) -> None:
    source = '<form method="post"><input name="csrf" value="{{ csrf }}"></form>'
    assert "csrf" in Templates(override(tmp_path, "confirm", source)).sources["confirm"]


@pytest.mark.parametrize("name", ["form", "table", "confirm", "auth"])
def test_an_override_without_the_csrf_token_is_refused(
    tmp_path: Path, name: str
) -> None:
    with pytest.raises(TemplateError, match=f"{name}.*csrf"):
        Templates(override(tmp_path, name, "<form method='post'></form>"))


def test_an_override_with_a_placeholder_the_component_never_gets(
    tmp_path: Path,
) -> None:
    source = (BUILT_IN / "form.html").read_text(encoding="utf-8")
    with pytest.raises(TemplateError, match=r"form.*no_such_value"):
        Templates(override(tmp_path, "form", source + "{{ no_such_value }}"))


def test_a_plain_placeholder_cannot_become_raw(tmp_path: Path) -> None:
    source = (BUILT_IN / "form.html").read_text(encoding="utf-8")
    with pytest.raises(TemplateError, match=r"form.*csrf"):
        Templates(override(tmp_path, "form", source + "{{{ csrf }}}"))


def test_a_file_that_names_no_component_is_refused(tmp_path: Path) -> None:
    with pytest.raises(TemplateError, match="tabel"):
        Templates(override(tmp_path, "tabel", "<table></table>"))


def test_the_admin_refuses_a_bad_override_when_it_is_created(tmp_path: Path) -> None:
    override(tmp_path, "form", "<form method='post'></form>")
    with pytest.raises(TemplateError, match="csrf"):
        Admin(templates=str(tmp_path), site="Checks")


def test_form_controls_link_labels_errors_and_autocomplete_notes() -> None:
    templates = Templates()
    fk_field = FormField(
        name="author_id",
        label="Author",
        kind="uuid",
        required=True,
        nullable=False,
        has_default=False,
        max_length=None,
        python_type=str,
        references=None,
        select=True,
        note="Showing up to 200 matches; narrow with ?q_author_id=text.",
    )
    rendered = str(
        render_field(
            templates,
            fk_field,
            value="1",
            error="choose one of the options shown",
            options=[("1", "Ada"), ("2", "Rae")],
        )
    )
    assert '<label for="f-author_id">Author</label>' in rendered
    assert 'id="f-author_id"' in rendered
    assert 'aria-invalid="true"' in rendered
    assert 'aria-describedby="e-author_id h-author_id"' in rendered
    assert 'id="e-author_id"' in rendered
    assert 'id="h-author_id"' in rendered
    assert "?q_author_id=text" in rendered


def test_search_components_label_their_inputs() -> None:
    templates = Templates()
    topbar = str(
        templates.render(
            "topbar",
            crumbs=Raw("<strong>Posts</strong>"),
            search_action="/admin/search",
            query="",
            actions=Raw(""),
        )
    )
    assert 'for="hn-gq"' in topbar
    assert 'id="hn-gq"' in topbar
    search = str(
        templates.render(
            "search",
            action="/admin/posts",
            hidden=Raw(""),
            query="",
            placeholder="Search posts",
        )
    )
    assert 'for="hn-q"' in search
    assert 'id="hn-q"' in search


@pytest.mark.parametrize(
    ("direction", "expected"),
    [("asc", "ascending"), ("desc", "descending")],
)
def test_sortable_table_headers_set_aria_sort_and_select_all_label(
    direction: str, expected: str
) -> None:
    @db.table("a11y_items")
    class Item(Model):
        id: int = pk()
        title: str
        slug: str

    admin = Admin(site="A11y", secret=Secret("s" * 40))

    @admin.admin(Item)
    class ItemAdmin(ModelAdmin[Item]):
        slug = "items"
        columns = ("title", "slug")

    entry = admin.models["items"]
    request = Request(
        method="GET",
        path="/admin/items",
        scheme="http",
        host="localhost",
        client=("127.0.0.1", 0),
        headers={},
        query={"sort": ["title"], "dir": [direction]},
        body=b"",
        path_params={},
        user=None,
        request_id="r1",
    )
    site = Site(
        admin,
        request,
        Caller(id="1", user=None, permissions=frozenset({"*"})),
    )
    head = str(table_head(site, "items", entry, bulk=True))
    assert 'data-hn-select-all aria-label="Select all rows"' in head
    assert f'<th scope="col" aria-sort="{expected}"><a href=' in head
    assert '<th scope="col"><a href=' in head


def test_confirm_template_renders_csrf_submit_and_cancel_controls() -> None:
    templates = Templates()
    html = str(
        templates.render(
            "confirm",
            action="/admin/posts/bulk",
            csrf="tok-123",
            hidden=Raw('<input type="hidden" name="ids" value="1">'),
            message="Publish the selected posts?",
            button_class="hn-btn hn-primary",
            button_label="Publish",
            cancel="/admin/posts",
        )
    )
    assert 'method="post"' in html
    assert 'name="csrf" value="tok-123"' in html
    assert '<button class="hn-btn hn-primary" type="submit">Publish</button>' in html
    assert '<a class="hn-btn" href="/admin/posts">Cancel</a>' in html
