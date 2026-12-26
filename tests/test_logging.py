"""Tests for structured logging secret redaction."""

from __future__ import annotations

from app.logging import redact_secrets_processor, redact_string


def test_redact_string_scrubs_url_credentials() -> None:
    raw = "Failed connecting to postgresql+psycopg://upsc_app:my_secret_pw@127.0.0.1:5432/upsc"
    redacted = redact_string(raw)
    assert "my_secret_pw" not in redacted
    assert "127.0.0.1:5432/upsc" in redacted


def test_redact_string_scrubs_telegram_bot_token() -> None:
    raw = "POST https://api.telegram.org/bot123456789:AAHfake_token_value_1234567890/getUpdates"
    redacted = redact_string(raw)
    assert "AAHfake_token_value_1234567890" not in redacted
    assert "bot***REDACTED***/getUpdates" in redacted


def test_redact_secrets_processor_scrubs_sensitive_keys() -> None:
    event = {
        "event": "config_loaded",
        "openrouter_api_key": "sk-or-secret-123",
        "telegram_bot_token": "123456:ABC-DEF",
        "nested": {"db_password": "pw", "safe": "ok"},
        "detail": "postgresql://user:pass@localhost:5432/db",
    }
    cleaned = redact_secrets_processor(None, "info", event)
    assert cleaned["openrouter_api_key"] == "***REDACTED***"
    assert cleaned["telegram_bot_token"] == "***REDACTED***"
    assert cleaned["nested"]["db_password"] == "***REDACTED***"
    assert cleaned["nested"]["safe"] == "ok"
    assert "pass" not in cleaned["detail"]
