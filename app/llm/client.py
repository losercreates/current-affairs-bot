"""HTTPX-based OpenRouter client with structured JSON outputs, retries, and fallbacks."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from app.config import Settings
from app.llm.model_router import ModelRouter, TaskRoute
from app.llm.schemas.common import LLMResult, LLMUsageMetrics
from app.logging import get_logger

logger = get_logger(__name__)

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

UsageRecorder = Callable[[LLMUsageMetrics, date | None], Awaitable[None]]


class LLMError(RuntimeError):
    """Base error for LLM client failures."""


class LLMConfigurationError(LLMError):
    """Raised when required LLM credentials or settings are missing."""


class LLMCallFailedError(LLMError):
    """Raised when all candidate models and retries fail."""


_STRICT_SCHEMA_STRIP_KEYS = frozenset(
    {"minLength", "maxLength", "minItems", "maxItems", "minimum", "maximum", "description"}
)


def _make_strict_json_schema(node: Any) -> Any:
    """Ensure strict-mode compatibility across OpenAI and Gemini providers.

    Marks all object properties required with `additionalProperties: false`, and strips
    length/range/description constraints that bloat Gemini's serving grammar (Pydantic
    still enforces every constraint locally on the returned JSON).
    """
    if isinstance(node, list):
        return [_make_strict_json_schema(item) for item in node]
    if not isinstance(node, dict):
        return node

    result = {
        k: _make_strict_json_schema(v)
        for k, v in node.items()
        if k not in _STRICT_SCHEMA_STRIP_KEYS
    }
    if result.get("type") == "object" and isinstance(result.get("properties"), dict):
        result["additionalProperties"] = False
        result["required"] = list(result["properties"].keys())
    return result


def _strip_markdown_fences(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 2 and lines[0].startswith("```") and lines[-1].strip() == "```":
            return "\n".join(lines[1:-1]).strip()
    return cleaned


def _extract_message_text(payload: dict[str, Any]) -> str:
    choices = payload.get("choices") or []
    if not choices:
        raise ValueError("OpenRouter response missing choices")
    finish_reason = choices[0].get("finish_reason")
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return content
    if isinstance(content, list):
        parts = [
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        joined = "".join(parts)
        if joined.strip():
            return joined
    raise ValueError(f"OpenRouter response missing text content (finish_reason={finish_reason})")


class OpenRouterClient:
    """Async OpenRouter Chat Completions client using HTTPX."""

    def __init__(
        self,
        *,
        settings: Settings,
        router: ModelRouter,
        usage_recorder: UsageRecorder | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._router = router
        self._usage_recorder = usage_recorder
        self._transport = transport
        self._endpoint = f"{settings.openrouter_base_url.rstrip('/')}/chat/completions"

    def _require_api_key(self) -> str:
        if (
            self._settings.openrouter_api_key is None
            or not self._settings.openrouter_api_key.get_secret_value().strip()
        ):
            raise LLMConfigurationError("OPENROUTER_API_KEY must be set to invoke OpenRouter")
        return self._settings.openrouter_api_key.get_secret_value().strip()

    async def _record(self, metrics: LLMUsageMetrics, target_date: date | None) -> None:
        if self._usage_recorder is not None:
            await self._usage_recorder(metrics, target_date)

    @staticmethod
    def _build_response_format(
        response_model: type[BaseModel], *, strict_schema: bool
    ) -> dict[str, Any]:
        if strict_schema:
            return {
                "type": "json_schema",
                "json_schema": {
                    "name": response_model.__name__,
                    "strict": True,
                    "schema": _make_strict_json_schema(response_model.model_json_schema()),
                },
            }
        return {"type": "json_object"}

    async def _invoke_model_once(
        self,
        client: httpx.AsyncClient,
        *,
        model_id: str,
        route: TaskRoute,
        system_prompt: str,
        user_prompt: str,
        response_model: type[BaseModel],
        strict_schema: bool,
    ) -> tuple[str, int, int, Decimal | None]:
        body: dict[str, Any] = {
            "model": model_id,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": route.temperature,
            "max_tokens": route.max_tokens,
            "response_format": self._build_response_format(
                response_model, strict_schema=strict_schema
            ),
        }

        response = await client.post(self._endpoint, json=body)
        if response.status_code in _RETRYABLE_STATUS_CODES:
            raise httpx.HTTPStatusError(
                f"Retryable provider status {response.status_code}",
                request=response.request,
                response=response,
            )
        if response.status_code >= 400:
            error_preview = response.text[:300]
            raise httpx.HTTPStatusError(
                f"OpenRouter HTTP {response.status_code}: {error_preview}",
                request=response.request,
                response=response,
            )

        payload = response.json()
        raw_text = _extract_message_text(payload)
        usage = payload.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        raw_cost = usage.get("cost")
        cost_usd = Decimal(str(raw_cost)) if raw_cost is not None else None
        return raw_text, prompt_tokens, completion_tokens, cost_usd

    async def generate_structured[SchemaT: BaseModel](
        self,
        *,
        task_type: str,
        prompt_version: str,
        system_prompt: str,
        user_prompt: str,
        response_model: type[SchemaT],
        target_date: date | None = None,
    ) -> LLMResult[SchemaT]:
        """Call OpenRouter with structured JSON validation, retries, and fallback models."""
        api_key = self._require_api_key()
        route = self._router.get_route(task_type)
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": self._settings.openrouter_site_url,
            "X-Title": self._settings.openrouter_app_title,
        }
        timeout = httpx.Timeout(self._settings.openrouter_timeout_seconds)

        errors: list[str] = []
        async with httpx.AsyncClient(
            timeout=timeout,
            headers=headers,
            transport=self._transport,
        ) as client:
            for model_id in route.candidate_models():
                strict_schema = route.use_structured_outputs
                for attempt in range(1, self._settings.openrouter_max_retries + 1):
                    t0 = time.monotonic()
                    try:
                        raw_text, in_tok, out_tok, api_cost = await self._invoke_model_once(
                            client,
                            model_id=model_id,
                            route=route,
                            system_prompt=system_prompt,
                            user_prompt=user_prompt,
                            response_model=response_model,
                            strict_schema=strict_schema,
                        )
                        cleaned_json = _strip_markdown_fences(raw_text)
                        parsed_obj = response_model.model_validate_json(cleaned_json)
                        latency_ms = int((time.monotonic() - t0) * 1000)
                        cost_usd = (
                            api_cost
                            if api_cost is not None
                            else self._router.estimate_cost_usd(model_id, in_tok, out_tok)
                        )
                        metrics = LLMUsageMetrics(
                            model_name=model_id,
                            task_type=task_type,
                            prompt_version=prompt_version,
                            input_tokens=in_tok,
                            output_tokens=out_tok,
                            estimated_cost_usd=cost_usd,
                            latency_ms=latency_ms,
                            success=True,
                        )
                        await self._record(metrics, target_date)
                        return LLMResult(output=parsed_obj, usage=metrics, raw_text=raw_text)

                    except (ValidationError, json.JSONDecodeError, ValueError) as exc:
                        latency_ms = int((time.monotonic() - t0) * 1000)
                        err_msg = f"{type(exc).__name__}: {str(exc)[:250]}"
                        errors.append(f"{model_id}#{attempt}: {err_msg}")
                        await self._record(
                            LLMUsageMetrics(
                                model_name=model_id,
                                task_type=task_type,
                                prompt_version=prompt_version,
                                latency_ms=latency_ms,
                                success=False,
                                error_message=err_msg,
                            ),
                            target_date,
                        )
                        logger.warning(
                            "llm_structured_validation_failed",
                            model=model_id,
                            attempt=attempt,
                            error=err_msg,
                        )
                        if attempt < self._settings.openrouter_max_retries:
                            await asyncio.sleep(0.5 * (2 ** (attempt - 1)))

                    except httpx.HTTPStatusError as exc:
                        latency_ms = int((time.monotonic() - t0) * 1000)
                        status_code = exc.response.status_code
                        err_msg = f"HTTP {status_code}"
                        errors.append(f"{model_id}#{attempt}: {err_msg}")
                        await self._record(
                            LLMUsageMetrics(
                                model_name=model_id,
                                task_type=task_type,
                                prompt_version=prompt_version,
                                latency_ms=latency_ms,
                                success=False,
                                error_message=err_msg,
                            ),
                            target_date,
                        )
                        if status_code in {400, 422} and strict_schema:
                            strict_schema = False
                            logger.info(
                                "llm_degrading_to_json_object",
                                model=model_id,
                                status_code=status_code,
                            )
                            continue
                        if status_code in _RETRYABLE_STATUS_CODES:
                            if attempt < self._settings.openrouter_max_retries:
                                await asyncio.sleep(0.5 * (2 ** (attempt - 1)))
                            continue
                        break

                    except (httpx.TimeoutException, httpx.TransportError) as exc:
                        latency_ms = int((time.monotonic() - t0) * 1000)
                        err_msg = type(exc).__name__
                        errors.append(f"{model_id}#{attempt}: {err_msg}")
                        await self._record(
                            LLMUsageMetrics(
                                model_name=model_id,
                                task_type=task_type,
                                prompt_version=prompt_version,
                                latency_ms=latency_ms,
                                success=False,
                                error_message=err_msg,
                            ),
                            target_date,
                        )
                        if attempt < self._settings.openrouter_max_retries:
                            await asyncio.sleep(0.5 * (2 ** (attempt - 1)))

        raise LLMCallFailedError(
            f"All OpenRouter candidates failed for task={task_type}: {'; '.join(errors)}"
        )
