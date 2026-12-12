"""Builders for UI fragments (badges, tables, pagination, ...).

Each function renders one of the base components in ``assets/components`` and
returns ``Raw`` HTML. Everything that comes from application data goes through
the template engine's escaping; icon names and tones are checked against fixed
lists so they can never carry markup.
"""

from __future__ import annotations

import datetime
import re
from collections.abc import Sequence
from datetime import tzinfo
from typing import Any, Final

from hinoki.ui.parts import SAFE_HREF, TONES, Avatar, Badge, Stat, Tone
from hinoki.ui.templates import Raw, Templates, escape

CELL_LIMIT = 80
WINDOW = 2
UTC_ZONE = datetime.UTC


ICON_NAMES: Final = frozenset(
    (
        "arrow-down-up",
        "bold",
        "bookmark",
        "chevron-down",
        "chevron-left",
        "chevron-right",
        "circle-alert",
        "circle-check",
        "clock",
        "ellipsis",
        "external-link",
        "eye",
        "file-text",
        "folder",
        "funnel",
        "house",
        "image",
        "info",
        "italic",
        "layers",
        "link",
        "list",
        "log-out",
        "moon",
        "pencil",
        "plus",
        "save",
        "search",
        "settings",
        "shield-check",
        "sun",
        "tag",
        "trash-2",
        "user",
        "users",
        "x",
    )
)
"""The icons of the built-in sprite (``assets/icons.svg``), kept here so that
checking a name reads no file."""


def icon_names() -> frozenset[str]:
    """The built-in icon names."""
    return ICON_NAMES


def icon_name(name: str, fallback: str = "file-text") -> str:
    return name if name in icon_names() else fallback


LOGO_PATH = re.compile(r"/(?!/)[^\s\"'\\]*")


def logo_fragment(logo: str) -> Raw:
    """The brand mark: a built-in icon name or a same-origin image path."""
    if not logo:
        logo = "bookmark"
    if logo in icon_names():
        return Raw(
            f'<svg class="hn-icon" aria-hidden="true"><use href="#i-{logo}"/></svg>'
        )
    if LOGO_PATH.fullmatch(logo):
        return Raw(f'<img class="hn-logo-img" src="{escape(logo)}" alt="">')
    raise ValueError(
        "logo must be a built-in icon name or a path starting with a single '/' "
        f"(the admin's CSP only allows same-origin images), got {logo!r}"
    )


def tone_name(tone: str) -> str:
    return str(tone) if tone in TONES else "neutral"


def initials(name: str) -> str:
    words = [w for w in re.split(r"\s+", name.strip()) if w]
    return "".join(w[0] for w in words[:2]).upper() or "?"


class Fragments:
    """UI fragments rendered with one set of templates (an admin's, or a page
    renderer's), in one timezone."""

    def __init__(self, templates: Templates, timezone: tzinfo = UTC_ZONE) -> None:
        self.t = templates
        self.timezone = timezone

    def badge(self, badge: Badge) -> Raw:
        return self.t.render(
            "badge",
            label=badge.label,
            tone=tone_name(badge.tone),
            icon=icon_name(badge.icon, "circle-check"),
        )

    def avatar(self, name: str, *, show_name: bool = True) -> Raw:
        label = Raw(f"<span>{escape(name)}</span>") if show_name else Raw("")
        return self.t.render("avatar", initials=initials(name), name=label)

    def notice(self, kind: str, message: str) -> Raw:
        tone = {"error": "danger", "ok": "ok"}.get(kind, "accent")
        icon = {"error": "circle-alert", "ok": "circle-check"}.get(kind, "info")
        role = "alert" if kind == "error" else "status"
        return self.t.render("notice", tone=tone, icon=icon, role=role, message=message)

    def toned_notice(self, tone: Tone, message: str) -> Raw:
        """A notice in one of the ``Tone`` colours."""
        icon = {Tone.OK: "circle-check", Tone.WARN: "circle-alert"}.get(tone, "info")
        if tone is Tone.DANGER:
            icon = "circle-alert"
        role = "alert" if tone is Tone.DANGER else "status"
        return self.t.render(
            "notice", tone=tone.value, icon=icon, role=role, message=message
        )

    def cell(self, value: Any) -> Raw:
        """A table cell's content for a value."""
        if isinstance(value, Badge):
            return self.badge(value)
        if isinstance(value, Avatar):
            return self.avatar(value.name)
        if isinstance(value, Raw):
            return value
        return escape(plain_text(value, self.timezone))

    def nav_item(
        self, href: str, label: str, icon: str, count: int | None, current: bool
    ) -> Raw:
        badge = (
            Raw(f'<span class="hn-count">{count}</span>')
            if count is not None
            else Raw("")
        )
        mark = Raw(' aria-current="page"') if current else Raw("")
        return self.t.render(
            "navitem",
            href=href,
            label=label,
            icon=icon_name(icon),
            count=badge,
            current=mark,
        )

    def stat(self, stat: Stat) -> Raw:
        card = self.t.render(
            "statcard",
            label=stat.label,
            value=stat.value,
            icon=icon_name(stat.icon),
            tone=tone_name(stat.tone),
            spark=sparkline(stat.series),
        )
        if not SAFE_HREF.fullmatch(stat.href):
            return card
        rel = "" if stat.href.startswith("/") else ' rel="noopener noreferrer"'
        return Raw(f'<a class="hn-statlink" href="{escape(stat.href)}"{rel}>{card}</a>')

    def panel(self, ident: str, title: str, body: Raw, tools: Raw = Raw("")) -> Raw:  # noqa: B008
        return self.t.render("card", ident=ident, title=title, tools=tools, body=body)

    def pagination(self, urls: Sequence[tuple[str, str, bool]], summary: str) -> Raw:
        """``urls`` are ``(href, label, current)``; an empty href is a disabled link."""
        links = []
        for href, label, current in urls:
            mark = ' aria-current="page"' if current else ""
            if href:
                links.append(
                    f'<a class="hn-page" href="{escape(href)}"{mark}>{label}</a>'
                )
            else:
                gap = " hn-gap" if label == "…" else ""
                links.append(
                    f'<span class="hn-page{gap}" aria-disabled="true">{label}</span>'
                )
        return self.t.render("pagination", summary=summary, pages=Raw("".join(links)))


def plain_text(value: Any, timezone: tzinfo = UTC_ZONE) -> str:
    """Display text for a value (long text is cut)."""
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, datetime.datetime):
        moment = value.replace(tzinfo=datetime.UTC) if value.tzinfo is None else value
        return moment.astimezone(timezone).strftime("%Y-%m-%d %H:%M")
    text = str(value)
    return text if len(text) <= CELL_LIMIT else text[: CELL_LIMIT - 1] + "…"


def sparkline(series: Sequence[float]) -> Raw:
    """A small line chart for numbers (oldest first); nothing for fewer than two."""
    points = [float(v) for v in series][-40:]
    if len(points) < 2:  # noqa: PLR2004 - a line needs two points
        return Raw("")
    low, high = min(points), max(points)
    span = (high - low) or 1.0
    step = 112 / (len(points) - 1)
    coords = [(i * step, 36 - (v - low) / span * 32) for i, v in enumerate(points)]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    area = f"0,40 {line} 112,40"
    return Raw(
        '<svg class="hn-spark" viewBox="0 0 112 40" role="img" aria-label="Trend" '
        'preserveAspectRatio="none">'
        f'<polygon points="{area}" fill="currentColor" fill-opacity=".12"/>'
        f'<polyline points="{line}" fill="none" stroke="currentColor" stroke-width="2" '
        'stroke-linejoin="round" stroke-linecap="round" '
        'vector-effect="non-scaling-stroke"/></svg>'
    )


def page_window(page: int, pages: int) -> list[int | None]:
    """Page numbers to show: first, last, the neighbours of ``page``, with ``None``
    standing for a gap."""
    wanted = {1, pages, *range(max(1, page - WINDOW), min(pages, page + WINDOW) + 1)}
    shown: list[int | None] = []
    last = 0
    for number in sorted(wanted):
        if number - last > 1:
            shown.append(None)
        shown.append(number)
        last = number
    return shown
