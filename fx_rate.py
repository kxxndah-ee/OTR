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


def _fetch_online() -> tuple[float, str]:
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
