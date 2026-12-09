"""
OTR (On The Record) GitHub Actions 평일 18:10 KST 자동 공시 증분 수집 스크립트.

동작 방식:
1. 공개 DART 캐시(data/dart_public_cache.json)를 SQLite에 로드
2. Open DART에서 최근 14일 치 신규 공시(최초 실행 시 2년) 및 5개년 재무를 증분 수집
3. (선택) GEMINI_API_KEY가 있고 월 $9.50 하드캡 이내이면 신규 공시 1줄 요약 생성
4. 민감 데이터(아카이브/가이드라인)를 제외한 공개 DART 캐시만 data/dart_public_cache.json으로 갱신
   (실제 SQLite *.db 파일은 .gitignore로 Git 커밋이 차단됨)
"""

from __future__ import annotations

import os
import sys

from config import DEFAULT_COMPANY_NAME, DEFAULT_STOCK_CODE, load_secrets
from cost_tracker import CostTracker
from dart_client import DartClient, load_public_dart_cache, save_public_dart_cache
from database import OTRDatabase


def main() -> int:
    secrets = load_secrets()
    db = OTRDatabase()

    stock_code = os.getenv("OTR_STOCK_CODE") or db.get_setting("stock_code", DEFAULT_STOCK_CODE)
    company_name = os.getenv("OTR_COMPANY_NAME") or db.get_setting("company_name", DEFAULT_COMPANY_NAME)
    db.set_setting("stock_code", stock_code)
    db.set_setting("company_name", company_name)

    load_public_dart_cache(db, stock_code)

    if not secrets.dart_api_key:
        print("[OTR auto_sync] ERROR: DART_API_KEY가 설정되지 않았습니다.", file=sys.stderr)
        return 1

    dart = DartClient(secrets.dart_api_key)

    # DB가 비어 있으면 최근 2년 초기 구축, 아니면 최근 14일 증분 수집
    if db.count_disclosures(stock_code) == 0:
        print(f"[OTR auto_sync] 초기 2년 공시 + 5개년 재무 구축 시작 ({company_name} / {stock_code})")
        report = dart.bootstrap_if_empty(db, stock_code, company_name)
    else:
        summarizer_fn = None
        if secrets.gemini_api_key:
            tracker = CostTracker(db)
            if not tracker.is_hard_capped():
                from ai_engine import PREngine

                engine = PREngine(db=db, secrets=secrets)
                summarizer_fn = lambda item: engine.summarize_disclosure_one_line(item, actor_role="system")

        print(f"[OTR auto_sync] 최근 14일 공시 증분 수집 및 재무 갱신 ({company_name} / {stock_code})")
        report = dart.sync_incremental(
            db,
            stock_code=stock_code,
            company_name=company_name,
            days=14,
            include_financials=True,
            summarizer_fn=summarizer_fn,
            max_summarize=5,
        )

    print(f"[OTR auto_sync] 결과: {report.message}")
    if not report.ok:
        return 1

    save_public_dart_cache(db, stock_code)
    print("[OTR auto_sync] 공개 DART 캐시(data/dart_public_cache.json) 갱신 완료")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
