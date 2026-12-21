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


def _is_empty_or_missing_core_json(parsed: Any, json_schema: dict[str, Any]) -> bool:
    """AI가 빈 객체({}) 또는 핵심 본문/항목이 비어 있는 JSON을 반환했는지 검사합니다."""
    if not isinstance(parsed, dict) or not parsed:
        return True
    cand = parsed
    if len(parsed) == 1:
        sole = next(iter(parsed.values()))
        if isinstance(sole, dict) and any(k in sole for k in ("body", "proposals", "headlines")):
            cand = sole
    req = set(json_schema.get("required") or [])
    if "body" in req and not str(cand.get("body") or "").strip():
        return True
    if "proposals" in req and not cand.get("proposals") and not str(cand.get("article_risk_assessment") or "").strip():
        return True
    return False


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

    # 출력 단가에는 사고(thinking)·도구 사용 토큰이 포함되므로 별도 집계된 토큰을 출력에 합산
    if usage is not None and out_tok > 0:
        extra = 0
        for attr in ("total_thought_tokens", "thoughts_token_count", "thought_tokens", "total_tool_use_tokens", "tool_use_prompt_token_count"):
            val = getattr(usage, attr, None)
            if isinstance(val, (int, float)) and val > 0:
                extra += int(val)
        out_tok += extra

    if in_tok <= 0:
        in_tok = estimate_tokens(fallback_input)
    if out_tok <= 0:
        out_tok = estimate_tokens(fallback_output)
    return in_tok, out_tok


class BillingOrCreditError(RuntimeError):
    """Gemini API 결제·선불 크레딧 부족(HTTP 402) 또는 할당량 초과 시 발생하는 예외."""


def translate_provider_error(exc: Exception) -> Optional[BillingOrCreditError]:
    """Gemini API 결제·크레딧 소진·할당량 오류를 사용자 친화적 한국어 메시지로 변환합니다."""
    raw = str(exc or "")
    low = raw.lower()
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)

    is_payment_issue = (
        code == 402
        or "402" in low
        or "payment_required" in low
        or "payment required" in low
        or "prepay" in low
        or "prepaid" in low
        or "insufficient credit" in low
        or "billing account" in low
        or ("credit" in low and ("balance" in low or "depleted" in low or "exhausted" in low))
    )
    if is_payment_issue:
        return BillingOrCreditError(
            "Google AI Studio 결제·크레딧 잔액 문제로 API 호출이 거부되었습니다. "
            "사이드바의 [AI Studio 결제·크레딧 확인]에서 선불 잔액 또는 GCP 무료 크레딧 상태를 확인하세요. "
            f"(원본 오류: {raw[:220]})"
        )

    is_quota_issue = (
        code == 429
        or "resource_exhausted" in low
        or "quota exceeded" in low
        or "rate limit" in low
    )
    if is_quota_issue:
        return BillingOrCreditError(
            "Gemini API 호출 할당량(Quota) 또는 분당 요청 한도에 도달했습니다. "
            "잠시 후 다시 시도하거나 사이드바의 [AI Studio 결제·크레딧 확인]에서 크레딧 및 등급 상태를 확인하세요. "
            f"(원본 오류: {raw[:220]})"
        )
    return None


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
        generation_config: Optional[dict[str, Any]] = None,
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
        if generation_config is not None:
            kwargs["generation_config"] = generation_config

        try:
            interaction = client.interactions.create(**kwargs)
        except Exception as exc:
            translated = translate_provider_error(exc)
            if translated is not None:
                raise translated from exc
            if generation_config is not None:
                kwargs.pop("generation_config", None)
                try:
                    interaction = client.interactions.create(**kwargs)
                except Exception as exc_retry:
                    translated_retry = translate_provider_error(exc_retry)
                    if translated_retry is not None:
                        raise translated_retry from exc_retry
                    raise
            else:
                raise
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
        err1: Exception | None = None
        try:
            resp = self._call_interactions(
                model=model,
                system_instruction=system_instruction,
                user_prompt=user_prompt,
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": json_schema,
                },
                generation_config={
                    "thinking_level": "medium",
                    "max_output_tokens": 16384,
                },
            )
            resp.parsed_json = _extract_json_safely(resp.text)
            if _is_empty_or_missing_core_json(resp.parsed_json, json_schema):
                raise ValueError("AI가 빈 JSON 또는 비어 있는 본문을 반환했습니다.")
            return resp
        except BillingOrCreditError:
            raise
        except Exception as exc:
            err1 = exc

        from google.genai import types

        client = self._get_client()
        err2: Exception | None = None
        try:
            gc_resp = client.models.generate_content(
                model=model,
                contents=user_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    response_mime_type="application/json",
                    response_json_schema=json_schema,
                    max_output_tokens=16384,
                ),
            )
            text = (getattr(gc_resp, "text", None) or "").strip()
            in_tok, out_tok = _extract_usage_tokens(
                gc_resp,
                fallback_input=f"{system_instruction}\n{user_prompt}",
                fallback_output=text,
            )
            resp2 = AIResponse(
                text=text,
                input_tokens=in_tok,
                output_tokens=out_tok,
                model_id=model,
                provider=self.provider_name,
            )
            resp2.parsed_json = _extract_json_safely(text)
            if not _is_empty_or_missing_core_json(resp2.parsed_json, json_schema):
                return resp2
            err2 = ValueError("폴백 1(response_json_schema)도 빈 본문을 반환했습니다.")
        except Exception as exc2:
            translated = translate_provider_error(exc2)
            if translated is not None:
                raise translated from exc2
            err2 = exc2

        # 3차 폴백: strict response_json_schema 없이 순수 JSON 응답 강제
        prop_keys = list((json_schema.get("properties") or {}).keys())
        keys_hint = ", ".join(prop_keys) if prop_keys else "body, headlines"
        plain_prompt = (
            f"{user_prompt}\n\n"
            f"[JSON 출력 필수 지침]\n"
            f"반드시 빈 객체({{}})가 아닌, 다음 키({keys_hint})가 모두 채워진 단일 JSON 객체만 출력하세요."
        )
        try:
            gc_resp3 = client.models.generate_content(
                model=model,
                contents=plain_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    response_mime_type="application/json",
                    max_output_tokens=16384,
                ),
            )
            text3 = (getattr(gc_resp3, "text", None) or "").strip()
            in_tok3, out_tok3 = _extract_usage_tokens(
                gc_resp3,
                fallback_input=f"{system_instruction}\n{plain_prompt}",
                fallback_output=text3,
            )
            resp3 = AIResponse(
                text=text3,
                input_tokens=in_tok3,
                output_tokens=out_tok3,
                model_id=model,
                provider=self.provider_name,
            )
            resp3.parsed_json = _extract_json_safely(text3)
            return resp3
        except Exception as exc3:
            translated3 = translate_provider_error(exc3)
            if translated3 is not None:
                raise translated3 from exc3
            raise RuntimeError(f"AI JSON 생성 실패: {err1} / 폴백1: {err2} / 폴백2: {exc3}") from exc3

    def generate_text_with_file(
        self,
        *,
        model: str,
        system_instruction: str,
        user_prompt: str,
        file_bytes: bytes,
        mime_type: str,
    ) -> AIResponse:
        """PDF·이미지 파일을 멀티모달로 직접 읽어 텍스트(전사 결과)를 생성합니다. (차트·표·슬라이드 이미지 판독용)"""
        import base64
        from google.genai import types

        client = self._get_client()
        text = ""
        in_tok = 0
        out_tok = 0
        err_gc: Exception | None = None
        try:
            gc_resp = client.models.generate_content(
                model=model,
                contents=[
                    types.Part.from_bytes(data=file_bytes, mime_type=mime_type),
                    user_prompt,
                ],
                config=types.GenerateContentConfig(system_instruction=system_instruction),
            )
            text = (getattr(gc_resp, "text", None) or "").strip()
            in_tok, out_tok = _extract_usage_tokens(
                gc_resp,
                fallback_input=f"{system_instruction}\n{user_prompt}",
                fallback_output=text,
            )
        except Exception as exc:
            translated = translate_provider_error(exc)
            if translated is not None:
                raise translated from exc
            err_gc = exc

        if not text:
            part_type = "document" if str(mime_type).lower() == "application/pdf" else "image"
            b64_data = base64.b64encode(file_bytes).decode("ascii")
            try:
                interaction = client.interactions.create(
                    model=model,
                    input=[
                        {"type": part_type, "data": b64_data, "mime_type": mime_type},
                        {"type": "text", "text": user_prompt},
                    ],
                    system_instruction=system_instruction,
                    store=False,
                )
                text = (getattr(interaction, "output_text", None) or "").strip()
                if not text:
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
            except Exception as exc2:
                translated2 = translate_provider_error(exc2)
                if translated2 is not None:
                    raise translated2 from exc2
                if err_gc is not None:
                    raise RuntimeError(f"파일 판독 실패: {err_gc} / 폴백: {exc2}") from exc2
                raise

        return AIResponse(
            text=text,
            input_tokens=in_tok,
            output_tokens=out_tok,
            model_id=model,
            provider=self.provider_name,
        )

    def generate_json_with_image(
        self,
        *,
        model: str,
        system_instruction: str,
        user_prompt: str,
        image_bytes: bytes,
        mime_type: str,
        json_schema: dict[str, Any],
    ) -> AIResponse:
        """멀티모달 이미지 입력(기사 스크린샷·지면 캡처)에서 구조화 JSON을 추출합니다."""
        import base64
        from google.genai import types

        client = self._get_client()
        b64_img = base64.b64encode(image_bytes).decode("ascii")
        text = ""
        in_tok = 0
        out_tok = 0

        try:
            interaction = client.interactions.create(
                model=model,
                input=[
                    {"type": "image", "data": b64_img, "mime_type": mime_type},
                    {"type": "text", "text": user_prompt},
                ],
                system_instruction=system_instruction,
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": json_schema,
                },
                store=False,
            )
            text = (getattr(interaction, "output_text", None) or "").strip()
            if not text:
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
        except Exception as exc:
            translated = translate_provider_error(exc)
            if translated is not None:
                raise translated from exc
            try:
                gc_resp = client.models.generate_content(
                    model=model,
                    contents=[
                        types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                        user_prompt,
                    ],
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        response_mime_type="application/json",
                        response_json_schema=json_schema,
                    ),
                )
                text = (getattr(gc_resp, "text", None) or "").strip()
                in_tok, out_tok = _extract_usage_tokens(
                    gc_resp,
                    fallback_input=f"{system_instruction}\n{user_prompt}",
                    fallback_output=text,
                )
            except Exception as exc2:
                translated2 = translate_provider_error(exc2)
                if translated2 is not None:
                    raise translated2 from exc2
                raise

        resp = AIResponse(
            text=text,
            input_tokens=in_tok,
            output_tokens=out_tok,
            model_id=model,
            provider=self.provider_name,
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
