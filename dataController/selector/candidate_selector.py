import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml
from dotenv import load_dotenv
from openai import OpenAI
from pydantic import BaseModel, Field

from dataController.openai_adapter import (
    OpenAIStructuredOutputError,
    OpenAITokenUsage,
    call_openai_structured,
)

try:
    from .candidate_ranker import build_candidate_pool, rank_candidates
except ImportError:  # pragma: no cover
    from dataController.selector.candidate_ranker import build_candidate_pool, rank_candidates

logger = logging.getLogger(__name__)

CURRENT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = CURRENT_DIR / "prompt_data.yaml"

SUPPORTED_LLM_PROVIDERS = {"openai", "gemini"}
OPENAI_REASONING_EFFORTS = {"none", "low", "medium", "high", "xhigh", "max"}
USD_TO_KRW = 1350
OPENAI_INPUT_USD_PER_MILLION = 0.40
OPENAI_OUTPUT_USD_PER_MILLION = 1.60
OPENAI_MODEL_PRICES = {
    # input, cached input, cache write, output (USD / 1M tokens)
    "gpt-4.1-mini": (0.40, 0.10, 0.40, 1.60),
    "gpt-6-luna": (0.10, 0.01, 0.125, 0.50),
}
GEMINI_INPUT_USD_PER_MILLION = 0.30
GEMINI_OUTPUT_USD_PER_MILLION = 2.50

load_dotenv()

with open(CONFIG_PATH, "r", encoding="utf-8") as f:
    config = yaml.safe_load(f)

RAW_PROMPT = config["prompts"]["api_selector"]
LLM_TOP_K = 4
RULE_ONLY_SINGLE_THRESHOLD = 12
RULE_ONLY_CLEAR_WINNER_SCORE = 22
RULE_ONLY_CLEAR_WINNER_GAP = 6
RULE_ONLY_STRONG_DATA_GAP = 4


class CandidateSelectionResponse(BaseModel):
    index: int = Field(description="선택한 API의 api_index. 유효 후보가 없으면 -1")
    reason: str = Field(description="이 API를 핵심 데이터로 판단한 명확한 근거")


class CandidateSelectionCallError(ValueError):
    """A billable provider response that failed candidate validation."""

    def __init__(self, message: str, *, usage: Dict[str, Any]) -> None:
        super().__init__(message)
        self.usage = usage


def _get_llm_provider() -> str:
    provider = os.getenv("LLM_PROVIDER", "openai").strip().lower()
    if provider == "google":
        provider = "gemini"
    if provider not in SUPPORTED_LLM_PROVIDERS:
        supported = ", ".join(sorted(SUPPORTED_LLM_PROVIDERS))
        raise RuntimeError(
            f"LLM_PROVIDER는 다음 값 중 하나여야 합니다: {supported} (현재: {provider!r})"
        )
    return provider


def _get_openai_model() -> str:
    model = os.getenv("OPENAI_MODEL")
    if not model:
        raise RuntimeError("OPENAI_MODEL 환경 변수가 비어 있습니다.")
    # 과거 OpenAI 호환 Proxy에서 사용한 provider prefix는 OpenAI API 모델
    # 식별자가 아니므로 직접 호출 시 제거한다.
    return model.removeprefix("openai/")


def _get_openai_api_key() -> str:
    """Return the key assigned to API candidate/view selection."""
    api_key = (
        os.getenv("OPENAI_API_KEY_API_SELECTOR")
        # Backward compatibility for deployments that have not renamed the key yet.
        or os.getenv("OPEN_AI_API_KEY_SELECT_API")
        or os.getenv("OPENAI_API_KEY")
    )
    if not api_key:
        raise RuntimeError(
            "OPENAI_API_KEY_API_SELECTOR 또는 OPENAI_API_KEY 환경 변수가 비어 있습니다."
        )
    return api_key


def _get_openai_reasoning_effort() -> Optional[str]:
    value = os.getenv("OPENAI_API_SELECTOR_REASONING_EFFORT") or os.getenv(
        "OPENAI_REASONING_EFFORT"
    )
    if not value:
        return None
    effort = value.strip().casefold()
    if effort not in OPENAI_REASONING_EFFORTS:
        supported = ", ".join(sorted(OPENAI_REASONING_EFFORTS))
        raise RuntimeError(
            "OPENAI_API_SELECTOR_REASONING_EFFORT는 다음 값 중 하나여야 합니다: "
            f"{supported} (현재: {value!r})"
        )
    return effort


def _get_gemini_model() -> str:
    model = os.getenv("GEMINI_MODEL")
    if not model:
        raise RuntimeError("GEMINI_MODEL 환경 변수가 비어 있습니다.")
    return model.removeprefix("models/")


def _get_active_provider_and_model() -> Tuple[str, str]:
    provider = _get_llm_provider()
    if provider == "openai":
        return provider, _get_openai_model()
    return provider, _get_gemini_model()


def _build_candidate_prompt(optimized_candidates: List[Dict[str, Any]]) -> str:
    compact_api_data = json.dumps(
        optimized_candidates,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return RAW_PROMPT.format(api_list=compact_api_data)


def _estimate_cost_krw(
    input_tokens: int,
    output_tokens: int,
    input_usd_per_million: float,
    output_usd_per_million: float,
) -> float:
    cost_in = (input_tokens / 1_000_000) * input_usd_per_million * USD_TO_KRW
    cost_out = (output_tokens / 1_000_000) * output_usd_per_million * USD_TO_KRW
    return cost_in + cost_out


def _openai_usage_data(
    *,
    model: str,
    tokens: OpenAITokenUsage,
    reasoning_effort: Optional[str],
) -> Dict[str, Any]:
    prices = OPENAI_MODEL_PRICES.get(model)
    cached_tokens = min(tokens.cached_input_tokens, tokens.input_tokens)
    cache_write_tokens = min(
        tokens.cache_write_input_tokens,
        max(tokens.input_tokens - cached_tokens, 0),
    )
    uncached_tokens = max(
        tokens.input_tokens - cached_tokens - cache_write_tokens,
        0,
    )
    total_krw = None
    if prices is not None:
        input_price, cached_price, cache_write_price, output_price = prices
        total_krw = (
            (uncached_tokens / 1_000_000) * input_price
            + (cached_tokens / 1_000_000) * cached_price
            + (cache_write_tokens / 1_000_000) * cache_write_price
            + (tokens.output_tokens / 1_000_000) * output_price
        ) * USD_TO_KRW
    usage: Dict[str, Any] = {
        "provider": "openai",
        "model": model,
        "input_tokens": tokens.input_tokens,
        "output_tokens": tokens.output_tokens,
        "thought_tokens": tokens.thought_tokens,
        "cached_input_tokens": tokens.cached_input_tokens,
        "cache_write_input_tokens": tokens.cache_write_input_tokens,
        "cost": total_krw,
        "cost_status": (
            "estimated" if total_krw is not None else "unknown_model"
        ),
    }
    if reasoning_effort is not None:
        usage["reasoning_effort"] = reasoning_effort
    return usage


def classify_candidate_decision(
    ranked_candidates: List[Dict[str, Any]],
) -> Tuple[str, str]:
    """Return accept_rule, defer_to_llm, or reject_or_observe_more."""
    if not ranked_candidates:
        return "reject_or_observe_more", "유효 후보가 없습니다."

    top = ranked_candidates[0]
    top_score = top.get("score", 0)
    top_features = top.get("features") or {}
    has_records = bool(top_features.get("has_repeated_records"))
    is_single_page_update = bool(top_features.get("is_single_page_update"))
    is_youtube_community = bool(top_features.get("is_youtube_community"))

    if (
        top_features.get("looks_like_static_asset")
        or top_features.get("looks_like_telemetry")
        or top_features.get("looks_like_non_content")
    ):
        return "reject_or_observe_more", "상위 후보가 정적 자원 또는 telemetry 잡음입니다."

    if is_single_page_update and top_features.get("is_exact_target"):
        return (
            "accept_rule",
            "등록 URL의 본문 변경을 한 건의 공지로 추적하는 단일 페이지입니다.",
        )

    if is_youtube_community and top_features.get("is_exact_target"):
        return (
            "accept_rule",
            "등록 URL에서 YouTube 커뮤니티 게시물 구조를 확인했습니다.",
        )

    if len(ranked_candidates) == 1:
        if has_records and top_score >= RULE_ONLY_SINGLE_THRESHOLD:
            return "accept_rule", "단일 후보가 반복 레코드와 절대 점수 gate를 통과했습니다."
        if has_records:
            return "defer_to_llm", "단일 후보의 데이터성은 있으나 절대 신뢰도가 낮습니다."
        return "reject_or_observe_more", "단일 후보에 반복 게시물 증거가 없습니다."

    top2_score = ranked_candidates[1].get("score", 0)
    gap = top_score - top2_score
    if (
        has_records
        and top_score >= RULE_ONLY_CLEAR_WINNER_SCORE
        and gap >= RULE_ONLY_CLEAR_WINNER_GAP
    ):
        return "accept_rule", f"1위 후보가 절대 점수와 점수 차 gate를 통과했습니다(gap={gap})."

    if (
        has_records
        and top_features.get("has_title_key")
        and (
            top_features.get("is_jsonp_like")
            or (
                top_features.get("is_json_like")
                and top_features.get("has_list_key")
            )
        )
        and gap >= RULE_ONLY_STRONG_DATA_GAP
    ):
        return "accept_rule", "구조화 목록 후보가 데이터성과 상대 우위 gate를 통과했습니다."

    if any(
        (item.get("features") or {}).get("has_repeated_records")
        for item in ranked_candidates
    ):
        return "defer_to_llm", f"유효한 데이터 후보는 있으나 규칙상 우위가 불충분합니다(gap={gap})."

    return "reject_or_observe_more", "반복 게시물 증거가 있는 후보가 없습니다."


def should_use_llm(ranked_candidates: List[Dict[str, Any]]) -> Tuple[bool, str]:
    decision, reason = classify_candidate_decision(ranked_candidates)
    return decision == "defer_to_llm", reason


def select_rule_based(ranked_candidates: List[Dict[str, Any]], reason: str) -> Optional[Dict[str, Any]]:
    if not ranked_candidates:
        return None
    selected = dict(ranked_candidates[0])
    selected["selection_mode"] = "rule_based"
    selected["selection_reason"] = reason
    return selected


def _optimize_for_llm(candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    optimized: List[Dict[str, Any]] = []
    for item in candidates:
        payload = item.get("payload") or {}
        payload_keys = list(payload.keys())[:10] if isinstance(payload, dict) else []
        features = item.get("features") or {}
        optimized.append(
            {
                "api_index": item.get("api_index"),
                "method_type": item.get("method_type"),
                "type": item.get("type"),
                "source_kind": item.get("source_kind"),
                "api_url": item.get("api_url"),
                "content_type": item.get("content_type"),
                "score": item.get("score"),
                "data_key_hits": item.get("data_key_hits", [])[:8],
                "body_shape": item.get("body_shape"),
                "has_callback_param": item.get("has_callback_param"),
                "payload_keys": payload_keys,
                "feature_summary": {
                    "is_exact_target": features.get("is_exact_target"),
                    "is_same_host": features.get("is_same_host"),
                    "has_title_key": features.get("has_title_key"),
                    "has_date_key": features.get("has_date_key"),
                    "has_list_key": features.get("has_list_key"),
                    "has_total_count": features.get("has_total_count"),
                    "has_repeated_records": features.get("has_repeated_records"),
                    "semantic_record_count": features.get("semantic_record_count"),
                    "title_date_pair_count": features.get("title_date_pair_count"),
                    "has_notice_terms": features.get("has_notice_terms"),
                    "is_single_page_update": features.get("is_single_page_update"),
                    "looks_like_non_content": features.get("looks_like_non_content"),
                    "is_json_like": features.get("is_json_like"),
                    "is_jsonp_like": features.get("is_jsonp_like"),
                    "legacy_endpoint_hint": features.get("legacy_endpoint_hint"),
                },
                "sample": (item.get("sample") or "")[:240],
            }
        )
    return optimized


def _call_openai_select_candidate(optimized_candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
    api_key = _get_openai_api_key()
    model = _get_openai_model()
    reasoning_effort = _get_openai_reasoning_effort()

    client = OpenAI(api_key=api_key)
    prompt = _build_candidate_prompt(optimized_candidates)

    try:
        response = call_openai_structured(
            client=client,
            model=model,
            prompt=prompt,
            response_model=CandidateSelectionResponse,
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
        logger.info(
            "📊 [%s] API Selection 실패 | Tokens: (In:%s / Out:%s / Thought:%s) "
            "| Estimated Cost: %s",
            model,
            usage_data["input_tokens"],
            usage_data["output_tokens"],
            usage_data["thought_tokens"],
            (
                f"₩{usage_data['cost']:.4f}"
                if usage_data["cost"] is not None
                else "미확정"
            ),
        )
        raise CandidateSelectionCallError(str(exc), usage=usage_data) from exc

    usage_data = _openai_usage_data(
        model=model,
        tokens=response.usage,
        reasoning_effort=reasoning_effort,
    )

    logger.info("OpenAI API 직접 호출 완료 (입력 데이터 개수: %d)", len(optimized_candidates))
    logger.info(
        "📊 [%s] API Selection | Tokens: (In:%s / Out:%s / Thought:%s) | "
        "Estimated Cost: %s",
        model,
        usage_data["input_tokens"],
        usage_data["output_tokens"],
        usage_data["thought_tokens"],
        (
            f"₩{usage_data['cost']:.4f}"
            if usage_data["cost"] is not None
            else "미확정"
        ),
    )
    result = response.value.model_dump()
    result["_usage"] = usage_data
    return result


def _create_gemini_client(api_key: str) -> Any:
    try:
        from google import genai
    except ImportError as exc:  # pragma: no cover - production dependency guard
        raise RuntimeError(
            "Gemini 사용에는 google-genai 패키지가 필요합니다. requirements.txt를 설치하세요."
        ) from exc
    return genai.Client(api_key=api_key)


def _call_gemini_select_candidate(optimized_candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
    api_key = os.getenv("GEMINI_API_KEY_SELECT_API") or os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY_SELECT_API 또는 GEMINI_API_KEY 환경 변수가 비어 있습니다."
        )

    model = _get_gemini_model()
    client = _create_gemini_client(api_key)
    prompt = _build_candidate_prompt(optimized_candidates)

    interaction = client.interactions.create(
        model=model,
        input=prompt,
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": CandidateSelectionResponse.model_json_schema(),
        },
    )

    output_text = getattr(interaction, "output_text", None)
    if not output_text:
        raise ValueError("Gemini 응답에서 구조화된 후보 선택 결과를 얻지 못했습니다.")
    parsed = CandidateSelectionResponse.model_validate_json(output_text)

    usage = getattr(interaction, "usage", None)
    in_tokens = int(getattr(usage, "total_input_tokens", 0) or 0)
    out_tokens = int(getattr(usage, "total_output_tokens", 0) or 0)
    thought_tokens = int(getattr(usage, "total_thought_tokens", 0) or 0)
    billable_output_tokens = out_tokens + thought_tokens
    total_krw = _estimate_cost_krw(
        in_tokens,
        billable_output_tokens,
        GEMINI_INPUT_USD_PER_MILLION,
        GEMINI_OUTPUT_USD_PER_MILLION,
    )

    logger.info("Gemini API 직접 호출 완료 (입력 데이터 개수: %d)", len(optimized_candidates))
    logger.info(
        "📊 [%s] API Selection | Tokens: (In:%s / Out:%s / Thought:%s) | Estimated Cost: ₩%.4f",
        model,
        in_tokens,
        out_tokens,
        thought_tokens,
        total_krw,
    )
    result = parsed.model_dump()
    result["_usage"] = {
        "provider": "gemini",
        "model": model,
        "input_tokens": in_tokens,
        "output_tokens": out_tokens,
        "thought_tokens": thought_tokens,
        "cost": total_krw,
    }
    return result


def _call_llm_select_candidate(optimized_candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
    provider = _get_llm_provider()
    if provider == "openai":
        return _call_openai_select_candidate(optimized_candidates)
    return _call_gemini_select_candidate(optimized_candidates)


async def select_with_llm(
    llm_candidates: List[Dict[str, Any]],
    llm_reason: str,
) -> Optional[Dict[str, Any]]:
    optimized_candidates = _optimize_for_llm(llm_candidates)
    response_data: Dict[str, Any] = {}
    try:
        provider, model = _get_active_provider_and_model()
    except RuntimeError:
        provider, model = "LLM", "unconfigured model"
    logger.info(
        "🤖 [LLM 호출] %s/%s를 이용한 핵심 API 선별 작업 시작 | reason=%s",
        provider,
        model,
        llm_reason,
    )

    try:
        response_data = await asyncio.to_thread(_call_llm_select_candidate, optimized_candidates)
        selected_index = int(response_data.get("index"))
        selection_reason = response_data.get("reason", "")
        if selected_index == -1:
            logger.info("🛑 LLM이 입력 후보 중 유효한 목록 데이터가 없다고 판정했습니다.")
            if llm_candidates:
                llm_candidates[0]["_llm_usage"] = response_data.get("_usage") or {}
                llm_candidates[0]["_llm_attempted"] = True
            return None

        selected_candidate = next(
            (item for item in llm_candidates if item.get("api_index") == selected_index),
            None,
        )
        if selected_candidate is None:
            raise ValueError(f"선택된 index {selected_index}에 해당하는 후보가 없습니다.")

        selected = dict(selected_candidate)
        selected["selection_mode"] = "llm"
        selected["selection_reason"] = selection_reason or llm_reason
        selected["llm_gate_reason"] = llm_reason
        selected["_llm_usage"] = response_data.get("_usage") or {}
        return selected

    except Exception as exc:
        logger.warning(
            "⚠️ %s/%s 선택 실패, 규칙 기반 fallback을 사용합니다.",
            provider,
            model,
            exc_info=True,
        )
        fallback = dict(llm_candidates[0])
        fallback["selection_mode"] = "fallback_rule"
        fallback["selection_reason"] = (
            f"{provider}/{model} 선택 실패로 규칙 기반 최상위 후보를 fallback 선택했습니다."
        )
        fallback["llm_gate_reason"] = llm_reason
        failed_usage = getattr(exc, "usage", None) or response_data.get("_usage")
        if failed_usage:
            fallback["_llm_usage"] = failed_usage
            fallback["_llm_attempted"] = True
        return fallback


async def prioritize_candidates(
    candidates: List[Dict[str, Any]],
    target_url: str,
) -> List[Dict[str, Any]]:
    if not candidates:
        return []

    ranked_candidates = rank_candidates(candidates, target_url)
    if not ranked_candidates:
        return []

    llm_candidates = build_candidate_pool(
        ranked_candidates,
        target_url,
        limit=LLM_TOP_K,
    )

    decision, decision_reason = classify_candidate_decision(llm_candidates)
    use_llm = decision == "defer_to_llm"
    logger.info(
        "🧭 후보 3방향 판정 | decision=%s | reason=%s",
        decision,
        decision_reason,
    )

    if decision == "reject_or_observe_more":
        return []
    if decision == "accept_rule":
        selected = select_rule_based(ranked_candidates, decision_reason)
    else:
        selected = await select_with_llm(llm_candidates, decision_reason)
        if selected is None:
            return []

    selected["selection_decision"] = decision
    prioritized: List[Dict[str, Any]] = []
    seen_indexes = set()

    def add(item: Optional[Dict[str, Any]]) -> None:
        if not item:
            return
        index = item.get("api_index")
        if index in seen_indexes:
            return
        prioritized.append(item)
        seen_indexes.add(index)

    add(selected)
    for item in llm_candidates:
        add(item)
    for item in ranked_candidates:
        add(item)
    return prioritized


async def select_candidate(candidates: List[Dict[str, Any]], target_url: str) -> Optional[Dict[str, Any]]:
    prioritized = await prioritize_candidates(candidates, target_url)
    return prioritized[0] if prioritized else None
