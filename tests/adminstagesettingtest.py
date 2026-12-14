"""``admin.stage_dir`` shares the staging of an admin that names no directory."""

from pathlib import Path

import pytest

from hinoki import Access, Hinoki
from hinoki.admin import Admin
from hinoki.admin.staging import SharedActionStageStore
from hinoki.auth import BaseAuth
from hinoki.settings import AdminSettings, AppSettings, Secret

LONG = "s" * 40


class Nobody(BaseAuth[str]):
    async def authenticate(self, credentials: object) -> None:
        return None


def settings_with(directory: Path | None, entries: int = 128) -> AppSettings:
    stage = None if directory is None else str(directory)
    return AppSettings(
        admin=AdminSettings(
            secret=Secret(LONG), stage_dir=stage, stage_max_entries=entries
        )
    )


def site(**options: object) -> Admin:
    return Admin(access=Access(auth=Nobody()), **options)  # type: ignore[arg-type]


def test_the_setting_shares_the_staging_of_an_admin_without_a_directory(
    tmp_path: Path,
) -> None:
    admin = site()
    Hinoki(settings=settings_with(tmp_path / "s", entries=7), include=[admin])
    assert isinstance(admin.staging, SharedActionStageStore)


def test_an_admin_keeps_the_directory_it_was_given(tmp_path: Path) -> None:
    admin = site(stage_dir=tmp_path / "own")
    Hinoki(settings=settings_with(tmp_path / "other"), include=[admin])
    assert (tmp_path / "own").is_dir()
    assert not (tmp_path / "other").exists()


def test_without_the_setting_the_staging_stays_per_worker() -> None:
    admin = site()
    Hinoki(settings=settings_with(None), include=[admin])
    assert not isinstance(admin.staging, SharedActionStageStore)


def test_the_limits_are_validated() -> None:
    with pytest.raises(ValueError, match="stage_max_entries"):
        AdminSettings(secret=Secret(LONG), stage_max_entries=0).validate()
