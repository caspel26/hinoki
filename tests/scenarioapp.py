"""One small application, three guards and three effects, for the same scenario on
the in-process client, Kiso and Granian. Database, Redis and the recording fake
come from the environment, so a worker process builds the same application."""

from __future__ import annotations

import os

from hinoki import Access, Caller, Hinoki, Schema, db, errors, http
from hinoki.auth import HeaderAuth
from hinoki.cache import CacheModule, RedisCache, current_cache
from hinoki.db import DatabaseModule
from hinoki.http.clients import HTTPClient
from hinoki.orm import current_database
from hinoki.settings import AppSettings

HOST = "tenant-a.example.test"
TOKENS = {"token-alice": "alice", "token-bob": "bob"}
CLIENT = HTTPClient(allow_private_addresses=True)


class UserKey(HeaderAuth[str]):
    header = "x-api-key"

    def resolve(self, value: str) -> Caller[str] | None:
        user = TOKENS.get(value)
        return Caller(user, "user") if user else None


class NoteIn(Schema):
    id: str
    title: str


class BillingRefused(errors.APIError):
    status = 502
    code = "billing_refused"
    message = "The billing service refused the charge."


class CacheUnavailable(errors.APIError):
    status = 503
    code = "cache_unavailable"
    message = "The cache is unavailable."


def fake(path: str) -> str:
    return f"{os.environ['SCENARIO_FAKE_URL']}{path}"


@http.post("/notes/{note_id}/archive", access=Access(UserKey()))
@db.atomic
async def archive(note_id: str, caller: Caller[str]) -> dict[str, bool]:
    database = current_database()
    rows = await database.afetch(
        "SELECT owner FROM scenario_notes WHERE id = $1", note_id
    )
    if not rows or rows[0]["owner"] != caller.id:
        raise errors.NotFound  # another user's row looks absent
    await database.aexecute(
        "UPDATE scenario_notes SET archived = true WHERE id = $1", note_id
    )
    await CLIENT.apost(fake("/audit"), json={"note": note_id})
    return {"archived": True}


@http.post("/notes", status=201, access=Access(UserKey()))
@db.atomic
async def create(data: NoteIn, caller: Caller[str]) -> dict[str, str]:
    await current_database().aexecute(
        "INSERT INTO scenario_notes (id, owner, title, archived)"
        " VALUES ($1, $2, $3, false)",
        data.id,
        caller.id,
        data.title,
    )
    reply = await CLIENT.apost(fake("/billing"), json={"note": data.id})
    if reply.status >= 400:
        raise BillingRefused  # the insert rolls back with the error
    return {"id": data.id}


@db.atomic
async def save(note_id: str, owner: str) -> None:
    await current_database().aexecute(
        "INSERT INTO scenario_notes (id, owner, title, archived)"
        " VALUES ($1, $2, 'cert', false)",
        note_id,
        owner,
    )


@http.post("/notes/{note_id}/publish", status=201, access=Access(UserKey()))
async def publish(note_id: str, caller: Caller[str]) -> dict[str, bool]:
    await save(note_id, caller.id)  # committed before any Redis call
    try:
        await current_cache().aset_bytes(f"note:{note_id}", b"synthetic", ttl=60)
    except errors.APIError as exc:
        raise CacheUnavailable from exc
    return {"published": True}


def build() -> Hinoki:
    # A closed port stands in for a Redis that fails after the commit.
    redis = os.environ["SCENARIO_REDIS_URL"]
    return Hinoki(
        settings=AppSettings(allowed_hosts=(HOST, "127.0.0.1")),
        include=[archive, create, publish],
        modules=[
            DatabaseModule(os.environ["SCENARIO_DB_URL"], max_size=4),
            CacheModule(RedisCache(redis)),
        ],
    )
