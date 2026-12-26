"""Configurable task-to-model routing and token cost estimation."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from app.config import Settings


class ModelPricing(BaseModel):
    """Per-1M-token USD pricing for a model."""

    input: Decimal = Field(ge=Decimal("0"))
    output: Decimal = Field(ge=Decimal("0"))


class TaskRoute(BaseModel):
    """Model routing configuration for a single LLM task type."""

    primary_model: str
    fallback_models: list[str] = Field(default_factory=list)
    temperature: float = Field(default=0.1, ge=0.0, le=2.0)
    max_tokens: int = Field(default=1500, ge=64, le=32768)
    use_structured_outputs: bool = True

    def candidate_models(self) -> list[str]:
        """Return ordered unique candidate model IDs (primary first, then fallbacks)."""
        seen: set[str] = set()
        ordered: list[str] = []
        for mid in [self.primary_model, *self.fallback_models]:
            cleaned = mid.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                ordered.append(cleaned)
        return ordered


class ModelsFileConfig(BaseModel):
    """Schema for `config/models.yaml`."""

    tasks: dict[str, TaskRoute]
    pricing_usd_per_1m: dict[str, ModelPricing] = Field(default_factory=dict)


class ModelRouter:
    """Resolves task routes, `.env` model overrides, and estimated USD costs."""

    def __init__(self, config: ModelsFileConfig) -> None:
        self._config = config

    @classmethod
    def from_settings(cls, settings: Settings) -> ModelRouter:
        """Load routing table from `config/models.yaml` and apply `.env` overrides."""
        raw = yaml.safe_load(Path(settings.models_config_path).read_text(encoding="utf-8"))
        parsed = ModelsFileConfig.model_validate(raw)

        if settings.llm_classification_model:
            for task_key in ("classification", "topic_mapping"):
                if task_key in parsed.tasks:
                    route = parsed.tasks[task_key]
                    if settings.llm_classification_model != route.primary_model:
                        route.fallback_models = [route.primary_model, *route.fallback_models]
                        route.primary_model = settings.llm_classification_model

        if settings.llm_consolidation_model and "topic_consolidation" in parsed.tasks:
            route = parsed.tasks["topic_consolidation"]
            if settings.llm_consolidation_model != route.primary_model:
                route.fallback_models = [route.primary_model, *route.fallback_models]
                route.primary_model = settings.llm_consolidation_model

        if settings.llm_notes_model and "study_notes" in parsed.tasks:
            route = parsed.tasks["study_notes"]
            if settings.llm_notes_model != route.primary_model:
                route.fallback_models = [route.primary_model, *route.fallback_models]
                route.primary_model = settings.llm_notes_model

        if settings.llm_notes_verify_model and "notes_verification" in parsed.tasks:
            route = parsed.tasks["notes_verification"]
            if settings.llm_notes_verify_model != route.primary_model:
                route.fallback_models = [route.primary_model, *route.fallback_models]
                route.primary_model = settings.llm_notes_verify_model

        if settings.llm_mcq_gen_model and "mcq_generation" in parsed.tasks:
            route = parsed.tasks["mcq_generation"]
            if settings.llm_mcq_gen_model != route.primary_model:
                route.fallback_models = [route.primary_model, *route.fallback_models]
                route.primary_model = settings.llm_mcq_gen_model

        if settings.llm_answer_verify_model and "answer_verification" in parsed.tasks:
            route = parsed.tasks["answer_verification"]
            if settings.llm_answer_verify_model != route.primary_model:
                route.fallback_models = [route.primary_model, *route.fallback_models]
                route.primary_model = settings.llm_answer_verify_model

        return cls(parsed)

    def get_route(self, task_type: str) -> TaskRoute:
        """Return the TaskRoute for a named task."""
        route = self._config.tasks.get(task_type)
        if route is None:
            raise KeyError(f"No model route configured for task_type={task_type!r}")
        return route

    def estimate_cost_usd(self, model_id: str, input_tokens: int, output_tokens: int) -> Decimal:
        """Estimate USD cost using configured per-1M-token rates."""
        pricing = self._config.pricing_usd_per_1m.get(model_id)
        if pricing is None:
            return Decimal("0")
        million = Decimal("1000000")
        cost = (
            (Decimal(input_tokens) * pricing.input) + (Decimal(output_tokens) * pricing.output)
        ) / million
        return cost.quantize(Decimal("0.000001"))
