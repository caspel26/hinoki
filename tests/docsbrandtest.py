"""Branding of the OpenAPI document and the Swagger UI / ReDoc pages."""

from pathlib import Path

import pytest

from hinoki import Hinoki, http
from hinoki.docsui import brand as branding
from hinoki.settings import AppSettings, DocsBrand, DocsContact, DocsLicense
from tests.harness import Client, Pool

HOSTILE = '<script>alert(1)</script>"&'


@http.get("/ping")
def ping(request: http.Request) -> dict[str, str]:
    return {"pong": "yes"}


def brand(**fields: object) -> DocsBrand:
    base: dict[str, object] = {
        "title": "NSS Platform API",
        "logo": "/static/logo.svg",
        "favicon": "/static/favicon.ico",
        "accent_color": "#0b5fff",
        "logo_background": "#ffffff",
        "font_family": "Inter, sans-serif",
        "css": "/static/docs.css",
        "footer": "Internal use",
        "description_markdown": "Intro **text**",
        "contact": DocsContact(name="Team", email="team@example.test"),
        "license": DocsLicense(name="MIT", identifier="MIT"),
    }
    return DocsBrand(**{**base, **fields})  # type: ignore[arg-type]


def app(docs_brand: DocsBrand | None, **options: object) -> Hinoki:
    result = Hinoki(
        openapi_url="/openapi.json",
        docs_url="/docs",
        redoc_url="/redoc",
        docs_brand=docs_brand,
        **options,  # type: ignore[arg-type]
    )
    result.include(ping)
    return result


async def text(client: Client, path: str) -> str:
    reply = await client.request("GET", path)
    assert reply.status == 200, path
    return reply.body if isinstance(reply.body, str) else str(reply.body)


@pytest.mark.parametrize("version", ["3.1", "3.2"])
def test_document_info_and_logo_leave_the_rest_untouched(version: str) -> None:
    plain = app(None, openapi_version=version).openapi()
    branded = app(brand(), openapi_version=version).openapi()
    info = branded["info"]
    assert info["title"] == "NSS Platform API"
    assert info["description"] == "Intro **text**"
    assert info["contact"] == {"name": "Team", "email": "team@example.test"}
    assert info["license"] == {"name": "MIT", "identifier": "MIT"}
    assert info["x-logo"] == {
        "url": "/static/logo.svg",
        "altText": "NSS Platform API",
        "backgroundColor": "#ffffff",
    }
    assert branded["openapi"] == plain["openapi"]
    assert {k: v for k, v in branded.items() if k != "info"} == {
        k: v for k, v in plain.items() if k != "info"
    }
    assert list(branded["paths"]) == list(plain["paths"])


async def test_unbranded_pages_are_unchanged(pool: Pool) -> None:
    unset = await pool.start(app(None))
    empty = await pool.start(app(DocsBrand()))
    for path in ("/docs", "/redoc", "/docs/assets/init.js", "/redoc/assets/init.js"):
        assert await text(unset, path) == await text(empty, path)
    assert (await unset.request("GET", "/docs/assets/brand.css")).status == 404
    assert "<title>API documentation</title>" in await text(unset, "/docs")
    assert "{disableTelemetry: true}" in await text(unset, "/redoc/assets/init.js")


async def test_viewer_pages_carry_the_brand(pool: Pool) -> None:
    client = await pool.start(app(brand()))
    for path in ("/docs", "/redoc"):
        html = await text(client, path)
        assert "<title>NSS Platform API</title>" in html
        assert '<link rel="icon" href="/static/favicon.ico">' in html
        assert '<img src="/static/logo.svg" alt="">' in html
        assert 'href="/static/docs.css"' in html
        assert "Internal use</footer>" in html
        assert "<script>" not in html
        assert html.index("brand.css") < html.index("/static/docs.css")
    css = await text(client, "/docs/assets/brand.css")
    assert "#0b5fff" in css and "Inter, sans-serif" in css
    assert ".swagger-ui .btn.execute" in css
    init = await text(client, "/redoc/assets/init.js")
    assert '"primary":{"main":"#0b5fff"}' in init
    assert '"fontFamily":"Inter, sans-serif"' in init


async def test_hostile_text_is_escaped_and_the_policy_is_unchanged(
    pool: Pool,
) -> None:
    plain = await pool.start(app(None))
    client = await pool.start(app(brand(title=HOSTILE, footer=HOSTILE)))
    for path in ("/docs", "/redoc"):
        html = await text(client, path)
        assert "<script>alert" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;&quot;&amp;" in html
        before = (await plain.request("GET", path)).headers
        after = (await client.request("GET", path)).headers
        assert after["content-security-policy"] == before["content-security-policy"]


async def test_head_answers_like_get_for_brand_pages(pool: Pool) -> None:
    client = await pool.start(app(brand()))
    for path in ("/docs", "/redoc/assets/brand.css", "/docs/assets/brand.css"):
        get = await client.request("GET", path)
        head = await client.request("HEAD", path)
        assert head.status == get.status == 200 and head.body is None
        assert head.headers["content-length"] == get.headers["content-length"]
        assert head.headers["x-request-id"] != get.headers["x-request-id"]


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"logo": "https://cdn.example.test/logo.svg"}, "another origin is refused"),
        ({"favicon": "//cdn.example.test/f.ico"}, "another origin is refused"),
        ({"css": "static/docs.css"}, "path of this site"),
        ({"css": "/static/docs.js"}, "must name a .css file"),
        ({"logo": "/static/../logo.svg"}, "path of this site"),
        ({"accent_color": "red; background:url(x)"}, "hex colour"),
        ({"font_family": "x}</style>"}, "font names"),
        (
            {
                "license": DocsLicense(
                    name="MIT", identifier="MIT", url="https://x.test/"
                )
            },
            "not both",
        ),
        ({"contact": DocsContact(url="javascript:alert(1)")}, r"http\(s\) URL"),
        ({"license": DocsLicense(name="X", url="/terms")}, r"license.url must be"),
        ({"font_family": "Inter'"}, "font names"),
    ],
)
def test_a_bad_brand_is_refused_at_startup(
    fields: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        Hinoki(docs_brand=brand(**fields))


def test_settings_set_the_brand_and_the_argument_wins() -> None:
    settings = AppSettings.load(
        env={"DOCS__BRAND__TITLE": "From settings", "DOCS__BRAND__LOGO": "/l.svg"}
    )
    assert Hinoki(settings=settings).docs_brand == DocsBrand(
        title="From settings", logo="/l.svg"
    )
    assert Hinoki(settings=settings, docs_brand=brand()).docs_brand == brand()
    assert Hinoki(settings=settings, docs_brand=None).docs_brand is None


def test_check_reports_a_missing_file_and_a_brand_without_viewers(
    tmp_path: Path,
) -> None:
    (tmp_path / "logo.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    ok = Hinoki(docs_brand=DocsBrand(logo="/static/logo.svg"))
    ok.include(http.Static("/static", tmp_path))
    (none,) = branding.problems(ok)
    assert "both None" in none and "set docs_url or redoc_url" in none
    cached = Hinoki(
        openapi_url="/openapi.json",
        docs_url="/docs",
        docs_brand=DocsBrand(logo="/static/logo.svg?v=3"),
    )
    cached.include(http.Static("/static", tmp_path))
    assert branding.problems(cached) == []
    broken = Hinoki(
        openapi_url="/openapi.json",
        docs_url="/docs",
        docs_brand=DocsBrand(logo="/static/logo.svg", favicon="/static/none.ico"),
    )
    broken.include(http.Static("/static", tmp_path))
    found = branding.problems(broken)
    assert len(found) == 1
    assert "favicon /static/none.ico" in found[0] and "fix the path" in found[0]
