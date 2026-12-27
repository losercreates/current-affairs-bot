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
        env_ignore_empty=True,
        extra="ignore",
        case_sensitive=False,
    )

    # Application
    app_env: Literal["development", "test", "production"] = "development"
    app_name: str = "current-affairs-brief"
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
    morning_delivery_time: str = "12:00"
    evening_delivery_time: str = "19:00"
    scheduler_enabled: bool = True
    morning_pipeline_lead_minutes: int = Field(default=15, ge=0, le=120)
    scheduler_misfire_grace_seconds: int = Field(default=3600, ge=60, le=21600)
    scheduler_stage_max_attempts: int = Field(default=2, ge=1, le=4)
    scheduler_retry_backoff_seconds: float = Field(default=10.0, ge=0.0, le=120.0)
    scheduler_catch_up_on_start: bool = False

    # External Integrations (used in later phases)
    openrouter_api_key: SecretStr | None = None
    telegram_bot_token: SecretStr | None = None
    telegram_allowed_chat_id: int | None = None

    # Storage & Logging
    storage_dir: Path = Path("./storage")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["console", "json"] = "console"

    # Ingestion
    sources_config_path: Path = Path("./config/sources.yaml")
    http_timeout_seconds: float = Field(default=20.0, gt=0.0, le=120.0)
    http_max_response_bytes: int = Field(default=10_485_760, ge=1024)
    ingest_request_delay_seconds: float = Field(default=1.5, ge=0.0, le=60.0)
    ingest_default_lookback_days: int = Field(default=2, ge=1, le=60)
    ingest_user_agent: str = "CurrentAffairsBrief/0.1 (+personal-digest)"

    # LLM / OpenRouter & Processing
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_timeout_seconds: float = Field(default=45.0, gt=0.0, le=300.0)
    openrouter_max_retries: int = Field(default=3, ge=1, le=6)
    openrouter_site_url: str = "http://127.0.0.1"
    openrouter_app_title: str = "current-affairs-brief"
    models_config_path: Path = Path("./config/models.yaml")
    taxonomy_config_path: Path = Path("./config/categories.yaml")
    llm_classification_model: str | None = None
    llm_consolidation_model: str | None = None
    llm_notes_model: str | None = None
    llm_notes_verify_model: str | None = None
    verify_notes_enabled: bool = True
    llm_mcq_gen_model: str | None = None
    llm_answer_verify_model: str | None = None
    verify_quiz_enabled: bool = True
    quiz_target_count: int = Field(default=18, ge=1, le=30)
    quiz_min_questions: int = Field(default=12, ge=1, le=30)

    @field_validator("telegram_allowed_chat_id", mode="before")
    @classmethod
    def _empty_str_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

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

    @field_validator(
        "storage_dir",
        "sources_config_path",
        "models_config_path",
        "taxonomy_config_path",
    )
    @classmethod
    def _resolve_path(cls, value: Path) -> Path:
        return value.expanduser().resolve()

    @field_validator("openrouter_base_url")
    @classmethod
    def _validate_openrouter_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        parsed = urlsplit(cleaned)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise ValueError("OPENROUTER_BASE_URL must be an HTTPS URL")
        return cleaned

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
