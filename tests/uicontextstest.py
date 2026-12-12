"""The built-in components and their published contexts (contract 1).

Each built-in template is a component file ``assets/components/<Name>.html`` in
the page syntax, and ``hinoki.ui.contexts`` publishes the names it reads and
their kind (text, html block or flag). The legacy templates these components
replace (``tests/fixtures/legacy-components``, today's files) render the same
bytes from the same values, so nothing a page shows changes."""

from __future__ import annotations

from pathlib import Path

import pytest

from hinoki.ui import contexts
from hinoki.ui.templates import placeholders

LEGACY = Path(__file__).parent / "fixtures" / "legacy-components"


def test_every_legacy_name_maps_to_a_component() -> None:
    legacy = {path.stem for path in LEGACY.glob("*.html")}
    assert set(contexts.LEGACY) == legacy
    assert {contexts.LEGACY[name] for name in legacy} == set(contexts.SHAPES)
    assert contexts.CONTRACT == 1
    for name, component in contexts.LEGACY.items():
        assert contexts.SHAPES[component].legacy == name


@pytest.mark.parametrize("name", sorted(contexts.LEGACY))
def test_the_legacy_names_keep_the_placeholders_of_today(name: str) -> None:
    source = (LEGACY / f"{name}.html").read_text(encoding="utf-8")
    assert contexts.legacy_placeholders(name) == placeholders(source)


def test_the_four_in_tag_blocks_became_flags() -> None:
    flags = {
        (component, flag.name, flag.legacy)
        for component, shape in contexts.SHAPES.items()
        for flag in shape.flags
    }
    assert flags == {
        ("AdminNavItem", "is_current", "current"),
        ("AdminTab", "is_current", "current"),
        ("AdminFieldset", "is_open", "open"),
        ("AdminForm", "multipart", "enctype"),
    }
