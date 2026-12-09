"""
OTR (On The Record) — 건설·종합기업 홍보팀용 팩트 기반 언론 코멘트 & 답변 아카이브 웹 앱.

보안 아키텍처:
- 최상단 require_auth() 인증 게이트: 미인증 시 st.stop()으로 사이드바·탭·DB 0바이트 노출 차단
- 일반 팀원 vs 관리자 권한 분리 + 관리자 민감 작업 재인증
- 민감 텍스트(아카이브·가이드라인·참고자료) Fernet 암호화 저장 + 세션 메모리 단독 복호화
  (@st.cache_data에 복호화된 민감 텍스트 절대 캐시 금지)
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pandas as pd
import streamlit as st

# 1) Streamlit 페이지 설정 (반드시 최초 호출)
st.set_page_config(
    page_title="OTR - On The Record",
    page_icon="🎙️",
    layout="centered",
    initial_sidebar_state="collapsed",
)

from ai_engine import (
    PREngine,
    format_checkpoints_text,
    format_citations_text,
    format_followup_qa_text,
)
from auth import logout_user, render_admin_reauth_gate, require_auth
from config import (
    APP_NAME,
    ARCHIVE_STATUSES,
    DEFAULT_COMPANY_NAME,
    DEFAULT_FLASH_MODEL,
    DEFAULT_PRO_MODEL,
    DEFAULT_STOCK_CODE,
    HARD_CAP_USD,
    ISSUE_TAGS,
    MAX_INPUT_TOKEN_WARNING,
    MAX_PAGE_SIZE,
    TONE_OPTIONS,
    load_secrets,
)
from cost_tracker import BudgetHardCapError, CostTracker
from dart_client import DartClient, PBLNTF_TYPE_LABELS
from database import OTRDatabase, now_kst_str
from doc_parser import extract_text_from_bytes
from media_study import (
    THEBELL_DEALSITE_PLAYBOOK,
    build_media_study_context,
    fetch_thebell_dealsite_articles,
)
from retriever import (
    build_selective_context,
    local_analyze_query,
    match_similar_archives,
)
from security import CryptoManager, detect_prompt_injection
from sync_manager import VaultSyncManager
from ui_components import (
    build_excel_bytes,
    inject_responsive_css,
    render_budget_gauge,
    render_comment_card,
    render_copy_button,
    render_top_header,
)


# ======================================================================
# 2) 최상단 보안 게이트 — 미인증 시 이 아래 코드는 단 한 줄도 실행되지 않음
# ======================================================================
secrets = load_secrets()
db = OTRDatabase()
current_role = require_auth(db, secrets)

# 인증 통과 후에만 암호화 관리자 및 반응형 CSS 로드
try:
    crypto = CryptoManager(secrets.db_encryption_key or "")
except ValueError as exc:
    st.error(f"암호화 키 설정 오류: {exc}")
    st.stop()

inject_responsive_css()
db.ensure_default_guidelines(crypto)

vault_sync = VaultSyncManager(db=db, crypto=crypto, secrets=secrets)
cost_tracker = CostTracker(db)
pr_engine = PREngine(db=db, secrets=secrets)
dart_client = DartClient(secrets.dart_api_key)

company_name = db.get_setting("company_name", DEFAULT_COMPANY_NAME)
stock_code = db.get_setting("stock_code", DEFAULT_STOCK_CODE)


# ======================================================================
# 3) 최초 세션 초기화 (GitHub 암호화 볼트 복원 + 공시/재무 Auto-Bootstrap)
# ======================================================================
def run_initial_bootstrap_once() -> None:
    if st.session_state.get("_otr_bootstrapped"):
        return

    # 3-1) Streamlit Cloud 재시작 시 비공개 GitHub 암호화 볼트 자동 복원
    if secrets.has_github_sync and db.count_qa_archive() == 0:
        with st.spinner("비공개 저장소에서 암호화된 아카이브·가이드라인을 동기화하는 중..."):
            res = vault_sync.pull_from_github(replace_existing=True)
            if res.ok and res.counts:
                st.toast(res.message, icon="🔐")

    # 3-2) 공시·재무 DB가 비어 있으면 공개 캐시 로드 또는 최근 2년 공시·5개년 재무 자동 초기 구축
    sc = db.get_setting("stock_code", DEFAULT_STOCK_CODE)
    cn = db.get_setting("company_name", DEFAULT_COMPANY_NAME)
    if db.count_disclosures(sc) == 0 or db.count_financials(sc) == 0:
        with st.spinner(f"{cn}({sc}) 최근 2년 공시·재무 데이터를 초기 구축하는 중..."):
            report = dart_client.bootstrap_if_empty(db, sc, cn)
            if report.ok and (report.inserted_disclosures or report.updated_financial_rows):
                st.toast(report.message, icon="📊")
            elif not report.ok and secrets.dart_api_key:
                st.warning(report.message)

    st.session_state["_otr_bootstrapped"] = True


run_initial_bootstrap_once()


def get_session_decrypted_archives() -> list[dict[str, Any]]:
    """
    인증된 현재 사용자 세션 메모리(st.session_state)에만 복호화 아카이브를 보관합니다.
    (@st.cache_data 전역 캐시 절대 미사용)
    """
    cache = st.session_state.get("_session_archive_cache")
    if cache is None:
        cache = db.get_all_archive_for_memory_matching(crypto)
        st.session_state["_session_archive_cache"] = cache
    return cache


def invalidate_session_archive_cache() -> None:
    st.session_state.pop("_session_archive_cache", None)


def sync_vault_after_mutation(reason: str) -> None:
    """아카이브·가이드라인·참고자료 변경 후 GitHub 암호화 자동 동기화를 시도합니다."""
    invalidate_session_archive_cache()
    res = vault_sync.auto_push_if_enabled(reason)
    if res is not None:
        if res.ok:
            st.toast("암호화 볼트가 비공개 저장소에 자동 동기화되었습니다.", icon="☁️")
        else:
            st.warning(f"로컬 저장 완료 (클라우드 동기화 주의: {res.message})")


# ======================================================================
# 4) 간결한 사이드바 (로고 · 월 $10 게이지 · 모델 · 권한 · 로그아웃)
# ======================================================================
budget_status = cost_tracker.get_budget_status()
flash_model_id, pro_model_id = pr_engine.get_models()

with st.sidebar:
    st.markdown(f"### 🎙️ {APP_NAME}")
    st.caption(f"{company_name} ({stock_code})")

    render_budget_gauge(budget_status, compact=True)

    st.markdown("**현재 AI 모델 구성**")
    st.caption(f"• Flash: `{flash_model_id}`\n• Pro: `{pro_model_id}`")

    role_label = "🛡️ 관리자 (ADMIN)" if current_role == "admin" else "👤 일반 팀원 (MEMBER)"
    st.info(f"접속 권한: **{role_label}**")

    if secrets.has_github_sync:
        st.caption(f"☁️ 클라우드 볼트 동기화: **활성** (`{db.get_setting('last_vault_sync', '미동기화')}`)")
    else:
        st.caption("💾 클라우드 볼트: 수동 `.enc` 백업 모드")

    if st.button("🚪 로그아웃", use_container_width=True):
        logout_user(db, reason="사이드바 로그아웃")


# ======================================================================
# 5) 상단 브랜드 헤더 & 4개 핵심 업무 탭
# ======================================================================
render_top_header(company_name, stock_code, current_role)

tab1, tab2, tab3, tab4 = st.tabs(
    [
        "✍️ 코멘트 작성",
        "📚 답변 아카이브",
        "📊 공시·재무 DB",
        "⚙️ 가이드라인·설정·보안",
    ]
)


# ======================================================================
# [탭 1] 코멘트 작성 (메인)
# ======================================================================
with tab1:
    st.subheader("기자 질의 대응 코멘트 작성")

    if budget_status.is_hard_capped:
        st.error(
            f"🔒 **월 누적 API 추정액(${budget_status.used_usd:.4f})이 ${HARD_CAP_USD:.2f} 하드캡에 도달해 AI 생성이 자동 잠금되었습니다.**\n\n"
            "아래 **기존 답변 아카이브 사전 매칭**은 토큰 소모 없이 계속 이용할 수 있으며, "
            "잠금 해제는 `[가이드라인·설정·보안]` 탭에서 관리자 재인증 후 가능합니다."
        )

    query_text = st.text_area(
        "기자 질의 내용 또는 대응 이슈",
        height=120,
        placeholder="예) 최근 주택 경기 침체 속에서 코오롱글로벌이 주택 사업을 축소하고 탈주택 기조로 전환하는 것인지, 올해 실적 및 PF 우발채무 관리 현황에 대한 공식 입장을 요청합니다.",
        key="tab1_query_input",
    )

    c_tone, c_tag = st.columns(2)
    with c_tone:
        selected_tone = st.selectbox("기사 성향", TONE_OPTIONS, index=0, key="tab1_tone")
    with c_tag:
        selected_tag = st.selectbox("이슈 태그", ISSUE_TAGS, index=0, key="tab1_tag")

    # 프롬프트 인젝션 의심 패턴 실시간 경고
    inj_hits = detect_prompt_injection(query_text)
    if inj_hits:
        st.warning(
            f"⚠️ 보안 안내: 질의문에 시스템 지침 우회·데이터 추출 의심 패턴({', '.join(inj_hits)})이 감지되었습니다. "
            "OTR 보안 가드레일이 해당 지시를 차단하고 순수 언론 대응만 처리합니다."
        )

    # ------------------------------------------------------------------
    # [0단계] AI 호출 전 중복 질의 사전 매칭 (토큰 0 소모)
    # ------------------------------------------------------------------
    col_match_btn, col_preview_tgl = st.columns([1.2, 1.3])
    with col_match_btn:
        manual_match_clicked = st.button(
            "🔍 유사 기존 답변 먼저 찾기 (무료)",
            use_container_width=True,
            key="tab1_find_similar",
        )
    with col_preview_tgl:
        show_db_preview = st.toggle(
            "관련 DB 선별 미리보기",
            value=False,
            key="tab1_preview_toggle",
        )

    all_archives = get_session_decrypted_archives()
    if query_text.strip() or manual_match_clicked:
        similar_matches = match_similar_archives(
            query_text,
            all_archives,
            issue_tag=selected_tag,
            top_k=3,
        )
        if similar_matches:
            st.markdown("#### 💡 AI 호출 전 발견된 유사 기존 답변 (토큰 0 소모)")
            st.caption("이미 적합한 공식 답변이 있다면 새 AI 호출 없이 바로 복사해 활용하세요.")
            for idx, m in enumerate(similar_matches, start=1):
                item = m.item
                status_tag = "[공식 확정]" if item["status"] == "팀 공식 확정" else "[검토 초안]"
                pin_tag = "📌 " if item["is_pinned"] else ""
                kw_str = ", ".join(m.matched_keywords)
                exp_title = (
                    f"{pin_tag}{status_tag} [{item['issue_tag']}] {item['query'][:46]}... "
                    f"({item['updated_at'][:10]} · 일치: {kw_str})"
                )
                with st.expander(exp_title, expanded=(idx == 1 and manual_match_clicked)):
                    st.caption(f"질의 원문: {item['query']}")
                    render_comment_card(
                        title="① 기본형 (기존 저장본)",
                        subtitle=f"조회 {item['view_count']}회 · {item['tone']}",
                        body=item["basic_comment"],
                        variant="match",
                        copy_label="📋 기존 기본형 복사",
                        copy_key=f"prematch_basic_{item['id']}_{idx}",
                    )
                    if item["short_comment"]:
                        render_comment_card(
                            title="② 축약형 (단신·인용용)",
                            subtitle="따옴표 직접 인용",
                            body=item["short_comment"],
                            variant="short",
                            copy_label="📋 기존 축약형 복사",
                            copy_key=f"prematch_short_{item['id']}_{idx}",
                        )
                    if item["risk_comment"]:
                        render_comment_card(
                            title="③ 리스크 방어형",
                            subtitle="비판·우려 대응",
                            body=item["risk_comment"],
                            variant="risk",
                            copy_label="📋 기존 방어형 복사",
                            copy_key=f"prematch_risk_{item['id']}_{idx}",
                        )
                    if st.button(
                        "✓ 이 기존 답변 사용 기록 (조회수 +1)",
                        key=f"prematch_use_{item['id']}_{idx}",
                        use_container_width=True,
                    ):
                        db.increment_archive_view(item["id"])
                        invalidate_session_archive_cache()
                        st.success("기존 답변 재활용이 기록되었습니다.")
        elif manual_match_clicked:
            st.info("답변 아카이브에서 키워드가 일치하는 기존 답변을 찾지 못했습니다. 아래에서 새 코멘트를 생성하세요.")

    # ------------------------------------------------------------------
    # [관련 DB 선별 미리보기] & 30,000토큰 초과 사전 경고
    # ------------------------------------------------------------------
    compact_context_opt = st.session_state.get("tab1_compact_mode", False)
    preview_bundle = None
    if query_text.strip() and show_db_preview:
        local_plan = local_analyze_query(query_text, selected_tag, selected_tone)
        preview_bundle = build_selective_context(
            db,
            crypto,
            stock_code=stock_code,
            query=query_text,
            issue_tag=selected_tag,
            analysis=local_plan,
            decrypted_archives=all_archives,
            compact_mode=compact_context_opt,
        )
        with st.container(border=True):
            st.markdown(
                f"**선별 조회 미리보기** — 공시 {len(preview_bundle.disclosures)}건 · "
                f"재무 {len(preview_bundle.financials)}항목 · 아카이브 {len(preview_bundle.archive_snippets)}건 · "
                f"참고자료 {len(preview_bundle.reference_snippets)}건 · "
                f"예상 입력 약 **{preview_bundle.estimated_input_tokens:,} 토큰**"
            )
            st.caption(f"추출 키워드: {', '.join(local_plan.keywords) or '없음'} | 리스크 민감도: {local_plan.risk_sensitivity}")
            if preview_bundle.exceeds_token_warning:
                st.warning(
                    f"⚠️ 단일 요청 예상 입력({preview_bundle.estimated_input_tokens:,}토큰)이 "
                    f"{MAX_INPUT_TOKEN_WARNING:,}토큰을 초과합니다. 아래 컨텍스트 축소 옵션을 켜서 토큰을 절감하세요."
                )
            compact_context_opt = st.checkbox(
                "컨텍스트 축소 모드 (공시 3건·참고 스니펫 압축으로 토큰 절감)",
                value=compact_context_opt or preview_bundle.exceeds_token_warning,
                key="tab1_compact_mode",
            )
            with st.expander("선별된 컨텍스트 요약 확인", expanded=False):
                st.text(preview_bundle.formatted_context)

    # ------------------------------------------------------------------
    # [새 코멘트 생성] (1단계 Flash 질의 분석 → 2단계 선별 조회 → 3단계 Pro 생성)
    # ------------------------------------------------------------------
    generate_disabled = budget_status.is_hard_capped or not query_text.strip()
    if st.button(
        "✨ 새 코멘트 생성 (Flash 선별 → Pro 작성)",
        type="primary",
        use_container_width=True,
        disabled=generate_disabled,
        key="tab1_generate_btn",
    ):
        if not secrets.gemini_api_key:
            st.error("GEMINI_API_KEY가 설정되지 않았습니다. Secrets 또는 `.env`를 확인하세요.")
        else:
            if inj_hits:
                db.log_audit(
                    event_type="PROMPT_INJECTION_SIGNAL",
                    actor_role=current_role,
                    success=True,
                    detail=f"의심 패턴 감지 후 방어 규칙 적용: {', '.join(inj_hits)}",
                )
            try:
                with st.status("OTR 2단계 선별 조회 및 Pro 코멘트 작성 진행 중...", expanded=True) as status_box:
                    st.write(f"1단계: Flash 모델(`{flash_model_id}`)로 검색 키워드·기간·리스크 분석 중...")
                    analysis, flash_cost = pr_engine.analyze_query_with_flash(
                        query=query_text.strip(),
                        issue_tag=selected_tag,
                        tone=selected_tone,
                        actor_role=current_role,
                    )

                    st.write("2단계: SQLite에서 관련 공시 상위 5건·핵심 재무·스니펫만 압축 조회 중...")
                    ctx_bundle = build_selective_context(
                        db,
                        crypto,
                        stock_code=stock_code,
                        query=query_text.strip(),
                        issue_tag=selected_tag,
                        analysis=analysis,
                        decrypted_archives=all_archives,
                        compact_mode=bool(st.session_state.get("tab1_compact_mode", False)),
                    )
                    if ctx_bundle.exceeds_token_warning and not ctx_bundle.compact_mode:
                        st.warning(
                            f"예상 입력이 {ctx_bundle.estimated_input_tokens:,}토큰(>30,000)으로 자동 축소 모드를 적용합니다."
                        )
                        ctx_bundle = build_selective_context(
                            db,
                            crypto,
                            stock_code=stock_code,
                            query=query_text.strip(),
                            issue_tag=selected_tag,
                            analysis=analysis,
                            decrypted_archives=all_archives,
                            compact_mode=True,
                        )

                    st.write(f"3단계: Pro 모델(`{pro_model_id}`)로 3종 코멘트·리스크 체크포인트·출처 작성 중...")
                    guidelines = db.get_guidelines(crypto)
                    gen_result, pro_meta = pr_engine.generate_pr_comments(
                        query=query_text.strip(),
                        issue_tag=selected_tag,
                        tone=selected_tone,
                        context_bundle=ctx_bundle,
                        guidelines=guidelines,
                        actor_role=current_role,
                    )
                    status_box.update(
                        label=f"생성 완료! (이번 총 추정 비용: ${(flash_cost + pro_meta['cost_usd']):.4f})",
                        state="complete",
                        expanded=False,
                    )

                st.session_state["tab1_last_generation"] = {
                    "query": query_text.strip(),
                    "tone": selected_tone,
                    "issue_tag": selected_tag,
                    "result": gen_result,
                    "meta": pro_meta,
                    "flash_cost": flash_cost,
                    "context_bundle": ctx_bundle,
                    "followup_items": [],
                }
                st.rerun()
            except BudgetHardCapError as exc:
                st.error(str(exc))
            except Exception as exc:
                st.error(f"코멘트 생성 중 오류가 발생했습니다: {exc}")

    # ------------------------------------------------------------------
    # 생성 결과 카드 UI + 원터치 복사 + 아카이브 저장 + 예상 후속 Q&A
    # ------------------------------------------------------------------
    last_gen = st.session_state.get("tab1_last_generation")
    if last_gen:
        res = last_gen["result"]
        meta = last_gen["meta"]
        total_req_cost = float(last_gen.get("flash_cost", 0.0)) + float(meta.get("cost_usd", 0.0))

        st.divider()
        st.markdown("### 📝 생성된 언론 코멘트 (5단 고정 포맷)")
        st.caption(
            f"모델: `{meta.get('model_id')}` · 입력 {meta.get('input_tokens', 0):,} / "
            f"출력 {meta.get('output_tokens', 0):,} 토큰 · 추정 비용 ${total_req_cost:.4f}"
        )

        render_comment_card(
            title="① 기본형 코멘트",
            subtitle="사실관계·공시 근거 중심 공식 답변",
            body=res.get("basic_comment", ""),
            variant="basic",
            copy_label="📋 기본형 복사",
            copy_key="gen_basic",
        )
        render_comment_card(
            title="② 축약형 코멘트",
            subtitle="단신·따옴표 직접 인용용 (1~2문장)",
            body=res.get("short_comment", ""),
            variant="short",
            copy_label="📋 축약형 복사",
            copy_key="gen_short",
        )
        render_comment_card(
            title="③ 리스크 방어형 코멘트",
            subtitle="오독 차단·포트폴리오 다각화 및 통제 기조",
            body=res.get("risk_comment", ""),
            variant="risk",
            copy_label="📋 리스크 방어형 복사",
            copy_key="gen_risk",
        )

        # ④ 리스크 관리 체크포인트
        checkpoints_md = format_checkpoints_text(res.get("risk_checkpoints", []))
        with st.container(border=True):
            st.markdown("#### ④ 리스크 관리 체크포인트")
            st.markdown(checkpoints_md or "- 특이 체크포인트 없음")

        # ⑤ 인용 근거 및 출처
        citations_md = format_citations_text(res.get("citations", []))
        with st.container(border=True):
            st.markdown("#### ⑤ 인용 근거 및 출처")
            st.markdown(citations_md or "- 인용 가능한 DB 근거 없음 (`[DB 내 근거 없음 - 내부 확인 필요]`)")

        # 예상 후속 질문 Q&A 표시 (생성된 경우)
        followup_items = last_gen.get("followup_items", [])
        if followup_items:
            st.markdown("#### 💬 예상 후속 질문 Q&A")
            for idx, fq in enumerate(followup_items, start=1):
                with st.expander(f"Q{idx}. {fq.get('question', '')}", expanded=(idx == 1)):
                    render_comment_card(
                        title=f"권장 답변 A{idx}",
                        subtitle="팩트 기반 후속 대응",
                        body=fq.get("recommended_answer", ""),
                        variant="basic",
                        copy_label=f"📋 후속 답변 A{idx} 복사",
                        copy_key=f"gen_followup_{idx}",
                    )
                    if fq.get("caution"):
                        st.warning(f"주의사항: {fq['caution']}")

        # 하단 액션: 예상 후속 Q&A 추가 생성 & 답변 아카이브 저장
        st.markdown("#### 후속 작업")
        if st.button(
            "💬 예상 후속 질문 Q&A 추가 생성",
            use_container_width=True,
            disabled=budget_status.is_hard_capped,
            key="tab1_followup_btn",
        ):
            try:
                with st.spinner("Pro 모델로 날카로운 예상 후속 질문과 권장 답변을 작성 중..."):
                    guidelines = db.get_guidelines(crypto)
                    fq_items, fq_meta = pr_engine.generate_followup_qa(
                        query=last_gen["query"],
                        issue_tag=last_gen["issue_tag"],
                        tone=last_gen["tone"],
                        generated_result=res,
                        context_bundle=last_gen["context_bundle"],
                        guidelines=guidelines,
                        actor_role=current_role,
                    )
                last_gen["followup_items"] = fq_items
                st.toast(f"예상 후속 Q&A {len(fq_items)}건 생성 완료 (${fq_meta['cost_usd']:.4f})", icon="💬")
                st.rerun()
            except BudgetHardCapError as exc:
                st.error(str(exc))
            except Exception as exc:
                st.error(f"후속 Q&A 생성 실패: {exc}")

        with st.expander("💾 답변 아카이브에 저장 (암호화 보관)", expanded=True):
            with st.form("tab1_save_archive_form"):
                sc1, sc2 = st.columns(2)
                with sc1:
                    save_status = st.selectbox("승인 상태", ARCHIVE_STATUSES, index=0)
                with sc2:
                    save_tag = st.selectbox(
                        "저장 이슈 태그",
                        ISSUE_TAGS,
                        index=ISSUE_TAGS.index(last_gen["issue_tag"]) if last_gen["issue_tag"] in ISSUE_TAGS else 0,
                    )
                save_pin = st.checkbox("상단 고정(자주 쓰는 공식 답변)", value=False)
                save_memo = st.text_input("내부 메모 (기자명·매체·확인 필요 사항 등)", placeholder="예: 2026-12 A경제 김OO 기자 문의 대응")
                save_ok = st.form_submit_button("💾 답변 아카이브에 저장", type="primary", use_container_width=True)

            if save_ok:
                new_id = db.add_qa_archive(
                    crypto,
                    query=last_gen["query"],
                    issue_tag=save_tag,
                    tone=last_gen["tone"],
                    status=save_status,
                    basic_comment=res.get("basic_comment", ""),
                    short_comment=res.get("short_comment", ""),
                    risk_comment=res.get("risk_comment", ""),
                    checkpoints=checkpoints_md,
                    citations=citations_md,
                    followup_qa=format_followup_qa_text(followup_items),
                    memo=save_memo.strip(),
                    is_pinned=save_pin,
                    author_role=current_role,
                )
                sync_vault_after_mutation(f"add archive #{new_id}")
                st.success(f"답변 아카이브(#{new_id})에 암호화 저장되었습니다. [답변 아카이브] 탭에서 언제든 검색·복사할 수 있습니다.")


# ======================================================================
# [탭 2] 답변 아카이브 (기존 답변 모아보기 · 검색 전용 메뉴)
# ======================================================================
with tab2:
    st.subheader("📚 공식 답변 아카이브")
    st.caption("기존 대응 이력을 키워드로 빠르게 검색해 AI 토큰 소모 없이 재활용합니다. (본문 Fernet 암호화 저장)")

    # AI 없이 신규 수동 Q&A 직접 등록
    with st.expander("➕ AI 없이 수동 Q&A 직접 등록", expanded=False):
        with st.form("manual_qa_create_form", clear_on_submit=True):
            m_query = st.text_area("기자 질의 / 주제 *", height=75)
            mc1, mc2, mc3 = st.columns(3)
            with mc1:
                m_tag = st.selectbox("이슈 태그", ISSUE_TAGS, key="m_tag")
            with mc2:
                m_tone = st.selectbox("기사 성향", TONE_OPTIONS, key="m_tone")
            with mc3:
                m_status = st.selectbox("상태", ARCHIVE_STATUSES, index=1, key="m_status")
            m_basic = st.text_area("① 기본형 코멘트 *", height=90)
            m_short = st.text_area("② 축약형 (단신·인용용)", height=65)
            m_risk = st.text_area("③ 리스크 방어형", height=80)
            m_check = st.text_area("④ 리스크 관리 체크포인트", height=60)
            m_cite = st.text_area("⑤ 인용 근거 및 출처 (DART 링크 포함 가능)", height=60)
            m_memo = st.text_input("내부 메모")
            m_pin = st.checkbox("상단 고정(Pin)", value=False)
            m_submit = st.form_submit_button("수동 Q&A 암호화 등록", type="primary", use_container_width=True)

        if m_submit:
            if not m_query.strip() or not m_basic.strip():
                st.error("기자 질의와 ① 기본형 코멘트는 필수 입력 항목입니다.")
            else:
                aid = db.add_qa_archive(
                    crypto,
                    query=m_query.strip(),
                    issue_tag=m_tag,
                    tone=m_tone,
                    status=m_status,
                    basic_comment=m_basic.strip(),
                    short_comment=m_short.strip(),
                    risk_comment=m_risk.strip(),
                    checkpoints=m_check.strip(),
                    citations=m_cite.strip(),
                    followup_qa="",
                    memo=m_memo.strip(),
                    is_pinned=m_pin,
                    author_role=current_role,
                )
                sync_vault_after_mutation(f"manual add archive #{aid}")
                st.success(f"수동 Q&A(#{aid})가 아카이브에 등록되었습니다.")
                st.rerun()

    # 다중 검색 및 필터 바
    arch_kw = st.text_input(
        "통합 키워드 검색 (질의·기본형·축약형·방어형·태그·메모 전체)",
        placeholder="예: PF, 부채비율, 하이테크, 수주, 포트폴리오...",
        key="tab2_search_kw",
    )

    fc1, fc2, fc3 = st.columns(3)
    with fc1:
        f_tag = st.selectbox("이슈 태그", ["전체"] + ISSUE_TAGS, key="tab2_f_tag")
    with fc2:
        f_status = st.selectbox(
            "상태 필터",
            ["전체", "팀 공식 확정만", "자주 쓰는 답변(고정)"],
            key="tab2_f_status",
        )
    with fc3:
        f_tone = st.selectbox("기사 성향", ["전체"] + TONE_OPTIONS, key="tab2_f_tone")

    fc4, fc5, fc6 = st.columns(3)
    with fc4:
        use_date_filter = st.checkbox("기간 필터 적용", value=False, key="tab2_use_dt")
    with fc5:
        f_sort = st.selectbox("정렬", ["최신순", "조회순"], key="tab2_sort")
    with fc6:
        arch_page = st.number_input("페이지 (최대 30건/쪽)", min_value=1, value=1, step=1, key="tab2_page")

    f_start_str = ""
    f_end_str = ""
    if use_date_filter:
        dc1, dc2 = st.columns(2)
        with dc1:
            dt_start = st.date_input("시작일", value=date.today() - timedelta(days=90), key="tab2_dt_start")
            f_start_str = dt_start.strftime("%Y-%m-%d")
        with dc2:
            dt_end = st.date_input("종료일", value=date.today(), key="tab2_dt_end")
            f_end_str = dt_end.strftime("%Y-%m-%d")

    arch_items, arch_total = db.list_qa_archive_decrypted(
        crypto,
        issue_tag=f_tag,
        status_filter=f_status,
        tone=f_tone,
        start_date=f_start_str,
        end_date=f_end_str,
        keyword=arch_kw,
        sort_by=f_sort,
        page=int(arch_page),
        page_size=MAX_PAGE_SIZE,
    )

    st.caption(f"검색 결과: 총 **{arch_total}건** (현재 페이지 {len(arch_items)}건 표시 · 대량 탈취 방지 최대 {MAX_PAGE_SIZE}건 제한)")

    if not arch_items:
        st.info("조건에 일치하는 저장된 답변이 없습니다. [코멘트 작성] 탭에서 생성 후 저장하거나 수동 등록을 이용하세요.")
    else:
        for item in arch_items:
            aid = item["id"]
            badges: list[str] = []
            if item["is_pinned"]:
                badges.append("📌 [고정]")
            if item["status"] == "팀 공식 확정":
                badges.append("✅ [공식 확정]")
            else:
                badges.append("📝 [초안]")
            header_text = (
                f"{' '.join(badges)} [{item['issue_tag']}] "
                f"{item['query'][:48]}{'...' if len(item['query']) > 48 else ''} "
                f"— {item['updated_at'][:10]} (조회 {item['view_count']})"
            )

            with st.expander(header_text, expanded=False):
                st.markdown(
                    f"**질의 원문:** {item['query']}\n\n"
                    f"**분류:** `{item['issue_tag']}` · `{item['tone']}` · `{item['status']}` · "
                    f"최종 수정 `{item['updated_at']}` · 조회 `{item['view_count']}회`"
                )
                if item["memo"]:
                    st.info(f"메모: {item['memo']}")

                render_comment_card(
                    title="① 기본형 코멘트",
                    subtitle=item["status"],
                    body=item["basic_comment"],
                    variant="basic",
                    copy_label="📋 기본형 복사",
                    copy_key=f"arch_basic_{aid}",
                )
                if item["short_comment"]:
                    render_comment_card(
                        title="② 축약형 (단신·인용용)",
                        subtitle="1~2문장",
                        body=item["short_comment"],
                        variant="short",
                        copy_label="📋 축약형 복사",
                        copy_key=f"arch_short_{aid}",
                    )
                if item["risk_comment"]:
                    render_comment_card(
                        title="③ 리스크 방어형",
                        subtitle="비판·우려 대응",
                        body=item["risk_comment"],
                        variant="risk",
                        copy_label="📋 방어형 복사",
                        copy_key=f"arch_risk_{aid}",
                    )
                if item["checkpoints"]:
                    st.markdown("**④ 리스크 관리 체크포인트**")
                    st.markdown(item["checkpoints"])
                if item["citations"]:
                    st.markdown("**⑤ 인용 근거 및 출처**")
                    st.markdown(item["citations"])
                if item["followup_qa"]:
                    st.markdown("**💬 예상 후속 질문 Q&A**")
                    st.text(item["followup_qa"])

                # 카드 내 빠른 관리 버튼
                act1, act2, act3 = st.columns(3)
                with act1:
                    pin_lbl = "📌 고정 해제" if item["is_pinned"] else "📌 상단 고정"
                    if st.button(pin_lbl, key=f"arch_pin_{aid}", use_container_width=True):
                        db.toggle_archive_pin(aid)
                        sync_vault_after_mutation(f"toggle pin #{aid}")
                        st.rerun()
                with act2:
                    next_status = "검토 초안" if item["status"] == "팀 공식 확정" else "팀 공식 확정"
                    st_lbl = "📝 초안으로 전환" if item["status"] == "팀 공식 확정" else "✅ 공식 확정 전환"
                    if st.button(st_lbl, key=f"arch_status_{aid}", use_container_width=True):
                        db.set_archive_status(aid, next_status)
                        sync_vault_after_mutation(f"set status #{aid}")
                        st.rerun()
                with act3:
                    if st.button("👁️ 활용 기록 (+1)", key=f"arch_view_{aid}", use_container_width=True):
                        db.increment_archive_view(aid)
                        invalidate_session_archive_cache()
                        st.rerun()

                # 인라인 수정 폼
                edit_open = st.checkbox("✏️ 이 답변 내용 직접 수정", key=f"arch_edit_chk_{aid}")
                if edit_open:
                    with st.form(f"arch_edit_form_{aid}"):
                        e_query = st.text_area("질의 원문", value=item["query"], height=70)
                        ec1, ec2, ec3 = st.columns(3)
                        with ec1:
                            e_tag = st.selectbox(
                                "이슈 태그",
                                ISSUE_TAGS,
                                index=ISSUE_TAGS.index(item["issue_tag"]) if item["issue_tag"] in ISSUE_TAGS else 0,
                            )
                        with ec2:
                            e_tone = st.selectbox(
                                "기사 성향",
                                TONE_OPTIONS,
                                index=TONE_OPTIONS.index(item["tone"]) if item["tone"] in TONE_OPTIONS else 0,
                            )
                        with ec3:
                            e_status = st.selectbox(
                                "상태",
                                ARCHIVE_STATUSES,
                                index=ARCHIVE_STATUSES.index(item["status"]) if item["status"] in ARCHIVE_STATUSES else 0,
                            )
                        e_basic = st.text_area("① 기본형", value=item["basic_comment"], height=90)
                        e_short = st.text_area("② 축약형", value=item["short_comment"], height=65)
                        e_risk = st.text_area("③ 리스크 방어형", value=item["risk_comment"], height=80)
                        e_check = st.text_area("④ 체크포인트", value=item["checkpoints"], height=65)
                        e_cite = st.text_area("⑤ 인용 근거", value=item["citations"], height=65)
                        e_fq = st.text_area("예상 후속 Q&A", value=item["followup_qa"], height=75)
                        e_memo = st.text_input("메모", value=item["memo"])
                        e_pin = st.checkbox("상단 고정", value=item["is_pinned"])
                        e_save = st.form_submit_button("변경사항 암호화 저장", type="primary", use_container_width=True)

                    if e_save:
                        db.update_qa_archive(
                            aid,
                            crypto,
                            query=e_query.strip(),
                            issue_tag=e_tag,
                            tone=e_tone,
                            status=e_status,
                            basic_comment=e_basic.strip(),
                            short_comment=e_short.strip(),
                            risk_comment=e_risk.strip(),
                            checkpoints=e_check.strip(),
                            citations=e_cite.strip(),
                            followup_qa=e_fq.strip(),
                            memo=e_memo.strip(),
                            is_pinned=e_pin,
                        )
                        sync_vault_after_mutation(f"update archive #{aid}")
                        st.success("수정 내용이 암호화 저장되었습니다.")
                        st.rerun()

                # 삭제 확인 절차 (오삭제 방지)
                del_confirm = st.checkbox("🗑️ 삭제 확인 (체크 후 아래 삭제 버튼 활성화)", key=f"arch_del_chk_{aid}")
                if del_confirm:
                    if st.button(
                        "⚠️ 아카이브 영구 삭제 실행",
                        key=f"arch_del_btn_{aid}",
                        use_container_width=True,
                    ):
                        db.delete_qa_archive(aid)
                        db.log_audit(
                            event_type="ARCHIVE_DELETED",
                            actor_role=current_role,
                            success=True,
                            detail=f"아카이브 #{aid} 삭제 (태그: {item['issue_tag']}, 상태: {item['status']})",
                        )
                        sync_vault_after_mutation(f"delete archive #{aid}")
                        st.warning(f"아카이브 #{aid}가 삭제되었습니다.")
                        st.rerun()


# ======================================================================
# [탭 3] 공시·재무 DB
# ======================================================================
with tab3:
    st.subheader(f"📊 {company_name} ({stock_code}) 공시·재무 DB")
    last_dart = db.get_setting("last_dart_sync", "미동기화")
    st.caption(
        f"마지막 동기화: `{last_dart}` · 누적 공시 `{db.count_disclosures(stock_code)}건` · "
        f"재무 항목 `{db.count_financials(stock_code)}행`"
    )

    # 수동 증분 동기화 (최근 14일)
    sync_col1, sync_col2 = st.columns([2, 1.3])
    with sync_col1:
        ai_sum_opt = st.checkbox(
            "신규 공시 Flash AI 1줄 요약 동시 생성 (소량 토큰 사용)",
            value=False,
            disabled=budget_status.is_hard_capped or not bool(secrets.gemini_api_key),
            key="tab3_ai_sum_opt",
        )
    with sync_col2:
        if st.button("🔄 최신 공시 수동 동기화 (14일)", type="primary", use_container_width=True, key="tab3_sync_btn"):
            if not secrets.dart_api_key:
                st.error("DART_API_KEY가 설정되지 않았습니다.")
            else:
                with st.spinner("금융감독원 Open DART에서 최근 14일 공시 및 최신 재무를 동기화하는 중..."):
                    sum_fn = (
                        (lambda item: pr_engine.summarize_disclosure_one_line(item, actor_role=current_role))
                        if ai_sum_opt
                        else None
                    )
                    rep = dart_client.sync_incremental(
                        db,
                        stock_code=stock_code,
                        company_name=company_name,
                        days=14,
                        include_financials=True,
                        summarizer_fn=sum_fn,
                        max_summarize=5,
                    )
                if rep.ok:
                    st.success(rep.message)
                    st.rerun()
                else:
                    st.error(rep.message)

    st.divider()

    # 3-1) 더벨·딜사이트 기사 스터디 패널 (자본시장 매체 취재 관점 학습)
    st.markdown("#### 🗞️ 더벨 · 딜사이트 기사 스터디 & 공시 이슈 브리핑")
    st.caption(
        "네이버 노출 더벨(thebell)·딜사이트(dealsite) 기사를 스터디해 "
        "사업보고서·단일판매공급계약체결 등 핵심 공시에서 질의가 들어올 쟁점을 선제 브리핑하고 예상 Q&A를 작성합니다."
    )

    media_articles = db.list_media_articles(stock_code, limit=MAX_PAGE_SIZE)
    media_study_summary = db.get_media_study_summary(crypto)

    with st.expander(
        f"📚 더벨·딜사이트 기사 스터디 관리 (수집 기사 {len(media_articles)}건 · "
        f"스터디 요약 {'완료' if media_study_summary else '기본 플레이북 적용'})",
        expanded=False,
    ):
        ms1, ms2 = st.columns(2)
        with ms1:
            if st.button("🔄 더벨·딜사이트 최신 기사 수집 (무료)", use_container_width=True, key="tab3_fetch_media"):
                with st.spinner(f"'{company_name}' 관련 더벨·딜사이트 기사를 수집하는 중..."):
                    fetched, src_lbl = fetch_thebell_dealsite_articles(company_name, max_per_outlet=12)
                    added = db.upsert_media_articles(stock_code, fetched)
                if fetched:
                    st.success(f"{src_lbl}에서 {len(fetched)}건 조회(신규 {added}건 저장)")
                    st.rerun()
                else:
                    st.warning(
                        "자동 RSS에서 최근 기사가 적게 조회되었습니다. 아래 '기사 수동 추가'로 네이버 노출 더벨·딜사이트 기사를 바로 등록하거나 "
                        "Secrets에 `NAVER_CLIENT_ID` / `NAVER_CLIENT_SECRET`을 추가해 보세요."
                    )
        with ms2:
            if st.button(
                "🧠 수집 기사로 스터디 요약 갱신 (Flash)",
                use_container_width=True,
                disabled=budget_status.is_hard_capped or not bool(secrets.gemini_api_key),
                key="tab3_synth_media",
            ):
                try:
                    with st.spinner("Flash 모델로 더벨·딜사이트 기사 논조·핵심 쟁점을 스터디하는 중..."):
                        study_txt, study_meta = pr_engine.synthesize_media_study(
                            articles=media_articles,
                            actor_role=current_role,
                        )
                    db.save_media_study_summary(crypto, study_txt, updated_by=current_role)
                    sync_vault_after_mutation("update thebell/dealsite media study")
                    st.success(f"더벨·딜사이트 스터디 요약 갱신 완료 (${study_meta['cost_usd']:.4f})")
                    st.rerun()
                except BudgetHardCapError as exc:
                    st.error(str(exc))
                except Exception as exc:
                    st.error(f"스터디 요약 실패: {exc}")

        if media_study_summary:
            st.markdown("**📌 당사 더벨·딜사이트 스터디 요약 (암호화 저장)**")
            st.info(media_study_summary)
        else:
            st.caption("기본 내장된 더벨·딜사이트 건설·종합기업 취재 체크리스트(사업보고서·단일판매공급계약체결·PF·유동성)가 자동 적용됩니다.")

        with st.expander("➕ 네이버 노출 더벨·딜사이트 기사 수동 추가 (유료/최신 기사 보강)", expanded=False):
            with st.form("tab3_manual_media_form", clear_on_submit=True):
                mm_col1, mm_col2 = st.columns([1, 2])
                with mm_col1:
                    mm_outlet = st.selectbox("매체", ["더벨", "딜사이트"], key="mm_outlet")
                with mm_col2:
                    mm_date = st.date_input("보도일", value=date.today(), key="mm_date").strftime("%Y-%m-%d")
                mm_title = st.text_input("기사 제목 *", placeholder="예: 코오롱글로벌, 비주택 수주 확대 속 PF 우발채무 관리 관건")
                mm_snippet = st.text_area("기사 핵심 요지 / 기자 질의 포인트", height=80)
                mm_url = st.text_input("네이버 뉴스 / 원문 URL (선택)", placeholder="https://n.news.naver.com/...")
                mm_ok = st.form_submit_button("스터디 목록에 추가", type="primary", use_container_width=True)
            if mm_ok:
                if not mm_title.strip():
                    st.error("기사 제목을 입력하세요.")
                else:
                    db.upsert_media_articles(
                        stock_code,
                        [
                            {
                                "outlet": mm_outlet,
                                "title": mm_title.strip(),
                                "snippet": mm_snippet.strip(),
                                "url": mm_url.strip(),
                                "published_at": mm_date,
                                "source_type": "manual",
                            }
                        ],
                    )
                    st.success("스터디 기사가 등록되었습니다.")
                    st.rerun()

        if media_articles:
            st.markdown("**수집된 더벨·딜사이트 기사 (최신순)**")
            for ma in media_articles[:15]:
                mc_a, mc_b = st.columns([5, 1])
                with mc_a:
                    link_md = f" — [기사 보기]({ma['url']})" if ma.get("url") else ""
                    st.markdown(f"- **[{ma['published_at'] or '-'} | {ma['outlet']}]** {ma['title']}{link_md}")
                    if ma.get("snippet"):
                        st.caption(ma["snippet"][:180])
                with mc_b:
                    if st.button("삭제", key=f"del_ma_{ma['id']}", use_container_width=True):
                        db.delete_media_article(ma["id"])
                        st.rerun()

    st.divider()

    # 3-2) 최근 5개년 주요 재무제표 요약 시계열 표
    st.markdown("#### 📈 최근 5개년 주요 재무제표 요약")
    fin_rows = db.get_financials(stock_code)
    if fin_rows:
        fin_df = pd.DataFrame(fin_rows)
        # 기간별 컬럼 피벗 (연결 우선 표시)
        pivot_df = (
            fin_df.pivot_table(
                index="account_nm",
                columns="period_label",
                values="amount_display",
                aggfunc="first",
            )
            .fillna("-")
        )
        desired_order = [
            "매출액",
            "영업이익",
            "영업이익률(%)",
            "당기순이익",
            "자산총계",
            "부채총계",
            "자본총계",
            "부채비율(%)",
        ]
        ordered_index = [a for a in desired_order if a in pivot_df.index] + [
            a for a in pivot_df.index if a not in desired_order
        ]
        pivot_df = pivot_df.loc[ordered_index]
        # 최신 기간이 왼쪽에 오도록 정렬
        pivot_df = pivot_df[sorted(pivot_df.columns, reverse=True)]
        st.dataframe(pivot_df, use_container_width=True)
    else:
        st.info("재무 데이터가 아직 없습니다. `DART_API_KEY` 설정 후 상단 [최신 공시 수동 동기화]를 눌러주세요.")

    st.divider()

    # 3-3) Open DART 공시 필터 검색 + 이슈 공시 브리핑 & 예상 Q&A
    st.markdown("#### 📑 Open DART 공시 검색 & 이슈 브리핑 · 예상 Q&A")
    d_kw = st.text_input("공시명 · 요약 키워드 검색", placeholder="예: 사업보고서, 단일판매, 잠정실적, 채무보증...", key="tab3_kw")

    df1, df2, df3, df4 = st.columns([1.2, 1.4, 1.1, 0.9])
    with df1:
        d_ty = st.selectbox("공시 유형", ["전체"] + list(PBLNTF_TYPE_LABELS.values()), key="tab3_ty")
    with df2:
        d_only_watch = st.checkbox("🚨 이슈·고관심 공시만", value=False, key="tab3_only_watch")
    with df3:
        d_use_dt = st.checkbox("접수일 기간 필터", value=False, key="tab3_use_dt")
    with df4:
        d_page = st.number_input("페이지", min_value=1, value=1, step=1, key="tab3_page")

    d_start = ""
    d_end = ""
    if d_use_dt:
        ddc1, ddc2 = st.columns(2)
        with ddc1:
            d_start = st.date_input("시작일", value=date.today() - timedelta(days=180), key="tab3_s").strftime("%Y%m%d")
        with ddc2:
            d_end = st.date_input("종료일", value=date.today(), key="tab3_e").strftime("%Y%m%d")

    disclosures, disc_total = db.search_disclosures(
        stock_code=stock_code,
        keyword=d_kw,
        pblntf_ty=d_ty,
        start_date=d_start,
        end_date=d_end,
        only_watch=d_only_watch,
        page=int(d_page),
        page_size=MAX_PAGE_SIZE,
    )
    existing_briefings = {
        b["rcept_no"]: b for b in db.list_disclosure_briefings(crypto, stock_code, limit=MAX_PAGE_SIZE)
    }
    st.caption(f"공시 조회 결과: 총 **{disc_total}건** (현재 페이지 {len(disclosures)}건 · 최대 {MAX_PAGE_SIZE}건 제한)")

    if not disclosures:
        st.info("조건에 일치하는 공시가 없습니다.")
    else:
        for d in disclosures:
            rno = d["rcept_no"]
            raw_dt = d["rcept_dt"]
            dt_fmt = f"{raw_dt[:4]}-{raw_dt[4:6]}-{raw_dt[6:8]}" if len(raw_dt) == 8 else raw_dt
            watch_badge = ""
            if d.get("is_issue_watch"):
                sev = d.get("watch_severity", "중간")
                watch_badge = "🚨 [이슈·높음] " if sev == "높음" else "⚠️ [이슈·중간] "
            saved_brief = existing_briefings.get(rno) or db.get_disclosure_briefing(crypto, rno)
            brief_badge = "✅ [브리핑 완료] " if saved_brief else ""

            with st.expander(f"{watch_badge}{brief_badge}[{dt_fmt}] [{d['pblntf_ty']}] {d['report_nm']}", expanded=False):
                st.markdown(f"**제출인:** {d.get('flr_nm') or '-'} · **접수번호:** `{rno}`")
                if d.get("watch_reason"):
                    st.warning(f"📌 이슈 감시 사유: {d['watch_reason']}")
                if d.get("summary"):
                    st.info(f"AI 1줄 요약: {d['summary']}")

                bc1, bc2 = st.columns(2)
                with bc1:
                    st.link_button("🔗 DART 원문 보기", d["dart_url"], use_container_width=True)
                with bc2:
                    brief_btn_lbl = (
                        "🔄 브리핑·예상 Q&A 재생성 (Pro)"
                        if saved_brief
                        else "📰 이슈 브리핑 & 예상 Q&A 작성 (Pro)"
                    )
                    if st.button(
                        brief_btn_lbl,
                        key=f"tab3_brief_btn_{rno}",
                        type="primary",
                        use_container_width=True,
                        disabled=budget_status.is_hard_capped or not bool(secrets.gemini_api_key),
                    ):
                        try:
                            with st.spinner("DART 공시 원문 발췌 + 더벨·딜사이트 관점 브리핑 및 예상 Q&A 작성 중..."):
                                excerpt = dart_client.fetch_disclosure_excerpt(rno, d["report_nm"])
                                media_ctx = build_media_study_context(media_articles, media_study_summary)
                                guidelines = db.get_guidelines(crypto)
                                br_result, br_meta = pr_engine.generate_disclosure_briefing_and_qa(
                                    disclosure=d,
                                    disclosure_excerpt=excerpt,
                                    financials=fin_rows,
                                    media_study_context=media_ctx,
                                    guidelines=guidelines,
                                    actor_role=current_role,
                                )
                                db.save_disclosure_briefing(
                                    crypto,
                                    rcept_no=rno,
                                    stock_code=stock_code,
                                    report_nm=d["report_nm"],
                                    rcept_dt=d["rcept_dt"],
                                    risk_level=br_result.get("risk_level", "중간"),
                                    briefing=br_result.get("briefing_summary", ""),
                                    issues_list=br_result.get("key_issues", []),
                                    qa_items=br_result.get("expected_qa", []),
                                )
                                sync_vault_after_mutation(f"disclosure briefing {rno}")
                            st.success(f"브리핑 & 예상 Q&A 저장 완료 (${br_meta['cost_usd']:.4f})")
                            st.rerun()
                        except BudgetHardCapError as exc:
                            st.error(str(exc))
                        except Exception as exc:
                            st.error(f"공시 브리핑 생성 오류: {exc}")

                # 저장된 브리핑 및 예상 Q&A 표시
                if saved_brief:
                    risk_lvl = saved_brief.get("risk_level", "중간")
                    risk_icon = "🔴" if risk_lvl == "높음" else ("🟡" if risk_lvl == "중간" else "🟢")
                    st.markdown(f"##### {risk_icon} 홍보팀 이슈 브리핑 (매체 질의 위험도: **{risk_lvl}** · `{saved_brief['updated_at']}`)")
                    render_comment_card(
                        title="① 공시 핵심 팩트 브리핑",
                        subtitle="더벨·딜사이트 취재 관점 반영",
                        body=saved_brief.get("briefing", ""),
                        variant="basic",
                        copy_label="📋 브리핑 요약 복사",
                        copy_key=f"brief_sum_{rno}",
                    )
                    issues_list = saved_brief.get("issues", [])
                    if issues_list:
                        st.markdown("**② 더벨·딜사이트 예상 쟁점 & 리스크 포인트**")
                        st.markdown("\n".join(f"- {iss}" for iss in issues_list))

                    qa_list = saved_brief.get("qa_items", [])
                    if qa_list:
                        st.markdown("**③ 예상 기자 질의 Q&A**")
                        for q_idx, qa in enumerate(qa_list, start=1):
                            q_txt = qa.get("question", "")
                            a_txt = qa.get("recommended_answer", "")
                            c_txt = qa.get("caution", "")
                            render_comment_card(
                                title=f"Q{q_idx}. {q_txt}",
                                subtitle=f"주의: {c_txt}" if c_txt else "팩트 기반 권장 답변",
                                body=a_txt,
                                variant="risk",
                                copy_label=f"📋 Q{q_idx} 권장 답변 복사",
                                copy_key=f"brief_qa_{rno}_{q_idx}",
                            )
                            if st.button(
                                f"💾 Q{q_idx} 답변 아카이브에 저장",
                                key=f"save_brief_qa_{rno}_{q_idx}",
                                use_container_width=True,
                            ):
                                inferred_tag = (
                                    "수주"
                                    if any(k in d["report_nm"] for k in ("단일판매", "공급계약"))
                                    else ("실적·재무" if any(k in d["report_nm"] for k in ("사업보고서", "반기", "분기", "실적")) else "리스크·이슈")
                                )
                                new_aid = db.add_qa_archive(
                                    crypto,
                                    query=f"[공시 예상질의: {d['report_nm']}] {q_txt}",
                                    issue_tag=inferred_tag,
                                    tone="비판·우려" if risk_lvl == "높음" else "중립",
                                    status="검토 초안",
                                    basic_comment=a_txt,
                                    short_comment=a_txt[:220],
                                    risk_comment=a_txt,
                                    checkpoints=f"- {c_txt}" if c_txt else "",
                                    citations=f"- {d['report_nm']} ({dt_fmt}) — [DART 원문]({d['dart_url']})",
                                    memo="더벨·딜사이트 공시 이슈 브리핑에서 자동 등록",
                                    author_role=current_role,
                                )
                                sync_vault_after_mutation(f"save briefing qa archive #{new_aid}")
                                st.success(f"답변 아카이브(#{new_aid})에 저장되었습니다!")

    # 3-3) 관리자 전용 엑셀(.xlsx) 내보내기 (일반 팀원에게는 미노출/차단)
    st.divider()
    with st.expander("📥 관리자 전용 엑셀(.xlsx) 내보내기", expanded=False):
        if render_admin_reauth_gate(db, secrets, purpose_label="공시·재무·아카이브 엑셀 내보내기", key_prefix="tab3_export"):
            if st.button("엑셀 파일 생성 준비", use_container_width=True, key="tab3_prep_xlsx"):
                disc_all = db.get_all_disclosures_for_admin_export(stock_code)
                fin_all = db.get_financials(stock_code)
                arch_all = db.get_all_archive_for_memory_matching(crypto)
                xlsx_bytes = build_excel_bytes(
                    {
                        "공시목록": disc_all,
                        "재무요약": fin_all,
                        "답변아카이브": [
                            {
                                "ID": a["id"],
                                "수정일": a["updated_at"],
                                "상태": a["status"],
                                "고정": "Y" if a["is_pinned"] else "N",
                                "이슈태그": a["issue_tag"],
                                "성향": a["tone"],
                                "질의": a["query"],
                                "기본형": a["basic_comment"],
                                "축약형": a["short_comment"],
                                "리스크방어형": a["risk_comment"],
                                "체크포인트": a["checkpoints"],
                                "출처": a["citations"],
                                "메모": a["memo"],
                            }
                            for a in arch_all
                        ],
                    }
                )
                st.session_state["_admin_xlsx_bytes"] = xlsx_bytes
                db.log_audit(
                    event_type="EXCEL_EXPORT",
                    actor_role="admin",
                    success=True,
                    detail=f"관리자 엑셀 생성 (공시 {len(disc_all)}건, 재무 {len(fin_all)}행, 아카이브 {len(arch_all)}건)",
                )

            if st.session_state.get("_admin_xlsx_bytes"):
                st.download_button(
                    "📥 OTR 통합 엑셀(.xlsx) 다운로드",
                    data=st.session_state["_admin_xlsx_bytes"],
                    file_name=f"OTR_{stock_code}_{date.today().strftime('%Y%m%d')}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                )


# ======================================================================
# [탭 4] 가이드라인 · 설정 · 보안/비용 (관리자 영역 포함)
# ======================================================================
with tab4:
    st.subheader("⚙️ 홍보 가이드라인 · 설정 · 보안 및 비용 관리")

    # 4-1) 기공개 IR·보도자료·기존 Q&A 참고 자료 업로드 관리 (암호화 저장)
    st.markdown("### 1. 참고 자료 라이브러리 (암호화 저장)")
    st.caption("기공개 IR 자료, 보도자료, 기존 Q&A(PDF/TXT/CSV/XLSX)를 업로드하면 텍스트를 추출해 Fernet 암호화 저장하며, 코멘트 작성 시 관련 스니펫만 선별 참조합니다.")

    with st.form("ref_doc_upload_form", clear_on_submit=True):
        u_title = st.text_input("자료 제목", placeholder="예: 2026년 3분기 실적발표 IR 자료")
        u_type = st.selectbox("자료 유형", ["보도자료", "IR 자료", "기존 Q&A", "팩트시트", "기타"])
        u_file = st.file_uploader("파일 선택 (PDF, TXT, CSV, XLSX)", type=["pdf", "txt", "md", "csv", "xlsx", "xls"])
        u_submit = st.form_submit_button("📤 암호화 저장하기", type="primary", use_container_width=True)

    if u_submit:
        if u_file is None:
            st.error("업로드할 파일을 선택하세요.")
        else:
            try:
                extracted = extract_text_from_bytes(u_file.name, u_file.getvalue())
                doc_id = db.add_reference_doc(
                    crypto,
                    title=u_title.strip() or u_file.name,
                    doc_type=u_type,
                    filename=u_file.name,
                    content=extracted,
                    uploaded_by=current_role,
                )
                sync_vault_after_mutation(f"add ref_doc #{doc_id}")
                st.success(f"'{u_title.strip() or u_file.name}' ({len(extracted):,}자) 암호화 저장 완료!")
                st.rerun()
            except Exception as exc:
                st.error(f"파일 추출 실패: {exc}")

    ref_docs = db.list_reference_docs(crypto, include_content=False)
    if ref_docs:
        for rd in ref_docs:
            rc1, rc2 = st.columns([4, 1])
            with rc1:
                st.markdown(
                    f"📄 **[{rd['doc_type']}] {rd['title']}**  \n"
                    f"<span style='font-size:0.78rem;color:#64748B;'>파일: {rd['filename']} · {rd['char_count']:,}자 · {rd['uploaded_at']}</span>",
                    unsafe_allow_html=True,
                )
            with rc2:
                if st.button("삭제", key=f"del_ref_{rd['id']}", use_container_width=True):
                    db.delete_reference_doc(rd["id"])
                    db.log_audit(
                        event_type="REF_DOC_DELETED",
                        actor_role=current_role,
                        success=True,
                        detail=f"참고자료 #{rd['id']} ({rd['title']}) 삭제",
                    )
                    sync_vault_after_mutation(f"delete ref_doc #{rd['id']}")
                    st.rerun()
    else:
        st.info("등록된 참고 자료가 없습니다.")

    st.divider()

    # 4-2) 월별 API 비용 현황 (팀원도 조회 가능, 해제·단가/모델 변경은 관리자 전용)
    st.markdown("### 2. 월 $10 API 예산 및 토큰 사용 현황")
    render_budget_gauge(budget_status, compact=False)

    if budget_status.by_model:
        st.dataframe(
            pd.DataFrame(budget_status.by_model).rename(
                columns={
                    "model_tier": "계층",
                    "model_id": "모델 ID",
                    "calls": "호출 수",
                    "input_tokens": "입력 토큰",
                    "output_tokens": "출력 토큰",
                    "cost_usd": "추정 비용(USD)",
                }
            ),
            use_container_width=True,
            hide_index=True,
        )

    recent_usage = db.list_recent_usage_logs(limit=MAX_PAGE_SIZE)
    if recent_usage:
        with st.expander(f"최근 API 호출 로그 (최대 {MAX_PAGE_SIZE}건)", expanded=False):
            st.dataframe(pd.DataFrame(recent_usage), use_container_width=True, hide_index=True)

    st.divider()

    # 4-3) 관리자 전용 구역 (재인증 필수)
    st.markdown("### 3. 관리자 전용 영역 (가이드라인 · 종목/모델 · 하드캡 해제 · 감사로그 · 백업)")
    if render_admin_reauth_gate(
        db,
        secrets,
        purpose_label="가이드라인 수정 · 종목/모델/단가 변경 · $9.50 하드캡 해제 · 감사로그 · 암호화 백업/복원",
        key_prefix="tab4_admin",
    ):
        # (A) 홍보 가이드라인 편집
        with st.expander("🛡️ 홍보 가이드라인 편집 (금지 표현 · 핵심 메시지 · 대응 기조)", expanded=True):
            gl = db.get_guidelines(crypto)
            with st.form("admin_guidelines_form"):
                gl_forbid = st.text_area("금지 표현 및 차단 프레임", value=gl.get("forbidden_expressions", ""), height=110)
                gl_core = st.text_area("핵심 메시지", value=gl.get("core_messages", ""), height=110)
                gl_stance = st.text_area("언론 대응 기조", value=gl.get("response_stance", ""), height=110)
                gl_save = st.form_submit_button("가이드라인 암호화 저장", type="primary", use_container_width=True)
            if gl_save:
                db.save_guidelines(
                    crypto,
                    {
                        "forbidden_expressions": gl_forbid.strip(),
                        "core_messages": gl_core.strip(),
                        "response_stance": gl_stance.strip(),
                    },
                    updated_by="admin",
                )
                db.log_audit(
                    event_type="GUIDELINES_UPDATED",
                    actor_role="admin",
                    success=True,
                    detail="관리자가 홍보 가이드라인 수정 및 암호화 저장",
                )
                sync_vault_after_mutation("update guidelines")
                st.success("홍보 가이드라인이 암호화 저장되었습니다.")

        # (B) 대상 기업 · 모델 · 토큰 단가 · $9.50 하드캡 제어
        with st.expander("🎛️ 대상 기업 · Flash/Pro 모델 · 토큰 단가 · $9.50 하드캡 제어", expanded=False):
            settings = db.get_all_settings()
            with st.form("admin_model_company_form"):
                mc1, mc2 = st.columns(2)
                with mc1:
                    new_company = st.text_input("대상 기업명", value=settings.get("company_name", DEFAULT_COMPANY_NAME))
                with mc2:
                    new_stock = st.text_input("종목코드 (6자리)", value=settings.get("stock_code", DEFAULT_STOCK_CODE))

                mm1, mm2 = st.columns(2)
                with mm1:
                    new_flash = st.text_input("Flash 모델 ID (질의분석·공시요약)", value=settings.get("flash_model", DEFAULT_FLASH_MODEL))
                with mm2:
                    new_pro = st.text_input("Pro 모델 ID (코멘트·후속Q&A)", value=settings.get("pro_model", DEFAULT_PRO_MODEL))

                st.caption("100만(1M) 토큰당 추정 단가 (USD)")
                p1, p2, p3, p4 = st.columns(4)
                with p1:
                    f_in = st.number_input("Flash 입력($)", min_value=0.0, value=float(settings.get("flash_input_price", "0.10")), step=0.05, format="%.2f")
                with p2:
                    f_out = st.number_input("Flash 출력($)", min_value=0.0, value=float(settings.get("flash_output_price", "0.40")), step=0.05, format="%.2f")
                with p3:
                    p_in = st.number_input("Pro 입력($)", min_value=0.0, value=float(settings.get("pro_input_price", "1.25")), step=0.10, format="%.2f")
                with p4:
                    p_out = st.number_input("Pro 출력($)", min_value=0.0, value=float(settings.get("pro_output_price", "5.00")), step=0.25, format="%.2f")

                save_cfg = st.form_submit_button("기업·모델·단가 설정 저장", type="primary", use_container_width=True)

            if save_cfg:
                stock_changed = new_stock.strip() != stock_code
                db.set_setting("company_name", new_company.strip() or DEFAULT_COMPANY_NAME)
                db.set_setting("stock_code", new_stock.strip() or DEFAULT_STOCK_CODE)
                db.set_setting("flash_model", new_flash.strip() or DEFAULT_FLASH_MODEL)
                db.set_setting("pro_model", new_pro.strip() or DEFAULT_PRO_MODEL)
                db.set_setting("flash_input_price", str(f_in))
                db.set_setting("flash_output_price", str(f_out))
                db.set_setting("pro_input_price", str(p_in))
                db.set_setting("pro_output_price", str(p_out))
                db.log_audit(
                    event_type="SETTINGS_UPDATED",
                    actor_role="admin",
                    success=True,
                    detail=f"기업={new_company}({new_stock}), Flash={new_flash}, Pro={new_pro}",
                )
                sync_vault_after_mutation("update settings")
                if stock_changed:
                    st.session_state["_otr_bootstrapped"] = False
                    st.success("대상 종목이 변경되었습니다. 새 종목의 공시·재무 초기 구축을 진행합니다.")
                else:
                    st.success("모델 및 단가 설정이 저장되었습니다.")
                st.rerun()

            st.markdown("##### 💰 $9.50 월 하드캡 잠금 제어")
            hc1, hc2 = st.columns(2)
            with hc1:
                if st.button("🔓 하드캡 24시간 한시 해제", use_container_width=True, key="admin_unlock_hc"):
                    until_str = cost_tracker.activate_admin_override(hours=24, actor_role="admin")
                    st.warning(f"하드캡이 {until_str} KST까지 한시 해제되었습니다.")
                    st.rerun()
            with hc2:
                if st.button("🔒 하드캡 즉시 재잠금", use_container_width=True, key="admin_relock_hc"):
                    cost_tracker.revoke_admin_override(actor_role="admin")
                    st.info("하드캡 자동 차단 정책이 다시 활성화되었습니다.")
                    st.rerun()

        # (C) 암호화 백업/복원 & GitHub Private 볼트 동기화
        with st.expander("🔐 암호화 백업/복원 (.enc) 및 GitHub 비공개 저장소 동기화", expanded=False):
            if secrets.has_github_sync:
                gh1, gh2 = st.columns(2)
                with gh1:
                    if st.button("☁️ GitHub 볼트 즉시 백업 (Push)", use_container_width=True, key="admin_gh_push"):
                        r = vault_sync.push_to_github("manual admin vault push")
                        db.log_audit(
                            event_type="VAULT_GITHUB_PUSH",
                            actor_role="admin",
                            success=r.ok,
                            detail=r.message,
                        )
                        (st.success if r.ok else st.error)(r.message)
                with gh2:
                    if st.button("☁️ GitHub 볼트 불러오기 (Pull)", use_container_width=True, key="admin_gh_pull"):
                        r = vault_sync.pull_from_github(replace_existing=True)
                        invalidate_session_archive_cache()
                        db.log_audit(
                            event_type="VAULT_GITHUB_PULL",
                            actor_role="admin",
                            success=r.ok,
                            detail=r.message,
                        )
                        (st.success if r.ok else st.error)(r.message)
                        if r.ok:
                            st.rerun()
            else:
                st.info(
                    "앱 코드 저장소가 Public인 경우, **별도의 비공개(Private) 백업 전용 저장소**(예: `kxxndah-ee/OTR-vault`, README 포함 생성)를 만든 뒤 "
                    "`GITHUB_TOKEN`과 `GITHUB_REPO`를 Secrets에 추가하면 암호화 볼트가 자동 동기화됩니다. "
                    "(보안 가드가 공개 저장소로의 백업 업로드를 자동 차단합니다.)"
                )

            st.markdown("##### 원클릭 로컬 암호화 백업/복원 (`.enc`)")
            enc_bytes = vault_sync.create_encrypted_backup_bytes()
            if st.download_button(
                "⬇️ 암호화 백업 파일(.enc) 다운로드",
                data=enc_bytes,
                file_name=f"otr_vault_{date.today().strftime('%Y%m%d')}.enc",
                mime="application/octet-stream",
                use_container_width=True,
                key="admin_dl_enc",
            ):
                db.log_audit(
                    event_type="VAULT_ENC_DOWNLOAD",
                    actor_role="admin",
                    success=True,
                    detail="관리자 암호화 백업(.enc) 다운로드",
                )

            up_enc = st.file_uploader("암호화 백업 파일(.enc) 복원 업로드", type=["enc"], key="admin_up_enc")
            if up_enc is not None:
                if st.button("⚠️ 선택한 .enc 파일로 아카이브·가이드라인 복원", use_container_width=True, key="admin_restore_enc"):
                    res = vault_sync.restore_encrypted_backup_bytes(up_enc.getvalue(), replace_existing=True)
                    invalidate_session_archive_cache()
                    db.log_audit(
                        event_type="VAULT_ENC_RESTORE",
                        actor_role="admin",
                        success=res.ok,
                        detail=res.message,
                    )
                    (st.success if res.ok else st.error)(res.message)
                    if res.ok:
                        st.rerun()

        # (D) 보안 감사 로그 (Audit Log)
        with st.expander("🧾 보안 감사 로그 (로그인·관리자 작업·내보내기·삭제 이력)", expanded=False):
            audit_page = st.number_input("감사 로그 페이지 (최대 30건/쪽)", min_value=1, value=1, step=1, key="admin_audit_page")
            audit_rows, audit_total = db.list_audit_logs(page=int(audit_page), page_size=MAX_PAGE_SIZE)
            st.caption(f"전체 감사 로그: **{audit_total}건**")
            if audit_rows:
                audit_df = pd.DataFrame(audit_rows)
                audit_df["success"] = audit_df["success"].map({1: "성공", 0: "실패/차단"})
                st.dataframe(
                    audit_df.rename(
                        columns={
                            "created_at": "시각(KST)",
                            "event_type": "이벤트",
                            "actor_role": "권한",
                            "success": "결과",
                            "detail": "상세 내용",
                        }
                    )[["시각(KST)", "이벤트", "권한", "결과", "상세 내용"]],
                    use_container_width=True,
                    hide_index=True,
                )
            else:
                st.info("기록된 보안 감사 로그가 없습니다.")
