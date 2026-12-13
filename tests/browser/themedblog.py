"""The blog with the theme directory named by ``HINOKI_VERIFY_THEME``, for
``tests/browser/verify.py --theme PATH``: its admin uses the theme, and a ui
page at ``/ui/report`` is rendered with it too. ``verify.py`` serves it from
``examples/blog`` with ``hinoki serve themedblog:app``."""

import os
from pathlib import Path

from blog.apps.blog.adminsite import site
from blog.main import app

from hinoki import http, ui

THEME = Path(os.environ["HINOKI_VERIFY_THEME"]).resolve()

site.use_theme(THEME, "HINOKI_VERIFY_THEME")
pages = ui.PageRenderer(site="Blog", theme=THEME)


@http.get("/ui/report", renderers=[pages])
async def report() -> ui.Page:
    return ui.Page(
        ui.Stats(ui.Stat("Posts", 12), ui.Stat("Drafts", 2, tone=ui.Tone.WARN)),
        ui.Section(
            "Latest",
            ui.Table(
                ["Title", "State"],
                [
                    [ui.Link("Native routing", "/admin/posts"), "published"],
                    ["A very long title that has to wrap on a narrow phone", "draft"],
                ],
                caption="Posts",
            ),
        ),
        ui.Text("Rendered with the theme under test."),
        title="Report",
        subtitle="A ui page",
    )


app.include(pages, report)
