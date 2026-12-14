"""Small value types shown in blocks: badges, avatars, stat cards and links."""

from __future__ import annotations

import dataclasses
import enum
import re
from collections.abc import Mapping

from hinoki.ui.blocks import EMPTY_ATTRS, Block, validate_attrs, validate_css_class


class Tone(enum.StrEnum):
    """The color role of a badge, stat or event."""

    NEUTRAL = "neutral"
    ACCENT = "accent"
    OK = "ok"
    WARN = "warn"
    DANGER = "danger"
    INFO = "info"


TONES = tuple(tone.value for tone in Tone)
# A link that is rendered: a same-site path, http(s), mailto or tel address.
SAFE_HREF = re.compile(
    r"(?:(?:/(?![/\\])|https?://)[^\x00-\x20\x7f]*|(?:mailto:|tel:)[^\x00-\x20\x7f]+)"
)


@dataclasses.dataclass(frozen=True, slots=True)
class Badge:
    """A status pill. ``icon`` is a Lucide icon name; ``tone`` one of ``TONES``."""

    label: str
    tone: Tone | str = Tone.NEUTRAL
    icon: str = "circle-check"


@dataclasses.dataclass(frozen=True, slots=True)
class Avatar:
    """A person: initials in a circle plus the name."""

    name: str


@dataclasses.dataclass(frozen=True, slots=True)
class Stat:
    """A dashboard card. ``series`` (optional numbers, oldest first) draws a
    sparkline; without data there is no chart. With ``href`` (a same-site path or
    an ``http(s)`` address) the whole card is a link."""

    label: str
    value: int | str
    icon: str = "file-text"
    tone: Tone | str = Tone.ACCENT
    series: tuple[float, ...] = ()
    href: str = ""


@dataclasses.dataclass(frozen=True, slots=True)
class Link(Block):
    """A link: a block of its own on a page or in a section, a table cell or a
    detail value, or an extra admin sidebar link (``icon`` is used there). An
    address that is not a same-site path, ``http(s)``, ``mailto:`` or ``tel:``
    is shown as text."""

    label: str
    href: str
    icon: str = "settings"
    css_class: str = dataclasses.field(default="", kw_only=True)
    attrs: Mapping[str, str] = dataclasses.field(default=EMPTY_ATTRS, kw_only=True)

    def __post_init__(self) -> None:
        object.__setattr__(self, "css_class", validate_css_class(self.css_class))
        object.__setattr__(self, "attrs", validate_attrs(self.attrs))
