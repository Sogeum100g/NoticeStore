"""Structured AI calls for rule generation and one-time result evaluation."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime
from importlib.resources import files
from typing import Any, Dict, Generic, Literal, Type, TypeVar
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv
from openai import OpenAI
from pydantic import BaseModel

from dataController.openai_adapter import (
    OpenAIStructuredOutputError,
    OpenAITokenUsage,
    call_openai_structured,
)
from dataController.scraper.agent.contracts import (
    ResultEvaluationV2,
    SourceViewSelectionRequestV1,
    SourceViewSelectionV1,
)
from dataController.scraper.extraction.contracts import ResultEvaluationRequestV2
from dataController.scraper.extraction.rules.contracts import ExtractorRuleV1
from dataController.scraper.views.structure_sampler import StructureSample


# Keep the established logger name so dashboards and legacy assertions do not
# split telemetry merely because the implementation moved packages.
logger = logging.getLogger("dataController.scraper.extraction_agent_client")
load_dotenv()

_CONFIG_PATH = files("dataController").joinpath("prompt_data.yaml")
with _CONFIG_PATH.open("r", encoding="utf-8") as _prompt_file:
    _PROMPTS = yaml.safe_load(_prompt_file)["prompts"]

StageName = Literal["view_selector", "rule_extractor", "result_evaluator"]
ModelT = TypeVar("ModelT", bound=BaseModel)
_SUPPORTED_PROVIDERS = {"openai", "gemini"}
_OPENAI_REASONING_EFFORTS = {"none", "low", "medium", "high", "xhigh", "max"}
_OPENAI_STAGE_API_KEY_ENV = {
    # View selection is part of selection and intentionally shares this key.
    "view_selector": "OPENAI_API_KEY_API_SELECTOR",
    "rule_extractor": "OPENAI_API_KEY_RULE_EXTRACTOR",
    "result_evaluator": "OPENAI_API_KEY_RESULT_EVALUATOR",
}
_USD_TO_KRW = 1350
_OPENAI_MODEL_PRICES = {
    # input, cached input, cache write, output (USD / 1M tokens)
    "gpt-4.1-mini": (0.40, 0.10, 0.40, 1.60),
    "gpt-6-luna": (0.10, 0.01, 0.125, 0.50),
}
_GEMINI_INPUT_USD_PER_MILLION = 0.30
_GEMINI_OUTPUT_USD_PER_MILLION = 2.50


@dataclass(frozen=True)
class StructuredAgentResponse(Generic[ModelT]):
    stage: StageName
    value: ModelT
    usage: Dict[str, Any]


class StructuredAgentCallError(ValueError):
    """A billable provider response that failed the application contract."""

    def __init__(self, message: str, *, usage: Dict[str, Any]) -> None:
        super().__init__(message)
        self.usage = usage


def _get_provider() -> str:
    provider = os.getenv("LLM_PROVIDER", "openai").strip().casefold()
    if provider == "google":
        provider = "gemini"
    if provider not in _SUPPORTED_PROVIDERS:
        raise RuntimeError(f"지원하지 않는 LLM_PROVIDER입니다: {provider!r}")
    return provider


def _stage_environment_suffix(stage: StageName) -> str:
    return stage.upper()


def _get_api_key(provider: str, stage: StageName) -> str:
    suffix = _stage_environment_suffix(stage)
    if provider == "openai":
        primary_name = _OPENAI_STAGE_API_KEY_ENV[stage]
        key = (
            os.getenv(primary_name)
            # Backward compatibility for existing deployments.
            or os.getenv(f"OPEN_AI_API_KEY_{suffix}")
            or os.getenv("OPEN_AI_API_KEY_SELECT_API")
            or os.getenv("OPENAI_API_KEY")
        )
    else:
        key = (
            os.getenv(f"GEMINI_API_KEY_{suffix}")
            or os.getenv("GEMINI_API_KEY_SELECT_API")
            or os.getenv("GEMINI_API_KEY")
        )
    if not key:
        raise RuntimeError(f"{provider}/{stage} API 키가 비어 있습니다.")
    return key


def _get_openai_reasoning_effort(stage: StageName) -> str | None:
    suffix = _stage_environment_suffix(stage)
    names = [f"OPENAI_{suffix}_REASONING_EFFORT"]
    if stage == "view_selector":
        names.append("OPENAI_API_SELECTOR_REASONING_EFFORT")
    names.append("OPENAI_REASONING_EFFORT")

    value = next((os.getenv(name) for name in names if os.getenv(name)), None)
    if not value:
        return None
    effort = value.strip().casefold()
    if effort not in _OPENAI_REASONING_EFFORTS:
        supported = ", ".join(sorted(_OPENAI_REASONING_EFFORTS))
        raise RuntimeError(
            f"{names[0]}는 다음 값 중 하나여야 합니다: {supported} (현재: {value!r})"
        )
    return effort


def _get_model(provider: str, stage: StageName) -> str:
    suffix = _stage_environment_suffix(stage)
    if provider == "openai":
        model = os.getenv(f"OPENAI_{suffix}_MODEL") or os.getenv("OPENAI_MODEL")
        prefix = "openai/"
    else:
        model = os.getenv(f"GEMINI_{suffix}_MODEL") or os.getenv("GEMINI_MODEL")
        prefix = "models/"
    if not model:
        raise RuntimeError(f"{provider}/{stage} 모델 환경 변수가 비어 있습니다.")
    return model.removeprefix(prefix)


def _estimate_cost_krw(
    *,
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens: int = 0,
    cache_write_input_tokens: int = 0,
) -> float | None:
    if provider == "openai":
        prices = _OPENAI_MODEL_PRICES.get(model)
        if prices is None:
            return None
        input_price, cached_price, cache_write_price, output_price = prices
        cached_input_tokens = min(cached_input_tokens, input_tokens)
        cache_write_input_tokens = min(
            cache_write_input_tokens,
            max(input_tokens - cached_input_tokens, 0),
        )
        uncached_input_tokens = max(
            input_tokens - cached_input_tokens - cache_write_input_tokens,
            0,
        )
        input_cost = (
            (uncached_input_tokens / 1_000_000) * input_price
            + (cached_input_tokens / 1_000_000) * cached_price
            + (cache_write_input_tokens / 1_000_000) * cache_write_price
        )
    else:
        input_price = _GEMINI_INPUT_USD_PER_MILLION
        output_price = _GEMINI_OUTPUT_USD_PER_MILLION
        input_cost = (input_tokens / 1_000_000) * input_price
    return (input_cost + (output_tokens / 1_000_000) * output_price) * _USD_TO_KRW


def _openai_usage_data(
    *,
    model: str,
    tokens: OpenAITokenUsage,
    reasoning_effort: str | None,
) -> Dict[str, Any]:
    cost = _estimate_cost_krw(
        provider="openai",
        model=model,
        input_tokens=tokens.input_tokens,
        output_tokens=tokens.output_tokens,
        cached_input_tokens=tokens.cached_input_tokens,
        cache_write_input_tokens=tokens.cache_write_input_tokens,
    )
    usage: Dict[str, Any] = {
        "provider": "openai",
        "model": model,
        "input_tokens": tokens.input_tokens,
        "output_tokens": tokens.output_tokens,
        "thought_tokens": tokens.thought_tokens,
        "cached_input_tokens": tokens.cached_input_tokens,
        "cache_write_input_tokens": tokens.cache_write_input_tokens,
        "cost": cost,
        "cost_status": "estimated" if cost is not None else "unknown_model",
    }
    if reasoning_effort is not None:
        usage["reasoning_effort"] = reasoning_effort
    return usage


def _log_structured_call_usage(
    *,
    stage: StageName,
    usage: Dict[str, Any],
) -> None:
    """Log the billable usage captured for one completed agent API call."""
    thought_tokens = int(usage.get("thought_tokens") or 0)
    estimated_cost = usage.get("cost")
    cost_text = (
        f"₩{float(estimated_cost):.4f}"
        if estimated_cost is not None
        else "미확정"
    )
    logger.info(
        "📊 [%s] %s API 호출 완료 | provider=%s | "
        "tokens=(in:%d / out:%d / thought:%d) | 예상 비용=%s",
        usage.get("model") or "unknown",
        stage,
        usage.get("provider") or "unknown",
        int(usage.get("input_tokens") or 0),
        int(usage.get("output_tokens") or 0),
        thought_tokens,
        cost_text,
    )


def _create_gemini_client(api_key: str) -> Any:
    try:
        from google import genai
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("Gemini 사용에는 google-genai 패키지가 필요합니다.") from exc
    return genai.Client(api_key=api_key)


def _call_openai_structured(
    *,
    stage: StageName,
    prompt: str,
    response_model: Type[ModelT],
) -> StructuredAgentResponse[ModelT]:
    provider = "openai"
    api_key = _get_api_key(provider, stage)
    model = _get_model(provider, stage)
    reasoning_effort = _get_openai_reasoning_effort(stage)
    client = OpenAI(api_key=api_key)
    try:
        result = call_openai_structured(
            client=client,
            model=model,
            prompt=prompt,
            response_model=response_model,
            reasoning_effort=reasoning_effort,
        )
    except OpenAIStructuredOutputError as exc:
        usage_data = _openai_usage_data(
            model=model,
            tokens=exc.usage,
            reasoning_effort=reasoning_effort,
        )
        usage_data.update(
            {
                "status": "failed",
                "error_type": type(exc.__cause__ or exc).__name__,
                "error": str(exc)[:500],
                "response_id": exc.response_id,
                "finish_reason": exc.finish_reason,
            }
        )
        _log_structured_call_usage(stage=stage, usage=usage_data)
        raise StructuredAgentCallError(str(exc), usage=usage_data) from exc

    usage_data = _openai_usage_data(
        model=model,
        tokens=result.usage,
        reasoning_effort=reasoning_effort,
    )
    _log_structured_call_usage(stage=stage, usage=usage_data)

    return StructuredAgentResponse(
        stage=stage,
        value=result.value,
        usage=usage_data,
    )


def _call_gemini_structured(
    *,
    stage: StageName,
    prompt: str,
    response_model: Type[ModelT],
) -> StructuredAgentResponse[ModelT]:
    provider = "gemini"
    api_key = _get_api_key(provider, stage)
    model = _get_model(provider, stage)
    client = _create_gemini_client(api_key)
    interaction = client.interactions.create(
        model=model,
        input=prompt,
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": response_model.model_json_schema(),
        },
    )
    usage = getattr(interaction, "usage", None)
    input_tokens = int(getattr(usage, "total_input_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "total_output_tokens", 0) or 0)
    thought_tokens = int(getattr(usage, "total_thought_tokens", 0) or 0)
    usage_data = {
        "provider": provider,
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "thought_tokens": thought_tokens,
        "cost": _estimate_cost_krw(
            provider=provider,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens + thought_tokens,
        ),
    }
    _log_structured_call_usage(stage=stage, usage=usage_data)

    output_text = getattr(interaction, "output_text", None)
    if not output_text:
        raise ValueError(f"Gemini {stage} 구조화 응답이 비어 있습니다.")
    parsed = response_model.model_validate_json(output_text)

    return StructuredAgentResponse(
        stage=stage,
        value=parsed,
        usage=usage_data,
    )


def _call_structured(
    *,
    stage: StageName,
    prompt: str,
    response_model: Type[ModelT],
) -> StructuredAgentResponse[ModelT]:
    provider = _get_provider()
    if provider == "openai":
        response = _call_openai_structured(
            stage=stage,
            prompt=prompt,
            response_model=response_model,
        )
    else:
        response = _call_gemini_structured(
            stage=stage,
            prompt=prompt,
            response_model=response_model,
        )
    return response


def generate_extractor_rule_sync(
    *,
    target_url: str,
    source_url: str,
    sample: StructureSample,
    retry_feedback: Dict[str, Any] | None = None,
) -> StructuredAgentResponse[ExtractorRuleV1]:
    context = json.dumps(
        {
            "target_url": target_url,
            "source_url": source_url,
            "structure_sample": sample.payload,
            "retry_feedback": retry_feedback,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    prompt = _PROMPTS["rule_extractor"].format(context=context)
    response = _call_structured(
        stage="rule_extractor",
        prompt=prompt,
        response_model=ExtractorRuleV1,
    )
    if response.value.source_type != sample.source_type:
        usage = {
            **response.usage,
            "status": "failed",
            "error_type": "ApplicationContractError",
            "error": "생성 규칙의 source_type이 입력 샘플과 다릅니다.",
        }
        raise StructuredAgentCallError(usage["error"], usage=usage)
    unknown_evidence = set(response.value.evidence_ids) - sample.evidence_ids
    if unknown_evidence:
        message = (
            "생성 규칙이 입력에 없는 evidence ID를 참조합니다: "
            + ", ".join(sorted(unknown_evidence))
        )
        usage = {
            **response.usage,
            "status": "failed",
            "error_type": "ApplicationContractError",
            "error": message[:500],
        }
        raise StructuredAgentCallError(message, usage=usage)
    return response


async def generate_extractor_rule(
    *,
    target_url: str,
    source_url: str,
    sample: StructureSample,
    retry_feedback: Dict[str, Any] | None = None,
) -> StructuredAgentResponse[ExtractorRuleV1]:
    return await asyncio.to_thread(
        generate_extractor_rule_sync,
        target_url=target_url,
        source_url=source_url,
        sample=sample,
        retry_feedback=retry_feedback,
    )


def select_source_view_sync(
    request: SourceViewSelectionRequestV1,
) -> StructuredAgentResponse[SourceViewSelectionV1]:
    context = json.dumps(
        request.model_dump(mode="json"),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    prompt = _PROMPTS["view_selector"].format(context=context)
    response = _call_structured(
        stage="view_selector",
        prompt=prompt,
        response_model=SourceViewSelectionV1,
    )
    allowed = {
        (candidate.strategy, candidate.payload_hash)
        for candidate in request.candidates
    }
    selected = (response.value.strategy, response.value.payload_hash)
    if selected not in allowed:
        message = "View Selector가 입력에 없는 후보를 선택했습니다."
        usage = {
            **response.usage,
            "status": "failed",
            "error_type": "ApplicationContractError",
            "error": message,
        }
        raise StructuredAgentCallError(message, usage=usage)
    return response


async def select_source_view(
    request: SourceViewSelectionRequestV1,
) -> StructuredAgentResponse[SourceViewSelectionV1]:
    return await asyncio.to_thread(select_source_view_sync, request)


def evaluate_extraction_result_sync(
    request: ResultEvaluationRequestV2,
) -> StructuredAgentResponse[ResultEvaluationV2]:
    context_payload = request.model_dump(mode="json", exclude_none=True)
    context_payload["evaluation_date"] = datetime.now(
        ZoneInfo("Asia/Seoul")
    ).date().isoformat()
    context_payload["evaluation_timezone"] = "Asia/Seoul"
    context = json.dumps(
        context_payload,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    prompt = _PROMPTS["result_evaluator"].format(context=context)
    logger.info(
        "Result Evaluator 입력 준비 | samples=%d context_chars=%d prompt_chars=%d",
        len(request.samples),
        len(context),
        len(prompt),
    )
    return _call_structured(
        stage="result_evaluator",
        prompt=prompt,
        response_model=ResultEvaluationV2,
    )


async def evaluate_extraction_result(
    request: ResultEvaluationRequestV2,
) -> StructuredAgentResponse[ResultEvaluationV2]:
    return await asyncio.to_thread(evaluate_extraction_result_sync, request)
