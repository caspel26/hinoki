"""The blog's admin: the admin's own users, with a sign-in page and per-model grants.

Nothing here handles authentication. ``Admin()`` without ``access=`` keeps its own
users (``hinoki admin create-superuser`` makes the first); a superuser adds the
editors in the Users section and ticks what each may do. The blog's own ``User``
rows are the authors of posts, a different thing from the people who sign in.
"""

import datetime
from collections.abc import Sequence
from typing import Annotated, Any, ClassVar
from uuid import UUID

from hinoki import Caller, Field, Schema
from hinoki.admin import (
    ActionRequest,
    Admin,
    Avatar,
    Badge,
    Block,
    Details,
    Event,
    Form,
    Link,
    ModelAdmin,
    Page,
    PageRequest,
    Redirect,
    Section,
    Stat,
    Stats,
    Table,
    Text,
    Tone,
    action,
)
from hinoki.utils import utc_now

from .models import Post, User

DAYS = 7
MATCHES = 10


def per_day(rows: list[Post]) -> tuple[float, ...]:
    """Posts created per day over the last week, oldest first (real data)."""
    today = utc_now().date()
    days = [today - datetime.timedelta(days=n) for n in range(DAYS - 1, -1, -1)]
    return tuple(float(sum(1 for r in rows if r.created_at.date() == d)) for d in days)


def verb(row: Post) -> str:
    return "published" if row.published else "drafted"


async def recent_activity(principal: Caller[Any]) -> list[Event]:
    """The latest posts, as activity (derived from real rows, not invented)."""
    rows = await Post.all().select_related("author").order_by("-created_at").limit(3)
    return [
        Event(
            f"{row.author.name} {verb(row)} “{row.title}”",
            row.created_at.strftime("%Y-%m-%d %H:%M"),
            "circle-check" if row.published else "pencil",
            Tone.OK if row.published else Tone.WARN,
        )
        for row in rows
    ]


# Signed with the app's ``admin.secret`` (BLOG_ADMIN__SECRET) when it is included.
site = Admin(
    theme="studio",
    site="Blog Studio",
    tagline="My blog",
    links=(
        Link("API docs", "/docs", "file-text"),
        Link("API reference", "/redoc", "layers"),
    ),
    activity=recent_activity,
    dashboard=("posts",),
    per_page=8,
    show_count=True,
)


@site.admin(Post)
class PostAdmin(ModelAdmin[Post]):
    slug = "posts"
    icon = "file-text"
    columns = ("title", "published", "author_id", "created_at")
    ordering = ("-created_at", "-id")
    readonly = ("created_at",)
    modified_field = "created_at"
    modified_label = "Created"
    badges: ClassVar[dict[str, Any]] = {
        "published": {
            True: ("Published", Tone.OK, "circle-check"),
            False: ("Draft", Tone.WARN, "pencil"),
        }
    }
    tabs = ("published",)  # one tab for each badge: Published | Draft
    fieldsets = {"Organization": ("author_id", "published")}  # noqa: RUF012

    @action(confirm="Publish the selected posts?")
    async def publish(self, posts: tuple[Post, ...], principal: Caller[Any]) -> None:
        await Post.filter(id__in=[p.id for p in posts]).aupdate(
            {"published": True}, returning=False
        )

    def queryset(self, principal: Caller[Any]) -> Any:
        return Post.all().select_related("author")

    def display(self, row: Post, column: str) -> Any:
        if column == "author_id":
            return Avatar(row.author.name)
        return super().display(row, column)

    async def stats(self, principal: Caller[Any]) -> list[Stat]:
        """Counts come from the database; only the last week's rows are loaded
        (for the trend lines), so the cost does not grow with the blog."""
        total = await self.queryset(principal).acount()
        published = await self.queryset(principal).filter(published=True).acount()
        since = utc_now() - datetime.timedelta(days=DAYS)
        week = await Post.filter(created_at__gte=since)
        return [
            Stat("Posts", total, "file-text", Tone.ACCENT, per_day(week)),
            Stat(
                "Published",
                published,
                "circle-check",
                Tone.OK,
                per_day([r for r in week if r.published]),
            ),
            Stat(
                "Drafts",
                total - published,
                "pencil",
                Tone.WARN,
                per_day([r for r in week if not r.published]),
            ),
        ]


@site.admin(User)
class UserAdmin(ModelAdmin[User]):
    """Authors can be listed and renamed, never created or deleted here; their
    token digests are neither shown nor editable, and editor rights are read-only."""

    slug = "authors"
    label = "Authors"
    icon = "users"
    columns = ("name", "is_editor")
    exclude = ("token_hash", "password_hash")
    readonly = ("is_editor",)
    badges: ClassVar[dict[str, Any]] = {
        "is_editor": {
            True: ("Editor", Tone.ACCENT, "shield-check"),
            False: ("Reader", Tone.NEUTRAL, "user"),
        }
    }

    def can(self, principal: Caller[Any], action: str, row: User | None = None) -> bool:
        return action in {"view", "change"}

    async def stats(self, principal: Caller[Any]) -> list[Stat]:
        return []


def results(
    columns: Sequence[str],
    rows: Sequence[Sequence[object]],
    *,
    empty: str,
    limit: int,
) -> Section:
    """A component: the results card of a lookup page."""
    return Section(
        "Matches",
        Table(columns, rows, empty=empty),
        Text(f"At most {limit} results are shown."),
    )


def post_card(post: Post) -> Section:
    """A component: one post's labelled values."""
    return Section(
        "Post",
        Details(
            {
                "Title": post.title,
                "Author": Avatar(post.author.name),
                "Created": post.created_at,
                "State": state(post),
            }
        ),
    )


def state(post: Post) -> Badge:
    """A component: whether a post is published."""
    if post.published:
        return Badge("Published", Tone.OK)
    return Badge("Draft", Tone.WARN)


class Finder(Schema):
    word: Annotated[str, Field(min_length=2, max_length=40)]


@site.page(
    "/post-finder",
    title="Post finder",
    nav_group="Content",
    icon="search",
    permission="posts:view",
    form=Finder,
)
async def post_finder(page: PageRequest[Finder]) -> Page:
    """A page with a form: the schema validates it, the table shows the matches."""
    found: list[Post] = []
    if page.data is not None:
        word = page.data.word
        # The rows PostAdmin shows this caller, narrowed to the search.
        found = await page.rows(
            Post, lambda posts: posts.filter(title__contains=word).limit(MATCHES)
        )
    rows = [
        [Link(post.title, page.admin_url("post-finder", str(post.id))), state(post)]
        for post in found
    ]
    return Page(
        Form(submit="Search"),
        results(("Title", "State"), rows, empty="No post matches.", limit=MATCHES),
        subtitle="Find posts by a word in the title.",
    )


@site.page("/post-finder/{post_id}", title="Post", permission="posts:view")
async def post_detail(page: PageRequest[None], post_id: UUID) -> Page:
    """A nested page: one post, with a button for who may publish it."""
    post = await page.row(Post, post_id)
    blocks: list[Block] = [post_card(post)]
    if not post.published and page.can("posts:change"):
        publish = page.button(
            "Publish", publish_post, post_id=post.id, tone=Tone.ACCENT
        )
        blocks.append(Section("Actions", publish))
    return Page(*blocks)


@site.action(
    "/post-finder/{post_id}/publish",
    permission="posts:change",
    notices={"published": "Post published."},
)
async def publish_post(action: ActionRequest[None], post_id: UUID) -> Redirect:
    """A POST-only mutation of one row the caller may change."""
    post = await action.row(Post, post_id, "change")
    await Post.filter(id=post.id).aupdate({"published": True}, returning=False)
    back = action.admin_url("post-finder", str(post.id))
    return Redirect(to=action.return_to(back), notice="published")


@site.page("/counts", title="Counts", nav_group="Content", icon="chart-line")
async def counts(page: PageRequest[None]) -> Page:
    """A read-only page: stat cards and a table, from real counts."""
    total = await Post.all().acount()
    published = await Post.filter(published=True).acount()
    return Page(
        Stats(Stat("Posts", total, "file-text"), Stat("Published", published)),
        Section(
            "By state",
            Table(
                ("State", "Posts"),
                [["Published", published], ["Draft", total - published]],
            ),
        ),
    )
