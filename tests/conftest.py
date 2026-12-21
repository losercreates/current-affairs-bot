"""Shared pytest fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest
from app.config import Settings
from pydantic import SecretStr


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    """Create isolated test settings backed by a temporary storage directory."""
    return Settings(
        _env_file=None,
        app_env="test",
        app_name="current-affairs-brief",
        database_url=SecretStr("postgresql+psycopg://ca_app:test_pw@127.0.0.1:5432/ca_test"),
        storage_dir=tmp_path / "storage",
        log_level="WARNING",
        log_format="json",
    )
