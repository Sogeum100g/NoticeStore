"""OpenAI-specific structured-output transport normalization.

The application deliberately validates JSON after the API response has been
received.  ``chat.completions.parse`` validates inside the SDK and can raise
before callers can retain usage from an otherwise billable HTTP 200 response.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Generic, Optional, Type, TypeVar

from openai.lib._parsing._completions import type_to_response_format_param
from pydantic import BaseModel, ValidationError


ModelT = TypeVar("ModelT", bound=BaseModel)


@dataclass(frozen=True)
class OpenAITokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    thought_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_input_tokens: int = 0


@dataclass(frozen=True)
class OpenAIStructuredResult(Generic[ModelT]):
    value: ModelT
    usage: OpenAITokenUsage


class OpenAIStructuredOutputError(ValueError):
    """A completed OpenAI call whose output cannot enter the app contract."""

    def __init__(
        self,
        message: str,
        *,
        usage: OpenAITokenUsage,
        response_id: Optional[str] = None,
        finish_reason: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.usage = usage
        self.response_id = response_id
        self.finish_reason = finish_reason


def _token_usage(response: Any) -> OpenAITokenUsage:
    usage = getattr(response, "usage", None)
    input_details = getattr(usage, "prompt_tokens_details", None)
    output_details = getattr(usage, "completion_tokens_details", None)
    return OpenAITokenUsage(
        input_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
        output_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
        thought_tokens=int(getattr(output_details, "reasoning_tokens", 0) or 0),
        cached_input_tokens=int(getattr(input_details, "cached_tokens", 0) or 0),
        cache_write_input_tokens=int(
            getattr(input_details, "cache_write_tokens", 0) or 0
        ),
    )


def call_openai_structured(
    *,
    client: Any,
    model: str,
    prompt: str,
    response_model: Type[ModelT],
    reasoning_effort: Optional[str] = None,
) -> OpenAIStructuredResult[ModelT]:
    """Return a locally validated value while retaining billable usage.

    ``type_to_response_format_param`` is the same pinned-SDK conversion used
    by ``chat.completions.parse``.  Calling ``create`` with that strict schema
    leaves validation under application control, after usage is available.
    """

    request: Dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": type_to_response_format_param(response_model),
    }
    if reasoning_effort is not None:
        request["reasoning_effort"] = reasoning_effort

    response = client.chat.completions.create(**request)
    usage = _token_usage(response)
    response_id = getattr(response, "id", None)

    if not getattr(response, "choices", None):
        raise OpenAIStructuredOutputError(
            "OpenAI 구조화 응답에 choice가 없습니다.",
            usage=usage,
            response_id=response_id,
        )

    choice = response.choices[0]
    finish_reason = getattr(choice, "finish_reason", None)
    message = getattr(choice, "message", None)
    refusal = getattr(message, "refusal", None)
    if refusal:
        raise OpenAIStructuredOutputError(
            f"OpenAI가 구조화 요청을 거부했습니다: {str(refusal)[:500]}",
            usage=usage,
            response_id=response_id,
            finish_reason=finish_reason,
        )
    if finish_reason and finish_reason != "stop":
        raise OpenAIStructuredOutputError(
            f"OpenAI 구조화 응답이 완료되지 않았습니다: {finish_reason}",
            usage=usage,
            response_id=response_id,
            finish_reason=finish_reason,
        )

    content = getattr(message, "content", None)
    if not content:
        raise OpenAIStructuredOutputError(
            "OpenAI 구조화 응답 본문이 비어 있습니다.",
            usage=usage,
            response_id=response_id,
            finish_reason=finish_reason,
        )

    try:
        value = response_model.model_validate_json(content)
    except (ValidationError, ValueError) as exc:
        raise OpenAIStructuredOutputError(
            f"OpenAI 구조화 응답이 애플리케이션 계약을 위반했습니다: {exc}",
            usage=usage,
            response_id=response_id,
            finish_reason=finish_reason,
        ) from exc

    return OpenAIStructuredResult(value=value, usage=usage)


__all__ = [
    "OpenAIStructuredOutputError",
    "OpenAIStructuredResult",
    "OpenAITokenUsage",
    "call_openai_structured",
]
