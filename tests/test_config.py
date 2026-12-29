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


def test_app_yaml_loads_nested_sections_and_env_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "app.yaml"
    cfg_file.write_text(
        """
schedule:
  morning_delivery_time: "13:30"
  morning_pipeline_lead_minutes: 20
quiz:
  target_count: 16
  min_questions: 10
llm:
  verify_notes_enabled: false
""",
        encoding="utf-8",
    )
    settings = Settings(_env_file=None, app_config_path=cfg_file, storage_dir=tmp_path)
    assert settings.morning_delivery_time == "13:30"
    assert settings.morning_pipeline_lead_minutes == 20
    assert settings.quiz_target_count == 16
    assert settings.quiz_min_questions == 10
    assert settings.verify_notes_enabled is False

    # Env var overrides app.yaml; explicit kwargs override env var
    monkeypatch.setenv("APP_CONFIG_PATH", str(cfg_file))
    monkeypatch.setenv("QUIZ_TARGET_COUNT", "20")
    s_env = Settings(_env_file=None, storage_dir=tmp_path)
    assert s_env.quiz_target_count == 20
    assert s_env.morning_delivery_time == "13:30"

    s_kw = Settings(_env_file=None, quiz_target_count=15, storage_dir=tmp_path)
    assert s_kw.quiz_target_count == 15


def test_app_yaml_rejects_secret_and_unknown_keys(tmp_path: Path) -> None:
    secret_cfg = tmp_path / "secret.yaml"
    secret_cfg.write_text("llm:\n  openrouter_api_key: sk-nope\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not allowed"):
        Settings(_env_file=None, app_config_path=secret_cfg, storage_dir=tmp_path)

    top_secret_cfg = tmp_path / "top_secret.yaml"
    top_secret_cfg.write_text("database_url: postgresql://bad\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not allowed"):
        Settings(_env_file=None, app_config_path=top_secret_cfg, storage_dir=tmp_path)

    unknown_cfg = tmp_path / "unknown.yaml"
    unknown_cfg.write_text("schedule:\n  bogus_option: true\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Unknown config key"):
        Settings(_env_file=None, app_config_path=unknown_cfg, storage_dir=tmp_path)


def test_explicit_missing_app_config_path_raises(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.yaml"
    with pytest.raises(FileNotFoundError, match="App config file not found"):
        Settings(_env_file=None, app_config_path=missing, storage_dir=tmp_path)
