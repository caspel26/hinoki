"""Branding of the OpenAPI document and the Swagger UI / ReDoc pages.

A brand only adds: ``info`` entries and ``info.x-logo`` in the document, a
generated stylesheet, a header and footer on the page. Assets are paths of the
same site; the pages keep the viewers' ``Content-Security-Policy`` (no inline
script, no other origin).
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from html import escape
from typing import TYPE_CHECKING, Any, TypeGuard
from urllib.parse import unquote, urlsplit

from hinoki.settings import DocsBrand

if TYPE_CHECKING:
    from hinoki.app import Hinoki

COLOR = re.compile(r"#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})")
FONT = re.compile(r"[A-Za-z0-9 ,_-]{1,200}")
ASSET_FIELDS = ("logo", "favicon", "css")
ASSET_SUFFIXES = {"css": (".css",)}
CONTROL = 32
EMAIL = re.compile(r"[^@\s]+@[^@\s]+")


def enabled(brand: DocsBrand | None) -> TypeGuard[DocsBrand]:
    """Whether the brand sets anything; an empty one is the same as none."""
    return brand is not None and brand != DocsBrand()


def check_asset(field: str, value: str) -> None:
    parsed = urlsplit(value)
    if (
        parsed.scheme
        or parsed.netloc
        or value.startswith("//")
        or not value.startswith("/")
        or ".." in value.split("/")
        or any(
            char.isspace() or char in "\"'<>\\" or ord(char) < CONTROL for char in value
        )
    ):
        raise ValueError(
            f"docs brand {field} must be a path of this site such as "
            f"/static/{field}.svg, not {value!r}: another origin is refused "
            "(the viewers load nothing from outside); serve the file with "
            "http.Static and name its path"
        )
    suffixes = ASSET_SUFFIXES.get(field)
    if suffixes and not parsed.path.lower().endswith(suffixes):
        raise ValueError(f"docs brand {field} must name a {suffixes[0]} file")


def check_pattern(field: str, value: str, pattern: re.Pattern[str], hint: str) -> None:
    if not pattern.fullmatch(value):
        raise ValueError(f"docs brand {field} must be {hint}, not {value!r}")


def check_info(brand: DocsBrand) -> None:
    contact, licence = brand.contact, brand.license
    for field, url in (("contact.url", contact.url), ("license.url", licence.url)):
        if url is None:
            continue
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"docs brand {field} must be an http(s) URL")
    if contact.email is not None and not EMAIL.fullmatch(contact.email):
        raise ValueError("docs brand contact.email must be an email address")
    has_licence = licence != type(licence)()
    if has_licence and not licence.name:
        raise ValueError("docs brand license needs a name")
    if licence.identifier and licence.url:
        raise ValueError(
            "docs brand license takes an identifier or a url, not both; "
            "remove one of them"
        )


def check(brand: DocsBrand | None) -> None:
    """Refuse a brand that cannot be served; the message says what to change."""
    if brand is None:
        return
    for field in ASSET_FIELDS:
        value = getattr(brand, field)
        if value is not None:
            check_asset(field, value)
    if brand.accent_color is not None:
        check_pattern(
            "accent_color", brand.accent_color, COLOR, "a hex colour such as #0b5fff"
        )
    if brand.logo_background is not None:
        check_pattern("logo_background", brand.logo_background, COLOR, "a hex colour")
    if brand.font_family is not None:
        check_pattern(
            "font_family",
            brand.font_family,
            FONT,
            "font names (letters, digits, spaces, commas)",
        )
    for field in ("title", "footer", "description_markdown"):
        value = getattr(brand, field)
        if value is not None and not value.strip():
            raise ValueError(f"docs brand {field} must not be empty; use None")
    check_info(brand)


def apply_info(info: dict[str, Any], brand: DocsBrand | None) -> None:
    """Add the brand to the document's ``info``; nothing else changes."""
    if not enabled(brand):
        return
    if brand.title:
        info["title"] = brand.title
    if brand.description_markdown:
        info["description"] = brand.description_markdown
    contact = {k: v for k, v in vars_of(brand.contact) if v}
    if contact:
        info["contact"] = contact
    licence = {k: v for k, v in vars_of(brand.license) if v}
    if licence:
        info["license"] = licence
    if brand.logo:
        logo = {"url": brand.logo, "altText": brand.title or info["title"]}
        if brand.logo_background:
            logo["backgroundColor"] = brand.logo_background
        info["x-logo"] = logo


def vars_of(item: Any) -> Iterable[tuple[str, Any]]:
    return ((name, getattr(item, name)) for name in item.fields_of())


def add_stylesheet(
    found: dict[str, Any], brand: DocsBrand | None, assets: str, viewer: str
) -> dict[str, Any]:
    """Add the generated ``brand.css`` page to a viewer's pages."""
    if not enabled(brand):
        return found
    from hinoki.docsui import CSS, Page  # noqa: PLC0415 - the package imports this module

    body = stylesheet(brand, swagger=viewer == "swagger").encode()
    found[f"{assets}/brand.css"] = Page(body, CSS, False)
    return found


def head(brand: DocsBrand | None, title: str) -> str:
    """Title, favicon and stylesheets for the head of a viewer page."""
    if not enabled(brand):
        return f"<title>{title}</title>"
    parts = [f"<title>{escape(brand.title) if brand.title else title}</title>"]
    if brand.favicon:
        parts.append(f'<link rel="icon" href="{escape(brand.favicon)}">')
    return "".join(parts)


def stylesheets(brand: DocsBrand | None, base: str) -> str:
    """Links to the generated stylesheet and the project's own, after the
    viewer's so that they win."""
    if not enabled(brand):
        return ""
    links = [f'<link rel="stylesheet" href="{escape(base)}/assets/brand.css">']
    if brand.css:
        links.append(f'<link rel="stylesheet" href="{escape(brand.css)}">')
    return "".join(links)


def header(brand: DocsBrand | None, fallback: str) -> str:
    """The branded bar above the viewer: the logo and the title."""
    if not enabled(brand) or not (brand.logo or brand.title):
        return ""
    name = escape(brand.title or fallback)
    logo = f'<img src="{escape(brand.logo)}" alt="">' if brand.logo else ""
    return f'<header class="hinoki-brand">{logo}<span>{name}</span></header>'


def footer(brand: DocsBrand | None) -> str:
    if brand is None or not brand.footer:
        return ""
    return f'<footer class="hinoki-brand">{escape(brand.footer)}</footer>'


def stylesheet(brand: DocsBrand, *, swagger: bool) -> str:
    """The generated ``brand.css``: values were validated by :func:`check`."""
    accent = brand.accent_color
    rules = []
    if brand.font_family:
        rules.append(f"body{{font-family:{brand.font_family}}}")
        if swagger:
            rules.append(
                ".swagger-ui,.swagger-ui .info .title"
                f"{{font-family:{brand.font_family}}}"
            )
    if accent:
        rules.append(
            f"header.hinoki-brand{{background:{accent};color:#fff;"
            "display:flex;align-items:center;gap:12px;padding:10px 20px;"
            "font-weight:600}"
        )
        if swagger:
            rules.append(
                f".swagger-ui .btn.authorize,.swagger-ui .btn.execute"
                f"{{background:{accent};border-color:{accent};color:#fff}}"
                f".swagger-ui .btn.authorize svg{{fill:#fff}}"
                f".swagger-ui a.nostyle,.swagger-ui .info a{{color:{accent}}}"
            )
    else:
        rules.append(
            "header.hinoki-brand{display:flex;align-items:center;gap:12px;"
            "padding:10px 20px;font-weight:600}"
        )
    rules.append("header.hinoki-brand img{height:32px;width:auto}")
    rules.append("footer.hinoki-brand{padding:12px 20px;font-size:.85em;opacity:.8}")
    return "\n".join(rules) + "\n"


def redoc_options(brand: DocsBrand | None) -> dict[str, Any]:
    """ReDoc ``theme`` options that the brand's colour and font set."""
    theme: dict[str, Any] = {}
    if brand is not None and brand.accent_color:
        theme["colors"] = {"primary": {"main": brand.accent_color}}
    if brand is not None and brand.font_family:
        family = brand.font_family
        theme["typography"] = {
            "fontFamily": family,
            "headings": {"fontFamily": family},
            "code": {"fontFamily": "monospace"},
        }
    return {"theme": theme} if theme else {}


def problems(app: Hinoki) -> list[str]:
    """What ``hinoki check`` reports: a brand asset nothing serves, or a viewer
    URL the brand cannot work with. Each line ends with the change to make."""
    brand = getattr(app, "docs_brand", None)
    if not enabled(brand):
        return []
    found: list[str] = []
    if not (app.docs_url or app.redoc_url):
        found.append(
            "docs brand is set but docs_url and redoc_url are both None, so no "
            "viewer shows it; set docs_url or redoc_url, or remove the brand"
        )
    for field in ASSET_FIELDS:
        value = getattr(brand, field)
        if value is not None and not served(app, value):
            found.append(
                f"docs brand {field} {value} is served by no route or http.Static "
                "file; mount the directory that holds it or fix the path"
            )
    return found


def served(app: Hinoki, path: str) -> bool:
    path = unquote(urlsplit(path).path)  # a query such as ?v=3 is not part of the file
    for static in app._statics:
        # the mount that owns the prefix decides, whether or not the file exists
        prefix = static.served + "/"
        if path.startswith(prefix):
            return os.path.isfile(os.path.join(static.directory, path[len(prefix) :]))
    return app.lookup("GET", path) is not None
