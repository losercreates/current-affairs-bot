"""Tests for application configuration and secret handling."""

from __future__ import annotations

from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from app.config import Settings
from pydantic import SecretStr, ValidationError


def test_default_timezone_and_host(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, storage_dir=tmp_path / "storage")
    assert settings.timezone == "Asia/Kolkata"
    assert settings.zoneinfo == ZoneInfo("Asia/Kolkata")
    assert settings.api_host == "127.0.0.1"


def test_invalid_timezone_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, timezone="Mars/Olympus", storage_dir=tmp_path)


def test_invalid_schedule_time_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, morning_delivery_time="25:99", storage_dir=tmp_path)


def test_require_database_url_fails_when_unset(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, database_url=None, storage_dir=tmp_path)
    with pytest.raises(ValueError, match="DATABASE_URL"):
        settings.require_database_url()


def test_redacted_database_target_hides_credentials(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        database_url=SecretStr("postgresql+psycopg://upsc_app:supersecret@127.0.0.1:5432/upsc_db"),
        storage_dir=tmp_path,
    )
    target = settings.redacted_database_target()
    assert target == "127.0.0.1:5432/upsc_db"
    assert "supersecret" not in target
    assert "upsc_app" not in target


def test_ensure_storage_dirs_creates_subdirectories(test_settings: Settings) -> None:
    test_settings.ensure_storage_dirs()
    for sub in ("raw", "normalized", "documents", "logs"):
        assert (test_settings.storage_dir / sub).is_dir()
