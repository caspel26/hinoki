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

Or let ``verify.py`` start a disposable server per theme without editing
``examples/blog/blog/apps/blog/adminsite.py``::

    uvx --from playwright python tests/browser/verify.py --theme all

Checks run in every engine (Chromium, Firefox, WebKit): the Swagger UI and ReDoc
pages render the application's document; the admin lists, searches, validates,
creates, edits and deletes through real form submissions; a forged CSRF token is
refused; there is no horizontal page scroll at 1440x900, 390x844, 360x740 and
320x640; every input has a label; the skip link, bulk select-all, confirmation
page, drawer/edit form and FK select keyboard paths work; focus is visible.
Screenshots (Chromium only) go to --out. Exit status is 1 on any failure.
"""

import argparse
import contextlib
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, BrowserContext, Page, expect, sync_playwright

USER = os.environ.get("BLOG_ADMIN_USER", "demo")
PASSWORD = os.environ.get("BLOG_ADMIN_PASSWORD", "")
THEMES = ("studio", "console", "paper", "bento")
VIEWPORTS = {
    "desktop": (1440, 900),
    "phone": (390, 844),
    "short": (360, 740),
    "narrow": (320, 640),
}
REPO_ROOT = Path(__file__).resolve().parents[2]
BLOG_DIR = REPO_ROOT / "examples" / "blog"
FAILURES: list[str] = []
UNVERIFIED: list[str] = []

PREPARE_SCRIPT = """
import asyncio
import os
from pathlib import Path
import hinoki.admin.users.migrations as admin_migrations
from hinoki.admin.users.service import AdminAccounts
from hinoki.crypto import PasswordHasher
from hinoki.db import Database
from hinoki.orm import migrator, use_database
from blog.apps.blog.seed import seed

async def prepare(url: str, username: str, password: str) -> None:
    await seed(url)
    database = await Database.connect(url, max_size=2)
    hasher = PasswordHasher(memory_kib=64, time_cost=1, allow_weak=True)
    accounts = AdminAccounts(hasher=hasher)
    try:
        await migrator.apply(
            database, Path(admin_migrations.__file__).parent, namespace="admin"
        )
        with use_database(database):
            await accounts.create_user(username, password, superuser=True)
    finally:
        hasher.close()
        database.close()

asyncio.run(
    prepare(
        os.environ["BLOG_DATABASE__URL"],
        os.environ["VERIFY_USER"],
        os.environ["VERIFY_PASSWORD"],
    )
)
"""

SERVE_SCRIPT = """
import os
from blog.apps.blog.adminsite import site

site.use_theme(os.environ["VERIFY_THEME"])
from blog.main import app, BlogSettings

port = int(os.environ["VERIFY_PORT"])
server_kind = os.environ.get("VERIFY_SERVER", "kiso")
if server_kind == "granian":
    import asyncio
    from granian.constants import Interfaces
    from granian.server.embed import Server

    asyncio.run(
        Server(
            app,
            address="127.0.0.1",
            port=port,
            interface=Interfaces.ASGI,
        ).serve()
    )
else:
    from hinoki.serve import run_inline

    settings = BlogSettings.load()
    raise SystemExit(run_inline(app, ("127.0.0.1", port), settings.server))
"""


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


def clipped_row_titles(page: Page) -> list[str]:
    return list(
        page.evaluate(
            """() => [...document.querySelectorAll('.hn-list-cards a.hn-rowlink, .hn-list-rows a.hn-rowlink')]
              .filter(link => {
                const row = link.closest('tr');
                const bounds = row.getBoundingClientRect();
                const range = document.createRange();
                range.selectNodeContents(link);
                return [...range.getClientRects()].some(rect =>
                  rect.left < bounds.left - 1 || rect.right > bounds.right + 1);
              })
              .map(link => link.textContent || '')"""
        )
    )


def layout(ctx: BrowserContext, base: str, shots: Path | None, name: str) -> None:
    del shots
    print(f"  [{name}] responsive layout")
    page = ctx.new_page()
    for label, size in VIEWPORTS.items():
        page.set_viewport_size({"width": size[0], "height": size[1]})
        for path in ("/admin", "/admin/posts", "/admin/posts/add"):
            page.goto(base + path)
            where = f"{label} {size[0]}x{size[1]} {path}"
            check(not overflow(page), f"{where}: no horizontal page scroll")
            check(unlabeled(page) == [], f"{where}: every input has a label")
            if (
                path == "/admin/posts"
                and page.locator('html[data-theme="bento"]').count()
            ):
                check(
                    clipped_row_titles(page) == [],
                    f"{where}: card titles fit inside their cards",
                )
    page.close()


def docs(ctx: BrowserContext, base: str, shots: Path | None, name: str) -> None:
    print(f"  [{name}] API documentation")
    page = ctx.new_page()
    page.set_viewport_size(
        {"width": VIEWPORTS["desktop"][0], "height": VIEWPORTS["desktop"][1]}
    )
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
    page.close()


def flow(ctx: BrowserContext, base: str, shots: Path | None, name: str) -> None:
    print(f"  [{name}] admin round trip")
    page = ctx.new_page()
    page.set_viewport_size(
        {"width": VIEWPORTS["desktop"][0], "height": VIEWPORTS["desktop"][1]}
    )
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


def has_focus_indicator(page: Page) -> bool:
    return bool(
        page.evaluate(
            """() => {
              const el = document.activeElement;
              if (!el) return false;
              const candidates = [el];
              const wrap = el.closest('.hn-search, .hn-gsearch');
              if (wrap) candidates.push(wrap);
              return candidates.some(node => {
                const style = getComputedStyle(node);
                return style.outlineStyle !== 'none'
                  && style.outlineStyle !== ''
                  && parseFloat(style.outlineWidth) > 0;
              });
            }"""
        )
    )


def tab_to(page: Page, selector: str, limit: int = 40) -> bool:
    for _ in range(limit):
        page.keyboard.press("Tab")
        if page.evaluate(
            "(sel) => document.activeElement && document.activeElement.matches(sel)",
            selector,
        ):
            return True
    return False


def keyboard_bulk_and_confirm(page: Page, base: str) -> None:
    page.goto(f"{base}/admin/posts")
    total_rows = page.locator("[data-hn-select-row]").count()
    check(
        tab_to(page, "[data-hn-select-all]"),
        "select-all checkbox is reachable by Tab",
    )
    check(has_focus_indicator(page), "select-all checkbox has visible focus")
    page.keyboard.press("Space")
    check(
        page.locator("[data-hn-select-row]:checked").count() == total_rows
        and total_rows > 0,
        "Space on select-all checks every row",
    )
    expect(page.locator("[data-hn-bulkbar]")).to_be_visible()
    check(
        page.locator("[data-hn-selected-count]").inner_text() == str(total_rows),
        "bulk bar shows selected row count",
    )
    page.keyboard.press("Space")
    check(
        page.locator("[data-hn-select-row]:checked").count() == 0,
        "second Space on select-all unchecks every row",
    )
    check(
        not page.locator("[data-hn-bulkbar]").is_visible(),
        "bulk bar hides when selection is cleared",
    )

    # Select one row by keyboard, open confirmation page, verify buttons and Cancel.
    check(
        tab_to(page, "[data-hn-select-row]"),
        "first row checkbox is reachable by Tab",
    )
    page.keyboard.press("Space")
    expect(page.locator("[data-hn-bulkbar]")).to_be_visible()
    page.locator("[data-hn-bulkbar] button[type=submit]").first.focus()
    page.keyboard.press("Enter")
    expect(page.locator("form.hn-confirm")).to_be_visible()
    check(
        tab_to(page, "form.hn-confirm button[type=submit]"),
        "confirmation submit button is reachable by Tab",
    )
    check(has_focus_indicator(page), "confirmation submit button has visible focus")
    check(
        tab_to(page, "form.hn-confirm a.hn-btn", limit=5),
        "confirmation Cancel link is reachable by Tab",
    )
    check(has_focus_indicator(page), "confirmation Cancel link has visible focus")
    page.keyboard.press("Enter")
    page.wait_for_url("**/admin/posts*")
    check(
        page.locator("form.hn-confirm").count() == 0,
        "Enter on Cancel leaves the confirmation page",
    )


def keyboard_drawer_and_fk(page: Page, base: str) -> None:
    page.goto(f"{base}/admin/posts")
    check(tab_to(page, "a.hn-rowlink"), "first row link is reachable by Tab")
    check(has_focus_indicator(page), "row link has visible focus")
    with page.expect_navigation():
        page.keyboard.press("Enter")
    if page.locator("aside.hn-drawer").count() == 1:
        expect(page.locator("aside.hn-drawer")).to_be_visible()
        check(
            bool(
                page.evaluate(
                    "document.activeElement && document.activeElement.closest('.hn-drawer') !== null"
                )
            ),
            "opening the drawer moves focus into it",
        )
        with page.expect_navigation():
            page.keyboard.press("Escape")
        check(
            page.locator("aside.hn-drawer").count() == 0,
            "Escape closes the drawer",
        )
    else:
        expect(page.locator("form.hn-form")).to_be_visible()
        check(
            tab_to(page, "#f-title"),
            "edit page form input is reachable by Tab",
        )
        check(has_focus_indicator(page), "edit page input has visible focus")

    # FK select (and autocomplete search widget if rendered in example data).
    page.goto(f"{base}/admin/posts/add")
    check(tab_to(page, "#f-author_id"), "FK Author select is reachable by Tab")
    check(has_focus_indicator(page), "FK Author select has visible focus")
    option_count = page.locator("#f-author_id option").count()
    check(option_count >= 2, "FK Author select exposes target options")
    page.locator("#f-author_id").select_option(index=1)
    check(
        page.locator("#f-author_id").input_value() != "",
        "FK Author select chooses a target option",
    )
    fk_search = page.locator("input[name^='q_'], input[name^='link_q_']")
    if fk_search.count() > 0:
        check(
            tab_to(page, "input[name^='q_'], input[name^='link_q_']"),
            "FK search input is reachable by Tab",
        )
        check(has_focus_indicator(page), "FK search input has visible focus")


def keyboard(ctx: BrowserContext, base: str, shots: Path | None, name: str) -> None:
    del shots
    print(f"  [{name}] keyboard")
    page = ctx.new_page()
    page.set_viewport_size(
        {"width": VIEWPORTS["desktop"][0], "height": VIEWPORTS["desktop"][1]}
    )
    page.goto(f"{base}/admin/posts")
    page.keyboard.press("Tab")
    check(
        page.evaluate("document.activeElement.className") == "hn-skip",
        "first Tab reaches the skip link",
    )
    check(has_focus_indicator(page), "skip link has visible focus")
    page.keyboard.press("Enter")
    check(
        page.evaluate("document.activeElement.id") == "main",
        "the skip link moves focus to the content",
    )
    check(tab_to(page, "#hn-q", limit=15), "the list search field is reachable by Tab")
    check(has_focus_indicator(page), "the focused field is highlighted")
    page.keyboard.type("Typed")
    page.keyboard.press("Enter")
    page.wait_for_url("**/admin/posts?q=Typed*")
    check("q=Typed" in page.url, "Enter submits the search form")
    page.keyboard.press("Control+k")
    check(
        page.evaluate("document.activeElement.id") == "hn-gq",
        "Ctrl+K focuses the global search",
    )
    keyboard_bulk_and_confirm(page, base)
    keyboard_drawer_and_fk(page, base)
    page.close()


def toggle(ctx: BrowserContext, base: str, shots: Path | None, name: str) -> None:
    del shots
    print(f"  [{name}] colour scheme toggle")
    page = ctx.new_page()
    page.set_viewport_size(
        {"width": VIEWPORTS["desktop"][0], "height": VIEWPORTS["desktop"][1]}
    )
    page.goto(f"{base}/admin")
    before = page.evaluate("getComputedStyle(document.body).backgroundColor")
    page.locator("[data-hn-theme-toggle]").click()
    after = page.evaluate("getComputedStyle(document.body).backgroundColor")
    check(before != after, "the toggle switches light and dark")
    page.reload()
    check(
        page.evaluate("getComputedStyle(document.body).backgroundColor") == after,
        "the choice is remembered",
    )
    page.evaluate("localStorage.removeItem('hinoki-admin-mode')")
    page.close()


def dark(ctx: BrowserContext, base: str, shots: Path | None, name: str) -> None:
    print(f"  [{name}] dark scheme")
    page = ctx.new_page()
    page.set_viewport_size(
        {"width": VIEWPORTS["desktop"][0], "height": VIEWPORTS["desktop"][1]}
    )
    page.emulate_media(color_scheme="light")
    page.goto(f"{base}/admin/posts")
    light_bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
    page.emulate_media(color_scheme="dark")
    page.goto(f"{base}/admin/posts")
    background = page.evaluate("getComputedStyle(document.body).backgroundColor")
    check(background != light_bg, "dark mode changes the background")
    if shots:
        theme = page.locator("html").get_attribute("data-theme") or "admin"
        page.screenshot(path=str(shots / f"admin-{theme}-dark.png"))
    page.close()


def record_page(ctx: BrowserContext, base: str, shots: Path | None, name: str) -> None:
    print(f"  [{name}] record page")
    for scheme in ("light", "dark"):
        for label, size in VIEWPORTS.items():
            page = ctx.new_page()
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


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_ready(base: str, proc: subprocess.Popen[str], timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            output = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(
                f"blog server exited early ({proc.returncode}): {output}"
            )
        try:
            with urllib.request.urlopen(f"{base}/health", timeout=1.0) as resp:
                if resp.status == 200:
                    return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f"blog server at {base} did not become ready within {timeout}s")


@contextlib.contextmanager
def managed_server(theme: str, password: str, server: str = "kiso") -> Iterator[str]:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    tmp_dir = BLOG_DIR / f".verify-tmp-{os.getpid()}-{theme}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    db_path = tmp_dir / "blog.sqlite3"
    env = {
        **os.environ,
        "BLOG_DATABASE__URL": f"sqlite://{db_path}",
        "BLOG_ADMIN__SECRET": secrets.token_urlsafe(48),
        "BLOG_ALLOWED_HOSTS": "127.0.0.1,localhost",
        "VERIFY_THEME": theme,
        "VERIFY_PORT": str(port),
        "VERIFY_USER": USER,
        "VERIFY_PASSWORD": password,
        "VERIFY_SERVER": server,
    }
    cmd = ["uv", "run", "--locked", "--no-sync", "python", "-c"]
    proc: subprocess.Popen[str] | None = None
    try:
        subprocess.run(
            [*cmd, PREPARE_SCRIPT],
            cwd=BLOG_DIR,
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        proc = subprocess.Popen(
            [*cmd, SERVE_SCRIPT],
            cwd=BLOG_DIR,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        wait_ready(base, proc)
        yield base
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def expand_themes(requested: list[str] | None) -> list[str]:
    if not requested:
        return []
    seen: list[str] = []
    for item in requested:
        names = THEMES if item == "all" else (item,)
        for name in names:
            if name not in seen:
                seen.append(name)
    return seen


def run_suite(
    playwright: Any,
    engines: list[str],
    base: str,
    out: Path | None,
    expected_theme: str | None = None,
) -> None:
    for name in engines:
        run_engine(playwright, name, base, out, expected_theme)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="")
    parser.add_argument(
        "--theme",
        nargs="+",
        choices=[*THEMES, "all"],
        default=None,
        help="Verify one or more built-in themes (starts a disposable server unless --base is set).",
    )
    parser.add_argument(
        "--server",
        choices=["kiso", "granian"],
        default="kiso",
        help="Server used when --theme starts a disposable blog server.",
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
    return parser


def execute_runs(args: argparse.Namespace, themes: list[str], out: Path | None) -> None:
    global PASSWORD  # noqa: PLW0603
    with sync_playwright() as playwright:
        if themes and not args.base:
            PASSWORD = PASSWORD or "verify-demo-password-123"
            for theme in themes:
                print(f"=== theme: {theme} ===")
                with managed_server(theme, PASSWORD, args.server) as base:
                    run_suite(playwright, args.engines, base, out, theme)
            return
        base = args.base or "http://127.0.0.1:8765"
        expected = themes[0] if themes else None
        run_suite(playwright, args.engines, base, out, expected)


def main() -> int:
    args = build_parser().parse_args()
    out = Path(args.out) if args.out else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    themes = expand_themes(args.theme)
    if args.base and len(themes) > 1:
        print(
            "error: --base can only be combined with a single --theme", file=sys.stderr
        )
        return 2
    execute_runs(args, themes, out)
    print(f"\n{len(FAILURES)} failure(s); engines not verified: {UNVERIFIED or 'none'}")
    return 1 if (FAILURES or (args.strict and UNVERIFIED)) else 0


def run_engine(
    playwright: Any,
    name: str,
    base: str,
    out: Path | None,
    expected_theme: str | None = None,
) -> None:
    print(f"== {name}")
    try:
        browser = getattr(playwright, name).launch()
    except Exception as exc:
        first = str(exc).strip().splitlines()[0][:120] if str(exc).strip() else ""
        print(f"  NOT VERIFIED: {name} could not start ({first})")
        UNVERIFIED.append(name)
        return
    signed_in = context(browser, base, VIEWPORTS["desktop"])
    if expected_theme:
        page = signed_in.new_page()
        page.goto(f"{base}/admin")
        actual = page.locator("html").get_attribute("data-theme")
        check(
            actual == expected_theme,
            f"server renders expected theme {expected_theme!r} (got {actual!r})",
        )
        page.close()
    shots = out if name == "chromium" else None
    for step in (docs, layout, flow, keyboard, toggle, dark, record_page):
        try:
            step(signed_in, base, shots, name)
        except Exception as exc:
            check(
                False,
                f"{step.__name__} raised {type(exc).__name__}: {str(exc)[:200]}",
            )
    signed_in.close()
    browser.close()


if __name__ == "__main__":
    sys.exit(main())
