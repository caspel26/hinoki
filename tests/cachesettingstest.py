"""Cache settings: environment, ``*_FILE``, TOML, wrong-backend fields, secrets,
and the cache module the settings install."""

from __future__ import annotations

import dataclasses
import os
import pickle
from datetime import timedelta
from pathlib import Path

import pytest

from hinoki import Hinoki, http, settings
from hinoki.cache import Cache, CacheModule, DatabaseCache, MemoryCache, RedisCache
from hinoki.db import DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.settings import CacheSettings, Secret, SettingsError
from hinoki.testing import ASGIClient

REDIS_URL = os.environ.get("HINOKI_TEST_REDIS_URL")
URL = "redis://:synthetic-pw-9c2f@cache.internal:6380/2"
PASSWORD = "synthetic-pw-9c2f"  # noqa: S105 - synthetic


class CachedSettings(settings.AppSettings, prefix="X_"):
    cache: CacheSettings


class CachedWithDatabase(settings.AppSettings, prefix="X_"):
    cache: CacheSettings
    database: settings.DatabaseSettings


def load(**env: str) -> CachedSettings:
    return CachedSettings.load(env={f"X_CACHE__{k}": v for k, v in env.items()})


def installed(app: Hinoki) -> list[CacheModule]:
    return [m for m in app.modules if isinstance(m, CacheModule)]


def test_a_cache_group_with_nothing_set_is_the_memory_cache() -> None:
    group = load().cache
    assert group.backend == "memory" and group.max_value_bytes is None
    app = Hinoki(settings=CachedSettings(cache=CacheSettings()))
    (module,) = installed(app)
    assert isinstance(module.cache, MemoryCache)
    assert not installed(Hinoki())


def test_memory_group_sets_the_limits() -> None:
    group = load(
        MEMORY__MAX_ENTRIES="50", MEMORY__MAX_BYTES="2097152", MAX_VALUE_BYTES="4096"
    ).cache
    assert (group.memory.max_entries, group.memory.max_bytes) == (50, 2097152)
    (module,) = installed(Hinoki(settings=CachedSettings(cache=group)))
    assert isinstance(module.cache, MemoryCache)
    assert module.cache.max_value_bytes == 4096


def test_redis_from_the_environment_keeps_the_url_secret() -> None:
    loaded = load(
        BACKEND="redis",
        REDIS__URL=URL,
        REDIS__POOL_SIZE="3",
        REDIS__TIMEOUT="0.5",
        REDIS__TLS="false",
        MAX_VALUE_BYTES="2048",
    )
    group = loaded.cache
    assert group.backend == "redis"
    assert group.redis.url is not None and group.redis.url.reveal() == URL
    assert (group.redis.pool_size, group.redis.timeout, group.redis.tls) == (
        3,
        0.5,
        False,
    )
    rows = CachedSettings.explain(
        env={"X_CACHE__BACKEND": "redis", "X_CACHE__REDIS__URL": URL}
    )
    shown = (
        repr(loaded)
        + str(loaded)
        + repr(group.redis)
        + str(loaded.describe())
        + "".join(f"{r.key}={r.value}" for r in rows)
    )
    assert PASSWORD not in shown
    assert "Secret('**********')" in repr(group.redis)
    (module,) = installed(Hinoki(settings=loaded))
    assert isinstance(module.cache, RedisCache)
    assert module.cache.max_value_bytes == 2048
    assert PASSWORD not in repr(module.cache) + str(vars(module.cache).keys())


def test_the_redis_url_can_come_from_a_file(tmp_path: Path) -> None:
    secret = tmp_path / "redis-url"
    secret.write_text(URL + "\n")
    loaded = CachedSettings.load(
        env={"X_CACHE__BACKEND": "redis", "X_CACHE__REDIS__URL_FILE": str(secret)}
    )
    assert loaded.cache.redis.url is not None
    assert loaded.cache.redis.url.reveal() == URL


def test_toml_holds_the_non_secret_fields(tmp_path: Path) -> None:
    toml = tmp_path / "settings.toml"
    toml.write_text(
        '[cache]\nbackend = "redis"\nmax_value_bytes = 8192\n'
        "[cache.redis]\npool_size = 5\ntimeout = 1.5\ntls = true\n"
    )
    loaded = CachedSettings.load(
        env={"X_CACHE__REDIS__URL": URL}, toml=toml, dotenv=None
    )
    group = loaded.cache
    assert group.backend == "redis" and group.max_value_bytes == 8192
    assert (group.redis.pool_size, group.redis.timeout, group.redis.tls) == (
        5,
        1.5,
        True,
    )


def test_the_database_backend_uses_the_database_group() -> None:
    config = CachedWithDatabase(
        cache=CacheSettings(backend="database"),
        database=settings.DatabaseSettings(),
    )
    app = Hinoki(settings=config)
    (module,) = installed(app)
    assert isinstance(module.cache, DatabaseCache)
    assert any(isinstance(m, DatabaseModule) for m in app.modules)


def test_the_database_backend_without_a_database_group_is_refused() -> None:
    with pytest.raises(RegistrationError, match="database"):
        Hinoki(settings=CachedSettings(cache=CacheSettings(backend="database")))


@pytest.mark.parametrize(
    ("env", "named"),
    [
        (
            {"BACKEND": "memory", "REDIS__POOL_SIZE": "3", "REDIS__URL": URL},
            ["redis.pool_size", "redis.url"],
        ),
        ({"REDIS__TLS": "true"}, ["redis.tls"]),
        (
            {"BACKEND": "redis", "REDIS__URL": URL, "MEMORY__MAX_ENTRIES": "9"},
            ["memory.max_entries"],
        ),
        (
            {"BACKEND": "database", "MEMORY__MAX_BYTES": "9", "REDIS__TIMEOUT": "1"},
            ["memory.max_bytes", "redis.timeout"],
        ),
    ],
)
def test_a_field_of_another_backend_is_an_error_naming_it_never_the_value(
    env: dict[str, str], named: list[str]
) -> None:
    with pytest.raises(SettingsError) as raised:
        load(**env)
    text = str(raised.value)
    assert all(name in text for name in named)
    assert "X_CACHE" in text
    assert PASSWORD not in text


def test_redis_without_a_url_is_a_required_value_error() -> None:
    with pytest.raises(SettingsError, match=r"redis\.url"):
        load(BACKEND="redis")


def test_all_the_problems_are_listed_together_without_values() -> None:
    with pytest.raises(SettingsError) as raised:
        load(
            BACKEND="redis",
            REDIS__POOL_SIZE="zero-ish",
            REDIS__TIMEOUT="soon-ish",
            MAX_VALUE_BYTES="big-ish",
        )
    text = str(raised.value)
    assert len(raised.value.problems) == 3
    assert "X_CACHE__REDIS__POOL_SIZE: must be an integer" in text
    assert "X_CACHE__REDIS__TIMEOUT: must be a number" in text
    assert "X_CACHE__MAX_VALUE_BYTES: must be an integer" in text
    assert not any(v in text for v in ("zero-ish", "soon-ish", "big-ish"))
    with pytest.raises(SettingsError) as raised:
        load(MEMORY__MAX_ENTRIES="0", REDIS__POOL_SIZE="0", REDIS__URL=URL)
    text = str(raised.value)
    assert "X_CACHE__MEMORY: max_entries must be at least 1" in text
    assert "X_CACHE__REDIS: pool_size must be at least 1" in text
    assert PASSWORD not in text


def build_cache_group(changes: dict[str, object]) -> CacheSettings:
    built: dict[str, object] = dict(changes)
    for name, kind in (
        ("memory", settings.MemoryCacheSettings),
        ("redis", settings.RedisCacheSettings),
    ):
        if name in built:
            built[name] = kind(**built[name])  # type: ignore[arg-type]
    return CacheSettings(**built)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "changes",
    [
        {"max_value_bytes": 0},
        {"max_value_bytes": -1},
        {"backend": "memcached"},
        {"memory": {"max_entries": 0}},
        {"memory": {"max_bytes": 0}},
        {"backend": "memory", "memory": {"max_bytes": 100}, "max_value_bytes": 101},
        {"backend": "redis", "redis": {"url": "http://nope.example/0"}},
        {"backend": "redis", "redis": {"url": URL, "pool_size": 0}},
        {"backend": "redis", "redis": {"url": URL, "timeout": 0.0}},
        {"backend": "redis", "redis": {"url": URL, "timeout": float("nan")}},
        {"backend": "redis", "redis": {"url": URL, "timeout": 7200.0}},
    ],
)
def test_invalid_values_built_in_code_are_refused_without_echoing_them(
    changes: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match=r".") as raised:
        build_cache_group(changes)
    assert PASSWORD not in str(raised.value) and "memcached" not in str(raised.value)


def test_the_group_is_immutable_and_picklable() -> None:
    group = load(BACKEND="redis", REDIS__URL=URL, REDIS__POOL_SIZE="2").cache
    with pytest.raises(dataclasses.FrozenInstanceError):
        group.backend = "memory"  # type: ignore[misc]
    again = pickle.loads(pickle.dumps(group))  # noqa: S301 - our own bytes
    assert again == group and again.redis.url == group.redis.url
    assert isinstance(again.redis.url, Secret)


def test_the_example_lists_the_variables() -> None:
    example = CachedSettings.example()
    assert "X_CACHE__BACKEND=memory" in example
    assert "X_CACHE__REDIS__URL" in example


def test_a_cache_in_modules_next_to_the_settings_cache_is_refused() -> None:
    with pytest.raises(RegistrationError, match="cache"):
        Hinoki(
            settings=CachedSettings(cache=CacheSettings()),
            modules=[CacheModule(MemoryCache())],
        )


def test_a_custom_cache_still_installs_through_modules() -> None:
    own = CacheModule(MemoryCache(max_entries=3))
    app = Hinoki(modules=[own])
    assert installed(app) == [own]


def test_a_module_cannot_be_built_from_settings_without_the_group() -> None:
    with pytest.raises(TypeError, match="CacheSettings"):
        CacheModule.from_settings(settings.AppSettings())
    built = CacheModule.from_settings(CachedSettings(cache=CacheSettings()))
    assert isinstance(built.cache, MemoryCache)


@http.get("/counter")
async def counter(cache: Cache) -> dict[str, int]:
    seen = await cache.aget("n")
    count = (seen if isinstance(seen, int) else 0) + 1
    await cache.aset("n", count, ttl=timedelta(minutes=1))
    return {"count": count}


async def test_a_request_uses_the_installed_memory_cache() -> None:
    app = Hinoki(include=[counter], settings=CachedSettings(cache=CacheSettings()))
    async with ASGIClient(app) as client:
        assert (await client.get("/counter")).body == {"count": 1}
        assert (await client.get("/counter")).body == {"count": 2}


@pytest.mark.skipif(REDIS_URL is None, reason="HINOKI_TEST_REDIS_URL is not set")
async def test_a_request_uses_the_installed_redis_cache() -> None:
    assert REDIS_URL is not None
    config = CachedSettings(
        cache=CacheSettings(
            backend="redis", redis=settings.RedisCacheSettings(url=Secret(REDIS_URL))
        )
    )
    app = Hinoki(include=[counter], settings=config)
    async with ASGIClient(app) as client:
        first = (await client.get("/counter")).body
        second = (await client.get("/counter")).body
    assert isinstance(first, dict) and isinstance(second, dict)
    assert second["count"] == first["count"] + 1
    probe = RedisCache(REDIS_URL)
    try:
        await probe.adelete("n")
    finally:
        await probe.aclose()
