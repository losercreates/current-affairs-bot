"""Application configuration loaded from environment variables and `.env`."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_TIME_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class Settings(BaseSettings):
    """Typed runtime settings for the modular monolith."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Application
    app_env: Literal["development", "test", "production"] = "development"
    app_name: str = "upsc-current-affairs"
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65535)
    api_auth_token: SecretStr | None = None

    # Database
    database_url: SecretStr | None = None
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    db_echo: bool = False

    # Scheduling & Timezone
    timezone: str = "Asia/Kolkata"
    morning_delivery_time: str = "07:00"
    evening_delivery_time: str = "19:00"

    # External Integrations (used in later phases)
    openrouter_api_key: SecretStr | None = None
    telegram_bot_token: SecretStr | None = None
    telegram_allowed_chat_id: int | None = None

    # Storage & Logging
    storage_dir: Path = Path("./storage")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["console", "json"] = "console"

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Invalid IANA timezone: {value!r}") from exc
        return value

    @field_validator("morning_delivery_time", "evening_delivery_time")
    @classmethod
    def _validate_hhmm(cls, value: str) -> str:
        if not _TIME_HHMM_RE.match(value):
            raise ValueError(f"Time must be in 24-hour HH:MM format, got {value!r}")
        return value

    @field_validator("storage_dir")
    @classmethod
    def _resolve_storage_dir(cls, value: Path) -> Path:
        return value.expanduser().resolve()

    @property
    def zoneinfo(self) -> ZoneInfo:
        """Return the configured ZoneInfo object."""
        return ZoneInfo(self.timezone)

    def require_database_url(self) -> str:
        """Return the raw database URL or raise a clear error if unconfigured."""
        if self.database_url is None or not self.database_url.get_secret_value().strip():
            raise ValueError("DATABASE_URL must be configured in the environment or .env")
        return self.database_url.get_secret_value().strip()

    def redacted_database_target(self) -> str:
        """Return `host:port/db` without exposing credentials."""
        if self.database_url is None:
            return "unconfigured"
        raw = self.database_url.get_secret_value().strip()
        if not raw:
            return "unconfigured"
        parsed = urlsplit(raw)
        host = parsed.hostname or "unknown-host"
        port = f":{parsed.port}" if parsed.port else ""
        db_name = parsed.path.lstrip("/") or "unknown-db"
        return f"{host}{port}/{db_name}"

    def ensure_storage_dirs(self) -> None:
        """Create required local storage subdirectories if missing."""
        for sub in ("raw", "normalized", "documents", "logs"):
            target = (self.storage_dir / sub).resolve()
            if not str(target).startswith(str(self.storage_dir) + "/"):
                raise ValueError(f"Unsafe storage subdirectory path: {target}")
            target.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()
