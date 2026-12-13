"""``ui.Component`` and ``ui.Template``: loading, startup checks, discovery,
value rendering, slots and the URL check."""

from __future__ import annotations

import builtins
import dataclasses
import datetime
import enum
import importlib
import logging
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID

import pytest

from hinoki import Hinoki, Schema, http, ui
from hinoki.__main__ import main
from hinoki.errors import RegistrationError
from hinoki.scaffold import create
from hinoki.testing import ASGIClient
from hinoki.ui import components
from hinoki.ui.fragments import Fragments
from hinoki.ui.render import Context, render_blocks
from hinoki.ui.templates import Raw, TemplateError, Templates

ZONE = datetime.timezone(datetime.timedelta(hours=2))


class Mood(enum.Enum):
    HAPPY = "happy"


@dataclasses.dataclass(frozen=True)
class Progress(ui.Component):
    template = '<p class="progress">{{ label }} <b>{{ value }}</b></p>'
    label: str
    value: int


@dataclasses.dataclass(frozen=True)
class Card(ui.Component):
    template = (
        '<article class="card"><h3>{{ title }}</h3>'
        '<a href="{{ link }}">open</a>{{{ body }}}</article>'
    )
    title: str
    link: str
    body: ui.Block | tuple[ui.Block, ...]


@dataclasses.dataclass(frozen=True, slots=True)
class Values(ui.Component):
    template = (
        "<dl>{{ text }}|{{ number }}|{{ ratio }}|{{ money }}|{{ flag }}|"
        "{{ day }}|{{ moment }}|{{ ident }}|{{ mood }}|{{ maybe }}</dl>"
    )
    text: str
    number: int
    ratio: float
    money: Decimal
    flag: bool
    day: datetime.date
    moment: datetime.datetime
    ident: UUID
    mood: Mood
    maybe: str | None = None


class Base(ui.Component):
    """An abstract base: no template, never loaded."""

    __slots__ = ()


@dataclasses.dataclass(frozen=True)
class Nest(ui.Component):
    template = "<div>{{{ inner }}}</div>"
    inner: Sequence[ui.Block] = ()


@pytest.fixture(scope="module")
def templates() -> Templates:
    return Templates()


def render(templates: Templates, *blocks: object) -> str:
    ctx = Context(
        templates=templates, fragments=Fragments(templates, ZONE), owner="test"
    )
    return str(render_blocks(ctx, blocks))


@pytest.fixture
def define(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Writes and imports a module of components; it is forgotten afterwards,
    so its classes are no longer module-level for other tests."""
    monkeypatch.syspath_prepend(str(tmp_path))
    names: list[str] = []

    def write(name: str, source: str) -> ModuleType:
        (tmp_path / f"{name}.py").write_text(source, encoding="utf-8")
        names.append(name)
        importlib.invalidate_caches()
        return importlib.import_module(name)

    yield write
    for name in names:
        sys.modules.pop(name, None)


HEAD = "import dataclasses\nfrom pathlib import Path\nfrom hinoki import ui\n\n"


def component(body: str, *, slots: bool = False) -> str:
    decorator = "@dataclasses.dataclass(frozen=True, slots=True)\n" if slots else ""
    return HEAD + decorator + body


# -- rendering ------------------------------------------------------------------


def test_values_are_escaped_and_rendered_by_type(templates: Templates) -> None:
    found = render(
        templates,
        Values(
            text="<b>&",
            number=3,
            ratio=1.5,
            money=Decimal("2.50"),
            flag=True,
            day=datetime.date(2026, 1, 2),
            moment=datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.UTC),
            ident=UUID(int=1),
            mood=Mood.HAPPY,
        ),
    )
    assert found == (
        "<dl>&lt;b&gt;&amp;|3|1.5|2.50|true|2026-01-02|2026-01-01 14:00|"
        "00000000-0000-0000-0000-000000000001|happy|</dl>"
    )


def test_a_class_template_branches_on_typed_values(templates: Templates) -> None:
    class Status(ui.Component):
        template = (
            "{% if ready %}<strong>{{ label }}</strong>"
            "{% else %}<em>{{ label }}</em>{% endif %}"
        )
        ready: bool
        label: str

    assert render(templates, Status(ready=True, label="<done>")) == (
        "<strong>&lt;done&gt;</strong>"
    )
    assert render(templates, Status(ready=False, label="<wait>")) == (
        "<em>&lt;wait&gt;</em>"
    )


class StatusLine(Schema):
    label: str


def test_a_class_template_iterates_over_schema_records(templates: Templates) -> None:
    class StatusList(ui.Component):
        template = (
            "<ul>{% for line in lines %}<li>{{ line.label }}</li>"
            "{% empty %}<li>No results</li>{% endfor %}</ul>"
        )
        lines: tuple[StatusLine, ...]

    assert (
        render(templates, StatusList(lines=(StatusLine(label="<one>"),)))
        == "<ul><li>&lt;one&gt;</li></ul>"
    )
    assert render(templates, StatusList(lines=())) == "<ul><li>No results</li></ul>"


def test_a_class_template_places_a_block_with_double_braces(
    templates: Templates,
) -> None:
    class Aside(ui.Component):
        template = "<aside>{{ body }}</aside>"
        body: ui.Block

    assert render(templates, Aside(body=ui.Text("<data>"))) == (
        '<aside><p class="hn-page-text">&lt;data&gt;</p></aside>'
    )


def test_a_typed_block_in_an_attribute_is_refused_when_loaded() -> None:
    class InvalidBlock(ui.Component):
        template = '<p title="{{ body }}">{% if body %}Body{% endif %}</p>'
        body: ui.Block

    with pytest.raises(TemplateError, match=r"body.*block.*outside text"):
        components.loaded(InvalidBlock)


def test_raw_and_markup_in_values_are_escaped(templates: Templates) -> None:
    found = render(
        templates, Progress(label=Raw("<img src=x onerror=alert(1)>"), value=1)
    )
    assert "&lt;img src=x onerror=alert(1)&gt;" in found
    assert "<img" not in found


def test_a_slot_holds_blocks_and_components(templates: Templates) -> None:
    card = Card(
        title="Usage",
        link="/users/1",
        body=(
            ui.Text("a <b>"),
            Progress(label="Quota", value=40),
            ui.Table(("A",), [(Progress(label="x", value=1),)]),
        ),
    )
    found = render(templates, ui.Section("S", card))
    assert '<a href="/users/1">open</a>' in found
    assert '<p class="hn-page-text">a &lt;b&gt;</p>' in found
    assert found.count('<p class="progress">') == 2
    assert '<td><p class="progress">x <b>1</b></p></td>' in found
    assert (
        render(templates, Card(title="T", link="/", body=ui.Text("one"))).count("one")
        == 1
    )


def test_a_component_in_a_cell_and_in_details(templates: Templates) -> None:
    found = render(
        templates,
        ui.Details({"Quota": Progress(label="q", value=5)}),
        ui.Table(("P",), [(Progress(label="r", value=6),)]),
    )
    assert '<dd><p class="progress">q <b>5</b></p></dd>' in found
    assert '<td><p class="progress">r <b>6</b></p></td>' in found


@pytest.mark.parametrize(
    "address",
    [
        "javascript:alert(1)",
        " JaVaScRiPt:x",
        "java\tscript:x",
        "data:text/html,x",
        "vbscript:x",
    ],
)
def test_an_unsafe_url_becomes_about_invalid_and_is_logged_without_it(
    templates: Templates, address: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="hinoki.ui"):
        found = render(templates, Card(title="T", link=address, body=()))
    assert '<a href="about:invalid">' in found
    assert "Card.link" in caplog.text
    assert "script" not in caplog.text.lower().replace("javascript", "")
    assert address.strip() not in caplog.text


@pytest.mark.parametrize("address", ["/users/1", "https://e.x", "mailto:a@b", "?q=a:b"])
def test_a_safe_url_is_kept_and_escaped(templates: Templates, address: str) -> None:
    found = render(templates, Card(title="T", link=address + '"<', body=()))
    assert "about:invalid" not in found
    assert "&quot;&lt;" in found


def test_a_value_after_a_fixed_start_is_only_escaped(templates: Templates) -> None:
    @dataclasses.dataclass(frozen=True)
    class UserLink(ui.Component):
        template = '<a href="/u/{{ id }}">user</a>'
        id: str

    found = render(templates, UserLink(id='"><script>'))
    assert found == '<a href="/u/&quot;&gt;&lt;script&gt;">user</a>'


def test_an_svg_link_is_checked(templates: Templates) -> None:
    @dataclasses.dataclass(frozen=True)
    class Icon(ui.Component):
        template = '<svg><a xlink:href="{{ u }}"><text>x</text></a></svg>'
        u: str

    assert 'xlink:href="about:invalid"' in render(templates, Icon(u="javascript:x"))


def test_a_comment_value_cannot_close_the_comment(templates: Templates) -> None:
    @dataclasses.dataclass(frozen=True)
    class Note(ui.Component):
        template = "<!-- {{ x }} --><p>ok</p>"
        x: str

    assert render(templates, Note(x="-->")) == "<!-- --&gt; --><p>ok</p>"


def test_a_value_of_the_wrong_type_names_the_field_not_the_value(
    templates: Templates,
) -> None:
    with pytest.raises(
        TemplateError, match=r"Progress\.value must be int, not str"
    ) as e:
        render(templates, Progress(label="x", value="secret-3"))  # type: ignore[arg-type]
    assert "secret" not in str(e.value)
    with pytest.raises(TemplateError, match="must be int, not bool"):
        render(templates, Progress(label="x", value=True))
    with pytest.raises(TemplateError, match="must hold ui blocks"):
        render(templates, Card(title="x", link="/", body="text"))  # type: ignore[arg-type]
    with pytest.raises(TemplateError, match="must be str"):
        render(templates, Progress(label=None, value=1))  # type: ignore[arg-type]


def test_components_nest_at_most_sixteen_levels(templates: Templates) -> None:
    def chain(levels: int) -> ui.Block:
        block: ui.Block = ui.Text("leaf")
        for _ in range(levels):
            block = Nest(inner=(block,))
        return block

    assert "leaf" in render(templates, chain(16))
    with pytest.raises(TemplateError, match="more than 16 levels"):
        render(templates, chain(17))


def test_an_abstract_base_cannot_render(templates: Templates) -> None:
    with pytest.raises(TemplateError, match="no template"):
        render(templates, Base())


def test_a_slot_refuses_the_admin_blocks(templates: Templates) -> None:
    from hinoki.admin.pages import ActionButton  # noqa: PLC0415 - one test

    with pytest.raises(TypeError, match="ActionButton is not a block"):
        render(templates, Card(title="T", link="/", body=ActionButton("Go", "go")))


# -- loading and checks ---------------------------------------------------------


def test_a_component_is_loaded_once_per_class(
    monkeypatch: pytest.MonkeyPatch, templates: Templates
) -> None:
    calls: list[type] = []
    original = components.load

    def counted(cls: type) -> components.Loaded:
        calls.append(cls)
        return original(cls)

    monkeypatch.setattr(components, "load", counted)

    @dataclasses.dataclass(frozen=True)
    class Late(ui.Component):
        template = "<i>{{ x }}</i>"
        x: str

    start = threading.Barrier(8)
    results: list[str] = []

    def one() -> None:
        start.wait()
        results.append(render(templates, Late(x="v")))

    threads = [threading.Thread(target=one) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == ["<i>v</i>"] * 8
    assert calls == [Late]


def local_refusal(build: Callable[[], type]) -> str:
    cls = build()
    with pytest.raises(TemplateError) as found:
        components.loaded(cls)
    return str(found.value)


@pytest.mark.parametrize(
    ("template", "message"),
    [
        ('<a href="{{ x }}{{ x }}">', "more than one value"),
        ('<a href="{{ x }}&#58;alert(1)">', "character reference"),
        ("<a href={{ x }}>", "quote the attribute"),
        ("<a title=x{{ x }}>", "quote the attribute"),
        ("<{{ x }}>", "tag or attribute name"),
        ("<a {{ x }}>", "tag or attribute name"),
        ("</a {{ x }}>", "tag or attribute name"),
        ('<div onclick="{{ x }}"></div>', "event handler attribute is refused"),
        ('<div onclick="go()">{{ x }}</div>', "event handler attribute is refused"),
        ("<script>{{ x }}</script>", "<script> element is refused"),
        ("<style>{{ x }}</style>", "<style> element is refused"),
        ("<link rel=stylesheet href=/x.css>{{ x }}", "document-level"),
        ('<p style="{{ x }}"></p>', "style"),
        ('<p style="color:red">{{ x }}</p>', "style attribute is refused"),
        ('<img srcset="{{ x }}">', "srcset"),
        ('<iframe srcdoc="{{ x }}"></iframe>', "not read as html"),
        ('<meta http-equiv=refresh content="{{ x }}">', "document-level"),
        ('<base href="{{ x }}">', "document-level"),
        ('<object data="{{ x }}"></object>', "embedding"),
        ("<form method=post>{{ x }}</form>", "read-only"),
        ('<button form="f" formaction="/x">{{ x }}</button>', "form attribute"),
        ("<textarea>{{ x }}</textarea>", "not read as html"),
        ("<TITLE>{{ x }}</TITLE>", "not read as html"),
        ("<svg><![CDATA[{{ x }}]]></svg>", "CDATA"),
        ("<p>{{ x }}", None),
    ],
)
def test_a_placement_escaping_cannot_protect_is_refused(
    template: str, message: str | None
) -> None:
    def build() -> type:
        @dataclasses.dataclass(frozen=True)
        class Bad(ui.Component):
            x: str

        Bad.template = template
        return Bad

    if message is None:  # an open element is fine
        components.loaded(build())
        return
    found = local_refusal(build)
    assert message in found
    assert "Bad" in found
    assert "line 1, column" in found


@pytest.mark.parametrize(
    ("annotation", "template", "message"),
    [
        ("str", "{{{ x }}}", "is a slot, but x is not a ui.Block"),
        ("ui.Block", "{{ x }}", "holds blocks"),
        ("ui.Block", '<a title="{{{ x }}}">', "must stand in text"),
        ("str", "{{ missing }}{{ x }}", "{{ missing }} names no field"),
        ("str", "<p></p>", "field 'x' has no placeholder"),
        ("dict[str, str]", "{{ x }}", "templates have no logic"),
        ("Any", "{{ x }}", "templates have no logic"),
        ("list[str]", "{{ x }}", "templates have no logic"),
        ("int | str | list[int]", "{{ x }}", "templates have no logic"),
        ("str", "{{ x.name }}", "does not open a placeholder"),
    ],
)
def test_fields_and_placeholders_must_match(
    define: Any, annotation: str, template: str, message: str
) -> None:
    module = define(
        "fieldcheck",
        HEAD
        + "from typing import Any\n\n"
        + "def build():\n"
        + "    @dataclasses.dataclass(frozen=True)\n"
        + "    class Bad(ui.Component):\n"
        + f"        template = {template!r}\n"
        + f"        x: {annotation}\n"
        + "    return Bad\n",
    )
    with pytest.raises(TemplateError) as found:
        components.loaded(module.build())
    assert message in str(found.value)


def test_template_must_be_a_class_attribute_and_text() -> None:
    @dataclasses.dataclass(frozen=True)
    class Annotated(ui.Component):
        template: str = "<p>{{ x }}</p>"  # type: ignore[misc]
        x: str = ""

    assert "assign it without an annotation" in local_refusal(lambda: Annotated)

    @dataclasses.dataclass(frozen=True)
    class Number(ui.Component):
        template = 3  # type: ignore[assignment]

    assert "must be a str or a ui.Template" in local_refusal(lambda: Number)

    class Plain(ui.Component):  # no decorator: a Schema component
        template = "<p></p>"

    assert components.loaded(Plain).fields == ()
    assert Plain.__hinoki_kind__ == "schema"


def test_template_file_needs_an_absolute_path_and_reads_nothing() -> None:
    with pytest.raises(ValueError, match="absolute path"):
        ui.Template.file("relative.html")
    found = ui.Template.file("/nowhere/card.html")
    assert found.path == Path("/nowhere/card.html")
    assert "card.html" in repr(found)
    with pytest.raises(TypeError):
        ui.Template(b"<p></p>")  # type: ignore[arg-type]


def test_a_file_template_is_read_when_loaded(
    tmp_path: Path, templates: Templates
) -> None:
    (tmp_path / "card.html").write_text("<p>\n  <i>{{ x }}</i></p>", encoding="utf-8")

    @dataclasses.dataclass(frozen=True)
    class FromFile(ui.Component):
        template = ui.Template.file(tmp_path / "card.html")
        x: str

    assert render(templates, FromFile(x="<")) == "<p>\n  <i>&lt;</i></p>"


def test_a_relative_template_is_read_from_the_declaring_module(
    define: Any, tmp_path: Path, templates: Templates
) -> None:
    module = define(
        "relativecomponent",
        HEAD
        + "class Relative(ui.Component):\n"
        + "    template = 'parts/card.html'\n"
        + "    x: str\n",
    )
    folder = tmp_path / "parts"
    folder.mkdir()
    (folder / "card.html").write_text("<p>{{ x }}</p>", encoding="utf-8")
    assert render(templates, module.Relative(x="<")) == "<p>&lt;</p>"


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (None, "cannot read it"),
        (b"a" * (64 * 1024 + 1), "at most 65536 bytes"),
        (b"\xff\xfe", "not valid UTF-8"),
        (b'<p>\n <b onclick="x">{{ x }}</b></p>', ":2:"),
    ],
)
def test_a_bad_template_file_is_named_with_its_path(
    tmp_path: Path, content: bytes | None, message: str
) -> None:
    path = tmp_path / "bad.html"
    if content is not None:
        path.write_bytes(content)

    @dataclasses.dataclass(frozen=True)
    class FromFile(ui.Component):
        template = ui.Template.file(path)
        x: str

    found = local_refusal(lambda: FromFile)
    assert str(path) in found
    assert message in found


# -- discovery at startup -------------------------------------------------------

BROKEN = component(
    "@dataclasses.dataclass(frozen=True)\n"
    "class Broken(ui.Component):\n"
    "    template = '<p>\\n  <a href={{ u }}>x</a></p>'\n"
    "    u: str\n"
)


def test_startup_refuses_a_bad_module_level_component(define: Any) -> None:
    define("brokencomponents", BROKEN)
    with pytest.raises(RegistrationError) as found:
        Hinoki().asgi()
    message = str(found.value)
    assert "brokencomponents.Broken" in message
    assert "line 2, column 11" in message
    assert isinstance(found.value.__cause__, TemplateError)


def test_startup_names_the_file_and_position(define: Any, tmp_path: Path) -> None:
    (tmp_path / "row.html").write_text('<tr>\n<td style="">{{ x }}</td></tr>')
    define(
        "filecomponents",
        component(
            "@dataclasses.dataclass(frozen=True)\n"
            "class Row(ui.Component):\n"
            "    template = ui.Template.file(Path(__file__).parent / 'row.html')\n"
            "    x: str\n"
        ),
    )
    with pytest.raises(RegistrationError, match=r"filecomponents\.Row: .*row\.html:2:"):
        Hinoki().prepare()


def test_startup_loads_a_module_level_class_without_a_decorator(
    define: Any,
) -> None:
    module = define(
        "plaincomponents",
        HEAD + "class Plain(ui.Component):\n    template = '<p></p>'\n",
    )
    Hinoki().prepare()
    assert module.Plain.__hinoki_kind__ == "schema"
    assert components.LOADED_ATTR in module.Plain.__dict__


def test_startup_skips_bases_local_classes_and_replaced_classes(
    define: Any, templates: Templates
) -> None:
    module = define(
        "skippedcomponents",
        component(
            "class Base(ui.Component):\n"
            "    __slots__ = ()\n\n"
            "@dataclasses.dataclass(frozen=True, slots=True)\n"
            "class Slotted(Base):\n"
            "    template = '<b>{{ x }}</b>'\n"
            "    x: str\n\n"
            "def broken():\n"
            "    @dataclasses.dataclass(frozen=True)\n"
            "    class Inner(ui.Component):\n"
            "        template = '<a href={{ u }}>'\n"
            "        u: str\n"
            "    return Inner\n"
        ),
    )
    inner = module.broken()  # alive, broken, but not module-level
    leftovers = [
        cls
        for cls in components.subclasses(ui.Component)
        if cls.__qualname__ == "Slotted" and cls is not module.Slotted
    ]
    assert leftovers  # slots=True left the undecorated class behind
    app = Hinoki()
    app.prepare()  # neither stops startup
    assert module.Slotted in components.startup_components()
    assert module.Base not in components.startup_components()
    assert inner not in components.startup_components()
    assert components.LOADED_ATTR in module.Slotted.__dict__
    with pytest.raises(TemplateError, match="quote the attribute"):
        render(templates, inner(u="/"))
    assert render(templates, module.Slotted("<")) == "<b>&lt;</b>"


def test_a_reloaded_module_is_loaded_again(define: Any, tmp_path: Path) -> None:
    (tmp_path / "tag.html").write_text("<i>{{ x }}</i>")
    source = component(
        "@dataclasses.dataclass(frozen=True)\n"
        "class Tag(ui.Component):\n"
        "    template = ui.Template.file(Path(__file__).parent / 'tag.html')\n"
        "    x: str\n"
    )
    module = define("reloadcomponents", source)
    Hinoki().prepare()
    first = module.Tag
    (tmp_path / "tag.html").write_text('<i onclick="x">{{ x }}</i>')
    Hinoki().prepare()  # loaded once: the edit is not seen without a reload
    reloaded = importlib.reload(module)
    assert reloaded.Tag is not first
    with pytest.raises(RegistrationError, match=r"reloadcomponents\.Tag"):
        Hinoki().prepare()


def test_defining_a_file_component_reads_nothing(
    define: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "quiet.html").write_text("<i>{{ x }}</i>")
    reads: list[object] = []
    real_open = builtins.open

    def spy_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if str(file).endswith(".html"):
            reads.append(file)
        return real_open(file, *args, **kwargs)

    def spy_bytes(self: Path) -> bytes:
        reads.append(self)
        raise AssertionError("read at import")

    monkeypatch.setattr(builtins, "open", spy_open)
    monkeypatch.setattr(Path, "read_bytes", spy_bytes)
    monkeypatch.setattr(Path, "read_text", spy_bytes)
    define(
        "quietcomponents",
        component(
            "@dataclasses.dataclass(frozen=True)\n"
            "class Quiet(ui.Component):\n"
            "    template = ui.Template.file(Path(__file__).parent / 'quiet.html')\n"
            "    x: str\n"
        ),
    )
    assert reads == []


# -- hinoki.toml ----------------------------------------------------------------


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    # Another test file may have imported its own ``sample`` package: forget it
    # before and after, so ``sample.main`` is this project's.
    forget_sample()
    root = create("sample", tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.syspath_prepend(str(root))
    yield root
    forget_sample()


def forget_sample() -> None:
    for module in [m for m in sys.modules if m.split(".")[0] == "sample"]:
        del sys.modules[module]


def declare_components(project: Path, source: str) -> None:
    (project / "sample" / "widgets.py").write_text(source, encoding="utf-8")
    manifest = project / "hinoki.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8")
        + '\n[[apps]]\nname = "blog"\ncomponents = "sample.widgets"\n',
        encoding="utf-8",
    )


GOOD = component(
    "@dataclasses.dataclass(frozen=True)\n"
    "class Hello(ui.Component):\n"
    "    template = '<b>{{ name }}</b>'\n"
    "    name: str\n"
)


def test_an_explicit_class_template_conflicts_with_an_app_file(project: Path) -> None:
    declare_components(project, GOOD)
    manifest = project / "hinoki.toml"
    with manifest.open("a", encoding="utf-8") as file:
        file.write('\n[ui]\ntemplates = "templates"\n')
    template = project / "templates" / "components" / "Hello.html"
    template.parent.mkdir(parents=True)
    template.write_text("<em>{{ name }}</em>", encoding="utf-8")
    app: Hinoki = importlib.import_module("sample.main").app
    app.include(ui.PageRenderer())

    with pytest.raises(
        RegistrationError,
        match=r"sample.widgets.Hello.*Hello.html.*two template sources",
    ):
        app.prepare()


def test_app_file_and_class_names_cannot_differ_only_in_case(project: Path) -> None:
    declare_components(project, GOOD)
    manifest = project / "hinoki.toml"
    with manifest.open("a", encoding="utf-8") as file:
        file.write('\n[ui]\ntemplates = "templates"\n')
    template = project / "templates" / "components" / "HELLO.html"
    template.parent.mkdir(parents=True)
    template.write_text("<em>{{ name }}</em>", encoding="utf-8")
    app: Hinoki = importlib.import_module("sample.main").app
    app.include(ui.PageRenderer())

    with pytest.raises(
        RegistrationError,
        match=r"sample.widgets.Hello.*HELLO.html.*differ only in case",
    ):
        app.prepare()


def test_a_default_app_file_checks_class_block_fields_at_startup(project: Path) -> None:
    declare_components(
        project,
        HEAD + "class Banner(ui.Component):\n    body: ui.Block\n",
    )
    manifest = project / "hinoki.toml"
    with manifest.open("a", encoding="utf-8") as file:
        file.write('\n[ui]\ntemplates = "templates"\n')
    template = project / "templates" / "components" / "Banner.html"
    template.parent.mkdir(parents=True)
    template.write_text('<p title="{{ body }}">Banner</p>', encoding="utf-8")
    app: Hinoki = importlib.import_module("sample.main").app
    app.include(ui.PageRenderer())

    with pytest.raises(
        RegistrationError, match=r"Banner.html.*body.*block.*outside text"
    ):
        app.prepare()


def test_an_apps_components_module_is_imported_and_checked_at_startup(
    project: Path,
) -> None:
    declare_components(project, GOOD)
    app = importlib.import_module("sample.main").app

    assert "sample.widgets" not in sys.modules  # nothing at import
    app.prepare()
    widgets = sys.modules["sample.widgets"]
    assert components.LOADED_ATTR in widgets.Hello.__dict__


def test_a_bad_component_in_an_apps_module_stops_startup_and_check(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declare_components(project, BROKEN.replace("brokencomponents", ""))
    app = importlib.import_module("sample.main").app

    with pytest.raises(RegistrationError, match=r"sample\.widgets\.Broken: .*line 2"):
        app.asgi()
    capsys.readouterr()
    assert main(["check"]) == 2
    assert "sample.widgets.Broken" in capsys.readouterr().err


def test_check_passes_good_components(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declare_components(project, GOOD)
    assert main(["check"]) != 2
    assert "error:" not in capsys.readouterr().err


def test_an_unimportable_components_module_is_named(project: Path) -> None:
    manifest = project / "hinoki.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8")
        + '\n[[apps]]\nname = "blog"\ncomponents = "sample.nowhere"\n',
        encoding="utf-8",
    )
    app = importlib.import_module("sample.main").app

    with pytest.raises(RegistrationError, match="components of app 'blog'"):
        app.prepare()


@pytest.mark.parametrize("bad", ["3", '"not a module"', '"a:b"'])
def test_a_components_key_must_be_a_dotted_module(project: Path, bad: str) -> None:
    from hinoki.project import ProjectError, load_manifest  # noqa: PLC0415

    manifest = project / "hinoki.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8")
        + f'\n[[apps]]\nname = "blog"\ncomponents = {bad}\n',
        encoding="utf-8",
    )
    with pytest.raises(ProjectError, match="components must be a dotted module"):
        load_manifest(manifest)


# -- pages ----------------------------------------------------------------------


async def test_a_ui_page_renders_components_and_a_bad_one_is_a_500() -> None:
    pages = ui.PageRenderer()

    @dataclasses.dataclass(frozen=True)
    class Bad(ui.Component):
        template = "<a href={{ u }}>"
        u: str

    @http.get("/good", renderers=[pages])
    async def good() -> ui.Page:
        return ui.Page(
            ui.Section("Usage", Progress(label="Quota", value=40)),
            ui.Table(("Who", "Quota"), [("ann", Progress(label="q", value=1))]),
            Card(
                title="C",
                link="javascript:x",
                body=ui.Details({"k": Progress(label="d", value=2)}),
            ),
            title="Components",
        )

    @http.get("/bad", renderers=[pages])
    async def bad() -> ui.Page:
        return ui.Page(Bad(u="/"), title="Bad")

    app = Hinoki(include=[pages, good, bad])
    async with ASGIClient(app, strict_errors=False) as client:
        found = await client.get("/good")
        broken = await client.get("/bad")
    assert found.status == 200
    assert found.body.count('<p class="progress">') == 3
    assert '<a href="about:invalid">open</a>' in found.body
    assert broken.status == 500


def test_a_ui_page_accepts_components_in_cells_but_not_admin_blocks() -> None:
    from hinoki.admin.pages import ActionButton  # noqa: PLC0415 - one test

    ui.Page(ui.Table(("P",), [(Progress(label="x", value=1),)]), title="ok")
    with pytest.raises(TypeError, match="ActionButton in a cell"):
        ui.Page(ui.Table(("P",), [(ActionButton("Go", "go"),)]), title="no")
