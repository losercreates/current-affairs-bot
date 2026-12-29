"""Application configuration loaded from env/`.env` (secrets) and `config/app.yaml` (defaults)."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import Field, SecretStr, field_validator
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

_TIME_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_DEFAULT_APP_CONFIG_PATH = Path("./config/app.yaml")

# Strict allow-list mapping `(section, key)` in `config/app.yaml` -> flat `Settings` attribute.
_APP_YAML_FIELD_MAP: dict[tuple[str, str], str] = {
    ("app", "name"): "app_name",
    ("api", "host"): "api_host",
    ("api", "port"): "api_port",
    ("database", "pool_size"): "db_pool_size",
    ("database", "max_overflow"): "db_max_overflow",
    ("database", "echo"): "db_echo",
    ("schedule", "timezone"): "timezone",
    ("schedule", "morning_delivery_time"): "morning_delivery_time",
    ("schedule", "evening_delivery_time"): "evening_delivery_time",
    ("schedule", "enabled"): "scheduler_enabled",
    ("schedule", "morning_pipeline_lead_minutes"): "morning_pipeline_lead_minutes",
    ("schedule", "misfire_grace_seconds"): "scheduler_misfire_grace_seconds",
    ("schedule", "stage_max_attempts"): "scheduler_stage_max_attempts",
    ("schedule", "retry_backoff_seconds"): "scheduler_retry_backoff_seconds",
    ("schedule", "catch_up_on_start"): "scheduler_catch_up_on_start",
    ("ingestion", "sources_config_path"): "sources_config_path",
    ("ingestion", "http_timeout_seconds"): "http_timeout_seconds",
    ("ingestion", "http_max_response_bytes"): "http_max_response_bytes",
    ("ingestion", "request_delay_seconds"): "ingest_request_delay_seconds",
    ("ingestion", "default_lookback_days"): "ingest_default_lookback_days",
    ("ingestion", "user_agent"): "ingest_user_agent",
    ("llm", "openrouter_base_url"): "openrouter_base_url",
    ("llm", "timeout_seconds"): "openrouter_timeout_seconds",
    ("llm", "max_retries"): "openrouter_max_retries",
    ("llm", "site_url"): "openrouter_site_url",
    ("llm", "app_title"): "openrouter_app_title",
    ("llm", "models_config_path"): "models_config_path",
    ("llm", "taxonomy_config_path"): "taxonomy_config_path",
    ("llm", "verify_notes_enabled"): "verify_notes_enabled",
    ("llm", "verify_quiz_enabled"): "verify_quiz_enabled",
    ("quiz", "target_count"): "quiz_target_count",
    ("quiz", "min_questions"): "quiz_min_questions",
}

_ALLOWED_YAML_SECTIONS = frozenset(section for section, _ in _APP_YAML_FIELD_MAP)

_FORBIDDEN_YAML_KEYS = frozenset(
    {
        "api_auth_token",
        "app_env",
        "app_config_path",
        "database_url",
        "openrouter_api_key",
        "telegram_bot_token",
        "telegram_allowed_chat_id",
        "storage_dir",
        "log_level",
        "log_format",
        "postgres_host_port",
        "postgres_admin_user",
        "postgres_admin_password",
        "postgres_db",
        "postgres_app_user",
        "postgres_app_password",
    }
)


def _is_forbidden_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in _FORBIDDEN_YAML_KEYS:
        return True
    return any(tok in lowered for tok in ("password", "secret", "api_key", "bot_token"))


def load_app_yaml(path: Path, *, required: bool) -> dict[str, Any]:
    """Load and strictly validate non-secret settings from `config/app.yaml`."""
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        if required:
            raise FileNotFoundError(f"App config file not found: {resolved}")
        return {}

    raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"App config {resolved} must be a YAML mapping at the top level")

    flattened: dict[str, Any] = {}
    for section_key, section_val in raw.items():
        section_name = str(section_key)
        if _is_forbidden_key(section_name):
            raise ValueError(
                f"Secret or environment-only key {section_name!r} is not allowed in {resolved}"
            )
        if section_name not in _ALLOWED_YAML_SECTIONS:
            raise ValueError(f"Unknown section {section_name!r} in {resolved}")
        if section_val is None:
            continue
        if not isinstance(section_val, dict):
            raise ValueError(f"Section {section_name!r} in {resolved} must be a mapping")

        for item_key, item_val in section_val.items():
            key_name = str(item_key)
            if _is_forbidden_key(key_name):
                raise ValueError(
                    f"Secret or environment-only key '{section_name}.{key_name}' "
                    f"is not allowed in {resolved}"
                )
            target_field = _APP_YAML_FIELD_MAP.get((section_name, key_name))
            if target_field is None:
                raise ValueError(f"Unknown config key '{section_name}.{key_name}' in {resolved}")
            flattened[target_field] = item_val

    return flattened


class AppYamlSettingsSource(PydanticBaseSettingsSource):
    """Pydantic settings source loading non-secret defaults from `config/app.yaml`."""

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        *,
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
    ) -> None:
        super().__init__(settings_cls)
        self._init_settings = init_settings
        self._env_settings = env_settings
        self._dotenv_settings = dotenv_settings
        self._data: dict[str, Any] | None = None

    def _resolve_config_path(self) -> tuple[Path, bool]:
        init_val = self._init_settings().get("app_config_path")
        if init_val:
            return Path(str(init_val)), True
        env_val = self._env_settings().get("app_config_path")
        if env_val:
            return Path(str(env_val)), True
        dotenv_val = self._dotenv_settings().get("app_config_path")
        if dotenv_val:
            return Path(str(dotenv_val)), True
        return _DEFAULT_APP_CONFIG_PATH, False

    def _load(self) -> dict[str, Any]:
        if self._data is None:
            path, is_explicit = self._resolve_config_path()
            self._data = load_app_yaml(path, required=is_explicit)
        return self._data

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        data = self._load()
        return data.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(self._load())


class Settings(BaseSettings):
    """Typed runtime settings (env/`.env` override `config/app.yaml` defaults)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        case_sensitive=False,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        yaml_settings = AppYamlSettingsSource(
            settings_cls,
            init_settings=init_settings,
            env_settings=env_settings,
            dotenv_settings=dotenv_settings,
        )
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            yaml_settings,
            file_secret_settings,
        )

    # Config file path (env-overridable via APP_CONFIG_PATH)
    app_config_path: Path = _DEFAULT_APP_CONFIG_PATH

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

    # External Integration Secrets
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
        "app_config_path",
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
