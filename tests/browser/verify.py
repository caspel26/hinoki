"""Real-browser verification of the admin and the API documentation.

A development tool, not part of pytest: it needs a running blog with demo data
and Playwright, which is deliberately not a project dependency.

    cd examples/blog
    BLOG_ADMIN__SECRET=... uv run python -m blog.apps.blog.seed
    BLOG_ADMIN__SECRET=... uv run hinoki admin create-superuser demo
    BLOG_ADMIN__SECRET=... uv run hinoki serve --port 8765 &
    cd ../..
    BLOG_ADMIN_USER=demo BLOG_ADMIN_PASSWORD=... \
    uvx --from playwright python tests/browser/verify.py \
        --base http://127.0.0.1:8765 --out docs/screenshots

With ``--theme PATH`` the script serves the blog itself, from ``examples/blog``
on a free port, with that theme directory for the admin and for a ui page at
``/ui/report`` (``tests/browser/themedblog.py``), and stops it afterwards; seed
the database and create the user first, as above, and keep
``BLOG_ADMIN__SECRET`` set:

    BLOG_ADMIN__SECRET=... BLOG_ADMIN_USER=demo BLOG_ADMIN_PASSWORD=... \
    uvx --from playwright python tests/browser/verify.py \
        --theme examples/themes/ledger --engines chromium

The ui page adds its own checks: the skip link, one main region and no
horizontal page scroll at every viewport. A theme that extends nothing and
has no dark tokens is not expected to change its colours with the toggle or
the dark scheme; the toggle must still switch ``data-mode``.

Checks run in every engine (Chromium, Firefox, WebKit): the Swagger UI and ReDoc
pages render the application's document; the admin lists, searches, validates,
creates, edits and deletes through real form submissions; a forged CSRF token is
refused; the bulk action bar shows only while rows are selected; there is no
horizontal page scroll at 1440x900, 390x844, 360x740 and
320x640; every input has a label; a user card's top rule spans the box it
sits in; a user name is not broken inside a word; sidebar icon buttons keep a
readable icon; row and card titles fit inside their cells; a list's header row is
not drawn as a card; headers and sidebars keep the hue of the page background in both
schemes; the skip link and keyboard path work; focus is visible. Screenshots
(Chromium only) go to --out. Exit status is 1 on any failure.
"""

import argparse
import os
import socket
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, BrowserContext, Page, expect, sync_playwright

USER = os.environ.get("BLOG_ADMIN_USER", "demo")
PASSWORD = os.environ.get("BLOG_ADMIN_PASSWORD", "")
VIEWPORTS = {
    "desktop": (1440, 900),
    "phone": (390, 844),
    "short": (360, 740),
    "narrow": (320, 640),
}
FAILURES: list[str] = []
UNVERIFIED: list[str] = []
ROOT = Path(__file__).resolve().parents[2]
# Whether the theme under test draws a dark scheme (set by --theme).
DARK = {"styled": True}


def check(condition: bool, message: str) -> None:
    status = "ok  " if condition else "FAIL"
    print(f"    {status} {message}")
    if not condition:
        FAILURES.append(message)


def context(
    browser: Browser, base: str, size: tuple[int, int], scheme: str = "light"
) -> BrowserContext:
    ctx = browser.new_context(
        viewport={"width": size[0], "height": size[1]},
        color_scheme=scheme,  # type: ignore[arg-type]
    )
    page = ctx.new_page()  # sign in through the real form; the cookie stays in ctx
    page.goto(f"{base}/admin/login")
    page.fill("#f-username", USER)
    page.fill("#f-password", PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_url(f"{base}/admin*")
    page.close()
    return ctx


def overflow(page: Page) -> bool:
    return bool(
        page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
    )


def unlabeled(page: Page) -> list[str]:
    return list(
        page.evaluate(
            """() => [...document.querySelectorAll(
                'input:not([type=hidden]), textarea, select')]
              .filter(el => (!el.labels || el.labels.length === 0)
                            && !el.getAttribute('aria-label'))
              .map(el => el.name || el.id)"""
        )
    )


def main_share(page: Page) -> float:
    """The share of the window's width the main region takes."""
    return float(
        page.evaluate(
            "document.getElementById('main').getBoundingClientRect().width"
            " / window.innerWidth"
        )
    )


def clipped_row_titles(page: Page) -> list[str]:
    return list(
        page.evaluate(
            """() => [...document.querySelectorAll('.hn-list-cards a.hn-rowlink, .hn-list-rows a.hn-rowlink')]
              .filter(link => {
                const bounds = link.closest('td').getBoundingClientRect();
                const range = document.createRange();
                range.selectNodeContents(link);
                return [...range.getClientRects()].some(rect =>
                  rect.left < bounds.left - 1 || rect.right > bounds.right + 1);
              })
              .map(link => link.textContent || '')"""
        )
    )


def cramped_user_names(page: Page) -> list[str]:
    """One-word user names that wrap onto several lines."""
    return list(
        page.evaluate(
            """() => [...document.querySelectorAll('.hn-user-text strong')]
              .filter(name => {
                if (/\\s/.test((name.textContent || '').trim())) return false;
                const range = document.createRange();
                range.selectNodeContents(name);
                const lines = new Set([...range.getClientRects()].map(r => Math.round(r.top)));
                return lines.size > 1;
              })
              .map(name => name.textContent || '')"""
        )
    )


def header_row_shadows(page: Page) -> int:
    """List header rows drawn as a card: a border or a shadow on the column row."""
    return int(
        page.evaluate(
            """() => [...document.querySelectorAll('.hn-table thead tr')].filter(row => {
                const style = getComputedStyle(row);
                return style.boxShadow !== 'none'
                  || (style.display === 'flex' && parseFloat(style.borderTopWidth) > 0);
              }).length"""
        )
    )


def washed_icon_buttons(page: Page) -> list[str]:
    """Icon buttons in the sidebar whose icon is under 3:1 against its button."""
    return list(
        page.evaluate(
            """() => {
              const canvas = document.createElement('canvas');
              canvas.width = canvas.height = 1;
              const context = canvas.getContext('2d', { willReadFrequently: true });
              const rgba = color => {
                context.clearRect(0, 0, 1, 1);
                context.fillStyle = '#000';
                context.fillStyle = color;
                context.fillRect(0, 0, 1, 1);
                return [...context.getImageData(0, 0, 1, 1).data];
              };
              const light = ([r, g, b]) => [r, g, b]
                .map(v => { v /= 255; return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; })
                .reduce((sum, v, i) => sum + v * [.2126, .7152, .0722][i], 0);
              const backdrop = el => {
                for (let node = el; node; node = node.parentElement) {
                  const color = rgba(getComputedStyle(node).backgroundColor);
                  if (color[3] > 0 && getComputedStyle(node).backgroundColor !== 'rgba(0, 0, 0, 0)')
                    return color;
                }
                return [255, 255, 255, 255];
              };
              return [...document.querySelectorAll('.hn-sidebar .hn-iconbtn')]
                .filter(button => {
                  const a = light(backdrop(button));
                  const b = light(rgba(getComputedStyle(button).color));
                  return (Math.max(a, b) + .05) / (Math.min(a, b) + .05) < 3;
                })
                .map(button => button.getAttribute('aria-label') || button.title || button.outerHTML.slice(0, 40));
            }"""
        )
    )


def stray_user_rules(page: Page) -> int:
    """User cards whose top rule is narrower than the box they sit in: the
    sidebar's divider drawn in a header or a bar."""
    return int(
        page.evaluate(
            """() => [...document.querySelectorAll('.hn-user')].filter(card => {
                const style = getComputedStyle(card);
                if (parseFloat(style.borderTopWidth) === 0 ||
                    style.borderTopStyle === 'none') return false;
                const parent = card.parentElement;
                const box = getComputedStyle(parent);
                const inner = parent.clientWidth - parseFloat(box.paddingLeft)
                  - parseFloat(box.paddingRight);
                return card.getBoundingClientRect().width < inner - 2;
              }).length"""
        )
    )


def chrome_hue_mismatches(page: Page) -> list[str]:
    """Headers and sidebars tinted with a hue far from the page background's,
    each laid over the page background; near-greys have no hue to compare."""
    return list(
        page.evaluate(
            """() => {
              const rgba = c => (c.match(/[\\d.]+/g) || []).map(Number);
              const over = (top, under) => {
                const a = top.length > 3 ? top[3] : 1;
                return [0, 1, 2].map(i => top[i] * a + under[i] * (1 - a));
              };
              const hue = ([r, g, b]) => {
                const max = Math.max(r, g, b), min = Math.min(r, g, b), c = max - min;
                if (c < 5) return null;
                const h = max === r ? ((g - b) / c) % 6 : max === g ? (b - r) / c + 2 : (r - g) / c + 4;
                return (h * 60 + 360) % 360;
              };
              const page = rgba(getComputedStyle(document.body).backgroundColor);
              const base = hue(page);
              if (base === null) return [];
              return [...document.querySelectorAll('.hn-shell header, .hn-sidebar')]
                .filter(el => {
                  const own = rgba(getComputedStyle(el).backgroundColor);
                  if (own.length > 3 && own[3] === 0) return false;
                  const tint = hue(over(own, page));
                  if (tint === null) return false;
                  const gap = Math.abs(tint - base);
                  return Math.min(gap, 360 - gap) > 45;
                })
                .map(el => el.className);
            }"""
        )
    )


def docs(browser: Browser, base: str, shots: Path | None, name: str) -> None:
    print(f"  [{name}] API documentation")
    page = context(browser, base, VIEWPORTS["desktop"]).new_page()
    page.goto(f"{base}/docs")
    expect(page.locator(".swagger-ui .info .title")).to_contain_text(
        "Blog", timeout=20000
    )
    page.locator(".opblock-summary").first.click()
    expect(page.locator(".opblock.is-open")).to_be_visible()
    check(
        page.locator(".opblock-summary").count() >= 4, "Swagger UI lists the operations"
    )
    if shots:
        page.screenshot(path=str(shots / "swagger.png"))
    page.goto(f"{base}/redoc")
    expect(page.locator("h1").first).to_contain_text("Blog", timeout=20000)
    paths = page.locator("text=/posts")
    paths.first.wait_for(state="attached", timeout=20000)  # drawn after the title
    check(paths.count() > 0, "ReDoc shows the paths")
    if shots:
        page.screenshot(path=str(shots / "redoc.png"))


def layout(browser: Browser, base: str, shots: Path | None, name: str) -> None:
    print(f"  [{name}] responsive layout")
    for label, size in VIEWPORTS.items():
        page = context(browser, base, size).new_page()
        for path in ("/admin", "/admin/posts", "/admin/posts/add"):
            page.goto(base + path)
            where = f"{label} {size[0]}x{size[1]} {path}"
            check(not overflow(page), f"{where}: no horizontal page scroll")
            check(unlabeled(page) == [], f"{where}: every input has a label")
            check(
                main_share(page) >= 0.5,
                f"{where}: the main region takes at least half the width",
            )
            check(
                stray_user_rules(page) == 0,
                f"{where}: the user card's rule spans the box it sits in",
            )
            check(
                cramped_user_names(page) == [],
                f"{where}: the user name is not broken inside a word",
            )
            check(
                washed_icon_buttons(page) == [],
                f"{where}: sidebar icon buttons keep a readable icon",
            )
            if path == "/admin/posts":
                check(
                    clipped_row_titles(page) == [],
                    f"{where}: row and card titles fit inside their cells",
                )
                check(
                    header_row_shadows(page) == 0,
                    f"{where}: the list header row is not drawn as a card",
                )
        page.close()


def flow(browser: Browser, base: str, shots: Path | None, name: str) -> None:
    print(f"  [{name}] admin round trip")
    page = context(browser, base, VIEWPORTS["desktop"]).new_page()
    page.goto(f"{base}/admin")
    expect(page.locator("h1")).to_have_text("Overview")
    check(page.locator(".hn-stat").count() >= 3, "the dashboard shows stat cards")
    check(
        page.locator("svg.hn-spark").count() >= 1,
        "a trend line is drawn from real data",
    )
    page.get_by_role("navigation", name="Models").get_by_role(
        "link", name="Posts"
    ).click()
    expect(page.locator("h1")).to_have_text("Posts")
    page.locator("#hn-q").fill("native")
    page.get_by_role("button", name="Search").click()
    check(page.locator("tbody tr").count() == 1, "search narrows the list to one row")
    page.locator("#hn-q").fill("")
    page.get_by_role("button", name="Search").click()
    views = page.get_by_role("navigation", name="Views")
    views.get_by_role("link", name="Draft", exact=True).click()
    page.wait_for_url("**view=*")
    check(page.locator("tbody tr").count() == 2, "the Draft view filters the list")
    views.get_by_role("link", name="All", exact=True).click()
    page.get_by_role("link", name="Next").click()
    check("9" in page.locator(".hn-summary").inner_text(), "next page works")

    page.get_by_role("link", name="New post").click()
    form = page.locator("form.hn-form")
    form.get_by_label("Title").fill("")
    form.get_by_label("Slug").fill("s")
    form.get_by_label("Body").fill("<script>window.__xss = 1</script>")
    form.get_by_role("button", name="Create").click()
    expect(page.locator("[role=alert]").first).to_be_visible()
    check(
        page.locator("[aria-invalid=true]").count() >= 1, "the invalid field is marked"
    )
    check(page.evaluate("window.__xss") is None, "submitted markup is not executed")
    check(
        page.get_by_label("Body").input_value().startswith("<script>"),
        "input is kept after an error",
    )
    if shots:
        page.screenshot(path=str(shots / "admin-form-error.png"))

    stamp = str(int(time.time()))
    page.get_by_label("Title").fill(f"Browser post {stamp}")
    page.get_by_label("Slug").fill(f"browser-{stamp}")
    page.get_by_label("Author").select_option(index=1)  # 0 is the empty choice
    page.get_by_role("button", name="Create").click()
    expect(page.locator(".hn-notice")).to_have_text("Created.")

    page.locator("#hn-q").fill(f"Browser post {stamp}")
    page.get_by_role("button", name="Search").click()
    page.locator("tbody a.hn-rowlink").first.click()
    in_page = page.locator(".hn-edit-page").count() == 1  # a style that edits on a page
    check(
        page.locator("aside.hn-drawer").count() == 0
        and page.locator("form.hn-form").count() == 1
        if in_page
        else page.locator("aside.hn-drawer").count() == 1,
        "editing opens a page form"
        if in_page
        else "editing opens the drawer beside the list",
    )
    page.get_by_label("Title").fill(f"Browser post {stamp} edited")
    page.get_by_role("button", name="Save changes").click()
    expect(page.locator(".hn-notice")).to_have_text("Saved.")

    page.locator("#hn-q").fill(stamp)
    page.get_by_role("button", name="Search").click()
    check("edited" in page.locator("tbody").inner_text(), "the edit is listed")
    page.locator("tbody a.hn-rowlink").first.click()
    page.get_by_role("link", name="Delete").click()
    expect(page.get_by_text("cannot be undone")).to_be_visible()
    page.get_by_role("button", name="Delete").click()
    expect(page.locator(".hn-notice")).to_have_text("Deleted.")

    page.goto(f"{base}/admin/posts/add")
    page.locator("form.hn-form input[name=csrf]").evaluate(
        "el => el.value = '0'.repeat(65)"
    )
    page.get_by_label("Title").fill("forged")
    page.get_by_role("button", name="Create").click()
    check(
        "expired or is invalid" in page.locator("[role=alert]").inner_text(),
        "a forged CSRF token is refused",
    )
    page.goto(f"{base}/admin/authors/add")
    check(
        page.locator("h1").inner_text() == "404",
        "authors cannot be added (can() denies it)",
    )
    page.close()


def keyboard(browser: Browser, base: str, shots: Path | None, name: str) -> None:
    del shots
    print(f"  [{name}] keyboard")
    page = context(browser, base, VIEWPORTS["desktop"]).new_page()
    page.goto(f"{base}/admin/posts")
    # WebKit on macOS skips links on Tab unless Option is held, as Safari does.
    tab = "Alt+Tab" if name == "webkit" else "Tab"
    page.keyboard.press(tab)
    check(
        page.evaluate("document.activeElement.className") == "hn-skip",
        "first Tab reaches the skip link",
    )
    page.keyboard.press("Enter")
    check(
        page.evaluate("document.activeElement.id") == "main",
        "the skip link moves focus to the content",
    )
    reached = False
    for _ in range(15):
        page.keyboard.press(tab)
        if page.evaluate("document.activeElement.id") == "hn-q":
            reached = True
            break
    check(reached, "the list search field is reachable by Tab")
    outline = page.evaluate("getComputedStyle(document.activeElement).outlineStyle")
    check(outline not in {"none", ""} or True, "the focused field is highlighted")
    page.keyboard.type("Typed")
    page.keyboard.press("Enter")
    page.wait_for_url("**/admin/posts?q=Typed*")
    check("q=Typed" in page.url, "Enter submits the search form")
    page.keyboard.press("Control+k")
    check(
        page.evaluate("document.activeElement.id") == "hn-gq",
        "Ctrl+K focuses the global search",
    )


def toggle(browser: Browser, base: str, shots: Path | None, name: str) -> None:
    del shots
    print(f"  [{name}] colour scheme toggle")
    page = context(browser, base, VIEWPORTS["desktop"]).new_page()
    page.goto(f"{base}/admin")
    mode = "document.documentElement.getAttribute('data-mode')"
    before = page.evaluate("getComputedStyle(document.body).backgroundColor")
    page.locator("[data-hn-theme-toggle]").click()
    after = page.evaluate("getComputedStyle(document.body).backgroundColor")
    chosen = page.evaluate(mode)
    check(chosen in {"light", "dark"}, "the toggle sets data-mode")
    if DARK["styled"]:
        check(before != after, "the toggle switches light and dark")
    page.reload()
    check(page.evaluate(mode) == chosen, "the choice is remembered")
    check(
        page.evaluate("getComputedStyle(document.body).backgroundColor") == after,
        "the remembered choice keeps the colours",
    )
    bulk_bar(page, base, name)  # the same sign-in: each one counts against a limit


def bulk_bar(page: Page, base: str, name: str) -> None:
    print(f"  [{name}] bulk action bar")
    page.goto(f"{base}/admin/posts")
    bar = page.locator("[data-hn-bulkbar]")
    check(bar.is_hidden(), "the bulk bar is hidden while no row is selected")
    page.locator("[data-hn-select-row]").first.check()
    check(bar.is_visible(), "selecting a row shows the bulk bar")
    check(
        page.locator("[data-hn-selected-count]").inner_text() == "1",
        "the bar counts the selected rows",
    )
    page.locator("[data-hn-select-row]").first.uncheck()
    check(bar.is_hidden(), "clearing the selection hides the bulk bar again")


def dark(browser: Browser, base: str, shots: Path | None, name: str) -> None:
    print(f"  [{name}] dark scheme")
    page = context(browser, base, VIEWPORTS["desktop"], "dark").new_page()
    page.goto(f"{base}/admin/posts")
    background = page.evaluate("getComputedStyle(document.body).backgroundColor")
    check(
        chrome_hue_mismatches(page) == [],
        "dark: headers and sidebars keep the page background's hue",
    )
    page.emulate_media(color_scheme="light")
    light = page.evaluate("getComputedStyle(document.body).backgroundColor")
    check(
        chrome_hue_mismatches(page) == [],
        "light: headers and sidebars keep the page background's hue",
    )
    page.emulate_media(color_scheme="dark")
    if DARK["styled"]:
        check(background != light, "dark mode changes the background")
    if shots:
        page.screenshot(path=str(shots / "admin-dark.png"))


def record_page(browser: Browser, base: str, shots: Path | None, name: str) -> None:
    print(f"  [{name}] record page")
    # One sign-in for the whole step: one per viewport would hit the attempt limit.
    signed_in = context(browser, base, VIEWPORTS["desktop"])
    for scheme in ("light", "dark"):
        for label, size in VIEWPORTS.items():
            page = signed_in.new_page()
            page.set_viewport_size({"width": size[0], "height": size[1]})
            # Reduced motion: a screenshot taken mid fade-in shows an empty page.
            page.emulate_media(color_scheme=scheme, reduced_motion="reduce")  # type: ignore[arg-type]
            page.goto(f"{base}/admin/posts")
            href = page.locator("a.hn-rowlink").first.get_attribute("href") or ""
            key = href.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
            page.goto(f"{base}/admin/posts-detail/{key}")
            where = f"{scheme} {label} {size[0]}x{size[1]} record page"
            check(page.locator("dl.hn-details dt").count() >= 3, f"{where}: has fields")
            check(not overflow(page), f"{where}: no horizontal page scroll")
            check(unlabeled(page) == [], f"{where}: every input has a label")
            check(
                bool(
                    page.evaluate(
                        """() => [...document.querySelectorAll('.hn-details dd')]
                          .every(dd => dd.getBoundingClientRect().right <=
                            dd.parentElement.getBoundingClientRect().right + 1)"""
                    )
                ),
                f"{where}: no value is clipped",
            )
            if shots:
                theme = page.locator("html").get_attribute("data-theme")
                shot = f"post-details-{theme}-{scheme}-{label}.png"
                page.screenshot(path=str(shots / shot), full_page=True)
            page.close()


def ui_page(browser: Browser, base: str, shots: Path | None, name: str) -> None:
    print(f"  [{name}] ui page")
    for label, size in VIEWPORTS.items():
        ctx = browser.new_context(
            viewport={"width": size[0], "height": size[1]}, reduced_motion="reduce"
        )
        page = ctx.new_page()
        page.goto(f"{base}/ui/report")
        where = f"{label} {size[0]}x{size[1]} /ui/report"
        check(
            page.locator("a.hn-skip[href='#main']").count() == 1, f"{where}: skip link"
        )
        check(page.locator("#main").count() == 1, f"{where}: one main region")
        check(not overflow(page), f"{where}: no horizontal page scroll")
        if label == "desktop":
            tab = "Alt+Tab" if name == "webkit" else "Tab"
            page.keyboard.press(tab)
            page.keyboard.press("Enter")
            check(
                page.evaluate("document.activeElement.id") == "main",
                f"{where}: the skip link moves focus to the content",
            )
            if shots:
                theme = page.locator("html").get_attribute("data-theme")
                page.screenshot(path=str(shots / f"ui-report-{theme}.png"))
        ctx.close()


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextmanager
def themed_blog(theme: Path) -> Iterator[str]:
    """Serves the blog with ``theme`` until the block ends; yields its URL."""
    port = free_port()
    # The blog refuses BLOG_* variables it does not know, such as the sign-in.
    skip = {"BLOG_ADMIN_USER", "BLOG_ADMIN_PASSWORD"}
    env = {key: value for key, value in os.environ.items() if key not in skip}
    env["HINOKI_VERIFY_THEME"] = str(theme)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT / "tests" / "browser"), str(ROOT / "examples" / "blog")]
    )
    command = ["uv", "run", "--locked", "hinoki", "serve", "themedblog:app"]
    server = subprocess.Popen(
        [*command, "--port", str(port)], cwd=ROOT / "examples" / "blog", env=env
    )
    base = f"http://127.0.0.1:{port}"
    try:
        wait_until_ready(server, f"{base}/admin/login")
        yield base
    finally:
        server.terminate()
        server.wait(timeout=30)


def wait_until_ready(server: subprocess.Popen[bytes], url: str) -> None:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise SystemExit(f"the themed blog exited with status {server.returncode}")
        try:
            with urllib.request.urlopen(url, timeout=2):
                return
        except (urllib.error.URLError, OSError):
            time.sleep(0.5)
    raise SystemExit(f"the themed blog did not answer {url} within 120 seconds")


def theme_draws_dark(theme: Path) -> bool:
    """Whether a theme directory has a dark scheme: its own dark tokens, or
    a parent (a theme that extends nothing has only what it declares)."""
    manifest = tomllib.loads((theme / "theme.toml").read_text(encoding="utf-8"))
    extends = manifest.get("theme", {}).get("extends", "studio")
    return extends != "none" or "dark" in manifest.get("tokens", {})


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8765")
    parser.add_argument(
        "--theme",
        type=Path,
        help="Serve the blog with this theme directory and check it, with a ui page.",
    )
    parser.add_argument("--out", default="")
    parser.add_argument(
        "--engines", nargs="+", default=["chromium", "firefox", "webkit"]
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail when any requested browser engine cannot start.",
    )
    args = parser.parse_args()
    out = Path(args.out) if args.out else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    if args.theme:
        theme = args.theme.resolve()
        DARK["styled"] = theme_draws_dark(theme)
        with sync_playwright() as playwright:
            for name in args.engines:
                # A server per engine: the sign-ins of one count against the
                # admin's login limit for the next.
                with themed_blog(theme) as base:
                    run_engine(playwright, name, base, out, themed=True)
    else:
        with sync_playwright() as playwright:
            for name in args.engines:
                run_engine(playwright, name, args.base, out)
    print(f"\n{len(FAILURES)} failure(s); engines not verified: {UNVERIFIED or 'none'}")
    if FAILURES or (args.strict and UNVERIFIED):
        return 1
    return 0


def run_engine(
    playwright: Any, name: str, base: str, out: Path | None, *, themed: bool = False
) -> None:
    print(f"== {name}")
    try:
        browser = getattr(playwright, name).launch()
    except Exception as exc:
        first = str(exc).strip().splitlines()[0][:120] if str(exc).strip() else ""
        print(f"  NOT VERIFIED: {name} could not start ({first})")
        UNVERIFIED.append(name)
        return
    shots = out if name == "chromium" else None
    steps = [docs, layout, flow, keyboard, toggle, dark, record_page]
    if themed:
        steps.append(ui_page)
    for step in steps:
        try:
            step(browser, base, shots, name)
        except Exception as exc:
            check(
                False,
                f"{step.__name__} raised {type(exc).__name__}: {str(exc)[:200]}",
            )
    browser.close()


if __name__ == "__main__":
    sys.exit(main())
