"""The blog's admin: the admin's own users, with a sign-in page and per-model grants.

Nothing here handles authentication. ``Admin()`` without ``access=`` keeps its own
users (``hinoki admin create-superuser`` makes the first); a superuser adds the
editors in the Users section and ticks what each may do. The blog's own ``User``
rows are the authors of posts, a different thing from the people who sign in.
"""

import datetime
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, ClassVar
from uuid import UUID

from hinoki import Caller, Field, Schema
from hinoki.admin import (
    ActionRequest,
    Admin,
    Avatar,
    Block,
    Chart,
    Confirmation,
    ConfirmContext,
    DetailPage,
    Event,
    Form,
    Inline,
    Link,
    ModelAdmin,
    Page,
    PageRequest,
    Redirect,
    Section,
    Stat,
    Stats,
    Table,
    Tone,
    action,
)
from hinoki.orm import Count, TruncDay
from hinoki.utils import utc_now

from .blocks import results, state
from .models import Post, Publication, User

DAYS = 7
MATCHES = 10
NAMED = 5  # posts named in a publish confirmation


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


def publish_text(context: ConfirmContext[Post]) -> Confirmation:
    """The confirmation names the selected posts (at most five of them)."""
    titles = ", ".join(f"“{post.title}”" for post in context.rows[:NAMED])
    more = f" and {context.count - NAMED} more" if context.count > NAMED else ""
    return Confirmation(f"Publish {context.count} posts", f"Publish {titles}{more}?")


@site.admin(Post)
class PostAdmin(ModelAdmin[Post]):
    slug = "posts"
    icon = "file-text"
    columns = ("title", "published", "author_id", "created_at")
    search = ("title", "author__name")  # a column read through the author
    ordering = ("-created_at", "-id")
    readonly = ("created_at",)
    exclude = ("publication_id",)  # save() takes it from the author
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

    @action(confirm=publish_text)
    async def publish(self, posts: tuple[Post, ...], principal: Caller[Any]) -> None:
        await Post.filter(id__in=[p.id for p in posts]).aupdate(
            {"published": True}, returning=False
        )

    def queryset(self, principal: Caller[Any]) -> Any:
        return Post.all().select_related("author")

    async def save(
        self, values: dict[str, Any], principal: Caller[Any], row: Post | None = None
    ) -> Post:
        """A new post belongs to its author's publication."""
        if row is None:
            author = await User.aget(id=values["author_id"])
            values = {**values, "publication_id": author.publication_id}
        return await super().save(values, principal, row)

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
    # The author's posts, shown read-only on their page through PostAdmin.
    inlines = (
        Inline(Post, fields=("title", "published", "created_at"), readonly=True),
    )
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


@site.admin(Publication)
class PublicationAdmin(ModelAdmin[Publication]):
    """Deleting a publication that still has users, tags or posts (all
    ``OnDelete.RESTRICT``) answers ``409`` with the rows that block it."""

    slug = "publications"
    icon = "layers"
    columns = ("name", "slug")
    search = ("name",)


@site.detail(Post)
class PostPage(DetailPage[Post]):
    """One post at ``/admin/posts-detail/<id>``, for who may view posts.
    ``PostAdmin.queryset`` already loads the author."""

    title = "Post"

    def fields(self, post: Post, /) -> Mapping[str, object]:
        return {
            "Title": post.title,
            "Author": Avatar(post.author.name),
            "Created": post.created_at,
            "State": state(post),
        }

    async def blocks(self, page: PageRequest[None], post: Post, /) -> Sequence[Block]:
        if post.published or not page.can("posts:change"):
            return ()
        publish = page.button(
            "Publish", publish_post, post_id=post.id, tone=Tone.ACCENT
        )
        return (Section("Actions", publish),)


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
        [Link(post.title, page.admin_url(PostPage.root, str(post.id))), state(post)]
        for post in found
    ]
    # The posts list with this page as its way back: the posts selected there
    # are published after a confirmation, then the editor lands here again.
    back_here = page.admin_url("posts", return_to=page.path)
    several = Link("Publish several posts", back_here)
    return Page(
        Form(submit="Search"),
        results(("Title", "State"), rows, empty="No post matches.", limit=MATCHES),
        several,
        subtitle="Find posts by a word in the title.",
    )


@site.action(
    "/post-finder/{post_id}/publish",
    permission="posts:change",
    notices={"published": "Post published."},
)
async def publish_post(action: ActionRequest[None], post_id: UUID) -> Redirect:
    """A POST-only mutation of one row the caller may change."""
    post = await action.row(Post, post_id, "change")
    await Post.filter(id=post.id).aupdate({"published": True}, returning=False)
    back = action.admin_url(PostPage.root, str(post.id))
    return Redirect(to=action.return_to(back), notice="published")


@site.page("/counts", title="Counts", nav_group="Content", icon="chart-line")
async def counts(page: PageRequest[None]) -> Page:
    """A read-only page: stat cards, a chart and a table, from real counts."""
    total = await Post.all().acount()
    published = await Post.filter(published=True).acount()
    return Page(
        Stats(
            Stat("Posts", total, "file-text", href=page.admin_url("posts")),
            Stat("Published", published),
        ),
        Chart("bar", ("Published", "Draft"), {"Posts": [published, total - published]}),
        Section(
            "By state",
            Table(
                ("State", "Posts"),
                [["Published", published], ["Draft", total - published]],
            ),
        ),
        Section(
            "By author",
            Table(("Author", "Posts", "Days with posts"), await per_author()),
        ),
    )


async def per_author() -> list[list[object]]:
    """Posts per author and the UTC days on which each wrote, both counted by
    the database (``group_by`` through the author, then with ``TruncDay``)."""
    authors = await (
        Post.all().group_by("author__name").order_by("author__name").aaggregate(Count())
    )
    days = await (
        Post.all().group_by("author__name", TruncDay("created_at")).aaggregate(Count())
    )
    active: dict[object, int] = {}
    for row in days:
        active[row["author__name"]] = active.get(row["author__name"], 0) + 1
    return [
        [row["author__name"], row["count"], active.get(row["author__name"], 0)]
        for row in authors
    ]
