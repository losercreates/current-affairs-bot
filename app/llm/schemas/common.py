"""Common LLM response, usage, and routing schemas."""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class LLMUsageMetrics(BaseModel):
    """Token, cost, and latency telemetry for a single LLM invocation."""

    model_name: str
    task_type: str
    prompt_version: str
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    estimated_cost_usd: Decimal = Field(default=Decimal("0"))
    latency_ms: int = Field(default=0, ge=0)
    success: bool
    error_message: str | None = None


class LLMResult[SchemaT: BaseModel](BaseModel):
    """Validated structured output paired with usage telemetry."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    output: SchemaT
    usage: LLMUsageMetrics
    raw_text: str
