"""The admin's custom pages: who may find, open and publish a post."""

import re
from urllib.parse import urlencode
from uuid import UUID, uuid4

from blog.apps.blog.models import Post
from blogworld import PASSWORD, World

from hinoki.admin.users import AdminAccounts
from hinoki.crypto import PasswordHasher
from hinoki.db import Database
from hinoki.orm import use_database
from hinoki.testing import Response

FORM = {"content-type": "application/x-www-form-urlencoded"}


async def add_staff(
    world: World,
    grants: dict[str, tuple[str, ...]],
    editors: tuple[str, ...] = (),
) -> str:
    """Admin users who may view the named models or pages (``editors`` may also
    change posts); returns the published post's id."""
    database = await Database.connect(world.url, max_size=1)
    hasher = PasswordHasher(memory_kib=64, time_cost=1, allow_weak=True)
    accounts = AdminAccounts(hasher=hasher)
    try:
        with use_database(database):
            for username, slugs in grants.items():
                user = await accounts.create_user(username, PASSWORD)
                held = {(slug, "view") for slug in slugs}
                if username in editors:
                    held.add(("posts", "change"))
                await accounts.set_grants(user, held)
            post = await Post.aget(slug="live")
    finally:
        hasher.close()
        database.close()
    return str(post.id)


def csrf_of(page: str) -> str:
    found = re.search(r'name="csrf" value="([^"]+)"', page)
    assert found is not None
    return found.group(1)


async def sign_in(world: World, username: str) -> str:
    """The session cookie of ``username``."""
    csrf = csrf_of((await world.client.get("/admin/login")).raw.decode())
    reply = await world.client.post(
        "/admin/login",
        body=urlencode(
            {"username": username, "password": PASSWORD, "csrf": csrf}
        ).encode(),
        headers={**FORM, "cookie": f"hinoki_csrf={csrf}"},
    )
    assert reply.status == 303
    return reply.headers["set-cookie"].split(";")[0]


async def search(world: World, cookie: str, word: str) -> str:
    page = await world.client.get("/admin/post-finder", headers={"cookie": cookie})
    csrf = csrf_of(page.raw.decode())
    reply = await world.client.post(
        "/admin/post-finder",
        body=urlencode({"csrf": csrf, "word": word}).encode(),
        headers={**FORM, "cookie": f"{cookie}; hinoki_csrf={csrf}"},
    )
    assert reply.status == 200
    return reply.raw.decode()


async def test_the_post_page_needs_the_grant_that_views_posts(world: World) -> None:
    post_id = await add_staff(
        world, {"reader": ("posts",), "searcher": ("post-finder",)}
    )
    reader = {"cookie": await sign_in(world, "reader")}
    searcher = {"cookie": await sign_in(world, "searcher")}
    path = f"/admin/posts-detail/{post_id}"

    shown = await world.client.get(path, headers=reader)
    assert shown.status == 200 and "Live" in shown.raw.decode()
    missing = await world.client.get(f"/admin/posts-detail/{uuid4()}", headers=reader)
    assert missing.status == 404
    assert (await world.client.get(path, headers=searcher)).status == 404


async def test_the_finder_needs_the_grant_that_views_posts(world: World) -> None:
    post_id = await add_staff(
        world, {"searcher": ("post-finder",), "reader": ("posts",)}
    )
    searcher = {"cookie": await sign_in(world, "searcher")}

    assert (
        await world.client.get("/admin/post-finder", headers=searcher)
    ).status == 404
    found = await search(world, await sign_in(world, "reader"), "Live")
    assert f'href="/admin/posts-detail/{post_id}"' in found


async def draft_id(world: World, title: str) -> str:
    """A new unpublished post by the author of the published one."""
    database = await Database.connect(world.url, max_size=1)
    try:
        with use_database(database):
            live = await Post.aget(slug="live")
            draft = await Post.acreate(
                author_id=live.author_id,
                publication_id=live.publication_id,
                title=title,
                slug="draft-x",
                body="Soon.",
            )
    finally:
        database.close()
    return str(draft.id)


async def is_published(world: World, post_id: str) -> bool:
    database = await Database.connect(world.url, max_size=1)
    try:
        with use_database(database):
            return (await Post.aget(id=UUID(post_id))).published
    finally:
        database.close()


async def publish(world: World, cookie: str, post_id: str) -> Response:
    """POST the publish action with the CSRF token of a page the caller can open."""
    page = await world.client.get("/admin", headers={"cookie": cookie})
    csrf = csrf_of(page.raw.decode())
    return await world.client.post(
        f"/admin/post-finder/{post_id}/publish",
        body=urlencode({"csrf": csrf}).encode(),
        headers={**FORM, "cookie": f"{cookie}; hinoki_csrf={csrf}"},
    )


async def test_the_post_page_offers_publishing_only_to_editors(world: World) -> None:
    await add_staff(
        world, {"reader": ("posts",), "editor": ("posts",)}, editors=("editor",)
    )
    post_id = await draft_id(world, "Coming")
    path = f"/admin/posts-detail/{post_id}"
    button = f'action="/admin/post-finder/{post_id}/publish"'

    for username, offered in (("reader", False), ("editor", True)):
        cookie = await sign_in(world, username)
        shown = await world.client.get(path, headers={"cookie": cookie})
        page = shown.raw.decode()
        assert shown.status == 200 and "hn-details" in page and "Coming" in page
        assert (button in page) is offered


async def test_an_editor_publishes_a_post_from_its_page(world: World) -> None:
    await add_staff(
        world, {"reader": ("posts",), "editor": ("posts",)}, editors=("editor",)
    )
    post_id = await draft_id(world, "Coming")

    refused = await publish(world, await sign_in(world, "reader"), post_id)
    assert refused.status == 404
    assert not await is_published(world, post_id)

    editor = await sign_in(world, "editor")
    done = await publish(world, editor, post_id)
    assert done.status == 303
    assert done.headers["location"].startswith(f"/admin/posts-detail/{post_id}?done=")
    assert await is_published(world, post_id)


async def test_publishing_a_post_that_does_not_exist_is_404(world: World) -> None:
    await add_staff(world, {"editor": ("posts",)}, editors=("editor",))

    reply = await publish(world, await sign_in(world, "editor"), str(uuid4()))

    assert reply.status == 404


async def test_a_post_created_in_the_admin_joins_its_authors_publication(
    world: World,
) -> None:
    database = await Database.connect(world.url, max_size=1)
    hasher = PasswordHasher(memory_kib=64, time_cost=1, allow_weak=True)
    try:
        with use_database(database):
            await AdminAccounts(hasher=hasher).create_user(
                "root", PASSWORD, superuser=True
            )
            live = await Post.aget(slug="live")
    finally:
        hasher.close()
        database.close()
    cookie = await sign_in(world, "root")
    page = await world.client.get("/admin/posts/add", headers={"cookie": cookie})
    csrf = csrf_of(page.raw.decode())
    sent = {
        "csrf": csrf,
        "title": "New",
        "slug": "new-from-admin",
        "body": "Text.",
        "author_id": str(live.author_id),
    }

    reply = await world.client.post(
        "/admin/posts/add",
        body=urlencode(sent).encode(),
        headers={**FORM, "cookie": f"{cookie}; hinoki_csrf={csrf}"},
    )

    assert reply.status == 303
    database = await Database.connect(world.url, max_size=1)
    try:
        with use_database(database):
            made = await Post.aget(slug="new-from-admin")
    finally:
        database.close()
    assert made.publication_id == live.publication_id
