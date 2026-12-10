"""The admin's custom pages: who may open a post, and who gets a link to it."""

import re
from urllib.parse import urlencode
from uuid import uuid4

from blog.apps.blog.models import Post
from blogworld import PASSWORD, World

from hinoki.admin.users import AdminAccounts
from hinoki.crypto import PasswordHasher
from hinoki.db import Database
from hinoki.orm import use_database

FORM = {"content-type": "application/x-www-form-urlencoded"}


async def add_staff(world: World, grants: dict[str, tuple[str, ...]]) -> str:
    """Admin users who may view the named models or pages; returns a post's id."""
    database = await Database.connect(world.url, max_size=1)
    hasher = PasswordHasher(memory_kib=64, time_cost=1, allow_weak=True)
    accounts = AdminAccounts(hasher=hasher)
    try:
        with use_database(database):
            for username, slugs in grants.items():
                user = await accounts.create_user(username, PASSWORD)
                await accounts.set_grants(user, {(slug, "view") for slug in slugs})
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
    path = f"/admin/post-finder/{post_id}"

    shown = await world.client.get(path, headers=reader)
    assert shown.status == 200 and "Live" in shown.raw.decode()
    missing = await world.client.get(f"/admin/post-finder/{uuid4()}", headers=reader)
    assert missing.status == 404
    assert (await world.client.get(path, headers=searcher)).status == 404


async def test_the_finder_links_a_title_only_for_who_may_view_posts(
    world: World,
) -> None:
    post_id = await add_staff(
        world, {"searcher": ("post-finder",), "editor": ("post-finder", "posts")}
    )
    link = f'href="/admin/post-finder/{post_id}"'

    without = await search(world, await sign_in(world, "searcher"), "Live")
    assert "Live" in without and link not in without
    assert link in await search(world, await sign_in(world, "editor"), "Live")
