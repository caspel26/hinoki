"""Hardening tests for ``hinoki.ui`` pages, blocks, templates and ``ui.use``."""

from __future__ import annotations

from pathlib import Path

import pytest

from hinoki import Hinoki, http, ui
from hinoki.testing import ASGIClient
from hinoki.ui.page import CONTENT_SECURITY_POLICY
from hinoki.ui.templates import Raw, TemplateError, Templates


def _prepared_renderer(**kwargs: object) -> ui.PageRenderer:
    renderer = ui.PageRenderer(**kwargs)  # type: ignore[arg-type]
    renderer.prepare()
    return renderer


# -- 1. Document-level control & compact conditional blocks --------------------


def test_head_title_separate_from_h1_and_heading_false() -> None:
    pages = _prepared_renderer(site="App")
    separate = pages.document(
        ui.Page(
            ui.Text("Try signing in again."),
            title="We couldn't sign you in",
            head_title="Login Failed",
        )
    )
    assert "<title>Login Failed · App</title>" in separate
    assert "<h1>We couldn&#x27;t sign you in</h1>" in separate

    explicit_none = ui.Page(ui.Text("Body"), title="Explicit None", head_title=None)
    assert explicit_none.head_title == ""
    assert "<title>Explicit None · App</title>" in pages.document(explicit_none)

    with pytest.raises(TypeError, match="head_title must be a str or None"):
        ui.Page(title="Bad", head_title=123)  # type: ignore[arg-type]

    no_heading = pages.document(
        ui.Page(
            ui.Text("Custom heading only"),
            title="Callback",
            heading=False,
            body_class="standalone error",
        )
    )
    assert "<title>Callback · App</title>" in no_heading
    assert "<h1>" not in no_heading
    assert '<body class="standalone error">' in no_heading


def test_body_class_validation() -> None:
    with pytest.raises(ValueError, match="css_class"):
        ui.Page(title="Bad", body_class='err" onclick="x()')
    with pytest.raises(TypeError, match="heading must be a bool"):
        ui.Page(title="Bad", heading="no")  # type: ignore[arg-type]


def test_compact_conditional_blocks_in_page_and_section() -> None:
    pages = _prepared_renderer()
    retry = False
    show_note = True
    page = ui.Page(
        ui.Notice("Signed out", "info"),
        retry and ui.Link("Try again", "/"),
        None,
        ui.Section(
            "Details",
            show_note and ui.Text("Visible"),
            False,
            None,
        ),
        title="Status",
    )
    assert len(page.blocks) == 2
    html = pages.document(page)
    assert "Signed out" in html
    assert "Visible" in html
    assert "Try again" not in html

    with pytest.raises(TypeError, match="not a block"):
        ui.Page(True, title="Bad")  # type: ignore[arg-type]


# -- 2. CSS classes and safe HTML attributes on blocks -------------------------


def test_blocks_accept_css_class_and_safe_attrs() -> None:
    pages = _prepared_renderer()
    page = ui.Page(
        ui.Text("Lead", css_class="lead muted", attrs={"data-kind": "intro"}),
        ui.Notice("Oops", "error", css_class="container error", attrs={"id": "err-1"}),
        ui.Section(
            "Info",
            ui.Details({"A": 1}, css_class="compact", attrs={"aria-label": "Summary"}),
            ui.Table(["K"], [["V"]], css_class="striped", attrs={"data-rows": "1"}),
            ui.Stats(ui.Stat("Total", 5), css_class="kpi", attrs={"data-kpi": "yes"}),
            css_class="card-wide",
            attrs={"data-section": "main"},
        ),
        ui.Link("Retry", "/", css_class="retry", attrs={"data-action": "retry"}),
        title="Styled",
    )
    html = pages.document(page)
    assert '<p class="hn-page-text lead muted" data-kind="intro">Lead</p>' in html
    assert 'class="hn-notice hn-tone-danger container error"' in html
    assert 'id="err-1"' in html
    assert 'class="hn-card hn-panel card-wide"' in html
    assert 'data-section="main"' in html
    assert 'class="hn-details compact" aria-label="Summary"' in html
    assert 'class="hn-scroll striped"' in html
    assert 'data-rows="1"' in html
    assert 'class="hn-stats kpi"' in html
    assert 'data-kpi="yes"' in html
    assert '<a class="hn-rowlink retry" href="/" data-action="retry">Retry</a>' in html


@pytest.mark.parametrize("bad_attr", ["onclick", "style", "href", "src", "onfocus"])
def test_unsafe_block_attrs_are_refused(bad_attr: str) -> None:
    with pytest.raises(ValueError, match="not an allowed HTML attribute"):
        ui.Text("hi", attrs={bad_attr: "x"})


def test_invalid_block_css_class_is_refused() -> None:
    with pytest.raises(ValueError, match="css_class"):
        ui.Link("x", "/", css_class="bad<class>")


def test_block_attrs_override_default_root_attributes_without_duplication() -> None:
    pages = _prepared_renderer()
    notice_html = pages.fragment(
        ui.Notice("Saved", "error", attrs={"role": "status", "id": "n-1"})
    )
    assert notice_html.count("role=") == 1
    assert 'role="status"' in notice_html
    assert 'role="alert"' not in notice_html

    table_html = pages.fragment(
        ui.Table(
            ["K"],
            [["V"]],
            caption="Default",
            attrs={
                "tabindex": "-1",
                "role": "presentation",
                "aria-label": "Custom table",
            },
        )
    )
    root_tag = table_html.split(">", 1)[0]
    assert root_tag.count("tabindex=") == 1
    assert root_tag.count("role=") == 1
    assert root_tag.count("aria-label=") == 1
    assert 'tabindex="-1"' in root_tag
    assert 'role="presentation"' in root_tag
    assert 'aria-label="Custom table"' in root_tag


# -- 3. mailto: and tel: links -------------------------------------------------


def test_mailto_and_tel_links_render_while_unsafe_schemes_stay_text() -> None:
    pages = _prepared_renderer()
    html = pages.document(
        ui.Page(
            ui.Link("Support", "mailto:support@example.com?subject=Help"),
            ui.Link("Call", "tel:+3902123456"),
            ui.Link("Docs", "https://example.com/docs"),
            ui.Link("BadJS", "javascript:alert(1)"),
            ui.Link("EmptyMail", "mailto:"),
            title="Contact",
        )
    )
    assert (
        '<a class="hn-rowlink" href="mailto:support@example.com?subject=Help">'
        "Support</a>"
    ) in html
    assert '<a class="hn-rowlink" href="tel:+3902123456">Call</a>' in html
    assert (
        '<a class="hn-rowlink" href="https://example.com/docs" '
        'rel="noopener noreferrer">Docs</a>'
    ) in html
    assert "javascript:alert" not in html
    assert "BadJS" in html
    assert 'href="mailto:"' not in html
    assert "EmptyMail" in html


# -- 4. Icons on demand & minimal mode -----------------------------------------


def test_icons_used_and_minimal_mode_shrink_standalone_pages() -> None:
    full = _prepared_renderer()
    used = _prepared_renderer(icons="used")
    none_icons = _prepared_renderer(icons="none")
    minimal = _prepared_renderer(minimal=True)

    plain = ui.Page(ui.Text("Hello"), title="Plain")
    full_html = full.document(plain)
    used_html = used.document(plain)
    none_html = none_icons.document(plain)
    min_html = minimal.document(plain)

    assert len(full_html.encode()) > 10_000
    assert len(used_html.encode()) < 1_000
    assert "<svg" not in used_html
    assert "<svg" not in none_html
    assert "/_ui/studio.css" in used_html
    assert "/_ui/studio.css" not in min_html

    with_notice = ui.Page(ui.Notice("Alert", "error"), title="Err")
    notice_html = used.document(with_notice)
    assert 'id="i-circle-alert"' in notice_html
    assert 'id="i-arrow-down-up"' not in notice_html
    assert len(notice_html.encode()) < 2_000

    with pytest.raises(ValueError, match="icons must be one of"):
        ui.PageRenderer(icons="bogus")  # type: ignore[arg-type]


# -- 5. Deterministic ui.use checks at startup / tests -------------------------


def test_check_uses_catches_unknown_component_param_and_missing_required(
    tmp_path: Path,
) -> None:
    comp_dir = tmp_path / "components"
    comp_dir.mkdir()
    (comp_dir / "LoginError.html").write_text(
        '<p>{{ message }}</p>{% if retry %}<a href="/">Retry</a>{% endif %}',
        encoding="utf-8",
    )

    good_py = tmp_path / "good_views.py"
    good_py.write_text(
        "from hinoki import ui\n"
        "def ok():\n"
        "    return ui.use('LoginError', message='Failed', retry=True)\n",
        encoding="utf-8",
    )

    bad_py = tmp_path / "bad_views.py"
    bad_py.write_text(
        "from hinoki import ui\n"
        "def typo_name():\n"
        "    return ui.use('LoginnError', message='x')\n"
        "def typo_kw():\n"
        "    return ui.use('LoginError', mesage='x')\n"
        "def missing_req():\n"
        "    return ui.use('LoginError', retry=True)\n",
        encoding="utf-8",
    )

    # Works deterministically without a running Hinoki app or live WeakSet.
    renderer = ui.PageRenderer(templates=tmp_path)
    ui.check_uses(good_py, renderer)

    with pytest.raises(TemplateError) as exc_info:
        ui.check_uses(bad_py, renderer)
    codes = [p[1] for p in exc_info.value.problems]
    assert "unknown_component" in codes
    assert "unknown_parameter" in codes
    assert "missing_parameter" in codes

    # Also enforced at startup when passed to PageRenderer(check_uses=...).
    startup_renderer = ui.PageRenderer(templates=tmp_path, check_uses=[bad_py])
    with pytest.raises(TemplateError):
        startup_renderer.prepare()


# -- 6. Template "is none" / "is not none" (0 must not become em dash) ---------


def test_template_is_none_preserves_zero_and_falsy_values(tmp_path: Path) -> None:
    comp_dir = tmp_path / "components"
    comp_dir.mkdir()
    (comp_dir / "CellVal.html").write_text(
        "<td>{% if val is none %}—{% else %}{{ val }}{% endif %}</td>",
        encoding="utf-8",
    )
    (comp_dir / "CellNotNone.html").write_text(
        "<td>{% if val is not none %}{{ val }}{% else %}—{% endif %}</td>",
        encoding="utf-8",
    )
    (comp_dir / "ElifNone.html").write_text(
        "<p>{% if primary is not none %}{{ primary }}"
        "{% elif fallback is not none %}{{ fallback }}"
        "{% else %}—{% endif %}</p>",
        encoding="utf-8",
    )
    pages = _prepared_renderer(templates=tmp_path, icons="none")

    # val is optional because both branches guard it
    assert pages.prepared.templates.parameters("CellVal") == {"val": False}
    assert pages.prepared.templates.parameters("CellNotNone") == {"val": False}

    assert "<td>—</td>" in pages.fragment(ui.use("CellVal", val=None))
    assert "<td>0</td>" in pages.fragment(ui.use("CellVal", val=0))
    assert "<td>false</td>" in pages.fragment(ui.use("CellVal", val=False))
    assert "<td></td>" in pages.fragment(ui.use("CellVal", val=""))

    assert "<td>—</td>" in pages.fragment(ui.use("CellNotNone", val=None))
    assert "<td>0</td>" in pages.fragment(ui.use("CellNotNone", val=0))
    assert "<td>42</td>" in pages.fragment(ui.use("CellNotNone", val=42))

    assert "<p>0</p>" in pages.fragment(ui.use("ElifNone", primary=None, fallback=0))
    assert "<p>—</p>" in pages.fragment(ui.use("ElifNone", primary=None, fallback=None))


# -- 7. Partials and in-process hot reload -------------------------------------


def test_partials_and_in_process_reload(tmp_path: Path) -> None:
    comp_dir = tmp_path / "components"
    comp_dir.mkdir()
    comp_file = comp_dir / "Banner.html"
    comp_file.write_text('<div class="banner">v1: {{ msg }}</div>', encoding="utf-8")

    pages = _prepared_renderer(templates=tmp_path)
    part = pages.fragment(ui.use("Banner", msg="hello"), None, False)
    assert part == '<div class="banner">v1: hello</div>'
    assert "<!doctype" not in part

    resp = pages.respond_fragment(ui.use("Banner", msg="ok"), status=202)
    assert resp.status == 202
    headers = {k.decode().lower(): v.decode() for k, v in resp.headers}
    assert headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert headers["cache-control"] == "no-store"

    # Modify template on disk and reload in-process
    comp_file.write_text('<div class="banner">v2: {{ msg }}</div>', encoding="utf-8")
    pages.reload()
    v2 = pages.fragment(ui.use("Banner", msg="hello"))
    assert v2 == '<div class="banner">v2: hello</div>'

    # Invalid reload raises TemplateError and preserves the previous good state
    comp_file.write_text("{% if broken %}", encoding="utf-8")
    with pytest.raises(TemplateError):
        pages.reload()
    kept = pages.fragment(ui.use("Banner", msg="still-v2"))
    assert kept == '<div class="banner">v2: still-v2</div>'


# -- 8. CSP nonce handling for opt-in inline scripts ---------------------------


async def test_csp_nonce_on_route_and_respond() -> None:
    pages = ui.PageRenderer(minimal=True)

    @http.get("/redirect", renderers=[pages])
    async def redirect_page() -> ui.Page:
        return ui.Page(
            ui.Link("Open app", "/app"),
            title="Opening app",
            inline_scripts=['window.open("/app", "_self");'],
        )

    @http.get("/redirect-respond", renderers=[pages])
    async def redirect_respond() -> ui.Page | http.HTML:
        return pages.respond(
            ui.Page(
                ui.Link("Open app", "/app"),
                title="Opening app",
                inline_scripts=['window.open("/app", "_self");'],
            ),
            status=200,
        )

    @http.get("/plain", renderers=[pages])
    async def plain_page() -> ui.Page:
        return ui.Page(ui.Text("No scripts"), title="Plain")

    app = Hinoki(include=[pages, redirect_page, redirect_respond, plain_page])
    async with ASGIClient(app) as client:
        r1 = await client.get("/redirect")
        r2 = await client.get("/redirect")
        r3 = await client.get("/redirect-respond")
        r4 = await client.get("/plain")

    for res in (r1, r2, r3):
        csp = res.headers["content-security-policy"]
        assert "script-src 'self' 'nonce-" in csp
        nonce = csp.split("'nonce-")[1].split("'")[0]
        assert len(nonce) >= 16
        tag = f'<script nonce="{nonce}">window.open("/app", "_self");</script>'
        assert tag in res.body
        head, body = res.body.split("</head>", 1)
        assert tag not in head
        assert f"{tag}\n</body>" in body

    # Distinct nonces per response
    n1 = r1.headers["content-security-policy"].split("'nonce-")[1].split("'")[0]
    n2 = r2.headers["content-security-policy"].split("'nonce-")[1].split("'")[0]
    assert n1 != n2

    # Pages without inline_scripts keep strict CSP unchanged
    assert r4.headers["content-security-policy"] == CONTENT_SECURITY_POLICY


def test_inline_scripts_validation() -> None:
    with pytest.raises(TypeError, match="list of scripts"):
        ui.Page(title="Bad", inline_scripts="alert(1)")
    with pytest.raises(ValueError, match="</script"):
        ui.Page(title="Bad", inline_scripts=["x();</SCRIPT><script>y()"])
    with pytest.raises(ValueError, match="<!--"):
        ui.Page(title="Bad", inline_scripts=["<!-- comment"])


def test_document_body_scripts_slot_renders_before_body_close() -> None:
    rendered = Templates().component(
        "Document",
        lang="en",
        theme="studio",
        title="Slot",
        stylesheet="/site.css",
        scripts=Raw('<script src="/app.js" defer></script>\n'),
        sprite=Raw(""),
        children=Raw("<main>Hi</main>\n"),
        body_scripts=Raw('<script nonce="abc">init();</script>\n'),
    )
    head, body = rendered.split("</head>", 1)
    assert '<script src="/app.js" defer></script>' in head
    assert 'nonce="abc"' not in head
    assert '<script nonce="abc">init();</script>\n</body>' in body
