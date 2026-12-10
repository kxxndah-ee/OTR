"""
OTR (On The Record) GitHub Actions 평일 08:00~18:00(KST) 1시간 단위 자동 공시 증분 수집 스크립트.

동작 방식:
1. 공개 DART 캐시(data/dart_public_cache.json)를 SQLite에 로드
2. 전체 기간 공시 미구축 시 1999년~현재 전체 기간 공시 + 5개년 재무 일괄 구축,
   이미 구축된 경우 최근 14일 치 신규 공시 증분 수집 (재무는 비어 있거나 08시/18시 KST에 갱신)
3. 4대 매체(더벨·딜사이트·한국경제·매일경제) 최신 공개 기사 헤드라인 수집
4. (선택) GEMINI_API_KEY + DB_ENCRYPTION_KEY + GITHUB_TOKEN/GITHUB_REPO 설정 시
   오늘 이후 신규 접수된 고관심 공시에 대해 4대 매체 관점 자동 브리핑·예상 Q&A 생성 후
   비공개 암호화 볼트(OTR-vault)에 자동 동기화
5. 민감 데이터를 제외한 공개 DART/기사 캐시만 data/dart_public_cache.json으로 갱신
"""

from __future__ import annotations

import os
import sys
from datetime import datetime

from config import DEFAULT_COMPANY_NAME, DEFAULT_STOCK_CODE, load_secrets
from cost_tracker import CostTracker
from dart_client import DartClient, load_public_dart_cache, save_public_dart_cache
from database import KST, OTRDatabase
from media_study import (
    build_media_study_context,
    fetch_peer_similar_issues,
    fetch_target_media_articles,
)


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
    now_kst = datetime.now(KST)
    now_hour_kst = now_kst.hour
    today_yyyymmdd = now_kst.strftime("%Y%m%d")

    full_loaded = db.get_setting(f"full_history_loaded_{stock_code}", "") == "1"
    if (not full_loaded) or db.count_disclosures(stock_code) == 0:
        print(f"[OTR auto_sync] 전체 기간(1999~현재) 공시 및 5개년 재무 일괄 구축 시작 ({company_name} / {stock_code})")
        report = dart.sync_full_history(db, stock_code, company_name)
    else:
        summarizer_fn = None
        if secrets.gemini_api_key:
            tracker = CostTracker(db)
            if not tracker.is_hard_capped():
                from ai_engine import PREngine

                engine = PREngine(db=db, secrets=secrets)
                summarizer_fn = lambda item: engine.summarize_disclosure_one_line(item, actor_role="system")

        refresh_fin = db.count_financials(stock_code) == 0 or now_hour_kst in (8, 18)
        print(
            f"[OTR auto_sync] {now_hour_kst:02d}시 KST 증분 수집 시작 "
            f"({company_name}/{stock_code}, 재무갱신={refresh_fin})"
        )
        report = dart.sync_incremental(
            db,
            stock_code=stock_code,
            company_name=company_name,
            days=14,
            include_financials=refresh_fin,
            summarizer_fn=summarizer_fn,
            max_summarize=5,
        )

    print(f"[OTR auto_sync] DART 결과: {report.message}")
    if not report.ok:
        return 1

    # 전체 기간 단일판매·공급계약체결 및 소송·판결 본문 일괄·증분 백필 (이미 수집된 건은 자동 건너뜀)
    try:
        added_cl, remain_cl = dart.sync_all_contract_and_lawsuit_notes(
            db,
            stock_code=stock_code,
            max_batch=260,
            time_budget_sec=260.0,
        )
        print(f"[OTR auto_sync] 단일판매·소송 본문 수집: 신규 {added_cl}건 저장 (잔여 {remain_cl}건)")
    except Exception as exc:
        print(f"[OTR auto_sync] 단일판매·소송 본문 수집 건너뜀: {exc}")

    # 4대 매체(더벨·딜사이트·한국경제·매일경제) 최신 공개 기사 헤드라인 수집
    try:
        articles, src_label = fetch_target_media_articles(company_name, max_per_outlet=8)
        added_media = db.upsert_media_articles(stock_code, articles)
        print(f"[OTR auto_sync] 4대 매체 기사 수집({src_label}): 조회 {len(articles)}건, 신규 {added_media}건")
    except Exception as exc:
        print(f"[OTR auto_sync] 4대 매체 기사 수집 건너뜀: {exc}")

    # 선택: 오늘 이후 신규 이슈 공시에 대해 자동 브리핑·예상 Q&A 생성 및 비공개 볼트 동기화
    if secrets.gemini_api_key and secrets.db_encryption_key and secrets.has_github_sync:
        try:
            from ai_engine import PREngine
            from security import CryptoManager
            from sync_manager import VaultSyncManager

            crypto = CryptoManager(secrets.db_encryption_key)
            vault_sync = VaultSyncManager(db=db, crypto=crypto, secrets=secrets)
            vault_sync.pull_from_github(replace_existing=True)

            tracker = CostTracker(db)
            if not tracker.is_hard_capped():
                today_watch, _ = db.search_disclosures(
                    stock_code=stock_code,
                    start_date=today_yyyymmdd,
                    only_watch=True,
                    page=1,
                    page_size=5,
                )
                engine = PREngine(db=db, secrets=secrets)
                media_ctx = build_media_study_context(
                    db.list_media_articles(stock_code, limit=16),
                    db.get_media_study_summary(crypto),
                )
                fin_rows = db.get_financials(stock_code)
                guidelines = db.get_guidelines(crypto)
                created = 0
                for d in today_watch[:3]:
                    rno = d["rcept_no"]
                    if db.get_disclosure_briefing(crypto, rno) is not None:
                        continue
                    excerpt = dart.fetch_disclosure_excerpt(rno, d["report_nm"], db=db)
                    try:
                        peer_arts, peer_topics = fetch_peer_similar_issues(
                            title=d["report_nm"],
                            doc_type=d.get("pblntf_ty", ""),
                            excerpt_text=excerpt,
                            company_name=company_name,
                            max_per_outlet=2,
                            max_total=10,
                        )
                    except Exception:
                        peer_arts, peer_topics = [], []
                    br_res, _ = engine.generate_disclosure_briefing_and_qa(
                        disclosure=d,
                        disclosure_excerpt=excerpt,
                        financials=fin_rows,
                        media_study_context=media_ctx,
                        guidelines=guidelines,
                        peer_similar_articles=peer_arts,
                        peer_topic_labels=peer_topics,
                        actor_role="system",
                    )
                    combined_issues = list(br_res.get("key_issues", []))
                    for pc in br_res.get("peer_comparison", []):
                        if pc and str(pc).strip():
                            combined_issues.append(f"[타사사례] {str(pc).strip()}")
                    for art in peer_arts[:8]:
                        dt = art.get("published_at") or "-"
                        outlet = art.get("outlet") or "매체"
                        atitle = art.get("title") or ""
                        aurl = art.get("url") or ""
                        if atitle:
                            line = f"[{dt} | {outlet}] [{atitle}]({aurl})" if aurl.startswith("http") else f"[{dt} | {outlet}] {atitle}"
                            combined_issues.append(f"[타사기사] {line}")
                    db.save_disclosure_briefing(
                        crypto,
                        rcept_no=rno,
                        stock_code=stock_code,
                        report_nm=d["report_nm"],
                        rcept_dt=d["rcept_dt"],
                        risk_level=br_res.get("risk_level", "중간"),
                        briefing=br_res.get("briefing_summary", ""),
                        issues_list=combined_issues,
                        qa_items=br_res.get("expected_qa", []),
                    )
                    created += 1
                if created > 0:
                    push_res = vault_sync.push_to_github(f"auto briefing {created} today disclosures")
                    print(f"[OTR auto_sync] 오늘 신규 이슈 공시 자동 브리핑 {created}건 생성 ({push_res.message})")
        except Exception as exc:
            print(f"[OTR auto_sync] 자동 브리핑 단계 건너뜀: {exc}")

    save_public_dart_cache(db, stock_code)
    print("[OTR auto_sync] 공개 DART·4대 매체 캐시(data/dart_public_cache.json) 갱신 완료")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
