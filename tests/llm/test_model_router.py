"""Tests for configurable model routing and cost estimation."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from app.config import Settings
from app.llm.model_router import ModelRouter


def test_model_router_loads_config_and_estimates_cost() -> None:
    settings = Settings(
        _env_file=None,
        models_config_path=Path("config/models.yaml"),
    )
    router = ModelRouter.from_settings(settings)

    cls_route = router.get_route("classification")
    assert cls_route.primary_model == "openai/gpt-4o-mini"
    assert cls_route.candidate_models() == [
        "openai/gpt-4o-mini",
        "google/gemini-3.1-flash-lite",
    ]

    cons_route = router.get_route("topic_consolidation")
    assert cons_route.primary_model == "google/gemini-3.1-flash-lite"
    assert "deepseek/deepseek-v3.2" in cons_route.candidate_models()

    # 1M input + 1M output on gemini-2.5-flash-lite ($0.10 + $0.40 = $0.50)
    cost_usd = router.estimate_cost_usd("google/gemini-2.5-flash-lite", 1_000_000, 1_000_000)
    assert cost_usd == Decimal("0.500000")


def test_model_router_applies_env_overrides() -> None:
    settings = Settings(
        _env_file=None,
        models_config_path=Path("config/models.yaml"),
        llm_classification_model="openai/gpt-5-nano",
        llm_consolidation_model="openai/gpt-4.1-mini",
    )
    router = ModelRouter.from_settings(settings)

    assert router.get_route("classification").primary_model == "openai/gpt-5-nano"
    assert "openai/gpt-4o-mini" in router.get_route("classification").fallback_models
    assert router.get_route("topic_consolidation").primary_model == "openai/gpt-4.1-mini"
