"""The admin signs its forms with ``admin.secret`` unless it is given its own."""

from pathlib import Path

import pytest

from hinoki import Access, Hinoki, errors
from hinoki.admin import Admin
from hinoki.admin.csrf import Csrf
from hinoki.auth import BaseAuth
from hinoki.http.request import Request
from hinoki.settings import AdminSettings, AppSettings, Secret, Settings, SettingsError

LONG = "s" * 40


class Nobody(BaseAuth[str]):
    async def authenticate(self, credentials: object) -> None:
        return None


def site(**options: object) -> Admin:
    return Admin(access=Access(auth=Nobody()), **options)  # type: ignore[arg-type]


def settings_with(secret: str | None) -> AppSettings:
    value = Secret(secret) if secret is not None else None
    return AppSettings(admin=AdminSettings(secret=value))


def test_the_app_secret_signs_an_admin_that_has_none() -> None:
    admin = site()
    Hinoki(settings=settings_with(LONG), include=[admin])

    assert admin.csrf is admin.csrf  # bound, and the same object each time


def test_an_admin_with_its_own_secret_keeps_it() -> None:
    admin = site(secret="own" * 20)
    own = admin.csrf

    Hinoki(settings=settings_with(LONG), include=[admin])

    assert admin.csrf is own


def test_no_secret_anywhere_stops_the_app_at_include() -> None:
    with pytest.raises(errors.RegistrationError, match=r"admin\.secret"):
        Hinoki(settings=settings_with(None), include=[site()])
    with pytest.raises(errors.RegistrationError, match=r"admin\.secret"):
        Hinoki(include=[site()])  # settings that are not AppSettings carry none


class PrefixedSettings(AppSettings, prefix="DEMO_"):
    pass


def test_the_missing_secret_message_names_the_real_variable() -> None:
    with pytest.raises(errors.RegistrationError) as caught:
        Hinoki(settings=PrefixedSettings(), include=[site()])
    assert "DEMO_ADMIN__SECRET" in str(caught.value)
    assert "DEMO__ADMIN" not in str(caught.value)


def test_the_missing_secret_message_without_a_prefix_gives_an_example() -> None:
    with pytest.raises(errors.RegistrationError) as caught:
        Hinoki(include=[site()])
    assert "<prefix>ADMIN__SECRET, for example BLOG_ADMIN__SECRET" in str(caught.value)


def test_an_unbound_admin_refuses_to_issue_tokens() -> None:
    with pytest.raises(errors.RegistrationError, match=r"admin\.secret"):
        site().csrf  # noqa: B018 - reading it is the failure under test


def test_the_app_secret_is_at_least_32_bytes() -> None:
    with pytest.raises(ValueError, match="at least 32 bytes"):
        AdminSettings(secret=Secret("short"))


def test_admin_secret_rotation_signs_with_first_and_verifies_all() -> None:
    old_key = "o" * 40
    new_key = "n" * 40
    old_csrf = Csrf(old_key)
    old_token = old_csrf.mint("ada")

    rotated = Admin(
        access=Access(auth=Nobody()),
        secret=(Secret(new_key), Secret(old_key)),
    )
    assert rotated.csrf.genuine(old_token, "ada")
    fresh = rotated.csrf.mint("ada")
    assert rotated.csrf.genuine(fresh, "ada")
    assert not old_csrf.genuine(fresh, "ada")

    # issue() rotates a cookie minted with a retired key onto the active key.
    request = Request(
        method="GET",
        path="/admin",
        scheme="https",
        host="example.com",
        client=("127.0.0.1", 0),
        headers={"cookie": f"{rotated.csrf.cookie}={old_token}"},
        query={},
        body=b"",
        path_params={},
        user=None,
        request_id="req-1",
    )
    reissued, is_new = rotated.csrf.issue(request, "ada")
    assert is_new is True
    assert reissued != old_token
    assert rotated.csrf.genuine(reissued, "ada")
    assert not old_csrf.genuine(reissued, "ada")

    # Retiring the old key stops accepting tokens signed by it.
    after_retire = Csrf(new_key)
    assert after_retire.genuine(reissued, "ada")
    assert not after_retire.genuine(old_token, "ada")


def test_admin_settings_secret_ring_from_env_redacts_and_validates() -> None:
    old_key = "o" * 40
    new_key = "n" * 40
    loaded = PrefixedSettings.load(env={"DEMO_ADMIN__SECRET": f"{new_key},{old_key}"})
    assert isinstance(loaded.admin.secret, tuple)
    assert len(loaded.admin.secret) == 2
    assert loaded.describe()["admin"]["secret"] == ["***", "***"]
    for row in loaded.explain():
        assert old_key not in row.value
        assert new_key not in row.value

    admin = site()
    Hinoki(settings=loaded, include=[admin])
    assert admin.csrf.genuine(
        site(secret=old_key).csrf.mint("ada"),
        "ada",
    )


def test_admin_settings_secret_ring_rejects_empty_short_and_toml(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="cannot be empty"):
        AdminSettings(secret=())
    with pytest.raises(ValueError, match="at least 32 bytes"):
        AdminSettings(secret=(Secret(LONG), Secret("short")))

    toml_file = tmp_path / "settings.toml"
    toml_file.write_text(f'[admin]\nsecret = ["{LONG}"]\n', encoding="utf-8")
    with pytest.raises(SettingsError, match="secrets must come from environment"):
        PrefixedSettings.load(env={}, toml=toml_file)


def test_admin_settings_normalizes_list_and_rejects_raw_bytes() -> None:
    key_a = "a" * 40
    key_b = "b" * 40
    app_settings = AppSettings(
        admin=AdminSettings(secret=[key_a, key_b])  # type: ignore[arg-type]
    )
    assert app_settings.admin.secret == (Secret(key_a), Secret(key_b))
    assert app_settings.describe()["admin"]["secret"] == ["***", "***"]
    assert key_a not in repr(app_settings)
    assert key_b not in repr(app_settings)
    for row in app_settings.explain():
        assert key_a not in row.value
        assert key_b not in row.value

    with pytest.raises(TypeError, match="Secret"):
        AdminSettings(secret=b"a" * 40)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Secret"):
        AdminSettings(secret=(b"a" * 40,))  # type: ignore[arg-type]


def test_required_secret_ring_setting_note_and_empty_rejection() -> None:
    class RequiredRingSettings(Settings):
        signing_key: Secret | tuple[Secret, ...]

    example = RequiredRingSettings.example()
    assert "# secret or comma-separated secrets, required" in example
    assert ", optional" not in example

    for bad_env in ({"SIGNING_KEY": ""}, {"SIGNING_KEY": ","}):
        with pytest.raises(SettingsError, match="cannot be empty"):
            RequiredRingSettings.load(env=bad_env)
    with pytest.raises(SettingsError, match="cannot be empty"):
        RequiredRingSettings.load(env={}, overrides={"signing_key": []})

    loaded = RequiredRingSettings.load(env={"SIGNING_KEY": f"{'a' * 40},{'b' * 40}"})
    assert loaded.signing_key == (Secret("a" * 40), Secret("b" * 40))
    assert loaded.describe() == {"signing_key": ["***", "***"]}
