"""
OTR (On The Record) AI 공급자 어댑터 모듈.

- 기본 구현: 최신 공식 Google GenAI SDK (`google-genai >= 3.5.0`, Interactions API)
- 보안 강화: 모든 호출에 `store=False`를 적용해 민감한 기업 PR 프롬프트의 외부 서버 장기 보관을 차단
- 확장성: `BaseAIProvider` 인터페이스를 통해 추후 Claude / OpenAI 어댑터로 손쉽게 교체 가능
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Optional

from cost_tracker import estimate_tokens


@dataclass
class AIResponse:
    text: str
    input_tokens: int
    output_tokens: int
    model_id: str
    provider: str
    parsed_json: Optional[dict[str, Any]] = None


class BaseAIProvider(ABC):
    """AI 백엔드 교체(Gemini / Claude / OpenAI)를 위한 공통 어댑터 인터페이스."""

    provider_name: str = "base"

    @abstractmethod
    def generate_text(
        self,
        *,
        model: str,
        system_instruction: str,
        user_prompt: str,
    ) -> AIResponse:
        raise NotImplementedError

    @abstractmethod
    def generate_json(
        self,
        *,
        model: str,
        system_instruction: str,
        user_prompt: str,
        json_schema: dict[str, Any],
    ) -> AIResponse:
        raise NotImplementedError


def _extract_json_safely(raw_text: str) -> dict[str, Any]:
    """응답 텍스트에서 JSON 객체를 안전하게 파싱합니다."""
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    match = re.search(r"\{[\s\S]*\}", cleaned)
    if match:
        obj = json.loads(match.group(0))
        if isinstance(obj, dict):
            return obj
    raise ValueError("AI 응답에서 유효한 JSON 객체를 파싱하지 못했습니다.")


def _extract_usage_tokens(interaction: Any, fallback_input: str, fallback_output: str) -> tuple[int, int]:
    """Interactions API 응답의 실제 토큰 사용량을 안전하게 추출합니다."""
    usage = getattr(interaction, "usage", None)
    if usage is None:
        usage = getattr(interaction, "usage_metadata", None)

    in_tok = 0
    out_tok = 0
    if usage is not None:
        for attr in ("total_input_tokens", "input_tokens", "prompt_token_count"):
            val = getattr(usage, attr, None)
            if val is not None:
                in_tok = int(val)
                break
        for attr in ("total_output_tokens", "output_tokens", "candidates_token_count"):
            val = getattr(usage, attr, None)
            if val is not None:
                out_tok = int(val)
                break

    if in_tok <= 0:
        in_tok = estimate_tokens(fallback_input)
    if out_tok <= 0:
        out_tok = estimate_tokens(fallback_output)
    return in_tok, out_tok


class GeminiProvider(BaseAIProvider):
    """최신 공식 google-genai SDK (Interactions API) 기반 Gemini 어댑터."""

    provider_name = "gemini"

    def __init__(self, api_key: str):
        if not api_key or not api_key.strip():
            raise ValueError("GEMINI_API_KEY가 설정되지 않았습니다.")
        self.api_key = api_key.strip()
        self._client = None

    def _get_client(self):
        if self._client is None:
            from google import genai

            self._client = genai.Client(api_key=self.api_key)
        return self._client

    def _call_interactions(
        self,
        *,
        model: str,
        system_instruction: str,
        user_prompt: str,
        response_format: Optional[dict[str, Any]] = None,
    ) -> AIResponse:
        client = self._get_client()
        kwargs: dict[str, Any] = {
            "model": model,
            "input": user_prompt,
            "system_instruction": system_instruction,
            # 민감 PR 프롬프트의 서버 측 장기 보관 비활성화
            "store": False,
        }
        if response_format is not None:
            kwargs["response_format"] = response_format

        interaction = client.interactions.create(**kwargs)
        text = (getattr(interaction, "output_text", None) or "").strip()
        if not text:
            # steps에서 텍스트 파트 폴백 추출
            steps = getattr(interaction, "steps", None) or []
            chunks: list[str] = []
            for step in steps:
                if getattr(step, "type", "") == "model_output":
                    for part in getattr(step, "content", None) or []:
                        if getattr(part, "type", "") == "text" and getattr(part, "text", ""):
                            chunks.append(part.text)
            text = "\n".join(chunks).strip()

        in_tok, out_tok = _extract_usage_tokens(
            interaction,
            fallback_input=f"{system_instruction}\n{user_prompt}",
            fallback_output=text,
        )
        return AIResponse(
            text=text,
            input_tokens=in_tok,
            output_tokens=out_tok,
            model_id=model,
            provider=self.provider_name,
        )

    def generate_text(
        self,
        *,
        model: str,
        system_instruction: str,
        user_prompt: str,
    ) -> AIResponse:
        return self._call_interactions(
            model=model,
            system_instruction=system_instruction,
            user_prompt=user_prompt,
        )

    def generate_json(
        self,
        *,
        model: str,
        system_instruction: str,
        user_prompt: str,
        json_schema: dict[str, Any],
    ) -> AIResponse:
        resp = self._call_interactions(
            model=model,
            system_instruction=system_instruction,
            user_prompt=user_prompt,
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": json_schema,
            },
        )
        resp.parsed_json = _extract_json_safely(resp.text)
        return resp


class FutureAdapterPlaceholder(BaseAIProvider):
    """추후 Claude(Anthropic) 또는 OpenAI 어댑터 연결용 확장 템플릿."""

    def __init__(self, provider_name: str):
        self.provider_name = provider_name

    def generate_text(self, *, model: str, system_instruction: str, user_prompt: str) -> AIResponse:
        raise NotImplementedError(
            f"'{self.provider_name}' 어댑터는 확장 인터페이스가 준비되어 있으며, "
            "현재 배포 버전에서는 'gemini' 공급자를 사용합니다."
        )

    def generate_json(
        self,
        *,
        model: str,
        system_instruction: str,
        user_prompt: str,
        json_schema: dict[str, Any],
    ) -> AIResponse:
        raise NotImplementedError(
            f"'{self.provider_name}' 어댑터는 확장 인터페이스가 준비되어 있으며, "
            "현재 배포 버전에서는 'gemini' 공급자를 사용합니다."
        )


def create_ai_provider(provider_name: str, api_key: str) -> BaseAIProvider:
    name = (provider_name or "gemini").strip().lower()
    if name == "gemini":
        return GeminiProvider(api_key=api_key)
    return FutureAdapterPlaceholder(provider_name=name)
