"""Admin themes: a theme is a set of design tokens plus two layout choices.

Every component template and ``assets/base.css`` use only ``--hn-*`` custom
properties, so a theme restyles the whole admin by defining the tokens below
for a light and a dark scheme (plus optional extra CSS). ``edit`` chooses where
the edit form opens: ``"drawer"`` (beside the list) or ``"page"``.
A theme whose ``default_mode`` is ``"dark"`` is dark unless the user switches.

Built in, four deliberately different *styles*, each with a complete light and
dark scheme (the user's system preference decides, and the toggle overrides it):

* ``studio`` (default): sidebar navigation, cards, soft violet, rounded, the
  edit form opens in a drawer beside the list.
* ``console``: no sidebar, a horizontal navigation bar, a dense monospaced grid
  with sticky headers, square corners, neon-cyan accent (dark) / teal (light).
* ``paper``: a quiet text index on the left and one centred reading column, serif
  type, the list as a document index of rows, terracotta accent, edit on a page.
* ``bento``: a dark icon rail (a bottom tab bar on phones), records as a grid of
  cards, hard ink outlines with offset shadows, solid colour stat tiles, bold
  type and a yellow accent; the edit form is a page.

``layout`` (``"sidebar"``, ``"topbar"``, ``"index"``, ``"rail"``) and ``list_style``
(``"table"``, ``"rows"``, ``"cards"``) choose the structure; the tokens choose the look.
To make your own, build a ``Theme`` and pass it as ``Admin(theme=...)``.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from pathlib import Path

from hinoki import core

LAYOUTS = {"sidebar", "topbar", "index", "rail"}
LIST_STYLES = {"table", "rows", "cards"}
COLOR_TOKENS = (
    "bg", "surface", "surface-2", "sidebar-bg", "topbar-bg", "text", "muted", "line",
    "line-strong", "hover", "accent", "accent-hover", "accent-ink", "accent-text",
    "accent-soft", "accent-soft-ink", "ok-bg", "ok-ink", "warn-bg", "warn-ink",
    "danger", "danger-on", "danger-bg", "danger-ink", "focus", "avatar-bg",
    "avatar-ink", "shadow",
)  # fmt: skip
FIXED_TOKENS = (
    "font", "font-size", "radius", "radius-sm", "radius-lg", "nav-pad", "cell-pad",
    "h1", "sidebar-w", "drawer-w",
)  # fmt: skip
SERIF_FONT = 'Charter, "Iowan Old Style", Georgia, "Times New Roman", serif'
MONO_FONT = 'ui-monospace, "JetBrains Mono", "SF Mono", Menlo, Consolas, "Liberation Mono", monospace'
SYSTEM_FONT = (
    'system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", sans-serif'
)


@dataclasses.dataclass(frozen=True, slots=True)
class ThemeDirectory:
    """One directory theme of a chain: its name, its root, its checked
    ``assets/`` files, the static manifest that answers for them and their
    bytes, read when the theme loaded."""

    name: str
    root: Path
    asset_names: tuple[str, ...] = ()
    manifest: core.StaticManifest | None = dataclasses.field(
        default=None, compare=False, repr=False
    )
    files: Mapping[str, bytes] = dataclasses.field(
        default_factory=dict, compare=False, repr=False
    )


@dataclasses.dataclass(frozen=True, slots=True)
class Theme:
    name: str
    label: str
    edit: str  # "drawer" or "page"
    light: Mapping[str, str]
    dark: Mapping[str, str]
    fixed: Mapping[str, str]
    default_mode: str = "light"
    extra_css: str = ""
    layout: str = "sidebar"  # "sidebar", "topbar", "index" or "rail" (see base.css)
    list_style: str = "table"  # "table", "rows" or "cards"

    base_styles: bool = True
    root: Path | None = None
    asset_names: tuple[str, ...] = ()
    chain: tuple[ThemeDirectory, ...] = ()  # the directory themes, this one first

    @classmethod
    def load(cls, path: str | Path) -> Theme:
        """Read a directory theme's manifest and validate its local files."""
        from hinoki.ui.theme_directory import load_directory  # noqa: PLC0415 - directory loader uses Theme

        return load_directory(Path(path))

    def check(self) -> None:
        """Fail at configuration time, not on a half-styled page."""
        if self.base_styles:
            for scheme, tokens in (("light", self.light), ("dark", self.dark)):
                missing = [t for t in COLOR_TOKENS if t not in tokens]
                if missing:
                    raise ValueError(f"theme {self.name!r}: {scheme} lacks {missing}")
            missing = [t for t in FIXED_TOKENS if t not in self.fixed]
            if missing:
                raise ValueError(f"theme {self.name!r}: fixed tokens lack {missing}")
        if self.edit not in {"drawer", "page"} or self.default_mode not in {
            "light",
            "dark",
        }:
            raise ValueError(f"theme {self.name!r}: bad edit or default_mode")
        if self.layout not in LAYOUTS or self.list_style not in LIST_STYLES:
            raise ValueError(f"theme {self.name!r}: bad layout or list_style")
        if not self.name.replace("-", "").isalnum():
            raise ValueError("theme names are letters, digits and dashes")

    def declarations(self, tokens: Mapping[str, str]) -> str:
        return "".join(f"--hn-{key}:{value};" for key, value in tokens.items())

    def tokens_css(self) -> str:
        """The token blocks for both schemes, honouring the system preference,
        an explicit ``data-mode`` and the theme's default mode."""
        if not self.base_styles and not (self.fixed or self.light or self.dark):
            return self.extra_css
        me = f':root[data-theme="{self.name}"]'
        fixed = self.declarations(self.fixed)
        first, second = (
            (self.light, self.dark)
            if self.default_mode == "light"
            else (self.dark, self.light)
        )
        first_mode, second_mode = (
            ("light", "dark") if self.default_mode == "light" else ("dark", "light")
        )
        css = f"{me}{{{fixed}{self.declarations(first)}color-scheme:{first_mode};}}\n"
        if self.default_mode == "light":
            css += (
                f"@media (prefers-color-scheme: dark){{{me}:not([data-mode=light])"
                f"{{{self.declarations(second)}color-scheme:dark;}}}}\n"
            )
        css += f"{me}[data-mode={second_mode}]{{{self.declarations(second)}color-scheme:{second_mode};}}\n"
        css += f"{me}[data-mode={first_mode}]{{{self.declarations(first)}color-scheme:{first_mode};}}\n"
        if self.base_styles:
            return css + self.extra_css
        return f"{self.extra_css}\n{css}"


STUDIO_LIGHT = {
    "bg": "#f7f4fc", "surface": "#ffffff", "surface-2": "#f1ecf9",
    "sidebar-bg": "linear-gradient(180deg,#efe7fb,#f8f5fd)", "topbar-bg": "rgba(255,255,255,.92)",
    "text": "#1b1230", "muted": "#675c7a", "line": "#e7dff3", "line-strong": "#8d7bad",
    "hover": "#f3eefa", "accent": "#6d3fc4", "accent-hover": "#5b32ad", "accent-ink": "#ffffff",
    "accent-text": "#5b32ad", "accent-soft": "#e9defb", "accent-soft-ink": "#4a2398",
    "ok-bg": "#dcf5e5", "ok-ink": "#17663a", "warn-bg": "#fde9cf", "warn-ink": "#8a4b06",
    "danger": "#c42b2b", "danger-on": "#ffffff", "danger-bg": "#fde3e3", "danger-ink": "#a01c1c",
    "focus": "#5b32ad", "avatar-bg": "#c9b3f3", "avatar-ink": "#3d1d85",
    "shadow": "0 1px 2px rgba(27,18,48,.06),0 8px 24px -12px rgba(27,18,48,.12)",
    "drawer-shadow": "-8px 0 24px -12px rgba(27,18,48,.14)",
    "login-shadow": "inset 0 0 0 1px rgba(255,255,255,.5),0 16px 36px -16px rgba(27,18,48,.18)",
}  # fmt: skip
STUDIO_DARK = {
    "bg": "#120b1c", "surface": "#1c1228", "surface-2": "#261a36",
    "sidebar-bg": "linear-gradient(180deg,#1a1026,#140c1f)", "topbar-bg": "rgba(28,18,40,.9)",
    "text": "#f1ebfa", "muted": "#b3a6c8", "line": "#33244a", "line-strong": "#78609e",
    "hover": "#251a35", "accent": "#b48cf5", "accent-hover": "#c4a3f8", "accent-ink": "#1a0f2a",
    "accent-text": "#c9aaf8", "accent-soft": "#34234f", "accent-soft-ink": "#dcc8fb",
    "ok-bg": "#17382a", "ok-ink": "#7fe0a6", "warn-bg": "#3e2d10", "warn-ink": "#f3c27a",
    "danger": "#ff8a8a", "danger-on": "#2a0b0b", "danger-bg": "#43191b", "danger-ink": "#ffb0b0",
    "focus": "#c4a3f8", "avatar-bg": "#4a3380", "avatar-ink": "#e9defb",
    "shadow": "0 8px 24px -12px rgba(0,0,0,.55)",
    "drawer-shadow": "-10px 0 28px -10px rgba(0,0,0,.55)",
    "login-shadow": "inset 0 0 0 1px rgba(255,255,255,.06),0 24px 48px -16px rgba(0,0,0,.65)",
}  # fmt: skip
PAPER_LIGHT = {
    "bg": "#f6f0e4", "surface": "#fffdf8", "surface-2": "#efe7d6", "sidebar-bg": "#efe6d3",
    "topbar-bg": "#f6f0e4", "text": "#2b2118", "muted": "#6b5a47", "line": "#ddd0b8",
    "line-strong": "#8b7959", "hover": "#ede3cf", "accent": "#b4441f", "accent-hover": "#963716",
    "accent-ink": "#ffffff", "accent-text": "#963716", "accent-soft": "#f4dccf",
    "accent-soft-ink": "#7a2c10", "ok-bg": "#e1ecd2", "ok-ink": "#2f5a14", "warn-bg": "#f6e3b4",
    "warn-ink": "#6b4300", "danger": "#a82020", "danger-on": "#ffffff", "danger-bg": "#f8dcd6",
    "danger-ink": "#8a1a1a", "focus": "#1d4ed8", "avatar-bg": "#e3c4a8", "avatar-ink": "#6a2a10",
    "shadow": "none",
    "drawer-shadow": "-6px 0 20px -8px rgba(43,33,24,.14)",
    "login-shadow": "0 12px 28px -14px rgba(43,33,24,.18)",
}  # fmt: skip
PAPER_DARK = {
    "bg": "#1d1812", "surface": "#26201a", "surface-2": "#302820", "sidebar-bg": "#221c16",
    "topbar-bg": "#1d1812", "text": "#f1e8d8", "muted": "#b7a88f", "line": "#3b3227",
    "line-strong": "#867662", "hover": "#2d251d", "accent": "#e9895f", "accent-hover": "#f1a07d",
    "accent-ink": "#2a1206", "accent-text": "#f1a07d", "accent-soft": "#63351f",
    "accent-soft-ink": "#fde5d7", "ok-bg": "#20331a", "ok-ink": "#a6d98a", "warn-bg": "#3d2e10",
    "warn-ink": "#f0cb7a", "danger": "#f19a8e", "danger-on": "#330c08", "danger-bg": "#46201b",
    "danger-ink": "#ffc0b6", "focus": "#8ab4f8", "avatar-bg": "#6a3b24", "avatar-ink": "#f7d9c6",
    "shadow": "none",
    "drawer-shadow": "-6px 0 20px -8px rgba(0,0,0,.5)",
    "login-shadow": "0 20px 44px -14px rgba(0,0,0,.65)",
}  # fmt: skip
CONSOLE_DARK = {
    "bg": "#0b0f14", "surface": "#121923", "surface-2": "#1a2330", "sidebar-bg": "#0e141c",
    "topbar-bg": "rgba(14,20,28,.95)", "text": "#e8eef6", "muted": "#8fa0b4", "line": "#1f2a38",
    "line-strong": "#5e7590", "hover": "#172131", "accent": "#22d3ee", "accent-hover": "#67e8f9",
    "accent-ink": "#04222a", "accent-text": "#67e8f9", "accent-soft": "#123743",
    "accent-soft-ink": "#a5f3fc", "ok-bg": "#0f3a2a", "ok-ink": "#6ee7b7", "warn-bg": "#3b2a08",
    "warn-ink": "#fcd34d", "danger": "#fb7185", "danger-on": "#2a0710", "danger-bg": "#3c1320",
    "danger-ink": "#fda4af", "focus": "#7dd3fc", "avatar-bg": "#164e63", "avatar-ink": "#cffafe",
    "shadow": "0 0 0 1px rgba(34,211,238,.04)",
    "drawer-shadow": "-6px 0 20px -4px rgba(0,0,0,.55)",
    "login-shadow": "0 20px 44px -14px rgba(0,0,0,.68)",
}  # fmt: skip
CONSOLE_LIGHT = {
    "bg": "#eef3f7", "surface": "#ffffff", "surface-2": "#e4ecf2", "sidebar-bg": "#e2eaf1",
    "topbar-bg": "#ffffff", "text": "#101b27", "muted": "#475566", "line": "#cdd7e2",
    "line-strong": "#7b8c9e", "hover": "#e8f0f6", "accent": "#0e7490", "accent-hover": "#155e75",
    "accent-ink": "#ffffff", "accent-text": "#0b6580", "accent-soft": "#cdeff7",
    "accent-soft-ink": "#0b4a5c", "ok-bg": "#dcf3e4", "ok-ink": "#145d35", "warn-bg": "#fbebd0",
    "warn-ink": "#7a4a05", "danger": "#b42318", "danger-on": "#ffffff", "danger-bg": "#fde7e5",
    "danger-ink": "#912018", "focus": "#0b6580", "avatar-bg": "#b6e3ee", "avatar-ink": "#0b4a5c",
    "shadow": "none",
    "drawer-shadow": "-4px 0 16px -4px rgba(16,27,39,.12)",
    "login-shadow": "0 12px 28px -12px rgba(16,27,39,.16)",
}  # fmt: skip
BENTO_LIGHT = {
    "bg": "#f4ecdc", "surface": "#fffdf8", "surface-2": "#f8efd9", "sidebar-bg": "#16130e",
    "topbar-bg": "#f4ecdc", "text": "#16130e", "muted": "#5a5244", "line": "#cfc4a8",
    "line-strong": "#16130e", "hover": "#efe3c6", "accent": "#ffb703", "accent-hover": "#ffc933",
    "accent-ink": "#16130e", "accent-text": "#a13d00", "accent-soft": "#ffe08a",
    "accent-soft-ink": "#4a3300", "ok-bg": "#c7f0c9", "ok-ink": "#0b4a1a",
    "warn-bg": "#ffd9a8", "warn-ink": "#6b3300", "danger": "#c1121f", "danger-on": "#ffffff",
    "danger-bg": "#ffd6d6", "danger-ink": "#8a0b13", "focus": "#1d4ed8",
    "avatar-bg": "#ffb703", "avatar-ink": "#16130e", "shadow": "none",
    "check": "#16130e", "login-shadow": "6px 6px 0 #16130e",
    "sidebar-ink": "#f4ecdc", "sidebar-muted": "#c9bfa6",
}  # fmt: skip
BENTO_DARK = {
    "bg": "#100f0d", "surface": "#1b1a16", "surface-2": "#25231d", "sidebar-bg": "#0a0908",
    "topbar-bg": "#100f0d", "text": "#f4ecdc", "muted": "#b9b09c", "line": "#3a362c",
    "line-strong": "#c8bfad", "hover": "#2a2820", "accent": "#ffb703", "accent-hover": "#ffc933",
    "accent-ink": "#16130e", "accent-text": "#ffc84d", "accent-soft": "#3d3210",
    "accent-soft-ink": "#ffe08a", "ok-bg": "#123a1c", "ok-ink": "#8de8a0",
    "warn-bg": "#4a2e0a", "warn-ink": "#ffcf8a", "danger": "#ff6b6b", "danger-on": "#1a0505",
    "danger-bg": "#4a1519", "danger-ink": "#ffb3b3", "focus": "#7db3ff",
    "avatar-bg": "#ffb703", "avatar-ink": "#16130e", "shadow": "none",
    "check": "#ffb703", "login-shadow": "6px 6px 0 #c8bfad",
    "sidebar-ink": "#f4ecdc", "sidebar-muted": "#b9b09c",
}  # fmt: skip

STUDIO = Theme(
    "studio", "Studio", "drawer", STUDIO_LIGHT, STUDIO_DARK,
    {
        "font": SYSTEM_FONT, "font-size": "16px", "radius": "10px", "radius-sm": "8px",
        "radius-lg": "14px", "nav-pad": ".6rem .8rem", "cell-pad": ".7rem .75rem",
        "h1": "1.9rem", "sidebar-w": "16.5rem", "drawer-w": "26rem",
    },
    extra_css=(
        ".hn-avatar{width:2rem;height:2rem;font-size:.75rem}\n"
        ".hn-nav-item{font-weight:500}\n"
    ),
)  # fmt: skip
PAPER = Theme(
    "paper", "Paper", "page", PAPER_LIGHT, PAPER_DARK,
    {
        "font": SERIF_FONT, "font-size": "17px", "radius": "2px", "radius-sm": "2px",
        "radius-lg": "2px", "nav-pad": ".4rem .5rem", "cell-pad": ".75rem .9rem",
        "h1": "2.3rem", "sidebar-w": "12.5rem", "drawer-w": "26rem",
    },
    layout="index", list_style="rows",
    extra_css=(
        "h1,h2,h3,.hn-brand{font-weight:600;letter-spacing:-.015em}\n"
        ".hn-card:has(.hn-table){box-shadow:none;border-width:1px 0;background:transparent;padding-left:0;padding-right:0}\n"
        ".hn-card.hn-page-form,.hn-card.hn-confirm,.hn-panel:not(:has(.hn-table)){background:var(--hn-surface);border:1px solid var(--hn-line);box-shadow:none}\n"
        ".hn-pageheader{border-bottom:2px solid var(--hn-line-strong);padding-bottom:.9rem}\n"
        ".hn-pageheader p,.hn-field,.hn-confirm p,.hn-notice,.hn-empty{max-width:68ch}\n"
        ".hn-layout-index .hn-topbar{gap:.75rem}\n"
        ".hn-layout-index .hn-gsearch{border-color:var(--hn-line-strong)}\n"
        ".hn-btn{border-radius:0}\n"
    ),
)  # fmt: skip
CONSOLE = Theme(
    "console", "Console", "drawer", CONSOLE_LIGHT, CONSOLE_DARK,
    {
        "font": SYSTEM_FONT, "font-data": MONO_FONT, "font-size": "14px",
        "radius": "2px", "radius-sm": "2px", "radius-lg": "3px",
        "nav-pad": ".3rem .75rem", "cell-pad": ".35rem .65rem",
        "h1": "1.25rem", "sidebar-w": "13rem", "drawer-w": "24rem",
        "topbar-h": "3.1rem",
    },
    layout="topbar", list_style="table",
    extra_css=(
        ".hn-primary{border:1px solid var(--hn-accent-hover);box-shadow:0 0 0 1px color-mix(in srgb,var(--hn-accent) 45%,transparent)}\n"
        ".hn-table{border:1px solid var(--hn-line)}\n"
        ".hn-table th{position:sticky;top:0;z-index:2;text-transform:uppercase;font-size:max(11px,.75rem);"
        "font-weight:600;letter-spacing:.06em;background:var(--hn-surface-2);border-bottom:1px solid var(--hn-line-strong)}\n"
        ".hn-card{box-shadow:none}\n.hn-stat-value{font-size:1.5rem}\n"
    ),
)  # fmt: skip
BENTO = Theme(
    "bento", "Bento", "page", BENTO_LIGHT, BENTO_DARK,
    {
        "font": SYSTEM_FONT, "font-size": "15px", "radius": "14px", "radius-sm": "10px",
        "radius-lg": "22px", "nav-pad": ".5rem .2rem", "cell-pad": ".7rem .8rem",
        "h1": "2.7rem", "sidebar-w": "5.75rem", "drawer-w": "26rem",
    },
    layout="rail", list_style="cards",
    extra_css=(
        # A dark icon rail whatever the scheme; everything inside reads the rail ink.
        ".hn-sidebar{--hn-text:var(--hn-sidebar-ink);--hn-muted:var(--hn-sidebar-muted);"
        "--hn-hover:rgba(255,255,255,.1);--hn-line:rgba(255,255,255,.18)}\n"
        ".hn-nav-item[aria-current=page]{font-weight:700}\n"
        ".hn-count,.hn-nav-item[aria-current=page] .hn-count{background:var(--hn-sidebar-ink);color:var(--hn-sidebar-bg)}\n"
        # Hard ink outlines and offset shadows instead of soft elevation.
        ".hn-card,.hn-fieldset,.hn-list-cards .hn-table tbody tr,.hn-drawer{border:2px solid var(--hn-line-strong);"
        "box-shadow:5px 5px 0 var(--hn-line-strong)}\n"
        ".hn-btn,input,select,textarea,.hn-search,.hn-gsearch,.hn-iconbtn,.hn-page{border:2px solid var(--hn-line-strong)}\n"
        ".hn-btn,.hn-iconbtn,.hn-page{box-shadow:3px 3px 0 var(--hn-line-strong);font-weight:700;"
        "transition:transform .08s,box-shadow .08s}\n"
        ".hn-btn:hover,.hn-iconbtn:hover,.hn-page:hover{transform:translate(-1px,-1px);"
        "box-shadow:4px 4px 0 var(--hn-line-strong)}\n"
        ".hn-btn:active,.hn-iconbtn:active,.hn-page:active{transform:translate(2px,2px);box-shadow:1px 1px 0 var(--hn-line-strong)}\n"
        ".hn-primary{background:var(--hn-accent);color:var(--hn-accent-ink)}\n"
        ".hn-pageheader h1{font-weight:900;letter-spacing:-.035em;line-height:1}\n"
        ".hn-pageheader p{font-size:1.05rem}\n"
        ".hn-panel-head h2,.hn-card h2{font-weight:800;letter-spacing:-.01em}\n"
        # Stat tiles are solid colour blocks.
        ".hn-stat{background:var(--hn-tone-bg);color:var(--hn-tone-ink)}\n"
        ".hn-stat-value{font-size:2.4rem;font-weight:900;letter-spacing:-.03em}\n"
        ".hn-tab{border:2px solid transparent;border-radius:999px;font-weight:700}\n"
        ".hn-tab[aria-current=page]{border-color:var(--hn-line-strong);color:var(--hn-accent-ink)}\n"
        ".hn-tab[aria-current=page]::before{background:var(--hn-accent)}\n"
        ".hn-badge{border:2px solid currentColor;font-weight:700}\n"
        ".hn-list-cards .hn-table tbody tr:hover{transform:translate(-2px,-2px);box-shadow:7px 7px 0 var(--hn-line-strong)}\n"
        ".hn-list-cards .hn-table tbody tr.is-selected,.hn-list-cards .hn-table tbody tr.is-open{background:var(--hn-accent-soft);box-shadow:7px 7px 0 var(--hn-line-strong)}\n"
        ".hn-topbar{background:var(--hn-topbar-bg);border-bottom:2px solid var(--hn-line-strong)}\n"
        # Buttons on the dark rail read the rail ink, not the page surface.
        ".hn-sidebar .hn-iconbtn{background:transparent;color:var(--hn-sidebar-ink);"
        "border-color:var(--hn-sidebar-ink);box-shadow:none}\n"
        ".hn-sidebar .hn-iconbtn:hover{background:var(--hn-hover);box-shadow:none}\n"
    ),
)  # fmt: skip

THEMES: dict[str, Theme] = {t.name: t for t in (STUDIO, CONSOLE, PAPER, BENTO)}
for built_in in THEMES.values():
    built_in.check()


def resolve(theme: str | Theme) -> Theme:
    """A built-in theme by name, or a custom ``Theme`` (checked)."""
    if isinstance(theme, Theme):
        theme.check()
        return theme
    try:
        return THEMES[theme]
    except KeyError:
        raise ValueError(
            f"unknown theme {theme!r}; built in: {sorted(THEMES)}"
        ) from None
