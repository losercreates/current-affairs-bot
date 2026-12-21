"""Tests for HTTPX-based OpenRouterClient with retries, fallbacks, and telemetry."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from app.config import Settings
from app.llm.client import LLMCallFailedError, LLMConfigurationError, OpenRouterClient
from app.llm.model_router import ModelRouter
from app.llm.schemas.common import LLMUsageMetrics
from pydantic import BaseModel, ConfigDict, SecretStr


class _SampleSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: str
    score: int


async def test_openrouter_requires_api_key() -> None:
    settings = Settings(
        _env_file=None,
        openrouter_api_key=None,
        models_config_path=Path("config/models.yaml"),
    )
    router = ModelRouter.from_settings(settings)
    client = OpenRouterClient(settings=settings, router=router)

    with pytest.raises(LLMConfigurationError, match="OPENROUTER_API_KEY"):
        await client.generate_structured(
            task_type="classification",
            prompt_version="v1",
            system_prompt="sys",
            user_prompt="usr",
            response_model=_SampleSchema,
        )


async def test_openrouter_fallback_json_object_and_usage_tracking() -> None:
    recorded: list[tuple[LLMUsageMetrics, date | None]] = []

    async def recorder(metrics: LLMUsageMetrics, target_date: date | None) -> None:
        recorded.append((metrics, target_date))

    seen_models: list[str] = []
    seen_formats: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer sk-or-test-secret"
        payload = json.loads(request.content.decode("utf-8"))
        model = payload["model"]
        seen_models.append(model)
        seen_formats.append(payload["response_format"]["type"])

        # Primary model fails with 503 across retries
        if model == "openai/gpt-4o-mini":
            return httpx.Response(503, json={"error": "overloaded"})

        # Fallback model rejects strict json_schema (400), succeeds on json_object with fenced JSON
        if payload["response_format"]["type"] == "json_schema":
            return httpx.Response(400, text="json_schema unsupported")

        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '```json\n{"answer": "ok", "score": 9}\n```'}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 200, "cost": 0.00013},
            },
        )

    settings = Settings(
        _env_file=None,
        openrouter_api_key=SecretStr("sk-or-test-secret"),
        openrouter_max_retries=2,
        models_config_path=Path("config/models.yaml"),
    )
    router = ModelRouter.from_settings(settings)
    client = OpenRouterClient(
        settings=settings,
        router=router,
        usage_recorder=recorder,
        transport=httpx.MockTransport(handler),
    )

    result = await client.generate_structured(
        task_type="classification",
        prompt_version="classification_v1",
        system_prompt="sys",
        user_prompt="usr",
        response_model=_SampleSchema,
        target_date=date(2026, 12, 18),
    )

    assert result.output == _SampleSchema(answer="ok", score=9)
    assert result.usage.model_name == "google/gemini-3.1-flash-lite"
    assert result.usage.estimated_cost_usd == Decimal("0.00013")
    assert result.usage.success is True
    assert "openai/gpt-4o-mini" in seen_models
    assert seen_formats[-1] == "json_object"
    assert any(not m.success for m, _ in recorded)
    assert recorded[-1][0].success is True
    assert recorded[-1][1] == date(2026, 12, 18)


async def test_openrouter_raises_when_all_candidates_fail() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="rate limited")

    settings = Settings(
        _env_file=None,
        openrouter_api_key=SecretStr("sk-or-test-secret"),
        openrouter_max_retries=1,
        models_config_path=Path("config/models.yaml"),
    )
    router = ModelRouter.from_settings(settings)
    client = OpenRouterClient(
        settings=settings,
        router=router,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(LLMCallFailedError, match="All OpenRouter candidates failed"):
        await client.generate_structured(
            task_type="classification",
            prompt_version="classification_v1",
            system_prompt="sys",
            user_prompt="usr",
            response_model=_SampleSchema,
        )
