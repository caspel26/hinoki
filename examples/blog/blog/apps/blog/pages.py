"""A public HTML page built from the same block functions as the admin."""

from hinoki import http, ui

from .blocks import results, state
from .models import Post

LATEST = 10

pages = ui.PageRenderer(theme="paper", site="Blog")


@http.get("/published", renderers=[pages])
async def published() -> ui.Page:
    """The newest published posts, as an HTML page anyone may open."""
    found = await (
        Post.filter(published=True)
        .select_related("author")
        .order_by("-created_at", "-id")
        .limit(LATEST)
    )
    rows = [[post.title, post.author.name, state(post)] for post in found]
    return ui.Page(
        results(("Title", "Author", "State"), rows, empty="Nothing yet.", limit=LATEST),
        title="Published posts",
    )
