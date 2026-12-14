"""What the Blog application serves (shared by ``main.py`` and the tests)."""

from hinoki import Includable, Mount

from .apps.blog.adminsite import site
from .apps.blog.api import Posts, Tags, health
from .apps.blog.pages import pages, published

routes: list[Includable] = [
    health,
    Posts,
    Tags,
    pages,
    published,
    Mount("/admin", site),
]
