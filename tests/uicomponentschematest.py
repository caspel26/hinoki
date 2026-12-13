"""``ui.Component`` is a ``Schema``: keyword-only, frozen and validated when it
is built, prepared on first use or at startup. A class decorated with
``@dataclasses.dataclass(frozen=True)`` keeps the legacy dataclass path."""

from __future__ import annotations

import abc
import dataclasses
import datetime
import importlib
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from hinoki import Hinoki, Schema, ui
from hinoki.errors import RegistrationError, ValidationError
from hinoki.ui.fragments import Fragments
from hinoki.ui.render import Context, render_blocks
from hinoki.ui.templates import Templates


class Meter(ui.Component):
    template = '<span class="meter">{{ label }}: <b>{{ value }}</b>%</span>'
    label: str
    value: int


class Tagged(Meter):
    template = '<span class="meter">{{ label }} {{ value }}{{ unit }}</span>'
    unit: str = "%"


@dataclasses.dataclass(frozen=True)
class Legacy(ui.Component):
    template = "<i>{{ label }} {{ value }}</i>"
    label: str
    value: int


@dataclasses.dataclass(frozen=True, slots=True)
class LegacySlots(ui.Component):
    template = "<i>{{ label }} {{ value }}</i>"
    label: str
    value: int = 0


@pytest.fixture
def define(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Writes and imports a module; it is forgotten afterwards."""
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


@pytest.fixture(scope="module")
def templates() -> Templates:
    return Templates()


def render(templates: Templates, *blocks: object) -> str:
    ctx = Context(
        templates=templates,
        fragments=Fragments(templates, datetime.UTC),
        owner="test",
    )
    return str(render_blocks(ctx, blocks))


# -- the Schema form --------------------------------------------------------------


def test_a_component_is_a_keyword_only_schema_block() -> None:
    meter = Meter(label="Used", value=40)
    assert isinstance(meter, Schema)
    assert isinstance(meter, ui.Block)
    assert meter == Meter(label="Used", value=40)
    assert repr(meter) == "Meter(label='Used', value=40)"
    assert Meter.__hinoki_kind__ == "schema"


def test_positional_construction_is_refused() -> None:
    with pytest.raises(TypeError, match="takes 1 positional argument"):
        Meter("Used", 40)  # type: ignore[call-arg]


def test_a_wrong_value_is_a_validation_error_with_its_path() -> None:
    with pytest.raises(ValidationError) as found:
        Meter(label="Used", value="forty")  # type: ignore[arg-type]
    assert [detail.path for detail in found.value.details] == ["value"]


def test_a_component_is_frozen() -> None:
    meter = Meter(label="Used", value=40)
    with pytest.raises(dataclasses.FrozenInstanceError):
        meter.value = 3  # type: ignore[misc]


def test_a_component_reads_json_like_a_schema() -> None:
    assert Meter.validate({"label": "Used", "value": 2}) == Meter(label="Used", value=2)


def test_a_subclass_adds_fields_with_defaults() -> None:
    tagged = Tagged(label="Used", value=1)
    assert tagged.unit == "%"
    assert Tagged.__hinoki_kind__ == "schema"


def test_a_schema_component_renders(templates: Templates) -> None:
    assert render(templates, Meter(label="<a>", value=4)) == (
        '<span class="meter">&lt;a&gt;: <b>4</b>%</span>'
    )


def test_fields_prepares_the_class_first() -> None:
    class Late(ui.Component):
        template = "<i>{{ x }}</i>"
        x: str

    assert [field.name for field in ui.fields(Late)] == ["x"]
    assert Late.__hinoki_kind__ == "schema"


def test_a_class_is_prepared_once_by_concurrent_first_uses() -> None:
    class Racy(ui.Component):
        template = "<i>{{ x }}</i>"
        x: str

    start = threading.Barrier(8)
    built: list[Any] = []

    def one() -> None:
        start.wait()
        built.append(Racy(x="v"))

    threads = [threading.Thread(target=one) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert built == [Racy(x="v")] * 8


def test_the_first_build_of_a_subclass_prepares_its_unused_base() -> None:
    class Base(ui.Component):
        template = "<i>{{ x }}</i>"
        x: str

    class Child(Base):
        template = "<i>{{ x }} {{ y }}</i>"
        y: int = 0

    assert Child(x="v").y == 0
    assert Base.__hinoki_kind__ == "schema"
    assert Base(x="w") == Base(x="w")
    with pytest.raises(ValidationError):
        Base(x=1)  # type: ignore[arg-type]


def test_a_component_with_its_own_new_is_prepared_before_it() -> None:
    seen: list[dict[str, object]] = []

    class Counted(ui.Component):
        template = "<i>{{ x }}</i>"
        x: str

        def __new__(cls, **values: object) -> Any:
            seen.append(values)
            return super().__new__(cls)

    assert Counted(x="a").x == "a"
    assert Counted(x="b").x == "b"
    assert seen == [{"x": "a"}, {"x": "b"}]
    assert Counted.__hinoki_kind__ == "schema"


def test_a_subclass_of_a_built_base_is_prepared_on_its_first_build() -> None:
    class Base(ui.Component):
        template = "<i>{{ x }}</i>"
        x: str

    class Early(Base):
        template = "<i>{{ x }} {{ y }}</i>"
        y: int

    assert Base(x="a").x == "a"

    class Late(Base):
        template = "<i>{{ x }} {{ z }}</i>"
        z: int

    for child, extra in ((Early, "y"), (Late, "z")):
        with pytest.raises(ValidationError) as found:
            child(x="a", **{extra: "no"})  # type: ignore[arg-type]
        assert [detail.path for detail in found.value.details] == [extra]
        assert getattr(child(x="a", **{extra: 2}), extra) == 2
    assert Base(x="b").x == "b"


def test_a_decorated_component_builds_positionally_before_it_is_prepared() -> None:
    @dataclasses.dataclass(frozen=True)
    class Late(ui.Component):
        template = "<i>{{ x }}</i>"
        x: str

    assert Late("a").x == "a"  # type: ignore[call-arg]
    assert [field.name for field in ui.fields(Late)] == ["x"]
    assert Late.__hinoki_kind__ == "legacy"


def test_startup_prepares_every_module_level_component() -> None:
    Hinoki().prepare()
    assert Meter.__hinoki_kind__ == "schema"
    assert Legacy.__hinoki_kind__ == "legacy"


def test_a_bad_field_type_stops_startup_naming_the_class(define: Any) -> None:
    define(
        "badschemacomponents",
        "from hinoki import ui\n\n"
        "class Odd(ui.Component):\n"
        "    template = '<i>{{ x }}</i>'\n"
        "    x: complex\n",
    )
    with pytest.raises(RegistrationError, match=r"badschemacomponents\.Odd"):
        Hinoki().prepare()


# -- the legacy dataclass form ----------------------------------------------------


def test_a_decorated_component_keeps_positional_construction(
    templates: Templates,
) -> None:
    legacy = Legacy("a", 1)  # type: ignore[call-arg]
    assert Legacy.__hinoki_kind__ == "legacy"
    assert legacy == Legacy(label="a", value=1)
    with pytest.raises(dataclasses.FrozenInstanceError):
        legacy.value = 2  # type: ignore[misc]
    assert render(templates, legacy) == "<i>a 1</i>"


def test_a_decorated_component_with_slots_and_defaults() -> None:
    assert LegacySlots("a") == LegacySlots(label="a", value=0)  # type: ignore[call-arg]
    assert LegacySlots.__hinoki_kind__ == "legacy"


def test_a_decorated_component_has_no_schema_methods() -> None:
    message = (
        "Legacy is a dataclass component (it is decorated); remove "
        "@dataclasses.dataclass to use it as a Schema"
    )
    with pytest.raises(TypeError) as found:
        Legacy.validate({"label": "a", "value": 1})
    assert str(found.value) == message
    with pytest.raises(TypeError, match="is a dataclass component"):
        Legacy(label="a", value=1).dump()


# -- loud breaks ------------------------------------------------------------------


def test_a_non_frozen_decorator_is_refused_at_import() -> None:
    with pytest.raises(
        TypeError, match="cannot inherit non-frozen dataclass from a frozen one"
    ):

        @dataclasses.dataclass
        class Mutable(ui.Component):  # type: ignore[misc]
            label: str


def test_abc_is_refused_at_import() -> None:
    with pytest.raises(TypeError, match="metaclass conflict"):

        class Abstract(ui.Component, abc.ABC):  # type: ignore[metaclass]
            label: str


def test_a_tuple_field_takes_a_tuple_not_a_list() -> None:
    class Tags(ui.Component):
        template = "<i>{{ tags }}</i>"
        tags: tuple[str, ...]

    assert Tags(tags=("a",)).tags == ("a",)
    with pytest.raises(ValidationError) as found:
        Tags(tags=["a"])  # type: ignore[arg-type]
    assert [detail.path for detail in found.value.details] == ["tags"]


def test_a_field_named_like_a_schema_method_is_refused_with_its_message() -> None:
    class Dumped(ui.Component):
        template = "<i>{{ dump }}</i>"
        dump: str  # type: ignore[assignment]

    with pytest.raises(RegistrationError, match=r"Dumped\.dump: field name conflicts"):
        Dumped(dump="a")

    class Checked(ui.Component):
        template = "<i>{{ validate }}</i>"
        validate: str  # type: ignore[assignment]

    assert Checked(validate="a").validate == "a"
