"""``settings.RedisSettings``: environment, ``*_FILE``, TOML, bounds, secrecy and
the ``RedisModule`` the settings build."""

from __future__ import annotations

from pathlib import Path

import pytest

from hinoki import Hinoki, settings
from hinoki.redis import RedisModule
from hinoki.settings import RedisSettings, Secret, SettingsError

PASSWORD = "synthetic-pw-9c2f"  # noqa: S105 - synthetic
URL = f"redis://:{PASSWORD}@redis.internal:6380/2"


class RedisApp(settings.AppSettings, prefix="X_"):
    redis: RedisSettings


def load(**env: str) -> RedisSettings:
    return RedisApp.load(env={f"X_REDIS__{k}": v for k, v in env.items()}).redis


def test_defaults_and_environment_loading() -> None:
    group = load(URL=URL)
    assert group.url.reveal() == URL
    assert (group.pool_size, group.timeout, group.startup_check) == (8, 2.0, "none")
    group = load(URL=URL, POOL_SIZE="16", TIMEOUT="0.5", STARTUP_CHECK="ping")
    assert (group.pool_size, group.timeout, group.startup_check) == (16, 0.5, "ping")


def test_the_url_is_required_and_can_come_from_a_file(tmp_path: Path) -> None:
    with pytest.raises(SettingsError, match="REDIS__URL: required"):
        load()
    secret = tmp_path / "redis-url"
    secret.write_text(URL + "\n")
    assert load(URL_FILE=str(secret)).url.reveal() == URL


def test_toml_holds_the_non_secret_fields(tmp_path: Path) -> None:
    toml = tmp_path / "settings.toml"
    toml.write_text('[redis]\npool_size = 5\ntimeout = 1.5\nstartup_check = "ping"\n')
    loaded = RedisApp.load(env={"X_REDIS__URL": URL}, toml=toml, dotenv=None).redis
    assert (loaded.pool_size, loaded.timeout, loaded.startup_check) == (5, 1.5, "ping")
    toml.write_text(f'[redis]\nurl = "{URL}"\n')
    with pytest.raises(SettingsError, match="secret"):
        RedisApp.load(env={}, toml=toml, dotenv=None)


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"POOL_SIZE": "0"}, "pool_size must be 1 to 64"),
        ({"POOL_SIZE": "65"}, "pool_size must be 1 to 64"),
        ({"TIMEOUT": "0"}, "timeout must be more than 0"),
        ({"TIMEOUT": "3601"}, "timeout must be more than 0"),
        ({"TIMEOUT": "nan"}, "TIMEOUT"),
        ({"STARTUP_CHECK": "always"}, "STARTUP_CHECK"),
        ({"URL": "memcached://localhost"}, "url:"),
    ],
)
def test_bad_values_are_refused_without_echoing_the_url(
    fields: dict[str, str], message: str
) -> None:
    with pytest.raises(SettingsError, match=message) as caught:
        load(**{"URL": URL, **fields})
    assert PASSWORD not in str(caught.value)


def test_the_url_never_appears_in_repr_or_the_effective_values() -> None:
    group = load(URL=URL)
    assert PASSWORD not in repr(group) and PASSWORD not in str(group.describe())


def test_from_settings_builds_the_module_and_explicit_construction_still_works() -> (
    None
):
    config = RedisApp(
        redis=RedisSettings(
            url=Secret(URL), pool_size=3, timeout=1.0, startup_check="ping"
        )
    )
    module = RedisModule.from_settings(config)
    assert module.startup_check == "ping" and module._url.reveal() == URL
    app = Hinoki(settings=config, modules=[RedisModule])
    (installed,) = [m for m in app.modules if isinstance(m, RedisModule)]
    assert installed.startup_check == "ping"
    assert RedisModule(URL).startup_check == "none"


def test_from_settings_needs_a_redis_group() -> None:
    with pytest.raises(TypeError, match="redis: RedisSettings"):
        RedisModule.from_settings(settings.AppSettings())
