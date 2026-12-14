"""The admin's model pages and the public page share blocks: a related search,
an author's posts inline, a restricted delete, counts by the database and a
confirmed bulk publish that returns to the page it started from."""

import re
from urllib.parse import urlencode

from blogworld import PASSWORD, World

from hinoki.admin.users import AdminAccounts
from hinoki.crypto import PasswordHasher
from hinoki.db import Database
from hinoki.orm import use_database

FORM = {"content-type": "application/x-www-form-urlencoded"}


async def root_cookie(world: World) -> str:
    """Sign in as a new superuser; returns the session cookie."""
    database = await Database.connect(world.url, max_size=1)
    hasher = PasswordHasher(memory_kib=64, time_cost=1, allow_weak=True)
    try:
        with use_database(database):
            await AdminAccounts(hasher=hasher).create_user(
                "root", PASSWORD, superuser=True
            )
    finally:
        hasher.close()
        database.close()
    login = (await world.client.get("/admin/login")).raw.decode()
    csrf = hidden(login)["csrf"]
    reply = await world.client.post(
        "/admin/login",
        body=urlencode(
            {"username": "root", "password": PASSWORD, "csrf": csrf}
        ).encode(),
        headers={**FORM, "cookie": f"hinoki_csrf={csrf}"},
    )
    assert reply.status == 303
    return reply.headers["set-cookie"].split(";")[0]


def hidden(html: str) -> dict[str, str]:
    return dict(re.findall(r'type="hidden" name="([^"]+)" value="([^"]*)"', html))


async def test_the_public_page_reuses_the_admin_blocks(world: World) -> None:
    reply = await world.client.get("/published")

    page = reply.raw.decode()
    assert reply.status == 200
    assert reply.headers["content-type"].startswith("text/html")
    assert "Live" in page and "Ada" in page and "Published" in page
    assert "Draft" not in page and "At most 10 results are shown." in page


async def test_posts_are_searched_by_their_authors_name(world: World) -> None:
    cookie = await root_cookie(world)

    found = await world.client.get(
        "/admin/posts", query="q=Bob", headers={"cookie": cookie}
    )

    page = found.raw.decode()
    assert found.status == 200
    assert "Cedar draft" in page and "Live" not in page


async def test_an_authors_page_lists_their_posts_read_only(world: World) -> None:
    cookie = await root_cookie(world)

    shown = await world.client.get(
        f"/admin/authors/{world.ada_id}", headers={"cookie": cookie}
    )

    page = shown.raw.decode()
    assert shown.status == 200
    assert "Live" in page and "Draft" in page and "Cedar draft" not in page
    assert 'name="inline-' not in page


async def test_a_publication_with_posts_is_not_deleted(world: World) -> None:
    cookie = await root_cookie(world)
    listed = await world.client.get("/admin/publications", headers={"cookie": cookie})
    key = re.search(r'href="/admin/publications/([0-9a-f-]{36})"', listed.raw.decode())
    assert key is not None

    refused = await world.client.get(
        f"/admin/publications/{key[1]}/delete", headers={"cookie": cookie}
    )

    page = refused.raw.decode()
    assert refused.status == 409
    assert "_confirmed" not in page
    assert "Posts" in page


async def test_the_counts_page_counts_posts_by_author(world: World) -> None:
    cookie = await root_cookie(world)

    shown = await world.client.get("/admin/counts", headers={"cookie": cookie})

    page = shown.raw.decode()
    assert shown.status == 200
    assert "By author" in page and "Days with posts" in page
    assert re.search(r"<td[^>]*>Ada</td>\s*<td[^>]*>2</td>\s*<td[^>]*>1</td>", page)


async def test_posts_selected_on_the_list_are_published_back_on_the_finder(
    world: World,
) -> None:
    cookie = await root_cookie(world)
    finder = await world.client.get("/admin/post-finder", headers={"cookie": cookie})
    link = "/admin/posts?return_to=%2Fadmin%2Fpost-finder"
    assert f'href="{link}"' in finder.raw.decode()

    listed = (
        await world.client.get(
            "/admin/posts", query=link.split("?")[1], headers={"cookie": cookie}
        )
    ).raw.decode()
    form = hidden(listed)
    assert form["return_to"] == "/admin/post-finder"
    ids = re.findall(r'name="ids" value="([^"]+)"', listed)
    pairs = [
        ("csrf", form["csrf"]),
        ("action", "publish"),
        ("return_to", form["return_to"]),
        *(("ids", item) for item in ids),
    ]
    headers = {**FORM, "cookie": f"{cookie}; hinoki_csrf={form['csrf']}"}
    asked = await world.client.post(
        "/admin/posts/bulk", body=urlencode(pairs).encode(), headers=headers
    )
    question = asked.raw.decode()
    assert asked.status == 200
    assert "Publish 3 posts" in question and "“Cedar draft”" in question

    confirmed = [*pairs, ("_confirmed", hidden(question)["_confirmed"])]
    done = await world.client.post(
        "/admin/posts/bulk",
        body=urlencode(confirmed).encode(),
        headers=headers,
    )
    assert done.status == 303
    assert done.headers["location"].startswith("/admin/post-finder?done=action%3A")
    path, query = done.headers["location"].split("?")
    back = await world.client.get(path, query=query, headers={"cookie": cookie})
    assert back.status == 200
    assert "Publish selected completed." in back.raw.decode()
