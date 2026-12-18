"""
OTR 환율(USD/KRW) 자동 조회 모듈.

- 무료 공개 환율 API(open.er-api.com -> frankfurter.app) 순서로 조회하고 6시간 동안 app_settings에 캐시합니다.
- 조회 실패 시 마지막 저장값 -> 기본값(1,380원) 순으로 안전하게 폴백합니다.
"""

from __future__ import annotations

import time
from typing import Any

import requests

FX_CACHE_TTL_SEC = 6 * 3600
FX_DEFAULT_KRW = 1380.0
_FX_MIN, _FX_MAX = 900.0, 2200.0


import re


def parse_naver_usdkrw(html_text: str) -> float:
    """네이버 금융(환율) 페이지 HTML에서 USD/KRW 매매기준율을 추출합니다. 실패 시 0.0."""
    text = html_text or ""
    # (1) 환율 목록 페이지: 미국 USD 블록의 value
    m = re.search(r'FX_USDKRW"[^>]*>.*?<span class="value">\s*([\d,]+(?:\.\d+)?)\s*</span>', text, re.S)
    cands: list[str] = [m.group(1)] if m else []
    # (2) 상세 페이지: 현재가 영역(no_today)의 숫자
    m2 = re.search(r'<p class="no_today">(.*?)</p>', text, re.S)
    if m2:
        inner = re.sub(r"<[^>]+>", "", m2.group(1))
        inner = re.sub(r"[^\d.,]", "", inner)
        if inner:
            cands.append(inner)
    # (3) 검색 환율 카드 등 보조 패턴
    m3 = re.search(r'"(?:closePrice|currentPrice|tradePrice)"\s*:\s*"?([\d,]+(?:\.\d+)?)"?', text)
    if m3:
        cands.append(m3.group(1))
    for c in cands:
        try:
            val = float(c.replace(",", ""))
        except ValueError:
            continue
        if _FX_MIN <= val <= _FX_MAX:
            return val
    return 0.0


def _fetch_naver() -> float:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
    for url in (
        "https://finance.naver.com/marketindex/exchangeDetail.naver?marketindexCd=FX_USDKRW",
        "https://finance.naver.com/marketindex/",
    ):
        try:
            resp = requests.get(url, headers=headers, timeout=6)
            if resp.status_code != 200:
                continue
            resp.encoding = "euc-kr"
            val = parse_naver_usdkrw(resp.text)
            if val > 0:
                return val
        except Exception:
            continue
    return 0.0


def _fetch_online() -> tuple[float, str]:
    naver_val = _fetch_naver()
    if naver_val > 0:
        return naver_val, "네이버 금융"

    sources: list[tuple[str, str]] = [
        ("open.er-api.com", "https://open.er-api.com/v6/latest/USD"),
        ("frankfurter.app", "https://api.frankfurter.app/latest?from=USD&to=KRW"),
        ("currency-api", "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/usd.json"),
    ]
    for name, url in sources:
        try:
            resp = requests.get(url, timeout=5)
            if resp.status_code != 200:
                continue
            data: Any = resp.json()
            rate = None
            if isinstance(data, dict):
                rates = data.get("rates") or {}
                rate = rates.get("KRW")
                if rate is None and isinstance(data.get("usd"), dict):
                    rate = data["usd"].get("krw")
            if rate is not None:
                val = float(rate)
                if _FX_MIN <= val <= _FX_MAX:
                    return val, name
        except Exception:
            continue
    return 0.0, ""


def get_usd_krw(db: Any = None, *, force_refresh: bool = False) -> tuple[float, str]:
    """(원/달러 환율, 출처 설명)을 반환합니다. db가 있으면 app_settings에 6시간 캐시합니다."""
    now = time.time()
    cached_val = 0.0
    cached_at = 0.0
    cached_src = ""
    if db is not None:
        try:
            cached_val = float(db.get_setting("fx_usd_krw", "0") or 0)
            cached_at = float(db.get_setting("fx_usd_krw_at", "0") or 0)
            cached_src = str(db.get_setting("fx_usd_krw_src", "") or "")
        except Exception:
            cached_val, cached_at = 0.0, 0.0
    if not force_refresh and _FX_MIN <= cached_val <= _FX_MAX and (now - cached_at) < FX_CACHE_TTL_SEC:
        return cached_val, f"{cached_src} (캐시)"

    val, src = _fetch_online()
    if val > 0:
        if db is not None:
            try:
                db.set_setting("fx_usd_krw", f"{val:.4f}")
                db.set_setting("fx_usd_krw_at", f"{now:.0f}")
                db.set_setting("fx_usd_krw_src", src)
            except Exception:
                pass
        return val, src
    if _FX_MIN <= cached_val <= _FX_MAX:
        return cached_val, f"{cached_src} (조회 실패 · 마지막 저장값)"
    return FX_DEFAULT_KRW, "기본값 (조회 실패)"
