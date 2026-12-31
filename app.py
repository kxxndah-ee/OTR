"""
OTR (On The Record) — 건설·종합기업 홍보팀용 팩트 기반 언론 대응 및 아카이브 웹 앱.

특징:
- 이모지·이모티콘 전면 미사용 (공식 기업 홍보 데스크 UI)
- 최상단 require_auth() 인증 게이트 (미인증 시 st.stop() 완전 차단)
- 상단 기업명(종목코드) 옆 [관리자] 버튼으로 관리자 기능 분리 및 재인증 보호
- 5개 메인 업무 탭: 코멘트 작성 / 보도자료 작성 / 밀어내기 자료 작성 / 답변 아카이브 / 공시·재무·자료업로드
- 전체 기간(1999~현재) Open DART 공시 DB + 4대 매체(더벨·딜사이트·한국경제·매일경제) 스터디
- 오늘 이후 신규 공시 및 신규 데이터 업로드 시 자동 이슈 브리핑·예상 Q&A 생성
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import html as _html_mod
import importlib
import io
import mimetypes
import os
import re as _re_mod
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

# 1) Streamlit 페이지 설정 (반드시 최초 호출, 원형 O 파비콘 적용 — PIL 즉시 로딩 생략으로 기동 고속화)
_FAVICON_PATH = Path(__file__).resolve().parent / "assets" / "favicon.png"
_fav_icon: Any = "O"
_fav_b64 = ""
if _FAVICON_PATH.exists():
    try:
        _fav_icon = str(_FAVICON_PATH)
        _fav_b64 = base64.b64encode(_FAVICON_PATH.read_bytes()).decode("ascii")
    except Exception:
        _fav_icon = "O"

st.set_page_config(
    page_title="OTR",
    page_icon=_fav_icon,
    layout="centered",
    initial_sidebar_state="collapsed",
)

# 크롬 탭 고정 및 브라우저·모바일 홈 화면 파비콘 강제 동기화 (원형 O 아이콘)
if _fav_b64:
    components.html(
        f"""
        <script>
            try {{
                const head = window.parent.document.head;
                const existing = head.querySelectorAll("link[rel*='icon'], link[rel='apple-touch-icon']");
                existing.forEach(el => el.remove());
                ['icon', 'shortcut icon', 'apple-touch-icon'].forEach(function(relName) {{
                    const link = window.parent.document.createElement('link');
                    link.type = 'image/png';
                    link.rel = relName;
                    link.href = 'data:image/png;base64,{_fav_b64}';
                    head.appendChild(link);
                }});
            }} catch (e) {{}}
        </script>
        """,
        height=0,
        width=0,
    )

# 파일이 이미 첨부된 상태의 파일 바(tab5_du_file_bar 등) 전체에 추가 파일을 끌어다 놓아도 업로더로 전달
components.html(
    """
    <script>
        (function() {
            try {
                const pWin = window.parent;
                const pDoc = pWin.document;
                if (pWin.__otrFileBarDropBound) return;
                pWin.__otrFileBarDropBound = true;
                const BAR_SEL = [
                    '.st-key-tab5_du_file_bar',
                    '.st-key-tab1_ref_file_bar',
                    '.st-key-tab1_ov_file_bar',
                    '.st-key-tab2_fc_file_bar',
                    '.st-key-tab2_draft_file_bar',
                    '.st-key-tab3_pb_file_bar',
                    '.st-key-tab3_ref_file_bar',
                    '.st-key-tab3_final_file_bar',
                    '.st-key-tab9_memo_file_bar'
                ].join(', ');
                pDoc.addEventListener('dragover', function(e) {
                    const bar = e.target && e.target.closest ? e.target.closest(BAR_SEL) : null;
                    if (!bar) return;
                    e.preventDefault();
                    bar.classList.add('otr-fb-dragover');
                }, true);
                pDoc.addEventListener('dragleave', function(e) {
                    const bar = e.target && e.target.closest ? e.target.closest(BAR_SEL) : null;
                    if (!bar) return;
                    if (!e.relatedTarget || !bar.contains(e.relatedTarget)) {
                        bar.classList.remove('otr-fb-dragover');
                    }
                }, true);
                pDoc.addEventListener('drop', function(e) {
                    const bar = e.target && e.target.closest ? e.target.closest(BAR_SEL) : null;
                    if (!bar) return;
                    bar.classList.remove('otr-fb-dragover');
                    if (e.target.closest('[data-testid="stFileUploaderDropzone"]')) return;
                    const files = e.dataTransfer && e.dataTransfer.files;
                    if (!files || !files.length) return;
                    const input = bar.querySelector('input[type="file"]');
                    if (!input) return;
                    e.preventDefault();
                    e.stopPropagation();
                    const dt = new DataTransfer();
                    for (let i = 0; i < files.length; i++) dt.items.add(files[i]);
                    input.files = dt.files;
                    input.dispatchEvent(new Event('change', { bubbles: true }));
                }, true);
            } catch (err) {}
        })();
    </script>
    """,
    height=0,
    width=0,
)

# Streamlit Cloud 핫 리로드 시 구버전 모듈이 sys.modules에 남아 발생하는 AttributeError/ImportError 방지
_LOCAL_MODULE_ORDER = (
    "config",
    "security",
    "fx_rate",
    "dart_fulltext",
    "doc_parser",
    "article_fetcher",
    "factcheck_report",
    "media_study",
    "database",
    "dart_client",
    "cost_tracker",
    "ai_provider",
    "retriever",
    "ai_engine",
    "auth",
    "sync_manager",
    "ui_components",
)


def _get_module_mtime(mod: Any) -> float | None:
    """모듈 파일의 수정 시각(mtime)을 반환합니다."""
    mod_file = getattr(mod, "__file__", None)
    if not mod_file:
        return None
    try:
        return os.path.getmtime(mod_file)
    except OSError:
        return None


def _ensure_fresh_local_modules() -> None:
    """로컬 모듈 파일이 갱신되었거나 의존 모듈이 리로드된 경우 위상 순서대로 새로고침합니다."""
    any_reloaded = False
    for mod_name in _LOCAL_MODULE_ORDER:
        mod = sys.modules.get(mod_name)
        if mod is None:
            mod = importlib.import_module(mod_name)
            cur_mtime = _get_module_mtime(mod)
            if cur_mtime is not None:
                mod._otr_loaded_mtime = cur_mtime
            continue
        cur_mtime = _get_module_mtime(mod)
        prev_mtime = getattr(mod, "_otr_loaded_mtime", None)
        if any_reloaded or prev_mtime is None or (cur_mtime is not None and cur_mtime != prev_mtime):
            mod = importlib.reload(mod)
            any_reloaded = True
            cur_mtime = _get_module_mtime(mod)
        if cur_mtime is not None:
            mod._otr_loaded_mtime = cur_mtime


_ensure_fresh_local_modules()

import cost_tracker as _cost_tracker_mod
import dart_client as _dart_client_mod
from article_fetcher import fetch_article_from_url

from auth import logout_user, render_admin_reauth_gate, require_auth

from ai_engine import (
    PREngine,
    format_checkpoints_text,
    format_citations_text,
    format_followup_qa_text,
    format_reporter_gaps_text,
)

from config import (
    APP_NAME,
    ARCHIVE_STATUSES,
    DEFAULT_COMPANY_NAME,
    DEFAULT_FLASH_MODEL,
    DEFAULT_GUIDE_COMMENT,
    DEFAULT_GUIDE_FEATURE_ARTICLE,
    DEFAULT_GUIDE_PRESS_RELEASE,
    DEFAULT_GUIDE_PUSHBACK,
    DEFAULT_GUIDE_QA,
    DEFAULT_PRICING,
    DEFAULT_PRO_MODEL,
    DEFAULT_STOCK_CODE,
    HARD_CAP_USD,
    ISSUE_TAGS,
    MAX_INPUT_TOKEN_WARNING,
    MAX_PAGE_SIZE,
    MONTHLY_BUDGET_USD,
    TONE_OPTIONS,
    load_secrets,
)
from cost_tracker import BudgetHardCapError, CostTracker
from dart_client import DartClient, PBLNTF_TYPE_LABELS
from database import KST, OTRDatabase
from doc_parser import extract_text_from_bytes
from fx_rate import get_usd_krw
from factcheck_report import (
    build_factcheck_report_html,
    build_factcheck_report_pdf,
    count_verdicts,
    normalize_article_paragraphs,
)
from media_study import (
    TOP20_CONSTRUCTORS_2026,
    build_media_study_context,
    fetch_kgc_period_news,
    fetch_naver_news_by_keywords,
    fetch_peer_similar_issues,
    fetch_target_media_articles,
    fetch_top20_industry_news,
)
from retriever import (
    build_selective_context,
    deduplicate_disclosures_prefer_latest,
    extract_document_media_outlet,
    extract_document_release_date,
    extract_factcheck_keywords,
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
    render_fact_check_redline,
    render_sticky_rich_editor,
    render_top_header_with_admin_button,
)

PUSHBACK_TYPES = [
    "긍정 성과 확산형 (포지티브 기획기사·보도자료)",
    "팩트 중심 오해 해소형 (설명·반론 자료)",
    "기자 백그라운드 브리핑 노트형 (비공식 설명용)",
]

TARGET_MEDIA_TYPES = [
    "전체",
    "경제지 (한국경제·매일경제)",
    "자본시장 전문지 (더벨·딜사이트)",
    "종합일간지",
    "건설·산업 전문지",
]


# ======================================================================
# 2) 최상단 보안 게이트 — 미인증 시 이 아래 코드는 단 한 줄도 실행되지 않음
# ======================================================================
secrets = load_secrets()
db = OTRDatabase()
current_role = require_auth(db, secrets)

try:
    crypto = CryptoManager(secrets.db_encryption_key or "")
except ValueError as exc:
    st.error(f"암호화 키 설정 오류: {exc}")
    st.stop()

inject_responsive_css()
if not st.session_state.get("_otr_guidelines_ensured"):
    db.ensure_default_guidelines(crypto)
    st.session_state["_otr_guidelines_ensured"] = True

vault_sync = VaultSyncManager(db=db, crypto=crypto, secrets=secrets)
cost_tracker = CostTracker(db)
pr_engine = PREngine(db=db, secrets=secrets)
dart_client = DartClient(secrets.dart_api_key)

company_name = db.get_setting("company_name", DEFAULT_COMPANY_NAME)
stock_code = db.get_setting("stock_code", DEFAULT_STOCK_CODE)
today_kst_yyyymmdd = datetime.now(KST).strftime("%Y%m%d")
today_kst_iso = datetime.now(KST).strftime("%Y-%m-%d")


# ======================================================================
# 3) 최초 세션 초기화 (GitHub 암호화 볼트 복원 + 전체 기간 공시/재무 구축)
# ======================================================================
def run_initial_bootstrap_once() -> None:
    if st.session_state.get("_otr_bootstrapped"):
        return

    if secrets.has_github_sync and db.count_qa_archive() == 0 and not db.get_setting("last_vault_sync", ""):
        with st.spinner("비공개 저장소에서 암호화된 아카이브·사용량·설정을 동기화하는 중..."):
            res = vault_sync.pull_from_github(replace_existing=True)
            st.session_state["_vault_pull_ok"] = bool(res.ok)
    else:
        st.session_state.setdefault("_vault_pull_ok", True)

    sc = db.get_setting("stock_code", DEFAULT_STOCK_CODE)
    cn = db.get_setting("company_name", DEFAULT_COMPANY_NAME)
    from dart_client import get_public_dart_cache_meta, load_public_dart_cache

    cache_meta = get_public_dart_cache_meta(sc)
    last_loaded_cache = db.get_setting("last_public_cache_synced_at", "")
    need_cache_merge = bool(cache_meta) and (
        cache_meta.get("synced_at", "") != last_loaded_cache
        or db.count_disclosures(sc) < int(cache_meta.get("disclosures_count", 0))
        or db.count_disclosure_notes(sc) < int(cache_meta.get("notes_count", 0))
        or db.count_financials(sc) == 0
    )
    if need_cache_merge or db.count_disclosures(sc) == 0 or db.count_financials(sc) == 0:
        load_public_dart_cache(db, sc)
    if db.count_disclosures(sc) == 0 or db.count_financials(sc) == 0:
        with st.spinner(f"{cn}({sc}) 초기 공시·재무 데이터를 불러오는 중..."):
            report = dart_client.bootstrap_if_empty(db, sc, cn)
            if not report.ok and secrets.dart_api_key:
                st.warning(report.message)

    st.session_state["_otr_bootstrapped"] = True


run_initial_bootstrap_once()

# 실행 중 세션이라도 GitHub Actions가 갱신한 최신 DART 캐시가 있으면 즉시 병합 (mtime 메모리 캐시로 0.1ms 이내 검사)
_cur_cache_meta = _dart_client_mod.get_public_dart_cache_meta(stock_code)
_last_synced_cache_ts = st.session_state.get("_otr_last_checked_cache_ts", "")
if _cur_cache_meta and _cur_cache_meta.get("synced_at", "") != _last_synced_cache_ts:
    if (
        _cur_cache_meta.get("synced_at", "") != db.get_setting("last_public_cache_synced_at", "")
        or db.count_disclosures(stock_code) < int(_cur_cache_meta.get("disclosures_count", 0))
        or db.count_disclosure_notes(stock_code) < int(_cur_cache_meta.get("notes_count", 0))
    ):
        _dart_client_mod.load_public_dart_cache(db, stock_code)
    st.session_state["_otr_last_checked_cache_ts"] = _cur_cache_meta.get("synced_at", "")


def _build_comment_ref_doc_entry(
    *,
    query_text: str,
    issue_tag: str,
    tone: str,
    basic_comment: str,
    short_comment: str,
    risk_comment: str,
    checkpoints: str,
    citations: str,
    created_date: str = "",
) -> tuple[str, str]:
    """코멘트 작성 결과를 [파일 리스트 -> 코멘트]에 저장할 (제목, 본문)으로 구성합니다."""
    first_line = ""
    for ln in str(query_text or "").splitlines():
        cleaned = ln.replace("[기사 제목]", "").strip()
        if cleaned and not cleaned.startswith("[기사 링크]"):
            first_line = cleaned
            break
    short_topic = (first_line[:44] + ("..." if len(first_line) > 44 else "")) or "언론 대응 코멘트"
    dt_prefix = created_date or today_kst_iso
    title = f"{dt_prefix.replace('-', '')[2:]}_{short_topic}"
    parts = [
        f"배포일: {dt_prefix}",
        f"이슈 태그: {issue_tag} | 기사 성향: {tone}",
        f"\n[이슈]\n{str(query_text or '').strip()}",
        f"\n[1. 기본형 코멘트]\n{str(basic_comment or '').strip()}",
    ]
    if str(short_comment or "").strip():
        parts.append(f"\n[2. 축약형 코멘트]\n{str(short_comment).strip()}")
    if str(risk_comment or "").strip():
        parts.append(f"\n[3. 리스크 방어형 코멘트]\n{str(risk_comment).strip()}")
    if str(checkpoints or "").strip():
        parts.append(f"\n[4. 리스크 관리 체크포인트]\n{str(checkpoints).strip()}")
    if str(citations or "").strip():
        parts.append(f"\n[5. 인용 근거 및 출처]\n{str(citations).strip()}")
    return title, "\n".join(parts)


# 1회성 데이터 마이그레이션은 세션당 최초 1회만 확인해 매 클릭 시 불필요한 DB 조회 제거
if not st.session_state.get("_otr_startup_migrations_done"):
    if db.get_setting("pricing_migrated_202612", "") != "1":
        cur_pro = db.get_setting("pro_model", "")
        cur_fin = db.get_setting("flash_input_price", "")
        cur_pin = db.get_setting("pro_input_price", "")
        changed_any = False
        if cur_pro in ("", "gemini-4-argon"):
            db.set_setting("pro_model", DEFAULT_PRO_MODEL)
            changed_any = True
        if cur_fin in ("", "0.1", "0.10"):
            db.set_setting("flash_input_price", str(DEFAULT_PRICING["flash"]["input_per_1m"]))
            db.set_setting("flash_output_price", str(DEFAULT_PRICING["flash"]["output_per_1m"]))
            changed_any = True
        if cur_pin in ("", "1.25"):
            db.set_setting("pro_input_price", str(DEFAULT_PRICING["pro"]["input_per_1m"]))
            db.set_setting("pro_output_price", str(DEFAULT_PRICING["pro"]["output_per_1m"]))
            changed_any = True
        db.set_setting("pricing_migrated_202612", "1")
        if changed_any and st.session_state.get("_vault_pull_ok", True):
            vault_sync.auto_push_if_enabled("migrate default model & official pricing (gemini-4-hydrogen)")

    if db.get_setting("guides_v13_migrated_202612", "") != "1":
        upgraded_g = db.upgrade_system_default_guidelines(
            crypto,
            {
                "guide_comment": DEFAULT_GUIDE_COMMENT,
                "guide_qa": DEFAULT_GUIDE_QA,
                "guide_press_release": DEFAULT_GUIDE_PRESS_RELEASE,
                "guide_feature_article": DEFAULT_GUIDE_FEATURE_ARTICLE,
                "guide_pushback": DEFAULT_GUIDE_PUSHBACK,
            },
        )
        db.set_setting("guides_v13_migrated_202612", "1")
        if upgraded_g > 0 and st.session_state.get("_vault_pull_ok", True):
            vault_sync.auto_push_if_enabled("refine lead rule to summary or overall meaning across Tab 2 & 3 guides")

    if db.get_setting("guides_feature_v14_migrated_20261221", "") != "1":
        upgraded_fg = db.upgrade_system_default_guidelines(
            crypto,
            {"guide_feature_article": DEFAULT_GUIDE_FEATURE_ARTICLE},
        )
        db.set_setting("guides_feature_v14_migrated_20261221", "1")
        if upgraded_fg > 0 and st.session_state.get("_vault_pull_ok", True):
            vault_sync.auto_push_if_enabled("upgrade default feature article guide to major-media box/feature structure")

    if db.get_setting("fix_2020_ir_doctype_20261214", "") != "1":
        fixed_ir_ids = db.update_reference_doc_type_by_pattern(
            year_tokens=["2020", "20년"],
            doc_token_regex=r"(?:^|[^a-z])ir(?:[^a-z]|$)",
            new_doc_type="IR 자료",
        )
        db.set_setting("fix_2020_ir_doctype_20261214", "1")
        if fixed_ir_ids:
            db.log_audit(
                event_type="REF_DOC_TYPE_UPDATED",
                actor_role="system",
                success=True,
                detail=f"2020년 IR 자료 {len(fixed_ir_ids)}건(ID: {fixed_ir_ids}) 유형을 'IR 자료'로 변경",
            )
            if st.session_state.get("_vault_pull_ok", True):
                vault_sync.auto_push_if_enabled(f"update 2020 IR ref_doc type ({len(fixed_ir_ids)} docs)")

    if db.get_setting("fix_2026_3q_ir_doctype_20261214", "") != "1":
        fixed_26q3_ids = db.update_reference_doc_type_by_pattern(
            year_tokens=["2026", "26년", "26_"],
            doc_token_regex=r"(?:3분기|3q|실적)",
            new_doc_type="IR 자료",
        )
        db.set_setting("fix_2026_3q_ir_doctype_20261214", "1")
        if fixed_26q3_ids:
            db.log_audit(
                event_type="REF_DOC_TYPE_UPDATED",
                actor_role="system",
                success=True,
                detail=f"2026년 3분기 실적자료 {len(fixed_26q3_ids)}건(ID: {fixed_26q3_ids}) 유형을 'IR 자료'로 변경",
            )
            if st.session_state.get("_vault_pull_ok", True):
                vault_sync.auto_push_if_enabled(f"update 2026 3Q IR ref_doc type ({len(fixed_26q3_ids)} docs)")

    if db.get_setting("fix_ir_20261214_extra", "") != "1":
        fixed_extra_ids = db.update_reference_doc_type_by_pattern(
            year_tokens=["주택비주택수주", "3분기 실적 q&a", "3분기 실적"],
            doc_token_regex=r"(?:주택비주택수주|3분기\s*실적\s*q&a)",
            new_doc_type="IR 자료",
        )
        db.set_setting("fix_ir_20261214_extra", "1")
        if fixed_extra_ids:
            db.log_audit(
                event_type="REF_DOC_TYPE_UPDATED",
                actor_role="system",
                success=True,
                detail=f"IR 자료 추가 보정 {len(fixed_extra_ids)}건(ID: {fixed_extra_ids}) 유형을 'IR 자료'로 변경",
            )
            if st.session_state.get("_vault_pull_ok", True):
                vault_sync.auto_push_if_enabled(f"update extra IR ref_doc type ({len(fixed_extra_ids)} docs)")

    if db.get_setting("fix_direct_input_title_20261214", "") != "1":
        renamed_ids = db.rename_reference_doc_by_exact_title(
            "direct_input.txt",
            "원가기획팀",
            uploaded_date_prefix="2026-12-14",
        )
        db.set_setting("fix_direct_input_title_20261214", "1")
        if renamed_ids:
            db.log_audit(
                event_type="REF_DOC_UPDATED",
                actor_role="system",
                success=True,
                detail=f"참고자료(ID: {renamed_ids}) 제목 변경: direct_input.txt -> 원가기획팀",
            )
            if st.session_state.get("_vault_pull_ok", True):
                vault_sync.auto_push_if_enabled(f"rename direct_input.txt to 원가기획팀 ({len(renamed_ids)} docs)")

    if db.get_setting("sync_existing_comments_to_refdocs_20261214", "") != "1":
        existing_arch_for_sync = db.get_all_archive_for_memory_matching(crypto)
        existing_ref_fnames = {
            str(r.get("filename", "")) for r in db.list_reference_docs(crypto, include_content=False)
        }
        synced_comment_cnt = 0
        for _ca in existing_arch_for_sync:
            _q_str = str(_ca.get("query", "")).strip()
            if not _q_str or _q_str.startswith("[팩트체크]") or _q_str.startswith("[보도자료]") or _q_str.startswith("[밀어내기"):
                continue
            _fname_tag = f"comment_archive_{_ca['id']}.txt"
            if _fname_tag in existing_ref_fnames:
                continue
            _ctitle, _cbody = _build_comment_ref_doc_entry(
                query_text=_q_str,
                issue_tag=str(_ca.get("issue_tag", "기타")),
                tone=str(_ca.get("tone", "중립")),
                basic_comment=str(_ca.get("basic_comment", "")),
                short_comment=str(_ca.get("short_comment", "")),
                risk_comment=str(_ca.get("risk_comment", "")),
                checkpoints=str(_ca.get("checkpoints", "")),
                citations=str(_ca.get("citations", "")),
                created_date=str(_ca.get("created_at", ""))[:10] or today_kst_iso,
            )
            db.add_reference_doc(
                crypto,
                title=_ctitle,
                doc_type="코멘트",
                filename=_fname_tag,
                content=_cbody,
                uploaded_by=str(_ca.get("author_role", "member")),
            )
            synced_comment_cnt += 1
        db.set_setting("sync_existing_comments_to_refdocs_20261214", "1")
        if synced_comment_cnt > 0 and st.session_state.get("_vault_pull_ok", True):
            vault_sync.auto_push_if_enabled(f"sync {synced_comment_cnt} existing comments to file list")

    st.session_state["_otr_startup_migrations_done"] = True


def _upsert_comment_ref_doc(
    aid: int,
    *,
    query_text: str,
    issue_tag: str,
    tone: str,
    basic_comment: str,
    short_comment: str = "",
    risk_comment: str = "",
    checkpoints: str = "",
    citations: str = "",
    created_date: str = "",
    author_role: str = "member",
    media_outlet: str = "",
    reporter: str = "",
    owner_team: str = "",
    owner_name: str = "",
) -> None:
    """코멘트(아카이브/외부대응리스트) 저장·수정 시 [파일 리스트 -> 코멘트]와 1:1 동기화합니다."""
    fname_tag = f"comment_archive_{aid}.txt"
    ctitle, cbody = _build_comment_ref_doc_entry(
        query_text=query_text,
        issue_tag=issue_tag,
        tone=tone,
        basic_comment=basic_comment,
        short_comment=short_comment,
        risk_comment=risk_comment,
        checkpoints=checkpoints,
        citations=citations,
        created_date=created_date or today_kst_iso,
    )
    existing_refs = db.list_reference_docs(crypto, include_content=False)
    matched_rd = next((r for r in existing_refs if str(r.get("filename", "")) == fname_tag), None)
    if matched_rd is not None:
        db.update_reference_doc_info(
            crypto,
            int(matched_rd["id"]),
            title=ctitle,
            doc_type="코멘트",
            filename=fname_tag,
            content=cbody,
            media_outlet=media_outlet.strip(),
            doc_date=(created_date or today_kst_iso)[:10],
            reporter=reporter.strip(),
            owner_team=owner_team.strip(),
            owner_name=owner_name.strip(),
        )
    else:
        db.add_reference_doc(
            crypto,
            title=ctitle,
            doc_type="코멘트",
            filename=fname_tag,
            content=cbody,
            uploaded_by=author_role,
            media_outlet=media_outlet.strip(),
            doc_date=(created_date or today_kst_iso)[:10],
            reporter=reporter.strip(),
            owner_team=owner_team.strip(),
            owner_name=owner_name.strip(),
        )


def _delete_comment_everywhere(aid: int) -> None:
    """코멘트(아카이브/외부대응리스트)와 연동된 [파일 리스트 -> 코멘트] 레코드를 함께 삭제합니다."""
    db.delete_qa_archive(aid)
    fname_tag = f"comment_archive_{aid}.txt"
    for r in db.list_reference_docs(crypto, include_content=False):
        if str(r.get("filename", "")) == fname_tag:
            db.delete_reference_doc(int(r["id"]))


# 업로드된 [코멘트] 유형 자료 중 코멘트 DB(qa_archive)에 미반영된 항목을 1회 통합 동기화
if db.get_setting("unify_uploaded_comments_to_archive_20261214", "") != "1":
    _existing_arch_queries = {
        str(a.get("query", "")).strip() for a in db.get_all_archive_for_memory_matching(crypto)
    }
    _all_refs_for_unify = db.list_reference_docs(crypto, include_content=True)
    _unified_cnt = 0
    for _rd_c in _all_refs_for_unify:
        if str(_rd_c.get("doc_type") or "").strip() != "코멘트":
            continue
        _rf_name = str(_rd_c.get("filename") or "")
        if _rf_name.startswith("comment_archive_"):
            continue
        _r_title = str(_rd_c.get("title") or _rf_name or "업로드 코멘트").strip()
        if _r_title in _existing_arch_queries:
            continue
        _new_uid = db.add_qa_archive(
            crypto,
            query=_r_title,
            issue_tag="기타",
            tone="중립",
            status="팀 공식 확정",
            basic_comment=str(_rd_c.get("content") or "").strip() or _r_title,
            short_comment="",
            risk_comment="",
            checkpoints="",
            citations=f"- 업로드 파일: {_rf_name}",
            followup_qa="",
            memo="업로드 코멘트 자동 통합",
            author_role=str(_rd_c.get("uploaded_by") or "member"),
        )
        db.update_reference_doc_info(
            crypto,
            int(_rd_c["id"]),
            title=_r_title,
            doc_type="코멘트",
            filename=f"comment_archive_{_new_uid}.txt",
        )
        _existing_arch_queries.add(_r_title)
        _unified_cnt += 1
    db.set_setting("unify_uploaded_comments_to_archive_20261214", "1")
    if _unified_cnt > 0 and st.session_state.get("_vault_pull_ok", True):
        vault_sync.auto_push_if_enabled(f"unify {_unified_cnt} uploaded comments to comment db")

# 일회성 데이터 정리: 기존 '기존 Q&A' 분류를 'Q&A'로 통합
if not db.get_setting("rename_doc_type_qa_20261215", ""):
    _qa_renamed_cnt = 0
    for _rd_qa in db.list_reference_docs(crypto, limit=2000):
        _cur_qa_dt = str(_rd_qa.get("doc_type") or "").strip().strip("[]")
        if _cur_qa_dt == "기존 Q&A":
            db.update_reference_doc_info(
                crypto,
                int(_rd_qa["id"]),
                title=str(_rd_qa.get("title") or "").strip(),
                doc_type="Q&A",
                filename=str(_rd_qa.get("filename") or "").strip(),
            )
            _qa_renamed_cnt += 1
    db.set_setting("rename_doc_type_qa_20261215", "1")
    if _qa_renamed_cnt > 0 and st.session_state.get("_vault_pull_ok", True):
        vault_sync.auto_push_if_enabled(f"rename {_qa_renamed_cnt} doc_type to Q&A")

UPLOAD_DOC_TYPES = [
    "보도자료",
    "기획자료",
    "IR 자료",
    "코멘트",
    "원보이스",
    "Q&A",
    "기타",
]


def _normalize_doc_type(raw_type: Any) -> str:
    """저장된 분류명을 최신 표기('기존 Q&A' -> 'Q&A')로 정규화합니다."""
    cleaned = str(raw_type or "").strip().strip("[]")
    if cleaned == "기존 Q&A":
        return "Q&A"
    return cleaned


def _extract_upload_text(
    filename: str,
    raw: bytes,
    doc_type: str = "",
    *,
    notice: list[str] | None = None,
) -> str:
    """
    업로드 파일 텍스트 추출. PDF는 글자 추출(pypdf) 후, 글자가 없는 스캔형 PDF이거나 IR 자료·저밀도 PDF이면
    Gemini 멀티모달로 슬라이드·차트·표 이미지를 판독해 전사본을 함께 저장합니다. (동일 파일 재판독 방지 캐시)
    """
    img_mimes = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
    }
    ext = Path(str(filename)).suffix.lower()
    if ext in img_mimes:
        img_cache: dict[Any, Any] = st.session_state.setdefault("_img_vision_cache", {})
        ck_img = (filename, len(raw))
        if ck_img in img_cache:
            cached_txt, cached_note = img_cache[ck_img]
            if notice is not None and cached_note:
                notice.append(cached_note)
            if not str(cached_txt or "").strip():
                raise ValueError(cached_note or "이미지에서 텍스트를 추출하지 못했습니다.")
            return cached_txt
        if not secrets.gemini_api_key or cost_tracker.is_hard_capped() or len(raw) > 18 * 1024 * 1024:
            raise ValueError(f"{filename}: 이미지 판독을 실행할 수 없습니다 (API 키 없음·예산 잠금·18MB 초과).")
        with st.spinner(f"{Path(filename).name} 이미지를 AI로 판독하는 중..."):
            vis_img, img_meta = pr_engine.transcribe_image_file(
                image_bytes=raw,
                mime_type=img_mimes[ext],
                filename=Path(filename).name,
                actor_role=current_role,
            )
        sync_usage_to_vault_silently("record image ocr api usage")
        if not vis_img.strip():
            raise ValueError(f"{filename}: 이미지에서 추출 가능한 텍스트가 없습니다.")
        img_note = f"{filename}: 이미지 판독 완료 (추가 비용 ${img_meta['cost_usd']:.4f})"
        img_cache[ck_img] = (vis_img, img_note)
        if notice is not None:
            notice.append(img_note)
        return vis_img

    is_pdf = ext == ".pdf"
    base = ""
    pdf_base_err = ""
    if is_pdf:
        try:
            base = extract_text_from_bytes(filename, raw)
        except Exception as exc:
            base = ""
            pdf_base_err = str(exc)
    else:
        return extract_text_from_bytes(filename, raw)

    try:
        from pypdf import PdfReader as _PdfReaderV

        _r_v = _PdfReaderV(io.BytesIO(raw))
        if getattr(_r_v, "is_encrypted", False):
            try:
                _r_v.decrypt("")
            except Exception:
                pass
        n_pages = max(1, len(_r_v.pages))
    except Exception:
        n_pages = 1
    density = len(base.strip()) / n_pages
    _page_blocks = [b.strip() for b in _re_mod.split(r"(?:^|\n)\[p\.\d+\]\s*", base) if b.strip()]
    _has_sparse_page = (
        n_pages <= 15
        and (len(_page_blocks) < n_pages or any(len(b) < 150 for b in _page_blocks))
    )
    _is_garbled_pdf = ("\ufffd" in base) or (
        sum(1 for ch in base if 0xE000 <= ord(ch) <= 0xF8FF) > max(5, len(base) * 0.05)
    )
    need_vision = (not base.strip()) or (str(doc_type) == "IR 자료") or density < 350 or _has_sparse_page or _is_garbled_pdf
    if not need_vision:
        return base
    cache: dict[Any, Any] = st.session_state.setdefault("_pdf_vision_cache", {})
    ck = (filename, len(raw), str(doc_type) == "IR 자료")
    if ck in cache:
        cached_text, cached_note = cache[ck]
        if notice is not None and cached_note:
            notice.append(cached_note)
        if not str(cached_text or "").strip():
            raise ValueError(cached_note or pdf_base_err or "PDF에서 추출 가능한 텍스트가 없습니다.")
        return cached_text
    if not secrets.gemini_api_key or cost_tracker.is_hard_capped() or len(raw) > 45 * 1024 * 1024:
        skip_msg = f"{filename}: 이미지 판독을 건너뛰었습니다 (API 키 없음·예산 잠금·45MB 초과)."
        if notice is not None:
            notice.append(skip_msg)
        if not base.strip():
            raise ValueError(f"{pdf_base_err or '스캔 이미지 PDF입니다.'} ({skip_msg})")
        return base
    note = ""
    result_text = base
    try:
        with st.spinner(f"{Path(filename).name} 이미지·차트를 AI로 판독하는 중... (페이지 수에 따라 수십 초 소요)"):
            vis, meta = pr_engine.transcribe_pdf_visuals(
                pdf_bytes=raw, filename=Path(filename).name, actor_role=current_role
            )
        sync_usage_to_vault_silently("record pdf vision ocr api usage")
        if vis.strip():
            result_text = (
                (base.strip() + "\n\n[이미지·차트 판독 결과 (AI 전사)]\n" + vis) if base.strip() else vis
            )
            note = f"{filename}: 이미지·차트 판독 완료 ({meta['pages']}쪽 · 추가 비용 ${meta['cost_usd']:.4f})"
    except Exception as vis_exc:
        note = f"{filename}: 이미지 판독 실패 ({vis_exc})"
    if result_text.strip():
        cache[ck] = (result_text, note)
    if notice is not None and note:
        notice.append(note)
    if not result_text.strip():
        raise ValueError(note or pdf_base_err or "PDF에서 추출 가능한 텍스트가 없습니다.")
    return result_text


def _render_file_bar_rows_html(entries: list[tuple[str, str]]) -> str:
    """모든 파일 업로드 바 공용: 1줄 1파일, 2줄 고정 높이(3개 이상 시 스크롤) HTML을 생성합니다."""
    rows_html = "".join(
        f"<div class='otr-fb-file-row'>"
        f"{_html_mod.escape(str(fname or '첨부파일'))}"
        + (f" <span class='otr-fb-len'>({_html_mod.escape(str(meta))})</span>" if meta else "")
        + "</div>"
        for fname, meta in entries
    )
    single_cls = " otr-fb-single" if len(entries) == 1 else ""
    return f'<div class="otr-fb-filename otr-fb-filename-scroll{single_cls}">{rows_html}</div>'


def _render_busy_progress(slot: Any, verb: str, pct: int, *, secondary: bool = False) -> None:
    """실행·작성 버튼 슬롯에 '실행중...(0%)' 또는 '작성중...(0%)' 진행 상태를 표시합니다."""
    clamped = max(0, min(100, int(pct)))
    cls = "otr-busy-btn-secondary" if secondary else "otr-busy-btn"
    slot.markdown(
        f"<div class='{cls}'>{_html_mod.escape(verb)}중...({clamped}%)</div>",
        unsafe_allow_html=True,
    )


def _split_comment_title_and_issue(query_text: str) -> tuple[str, str]:
    """저장된 코멘트 원문(query)에서 간결한 1줄 [제목]과 나머지 [이슈 본문]을 분리합니다."""
    raw = str(query_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return "", ""
    lines = raw.splitlines()
    title = ""
    title_idx = -1
    for i, ln in enumerate(lines):
        s = ln.strip()
        if not s:
            continue
        if s.startswith("[기사 제목]"):
            title = s[len("[기사 제목]"):].strip()
            title_idx = i
            break
        if s.startswith("[제목]"):
            title = s[len("[제목]"):].strip()
            title_idx = i
            break
    if title_idx >= 0:
        rest = "\n".join(lines[:title_idx] + lines[title_idx + 1 :]).strip()
        return title, rest

    non_empty = [(i, ln.strip()) for i, ln in enumerate(lines) if ln.strip()]
    if len(non_empty) == 1:
        only = non_empty[0][1]
        if len(only) <= 75:
            return only, ""
        # 한 문단으로만 입력된 긴 기사/이슈는 첫 문장을 제목으로 분리
        m_first = _re_mod.match(r"^(.{15,75}?[.!?다요죠])(?:\s+|$)([\s\S]*)$", only)
        if m_first:
            return m_first.group(1).strip(), only
        return only[:60].strip() + "...", only

    first_idx, first_line = non_empty[0]
    rest = "\n".join(lines[first_idx + 1 :]).strip()
    if len(first_line) > 85:
        m_first = _re_mod.match(r"^(.{15,75}?[.!?다요죠])(?:\s+|$)", first_line)
        short_t = m_first.group(1).strip() if m_first else (first_line[:60].strip() + "...")
        return short_t, raw
    return first_line, rest


def _format_query_as_q_items(query_text: str) -> str:
    """질의응답 저장 시 질의 본문을 Q1. / Q2. 형식으로 정리합니다(제목 라인 유지)."""
    raw = str(query_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return ""
    title_part, issue_part = _split_comment_title_and_issue(raw)
    body_src = issue_part.strip() if issue_part.strip() else raw
    raw_lines = [ln.strip() for ln in body_src.splitlines() if ln.strip()]
    if not raw_lines:
        return raw
    q_lines: list[str] = []
    q_idx = 0
    for ln in raw_lines:
        if _re_mod.match(r"^Q\d+[\.\):]\s*", ln, flags=_re_mod.I):
            q_lines.append(ln)
            m_qn = _re_mod.match(r"^Q(\d+)", ln, flags=_re_mod.I)
            if m_qn:
                q_idx = max(q_idx, int(m_qn.group(1)))
            continue
        cleaned = _re_mod.sub(r"^(?:[-·•*]+|\d+[\.\)])\s*", "", ln).strip()
        if not cleaned:
            continue
        q_idx += 1
        q_lines.append(f"Q{q_idx}. {cleaned}")
    formatted_body = "\n".join(q_lines) if q_lines else body_src
    if issue_part.strip() and title_part.strip():
        has_title_tag = raw.splitlines()[0].strip().startswith(("[제목]", "[기사 제목]"))
        prefix = f"[제목] {title_part.strip()}" if has_title_tag else title_part.strip()
        return f"{prefix}\n\n{formatted_body}"
    return formatted_body


@st.dialog("\u200b", width="large")
def open_comment_view_dialog(item: dict[str, Any]) -> None:
    """외부 대응 리스트(코멘트) [열기] 버튼 클릭 시 제목과 이슈를 분리하고 상세 코멘트 전체를 표시합니다."""
    cid = int(item["id"])
    c_title, c_issue = _split_comment_title_and_issue(str(item.get("query") or ""))
    st.markdown(
        f'<div class="otr-wide-viewer-marker otr-no-title-dialog"></div>'
        f'<h3 class="otr-dlg-top-title">{_html_mod.escape(c_title or "(제목 없음)")}</h3>',
        unsafe_allow_html=True,
    )
    _cv_meta: list[str] = []
    _cv_date = str(item.get("created_at") or item.get("updated_at") or "")[:10]
    if _cv_date:
        _cv_meta.append(_cv_date)
    if str(item.get("owner_team") or "").strip():
        _cv_meta.append(f"담당팀: {str(item.get('owner_team')).strip()}")
    if str(item.get("owner_name") or "").strip():
        _cv_meta.append(f"담당자: {str(item.get('owner_name')).strip()}")
    if _cv_meta:
        st.caption(" · ".join(_cv_meta))
    if c_issue:
        with st.container(border=True):
            st.markdown("**이슈**")
            st.markdown(c_issue.replace("\n", "  \n"))
    render_comment_card(
        title="",
        subtitle="",
        body=item.get("basic_comment", ""),
        variant="basic",
        copy_label="기본형 복사",
        copy_key=f"dlg_comm_basic_{cid}",
    )
    if item.get("short_comment"):
        render_comment_card(
            title="2. 축약형 코멘트",
            subtitle="단신·인용용",
            body=item.get("short_comment", ""),
            variant="short",
            copy_label="축약형 복사",
            copy_key=f"dlg_comm_short_{cid}",
        )
    if item.get("risk_comment"):
        render_comment_card(
            title="3. 리스크 방어형 코멘트",
            subtitle="리스크 대응",
            body=item.get("risk_comment", ""),
            variant="risk",
            copy_label="방어형 복사",
            copy_key=f"dlg_comm_risk_{cid}",
        )
    if item.get("checkpoints"):
        st.markdown("**4. 리스크 관리 체크포인트**")
        st.markdown(item["checkpoints"])
    if item.get("citations"):
        st.markdown("**5. 인용 근거 및 출처**")
        st.markdown(item["citations"])
    if item.get("followup_qa"):
        st.markdown("**예상 후속 질문 Q&A**")
        st.text(item["followup_qa"])
    if item.get("memo"):
        st.caption(f"내부 메모: {item['memo']}")


@st.dialog("\u200b", width="large")
def open_comment_edit_dialog(item: dict[str, Any]) -> None:
    """외부 대응 리스트(코멘트) [수정] 버튼 클릭 시 제목·이슈를 분리해 수정 및 삭제를 제공합니다."""
    aid = int(item["id"])
    init_title, init_issue = _split_comment_title_and_issue(str(item.get("query") or ""))
    ce_h1, ce_h2, ce_h3 = st.columns([2.8, 0.9, 0.9], vertical_alignment="center")
    with ce_h1:
        st.markdown(
            '<div class="otr-no-title-dialog otr-ext-edit-dialog"></div>'
            '<div class="otr-dlg-top-title">코멘트 수정</div>',
            unsafe_allow_html=True,
        )
    with ce_h2:
        ce_save_clicked = st.button("저장", type="primary", use_container_width=True, key=f"dlg_ce_save_{aid}")
    with ce_h3:
        if st.button("삭제", use_container_width=True, key=f"dlg_ce_del_{aid}"):
            _delete_comment_everywhere(aid)
            db.log_audit(
                event_type="ARCHIVE_DELETED",
                actor_role=current_role,
                success=True,
                detail=f"코멘트 #{aid} 삭제 (분류: {item.get('issue_tag')})",
            )
            sync_vault_after_mutation(f"delete comment #{aid}")
            st.rerun()
    ce_err_slot = st.empty()
    et1, et2 = st.columns([3.3, 1.3], vertical_alignment="center")
    with et1:
        e_title = st.text_input("제목", value=init_title, placeholder="제목", key=f"dlg_ce_title_{aid}", label_visibility="collapsed")
    with et2:
        e_pin = st.checkbox("상단 고정", value=bool(item.get("is_pinned")), key=f"dlg_ce_pin_{aid}")
    em1, em2, em3 = st.columns(3)
    with em1:
        _ce_dt_raw = str(item.get("created_at") or item.get("updated_at") or "")
        try:
            _ce_date_val = datetime.strptime(_ce_dt_raw[:10], "%Y-%m-%d").date()
        except ValueError:
            _ce_date_val = datetime.now(KST).date()
        e_date = st.date_input("날짜", value=_ce_date_val, key=f"dlg_ce_date_{aid}", label_visibility="collapsed")
    with em2:
        e_outlet = st.text_input("매체명", value=str(item.get("media_outlet") or ""), placeholder="매체명", key=f"dlg_ce_outlet_{aid}", label_visibility="collapsed")
    with em3:
        e_reporter = st.text_input("기자명", value=str(item.get("reporter") or ""), placeholder="기자명", key=f"dlg_ce_reporter_{aid}", label_visibility="collapsed")
    ec1, ec2, ec3 = st.columns(3)
    with ec1:
        cur_tag = str(item.get("issue_tag") or ISSUE_TAGS[0])
        e_tag = st.selectbox(
            "분류 (이슈 태그)",
            ISSUE_TAGS,
            index=ISSUE_TAGS.index(cur_tag) if cur_tag in ISSUE_TAGS else 0,
            key=f"dlg_ce_tag_{aid}",
            label_visibility="collapsed",
        )
    with ec2:
        cur_tone = str(item.get("tone") or TONE_OPTIONS[1])
        e_tone = st.selectbox(
            "기사 성향",
            TONE_OPTIONS,
            index=TONE_OPTIONS.index(cur_tone) if cur_tone in TONE_OPTIONS else 0,
            key=f"dlg_ce_tone_{aid}",
            label_visibility="collapsed",
        )
    with ec3:
        cur_status = str(item.get("status") or ARCHIVE_STATUSES[0])
        e_status = st.selectbox(
            "상태",
            ARCHIVE_STATUSES,
            index=ARCHIVE_STATUSES.index(cur_status) if cur_status in ARCHIVE_STATUSES else 0,
            key=f"dlg_ce_status_{aid}",
            label_visibility="collapsed",
        )
    eo1, eo2 = st.columns(2)
    with eo1:
        e_owner_team = st.text_input("담당팀", value=str(item.get("owner_team") or ""), placeholder="담당팀", key=f"dlg_ce_owner_team_{aid}", label_visibility="collapsed")
    with eo2:
        e_owner_name = st.text_input("담당자", value=str(item.get("owner_name") or ""), placeholder="담당자", key=f"dlg_ce_owner_name_{aid}", label_visibility="collapsed")
    if init_issue.strip():
        e_issue = st.text_area("질의", value=init_issue, placeholder="Q1. 질의 내용을 입력하세요", height=120, key=f"dlg_ce_issue_{aid}", label_visibility="visible")
    else:
        e_issue = ""
    e_basic = st.text_area("답변", value=str(item.get("basic_comment") or ""), placeholder="A1. 답변 내용을 입력하세요", height=240, key=f"dlg_ce_basic_{aid}", label_visibility="visible")
    _init_short = str(item.get("short_comment") or "")
    e_short = st.text_area("2. 축약형 (단신·인용용)", value=_init_short, placeholder="축약형 (단신·인용용)", height="content", key=f"dlg_ce_short_{aid}", label_visibility="collapsed") if _init_short.strip() else ""
    _init_risk = str(item.get("risk_comment") or "")
    e_risk = st.text_area("3. 리스크 방어형", value=_init_risk, placeholder="리스크 방어형", height="content", key=f"dlg_ce_risk_{aid}", label_visibility="collapsed") if _init_risk.strip() else ""
    _init_check = str(item.get("checkpoints") or "")
    e_check = st.text_area("4. 체크포인트", value=_init_check, placeholder="체크포인트", height="content", key=f"dlg_ce_chk_{aid}", label_visibility="collapsed") if _init_check.strip() else ""
    _init_cite = str(item.get("citations") or "")
    e_cite = st.text_area("출처", value=_init_cite, placeholder="인용 근거 및 출처", height=68, key=f"dlg_ce_cite_{aid}", label_visibility="visible")

    if ce_save_clicked:
        combined_query = (
            f"[제목] {e_title.strip()}\n\n{e_issue.strip()}"
            if e_title.strip() and e_issue.strip()
            else (e_title.strip() or e_issue.strip())
        )
        if not combined_query or not e_basic.strip():
            ce_err_slot.error("제목(또는 이슈)과 1. 기본형 코멘트는 필수입니다.")
        else:
            _ce_old_time = str(item.get("created_at") or "")[11:19] or "00:00:00"
            _ce_new_created = f"{e_date.strftime('%Y-%m-%d')} {_ce_old_time}"
            db.update_qa_archive(
                aid,
                crypto,
                query=combined_query,
                issue_tag=e_tag,
                tone=e_tone,
                status=e_status,
                basic_comment=e_basic.strip(),
                short_comment=e_short.strip(),
                risk_comment=e_risk.strip(),
                checkpoints=e_check.strip(),
                citations=e_cite.strip(),
                followup_qa=str(item.get("followup_qa") or ""),
                memo=str(item.get("memo") or "").strip(),
                is_pinned=e_pin,
                created_at=_ce_new_created,
                media_outlet=e_outlet.strip(),
                reporter=e_reporter.strip(),
                owner_team=e_owner_team.strip(),
                owner_name=e_owner_name.strip(),
            )
            _upsert_comment_ref_doc(
                aid,
                query_text=combined_query,
                issue_tag=e_tag,
                tone=e_tone,
                basic_comment=e_basic.strip(),
                short_comment=e_short.strip(),
                risk_comment=e_risk.strip(),
                checkpoints=e_check.strip(),
                citations=e_cite.strip(),
                created_date=e_date.strftime("%Y-%m-%d"),
                author_role=current_role,
                media_outlet=e_outlet.strip(),
                reporter=e_reporter.strip(),
                owner_team=e_owner_team.strip(),
                owner_name=e_owner_name.strip(),
            )
            sync_vault_after_mutation(f"update comment #{aid}")
            st.rerun()


@st.dialog("\u200b", width="large")
def open_factcheck_view_dialog(item: dict[str, Any]) -> None:
    """팩트체크 외부 대응 리스트 [열기] 클릭 시 상세 대조 내역과 정정 요청 문안을 표시합니다."""
    fid = int(item["id"])
    raw_title = str(item.get("query") or "").replace("[팩트체크]", "").strip()
    st.markdown(
        f'<div class="otr-wide-viewer-marker otr-no-title-dialog"></div>'
        f'<h3 class="otr-dlg-top-title">{_html_mod.escape(raw_title or "(제목 없음)")}</h3>',
        unsafe_allow_html=True,
    )
    _fcv_meta = [f"일시: {str(item.get('created_at') or item.get('updated_at') or '')[:16]}"]
    if str(item.get("media_outlet") or "").strip():
        _fcv_meta.append(f"매체: {str(item.get('media_outlet')).strip()}")
    if str(item.get("reporter") or "").strip():
        _fcv_meta.append(f"기자: {str(item.get('reporter')).strip()}")
    if str(item.get("owner_team") or "").strip():
        _fcv_meta.append(f"담당팀: {str(item.get('owner_team')).strip()}")
    if str(item.get("owner_name") or "").strip():
        _fcv_meta.append(f"담당자: {str(item.get('owner_name')).strip()}")
    if item.get("memo"):
        _fcv_meta.append(str(item.get("memo")))
    if item.get("citations"):
        _fcv_meta.append(str(item.get("citations")))
    st.caption(" · ".join(_fcv_meta))
    if item.get("basic_comment"):
        render_comment_card(
            title="정정 및 사실 보완 요청 문안",
            subtitle="저장된 팩트체크 문안",
            body=item["basic_comment"],
            variant="risk",
            copy_label="정정 요청 문안 복사",
            copy_key=f"dlg_fc_copy_{fid}",
        )
    if item.get("short_comment"):
        st.info(item["short_comment"])
    if item.get("checkpoints"):
        st.markdown("**항목별 대조 내역**")
        st.markdown(item["checkpoints"])


@st.dialog("\u200b", width="large")
def open_factcheck_edit_dialog(item: dict[str, Any]) -> None:
    """팩트체크 외부 대응 리스트 [수정] 클릭 시 제목·요약·정정 문안 수정 및 삭제를 제공합니다."""
    fid = int(item["id"])
    raw_title = str(item.get("query") or "").replace("[팩트체크]", "").strip()
    fce_h1, fce_h2, fce_h3 = st.columns([2.8, 0.9, 0.9], vertical_alignment="center")
    with fce_h1:
        st.markdown(
            '<div class="otr-no-title-dialog otr-ext-edit-dialog"></div>'
            '<div class="otr-dlg-top-title">팩트체크 수정</div>',
            unsafe_allow_html=True,
        )
    with fce_h2:
        fce_save_clicked = st.button("저장", type="primary", use_container_width=True, key=f"dlg_fce_save_{fid}")
    with fce_h3:
        if st.button("삭제", use_container_width=True, key=f"dlg_fce_del_{fid}"):
            db.delete_qa_archive(fid)
            db.log_audit(
                event_type="ARCHIVE_DELETED",
                actor_role=current_role,
                success=True,
                detail=f"팩트체크 #{fid} 삭제 ({raw_title[:40]})",
            )
            sync_vault_after_mutation(f"delete factcheck #{fid}")
            st.rerun()
    fce_err_slot = st.empty()
    ft1, ft2 = st.columns([3.3, 1.3], vertical_alignment="center")
    with ft1:
        fe_title = st.text_input("기사 제목", value=raw_title, placeholder="기사 제목", key=f"dlg_fce_title_{fid}", label_visibility="collapsed")
    with ft2:
        fe_pin = st.checkbox("상단 고정", value=bool(item.get("is_pinned")), key=f"dlg_fce_pin_{fid}")
    _fce_init_outlet = str(item.get("media_outlet") or "").strip()
    if not _fce_init_outlet:
        _m_fce_med = _re_mod.search(r"매체:\s*([^|]+)", str(item.get("memo") or ""))
        if _m_fce_med and _m_fce_med.group(1).strip() not in ("", "-"):
            _fce_init_outlet = _m_fce_med.group(1).strip()
    fm1, fm2, fm3 = st.columns(3)
    with fm1:
        _fce_dt_raw = str(item.get("created_at") or item.get("updated_at") or "")
        try:
            _fce_date_val = datetime.strptime(_fce_dt_raw[:10], "%Y-%m-%d").date()
        except ValueError:
            _fce_date_val = datetime.now(KST).date()
        fe_date = st.date_input("날짜", value=_fce_date_val, key=f"dlg_fce_date_{fid}", label_visibility="collapsed")
    with fm2:
        fe_outlet = st.text_input("매체명", value=_fce_init_outlet, placeholder="매체명", key=f"dlg_fce_outlet_{fid}", label_visibility="collapsed")
    with fm3:
        fe_reporter = st.text_input("기자명", value=str(item.get("reporter") or ""), placeholder="기자명", key=f"dlg_fce_reporter_{fid}", label_visibility="collapsed")
    fc1, fc2, fc3 = st.columns(3)
    with fc1:
        cur_fce_tag = str(item.get("issue_tag") or "사건/사고/민원")
        fe_tag = st.selectbox(
            "분류",
            ISSUE_TAGS,
            index=ISSUE_TAGS.index(cur_fce_tag) if cur_fce_tag in ISSUE_TAGS else 0,
            key=f"dlg_fce_tag_{fid}",
            label_visibility="collapsed",
        )
    with fc2:
        cur_fce_tone = str(item.get("tone") or "부정")
        fe_tone = st.selectbox(
            "기사 성향",
            TONE_OPTIONS,
            index=TONE_OPTIONS.index(cur_fce_tone) if cur_fce_tone in TONE_OPTIONS else 0,
            key=f"dlg_fce_tone_{fid}",
            label_visibility="collapsed",
        )
    with fc3:
        cur_fce_status = str(item.get("status") or "검토 초안")
        fe_status = st.selectbox(
            "상태",
            ARCHIVE_STATUSES,
            index=ARCHIVE_STATUSES.index(cur_fce_status) if cur_fce_status in ARCHIVE_STATUSES else 0,
            key=f"dlg_fce_status_{fid}",
            label_visibility="collapsed",
        )
    fo1, fo2 = st.columns(2)
    with fo1:
        fe_owner_team = st.text_input("담당팀", value=str(item.get("owner_team") or ""), placeholder="담당팀", key=f"dlg_fce_owner_team_{fid}", label_visibility="collapsed")
    with fo2:
        fe_owner_name = st.text_input("담당자", value=str(item.get("owner_name") or ""), placeholder="담당자", key=f"dlg_fce_owner_name_{fid}", label_visibility="collapsed")
    fe_corr = st.text_area("답변", value=str(item.get("basic_comment") or ""), placeholder="정정 및 사실 보완 요청 문안", height=240, key=f"dlg_fce_corr_{fid}", label_visibility="visible")
    fe_summary = st.text_area("총평", value=str(item.get("short_comment") or ""), placeholder="팩트체크 총평", height=120, key=f"dlg_fce_sum_{fid}", label_visibility="visible")
    fe_chk = st.text_area("항목별 대조", value=str(item.get("checkpoints") or ""), placeholder="항목별 대조 내역", height=120, key=f"dlg_fce_chk_{fid}", label_visibility="visible")
    fe_cite = st.text_area("출처", value=str(item.get("citations") or ""), placeholder="인용 근거 및 출처", height=68, key=f"dlg_fce_cite_{fid}", label_visibility="visible")

    if fce_save_clicked:
        if not fe_title.strip():
            fce_err_slot.error("기사 제목을 입력하세요.")
        else:
            _fce_old_time = str(item.get("created_at") or "")[11:19] or "00:00:00"
            _fce_new_created = f"{fe_date.strftime('%Y-%m-%d')} {_fce_old_time}"
            db.update_qa_archive(
                fid,
                crypto,
                query=f"[팩트체크] {fe_title.strip()}",
                issue_tag=fe_tag,
                tone=fe_tone,
                status=fe_status,
                basic_comment=fe_corr.strip(),
                short_comment=fe_summary.strip(),
                risk_comment=fe_chk.strip(),
                checkpoints=fe_chk.strip(),
                citations=fe_cite.strip(),
                followup_qa=str(item.get("followup_qa") or ""),
                memo=str(item.get("memo") or "").strip(),
                is_pinned=fe_pin,
                created_at=_fce_new_created,
                media_outlet=fe_outlet.strip(),
                reporter=fe_reporter.strip(),
                owner_team=fe_owner_team.strip(),
                owner_name=fe_owner_name.strip(),
            )
            sync_vault_after_mutation(f"update factcheck #{fid}")
            st.rerun()


def _ref_doc_display_date(rd: dict[str, Any]) -> str:
    """업로드 자료 표시 날짜: 직접 입력한 날짜 > 파일 내 날짜 > 업로드 날짜 순으로 결정합니다."""
    manual = str(rd.get("doc_date") or "").strip()
    if manual:
        return manual[:10]
    auto = extract_document_release_date(rd.get("title", ""), rd.get("filename", ""), rd.get("content", ""))
    return auto or str(rd.get("uploaded_at", ""))[:10]


@st.dialog("\u200b", width="large")
def open_ref_doc_dialog(rd: dict[str, Any], highlight_kw: str = "") -> None:
    """업로드 자료 [열기] 버튼 클릭 시 본문 전체와 하단 원본 첨부파일 링크를 팝업으로 표시합니다."""
    rd_id = int(rd["id"])
    live_rd = db.get_reference_doc(crypto, rd_id) or rd
    rd_rel = _ref_doc_display_date(live_rd)

    ref_atts = list(live_rd.get("attachments") or [])
    if ref_atts:
        _top_att = ref_atts[0]
        _top_dl_name = str(_top_att.get("name") or "document")
        _top_dl_mime = str(_top_att.get("mime") or "") or (mimetypes.guess_type(_top_dl_name)[0] or "application/octet-stream")
        _top_dl_bytes = _decode_memo_attachment_bytes(_top_att)
    else:
        _top_stem = _re_mod.sub(r'[\\/:*?"<>|]+', "_", str(live_rd.get("title") or live_rd.get("filename") or "document")).strip() or "document"
        _top_dl_name = f"{_top_stem}.txt"
        _top_dl_mime = "text/plain"
        _top_dl_bytes = ("\ufeff" + str(live_rd.get("content", ""))).encode("utf-8")

    st.markdown(
        f'<div class="otr-wide-viewer-marker otr-no-title-dialog"></div>'
        f'<h3 class="otr-dlg-top-title">{_html_mod.escape(str(live_rd.get("title", "")))}</h3>',
        unsafe_allow_html=True,
    )
    rd_meta_l, rd_meta_r = st.columns([5.1, 0.6], vertical_alignment="center")
    with rd_meta_l:
        _rd_meta_parts = [p for p in [
            rd_rel,
            f"담당팀: {str(live_rd.get('owner_team')).strip()}" if str(live_rd.get("owner_team") or "").strip() else "",
            f"담당자: {str(live_rd.get('owner_name')).strip()}" if str(live_rd.get("owner_name") or "").strip() else "",
        ] if p]
        if _rd_meta_parts:
            st.caption(" · ".join(_rd_meta_parts))
    with rd_meta_r:
        st.download_button(
            "",
            data=_top_dl_bytes,
            file_name=_top_dl_name,
            mime=_top_dl_mime,
            icon=":material/download:",
            help="다운로드",
            key=f"dlg_top_dl_ref_{rd_id}",
            use_container_width=True,
            disabled=(len(_top_dl_bytes) == 0),
        )
    if highlight_kw.strip():
        st.info(_extract_keyword_snippet(str(live_rd.get("content", "")), highlight_kw, radius=240))
    _body_raw = str(live_rd.get("content", "") or "").replace("\r\n", "\n").replace("\r", "\n")
    _body_html = _html_mod.escape(_body_raw).replace("\n", "<br>")
    st.markdown(f'<div class="otr-doc-wrap">{_body_html}</div>', unsafe_allow_html=True)

    if ref_atts:
        st.divider()
        st.markdown(f"**첨부파일 ({len(ref_atts)}건)**")
        with st.container(key=f"otr_ref_view_atts_{rd_id}"):
            for a_idx, att in enumerate(ref_atts):
                att_name = str(att.get("name") or f"attachment_{a_idx + 1}")
                att_mime = str(att.get("mime") or "") or (mimetypes.guess_type(att_name)[0] or "application/octet-stream")
                att_bytes = _decode_memo_attachment_bytes(att)
                att_sz = _format_file_size_label(int(att.get("size") or len(att_bytes)))
                st.download_button(
                    _escape_btn_label(f"{att_name} ({att_sz})"),
                    data=att_bytes,
                    file_name=att_name,
                    mime=att_mime,
                    icon=":material/attach_file:",
                    type="tertiary",
                    help="클릭하여 원본 파일 열기 / 다운로드",
                    key=f"dlg_ref_att_dl_{rd_id}_{a_idx}",
                    disabled=(len(att_bytes) == 0),
                )


@st.dialog("\u200b", width="large")
def open_ref_doc_edit_dialog(rd: dict[str, Any]) -> None:
    """업로드 자료 [수정] 아이콘 클릭 시 제목·분류·매체·파일명·본문 수정, 브리핑 및 삭제를 팝업으로 제공합니다."""
    rd_id = int(rd["id"])
    live_rd = db.get_reference_doc(crypto, rd_id) or rd
    rd_key = f"upload:{rd_id}"
    rd_brief = db.get_disclosure_briefing(crypto, rd_key)
    cur_doc_type = _normalize_doc_type(live_rd.get("doc_type") or "기타") or "기타"
    type_choices = UPLOAD_DOC_TYPES if cur_doc_type in UPLOAD_DOC_TYPES else [cur_doc_type] + UPLOAD_DOC_TYPES
    cur_type_idx = type_choices.index(cur_doc_type)
    cur_outlet = str(live_rd.get("media_outlet") or "").strip() or extract_document_media_outlet(
        live_rd.get("title", ""), live_rd.get("filename", "")
    )

    rde_h1, rde_h2, rde_h3 = st.columns([2.8, 0.9, 0.9], vertical_alignment="center")
    with rde_h1:
        st.markdown(
            '<div class="otr-wide-viewer-marker otr-no-title-dialog"></div>'
            '<div class="otr-dlg-top-title">업로드 자료 수정</div>',
            unsafe_allow_html=True,
        )
    with rde_h2:
        rde_save_clicked = st.button("저장", type="primary", key=f"dlg_save_ref_{rd_id}", use_container_width=True)
    with rde_h3:
        if st.button("삭제", key=f"dlg_del_ref_{rd_id}", use_container_width=True):
            _rf_del_name = str(rd.get("filename") or "")
            _m_ca = _re_mod.match(r"^comment_archive_(\d+)\.txt$", _rf_del_name)
            if _m_ca:
                db.delete_qa_archive(int(_m_ca.group(1)))
            db.delete_reference_doc(rd_id)
            db.log_audit(
                event_type="REF_DOC_DELETED",
                actor_role=current_role,
                success=True,
                detail=f"참고자료 #{rd_id} ({rd['title']}) 삭제",
            )
            sync_vault_after_mutation(f"delete ref_doc #{rd_id}")
            st.rerun()
    rde_err_slot = st.empty()

    dc1, dc2 = st.columns([2.0, 1.0])
    with dc1:
        d_title = st.text_input("제목", value=str(live_rd.get("title") or ""), placeholder="제목", key=f"dlg_edit_title_{rd_id}", label_visibility="collapsed")
    with dc2:
        d_type = st.selectbox("분류", type_choices, index=cur_type_idx, key=f"dlg_edit_type_{rd_id}", label_visibility="collapsed")
    dm1, dm2, dm3 = st.columns([1.0, 1.0, 1.0])
    with dm1:
        try:
            _cur_doc_date = datetime.strptime(_ref_doc_display_date(live_rd), "%Y-%m-%d").date()
        except ValueError:
            _cur_doc_date = datetime.now(KST).date()
        d_date = st.date_input("날짜", value=_cur_doc_date, key=f"dlg_edit_date_{rd_id}", label_visibility="collapsed")
    with dm2:
        d_outlet = st.text_input("매체명", value=cur_outlet, placeholder="매체명", key=f"dlg_edit_outlet_{rd_id}", label_visibility="collapsed")
    with dm3:
        d_reporter = st.text_input("기자명", value=str(live_rd.get("reporter") or ""), placeholder="기자명", key=f"dlg_edit_reporter_{rd_id}", label_visibility="collapsed")
    do1, do2 = st.columns(2)
    with do1:
        d_owner_team = st.text_input("담당팀", value=str(live_rd.get("owner_team") or ""), placeholder="담당팀", key=f"dlg_edit_owner_team_{rd_id}", label_visibility="collapsed")
    with do2:
        d_owner_name = st.text_input("담당자", value=str(live_rd.get("owner_name") or ""), placeholder="담당자", key=f"dlg_edit_owner_name_{rd_id}", label_visibility="collapsed")
    d_fname = st.text_input(
        "파일명 (날짜 자동 인식에 활용)",
        value=str(live_rd.get("filename") or ""),
        placeholder="파일명",
        key=f"dlg_edit_fname_{rd_id}",
        label_visibility="collapsed",
    )
    d_replace_file = st.file_uploader(
        "파일 변경 (선택 · 새 파일로 원문 교체)",
        type=["hwp", "hwpx", "pdf", "docx", "txt", "md", "csv", "xlsx", "xls"],
        key=f"dlg_replace_ref_{rd_id}",
        label_visibility="collapsed",
    )
    d_replace_text: str | None = None
    d_replace_name: str = ""
    d_replace_atts: list[dict[str, Any]] | None = None
    if d_replace_file is not None:
        try:
            _rep_notes: list[str] = []
            _rep_extracted = _extract_upload_text(d_replace_file.name, d_replace_file.getvalue(), d_type, notice=_rep_notes).strip()
            for _rn in _rep_notes:
                st.caption(_rn)
            d_replace_atts, _ = _build_memo_attachments([d_replace_file])
            if _rep_extracted:
                d_replace_text = _rep_extracted
                d_replace_name = d_replace_file.name
                st.caption(f"교체 예정 파일: {d_replace_name} ({len(_rep_extracted):,}자 추출 완료 — 상단 '저장'을 누르면 반영됩니다)")
            else:
                st.warning("선택한 파일에서 추출할 텍스트가 없습니다.")
        except Exception as _rep_exc:
            st.error(f"교체 파일 텍스트 추출 실패: {_rep_exc}")
    _body_default = d_replace_text if d_replace_text is not None else str(live_rd.get("content") or "")
    d_body = st.text_area("본문 내용", value=_body_default, placeholder="본문 내용", height="content", key=f"dlg_edit_body_{rd_id}", label_visibility="collapsed")

    if rde_save_clicked:
        _final_content = d_body
        _final_fname = d_replace_name or d_fname.strip() or live_rd["filename"]
        if not d_title.strip():
            rde_err_slot.error("제목을 입력하세요.")
        elif db.update_reference_doc_info(
            crypto,
            rd_id,
            title=d_title.strip(),
            doc_type=d_type,
            filename=_final_fname,
            content=_final_content,
            media_outlet=d_outlet.strip(),
            doc_date=d_date.strftime("%Y-%m-%d"),
            reporter=d_reporter.strip(),
            owner_team=d_owner_team.strip(),
            owner_name=d_owner_name.strip(),
            attachments=d_replace_atts,
        ):
            db.log_audit(
                event_type="REF_DOC_UPDATED",
                actor_role=current_role,
                success=True,
                detail=f"참고자료 #{rd_id} 수정: [{cur_doc_type}] {live_rd['title']} -> [{d_type}] {d_title.strip()} (매체: {d_outlet.strip() or '-'})",
            )
            sync_vault_after_mutation(f"update ref_doc #{rd_id} info")
            st.rerun()

    _brief_btn_slot = st.empty()
    if _brief_btn_slot.button(
        "브리핑 재생성" if rd_brief else "브리핑 작성",
        key=f"dlg_brief_ref_{rd_id}",
        use_container_width=True,
        disabled=cost_tracker.is_hard_capped() or not bool(secrets.gemini_api_key),
    ):
        _br_prog_seq = [0]

        def _set_brief_progress(pct: int) -> None:
            _br_prog_seq[0] += 1
            clamped = max(0, min(100, int(pct)))
            _brief_btn_slot.button(
                f"브리핑 작성중...({clamped}%)",
                key=f"dlg_brief_ref_busy_{rd_id}_{_br_prog_seq[0]}_{clamped}",
                use_container_width=True,
                disabled=True,
            )

        try:
            _set_brief_progress(0)
            run_briefing_for_item(
                item_key=rd_key,
                report_nm=f"[업로드 자료] {d_title.strip() or rd['title']}",
                rcept_dt=rd["uploaded_at"][:10].replace("-", ""),
                pblntf_ty=d_type,
                watch_reason="업로드 참고자료 이슈 브리핑",
                dart_url="",
                excerpt_text=rd.get("content", "")[:7500],
                progress_cb=_set_brief_progress,
            )
            _set_brief_progress(100)
            st.rerun()
        except BudgetHardCapError as exc:
            st.error(str(exc))
        except Exception as exc:
            st.error(f"브리핑 실패: {exc}")

    if rd_brief:
        st.divider()
        render_briefing_block(rd_brief, source_url="", key_prefix=f"dlgbr_{rd_id}")


_MEMO_ATT_MAX_FILE_BYTES = 15 * 1024 * 1024  # 단일 파일 최대 15MB
_MEMO_ATT_MAX_TOTAL_BYTES = 25 * 1024 * 1024  # 메모당 첨부 합계 최대 25MB
_MEMO_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")


def _encode_memo_uploaded_files(
    uploaded_files: list[Any],
    existing: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """업로드된 파일 목록을 암호화 저장용 첨부 dict 리스트로 변환합니다."""
    items = list(existing or [])
    existing_names = {str(a.get("name") or "") for a in items}
    total_size = sum(int(a.get("size") or 0) for a in items)
    warnings: list[str] = []
    for uf in uploaded_files:
        raw = uf.getvalue()
        fname = str(getattr(uf, "name", "") or "첨부파일").strip() or "첨부파일"
        mime = str(getattr(uf, "type", "") or "application/octet-stream").strip() or "application/octet-stream"
        fsize = len(raw)
        if fsize > _MEMO_ATT_MAX_FILE_BYTES:
            warnings.append(f"{fname}: 단일 파일 최대 15MB 제한을 초과했습니다.")
            continue
        if total_size + fsize > _MEMO_ATT_MAX_TOTAL_BYTES:
            warnings.append(f"{fname}: 메모당 첨부파일 합계 25MB 제한을 초과했습니다.")
            continue
        if fname in existing_names:
            items = [a for a in items if str(a.get("name") or "") != fname]
            total_size = sum(int(a.get("size") or 0) for a in items)
        items.append(
            {
                "name": fname,
                "mime": mime,
                "size": fsize,
                "data_b64": base64.b64encode(raw).decode("ascii"),
            }
        )
        existing_names.add(fname)
        total_size += fsize
    return items, warnings


def _decode_memo_attachment_bytes(att: dict[str, Any]) -> bytes:
    raw_b64 = str(att.get("data_b64") or "")
    if not raw_b64:
        return b""
    try:
        return base64.b64decode(raw_b64.encode("ascii"))
    except Exception:
        return b""


def _format_file_size_label(num_bytes: int) -> str:
    n = max(0, int(num_bytes or 0))
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f}MB"
    return f"{max(1, n // 1024):,}KB"


@st.dialog("메모 원문 보기", width="large")
def open_memo_view_dialog(mm: dict[str, Any]) -> None:
    """9번 탭(메모) 표에서 제목 클릭 시 메모 본문과 하단 첨부파일명(클릭 시 열기/다운로드)을 표시합니다."""
    st.markdown('<div class="otr-wide-viewer-marker"></div>', unsafe_allow_html=True)
    mid = int(mm["id"])
    live_mm = db.get_memo(crypto, mid) or mm
    m_title = str(live_mm.get("title") or "(제목 없음)").strip()
    m_dt = str(live_mm.get("updated_at") or live_mm.get("created_at") or "")[:16]
    m_body = str(live_mm.get("content") or "")
    m_atts = list(live_mm.get("attachments") or [])
    pin_txt = " · 상단 고정" if live_mm.get("is_pinned") else ""
    att_txt = f" · 첨부파일 {len(m_atts)}건" if m_atts else ""
    st.markdown(f"### {m_title}")
    st.caption(f"날짜: {m_dt}{pin_txt}{att_txt}")

    render_comment_card(
        title="메모 본문",
        subtitle=m_dt,
        body=m_body or "(내용 없음)",
        variant="basic",
        copy_label="메모 내용 복사",
        copy_key=f"dlg_memo_view_cp_{mid}",
    )

    if m_atts:
        st.divider()
        st.markdown(f"**첨부파일 ({len(m_atts)}건)**")
        with st.container(key=f"otr_memo_view_atts_{mid}"):
            for a_idx, att in enumerate(m_atts):
                att_name = str(att.get("name") or f"attachment_{a_idx + 1}")
                att_mime = str(att.get("mime") or "application/octet-stream")
                att_bytes = _decode_memo_attachment_bytes(att)
                att_sz = _format_file_size_label(int(att.get("size") or len(att_bytes)))
                st.download_button(
                    _escape_btn_label(f"{att_name} ({att_sz})"),
                    data=att_bytes,
                    file_name=att_name,
                    mime=att_mime,
                    icon=":material/attach_file:",
                    type="tertiary",
                    help="클릭하여 파일 열기 / 다운로드",
                    key=f"dlg_memo_att_dl_{mid}_{a_idx}",
                    disabled=(len(att_bytes) == 0),
                )


@st.dialog("해당 기사 목록", width="large")
def open_stats_articles_dialog(filter_title: str, articles: list[dict[str, Any]]) -> None:
    """9번 탭(통계) 4개 요약 표에서 건수 클릭 시 해당 조건의 기사 목록과 원문 링크를 표시합니다."""
    st.markdown('<div class="otr-wide-viewer-marker"></div>', unsafe_allow_html=True)
    st.markdown(f"### {filter_title} ({len(articles)}건)")
    if not articles:
        st.info("표시할 기사가 없습니다.")
        return

    for idx_a, art in enumerate(articles, start=1):
        a_dt = str(art.get("published_at") or "-")
        a_ol = str(art.get("outlet") or "-")
        a_tone = str(art.get("tone") or "중립")
        a_cat = str(art.get("category") or "기타")
        a_title = str(art.get("title") or "(제목 없음)")
        a_snip = str(art.get("snippet") or "").strip()
        a_url = str(art.get("url") or "").strip()
        tone_bg = {"긍정": "#ECFDF5", "부정": "#FEF2F2", "중립": "#F1F5F9"}.get(a_tone, "#F1F5F9")
        tone_fg = {"긍정": "#047857", "부정": "#B91C1C", "중립": "#475569"}.get(a_tone, "#475569")

        with st.container(border=True):
            c_info, c_link = st.columns([4.4, 0.9], vertical_alignment="center")
            with c_info:
                st.markdown(
                    f"<div style='display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:4px;'>"
                    f"<span style='font-size:0.78rem;color:#64748B;font-weight:600;'>#{idx_a}</span>"
                    f"<span style='font-size:0.78rem;color:#475569;'>{_html_mod.escape(a_dt)}</span>"
                    f"<span style='font-size:0.78rem;color:#0F172A;font-weight:600;'>{_html_mod.escape(a_ol)}</span>"
                    f"<span style='font-size:0.74rem;font-weight:700;padding:1px 6px;border-radius:4px;background:{tone_bg};color:{tone_fg};'>{_html_mod.escape(a_tone)}</span>"
                    f"<span style='font-size:0.74rem;font-weight:600;padding:1px 6px;border-radius:4px;background:#EBF5FB;color:#1B4F72;'>{_html_mod.escape(a_cat)}</span>"
                    f"</div>"
                    f"<div style='font-size:0.93rem;font-weight:700;color:#0F172A;line-height:1.45;'>{_html_mod.escape(a_title)}</div>"
                    + (
                        f"<div style='font-size:0.83rem;color:#475569;line-height:1.5;margin-top:4px;'>{_html_mod.escape(a_snip)}</div>"
                        if a_snip
                        else ""
                    ),
                    unsafe_allow_html=True,
                )
            with c_link:
                if a_url:
                    st.link_button("원문 보기", a_url, icon=":material/open_in_new:", use_container_width=True)
                else:
                    st.caption("링크 없음")


@st.dialog("메모 수정", width="large")
def open_memo_edit_dialog(mm: dict[str, Any]) -> None:
    """9번 탭(메모) 표에서 [수정] 아이콘 클릭 시 제목·내용·고정·첨부파일 수정, 스티커 보내기, 삭제를 제공합니다."""
    mid = int(mm["id"])
    live_mm = db.get_memo(crypto, mid) or mm
    att_nonce_key = f"dlg_memo_ed_att_nonce_{mid}"
    warn_key = f"dlg_memo_ed_warns_{mid}"
    notice_key = f"dlg_memo_ed_notice_{mid}"

    em1, em2 = st.columns([3.0, 1.0], vertical_alignment="center")
    with em1:
        ed_m_title = st.text_input(
            "제목",
            value=str(live_mm.get("title") or ""),
            placeholder="제목",
            key=f"dlg_memo_ed_title_{mid}",
            label_visibility="collapsed",
        )
    with em2:
        ed_m_pin = st.checkbox("상단 고정", value=bool(live_mm.get("is_pinned")), key=f"dlg_memo_ed_pin_{mid}")
    ed_m_body = st.text_area(
        "내용",
        value=str(live_mm.get("content") or ""),
        placeholder="내용",
        height=280,
        key=f"dlg_memo_ed_body_{mid}",
        label_visibility="collapsed",
    )

    cur_atts: list[dict[str, Any]] = list(live_mm.get("attachments") or [])
    _ed_att_nonce = int(st.session_state.get(att_nonce_key, 0))
    with st.container(key="tab9_memo_edit_dropzone_full"):
        ed_new_files = st.file_uploader(
            "파일",
            accept_multiple_files=True,
            key=f"dlg_memo_ed_files_{mid}_{_ed_att_nonce}",
            label_visibility="collapsed",
        )
    if ed_new_files:
        merged_atts, att_warns = _encode_memo_uploaded_files(list(ed_new_files), existing=cur_atts)
        if att_warns:
            st.session_state[warn_key] = att_warns
        db.update_memo(crypto, mid, attachments=merged_atts)
        sync_usage_to_vault_silently(f"attach files to memo #{mid}")
        st.session_state[notice_key] = f"첨부파일 {len(merged_atts)}건이 메모에 저장되었습니다."
        st.session_state[att_nonce_key] = _ed_att_nonce + 1
        st.rerun(scope="fragment")

    for _w in st.session_state.pop(warn_key, []):
        st.warning(_w)
    _ed_notice = st.session_state.pop(notice_key, "")
    if _ed_notice:
        st.success(_ed_notice)

    if cur_atts:
        st.caption(f"첨부파일 ({len(cur_atts)}건)")
        for a_idx, att in enumerate(cur_atts):
            att_name = str(att.get("name") or f"attachment_{a_idx + 1}")
            att_sz = _format_file_size_label(int(att.get("size") or 0))
            ea1, ea2 = st.columns([4.4, 0.5], vertical_alignment="center")
            with ea1:
                st.markdown(
                    f"<div style='font-size:0.84rem;color:#0F172A;word-break:break-all;'>"
                    f"{_html_mod.escape(att_name)} "
                    f"<span style='font-size:0.76rem;color:#64748B;'>({att_sz})</span></div>",
                    unsafe_allow_html=True,
                )
            with ea2:
                if st.button("", icon=":material/close:", help="첨부 삭제", key=f"dlg_memo_ed_rm_{mid}_{a_idx}", use_container_width=True):
                    next_atts = [x for j, x in enumerate(cur_atts) if j != a_idx]
                    db.update_memo(crypto, mid, attachments=next_atts)
                    sync_usage_to_vault_silently(f"remove attachment from memo #{mid}")
                    st.rerun(scope="fragment")

    mb1, mb2, mb3 = st.columns([1.2, 1.3, 0.8])
    with mb1:
        if st.button("수정 저장", type="primary", key=f"dlg_memo_save_{mid}", use_container_width=True):
            db.update_memo(
                crypto,
                mid,
                title=ed_m_title.strip() or "제목 없음",
                content=ed_m_body,
                attachments=cur_atts,
                is_pinned=ed_m_pin,
            )
            sync_vault_after_mutation(f"update memo #{mid}")
            st.rerun()
    with mb2:
        if st.button("스티커 메모로 보내기", key=f"dlg_memo_sticky_{mid}", use_container_width=True):
            sticky_txt = f"[{ed_m_title.strip()}]\n{ed_m_body}".strip() if ed_m_title.strip() else ed_m_body
            db.add_memo(
                crypto,
                title=ed_m_title.strip(),
                content=sticky_txt,
                is_sticky=True,
                color="yellow",
                author_role=current_role,
            )
            sync_vault_after_mutation(f"copy memo #{mid} to sticky")
            st.rerun()
    with mb3:
        if st.button("삭제", key=f"dlg_memo_del_{mid}", use_container_width=True):
            db.delete_memo(mid)
            sync_vault_after_mutation(f"delete memo #{mid}")
            st.rerun()


def get_session_decrypted_archives() -> list[dict[str, Any]]:
    cache = st.session_state.get("_session_archive_cache")
    if cache is None:
        cache = db.get_all_archive_for_memory_matching(crypto)
        st.session_state["_session_archive_cache"] = cache
    return cache


def invalidate_session_archive_cache() -> None:
    st.session_state.pop("_session_archive_cache", None)


def sync_vault_after_mutation(reason: str) -> None:
    invalidate_session_archive_cache()
    res = vault_sync.auto_push_if_enabled(reason)
    if res is not None:
        if res.ok:
            st.toast("암호화 볼트가 비공개 저장소에 자동 동기화되었습니다.")
        else:
            st.warning(f"로컬 저장 완료 (클라우드 동기화 주의: {res.message})")


def sync_usage_to_vault_silently(reason: str) -> None:
    """AI 호출 직후 토큰·비용 사용 기록(api_usage_logs)이 재배포 시 소실되지 않도록 비공개 볼트에 조용히 동기화합니다."""
    if not st.session_state.get("_vault_pull_ok", True):
        return
    try:
        vault_sync.auto_push_if_enabled(reason)
    except Exception:
        pass


def run_briefing_for_item(
    *,
    item_key: str,
    report_nm: str,
    rcept_dt: str,
    pblntf_ty: str,
    watch_reason: str,
    dart_url: str,
    excerpt_text: str,
    progress_cb: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    보도자료·공시자료·IR자료 업로드 및 신규 공시에서
    1) 네이버뉴스 동일 키워드·이슈 기사 검색으로 사전 쟁점을 점검하고,
    2) 더벨·딜사이트·한국경제·매일경제 타사 유사 이슈를 비교해
    이슈 브리핑과 예상 Q&A를 생성·암호화 저장합니다.
    """
    def _emit_prog(pct: int) -> None:
        if callable(progress_cb):
            progress_cb(pct)

    media_articles = db.list_media_articles(stock_code, limit=MAX_PAGE_SIZE)
    media_summary = db.get_media_study_summary(crypto)
    media_ctx = build_media_study_context(media_articles, media_summary)
    fin_rows = db.get_financials(stock_code)
    guidelines = db.get_guidelines(crypto)
    _emit_prog(15)

    def _run_peer() -> tuple[list[dict[str, Any]], list[str]]:
        try:
            return fetch_peer_similar_issues(
                title=report_nm,
                doc_type=pblntf_ty,
                excerpt_text=excerpt_text,
                company_name=company_name,
                max_per_outlet=2,
                max_total=12,
            )
        except Exception:
            return [], []

    def _run_naver() -> tuple[list[dict[str, Any]], list[str], str]:
        try:
            return fetch_naver_news_by_keywords(
                title=report_nm,
                doc_type=pblntf_ty,
                excerpt_text=excerpt_text,
                company_name=company_name,
                max_total=12,
            )
        except Exception:
            return [], [], ""

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_peer = pool.submit(_run_peer)
        fut_naver = pool.submit(_run_naver)
        peer_articles, peer_topics = fut_peer.result()
        naver_articles, naver_keywords, naver_source_label = fut_naver.result()
    _emit_prog(40)

    br_result, br_meta = pr_engine.generate_disclosure_briefing_and_qa(
        disclosure={
            "rcept_no": item_key,
            "report_nm": report_nm,
            "rcept_dt": rcept_dt,
            "pblntf_ty": pblntf_ty,
            "watch_reason": watch_reason,
            "dart_url": dart_url,
        },
        disclosure_excerpt=excerpt_text,
        financials=fin_rows,
        media_study_context=media_ctx,
        guidelines=guidelines,
        peer_similar_articles=peer_articles,
        peer_topic_labels=peer_topics,
        naver_keyword_articles=naver_articles,
        naver_keywords=naver_keywords,
        naver_source_label=naver_source_label,
        actor_role=current_role,
    )
    _emit_prog(80)

    combined_issues: list[str] = list(br_result.get("key_issues", []))
    if naver_keywords:
        combined_issues.append(f"[검색키워드] {', '.join(naver_keywords)}")
    for ni in br_result.get("naver_issue_analysis", []):
        if ni and str(ni).strip():
            combined_issues.append(f"[네이버쟁점] {str(ni).strip()}")
    for nart in naver_articles[:10]:
        dt = nart.get("published_at") or "-"
        outlet = nart.get("outlet") or "네이버뉴스"
        atitle = nart.get("title") or ""
        aurl = nart.get("url") or ""
        if atitle:
            line = f"[{dt} | {outlet}] [{atitle}]({aurl})" if aurl.startswith("http") else f"[{dt} | {outlet}] {atitle}"
            combined_issues.append(f"[네이버기사] {line}")
    for pc in br_result.get("peer_comparison", []):
        if pc and str(pc).strip():
            combined_issues.append(f"[타사사례] {str(pc).strip()}")
    for art in peer_articles[:8]:
        dt = art.get("published_at") or "-"
        outlet = art.get("outlet") or "매체"
        atitle = art.get("title") or ""
        aurl = art.get("url") or ""
        if atitle:
            line = f"[{dt} | {outlet}] [{atitle}]({aurl})" if aurl.startswith("http") else f"[{dt} | {outlet}] {atitle}"
            combined_issues.append(f"[타사기사] {line}")

    db.save_disclosure_briefing(
        crypto,
        rcept_no=item_key,
        stock_code=stock_code,
        report_nm=report_nm,
        rcept_dt=rcept_dt,
        risk_level=br_result.get("risk_level", "중간"),
        briefing=br_result.get("briefing_summary", ""),
        issues_list=combined_issues,
        qa_items=br_result.get("expected_qa", []),
    )
    _emit_prog(95)
    sync_vault_after_mutation(f"briefing {item_key}")
    br_meta["peer_count"] = len(peer_articles)
    br_meta["peer_topics"] = peer_topics
    br_meta["naver_count"] = len(naver_articles)
    br_meta["naver_keywords"] = naver_keywords
    return br_result, br_meta


def auto_brief_new_today_disclosures(max_items: int = 3) -> list[str]:
    """오늘 이후 접수된 신규 이슈 공시 중 미브리핑 건을 자동으로 브리핑·예상 Q&A 생성합니다."""
    if cost_tracker.is_hard_capped() or not secrets.gemini_api_key:
        return []
    today_discs, _ = db.search_disclosures(
        stock_code=stock_code,
        start_date=today_kst_yyyymmdd,
        only_watch=True,
        page=1,
        page_size=10,
    )
    created_titles: list[str] = []
    for d in today_discs:
        if len(created_titles) >= max_items:
            break
        rno = d["rcept_no"]
        if db.get_disclosure_briefing(crypto, rno) is not None:
            continue
        try:
            excerpt = dart_client.fetch_disclosure_excerpt(rno, d["report_nm"], db=db)
            run_briefing_for_item(
                item_key=rno,
                report_nm=d["report_nm"],
                rcept_dt=d["rcept_dt"],
                pblntf_ty=d["pblntf_ty"],
                watch_reason=d.get("watch_reason", ""),
                dart_url=d["dart_url"],
                excerpt_text=excerpt,
            )
            created_titles.append(d["report_nm"])
        except BudgetHardCapError:
            break
        except Exception:
            continue
    return created_titles


def render_briefing_block(saved_brief: dict[str, Any], source_url: str, key_prefix: str) -> None:
    """저장된 이슈 브리핑 및 예상 Q&A를 카드와 원터치 복사·아카이브 저장 버튼으로 렌더링합니다."""
    risk_lvl = saved_brief.get("risk_level", "중간")
    report_nm = saved_brief.get("report_nm", "")
    raw_dt = str(saved_brief.get("rcept_dt", ""))
    dt_fmt = f"{raw_dt[:4]}-{raw_dt[4:6]}-{raw_dt[6:8]}" if len(raw_dt) == 8 else raw_dt

    st.markdown(
        f"**홍보팀 이슈 브리핑** [위험도: {risk_lvl}] ({saved_brief.get('updated_at', '')})"
    )
    render_comment_card(
        title="1. 핵심 팩트 브리핑",
        subtitle="더벨·딜사이트·한국경제·매일경제 관점 반영",
        body=saved_brief.get("briefing", ""),
        variant="basic",
        copy_label="브리핑 요약 복사",
        copy_key=f"{key_prefix}_sum",
    )

    issues_list = saved_brief.get("issues", [])
    _special_prefixes = ("[타사사례]", "[타사기사]", "[네이버쟁점]", "[네이버기사]", "[검색키워드]")
    core_issues = [x for x in issues_list if not str(x).startswith(_special_prefixes)]
    searched_kws = [str(x)[len("[검색키워드]"):].strip() for x in issues_list if str(x).startswith("[검색키워드]")]
    naver_issues = [str(x)[len("[네이버쟁점]"):].strip() for x in issues_list if str(x).startswith("[네이버쟁점]")]
    naver_links = [str(x)[len("[네이버기사]"):].strip() for x in issues_list if str(x).startswith("[네이버기사]")]
    peer_cases = [str(x)[len("[타사사례]"):].strip() for x in issues_list if str(x).startswith("[타사사례]")]
    peer_links = [str(x)[len("[타사기사]"):].strip() for x in issues_list if str(x).startswith("[타사기사]")]

    sec_num = 2
    if core_issues:
        st.markdown(f"**{sec_num}. 언론 관심 포인트 및 문제·리스크 쟁점**")
        st.markdown("\n".join(f"- {iss}" for iss in core_issues))
        sec_num += 1

    if naver_issues or naver_links:
        st.markdown(f"**{sec_num}. 네이버뉴스 동일 키워드·이슈 사전 쟁점 분석**")
        if searched_kws:
            st.caption(f"검색 키워드: {searched_kws[0]}")
        if naver_issues:
            st.markdown("\n".join(f"- {ni}" for ni in naver_issues))
        if naver_links:
            with st.expander(f"참고한 네이버뉴스 관련 기사 목록 ({len(naver_links)}건)", expanded=False):
                st.markdown("\n".join(f"- {nl}" for nl in naver_links))
        sec_num += 1

    if peer_cases or peer_links:
        st.markdown(f"**{sec_num}. 4대 매체(더벨·딜사이트·한국경제·매일경제) 타사 유사 이슈 비교**")
        if peer_cases:
            st.markdown("\n".join(f"- {pc}" for pc in peer_cases))
        if peer_links:
            with st.expander(f"참고한 4대 매체 타사 유사 기사 목록 ({len(peer_links)}건)", expanded=False):
                st.markdown("\n".join(f"- {pl}" for pl in peer_links))
        sec_num += 1

    qa_list = saved_brief.get("qa_items", [])
    if qa_list:
        st.markdown(f"**{sec_num}. 예상 기자 질의 Q&A**")
        for q_idx, qa in enumerate(qa_list, start=1):
            q_txt = qa.get("question", "")
            a_txt = qa.get("recommended_answer", "")
            c_txt = qa.get("caution", "")
            render_comment_card(
                title=f"Q{q_idx}. {q_txt}",
                subtitle=f"주의: {c_txt}" if c_txt else "팩트 기반 권장 답변",
                body=a_txt,
                variant="risk",
                copy_label=f"Q{q_idx} 권장 답변 복사",
                copy_key=f"{key_prefix}_qa_{q_idx}",
            )
            if st.button(
                f"Q{q_idx} 답변 아카이브에 저장",
                key=f"{key_prefix}_save_{q_idx}",
                use_container_width=True,
            ):
                inferred_tag = (
                    "수주"
                    if any(k in report_nm for k in ("단일판매", "공급계약", "수주"))
                    else ("실적 및 재무" if any(k in report_nm for k in ("사업보고서", "반기", "분기", "실적", "재무")) else "사건/사고/민원")
                )
                cite_line = (
                    f"- {report_nm} ({dt_fmt}) — [원문 보기]({source_url})"
                    if source_url.startswith("http")
                    else f"- {report_nm} ({dt_fmt}) — 내부 업로드 자료"
                )
                new_aid = db.add_qa_archive(
                    crypto,
                    query=f"[이슈 브리핑 예상질의: {report_nm}] {q_txt}",
                    issue_tag=inferred_tag,
                    tone="부정" if risk_lvl == "높음" else "중립",
                    status="검토 초안",
                    basic_comment=a_txt,
                    short_comment=a_txt[:220],
                    risk_comment=a_txt,
                    checkpoints=f"- {c_txt}" if c_txt else "",
                    citations=cite_line,
                    memo="4대 매체 공시·업로드 이슈 브리핑에서 등록",
                    author_role=current_role,
                )
                _upsert_comment_ref_doc(
                    new_aid,
                    query_text=f"[이슈 브리핑 예상질의: {report_nm}] {q_txt}",
                    issue_tag=inferred_tag,
                    tone="부정" if risk_lvl == "높음" else "중립",
                    basic_comment=a_txt,
                    short_comment=a_txt[:220],
                    risk_comment=a_txt,
                    checkpoints=f"- {c_txt}" if c_txt else "",
                    citations=cite_line,
                    created_date=today_kst_iso,
                    author_role=current_role,
                )
                sync_vault_after_mutation(f"save briefing comment #{new_aid}")
                st.success(f"코멘트 DB(#{new_aid})에 저장되었습니다.")


def _classify_external_response_item(item: dict[str, Any]) -> tuple[str, str]:
    """외부 대응 리스트 항목의 구분(질의응답·원보이스·밀어내기·팩트체크)과 접두어를 제거한 원문을 반환합니다."""
    raw_q = str(item.get("query") or "").strip()
    if raw_q.startswith("[팩트체크]"):
        return "팩트체크", raw_q[len("[팩트체크]") :].strip()
    if raw_q.startswith("[원보이스]"):
        return "원보이스", raw_q[len("[원보이스]") :].strip()
    m_pb = _re_mod.match(r"^\[밀어내기[^\]]*\]\s*", raw_q)
    if m_pb:
        return "밀어내기", raw_q[m_pb.end() :].strip()
    if raw_q.startswith("[질의응답]"):
        return "질의응답", raw_q[len("[질의응답]") :].strip()
    return "질의응답", raw_q


def get_unified_external_response_items() -> list[dict[str, Any]]:
    """질의응답·원보이스·밀어내기·팩트체크 전체를 하나로 동기화한 외부 대응 리스트를 반환합니다."""
    return [
        it
        for it in get_session_decrypted_archives()
        if not str(it.get("query", "")).startswith(("[보도자료]", "[기획자료]"))
    ]


def render_table_pagination(
    *,
    cur_page: int,
    total_pages: int,
    state_key: str,
    key_prefix: str,
    win_size: int = 10,
) -> None:
    """표 하단에 '|<  1  2  ...  10  >|' 스타일의 간결한 숫자 페이지네이션을 렌더링합니다."""
    total_pages = max(1, int(total_pages))
    cur_page = max(1, min(total_pages, int(cur_page)))
    win_size = max(1, int(win_size))
    if total_pages <= win_size:
        page_nums = list(range(1, total_pages + 1))
    else:
        block_start = ((cur_page - 1) // win_size) * win_size + 1
        block_end = min(total_pages, block_start + win_size - 1)
        page_nums = list(range(block_start, block_end + 1))

    mob_win_start = ((cur_page - 1) // 5) * 5 + 1
    mob_win_end = mob_win_start + 4

    with st.container(key=f"otr_pager_{key_prefix}"):
        cols = st.columns(len(page_nums) + 2, vertical_alignment="center")
        with cols[0]:
            if st.button(
                "",
                icon=":material/skip_previous:",
                key=f"{key_prefix}_pg_prev",
                type="tertiary",
                disabled=(cur_page <= 1),
                help="이전 페이지",
            ):
                st.session_state[state_key] = max(1, cur_page - 1)
                st.rerun()
        for idx_p, p_num in enumerate(page_nums, start=1):
            with cols[idx_p]:
                _is_mob_hidden = not (mob_win_start <= p_num <= mob_win_end)
                if _is_mob_hidden:
                    with st.container(key=f"otr_pg_pc_only_{key_prefix}_{p_num}"):
                        if st.button(
                            str(p_num),
                            key=f"{key_prefix}_pg_n_{p_num}",
                            type="tertiary",
                        ):
                            st.session_state[state_key] = p_num
                            st.rerun()
                elif p_num == cur_page:
                    st.markdown(f"<div class='otr-pager-active'>{p_num}</div>", unsafe_allow_html=True)
                else:
                    if st.button(
                        str(p_num),
                        key=f"{key_prefix}_pg_n_{p_num}",
                        type="tertiary",
                    ):
                        st.session_state[state_key] = p_num
                        st.rerun()
        with cols[-1]:
            if st.button(
                "",
                icon=":material/skip_next:",
                key=f"{key_prefix}_pg_next",
                type="tertiary",
                disabled=(cur_page >= total_pages),
                help="다음 페이지",
            ):
                st.session_state[state_key] = min(total_pages, cur_page + 1)
                st.rerun()


def _escape_btn_label(text: str) -> str:
    """st.button 라벨에서 마크다운 특수문자가 서식으로 오인되지 않도록 이스케이프합니다."""
    s = str(text or "").replace("\n", " ").strip()
    return _re_mod.sub(r"([\\*_`$~\[\]])", r"\\\1", s)


def _render_media_reporter_cell_html(outlet: str, reporter: str) -> str:
    """표의 매체 칸에 매체명과 기자명을(있으면 2줄로) 가운데 정렬 HTML로 렌더링합니다."""
    o_clean = str(outlet or "").strip()
    if o_clean == "-":
        o_clean = ""
    r_clean = str(reporter or "").strip()
    if r_clean == "-":
        r_clean = ""
    if o_clean and r_clean:
        return (
            "<div style='text-align:center;line-height:1.89;word-break:keep-all;'>"
            f"<div style='font-size:0.84rem;color:#334155;'>{_html_mod.escape(o_clean)}</div>"
            f"<div style='font-size:0.84rem;color:#334155;'>{_html_mod.escape(r_clean)}</div>"
            "</div>"
        )
    if o_clean:
        return (
            f"<div style='text-align:center;font-size:0.84rem;color:#334155;word-break:keep-all;'>"
            f"{_html_mod.escape(o_clean)}</div>"
        )
    if r_clean:
        return (
            f"<div style='text-align:center;font-size:0.84rem;color:#334155;word-break:keep-all;'>"
            f"{_html_mod.escape(r_clean)}</div>"
        )
    return "<div style='text-align:center;font-size:0.84rem;color:#94A3B8;'>-</div>"


def render_accumulated_history_table(
    items: list[dict[str, Any]],
    *,
    section_title: str,
    mode: str,
    state_prefix: str,
    page_size: int = 10,
) -> None:
    """
    질의응답·원보이스·밀어내기·팩트체크 누적 이력을 10줄씩 표로 표시하고,
    10건 초과 시 화살표(< / >) 버튼으로 다음·이전 페이지 이동을 지원합니다.
    """
    st.divider()
    sorted_items = sorted(
        items,
        key=lambda x: (1 if x.get("is_pinned") else 0, str(x.get("created_at", "")), int(x.get("id", 0))),
        reverse=True,
    )
    total = len(sorted_items)
    st.markdown(f"**{section_title} ({total}건)**")

    if total == 0:
        return

    total_pages = max(1, (total + page_size - 1) // page_size)
    page_key = f"{state_prefix}_page"
    cur_page = int(st.session_state.get(page_key, 1))
    if cur_page < 1:
        cur_page = 1
    elif cur_page > total_pages:
        cur_page = total_pages
    st.session_state[page_key] = cur_page

    start_idx = (cur_page - 1) * page_size
    page_items = sorted_items[start_idx : start_idx + page_size]

    if mode in ("comment", "unified"):
        with st.container(border=True, key=f"otr_ext_tbl_{state_prefix}"):
            _cm_col_spec = [0.50, 0.92, 0.78, 0.98, 3.92, 0.50]
            with st.container(key=f"otr_ext_hdr_{state_prefix}"):
                ch1, ch2, ch3, ch4, ch5, ch6 = st.columns(_cm_col_spec, vertical_alignment="center")
                ch1.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>No</div>", unsafe_allow_html=True)
                ch2.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>날짜</div>", unsafe_allow_html=True)
                ch3.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>분류</div>", unsafe_allow_html=True)
                ch4.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>매체</div>", unsafe_allow_html=True)
                ch5.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>제목</div>", unsafe_allow_html=True)
                ch6.markdown("", unsafe_allow_html=True)

            _last_off = len(page_items) - 1
            for offset, it in enumerate(page_items):
                row_no = total - (start_idx + offset)
                cid = int(it["id"])
                dt_short = str(it.get("created_at") or it.get("updated_at") or "")[:10]
                tag_clean = str(it.get("issue_tag") or "-").strip()
                raw_q = str(it.get("query") or "").strip()
                kind_label, clean_q = _classify_external_response_item(it)
                is_fc_row = kind_label == "팩트체크"
                if is_fc_row:
                    title_line = clean_q or "(제목 없음)"
                else:
                    title_line, _ = _split_comment_title_and_issue(clean_q)
                    title_line = title_line or "(제목 없음)"
                badge_label = kind_label if mode == "unified" else tag_clean
                badge_color = {
                    "원보이스": "#0F766E",
                    "팩트체크": "#B45309",
                    "밀어내기": "#6D28D9",
                    "질의응답": "#1B4F72",
                }.get(badge_label, "#1B4F72")
                outlet_disp = str(it.get("media_outlet") or "").strip()
                if not outlet_disp:
                    _m_ext_med = _re_mod.search(r"매체:\s*([^|]+)", str(it.get("memo") or ""))
                    if _m_ext_med and _m_ext_med.group(1).strip() not in ("", "-"):
                        outlet_disp = _m_ext_med.group(1).strip()
                if not outlet_disp:
                    outlet_disp = "-"
                reporter_disp = str(it.get("reporter") or "").strip()
                _title_btn_lbl = _escape_btn_label(title_line)
                _pin_icon = ":material/push_pin:" if it.get("is_pinned") else None
                _row_stripe = "even" if offset % 2 == 0 else "odd"
                _row_last = "_last" if offset == _last_off else ""
                with st.container(key=f"otr_ext_row_{_row_stripe}{_row_last}_{state_prefix}_{cur_page}_{offset}"):
                    r1, r2, r3, r4, r5, r6 = st.columns(_cm_col_spec, vertical_alignment="center")
                    r1.markdown(
                        f"<div style='text-align:center;font-size:0.86rem;white-space:nowrap;'>{row_no}</div>",
                        unsafe_allow_html=True,
                    )
                    r2.markdown(
                        f"<div style='text-align:center;font-size:0.85rem;white-space:nowrap;'>{_html_mod.escape(dt_short or '-')}</div>",
                        unsafe_allow_html=True,
                    )
                    r3.markdown(
                        f"<div style='text-align:center;font-size:0.84rem;font-weight:600;color:{badge_color};white-space:nowrap;'>"
                        f"{_html_mod.escape(badge_label)}</div>",
                        unsafe_allow_html=True,
                    )
                    r4.markdown(
                        _render_media_reporter_cell_html(outlet_disp, reporter_disp),
                        unsafe_allow_html=True,
                    )
                    if r5.button(
                        _title_btn_lbl,
                        icon=_pin_icon,
                        type="tertiary",
                        key=f"{state_prefix}_open_{cid}_{cur_page}",
                        use_container_width=True,
                    ):
                        if is_fc_row:
                            open_factcheck_edit_dialog(it)
                        else:
                            open_comment_edit_dialog(it)
                    if is_fc_row:
                        memo_raw = str(it.get("memo") or "").strip()
                        _dl_body = (
                            f"[기사 제목] {title_line}\n"
                            f"[일자] {dt_short}\n"
                            f"[매체·검출] {memo_raw}\n"
                            f"{str(it.get('citations') or '')}\n\n"
                            f"[팩트체크 총평]\n{str(it.get('short_comment') or '')}\n\n"
                            f"[항목별 대조 내역]\n{str(it.get('checkpoints') or '')}\n\n"
                            f"[정정 및 사실 보완 요청 문안]\n{str(it.get('basic_comment') or '')}"
                        )
                        _dl_stem = _re_mod.sub(r'[\\/:*?"<>|]+', "_", title_line).strip() or f"factcheck_{cid}"
                    else:
                        _dl_title, _dl_body = _build_comment_ref_doc_entry(
                            query_text=raw_q,
                            issue_tag=tag_clean,
                            tone=str(it.get("tone") or "중립"),
                            basic_comment=str(it.get("basic_comment") or ""),
                            short_comment=str(it.get("short_comment") or ""),
                            risk_comment=str(it.get("risk_comment") or ""),
                            checkpoints=str(it.get("checkpoints") or ""),
                            citations=str(it.get("citations") or ""),
                            created_date=dt_short,
                        )
                        if str(it.get("followup_qa") or "").strip():
                            _dl_body += f"\n\n[예상 Q&A]\n{str(it.get('followup_qa') or '').strip()}"
                        _dl_stem = _re_mod.sub(r'[\\/:*?"<>|]+', "_", _dl_title).strip() or f"response_{cid}"
                    r6.download_button(
                        "",
                        data=("\ufeff" + _dl_body).encode("utf-8"),
                        file_name=f"{_dl_stem}.txt",
                        mime="text/plain",
                        icon=":material/download:",
                        help="다운로드",
                        key=f"{state_prefix}_dl_{cid}_{cur_page}",
                        use_container_width=True,
                    )

        if total > 0:
            render_table_pagination(
                cur_page=cur_page,
                total_pages=total_pages,
                state_key=page_key,
                key_prefix=state_prefix,
            )
        return

    # 4번 탭 팩트체크 외부 대응 리스트도 코멘트 탭 리스트와 동일한 10줄 표·제목 클릭 원문 열기 형태
    with st.container(border=True, key=f"otr_ext_tbl_{state_prefix}"):
        _fc_col_spec = [0.50, 0.92, 0.78, 0.98, 3.92, 0.50]
        with st.container(key=f"otr_ext_hdr_{state_prefix}"):
            fh1, fh2, fh3, fh4, fh5, fh6 = st.columns(_fc_col_spec, vertical_alignment="center")
            fh1.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>No</div>", unsafe_allow_html=True)
            fh2.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>날짜</div>", unsafe_allow_html=True)
            fh3.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>분류</div>", unsafe_allow_html=True)
            fh4.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>매체</div>", unsafe_allow_html=True)
            fh5.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>제목</div>", unsafe_allow_html=True)
            fh6.markdown("", unsafe_allow_html=True)

        _fc_last_off = len(page_items) - 1
        for offset, it in enumerate(page_items):
            row_no = total - (start_idx + offset)
            fid = int(it["id"])
            dt_short = str(it.get("created_at") or it.get("updated_at") or "")[:10]
            raw_title = str(it.get("query") or "").replace("[팩트체크]", "").strip()
            memo_raw = str(it.get("memo") or "").strip()
            media_lbl = str(it.get("media_outlet") or "").strip()
            if not media_lbl:
                _m_med = _re_mod.search(r"매체:\s*([^|]+)", memo_raw)
                if _m_med and _m_med.group(1).strip() not in ("", "-"):
                    media_lbl = _m_med.group(1).strip()
            if not media_lbl:
                media_lbl = "-"

            _fc_stripe = "even" if offset % 2 == 0 else "odd"
            _fc_last = "_last" if offset == _fc_last_off else ""
            with st.container(key=f"otr_ext_row_{_fc_stripe}{_fc_last}_{state_prefix}_{cur_page}_{offset}"):
                fr1, fr2, fr3, fr4, fr5, fr6 = st.columns(_fc_col_spec, vertical_alignment="center")
                fr1.markdown(
                    f"<div style='text-align:center;font-size:0.86rem;white-space:nowrap;'>{row_no}</div>",
                    unsafe_allow_html=True,
                )
                fr2.markdown(
                    f"<div style='text-align:center;font-size:0.85rem;white-space:nowrap;'>{_html_mod.escape(dt_short or '-')}</div>",
                    unsafe_allow_html=True,
                )
                fr3.markdown(
                    "<div style='text-align:center;font-size:0.84rem;font-weight:600;color:#B45309;white-space:nowrap;'>"
                    "팩트체크</div>",
                    unsafe_allow_html=True,
                )
                fr4.markdown(
                    _render_media_reporter_cell_html(media_lbl, str(it.get("reporter") or "").strip()),
                    unsafe_allow_html=True,
                )
                if fr5.button(
                    _escape_btn_label(raw_title or "(제목 없음)"),
                    icon=":material/push_pin:" if it.get("is_pinned") else None,
                    type="tertiary",
                    key=f"{state_prefix}_open_{fid}_{cur_page}",
                    use_container_width=True,
                ):
                    open_factcheck_edit_dialog(it)
                fc_dl_body = (
                    f"[기사 제목] {raw_title}\n"
                    f"[일자] {dt_short}\n"
                    f"[매체·검출] {memo_raw}\n"
                    f"{str(it.get('citations') or '')}\n\n"
                    f"[팩트체크 총평]\n{str(it.get('short_comment') or '')}\n\n"
                    f"[항목별 대조 내역]\n{str(it.get('checkpoints') or '')}\n\n"
                    f"[정정 및 사실 보완 요청 문안]\n{str(it.get('basic_comment') or '')}"
                )
                fc_dl_stem = _re_mod.sub(r'[\\/:*?"<>|]+', "_", raw_title).strip() or f"factcheck_{fid}"
                fr6.download_button(
                    "",
                    data=("\ufeff" + fc_dl_body).encode("utf-8"),
                    file_name=f"{fc_dl_stem}.txt",
                    mime="text/plain",
                    icon=":material/download:",
                    help="다운로드",
                    key=f"{state_prefix}_dl_{fid}_{cur_page}",
                    use_container_width=True,
                )

    if total > 0:
        render_table_pagination(
            cur_page=cur_page,
            total_pages=total_pages,
            state_key=page_key,
            key_prefix=f"{state_prefix}_fc",
        )


# ======================================================================
# 4) 간결한 사이드바 (로고 · 모델 · 권한 · 로그아웃)
# ======================================================================
budget_status = cost_tracker.get_budget_status()
if float(getattr(budget_status, "wallet_auto_granted_now", 0.0) or 0.0) > 0:
    sync_usage_to_vault_silently("auto wallet monthly credit grant")
flash_model_id, pro_model_id = pr_engine.get_models()

_STICKY_COLOR_LABELS = {"yellow": "노랑", "mint": "민트", "sky": "하늘", "pink": "핑크"}
_STICKY_COLOR_KEYS = list(_STICKY_COLOR_LABELS.keys())


def _get_sticky_state_text(memo_id: int, fallback: str = "", *, key_prefix: str = "") -> str:
    raw = st.session_state.get(f"{key_prefix}sticky_rich_{memo_id}")
    if isinstance(raw, dict) and isinstance(raw.get("value"), str):
        return raw["value"]
    if raw is not None and hasattr(raw, "get"):
        val = raw.get("value")
        if isinstance(val, str):
            return val
    if isinstance(raw, str):
        return raw
    return fallback


def _autosave_sticky_cb(memo_id: int, *, key_prefix: str = "") -> None:
    saved_key = f"_sticky_saved_{key_prefix}{memo_id}"
    other_prefix = "mob_" if key_prefix == "" else ""
    new_val = _get_sticky_state_text(
        memo_id,
        fallback=str(st.session_state.get(saved_key, "")),
        key_prefix=key_prefix,
    )
    prev_saved = st.session_state.get(saved_key)
    if prev_saved is not None and new_val == prev_saved:
        return
    db.update_memo(crypto, memo_id, content=new_val)
    st.session_state[saved_key] = new_val
    st.session_state[f"_sticky_saved_{other_prefix}{memo_id}"] = new_val
    st.session_state[f"sticky_rev_{memo_id}"] = int(st.session_state.get(f"sticky_rev_{memo_id}", 0)) + 1
    sync_usage_to_vault_silently(f"autosave sticky memo #{memo_id}")


def _render_sticky_cards_body(*, key_prefix: str = "", mobile_mode: bool = False) -> None:
    """스티커 메모 카드 목록을 렌더링합니다(PC 우측 도크 및 모바일 전용 스티커 탭 공용)."""
    other_prefix = "mob_" if key_prefix == "" else ""
    sticky_notes = db.list_memos(crypto, is_sticky=True)
    if not sticky_notes:
        db.add_memo(crypto, title="", content="", is_sticky=True, color="yellow", author_role=current_role)
        sticky_notes = db.list_memos(crypto, is_sticky=True)

    for sn in sticky_notes:
        sid = sn["id"]
        saved_key = f"_sticky_saved_{key_prefix}{sid}"
        scolor = sn["color"] if sn["color"] in _STICKY_COLOR_LABELS else "yellow"
        if saved_key not in st.session_state:
            st.session_state[saved_key] = sn["content"]
        card_key = f"otr_sticky_card_{scolor}_{key_prefix}{sid}"
        with st.container(key=card_key):
            st.markdown(
                f"<div class='otr-sticky-autosave-top'>{_html_mod.escape(sn['updated_at'][5:16])}</div>",
                unsafe_allow_html=True,
            )
            hdr_ctx = (
                st.container(key=f"otr_mob_sticky_hdr_{sid}")
                if mobile_mode
                else st.container()
            )
            with hdr_ctx:
                sc_top1, sc_top2, sc_top3, sc_top4 = st.columns([1.65, 0.7, 0.7, 0.7], vertical_alignment="center")
                with sc_top1:
                    picked_color = st.selectbox(
                        "색상",
                        _STICKY_COLOR_KEYS,
                        index=_STICKY_COLOR_KEYS.index(scolor),
                        format_func=lambda k: _STICKY_COLOR_LABELS[k],
                        key=f"{key_prefix}sticky_color_{sid}",
                        label_visibility="collapsed",
                    )
                    if picked_color != scolor:
                        db.update_memo(crypto, sid, color=picked_color)
                        sync_usage_to_vault_silently(f"update sticky color #{sid}")
                        st.rerun()
                with sc_top2:
                    if st.button(
                        "",
                        icon=":material/save:",
                        help="즉시 저장 (바깥 클릭 시 자동 저장)",
                        key=f"{key_prefix}sticky_save_btn_{sid}",
                        use_container_width=True,
                    ):
                        cur_txt = _get_sticky_state_text(sid, fallback=sn["content"], key_prefix=key_prefix)
                        if not cur_txt and sn["content"]:
                            cur_txt = sn["content"]
                        db.update_memo(crypto, sid, content=cur_txt)
                        st.session_state[saved_key] = cur_txt
                        st.session_state[f"_sticky_saved_{other_prefix}{sid}"] = cur_txt
                        st.session_state[f"sticky_rev_{sid}"] = int(st.session_state.get(f"sticky_rev_{sid}", 0)) + 1
                        sync_usage_to_vault_silently(f"save sticky memo #{sid}")
                        st.toast("스티커 메모가 저장되었습니다.")
                with sc_top3:
                    if st.button(
                        "",
                        icon=":material/add:",
                        help="새 스티커 추가",
                        key=f"{key_prefix}sticky_add_btn_{sid}",
                        use_container_width=True,
                    ):
                        next_color = _STICKY_COLOR_KEYS[len(sticky_notes) % len(_STICKY_COLOR_KEYS)]
                        db.add_memo(crypto, title="", content="", is_sticky=True, color=next_color, author_role=current_role)
                        sync_usage_to_vault_silently("add sticky memo")
                        st.rerun()
                with sc_top4:
                    if st.button(
                        "",
                        icon=":material/close:",
                        help="스티커 삭제 (마지막 1개는 내용 비우기)",
                        key=f"{key_prefix}sticky_del_btn_{sid}",
                        use_container_width=True,
                    ):
                        if len(sticky_notes) > 1:
                            db.delete_memo(sid)
                            st.session_state.pop(f"_sticky_saved_{sid}", None)
                            st.session_state.pop(f"_sticky_saved_mob_{sid}", None)
                            st.session_state.pop(f"sticky_rev_{sid}", None)
                        else:
                            db.update_memo(crypto, sid, content="")
                            st.session_state[f"_sticky_saved_{sid}"] = ""
                            st.session_state[f"_sticky_saved_mob_{sid}"] = ""
                            st.session_state[f"sticky_rev_{sid}"] = int(st.session_state.get(f"sticky_rev_{sid}", 0)) + 1
                        sync_usage_to_vault_silently(f"delete/clear sticky memo #{sid}")
                        st.rerun()

            render_sticky_rich_editor(
                value=sn["content"],
                key=f"{key_prefix}sticky_rich_{sid}",
                rev=int(st.session_state.get(f"sticky_rev_{sid}", 0)),
                note_id=sid,
                on_change=lambda _sid=sid, _kp=key_prefix: _autosave_sticky_cb(_sid, key_prefix=_kp),
            )


def render_floating_sticky_notes() -> None:
    """화면 우측 빈 여백에 접기 없이 상시 노출되는 윈도우 스티커 메모 도크를 렌더링합니다."""
    with st.container(key="otr_sticky_dock"):
        _render_sticky_cards_body(key_prefix="", mobile_mode=False)


admin_open = bool(st.session_state.get("show_admin_panel", False))

with st.sidebar:
    st.markdown(f"### {APP_NAME}")
    st.caption(f"{company_name} ({stock_code})")

    # 모바일 전용: 상단 헤더 대신 사이드바에 월 API 예산 · 크레딧 확인 · 관리자 버튼 배치 (PC에서는 CSS로 숨김)
    with st.container(key="otr_mob_sidebar_controls"):
        render_budget_gauge(budget_status, compact=True)
        st.link_button(
            "AI Studio 결제·크레딧 확인",
            "https://aistudio.google.com/billing",
            use_container_width=True,
        )
        _mob_admin_lbl = "업무 화면" if admin_open else "관리자"
        if st.button(_mob_admin_lbl, key="otr_mob_sidebar_admin_toggle", use_container_width=True):
            st.session_state["show_admin_panel"] = not admin_open
            st.rerun()
        st.divider()

    st.markdown("**현재 AI 모델 구성**")
    st.caption(f"- Flash: `{flash_model_id}`\n- Pro: `{pro_model_id}`")

    role_label = "관리자 (ADMIN)" if current_role == "admin" else "일반 팀원 (MEMBER)"
    st.info(f"접속 권한: **{role_label}**")

    if secrets.has_github_sync:
        st.caption(f"클라우드 볼트 동기화: 활성 ({db.get_setting('last_vault_sync', '미동기화')})")
    else:
        st.caption("클라우드 볼트: 수동 .enc 백업 모드")

    if st.button("로그아웃", use_container_width=True):
        logout_user(db, reason="사이드바 로그아웃")


# ======================================================================
# 5) 상단 고정 헤더 (OTR 브랜드 · 월 API 예산 · AI Studio 결제/크레딧 · [관리자] 버튼)
# ======================================================================
if render_top_header_with_admin_button(
    company_name,
    stock_code,
    admin_open,
    budget_status=budget_status,
):
    st.session_state["show_admin_panel"] = not admin_open
    st.rerun()


# ======================================================================
# 5-1) 메뉴·하위탭 전환 및 관리자 화면 왕복 시 입력값·선택값 보존 (초기화 버튼으로만 초기화)
# ======================================================================
_PERSIST_WIDGET_KEYS = (
    "tab1_mode",
    "tab1_query_input",
    "tab1_ref_text",
    "tab1_tone",
    "tab1_tag",
    "tab1_preview_toggle",
    "tab1_compact_mode",
    "ov_url_input",
    "ov_tone",
    "ov_tag",
    "fc_url_input",
    "fc_title_edit",
    "fc_media_edit",
    "fc_body_edit",
    "fc_request_edit",
    "pr_article_mode",
    "pr_disc_sel",
    "pr_topic",
    "pr_points",
    "pb_url_input",
    "pb_neg",
    "pb_type",
    "pb_media",
    "pb_pos",
    "pb_auto_strength",
    "pb_selected_item_idx",
    "tab5_db_scope",
    "tab5_db_search_kw",
    "tab5_kw",
    "tab5_ty",
    "tab5_only_watch",
    "tab5_use_dt",
    "tab5_auto_brief_opt",
    "tab5_ai_sum_opt",
    "tab5_upload_mode",
    "tab6_du_title",
    "tab6_du_type",
    "tab6_du_date",
    "tab6_du_media",
    "tab6_du_reporter",
    "tab6_du_owner_team",
    "tab6_du_owner_name",
    "tab6_du_pasted",
    "tab6_du_auto_brief",
    "tab5_mc_query",
    "m_tag",
    "m_tone",
    "m_status",
    "tab5_mc_owner_team",
    "tab5_mc_owner_name",
    "tab5_mc_basic",
    "tab5_mc_pin",
    "tab7_kgc_period",
    "tab7_kgc_start",
    "tab7_kgc_end",
    "tab8_ind_period",
    "tab8_ind_start",
    "tab8_ind_end",
    "tab9_stats_period",
    "tab9_stats_start",
    "tab9_stats_end",
    "tab9_stats_use_ai",
    "tab9_sf_tone",
    "tab9_sf_cat",
    "tab9_new_title",
    "tab9_new_pin",
    "tab9_new_body",
    "tab9_memo_kw",
)


def _sync_persistent_widget_state() -> None:
    """탭·하위 메뉴 이동으로 위젯이 일시 언마운트되어도 마지막 입력·선택 값을 복원합니다."""
    persist = st.session_state.setdefault("_otr_persist", {})
    for _pk in _PERSIST_WIDGET_KEYS:
        if _pk in st.session_state:
            persist[_pk] = st.session_state[_pk]
        elif _pk in persist:
            st.session_state[_pk] = persist[_pk]


def _clear_persisted_keys(*keys: str) -> None:
    """초기화 버튼 클릭 시에만 보존 저장소(_otr_persist)에서 해당 키를 비웁니다."""
    persist = st.session_state.get("_otr_persist")
    if isinstance(persist, dict):
        for _k in keys:
            persist.pop(_k, None)


_sync_persistent_widget_state()


# ======================================================================
# 6) 관리자 패널 (상단 [관리자] 버튼 클릭 시 표시)
# ======================================================================
if st.session_state.get("show_admin_panel", False):
    if render_admin_reauth_gate(
        db,
        secrets,
        purpose_label="가이드라인 수정 · 종목/모델/단가 변경 · 월 하드캡 해제 · 엑셀 내보내기 · 감사로그 · 백업/복원",
        key_prefix="header_admin_panel",
    ):
        # (A) 홍보 가이드라인 편집
        with st.expander("홍보 가이드라인 편집 (금지 표현 · 핵심 메시지 · 대응 기조)", expanded=False):
            gl = db.get_guidelines(crypto)
            with st.form("admin_guidelines_form"):
                gl_forbid = st.text_area("금지 표현 및 차단 프레임", value=gl.get("forbidden_expressions", ""), height="content")
                gl_core = st.text_area("핵심 메시지", value=gl.get("core_messages", ""), height="content")
                gl_stance = st.text_area("언론 대응 기조", value=gl.get("response_stance", ""), height="content")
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

        # (A-2) 작성 가이드 편집 (코멘트 · Q&A · 보도자료 · 기획기사 · 밀어내기)
        with st.expander("작성 가이드 편집 (코멘트 · Q&A · 보도자료 · 기획기사 · 밀어내기)", expanded=False):
            gl_w = db.get_guidelines(crypto)
            with st.form("admin_writing_guides_form"):
                g_comm = st.text_area(
                    "코멘트 작성 가이드 (언론 교열 · GEO 인용 최적화 포함)",
                    value=gl_w.get("guide_comment", DEFAULT_GUIDE_COMMENT),
                    height="content",
                )
                g_qa = st.text_area(
                    "Q&A 작성 가이드",
                    value=gl_w.get("guide_qa", DEFAULT_GUIDE_QA),
                    height="content",
                )
                g_pr = st.text_area(
                    "보도자료 작성 가이드 (포털 SEO · GEO AI 최적화 · 언론 교열 포함)",
                    value=gl_w.get("guide_press_release", DEFAULT_GUIDE_PRESS_RELEASE),
                    height="content",
                )
                g_fa = st.text_area(
                    "기획기사(기획자료) 작성 가이드 (심층 기획 · 포털 SEO · GEO · 언론 교열 포함)",
                    value=gl_w.get("guide_feature_article", DEFAULT_GUIDE_FEATURE_ARTICLE),
                    height="content",
                )
                g_pb = st.text_area(
                    "밀어내기 자료 작성 가이드 (포털 SEO · GEO · 언론 교열 · 위기 안전가드 포함)",
                    value=gl_w.get("guide_pushback", DEFAULT_GUIDE_PUSHBACK),
                    height="content",
                )
                wg_c1, wg_c2 = st.columns([2, 1])
                with wg_c1:
                    wg_save = st.form_submit_button("작성 가이드 암호화 저장", type="primary", use_container_width=True)
                with wg_c2:
                    wg_reset = st.form_submit_button("기본 가이드로 복원", use_container_width=True)

            if wg_save:
                db.save_guidelines(
                    crypto,
                    {
                        "guide_comment": g_comm.strip(),
                        "guide_qa": g_qa.strip(),
                        "guide_press_release": g_pr.strip(),
                        "guide_feature_article": g_fa.strip(),
                        "guide_pushback": g_pb.strip(),
                    },
                    updated_by="admin",
                )
                db.log_audit(
                    event_type="WRITING_GUIDES_UPDATED",
                    actor_role="admin",
                    success=True,
                    detail="관리자가 코멘트·Q&A·보도자료·기획기사·밀어내기 작성 가이드 수정 및 암호화 저장",
                )
                sync_vault_after_mutation("update writing guides")
                st.success("작성 가이드 5종이 암호화 저장되었습니다. 다음 생성부터 즉시 적용됩니다.")
            elif wg_reset:
                db.save_guidelines(
                    crypto,
                    {
                        "guide_comment": DEFAULT_GUIDE_COMMENT,
                        "guide_qa": DEFAULT_GUIDE_QA,
                        "guide_press_release": DEFAULT_GUIDE_PRESS_RELEASE,
                        "guide_feature_article": DEFAULT_GUIDE_FEATURE_ARTICLE,
                        "guide_pushback": DEFAULT_GUIDE_PUSHBACK,
                    },
                    updated_by="admin",
                )
                sync_vault_after_mutation("reset writing guides to defaults")
                st.info("기본 작성 가이드 5종으로 복원되었습니다.")
                st.rerun()

        # (B) 대상 기업 · 모델 · 단가 · 월 예산·하드캡 제어
        with st.expander("대상 기업 · Flash/Pro 모델 · 토큰 단가 · 월 예산·하드캡 제어", expanded=False):
            settings = db.get_all_settings()
            with st.form("admin_model_company_form"):
                mc1, mc2 = st.columns(2)
                with mc1:
                    new_company = st.text_input("대상 기업명", value=settings.get("company_name", DEFAULT_COMPANY_NAME))
                with mc2:
                    new_stock = st.text_input("종목코드 (6자리)", value=settings.get("stock_code", DEFAULT_STOCK_CODE))

                mm1, mm2 = st.columns(2)
                with mm1:
                    new_flash = st.text_input("Flash 모델 ID (질의분석·요약·스터디)", value=settings.get("flash_model", DEFAULT_FLASH_MODEL))
                with mm2:
                    new_pro = st.text_input("Pro 모델 ID (코멘트·보도자료·밀어내기·브리핑)", value=settings.get("pro_model", DEFAULT_PRO_MODEL))

                st.caption(
                    "100만(1M) 토큰당 공식 단가 (USD) — 권장: "
                    f"Flash `{DEFAULT_FLASH_MODEL}` (${DEFAULT_PRICING['flash']['input_per_1m']:.2f} / ${DEFAULT_PRICING['flash']['output_per_1m']:.2f}), "
                    f"Pro `{DEFAULT_PRO_MODEL}` (${DEFAULT_PRICING['pro']['input_per_1m']:.2f} / ${DEFAULT_PRICING['pro']['output_per_1m']:.2f})"
                )
                p1, p2, p3, p4 = st.columns(4)
                with p1:
                    f_in = st.number_input(
                        "Flash 입력($)",
                        min_value=0.0,
                        value=float(settings.get("flash_input_price", str(DEFAULT_PRICING["flash"]["input_per_1m"]))),
                        step=0.05,
                        format="%.2f",
                    )
                with p2:
                    f_out = st.number_input(
                        "Flash 출력($)",
                        min_value=0.0,
                        value=float(settings.get("flash_output_price", str(DEFAULT_PRICING["flash"]["output_per_1m"]))),
                        step=0.10,
                        format="%.2f",
                    )
                with p3:
                    p_in = st.number_input(
                        "Pro 입력($)",
                        min_value=0.0,
                        value=float(settings.get("pro_input_price", str(DEFAULT_PRICING["pro"]["input_per_1m"]))),
                        step=0.10,
                        format="%.2f",
                    )
                with p4:
                    p_out = st.number_input(
                        "Pro 출력($)",
                        min_value=0.0,
                        value=float(settings.get("pro_output_price", str(DEFAULT_PRICING["pro"]["output_per_1m"]))),
                        step=0.25,
                        format="%.2f",
                    )

                sc_b1, sc_b2 = st.columns([2, 1])
                with sc_b1:
                    save_cfg = st.form_submit_button("기업·모델·단가 설정 저장", type="primary", use_container_width=True)
                with sc_b2:
                    apply_rec = st.form_submit_button("공식 권장 모델·단가 적용", use_container_width=True)

            if apply_rec:
                db.set_setting("flash_model", DEFAULT_FLASH_MODEL)
                db.set_setting("pro_model", DEFAULT_PRO_MODEL)
                db.set_setting("flash_input_price", str(DEFAULT_PRICING["flash"]["input_per_1m"]))
                db.set_setting("flash_output_price", str(DEFAULT_PRICING["flash"]["output_per_1m"]))
                db.set_setting("pro_input_price", str(DEFAULT_PRICING["pro"]["input_per_1m"]))
                db.set_setting("pro_output_price", str(DEFAULT_PRICING["pro"]["output_per_1m"]))
                db.set_setting("pricing_migrated_202612", "1")
                db.log_audit(
                    event_type="SETTINGS_UPDATED",
                    actor_role="admin",
                    success=True,
                    detail=f"공식 권장 모델·단가 자동 적용 (Flash={DEFAULT_FLASH_MODEL}, Pro={DEFAULT_PRO_MODEL})",
                )
                sync_vault_after_mutation("apply official recommended model and pricing")
                st.success(f"공식 권장 모델({DEFAULT_FLASH_MODEL} / {DEFAULT_PRO_MODEL})과 단가가 적용되었습니다.")
                st.rerun()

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
                    st.success("대상 종목이 변경되었습니다. 새 종목의 전체 기간 공시·재무 구축을 진행합니다.")
                else:
                    st.success("모델 및 단가 설정이 저장되었습니다.")
                st.rerun()

            _fx_auto, _fx_src = get_usd_krw(db)
            st.caption(f"실시간 환율 자동 적용: 1달러 = {_fx_auto:,.2f}원 (출처: {_fx_src}) · 6시간마다 자동 갱신")
            _w_grant_day = int(getattr(budget_status, "wallet_grant_day", 18) or 18)
            _w_grant_usd = float(getattr(budget_status, "wallet_monthly_grant_usd", 40.0) or 40.0)
            _w_grant_krw = int(round(_w_grant_usd * float(_fx_auto) / 100.0) * 100)
            _w_next_dt = str(getattr(budget_status, "wallet_next_grant_date", "") or "-")
            _w_anchor = str(getattr(budget_status, "wallet_anchor_at", "") or "")
            st.caption(
                f"누적 지갑 모드 · 매월 {_w_grant_day}일 +${_w_grant_usd:.2f}(약 {_w_grant_krw:,}원) 자동 충전 · "
                f"다음 충전일: {_w_next_dt} · 기준 시각({_w_anchor[:16]}) 이후 사용 ${budget_status.used_usd:.4f}"
            )
            st.markdown("##### 구글 크레딧 잔액으로 한 번에 맞추기 (권장)")
            st.caption("구글 화면에 보이는 '사용 가능 크레딧' 합계(원)만 입력하면 누적 잔액·하드캡이 즉시 맞춰지고 매월 18일 자동 충전이 이어집니다.")
            with st.form("admin_one_click_credit"):
                oc_krw = st.number_input(
                    "구글 사용 가능 크레딧 합계 (원) = AI Studio 크레딧 잔액 + GCP 사용 가능 크레딧",
                    min_value=0,
                    max_value=5000000,
                    value=max(0, min(5000000, int(round(float(budget_status.remaining_usd) * float(_fx_auto) / 100.0) * 100))),
                    step=100,
                )
                oc_apply = st.form_submit_button("월 예산·하드캡·잔여액 한 번에 맞추기", type="primary", use_container_width=True)
            if oc_apply:
                _oc_rem_usd = float(oc_krw) / max(1.0, float(_fx_auto))
                _res_w = cost_tracker.sync_wallet_balance_usd(
                    _oc_rem_usd,
                    actor_role="admin",
                    note=f"{int(oc_krw):,}원",
                )
                sync_vault_after_mutation("wallet balance sync")
                st.success(
                    f"누적 지갑 잔액을 {int(oc_krw):,}원(약 ${_res_w['balance_usd']:.2f})으로 맞췄습니다. "
                    f"안전 하드캡 ${_res_w['hard_cap_usd']:.2f}, 다음 자동 충전일 {_res_w['next_grant_date']}입니다."
                )
                st.rerun()

            st.markdown("##### 매월 자동 충전 규칙 (구글 울트라 지급일 연동)")
            with st.form("admin_wallet_schedule_form"):
                ws1, ws2 = st.columns(2)
                with ws1:
                    ws_day = st.number_input(
                        "매월 자동 충전일 (1~28일)",
                        min_value=1,
                        max_value=28,
                        value=_w_grant_day,
                        step=1,
                    )
                with ws2:
                    ws_usd = st.number_input(
                        "매월 자동 충전 금액 (USD)",
                        min_value=0.0,
                        max_value=1000.0,
                        value=max(0.0, min(1000.0, float(round(_w_grant_usd, 2)))),
                        step=5.0,
                        format="%.2f",
                    )
                ws_apply = st.form_submit_button("자동 충전 규칙 저장", use_container_width=True)
            if ws_apply:
                _ng_d, _ng_u = cost_tracker.set_wallet_schedule(int(ws_day), float(ws_usd), actor_role="admin")
                sync_vault_after_mutation("update wallet schedule")
                st.success(f"매월 {_ng_d}일 +${_ng_u:.2f} 자동 충전 규칙을 저장했습니다.")
                st.rerun()

            st.markdown("##### 월 API 예산 · 하드캡 설정 (고급: 예산을 직접 지정)")
            with st.form("admin_budget_limits_form"):
                bl1, bl2, bl3 = st.columns([1.2, 1.2, 1.0])
                with bl1:
                    bl_unit_krw = st.number_input(
                        "월 예산 (원)",
                        min_value=1000,
                        max_value=5000000,
                        value=max(1000, min(5000000, int(round(float(budget_status.budget_usd) * float(_fx_auto) / 100.0) * 100))),
                        step=1000,
                    )
                with bl2:
                    bl_fx = st.number_input("적용 환율 (원 / $1) · 자동 조회값", min_value=900.0, max_value=2200.0, value=max(900.0, min(2200.0, float(round(_fx_auto, 2)))), step=1.0, format="%.2f")
                with bl3:
                    st.caption(f"현재 예산 ${budget_status.budget_usd:.2f}\n하드캡 ${budget_status.hard_cap_usd:.2f}")
                bl_apply = st.form_submit_button("월 예산 적용 (하드캡은 예산의 95%)", use_container_width=True)
            if bl_apply:
                new_budget_usd = float(bl_unit_krw) / max(1.0, float(bl_fx))
                nb, nc = cost_tracker.set_budget_limits(new_budget_usd, actor_role="admin")
                sync_vault_after_mutation("update monthly budget limits")
                st.success(f"월 API 예산을 ${nb:.2f}, 하드캡을 ${nc:.2f}로 변경했습니다.")
                st.rerun()

            st.markdown("##### DART 공시 원문 전문 구축")
            import dart_fulltext as _dft_mod

            _all_disc_rows = db.list_disclosures_since(stock_code, "19000101", limit=200000)
            _cov = _dft_mod.coverage_summary(_all_disc_rows)

            def _fmt_d8(v: str) -> str:
                return f"{v[:4]}-{v[4:6]}-{v[6:8]}" if len(v) == 8 else (v or "-")

            st.caption(
                f"공시 {_cov['total']:,}건 중 원문 전문 보관 {_cov['stored']:,}건 "
                f"({(_cov['stored'] / _cov['total'] * 100.0) if _cov['total'] else 0.0:.1f}%) · "
                f"보관 범위 {_fmt_d8(_cov['oldest'])} ~ {_fmt_d8(_cov['newest'])} · "
                f"미수집 {_cov['pending']:,}건 · DART 원문 없음 {_cov['unavailable']:,}건 · "
                "GitHub Actions가 3시간마다 자동으로 이어받습니다."
            )
            if st.button("지금 30건 이어받기 (DART API)", key="admin_ft_backfill", use_container_width=True, disabled=not bool(secrets.dart_api_key)):
                _ft_prog = st.progress(0.0)

                def _ft_cb(i: int, total: int, nm: str) -> None:
                    _ft_prog.progress(min(1.0, i / max(1, total)), text=f"{i}/{total} {nm[:30]}")

                _ft_res = _dft_mod.backfill(
                    dart_client,
                    _all_disc_rows,
                    max_docs=30,
                    time_budget_sec=240.0,
                    progress_cb=_ft_cb,
                )
                st.success(
                    f"신규 {_ft_res['saved']}건 저장 · 실패 {_ft_res['failed']}건 · 남은 공시 {_ft_res['remaining']:,}건 "
                    "(앱 서버 저장분은 재시작 시 사라질 수 있으며, 영구 보관은 GitHub Actions 수집분이 담당합니다.)"
                )

            st.markdown("##### Google AI Studio 크레딧 잔액 동기화(보정)")
            tracked_used_val = float(getattr(budget_status, "tracked_used_usd", budget_status.used_usd))
            ext_offset_val = float(getattr(budget_status, "external_offset_usd", 0.0))
            last_cal_val = str(getattr(budget_status, "last_calibrated_at", "") or "")
            st.caption(
                f"당월 OTR 추적 사용액: ${tracked_used_val:.4f} · "
                f"보정 오프셋: ${ext_offset_val:+.4f} · "
                f"반영 잔여액: ${budget_status.remaining_usd:.3f} / ${budget_status.budget_usd:.2f}"
                + (f" (마지막 보정: {last_cal_val})" if last_cal_val else "")
            )
            st.link_button(
                "AI Studio 결제 화면 열기",
                "https://aistudio.google.com/billing",
                use_container_width=True,
            )
            cal_unit = st.radio(
                "입력 통화",
                ["USD ($)", "KRW (원)"],
                horizontal=True,
                key="admin_cal_unit",
            )
            with st.form("admin_credit_calibration_form"):
                if cal_unit == "USD ($)":
                    _cal_max_usd = max(1.0, round(float(budget_status.budget_usd) + 0.01, 2))
                    _cal_val_usd = max(0.0, min(_cal_max_usd, round(float(budget_status.remaining_usd), 2)))
                    cal_usd_val = st.number_input(
                        "Google AI Studio 실제 잔여 크레딧 (USD)",
                        min_value=0.0,
                        max_value=_cal_max_usd,
                        value=_cal_val_usd,
                        step=0.10,
                        format="%.2f",
                    )
                    cal_krw_val = None
                    cal_fx = float(_fx_auto)
                else:
                    cc1, cc2 = st.columns(2)
                    with cc1:
                        cal_krw_val = st.number_input(
                            "Google AI Studio 실제 잔여 크레딧 (원)",
                            min_value=0,
                            max_value=5000000,
                            value=max(0, min(5000000, int(round(float(budget_status.remaining_usd) * float(_fx_auto))))),
                            step=100,
                        )
                    with cc2:
                        cal_fx = st.number_input(
                            "적용 환율 (원 / $1)",
                            min_value=900.0,
                            max_value=2200.0,
                            value=max(900.0, min(2200.0, float(round(_fx_auto, 2)))),
                            step=1.0,
                            format="%.2f",
                        )
                    cal_usd_val = None
                cb1, cb2 = st.columns([2, 1])
                with cb1:
                    cal_apply = st.form_submit_button("크레딧 잔액 맞추기", type="primary", use_container_width=True)
                with cb2:
                    cal_reset = st.form_submit_button("보정 초기화", use_container_width=True)

            if cal_apply:
                target_rem_usd = (
                    float(cal_usd_val)
                    if cal_unit == "USD ($)" and cal_usd_val is not None
                    else min(float(budget_status.budget_usd), float(cal_krw_val or 0) / max(1.0, float(cal_fx)))
                )
                note_str = f"{int(cal_krw_val):,}원 (환율 {int(cal_fx)}원)" if cal_unit == "KRW (원)" else f"${target_rem_usd:.2f}"
                res_cal = cost_tracker.sync_actual_remaining_usd(
                    target_rem_usd,
                    actor_role="admin",
                    note=note_str,
                )
                sync_vault_after_mutation("calibrate credit balance")
                st.success(
                    f"OTR 잔여 크레딧을 ${res_cal['remaining_usd']:.3f}로 동기화했습니다. "
                    f"(추적 ${res_cal['tracked_used_usd']:.4f} + 보정 ${res_cal['offset_usd']:+.4f})"
                )
                st.rerun()
            if cal_reset:
                cost_tracker.reset_credit_offset(actor_role="admin")
                sync_vault_after_mutation("reset credit balance calibration")
                st.info("크레딧 잔액 수동 보정이 초기화되었습니다.")
                st.rerun()

            st.markdown(f"##### ${budget_status.hard_cap_usd:.2f} 월 하드캡 잠금 제어")
            hc1, hc2 = st.columns(2)
            with hc1:
                if st.button("하드캡 24시간 한시 해제", use_container_width=True, key="admin_unlock_hc"):
                    until_str = cost_tracker.activate_admin_override(hours=24, actor_role="admin")
                    st.warning(f"하드캡이 {until_str} KST까지 한시 해제되었습니다.")
                    st.rerun()
            with hc2:
                if st.button("하드캡 즉시 재잠금", use_container_width=True, key="admin_relock_hc"):
                    cost_tracker.revoke_admin_override(actor_role="admin")
                    st.info("하드캡 자동 차단 정책이 다시 활성화되었습니다.")
                    st.rerun()

            if budget_status.by_model:
                st.markdown("##### 모델별 월간 토큰 사용 내역")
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
                st.markdown(f"##### 최근 API 호출 로그 (최대 {MAX_PAGE_SIZE}건)")
                st.dataframe(pd.DataFrame(recent_usage), use_container_width=True, hide_index=True)

        # (C) 전체 데이터 엑셀(.xlsx) 내보내기
        with st.expander("전체 데이터 엑셀(.xlsx) 내보내기", expanded=False):
            if st.button("엑셀 파일 생성 준비", use_container_width=True, key="admin_prep_xlsx"):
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
                    "OTR 통합 엑셀(.xlsx) 다운로드",
                    data=st.session_state["_admin_xlsx_bytes"],
                    file_name=f"OTR_{stock_code}_{date.today().strftime('%Y%m%d')}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                )

        # (D) 암호화 백업/복원 & GitHub Private 볼트 동기화
        with st.expander("암호화 백업/복원 (.enc) 및 GitHub 비공개 저장소 동기화", expanded=False):
            if secrets.has_github_sync:
                gh1, gh2 = st.columns(2)
                with gh1:
                    if st.button("GitHub 볼트 즉시 백업 (Push)", use_container_width=True, key="admin_gh_push"):
                        r = vault_sync.push_to_github("manual admin vault push")
                        db.log_audit(
                            event_type="VAULT_GITHUB_PUSH",
                            actor_role="admin",
                            success=r.ok,
                            detail=r.message,
                        )
                        (st.success if r.ok else st.error)(r.message)
                with gh2:
                    if st.button("GitHub 볼트 불러오기 (Pull)", use_container_width=True, key="admin_gh_pull"):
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
                    "별도의 비공개(Private) 백업 전용 저장소(예: `kxxndah-ee/OTR-vault`)를 만든 뒤 "
                    "`GITHUB_TOKEN`과 `GITHUB_REPO`를 Secrets에 추가하면 암호화 볼트가 자동 동기화됩니다."
                )

            st.markdown("##### 원클릭 로컬 암호화 백업/복원 (.enc)")
            enc_bytes = vault_sync.create_encrypted_backup_bytes()
            if st.download_button(
                "암호화 백업 파일(.enc) 다운로드",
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
                if st.button("선택한 .enc 파일로 아카이브·가이드라인 복원", use_container_width=True, key="admin_restore_enc"):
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

        # (E) 보안 감사 로그
        with st.expander("보안 감사 로그 (로그인·관리자 작업·내보내기·삭제 이력)", expanded=False):
            audit_page = st.number_input("감사 로그 페이지 (최대 30건/쪽)", min_value=1, value=1, step=1, key="admin_audit_page")
            audit_rows, audit_total = db.list_audit_logs(page=int(audit_page), page_size=MAX_PAGE_SIZE)
            st.caption(f"전체 감사 로그: {audit_total}건")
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

    st.stop()


# ======================================================================
# 7) 메인 홍보 업무 10개 탭 (PC · 모바일 공통, 이모지 전면 미사용)
# ======================================================================
try:
    _qp_doc = st.query_params.get("view_doc")
    _qp_comm = st.query_params.get("view_comment")
    if _qp_doc:
        try:
            del st.query_params["view_doc"]
        except Exception:
            pass
        try:
            _qp_rd = db.get_reference_doc(crypto, int(str(_qp_doc)))
            if _qp_rd:
                open_ref_doc_dialog(_qp_rd)
        except Exception:
            pass
    elif _qp_comm:
        try:
            del st.query_params["view_comment"]
        except Exception:
            pass
        try:
            _qp_cid = int(str(_qp_comm))
            _qp_item = next(
                (it for it in get_session_decrypted_archives() if int(it.get("id", 0)) == _qp_cid),
                None,
            )
            if _qp_item:
                if str(_qp_item.get("query") or "").startswith("[팩트체크]"):
                    open_factcheck_view_dialog(_qp_item)
                else:
                    open_comment_view_dialog(_qp_item)
        except Exception:
            pass
except Exception:
    pass

with st.container(key="otr_main_tabs"):
    (
        tab_comment,
        tab_factcheck,
        tab_press,
        tab_search,
        tab_db,
        tab_kgc,
        tab_industry,
        tab_stats,
        tab_memo,
        tab_sticky,
    ) = st.tabs(
        [
            "1. 코멘트",
            "2. 팩트체크",
            "3. 기사작성",
            "4. 데이터 검색",
            "5. 업로드",
            "6. KGC",
            "7. 업계",
            "8. 통계",
            "9. 메모",
            "10. 스티커",
        ]
    )


# ======================================================================
# [탭 1] 코멘트
# ======================================================================
with tab_comment:
    if budget_status.is_hard_capped:
        st.error(
            f"[하드캡 잠금] 월 누적 API 추정액(${budget_status.used_usd:.4f})이 ${budget_status.hard_cap_usd:.2f}에 도달해 AI 생성이 자동 잠금되었습니다. "
            "기존 아카이브 검색은 계속 이용 가능하며, 잠금 해제는 상단 [관리자] 버튼에서 가능합니다."
        )

    def _reset_tab1_comment() -> None:
        if st.session_state.get("tab1_mode", "질의응답") == "질의응답":
            _clear_persisted_keys(
                "tab1_query_input",
                "tab1_ref_text",
                "tab1_tone",
                "tab1_tag",
                "tab1_preview_toggle",
                "tab1_compact_mode",
            )
            st.session_state["tab1_query_input"] = ""
            st.session_state["tab1_ref_text"] = ""
            st.session_state["tab1_ref_files"] = []
            st.session_state["tab1_ref_uploader_nonce"] = int(st.session_state.get("tab1_ref_uploader_nonce", 0)) + 1
            st.session_state["tab1_tone"] = "부정" if "부정" in TONE_OPTIONS else TONE_OPTIONS[0]
            st.session_state["tab1_tag"] = ISSUE_TAGS[0]
            st.session_state["tab1_preview_toggle"] = False
            st.session_state["tab1_compact_mode"] = False
            st.session_state.pop("tab1_last_generation", None)
            st.session_state.pop("tab1_ref_warnings", None)
        else:
            _clear_persisted_keys("ov_url_input", "ov_tone", "ov_tag")
            st.session_state["ov_url_input"] = ""
            st.session_state["ov_attached_files"] = []
            st.session_state["ov_uploader_nonce"] = int(st.session_state.get("ov_uploader_nonce", 0)) + 1
            st.session_state["ov_tone"] = "부정" if "부정" in TONE_OPTIONS else TONE_OPTIONS[0]
            st.session_state["ov_tag"] = ISSUE_TAGS[0]
            st.session_state.pop("last_onevoice_result", None)
            st.session_state.pop("ov_attach_warnings", None)

    tab1_mode = st.radio(
        "코멘트 유형",
        ["질의응답", "원보이스"],
        horizontal=True,
        key="tab1_mode",
        label_visibility="collapsed",
    )

    if tab1_mode == "질의응답":
        query_text = st.text_area(
            "질의",
            placeholder="질의",
            height=192,
            key="tab1_query_input",
            label_visibility="collapsed",
        )

        tab1_ref_text = st.text_area(
            "참고자료",
            placeholder="참고자료",
            height=144,
            key="tab1_ref_text",
            label_visibility="collapsed",
        )

        _t1_up_nonce = int(st.session_state.get("tab1_ref_uploader_nonce", 0))
        _t1_rep_nonce = int(st.session_state.get("tab1_ref_replace_nonce", 0))
        _t1_ref_list = list(st.session_state.get("tab1_ref_files") or [])

        if _t1_ref_list:
            tab1_ref_replaced = None
            with st.container(key="tab1_ref_file_bar"):
                t1f_up, t1f_name, t1f_del = st.columns([0.68, 4.38, 0.44], vertical_alignment="center")
                with t1f_up:
                    with st.container(key="tab1_ref_file_btn"):
                        tab1_ref_uploaded = st.file_uploader(
                            "파일",
                            accept_multiple_files=True,
                            key=f"tab1_ref_files_{_t1_up_nonce}",
                            label_visibility="collapsed",
                        )
                with t1f_name:
                    st.markdown(
                        _render_file_bar_rows_html(
                            [
                                (
                                    str(_rf.get("name") or "첨부파일"),
                                    f"{len(str(_rf.get('text') or '').strip()):,}자",
                                )
                                for _rf in _t1_ref_list
                            ]
                        ),
                        unsafe_allow_html=True,
                    )
                with t1f_del:
                    if st.button("", icon=":material/close:", help="파일 삭제", key="tab1_rf_del_all", use_container_width=True):
                        st.session_state["tab1_ref_files"] = []
                        st.rerun()
        else:
            tab1_ref_replaced = None
            with st.container(key="tab1_dropzone_full"):
                tab1_ref_uploaded = st.file_uploader(
                    "파일",
                    accept_multiple_files=True,
                    key=f"tab1_ref_files_{_t1_up_nonce}",
                    label_visibility="collapsed",
                )

        if tab1_ref_uploaded:
            _cur_t1_refs = list(st.session_state.get("tab1_ref_files") or [])
            _t1_warns: list[str] = []
            for _rf in list(tab1_ref_uploaded):
                try:
                    _rf_txt = _extract_upload_text(_rf.name, _rf.getvalue(), "").strip()
                    if _rf_txt:
                        _eidx = next((idx for idx, it in enumerate(_cur_t1_refs) if it.get("name") == _rf.name), None)
                        _entry = {"name": _rf.name, "text": _rf_txt}
                        if _eidx is not None:
                            _cur_t1_refs[_eidx] = _entry
                        else:
                            _cur_t1_refs.append(_entry)
                    else:
                        _t1_warns.append(f"참고 파일({_rf.name})에서 추출할 텍스트가 없습니다.")
                except Exception as _ref_exc:
                    _t1_warns.append(f"참고 파일({_rf.name}) 텍스트 추출 실패: {_ref_exc}")
            st.session_state["tab1_ref_files"] = _cur_t1_refs
            st.session_state["tab1_ref_uploader_nonce"] = _t1_up_nonce + 1
            if _t1_warns:
                st.session_state["tab1_ref_warnings"] = _t1_warns
            st.rerun()

        if tab1_ref_replaced:
            _new_t1_refs: list[dict[str, Any]] = []
            _t1_rwarns: list[str] = []
            for _rf in list(tab1_ref_replaced):
                try:
                    _rf_txt = _extract_upload_text(_rf.name, _rf.getvalue(), "").strip()
                    if _rf_txt:
                        _new_t1_refs.append({"name": _rf.name, "text": _rf_txt})
                    else:
                        _t1_rwarns.append(f"참고 파일({_rf.name})에서 추출할 텍스트가 없습니다.")
                except Exception as _ref_exc:
                    _t1_rwarns.append(f"참고 파일({_rf.name}) 텍스트 추출 실패: {_ref_exc}")
            if _new_t1_refs:
                st.session_state["tab1_ref_files"] = _new_t1_refs
            st.session_state["tab1_ref_replace_nonce"] = _t1_rep_nonce + 1
            if _t1_rwarns:
                st.session_state["tab1_ref_warnings"] = _t1_rwarns
            st.rerun()

        for _tw in st.session_state.pop("tab1_ref_warnings", []) or []:
            st.warning(_tw)

        c_tone, c_tag = st.columns(2)
        with c_tone:
            _t1_tone_idx = TONE_OPTIONS.index("부정") if "부정" in TONE_OPTIONS else 0
            selected_tone = st.selectbox(
                "기사 성향",
                TONE_OPTIONS,
                index=_t1_tone_idx,
                key="tab1_tone",
                label_visibility="collapsed",
            )
        with c_tag:
            selected_tag = st.selectbox(
                "이슈 태그",
                ISSUE_TAGS,
                index=0,
                key="tab1_tag",
                label_visibility="collapsed",
            )

        tab1_extra_ref_parts: list[str] = []
        tab1_ref_labels: list[str] = []
        for _rf in _t1_ref_list:
            _rf_name = str(_rf.get("name") or "참고파일")
            _rf_txt = str(_rf.get("text") or "").strip()
            if _rf_txt:
                tab1_extra_ref_parts.append(f"[첨부 파일: {_rf_name}]\n{_rf_txt[:9000]}")
                tab1_ref_labels.append(f"{_rf_name} ({len(_rf_txt):,}자)")
        if tab1_ref_text.strip():
            _direct_ref = tab1_ref_text.strip()
            tab1_extra_ref_parts.append(f"[직접 입력 참고자료]\n{_direct_ref[:6000]}")
            tab1_ref_labels.append(f"직접 입력 ({len(_direct_ref):,}자)")

        tab1_extra_ref_block = "\n\n".join(tab1_extra_ref_parts)[:12_000]

        inj_hits = detect_prompt_injection(query_text + "\n" + tab1_extra_ref_block)
        if inj_hits:
            st.warning(
                f"[보안 안내] 질의문에 시스템 지침 우회·데이터 추출 의심 패턴({', '.join(inj_hits)})이 감지되었습니다. "
                "OTR 보안 가드레일이 해당 지시를 차단하고 순수 언론 대응만 처리합니다."
            )

        col_match_btn, col_preview_tgl = st.columns([1.2, 1.3])
        with col_match_btn:
            manual_match_clicked = st.button(
                "코멘트 검색",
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
                st.markdown("#### AI 호출 전 발견된 유사 기존 답변 (토큰 0 소모)")
                st.caption("이미 적합한 공식 답변이 있다면 새 AI 호출 없이 바로 복사해 활용하세요.")
                for idx, m in enumerate(similar_matches, start=1):
                    item = m.item
                    status_tag = "[공식 확정]" if item["status"] == "팀 공식 확정" else "[검토 초안]"
                    pin_tag = "[고정] " if item["is_pinned"] else ""
                    kw_str = ", ".join(m.matched_keywords)
                    exp_title = (
                        f"{pin_tag}{status_tag} [{item['issue_tag']}] {item['query'][:46]}... "
                        f"({item['updated_at'][:10]} · 일치: {kw_str})"
                    )
                    with st.expander(exp_title, expanded=(idx == 1 and manual_match_clicked)):
                        st.caption(f"질의 원문: {item['query']}")
                        render_comment_card(
                            title="1. 기본형 (기존 저장본)",
                            subtitle=f"조회 {item['view_count']}회 · {item['tone']}",
                            body=item["basic_comment"],
                            variant="match",
                            copy_label="기존 기본형 복사",
                            copy_key=f"prematch_basic_{item['id']}_{idx}",
                        )
                        if item["short_comment"]:
                            render_comment_card(
                                title="2. 축약형 (단신·인용용)",
                                subtitle="따옴표 직접 인용",
                                body=item["short_comment"],
                                variant="short",
                                copy_label="기존 축약형 복사",
                                copy_key=f"prematch_short_{item['id']}_{idx}",
                            )
                        if item["risk_comment"]:
                            render_comment_card(
                                title="3. 리스크 방어형",
                                subtitle="비판·우려 대응",
                                body=item["risk_comment"],
                                variant="risk",
                                copy_label="기존 방어형 복사",
                                copy_key=f"prematch_risk_{item['id']}_{idx}",
                            )
                        if st.button(
                            "이 기존 답변 사용 기록 (조회수 +1)",
                            key=f"prematch_use_{item['id']}_{idx}",
                            use_container_width=True,
                        ):
                            db.increment_archive_view(item["id"])
                            invalidate_session_archive_cache()
                            st.success("기존 답변 재활용이 기록되었습니다.")
            elif manual_match_clicked:
                st.info("답변 아카이브에서 키워드가 일치하는 기존 답변을 찾지 못했습니다. 아래에서 새 코멘트를 생성하세요.")

        compact_context_opt = st.session_state.get("tab1_compact_mode", False)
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
            if tab1_extra_ref_block:
                preview_bundle.formatted_context = (
                    f"### [사용자 직접 첨부 참고자료 (최우선 반영)]\n{tab1_extra_ref_block}\n\n"
                    + preview_bundle.formatted_context
                )
                preview_bundle.estimated_input_tokens += _cost_tracker_mod.estimate_tokens(tab1_extra_ref_block)
                preview_bundle.exceeds_token_warning = preview_bundle.estimated_input_tokens > MAX_INPUT_TOKEN_WARNING
            with st.container(border=True):
                st.markdown(
                    f"**선별 조회 미리보기** — 공시 {len(preview_bundle.disclosures)}건 · "
                    f"사업보고서 주석 {len(preview_bundle.disclosure_notes)}섹션 · "
                    f"재무 {len(preview_bundle.financials)}항목 · 아카이브 {len(preview_bundle.archive_snippets)}건 · "
                    f"참고자료 {len(preview_bundle.reference_snippets)}건"
                    + (f" · 첨부 참고자료 {len(tab1_ref_labels)}건" if tab1_ref_labels else "")
                    + f" · 예상 입력 약 **{preview_bundle.estimated_input_tokens:,} 토큰**"
                )
                st.caption(f"추출 키워드: {', '.join(local_plan.keywords) or '없음'} | 리스크 민감도: {local_plan.risk_sensitivity}")
                if preview_bundle.exceeds_token_warning:
                    st.warning(
                        f"[토큰 경고] 단일 요청 예상 입력({preview_bundle.estimated_input_tokens:,}토큰)이 "
                        f"{MAX_INPUT_TOKEN_WARNING:,}토큰을 초과합니다. 컨텍스트 축소 옵션을 켜서 토큰을 절감하세요."
                    )
                compact_context_opt = st.checkbox(
                    "컨텍스트 축소 모드 (공시 3건·참고 스니펫 압축으로 토큰 절감)",
                    value=compact_context_opt or preview_bundle.exceeds_token_warning,
                    key="tab1_compact_mode",
                )
                with st.expander("선별된 컨텍스트 요약 확인", expanded=False):
                    st.text(preview_bundle.formatted_context)

        generate_disabled = budget_status.is_hard_capped or not bool(query_text.strip() or tab1_extra_ref_block)
        t1_act_l, t1_act_r = st.columns([4.6, 0.85], vertical_alignment="center")
        with t1_act_l:
            tab1_btn_slot = st.empty()
            tab1_gen_clicked = tab1_btn_slot.button(
                "작성",
                type="primary",
                use_container_width=True,
                disabled=generate_disabled,
                key="tab1_generate_btn",
            )
        with t1_act_r:
            st.button(
                "초기화",
                key="tab1_reset_btn",
                use_container_width=True,
                on_click=_reset_tab1_comment,
            )
        if tab1_gen_clicked:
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
                    _render_busy_progress(tab1_btn_slot, "작성", 0)
                    effective_query_text = query_text.strip() or tab1_extra_ref_block[:2000]

                    _render_busy_progress(tab1_btn_slot, "작성", 25)
                    analysis, flash_cost = pr_engine.analyze_query_with_flash(
                        query=effective_query_text,
                        issue_tag=selected_tag,
                        tone=selected_tone,
                        actor_role=current_role,
                    )
                    analysis.keywords = extract_factcheck_keywords(
                        "",
                        effective_query_text,
                        extra_keywords=analysis.keywords,
                        max_keywords=36,
                    )

                    _render_busy_progress(tab1_btn_slot, "작성", 50)
                    ctx_bundle = build_selective_context(
                        db,
                        crypto,
                        stock_code=stock_code,
                        query=effective_query_text,
                        issue_tag=selected_tag,
                        analysis=analysis,
                        decrypted_archives=all_archives,
                        compact_mode=bool(st.session_state.get("tab1_compact_mode", False)),
                        fact_check_mode=True,
                        dart_client=dart_client,
                    )
                    if tab1_extra_ref_block:
                        ctx_bundle.formatted_context = (
                            f"### [사용자 직접 첨부 참고자료 (최우선 반영)]\n{tab1_extra_ref_block}\n\n"
                            + ctx_bundle.formatted_context
                        )
                        ctx_bundle.estimated_input_tokens += _cost_tracker_mod.estimate_tokens(tab1_extra_ref_block)
                        ctx_bundle.exceeds_token_warning = ctx_bundle.estimated_input_tokens > MAX_INPUT_TOKEN_WARNING
                    if ctx_bundle.exceeds_token_warning and not ctx_bundle.compact_mode:
                        ctx_bundle = build_selective_context(
                            db,
                            crypto,
                            stock_code=stock_code,
                            query=effective_query_text,
                            issue_tag=selected_tag,
                            analysis=analysis,
                            decrypted_archives=all_archives,
                            compact_mode=True,
                            fact_check_mode=True,
                            dart_client=dart_client,
                        )
                        if tab1_extra_ref_block:
                            ctx_bundle.formatted_context = (
                                f"### [사용자 직접 첨부 참고자료 (최우선 반영)]\n{tab1_extra_ref_block[:8000]}\n\n"
                                + ctx_bundle.formatted_context
                            )

                    _render_busy_progress(tab1_btn_slot, "작성", 75)
                    guidelines = db.get_guidelines(crypto)
                    gen_result, pro_meta = pr_engine.generate_pr_comments(
                        query=effective_query_text,
                        issue_tag=selected_tag,
                        tone=selected_tone,
                        context_bundle=ctx_bundle,
                        guidelines=guidelines,
                        qa_format_basic=True,
                        actor_role=current_role,
                    )

                    # 생성된 코멘트를 아카이브에 자동 암호화 저장
                    _premise_fc_md = format_checkpoints_text(gen_result.get("premise_factcheck", []))
                    auto_checkpoints_md = format_checkpoints_text(gen_result.get("risk_checkpoints", []))
                    if _premise_fc_md:
                        auto_checkpoints_md = (
                            f"[질의 전제·수치 팩트 검증]\n{_premise_fc_md}"
                            + (f"\n\n{auto_checkpoints_md}" if auto_checkpoints_md else "")
                        )
                    auto_citations_md = format_citations_text(gen_result.get("citations", []))
                    auto_memo = ""
                    saved_query_q = _format_query_as_q_items(effective_query_text)
                    saved_aid = db.add_qa_archive(
                        crypto,
                        query=saved_query_q,
                        issue_tag=selected_tag,
                        tone=selected_tone,
                        status="검토 초안",
                        basic_comment=gen_result.get("basic_comment", ""),
                        short_comment=gen_result.get("short_comment", ""),
                        risk_comment=gen_result.get("risk_comment", ""),
                        checkpoints=auto_checkpoints_md,
                        citations=auto_citations_md,
                        followup_qa="",
                        memo=auto_memo,
                        is_pinned=False,
                        author_role=current_role,
                    )
                    # [5. 데이터 검색 -> 파일 리스트 -> 코멘트] 탭에도 자동 등록
                    _c_ref_title, _c_ref_body = _build_comment_ref_doc_entry(
                        query_text=saved_query_q,
                        issue_tag=selected_tag,
                        tone=selected_tone,
                        basic_comment=gen_result.get("basic_comment", ""),
                        short_comment=gen_result.get("short_comment", ""),
                        risk_comment=gen_result.get("risk_comment", ""),
                        checkpoints=auto_checkpoints_md,
                        citations=auto_citations_md,
                        created_date=today_kst_iso,
                    )
                    db.add_reference_doc(
                        crypto,
                        title=_c_ref_title,
                        doc_type="코멘트",
                        filename=f"comment_archive_{saved_aid}.txt",
                        content=_c_ref_body,
                        uploaded_by=current_role,
                    )
                    _render_busy_progress(tab1_btn_slot, "작성", 100)
                    sync_vault_after_mutation(f"auto-save comment archive #{saved_aid} & file list")

                    st.session_state["tab1_last_generation"] = {
                        "saved_archive_id": saved_aid,
                        "query": effective_query_text,
                        "tone": selected_tone,
                        "issue_tag": selected_tag,
                        "result": gen_result,
                        "meta": pro_meta,
                        "flash_cost": flash_cost,
                        "context_bundle": ctx_bundle,
                        "followup_items": [],
                    }
                    st.session_state["tab1_ext_hist_page"] = 1
                    st.rerun()
                except BudgetHardCapError as exc:
                    st.error(str(exc))
                except Exception as exc:
                    st.error(f"코멘트 생성 중 오류가 발생했습니다: {exc}")

        last_gen = st.session_state.get("tab1_last_generation")
        if last_gen:
            res = last_gen["result"]
            meta = last_gen["meta"]
            saved_aid = last_gen.get("saved_archive_id")
            total_req_cost = float(last_gen.get("flash_cost", 0.0)) + float(meta.get("cost_usd", 0.0))

            st.divider()
            st.markdown("### 생성된 코멘트")
            if saved_aid:
                st.success(f"아카이브(#{saved_aid})에 자동 암호화 저장되었습니다.")
            st.caption(
                f"모델: `{meta.get('model_id')}` · 입력 {meta.get('input_tokens', 0):,} / "
                f"출력 {meta.get('output_tokens', 0):,} 토큰 · 추정 비용 ${total_req_cost:.4f}"
            )

            if res.get("premise_factcheck"):
                render_comment_card(
                    title="질의 전제·수치 팩트 검증",
                    subtitle="기자 질문 속 수치·사실의 공시·DB 사전 대조 결과",
                    body=format_checkpoints_text(res.get("premise_factcheck", [])),
                    variant="match",
                    copy_label="질의 검증 결과 복사",
                    copy_key="gen_premise_fc",
                )

            render_comment_card(
                title="1. 기본형 코멘트",
                subtitle="사실관계·공시·주석 근거 중심 공식 답변",
                body=res.get("basic_comment", ""),
                variant="basic",
                copy_label="기본형 복사",
                copy_key="gen_basic",
            )
            render_comment_card(
                title="2. 축약형 코멘트",
                subtitle="단신·따옴표 직접 인용용 (1~2문장)",
                body=res.get("short_comment", ""),
                variant="short",
                copy_label="축약형 복사",
                copy_key="gen_short",
            )
            render_comment_card(
                title="3. 리스크 방어형 코멘트",
                subtitle="오독 차단·포트폴리오 다각화 및 통제 기조",
                body=res.get("risk_comment", ""),
                variant="risk",
                copy_label="리스크 방어형 복사",
                copy_key="gen_risk",
            )

            checkpoints_md = format_checkpoints_text(res.get("risk_checkpoints", []))
            with st.container(border=True):
                st.markdown("#### 4. 리스크 관리 체크포인트")
                st.markdown(checkpoints_md or "- 특이 체크포인트 없음")

            citations_md = format_citations_text(res.get("citations", []))
            with st.container(border=True):
                st.markdown("#### 5. 인용 근거 및 출처")
                st.markdown(citations_md or "- 인용 가능한 DB 근거 없음 (`[DB 내 근거 없음 - 내부 확인 필요]`)")

            followup_items = last_gen.get("followup_items", [])
            if followup_items:
                st.markdown("#### 예상 후속 질문 Q&A")
                for idx, fq in enumerate(followup_items, start=1):
                    with st.expander(f"Q{idx}. {fq.get('question', '')}", expanded=(idx == 1)):
                        render_comment_card(
                            title=f"권장 답변 A{idx}",
                            subtitle="팩트 기반 후속 대응",
                            body=fq.get("recommended_answer", ""),
                            variant="basic",
                            copy_label=f"후속 답변 A{idx} 복사",
                            copy_key=f"gen_followup_{idx}",
                        )
                        if fq.get("caution"):
                            st.warning(f"주의사항: {fq['caution']}")

            st.markdown("#### 후속 작업")
            if st.button(
                "예상 후속 질문 Q&A 추가 생성",
                use_container_width=True,
                disabled=budget_status.is_hard_capped,
                key="tab1_followup_btn",
            ):
                try:
                    with st.spinner("Pro 모델로 예상 후속 질문과 권장 답변을 작성 중..."):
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
                    if saved_aid:
                        db.update_qa_archive(
                            saved_aid,
                            crypto,
                            query=last_gen["query"],
                            issue_tag=last_gen["issue_tag"],
                            tone=last_gen["tone"],
                            status="검토 초안",
                            basic_comment=res.get("basic_comment", ""),
                            short_comment=res.get("short_comment", ""),
                            risk_comment=res.get("risk_comment", ""),
                            checkpoints=checkpoints_md,
                            citations=citations_md,
                            followup_qa=format_followup_qa_text(fq_items),
                            memo="",
                            is_pinned=False,
                        )
                        sync_vault_after_mutation(f"update archive #{saved_aid} with followup qa")
                    st.toast(f"예상 후속 Q&A {len(fq_items)}건 생성 및 아카이브 자동 반영 완료 (${fq_meta['cost_usd']:.4f})")
                    st.rerun()
                except BudgetHardCapError as exc:
                    st.error(str(exc))
                except Exception as exc:
                    st.error(f"후속 Q&A 생성 실패: {exc}")

            if saved_aid:
                with st.expander(f"자동 저장된 아카이브(#{saved_aid}) 상태·메모 수정", expanded=False):
                    with st.form("tab1_update_archive_meta_form"):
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
                        save_memo = st.text_input("내부 메모")
                        save_ok = st.form_submit_button("상태·메모 업데이트", type="primary", use_container_width=True)

                    if save_ok:
                        db.update_qa_archive(
                            saved_aid,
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
                        )
                        _upsert_comment_ref_doc(
                            saved_aid,
                            query_text=last_gen["query"],
                            issue_tag=save_tag,
                            tone=last_gen["tone"],
                            basic_comment=res.get("basic_comment", ""),
                            short_comment=res.get("short_comment", ""),
                            risk_comment=res.get("risk_comment", ""),
                            checkpoints=checkpoints_md,
                            citations=citations_md,
                            created_date=today_kst_iso,
                            author_role=current_role,
                        )
                        sync_vault_after_mutation(f"update comment meta #{saved_aid}")
                        st.success(f"코멘트(#{saved_aid}) 상태와 메모가 업데이트되었습니다.")


    else:
        _ov_up_nonce = int(st.session_state.get("ov_uploader_nonce", 0))
        _ov_rep_nonce = int(st.session_state.get("ov_replace_nonce", 0))
        _ov_files = list(st.session_state.get("ov_attached_files") or [])

        with st.container(key="tab1_ov_box"):
            ov_left, ov_right, ov_rst = st.columns([3.85, 0.85, 0.75], vertical_alignment="top")
            with ov_left:
                ov_url = st.text_input(
                    "URL",
                    placeholder="URL",
                    key="ov_url_input",
                    label_visibility="collapsed",
                )
                if _ov_files:
                    ov_replaced = None
                    with st.container(key="tab1_ov_file_bar"):
                        ovf_up, ovf_name, ovf_del = st.columns([0.72, 4.18, 0.44], vertical_alignment="center")
                        with ovf_up:
                            with st.container(key="tab1_ov_file_btn"):
                                ov_uploaded = st.file_uploader(
                                    "파일",
                                        accept_multiple_files=True,
                                    key=f"ov_files_{_ov_up_nonce}",
                                    label_visibility="collapsed",
                                )
                        with ovf_name:
                            st.markdown(
                                _render_file_bar_rows_html(
                                    [
                                        (
                                            str(_of.get("name") or "첨부파일"),
                                            f"{len(str(_of.get('text') or '').strip()):,}자",
                                        )
                                        for _of in _ov_files
                                    ]
                                ),
                                unsafe_allow_html=True,
                            )
                        with ovf_del:
                            if st.button("", icon=":material/close:", help="파일 삭제", key="ov_f_del_all", use_container_width=True):
                                st.session_state["ov_attached_files"] = []
                                st.rerun()
                else:
                    ov_replaced = None
                    with st.container(key="tab1_ov_dropzone"):
                        ov_uploaded = st.file_uploader(
                            "파일",
                            accept_multiple_files=True,
                            key=f"ov_files_{_ov_up_nonce}",
                            label_visibility="collapsed",
                        )
            with ov_right:
                with st.container(key="tab1_ov_run_wrap"):
                    ov_btn_slot = st.empty()
                    ov_run_clicked = ov_btn_slot.button(
                        "실행",
                        use_container_width=True,
                        disabled=budget_status.is_hard_capped,
                        key="ov_run_btn",
                    )
            with ov_rst:
                with st.container(key="tab1_ov_rst_wrap"):
                    st.button(
                        "초기화",
                        key="tab1_ov_reset_btn",
                        use_container_width=True,
                        on_click=_reset_tab1_comment,
                    )

        if ov_uploaded:
            _cur_ov = list(st.session_state.get("ov_attached_files") or [])
            _ov_warns: list[str] = []
            for _of in list(ov_uploaded):
                try:
                    _of_txt = _extract_upload_text(_of.name, _of.getvalue(), "").strip()
                    if _of_txt:
                        _eidx = next((idx for idx, it in enumerate(_cur_ov) if it.get("name") == _of.name), None)
                        _entry = {"name": _of.name, "text": _of_txt}
                        if _eidx is not None:
                            _cur_ov[_eidx] = _entry
                        else:
                            _cur_ov.append(_entry)
                    else:
                        _ov_warns.append(f"파일({_of.name})에서 추출할 텍스트가 없습니다.")
                except Exception as _of_exc:
                    _ov_warns.append(f"파일({_of.name}) 텍스트 추출 실패: {_of_exc}")
            st.session_state["ov_attached_files"] = _cur_ov
            st.session_state["ov_uploader_nonce"] = _ov_up_nonce + 1
            if _ov_warns:
                st.session_state["ov_attach_warnings"] = _ov_warns
            st.rerun()

        if ov_replaced:
            _new_ov: list[dict[str, Any]] = []
            _ov_rwarns: list[str] = []
            for _of in list(ov_replaced):
                try:
                    _of_txt = _extract_upload_text(_of.name, _of.getvalue(), "").strip()
                    if _of_txt:
                        _new_ov.append({"name": _of.name, "text": _of_txt})
                    else:
                        _ov_rwarns.append(f"파일({_of.name})에서 추출할 텍스트가 없습니다.")
                except Exception as _of_exc:
                    _ov_rwarns.append(f"파일({_of.name}) 텍스트 추출 실패: {_of_exc}")
            if _new_ov:
                st.session_state["ov_attached_files"] = _new_ov
            st.session_state["ov_replace_nonce"] = _ov_rep_nonce + 1
            if _ov_rwarns:
                st.session_state["ov_attach_warnings"] = _ov_rwarns
            st.rerun()

        for _ow in st.session_state.pop("ov_attach_warnings", []) or []:
            st.warning(_ow)

        ov_c1, ov_c2 = st.columns(2)
        with ov_c1:
            _ov_default_tone_idx = TONE_OPTIONS.index("부정") if "부정" in TONE_OPTIONS else 0
            ov_tone = st.selectbox(
                "기사 성향",
                TONE_OPTIONS,
                index=_ov_default_tone_idx,
                key="ov_tone",
                label_visibility="collapsed",
            )
        with ov_c2:
            ov_tag = st.selectbox(
                "이슈 태그",
                ISSUE_TAGS,
                index=0,
                key="ov_tag",
                label_visibility="collapsed",
            )

        if ov_run_clicked:
            if not secrets.gemini_api_key:
                st.error("GEMINI_API_KEY가 설정되지 않았습니다.")
            elif not ov_url.strip() and not _ov_files:
                st.warning("기사 URL을 입력하거나 분석할 파일을 업로드해 주세요.")
            else:
                try:
                    _render_busy_progress(ov_btn_slot, "실행", 0, secondary=True)
                    ov_parts: list[str] = []
                    ov_title_label = ""
                    if ov_url.strip():
                        _render_busy_progress(ov_btn_slot, "실행", 15, secondary=True)
                        _ov_art = fetch_article_from_url(ov_url.strip())
                        if _ov_art.ok:
                            ov_title_label = _ov_art.title
                            ov_parts.append(
                                f"[기사 제목] {_ov_art.title}\n[기사 링크] {_ov_art.url}\n\n{_ov_art.body[:3500]}"
                            )
                        else:
                            ov_title_label = _ov_art.title or ov_url.strip()
                            ov_parts.append(f"[기사 링크] {ov_url.strip()}\n{_ov_art.body or ''}")

                    ov_file_ref_parts: list[str] = []
                    for _of in _ov_files:
                        _of_n = str(_of.get("name") or "첨부파일")
                        _of_t = str(_of.get("text") or "").strip()
                        if _of_t:
                            if not ov_title_label:
                                ov_title_label = Path(_of_n).stem
                            ov_file_ref_parts.append(f"[첨부 파일: {_of_n}]\n{_of_t[:9000]}")
                    ov_file_block = "\n\n".join(ov_file_ref_parts)[:12_000]
                    if ov_file_block and not ov_parts:
                        ov_parts.append(ov_file_block[:4000])

                    ov_issue_text = "\n\n".join(ov_parts).strip()
                    ov_prompt_query = (
                        f"[원보이스(One-Voice) 이슈 분석 및 공식 입장·예상 Q&A 작성 요청]\n"
                        f"{ov_issue_text}"
                    )

                    _render_busy_progress(ov_btn_slot, "실행", 30, secondary=True)
                    ov_all_archives = get_session_decrypted_archives()
                    ov_analysis, ov_flash_cost = pr_engine.analyze_query_with_flash(
                        query=ov_issue_text[:2500],
                        issue_tag=ov_tag,
                        tone=ov_tone,
                        actor_role=current_role,
                    )
                    ov_analysis.keywords = extract_factcheck_keywords(
                        ov_title_label,
                        ov_issue_text,
                        extra_keywords=ov_analysis.keywords,
                        max_keywords=36,
                    )
                    _render_busy_progress(ov_btn_slot, "실행", 45, secondary=True)
                    ov_ctx = build_selective_context(
                        db,
                        crypto,
                        stock_code=stock_code,
                        query=ov_issue_text[:2500],
                        issue_tag=ov_tag,
                        analysis=ov_analysis,
                        decrypted_archives=ov_all_archives,
                        compact_mode=False,
                        fact_check_mode=True,
                        dart_client=dart_client,
                    )
                    if ov_file_block:
                        ov_ctx.formatted_context = (
                            f"### [사용자 첨부 이슈·참고 파일 (최우선 반영)]\n{ov_file_block}\n\n"
                            + ov_ctx.formatted_context
                        )
                    _render_busy_progress(ov_btn_slot, "실행", 65, secondary=True)
                    ov_guidelines = db.get_guidelines(crypto)
                    ov_res, ov_pro_meta = pr_engine.generate_pr_comments(
                        query=ov_prompt_query,
                        issue_tag=ov_tag,
                        tone=ov_tone,
                        context_bundle=ov_ctx,
                        guidelines=ov_guidelines,
                        actor_role=current_role,
                    )
                    _render_busy_progress(ov_btn_slot, "실행", 85, secondary=True)
                    ov_qa_items, ov_qa_meta = pr_engine.generate_followup_qa(
                        query=ov_issue_text[:2500],
                        issue_tag=ov_tag,
                        tone=ov_tone,
                        basic_comment=ov_res.get("basic_comment", ""),
                        context_bundle=ov_ctx,
                        guidelines=ov_guidelines,
                        actor_role=current_role,
                    )
                    ov_qa_text = format_followup_qa_text(ov_qa_items)
                    _ov_premise_md = format_checkpoints_text(ov_res.get("premise_factcheck", []))
                    ov_chk_md = format_checkpoints_text(ov_res.get("risk_checkpoints", []))
                    if _ov_premise_md:
                        ov_chk_md = (
                            f"[질의·이슈 전제 팩트 검증]\n{_ov_premise_md}"
                            + (f"\n\n{ov_chk_md}" if ov_chk_md else "")
                        )
                    ov_cite_md = format_citations_text(ov_res.get("citations", []))
                    ov_saved_query = f"[원보이스] {ov_title_label or ov_issue_text[:80]}"
                    if ov_issue_text:
                        ov_saved_query = f"[원보이스] {ov_title_label}\n\n{ov_issue_text[:2000]}" if ov_title_label else f"[원보이스] {ov_issue_text[:2000]}"

                    ov_saved_aid = db.add_qa_archive(
                        crypto,
                        query=ov_saved_query,
                        issue_tag=ov_tag,
                        tone=ov_tone,
                        status="검토 초안",
                        basic_comment=ov_res.get("basic_comment", ""),
                        short_comment=ov_res.get("short_comment", ""),
                        risk_comment=ov_res.get("risk_comment", ""),
                        checkpoints=ov_chk_md,
                        citations=ov_cite_md,
                        followup_qa=ov_qa_text,
                        memo="",
                        is_pinned=False,
                        author_role=current_role,
                    )
                    _ov_ref_title, _ov_ref_body = _build_comment_ref_doc_entry(
                        query_text=ov_saved_query,
                        issue_tag=ov_tag,
                        tone=ov_tone,
                        basic_comment=ov_res.get("basic_comment", ""),
                        short_comment=ov_res.get("short_comment", ""),
                        risk_comment=ov_res.get("risk_comment", ""),
                        checkpoints=ov_chk_md,
                        citations=ov_cite_md,
                        created_date=today_kst_iso,
                    )
                    if ov_qa_text:
                        _ov_ref_body += f"\n\n[예상 Q&A]\n{ov_qa_text}"
                    db.add_reference_doc(
                        crypto,
                        title=_ov_ref_title,
                        doc_type="코멘트",
                        filename=f"comment_archive_{ov_saved_aid}.txt",
                        content=_ov_ref_body,
                        uploaded_by=current_role,
                    )
                    sync_vault_after_mutation(f"auto-save onevoice #{ov_saved_aid}")
                    _render_busy_progress(ov_btn_slot, "실행", 100, secondary=True)

                    st.session_state["last_onevoice_result"] = {
                        "saved_archive_id": ov_saved_aid,
                        "title": ov_title_label,
                        "tag": ov_tag,
                        "tone": ov_tone,
                        "result": ov_res,
                        "qa_items": ov_qa_items,
                        "pro_meta": ov_pro_meta,
                        "qa_meta": ov_qa_meta,
                        "flash_cost": ov_flash_cost,
                    }
                    st.session_state["tab1_ext_hist_page"] = 1
                    st.rerun()
                except BudgetHardCapError as exc:
                    st.error(str(exc))
                except Exception as exc:
                    st.error(f"원보이스 이슈 분석 오류: {exc}")

        last_ov = st.session_state.get("last_onevoice_result")
        if last_ov:
            ov_res = last_ov["result"]
            ov_qa_list = last_ov.get("qa_items") or []
            ov_pm = last_ov.get("pro_meta") or {}
            ov_qm = last_ov.get("qa_meta") or {}
            ov_total_usd = (
                float(ov_pm.get("cost_usd", 0.0))
                + float(ov_qm.get("cost_usd", 0.0))
                + float(last_ov.get("flash_cost", 0.0))
            )

            st.divider()
            st.markdown("#### 원보이스")
            st.caption(
                f"성향: {last_ov.get('tone', '-')} · 태그: {last_ov.get('tag', '-')} · "
                f"모델: `{ov_pm.get('model_id', '')}` · 추정 비용 ${ov_total_usd:.4f}"
            )
            if ov_res.get("premise_factcheck"):
                render_comment_card(
                    title="질의·이슈 전제 팩트 검증",
                    subtitle="기사·질의 속 수치·사실의 공시·DB 사전 대조 결과",
                    body=format_checkpoints_text(ov_res.get("premise_factcheck", [])),
                    variant="match",
                    copy_label="전제 검증 결과 복사",
                    copy_key="ov_premise_fc",
                )
            render_comment_card(
                title="공식 원보이스 입장문",
                subtitle="전사 통일 대응 기준안 (온더레코드)",
                body=ov_res.get("basic_comment", ""),
                variant="basic",
                copy_label="원보이스 입장문 복사",
                copy_key="ov_basic_copy",
            )
            if ov_res.get("short_comment"):
                render_comment_card(
                    title="단신·인용용 원보이스",
                    subtitle="핵심 1~2문장 압축안",
                    body=ov_res.get("short_comment", ""),
                    variant="short",
                    copy_label="단신 원보이스 복사",
                    copy_key="ov_short_copy",
                )
            if ov_res.get("risk_comment"):
                render_comment_card(
                    title="리스크 방어 및 주의 표현",
                    subtitle="내부 레드라인 · 쟁점 방어안",
                    body=ov_res.get("risk_comment", ""),
                    variant="risk",
                    copy_label="리스크 방어안 복사",
                    copy_key="ov_risk_copy",
                )
            ov_chk_txt = format_checkpoints_text(ov_res.get("risk_checkpoints", []))
            ov_cite_txt = format_citations_text(ov_res.get("citations", []))
            if ov_chk_txt or ov_cite_txt:
                with st.container(border=True):
                    if ov_chk_txt:
                        st.markdown("**리스크 관리 체크포인트**")
                        st.markdown(ov_chk_txt)
                    if ov_cite_txt:
                        st.markdown("**인용 근거 및 출처**")
                        st.markdown(ov_cite_txt)

            st.divider()
            st.markdown("#### 예상 Q&A")
            if ov_qa_list:
                for q_i, q_item in enumerate(ov_qa_list, start=1):
                    render_comment_card(
                        title=f"Q{q_i}. {q_item.get('question', '')}",
                        subtitle=f"주의: {q_item.get('caution', '')}" if q_item.get("caution") else "원보이스 기준 권장 답변",
                        body=q_item.get("recommended_answer", ""),
                        variant="match",
                        copy_label=f"Q{q_i} 답변 복사",
                        copy_key=f"ov_qa_copy_{q_i}",
                    )
            else:
                st.caption("생성된 예상 Q&A가 없습니다.")

    render_accumulated_history_table(
        get_unified_external_response_items(),
        section_title="외부 대응 리스트",
        mode="unified",
        state_prefix="tab1_ext_hist",
        page_size=10,
    )


def _expand_domain_retrieval_hints(text: str) -> str:
    """현장명·표 데이터만 있는 입력에서도 관련 공시·아카이브가 잘 검색되도록 도메인 검색 힌트를 보강합니다."""
    src = str(text or "")
    hints: list[str] = []
    if any(k in src for k in ("정비사업", "재개발", "재건축", "가로주택", "리모델링", "세대수", "모아타운", "구역")):
        hints.append("도시정비 정비사업 수주 하늘채 모아타운 재개발 재건축 가로주택 리모델링 주택")
    if any(k in src for k in ("하이테크", "반도체", "클린룸", "평택", "수처리", "플랜트")):
        hints.append("하이테크 비주택 반도체 수주 플랜트")
    if any(k in src for k in ("풍력", "신재생", "수소", "친환경", "모듈러", "OSC")):
        hints.append("풍력 친환경 모듈러 OSC 신사업")
    return f"{src[:2500]} {' '.join(hints)}".strip() if hints else src[:2500]


# ======================================================================
# [탭 3] 기사작성 (보도자료 · 기획자료 · 밀어내기)
# ======================================================================
with tab_press:
    if budget_status.is_hard_capped:
        st.error(f"[하드캡 잠금] 월 누적 API 추정액이 ${budget_status.hard_cap_usd:.2f}에 도달해 기사 작성이 잠금되었습니다.")

    def _reset_tab3_press() -> None:
        if st.session_state.get("pr_article_mode", "보도자료") in ("보도자료", "기획자료"):
            _clear_persisted_keys("pr_disc_sel", "pr_topic", "pr_points")
            st.session_state["pr_topic"] = ""
            st.session_state["pr_points"] = ""
            st.session_state["pr_attached_files"] = []
            st.session_state["pr_uploader_nonce"] = int(st.session_state.get("pr_uploader_nonce", 0)) + 1
            st.session_state.pop("pr_disc_sel", None)
            st.session_state.pop("last_press_release", None)
            st.session_state.pop("pr_attach_warnings", None)
            st.session_state.pop("pr_final_staged", None)
        else:
            _clear_persisted_keys(
                "pb_url_input",
                "pb_neg",
                "pb_type",
                "pb_media",
                "pb_pos",
                "pb_auto_strength",
                "pb_selected_item_idx",
            )
            st.session_state["pb_url_input"] = ""
            st.session_state["pb_neg"] = ""
            st.session_state["pb_neg_text"] = ""
            st.session_state["pb_neg_title"] = ""
            st.session_state["pb_neg_url"] = ""
            st.session_state["pb_pos"] = ""
            st.session_state["pb_auto_strength"] = True
            st.session_state["pb_iss_attached_files"] = []
            st.session_state["pb_iss_uploader_nonce"] = int(st.session_state.get("pb_iss_uploader_nonce", 0)) + 1
            st.session_state["pb_ref_files"] = []
            st.session_state["pb_ref_uploader_nonce"] = int(st.session_state.get("pb_ref_uploader_nonce", 0)) + 1
            st.session_state.pop("_pb_pending_neg", None)
            st.session_state.pop("last_pushback_proposals", None)
            st.session_state.pop("last_pushback", None)
            st.session_state.pop("pb_selected_item_idx", None)
            st.session_state.pop("pb_iss_warnings", None)
            st.session_state.pop("pb_ref_warnings", None)
            st.session_state.pop("pb_final_staged", None)

    pr_article_mode = st.radio(
        "기사 유형",
        ["보도자료", "기획자료", "밀어내기"],
        horizontal=True,
        key="pr_article_mode",
        label_visibility="collapsed",
    )

    def _render_final_article_upload_box(*, prefix: str, default_doc_type: str, default_title: str) -> None:
        """보도자료·기획자료·밀어내기 작성 후 사용자가 수정한 최종본 파일을 DB(파일 리스트)에 업로드합니다."""
        st.divider()
        st.markdown("**수정 최종 파일 업로드**")
        _fn_up_nonce = int(st.session_state.get(f"{prefix}_final_up_nonce", 0))
        _fn_rep_nonce = int(st.session_state.get(f"{prefix}_final_rep_nonce", 0))
        _fn_staged = st.session_state.get(f"{prefix}_final_staged")

        _type_opts = ["보도자료", "기획자료", "기타"]
        _def_type_idx = _type_opts.index(default_doc_type) if default_doc_type in _type_opts else 0
        _inferred_title = (
            Path(str(_fn_staged.get("name") or "")).stem
            if isinstance(_fn_staged, dict) and _fn_staged.get("name")
            else default_title
        )

        with st.container(border=True):
            fc_t, fc_ty, fc_m = st.columns([2.2, 0.9, 0.9], vertical_alignment="center")
            with fc_t:
                fn_title = st.text_input(
                    "최종 파일 제목",
                    value=_inferred_title,
                    placeholder="제목",
                    key=f"{prefix}_final_title_{_fn_up_nonce}_{_fn_rep_nonce}",
                    label_visibility="collapsed",
                )
            with fc_ty:
                fn_doc_type = st.selectbox(
                    "분류",
                    _type_opts,
                    index=_def_type_idx,
                    key=f"{prefix}_final_type",
                    label_visibility="collapsed",
                )
            with fc_m:
                fn_media = st.text_input(
                    "배포 매체",
                    placeholder="배포 매체 (선택)",
                    key=f"{prefix}_final_media",
                    label_visibility="collapsed",
                )

            if _fn_staged:
                fn_replaced = None
                with st.container(key=f"tab3_final_file_bar"):
                    fnu_up, fnu_name, fnu_del = st.columns([0.68, 4.38, 0.44], vertical_alignment="center")
                    with fnu_up:
                        with st.container(key="tab3_final_file_btn"):
                            fn_uploaded = st.file_uploader(
                                "파일",
                                accept_multiple_files=True,
                                key=f"{prefix}_final_up_{_fn_up_nonce}",
                                label_visibility="collapsed",
                            )
                    with fnu_name:
                        st.markdown(
                            _render_file_bar_rows_html(
                                [
                                    (
                                        str(_fn_staged.get("name") or "최종파일"),
                                        f"{len(str(_fn_staged.get('text') or '').strip()):,}자",
                                    )
                                ]
                            ),
                            unsafe_allow_html=True,
                        )
                    with fnu_del:
                        if st.button("", icon=":material/close:", help="파일 삭제", key=f"{prefix}_final_del", use_container_width=True):
                            st.session_state.pop(f"{prefix}_final_staged", None)
                            st.rerun()
            else:
                fn_replaced = None
                with st.container(key="tab3_final_dropzone_full"):
                    fn_uploaded = st.file_uploader(
                        "파일",
                        accept_multiple_files=True,
                        key=f"{prefix}_final_up_{_fn_up_nonce}",
                        label_visibility="collapsed",
                    )

            _fn_incoming_raw = fn_replaced or fn_uploaded
            _fn_incoming = (
                _fn_incoming_raw[0]
                if isinstance(_fn_incoming_raw, list) and _fn_incoming_raw
                else (None if isinstance(_fn_incoming_raw, list) else _fn_incoming_raw)
            )
            if _fn_incoming is not None:
                try:
                    _fn_raw_b = _fn_incoming.getvalue()
                    _fn_txt = _extract_upload_text(_fn_incoming.name, _fn_raw_b, fn_doc_type).strip()
                    if not _fn_txt:
                        st.warning(f"파일({_fn_incoming.name})에서 추출할 텍스트가 없습니다.")
                    else:
                        st.session_state[f"{prefix}_final_staged"] = {
                            "name": _fn_incoming.name,
                            "text": _fn_txt,
                            "data": _fn_raw_b,
                            "mime": mimetypes.guess_type(_fn_incoming.name)[0] or "application/octet-stream",
                        }
                        if fn_replaced is not None:
                            st.session_state[f"{prefix}_final_rep_nonce"] = _fn_rep_nonce + 1
                        else:
                            st.session_state[f"{prefix}_final_up_nonce"] = _fn_up_nonce + 1
                        st.rerun()
                except Exception as _fn_exc:
                    st.error(f"최종 파일 텍스트 추출 실패: {_fn_exc}")

            if st.button(
                "최종 파일 DB 저장",
                type="primary",
                use_container_width=True,
                disabled=not bool(_fn_staged),
                key=f"{prefix}_final_save_btn",
            ):
                if isinstance(_fn_staged, dict) and str(_fn_staged.get("text") or "").strip():
                    _save_title = fn_title.strip() or Path(str(_fn_staged["name"])).stem
                    _save_outlet = fn_media.strip() or extract_document_media_outlet(_save_title, str(_fn_staged["name"]))
                    _fn_atts = []
                    if isinstance(_fn_staged.get("data"), (bytes, bytearray)) and len(_fn_staged["data"]) <= _MEMO_ATT_MAX_FILE_BYTES:
                        _fn_atts = [
                            {
                                "name": str(_fn_staged["name"]),
                                "mime": str(_fn_staged.get("mime") or "application/octet-stream"),
                                "size": len(_fn_staged["data"]),
                                "data_b64": base64.b64encode(bytes(_fn_staged["data"])).decode("ascii"),
                            }
                        ]
                    _new_rd_id = db.add_reference_doc(
                        crypto,
                        title=_save_title,
                        doc_type=fn_doc_type,
                        filename=str(_fn_staged["name"]),
                        content=str(_fn_staged["text"]),
                        uploaded_by=current_role,
                        media_outlet=_save_outlet,
                        attachments=_fn_atts or None,
                    )
                    db.log_audit(
                        event_type="FINAL_ARTICLE_UPLOADED",
                        actor_role=current_role,
                        success=True,
                        detail=f"수정 최종 파일 DB 저장(#{_new_rd_id}): [{fn_doc_type}] {_save_title}",
                    )
                    sync_vault_after_mutation(f"upload final article #{_new_rd_id}")
                    st.session_state.pop(f"{prefix}_final_staged", None)
                    st.session_state[f"{prefix}_final_saved_msg"] = (
                        f"수정 최종 파일 '{_save_title}'({fn_doc_type})이 DB 및 파일 리스트에 저장되었습니다."
                    )
                    st.rerun()

            _fn_done_msg = st.session_state.pop(f"{prefix}_final_saved_msg", "")
            if _fn_done_msg:
                st.success(_fn_done_msg)

    if pr_article_mode in ("보도자료", "기획자료"):
        recent_discs_for_pr, _ = db.search_disclosures(stock_code=stock_code, page=1, page_size=15)
        disc_options = ["(공시 미선택 — 아래 입력 내용 중심으로 작성)"] + [
            f"[{d['rcept_dt']}] {d['report_nm']} ({d['rcept_no']})" for d in recent_discs_for_pr
        ]
        pr_selected_disc = st.selectbox(
            "참고할 최근 공시 연결 (선택)",
            disc_options,
            key="pr_disc_sel",
            label_visibility="collapsed",
        )
        pr_topic = st.text_area(
            "초안",
            placeholder="초안",
            height=240,
            key="pr_topic",
            label_visibility="collapsed",
        )

        _pr_up_nonce = int(st.session_state.get("pr_uploader_nonce", 0))
        _pr_rep_nonce = int(st.session_state.get("pr_replace_nonce", 0))
        _pr_attached_list = list(st.session_state.get("pr_attached_files") or [])

        if _pr_attached_list:
            pr_replace_files = None
            with st.container(key="tab2_draft_file_bar"):
                fb_up, fb_name, fb_del = st.columns([0.68, 4.38, 0.44], vertical_alignment="center")
                with fb_up:
                    with st.container(key="tab2_file_btn"):
                        pr_draft_files = st.file_uploader(
                            "파일",
                            accept_multiple_files=True,
                            key=f"pr_draft_files_{_pr_up_nonce}",
                            label_visibility="collapsed",
                        )
                with fb_name:
                    st.markdown(
                        _render_file_bar_rows_html(
                            [
                                (
                                    str(_af.get("name") or "첨부파일"),
                                    f"{len(str(_af.get('text') or '').strip()):,}자",
                                )
                                for _af in _pr_attached_list
                            ]
                        ),
                        unsafe_allow_html=True,
                    )
                with fb_del:
                    if st.button("", icon=":material/close:", help="파일 삭제", key="pr_af_del_all", use_container_width=True):
                        st.session_state["pr_attached_files"] = []
                        st.rerun()
        else:
            pr_replace_files = None
            with st.container(key="tab2_dropzone_full"):
                pr_draft_files = st.file_uploader(
                    "파일",
                    accept_multiple_files=True,
                    key=f"pr_draft_files_{_pr_up_nonce}",
                    label_visibility="collapsed",
                )

        if pr_draft_files:
            _cur_attached = list(st.session_state.get("pr_attached_files") or [])
            _ingest_errors: list[str] = []
            for _pf in list(pr_draft_files):
                try:
                    _pf_txt = _extract_upload_text(_pf.name, _pf.getvalue(), pr_article_mode).strip()
                    if _pf_txt:
                        _existing_idx = next(
                            (idx for idx, item in enumerate(_cur_attached) if item.get("name") == _pf.name),
                            None,
                        )
                        _new_entry = {"name": _pf.name, "text": _pf_txt}
                        if _existing_idx is not None:
                            _cur_attached[_existing_idx] = _new_entry
                        else:
                            _cur_attached.append(_new_entry)
                    else:
                        _ingest_errors.append(f"첨부파일({_pf.name})에서 추출할 텍스트가 없습니다.")
                except Exception as _pf_exc:
                    _ingest_errors.append(f"첨부파일({_pf.name}) 텍스트 추출 실패: {_pf_exc}")
            st.session_state["pr_attached_files"] = _cur_attached
            st.session_state["pr_uploader_nonce"] = _pr_up_nonce + 1
            if _ingest_errors:
                st.session_state["pr_attach_warnings"] = _ingest_errors
            else:
                st.session_state.pop("pr_attach_warnings", None)
            st.rerun()

        if pr_replace_files:
            _new_attached: list[dict[str, Any]] = []
            _rep_errors: list[str] = []
            for _pf in list(pr_replace_files):
                try:
                    _pf_txt = _extract_upload_text(_pf.name, _pf.getvalue(), pr_article_mode).strip()
                    if _pf_txt:
                        _new_attached.append({"name": _pf.name, "text": _pf_txt})
                    else:
                        _rep_errors.append(f"첨부파일({_pf.name})에서 추출할 텍스트가 없습니다.")
                except Exception as _pf_exc:
                    _rep_errors.append(f"첨부파일({_pf.name}) 텍스트 추출 실패: {_pf_exc}")
            if _new_attached:
                st.session_state["pr_attached_files"] = _new_attached
            st.session_state["pr_replace_nonce"] = _pr_rep_nonce + 1
            if _rep_errors:
                st.session_state["pr_attach_warnings"] = _rep_errors
            st.rerun()

        for _aw in st.session_state.pop("pr_attach_warnings", []) or []:
            st.error(_aw)

        pr_file_parts: list[str] = []
        pr_file_labels: list[str] = []
        for _af in _pr_attached_list:
            _af_name = str(_af.get("name") or "첨부파일")
            _af_txt = str(_af.get("text") or "").strip()
            if _af_txt:
                pr_file_parts.append(f"[첨부파일 원문: {_af_name}]\n{_af_txt[:14000]}")
                pr_file_labels.append(f"{_af_name} ({len(_af_txt):,}자)")
        pr_files_block = "\n\n".join(pr_file_parts)[:24_000]

        pr_points = st.text_area(
            "작성 가이드",
            placeholder="작성 가이드",
            height=120,
            key="pr_points",
            label_visibility="collapsed",
        )

        pr_has_input = bool(
            pr_topic.strip()
            or pr_files_block
            or pr_points.strip()
            or (pr_selected_disc != disc_options[0])
        )
        pr_act_l, pr_act_r = st.columns([4.6, 0.85], vertical_alignment="center")
        with pr_act_l:
            pr_btn_slot = st.empty()
            pr_gen_clicked = pr_btn_slot.button(
                "작성",
                type="primary",
                use_container_width=True,
                disabled=budget_status.is_hard_capped or not pr_has_input,
                key="pr_gen_btn",
            )
        with pr_act_r:
            st.button(
                "초기화",
                key="tab3_reset_btn",
                use_container_width=True,
                on_click=_reset_tab3_press,
            )
        if pr_gen_clicked:
            if not secrets.gemini_api_key:
                st.error("GEMINI_API_KEY가 설정되지 않았습니다.")
            else:
                try:
                    _render_busy_progress(pr_btn_slot, "작성", 0)
                    extra_excerpt = ""
                    if pr_selected_disc != disc_options[0]:
                        _render_busy_progress(pr_btn_slot, "작성", 15)
                        chosen_idx = disc_options.index(pr_selected_disc) - 1
                        chosen_d = recent_discs_for_pr[chosen_idx]
                        extra_excerpt = dart_client.fetch_disclosure_excerpt(
                            chosen_d["rcept_no"], chosen_d["report_nm"], max_chars=4500, db=db
                        )

                    _render_busy_progress(pr_btn_slot, "작성", 30)
                    pr_topic_parts: list[str] = []
                    if pr_topic.strip():
                        pr_topic_parts.append(f"[직접 입력 초안 텍스트]\n{pr_topic.strip()}")
                    if pr_files_block:
                        pr_topic_parts.append(pr_files_block)
                    if not pr_topic_parts:
                        if extra_excerpt:
                            pr_topic_parts.append(f"[선택 공시 기반 작성]\n{extra_excerpt[:6000]}")
                        elif pr_points.strip():
                            pr_topic_parts.append(f"[작성 가이드 기반 요청]\n{pr_points.strip()}")
                    combined_pr_topic = "\n\n".join(pr_topic_parts)
                    pr_display_title = pr_topic.strip() or (
                        ", ".join(pr_file_labels) if pr_file_labels else f"첨부파일 기반 {pr_article_mode}"
                    )

                    _pr_search_q = _expand_domain_retrieval_hints(f"{combined_pr_topic[:2500]} {pr_points}")
                    plan = local_analyze_query(_pr_search_q, "수주", "긍정")
                    ctx = build_selective_context(
                        db,
                        crypto,
                        stock_code=stock_code,
                        query=_pr_search_q,
                        issue_tag="수주" if "수주" in _pr_search_q else "기타",
                        analysis=plan,
                        decrypted_archives=get_session_decrypted_archives(),
                    )
                    if extra_excerpt:
                        ctx.formatted_context = (
                            f"### [선택 연결 공시 원문 발췌]\n{extra_excerpt}\n\n" + ctx.formatted_context
                        )
                    _render_busy_progress(pr_btn_slot, "작성", 60)
                    guidelines = db.get_guidelines(crypto)
                    pr_res, pr_meta = pr_engine.generate_press_release(
                        category="자동 판별",
                        topic=combined_pr_topic,
                        key_points=pr_points.strip(),
                        embargo_note="",
                        context_bundle=ctx,
                        guidelines=guidelines,
                        article_type=pr_article_mode,
                        actor_role=current_role,
                    )
                    _render_busy_progress(pr_btn_slot, "작성", 100)
                    sync_usage_to_vault_silently(
                        "record feature_article api usage" if pr_article_mode == "기획자료" else "record press_release api usage"
                    )
                    st.session_state["last_press_release"] = {
                        "topic": pr_display_title[:200],
                        "article_type": pr_article_mode,
                        "result": pr_res,
                        "meta": pr_meta,
                    }
                    st.rerun()
                except BudgetHardCapError as exc:
                    st.error(str(exc))
                except Exception as exc:
                    st.error(f"{pr_article_mode} 생성 오류: {exc}")

        last_pr = st.session_state.get("last_press_release")
        if last_pr:
            pr_res = last_pr["result"]
            pr_meta = last_pr["meta"]
            pr_mode_label = str(last_pr.get("article_type") or "보도자료")
            st.divider()
            st.markdown(f"### 생성된 {pr_mode_label}")
            st.caption(
                f"모델: `{pr_meta.get('model_id')}` · 입력 {pr_meta.get('input_tokens', 0):,} / "
                f"출력 {pr_meta.get('output_tokens', 0):,} 토큰 · 추정 비용 ${pr_meta.get('cost_usd', 0.0):.4f}"
            )

            headlines_txt = "\n".join(f"{i}. {h}" for i, h in enumerate(pr_res.get("headlines", []), start=1))
            sub_txt = "\n".join(
                f"부제 {i}: {s}" for i, s in enumerate(pr_res.get("subheadlines", []), start=1)
            )
            render_comment_card(
                title="1. 메인 제목 (택1) 및 부제 3줄",
                subtitle="포털 SEO · 지면 헤드라인 · GEO AI 최적화",
                body=f"[메인 제목 후보]\n{headlines_txt}\n\n[부제]\n{sub_txt}",
                variant="short",
                copy_label="제목·부제 복사",
                copy_key="pr_headlines",
            )
            render_comment_card(
                title=f"2. {pr_mode_label} 본문 완성본",
                subtitle="기획기사 배포·제안용 초안" if pr_mode_label == "기획자료" else "언론 배포용 초안",
                body=pr_res.get("body", ""),
                variant="basic",
                copy_label=f"{pr_mode_label} 본문 전체 복사",
                copy_key="pr_body",
            )
            verify_md = format_checkpoints_text(pr_res.get("verification_and_additions", []))
            reporter_gaps_md = format_reporter_gaps_text(pr_res.get("reporter_reporting_gaps", []))
            risk_md = format_checkpoints_text(pr_res.get("risk_checklist", []))
            cite_md = format_citations_text(pr_res.get("citations", []))
            render_comment_card(
                title="3. 추가 보완 및 내부 확인 필요 항목",
                subtitle="누락 팩트 · 유관부서/발주처 확인 · 완성도/노출 보강",
                body=verify_md or "- 추가 보완 필요 항목 없음",
                variant="risk",
                copy_label="보완·확인 항목 복사",
                copy_key="pr_verify_add",
            )
            render_comment_card(
                title="4. 기자 시점 추가 취재 필요 포인트",
                subtitle="출입기자·데스크 예상 추가 취재 질문 및 사전 대응 가이드",
                body=reporter_gaps_md or "- 추가 취재 필요 포인트 없음",
                variant="match",
                copy_label="기자 추가 취재 포인트 복사",
                copy_key="pr_reporter_gaps",
            )
            with st.container(border=True):
                st.markdown("#### 5. 배포 전 홍보·공시 리스크 점검표")
                st.markdown(risk_md or "- 특이 사항 없음")
                st.markdown("#### 6. 인용 근거")
                st.markdown(cite_md or "- 입력 팩트 기반")

            if st.button("아카이브에 저장", use_container_width=True, key="pr_save_arch"):
                chk_parts = []
                if verify_md:
                    chk_parts.append(f"[추가 보완 및 내부 확인 필요 항목]\n{verify_md}")
                if risk_md:
                    chk_parts.append(f"[리스크 점검표]\n{risk_md}")
                combined_pr_chk = "\n\n".join(chk_parts)
                new_aid = db.add_qa_archive(
                    crypto,
                    query=f"[{pr_mode_label}] {last_pr['topic']}",
                    issue_tag="수주" if "수주" in last_pr["topic"] else "기타",
                    tone="긍정",
                    status="검토 초안",
                    basic_comment=pr_res.get("body", ""),
                    short_comment=headlines_txt,
                    risk_comment=sub_txt,
                    checkpoints=combined_pr_chk,
                    citations=cite_md,
                    followup_qa=reporter_gaps_md,
                    memo=f"기사작성({pr_mode_label}) 메뉴에서 저장",
                    author_role=current_role,
                )
                sync_vault_after_mutation(f"save press release #{new_aid}")
                st.success(f"아카이브(#{new_aid})에 저장되었습니다.")

            _pr_first_head = (pr_res.get("headlines") or [last_pr.get("topic", "")])[0]
            _render_final_article_upload_box(
                prefix="tab3_pr",
                default_doc_type=pr_mode_label,
                default_title=str(_pr_first_head or "").strip()[:80],
            )



    else:

        def _run_pb_step1_analyze(
            *,
            issue_body: str,
            article_url: str = "",
            article_title: str = "",
        ) -> None:
            _pb_s1_q = _expand_domain_retrieval_hints(issue_body)
            plan = local_analyze_query(f"{_pb_s1_q}\n수주 하이테크 실적 비주택 수상 ESG", "수주", "긍정")
            ctx = build_selective_context(
                db,
                crypto,
                stock_code=stock_code,
                query=f"{_pb_s1_q[:2000]} 수주 하이테크 비주택 실적 재무 성과",
                issue_tag="수주",
                analysis=plan,
                decrypted_archives=get_session_decrypted_archives(),
            )
            guidelines = db.get_guidelines(crypto)
            prop_res, prop_meta = pr_engine.propose_pushback_items(
                negative_issue=issue_body,
                target_media=str(st.session_state.get("pb_media", TARGET_MEDIA_TYPES[0])),
                positive_angles=str(st.session_state.get("pb_pos", "")).strip(),
                context_bundle=ctx,
                guidelines=guidelines,
                negative_article_url=article_url,
                negative_article_title=article_title,
                actor_role=current_role,
            )
            sync_usage_to_vault_silently("record pushback_proposals api usage")
            st.session_state["last_pushback_proposals"] = {
                "result": prop_res,
                "meta": prop_meta,
                "source_issue": issue_body[:3500],
                "source_url": article_url,
                "source_title": article_title,
            }
            st.session_state["pb_selected_item_idx"] = 0
            first_props = prop_res.get("proposals") or []
            if first_props:
                rec_t = str(first_props[0].get("recommended_type", "")).strip()
                if rec_t in PUSHBACK_TYPES:
                    st.session_state["_pb_pending_type"] = rec_t

        st.markdown("**이슈 분석 · 아이템 도출**")
        _pb_iss_up_nonce = int(st.session_state.get("pb_iss_uploader_nonce", 0))
        _pb_iss_rep_nonce = int(st.session_state.get("pb_iss_replace_nonce", 0))
        _pb_iss_files = list(st.session_state.get("pb_iss_attached_files") or [])

        with st.container(key="tab3_pb_box"):
            pb_left, pb_right, pb_rst = st.columns([3.85, 0.85, 0.75], vertical_alignment="top")
            with pb_left:
                pb_url = st.text_input(
                    "기사 링크(URL)",
                    placeholder="URL",
                    key="pb_url_input",
                    label_visibility="collapsed",
                )
                if _pb_iss_files:
                    pb_replace_files = None
                    with st.container(key="tab3_pb_file_bar"):
                        pbi_up, pbi_name, pbi_del = st.columns([0.72, 4.18, 0.44], vertical_alignment="center")
                        with pbi_up:
                            with st.container(key="tab3_pb_file_btn"):
                                pb_upload_files = st.file_uploader(
                                    "파일",
                                        accept_multiple_files=True,
                                    key=f"pb_iss_files_{_pb_iss_up_nonce}",
                                    label_visibility="collapsed",
                                )
                        with pbi_name:
                            st.markdown(
                                _render_file_bar_rows_html(
                                    [
                                        (
                                            str(_pf.get("name") or "첨부파일"),
                                            f"{len(str(_pf.get('text') or '').strip()):,}자",
                                        )
                                        for _pf in _pb_iss_files
                                    ]
                                ),
                                unsafe_allow_html=True,
                            )
                        with pbi_del:
                            if st.button("", icon=":material/close:", help="파일 삭제", key="pb_iss_f_del_all", use_container_width=True):
                                st.session_state["pb_iss_attached_files"] = []
                                st.rerun()
                else:
                    pb_replace_files = None
                    with st.container(key="tab3_pb_dropzone"):
                        pb_upload_files = st.file_uploader(
                            "파일",
                            accept_multiple_files=True,
                            key=f"pb_iss_files_{_pb_iss_up_nonce}",
                            label_visibility="collapsed",
                        )
            with pb_right:
                with st.container(key="tab3_pb_run_wrap"):
                    pb_analyze_btn_slot = st.empty()
                    pb_analyze_clicked = pb_analyze_btn_slot.button(
                        "실행",
                        use_container_width=True,
                        disabled=budget_status.is_hard_capped,
                        key="pb_analyze_btn",
                    )
            with pb_rst:
                with st.container(key="tab3_pb_rst_wrap"):
                    st.button(
                        "초기화",
                        key="tab3_pb_reset_btn",
                        use_container_width=True,
                        on_click=_reset_tab3_press,
                    )

        if pb_upload_files:
            _cur_pbi = list(st.session_state.get("pb_iss_attached_files") or [])
            _pbi_warns: list[str] = []
            for _pf in list(pb_upload_files):
                try:
                    _pf_txt = _extract_upload_text(_pf.name, _pf.getvalue(), "").strip()
                    if _pf_txt:
                        _eidx = next((idx for idx, it in enumerate(_cur_pbi) if it.get("name") == _pf.name), None)
                        _entry = {"name": _pf.name, "text": _pf_txt}
                        if _eidx is not None:
                            _cur_pbi[_eidx] = _entry
                        else:
                            _cur_pbi.append(_entry)
                    else:
                        _pbi_warns.append(f"기사 파일({_pf.name})에서 추출할 텍스트가 없습니다.")
                except Exception as _pf_exc:
                    _pbi_warns.append(f"기사 파일({_pf.name}) 텍스트 추출 실패: {_pf_exc}")
            if _cur_pbi:
                _first_pb_f = _cur_pbi[0]
                _pb_fmt_all = "\n\n".join(
                    f"[기사 파일: {it['name']}]\n\n{it['text'][:12000]}" for it in _cur_pbi
                )[:20000]
                st.session_state["pb_neg_title"] = Path(_first_pb_f["name"]).stem
                st.session_state["pb_neg_url"] = ""
                st.session_state["pb_neg_text"] = _pb_fmt_all
                st.session_state["_pb_pending_neg"] = _pb_fmt_all
            st.session_state["pb_iss_attached_files"] = _cur_pbi
            st.session_state["pb_iss_uploader_nonce"] = _pb_iss_up_nonce + 1
            if _pbi_warns:
                st.session_state["pb_iss_warnings"] = _pbi_warns
            else:
                st.session_state.pop("pb_iss_warnings", None)
            st.rerun()

        if pb_replace_files:
            _new_pbi: list[dict[str, Any]] = []
            _pbi_rwarns: list[str] = []
            for _pf in list(pb_replace_files):
                try:
                    _pf_txt = _extract_upload_text(_pf.name, _pf.getvalue(), "").strip()
                    if _pf_txt:
                        _new_pbi.append({"name": _pf.name, "text": _pf_txt})
                    else:
                        _pbi_rwarns.append(f"기사 파일({_pf.name})에서 추출할 텍스트가 없습니다.")
                except Exception as _pf_exc:
                    _pbi_rwarns.append(f"기사 파일({_pf.name}) 텍스트 추출 실패: {_pf_exc}")
            if _new_pbi:
                _first_pb_f = _new_pbi[0]
                _pb_fmt_all = "\n\n".join(
                    f"[기사 파일: {it['name']}]\n\n{it['text'][:12000]}" for it in _new_pbi
                )[:20000]
                st.session_state["pb_neg_title"] = Path(_first_pb_f["name"]).stem
                st.session_state["pb_neg_url"] = ""
                st.session_state["pb_neg_text"] = _pb_fmt_all
                st.session_state["_pb_pending_neg"] = _pb_fmt_all
                st.session_state["pb_iss_attached_files"] = _new_pbi
            st.session_state["pb_iss_replace_nonce"] = _pb_iss_rep_nonce + 1
            if _pbi_rwarns:
                st.session_state["pb_iss_warnings"] = _pbi_rwarns
            else:
                st.session_state.pop("pb_iss_warnings", None)
            st.rerun()

        for _piw in st.session_state.pop("pb_iss_warnings", []) or []:
            st.error(_piw)

        if pb_analyze_clicked:
            if not secrets.gemini_api_key:
                st.error("GEMINI_API_KEY가 설정되지 않았습니다.")
            else:
                try:
                    _render_busy_progress(pb_analyze_btn_slot, "실행", 0, secondary=True)
                    target_issue_body = str(
                        st.session_state.get("_pb_pending_neg")
                        or st.session_state.get("pb_neg")
                        or st.session_state.get("pb_neg_text")
                        or ""
                    ).strip()
                    target_url = pb_url.strip() or st.session_state.get("pb_neg_url", "")
                    target_title = st.session_state.get("pb_neg_title", "")

                    if pb_url.strip() and (
                        not target_issue_body or pb_url.strip() != st.session_state.get("pb_neg_url", "")
                    ):
                        _render_busy_progress(pb_analyze_btn_slot, "실행", 25, secondary=True)
                        pb_art = fetch_article_from_url(pb_url.strip())
                        if pb_art.ok:
                            target_title = pb_art.title
                            target_url = pb_art.url
                            target_issue_body = f"[기사 제목] {pb_art.title}\n\n{pb_art.body[:3000]}"
                            st.session_state["pb_neg_title"] = target_title
                            st.session_state["pb_neg_url"] = target_url
                            st.session_state["pb_neg_text"] = target_issue_body
                            st.session_state["_pb_pending_neg"] = target_issue_body
                        else:
                            if pb_art.title:
                                target_title = pb_art.title
                                target_issue_body = f"[기사 제목] {pb_art.title}\n\n{pb_art.body}"
                                st.session_state["pb_neg_title"] = target_title
                                st.session_state["pb_neg_text"] = target_issue_body
                                st.session_state["_pb_pending_neg"] = target_issue_body
                            elif not target_issue_body:
                                target_issue_body = f"[기사 링크] {pb_url.strip()}"
                            st.warning(pb_art.message)

                    if not target_issue_body:
                        st.warning("기사 링크를 입력하거나 파일을 업로드(또는 이슈 내용을 입력)한 뒤 실행을 누르세요.")
                    else:
                        _render_busy_progress(pb_analyze_btn_slot, "실행", 55, secondary=True)
                        _run_pb_step1_analyze(
                            issue_body=target_issue_body,
                            article_url=target_url,
                            article_title=target_title,
                        )
                        _render_busy_progress(pb_analyze_btn_slot, "실행", 100, secondary=True)
                        st.rerun()
                except BudgetHardCapError as exc:
                    st.error(str(exc))
                except Exception as exc:
                    st.error(f"이슈 분석 · 아이템 도출 오류: {exc}")


        if st.session_state.get("last_pushback_proposals") or st.session_state.get("last_pushback"):
            if "_pb_pending_neg" in st.session_state:
                st.session_state["pb_neg"] = st.session_state.pop("_pb_pending_neg")
            elif "pb_neg" not in st.session_state:
                st.session_state["pb_neg"] = st.session_state.get("pb_neg_text", "")
            pb_neg = st.text_area(
                "이슈",
                height="content",
                key="pb_neg",
            )


            # 1단계: 이슈 분석 및 밀어내기 아이템 추천 결과
            last_pb_props = st.session_state.get("last_pushback_proposals")
            pb_proposals_list: list[dict[str, Any]] = []
            if last_pb_props:
                p_res = last_pb_props["result"]
                p_meta = last_pb_props["meta"]
                pb_proposals_list = list(p_res.get("proposals") or [])
                st.divider()
                st.markdown("#### 1. 이슈 분석 및 밀어내기 아이템 추천")
                st.caption(
                    f"모델: `{p_meta.get('model_id')}` · 추정 비용 ${p_meta.get('cost_usd', 0.0):.4f}"
                )
                if p_res.get("article_risk_assessment"):
                    st.warning(f"[이슈 분석 · 위기 안전가드 진단] {p_res['article_risk_assessment']}")
                if p_res.get("neutral_target_keywords"):
                    st.info("상위 노출 전환 키워드: " + ", ".join(p_res["neutral_target_keywords"]))

                for p_idx, p_item in enumerate(pb_proposals_list, start=1):
                    p_title = str(p_item.get("item_title", "")).strip()
                    p_type_rec = str(p_item.get("recommended_type", PUSHBACK_TYPES[0])).strip()
                    p_why = str(p_item.get("pushback_rationale", "")).strip()
                    p_facts = p_item.get("db_evidence_facts") or []
                    p_draft = str(p_item.get("draft_preview", "")).strip()

                    with st.container(border=True):
                        st.markdown(f"**아이템 {p_idx}. {p_title}**")
                        st.caption(f"추천 자료 성격: {p_type_rec}")
                        if p_why:
                            st.markdown(f"- **전환·상위 노출 포인트:** {p_why}")
                        if p_facts:
                            st.markdown("- **DB 확인 근거 팩트:**\n" + "\n".join(f"  - {f}" for f in p_facts))
                        if p_draft:
                            with st.expander(f"아이템 {p_idx} 간략 초안 미리보기", expanded=False):
                                st.markdown(p_draft)

            # 2단계: 아이템 선택 · 자료 성격 · 강조 메시지 입력 → 초안 작성
            st.divider()
            st.markdown("**초안 작성**")
            selected_prop_item: dict[str, Any] | None = None
            if pb_proposals_list:
                prop_radio_indices = list(range(len(pb_proposals_list))) + [-1]

                def _fmt_prop_choice(i: int) -> str:
                    if i == -1:
                        return "직접 방향 지정 (아래 자료 성격·작성 가이드 기준)"
                    it = pb_proposals_list[i]
                    return f"아이템 {i + 1}. {str(it.get('item_title', '')).strip()}"

                cur_sel_idx = int(st.session_state.get("pb_selected_item_idx", 0))
                if cur_sel_idx not in prop_radio_indices:
                    cur_sel_idx = 0
                picked_idx = st.radio(
                    "밀어내기 아이템 선택",
                    prop_radio_indices,
                    index=prop_radio_indices.index(cur_sel_idx),
                    format_func=_fmt_prop_choice,
                    key="pb_selected_item_idx",
                )
                if picked_idx >= 0:
                    selected_prop_item = pb_proposals_list[picked_idx]

            if "_pb_pending_type" in st.session_state:
                st.session_state["pb_type"] = st.session_state.pop("_pb_pending_type")
            pb_c1, pb_c2 = st.columns(2)
            with pb_c1:
                pb_type = st.selectbox("자료 성격", PUSHBACK_TYPES, key="pb_type", label_visibility="collapsed")
            with pb_c2:
                pb_media = st.selectbox("타깃 매체", TARGET_MEDIA_TYPES, index=0, key="pb_media", label_visibility="collapsed")

            _pb_up_nonce = int(st.session_state.get("pb_ref_uploader_nonce", 0))
            _pb_rep_nonce = int(st.session_state.get("pb_ref_replace_nonce", 0))
            _pb_ref_list = list(st.session_state.get("pb_ref_files") or [])

            if _pb_ref_list:
                pb_ref_replaced = None
                with st.container(key="tab3_ref_file_bar"):
                    pfb_up, pfb_name, pfb_del = st.columns([0.68, 4.38, 0.44], vertical_alignment="center")
                    with pfb_up:
                        with st.container(key="tab3_ref_file_btn"):
                            pb_ref_uploaded = st.file_uploader(
                                "파일",
                                accept_multiple_files=True,
                                key=f"pb_ref_files_{_pb_up_nonce}",
                                label_visibility="collapsed",
                            )
                    with pfb_name:
                        st.markdown(
                            _render_file_bar_rows_html(
                                [
                                    (
                                        str(_pf.get("name") or "첨부파일"),
                                        f"{len(str(_pf.get('text') or '').strip()):,}자",
                                    )
                                    for _pf in _pb_ref_list
                                ]
                            ),
                            unsafe_allow_html=True,
                        )
                    with pfb_del:
                        if st.button("", icon=":material/close:", help="파일 삭제", key="pb_rf_del_all", use_container_width=True):
                            st.session_state["pb_ref_files"] = []
                            st.rerun()
            else:
                pb_ref_replaced = None
                with st.container(key="tab3_dropzone_full"):
                    pb_ref_uploaded = st.file_uploader(
                        "파일",
                        accept_multiple_files=True,
                        key=f"pb_ref_files_{_pb_up_nonce}",
                        label_visibility="collapsed",
                    )

            if pb_ref_uploaded:
                _cur_pb_refs = list(st.session_state.get("pb_ref_files") or [])
                _pb_ref_warns: list[str] = []
                for _pf in list(pb_ref_uploaded):
                    try:
                        _pf_txt = _extract_upload_text(_pf.name, _pf.getvalue(), "").strip()
                        if _pf_txt:
                            _existing_idx = next(
                                (idx for idx, item in enumerate(_cur_pb_refs) if item.get("name") == _pf.name),
                                None,
                            )
                            _new_entry = {"name": _pf.name, "text": _pf_txt}
                            if _existing_idx is not None:
                                _cur_pb_refs[_existing_idx] = _new_entry
                            else:
                                _cur_pb_refs.append(_new_entry)
                        else:
                            _pb_ref_warns.append(f"참고 파일({_pf.name})에서 추출할 텍스트가 없습니다.")
                    except Exception as _pf_exc:
                        _pb_ref_warns.append(f"참고 파일({_pf.name}) 텍스트 추출 실패: {_pf_exc}")
                st.session_state["pb_ref_files"] = _cur_pb_refs
                st.session_state["pb_ref_uploader_nonce"] = _pb_up_nonce + 1
                if _pb_ref_warns:
                    st.session_state["pb_ref_warnings"] = _pb_ref_warns
                else:
                    st.session_state.pop("pb_ref_warnings", None)
                st.rerun()

            if pb_ref_replaced:
                _new_pb_refs: list[dict[str, Any]] = []
                _pb_rep_warns: list[str] = []
                for _pf in list(pb_ref_replaced):
                    try:
                        _pf_txt = _extract_upload_text(_pf.name, _pf.getvalue(), "").strip()
                        if _pf_txt:
                            _new_pb_refs.append({"name": _pf.name, "text": _pf_txt})
                        else:
                            _pb_rep_warns.append(f"참고 파일({_pf.name})에서 추출할 텍스트가 없습니다.")
                    except Exception as _pf_exc:
                        _pb_rep_warns.append(f"참고 파일({_pf.name}) 텍스트 추출 실패: {_pf_exc}")
                if _new_pb_refs:
                    st.session_state["pb_ref_files"] = _new_pb_refs
                st.session_state["pb_ref_replace_nonce"] = _pb_rep_nonce + 1
                if _pb_rep_warns:
                    st.session_state["pb_ref_warnings"] = _pb_rep_warns
                else:
                    st.session_state.pop("pb_ref_warnings", None)
                st.rerun()

            for _pw in st.session_state.pop("pb_ref_warnings", []) or []:
                st.error(_pw)

            pb_ref_parts: list[str] = []
            for _pf in _pb_ref_list:
                _pf_name = str(_pf.get("name") or "참고파일")
                _pf_txt = str(_pf.get("text") or "").strip()
                if _pf_txt:
                    pb_ref_parts.append(f"[첨부파일 원문: {_pf_name}]\n{_pf_txt[:14000]}")
            pb_ref_files_block = "\n\n".join(pb_ref_parts)[:24_000]

            pb_msg_col, pb_auto_col = st.columns([3.0, 1.1], vertical_alignment="center")
            with pb_msg_col:
                pb_pos = st.text_area(
                    "작성 가이드",
                    placeholder="작성 가이드",
                    height="content",
                    key="pb_pos",
                    label_visibility="collapsed",
                )
            with pb_auto_col:
                pb_auto_strength = st.checkbox(
                    "강점 자동 선별",
                    value=True,
                    key="pb_auto_strength",
                    help="체크 시 공시·재무·사업보고서 주석에서 긍정 강점을 자동 선별해 결합합니다.",
                )

            pb_has_draft_input = bool(
                pb_neg.strip()
                or pb_url.strip()
                or (last_pb_props and last_pb_props.get("source_issue"))
                or pb_pos.strip()
                or pb_ref_files_block
            )
            pb_act_l, pb_act_r = st.columns([4.6, 0.85], vertical_alignment="center")
            with pb_act_l:
                pb_gen_btn_slot = st.empty()
                pb_gen_clicked = pb_gen_btn_slot.button(
                    "작성",
                    type="primary",
                    use_container_width=True,
                    disabled=budget_status.is_hard_capped or not pb_has_draft_input,
                    key="pb_gen_btn",
                )
            with pb_act_r:
                st.button(
                    "초기화",
                    key="tab3_pb_gen_reset_btn",
                    use_container_width=True,
                    on_click=_reset_tab3_press,
                )
            if pb_gen_clicked:
                if not secrets.gemini_api_key:
                    st.error("GEMINI_API_KEY가 설정되지 않았습니다.")
                else:
                    try:
                        _render_busy_progress(pb_gen_btn_slot, "작성", 0)
                        combined_pb_issue = pb_neg.strip() or (
                            str(last_pb_props.get("source_issue", "")).strip() if last_pb_props else ""
                        )
                        if not combined_pb_issue and pb_url.strip():
                            _render_busy_progress(pb_gen_btn_slot, "작성", 15)
                            _auto_pb = fetch_article_from_url(pb_url.strip())
                            if _auto_pb.ok:
                                st.session_state["pb_neg_title"] = _auto_pb.title
                                st.session_state["pb_neg_url"] = _auto_pb.url
                                combined_pb_issue = f"[기사 제목] {_auto_pb.title}\n\n{_auto_pb.body[:3000]}"
                            else:
                                combined_pb_issue = f"[기사 링크] {pb_url.strip()}"

                        _render_busy_progress(pb_gen_btn_slot, "작성", 30)
                        extra_angle_note = ""
                        if selected_prop_item is not None:
                            _sp_title = str(selected_prop_item.get("item_title", "")).strip()
                            _sp_why = str(selected_prop_item.get("pushback_rationale", "")).strip()
                            _sp_facts = selected_prop_item.get("db_evidence_facts") or []
                            _sp_draft = str(selected_prop_item.get("draft_preview", "")).strip()
                            extra_angle_note = (
                                f"[사용자가 선택한 밀어내기 추천 아이템]\n"
                                f"- 제목 방향: {_sp_title}\n"
                                f"- 전환 전략: {_sp_why}\n"
                                f"- 핵심 DB 근거: {' / '.join(_sp_facts)}\n"
                                f"- 간략 방향:\n{_sp_draft}"
                            )
                        merged_angles = "\n\n".join(
                            x for x in [extra_angle_note.strip(), pb_pos.strip(), pb_ref_files_block] if x
                        )
                        pb_display_issue = (
                            (str(selected_prop_item.get("item_title", "")).strip() if selected_prop_item else "")
                            or st.session_state.get("pb_neg_title", "")
                            or combined_pb_issue[:120]
                            or "밀어내기 자료"
                        )

                        combined_q = _expand_domain_retrieval_hints(f"{combined_pb_issue[:2500]}\n{merged_angles}")
                        plan = local_analyze_query(combined_q, "사건/사고/민원", "부정")
                        ctx = build_selective_context(
                            db,
                            crypto,
                            stock_code=stock_code,
                            query=combined_q,
                            issue_tag="사건/사고/민원",
                            analysis=plan,
                            decrypted_archives=get_session_decrypted_archives(),
                        )
                        media_ctx = build_media_study_context(
                            db.list_media_articles(stock_code, limit=16),
                            db.get_media_study_summary(crypto),
                        )
                        guidelines = db.get_guidelines(crypto)
                        _render_busy_progress(pb_gen_btn_slot, "작성", 60)
                        pb_res, pb_meta = pr_engine.generate_pushback_material(
                            negative_issue=combined_pb_issue,
                            material_type=pb_type,
                            target_media=pb_media,
                            positive_angles=merged_angles,
                            context_bundle=ctx,
                            media_study_context=media_ctx,
                            guidelines=guidelines,
                            negative_article_url=pb_url.strip() or st.session_state.get("pb_neg_url", ""),
                            negative_article_title=st.session_state.get("pb_neg_title", ""),
                            auto_select_strengths=pb_auto_strength,
                            actor_role=current_role,
                        )
                        _render_busy_progress(pb_gen_btn_slot, "작성", 100)
                        _pb_auto_heads = "\n".join(f"{i}. {h}" for i, h in enumerate(pb_res.get("headlines", []), start=1))
                        _pb_auto_chk_parts = []
                        _pb_auto_v = format_checkpoints_text(pb_res.get("verification_and_additions", []))
                        _pb_auto_g = format_reporter_gaps_text(pb_res.get("reporter_reporting_gaps", []))
                        _pb_auto_w = format_checkpoints_text(pb_res.get("risk_warnings", []))
                        _pb_auto_f = format_checkpoints_text(pb_res.get("key_facts", []))
                        if _pb_auto_v:
                            _pb_auto_chk_parts.append(f"[추가 보완 및 내부 확인 필요 항목]\n{_pb_auto_v}")
                        if _pb_auto_g:
                            _pb_auto_chk_parts.append(f"[기자 시점 추가 취재 필요 포인트]\n{_pb_auto_g}")
                        if _pb_auto_w:
                            _pb_auto_chk_parts.append(f"[역효과 방지 주의사항]\n{_pb_auto_w}")
                        _pb_auto_chk = "\n\n".join(_pb_auto_chk_parts)
                        _pb_auto_qa = format_followup_qa_text(pb_res.get("defense_qa", []))
                        _pb_auto_query = f"[밀어내기: {pb_type}] {pb_display_issue[:180]}"
                        saved_pb_aid = db.add_qa_archive(
                            crypto,
                            query=_pb_auto_query,
                            issue_tag="사건/사고/민원",
                            tone="부정",
                            status="검토 초안",
                            basic_comment=pb_res.get("body", ""),
                            short_comment=_pb_auto_heads,
                            risk_comment=pb_res.get("strategy_summary", ""),
                            checkpoints=_pb_auto_chk,
                            citations=_pb_auto_f,
                            followup_qa=_pb_auto_qa,
                            memo="",
                            author_role=current_role,
                        )
                        _pb_ref_t, _pb_ref_b = _build_comment_ref_doc_entry(
                            query_text=_pb_auto_query,
                            issue_tag="사건/사고/민원",
                            tone="부정",
                            basic_comment=pb_res.get("body", ""),
                            short_comment=_pb_auto_heads,
                            risk_comment=pb_res.get("strategy_summary", ""),
                            checkpoints=_pb_auto_chk,
                            citations=_pb_auto_f,
                            created_date=today_kst_iso,
                        )
                        if _pb_auto_qa:
                            _pb_ref_b += f"\n\n[예상 반문 및 방어 Q&A]\n{_pb_auto_qa}"
                        db.add_reference_doc(
                            crypto,
                            title=_pb_ref_t,
                            doc_type="코멘트",
                            filename=f"comment_archive_{saved_pb_aid}.txt",
                            content=_pb_ref_b,
                            uploaded_by=current_role,
                        )
                        sync_vault_after_mutation(f"auto-save pushback #{saved_pb_aid}")
                        st.session_state["last_pushback"] = {
                            "saved_archive_id": saved_pb_aid,
                            "negative_issue": pb_display_issue[:200],
                            "material_type": pb_type,
                            "target_media": pb_media,
                            "result": pb_res,
                            "meta": pb_meta,
                        }
                        st.session_state["tab3_pb_ext_hist_page"] = 1
                        st.rerun()
                    except BudgetHardCapError as exc:
                        st.error(str(exc))
                    except Exception as exc:
                        st.error(f"밀어내기 초안 작성 오류: {exc}")

            last_pb = st.session_state.get("last_pushback")
            if last_pb:
                pb_res = last_pb["result"]
                pb_meta = last_pb["meta"]
                st.divider()
                st.markdown("### 생성된 밀어내기 자료")
                st.caption(
                    f"성격: {last_pb['material_type']} · 타깃: {last_pb['target_media']} · "
                    f"모델: `{pb_meta.get('model_id')}` · 추정 비용 ${pb_meta.get('cost_usd', 0.0):.4f}"
                )

                target_kws = pb_res.get("target_keywords", [])
                if target_kws:
                    st.info("상위 노출 핵심 키워드: " + ", ".join(target_kws))

                render_comment_card(
                    title="1. 프레임 전환 및 상위 노출 전략",
                    subtitle="부정 기사 상단 노출·상쇄 방향",
                    body=pb_res.get("strategy_summary", ""),
                    variant="short",
                    copy_label="전략 요약 복사",
                    copy_key="pb_strat",
                )
                pb_heads = "\n".join(f"{i}. {h}" for i, h in enumerate(pb_res.get("headlines", []), start=1))
                render_comment_card(
                    title="2. 기사화용 제목 후보 3종",
                    subtitle=last_pb["target_media"],
                    body=pb_heads,
                    variant="match",
                    copy_label="제목 후보 복사",
                    copy_key="pb_heads",
                )
                render_comment_card(
                    title="3. 밀어내기 자료 본문 완성본",
                    subtitle=last_pb["material_type"],
                    body=pb_res.get("body", ""),
                    variant="basic",
                    copy_label="밀어내기 본문 복사",
                    copy_key="pb_body",
                )

                pb_verify_md = format_checkpoints_text(pb_res.get("verification_and_additions", []))
                pb_gaps_md = format_reporter_gaps_text(pb_res.get("reporter_reporting_gaps", []))
                facts_md = format_checkpoints_text(pb_res.get("key_facts", []))
                warns_md = format_checkpoints_text(pb_res.get("risk_warnings", []))
                render_comment_card(
                    title="4. 추가 보완 및 내부 확인 필요 항목",
                    subtitle="누락 팩트 · 유관부서 확인 · 상위 노출/시각자료 보강",
                    body=pb_verify_md or "- 추가 보완 필요 항목 없음",
                    variant="risk",
                    copy_label="보완·확인 항목 복사",
                    copy_key="pb_verify_add",
                )
                render_comment_card(
                    title="5. 기자 시점 추가 취재 필요 포인트",
                    subtitle="출입기자·데스크 예상 추가 취재 질문 및 사전 대응 가이드",
                    body=pb_gaps_md or "- 추가 취재 필요 포인트 없음",
                    variant="match",
                    copy_label="기자 추가 취재 포인트 복사",
                    copy_key="pb_reporter_gaps",
                )
                with st.container(border=True):
                    st.markdown("#### 6. 기자 설득용 핵심 팩트")
                    st.markdown(facts_md or "- 없음")
                    st.markdown("#### 7. 역효과 방지 리스크 주의사항")
                    st.markdown(warns_md or "- 없음")

                def_qa = pb_res.get("defense_qa", [])
                if def_qa:
                    st.markdown("#### 8. 예상 반문 및 방어 Q&A")
                    for idx, dq in enumerate(def_qa, start=1):
                        render_comment_card(
                            title=f"Q{idx}. {dq.get('question', '')}",
                            subtitle=f"주의: {dq.get('caution', '')}" if dq.get("caution") else "방어 답변",
                            body=dq.get("recommended_answer", ""),
                            variant="risk",
                            copy_label=f"방어 답변 Q{idx} 복사",
                            copy_key=f"pb_dqa_{idx}",
                        )

                if st.button("아카이브에 저장", use_container_width=True, key="pb_save_arch"):
                    pb_chk_parts = []
                    if pb_verify_md:
                        pb_chk_parts.append(f"[추가 보완 및 내부 확인 필요 항목]\n{pb_verify_md}")
                    if pb_gaps_md:
                        pb_chk_parts.append(f"[기자 시점 추가 취재 필요 포인트]\n{pb_gaps_md}")
                    if warns_md:
                        pb_chk_parts.append(f"[역효과 방지 주의사항]\n{warns_md}")
                    combined_pb_chk = "\n\n".join(pb_chk_parts)
                    new_aid = db.add_qa_archive(
                        crypto,
                        query=f"[밀어내기: {last_pb['material_type']}] {last_pb['negative_issue'][:180]}",
                        issue_tag="사건/사고/민원",
                        tone="부정",
                        status="검토 초안",
                        basic_comment=pb_res.get("body", ""),
                        short_comment=pb_heads,
                        risk_comment=pb_res.get("strategy_summary", ""),
                        checkpoints=combined_pb_chk,
                        citations=facts_md,
                        followup_qa=format_followup_qa_text(def_qa),
                        memo=f"타깃: {last_pb['target_media']}",
                        author_role=current_role,
                    )
                    sync_vault_after_mutation(f"save pushback material #{new_aid}")
                    st.success(f"아카이브(#{new_aid})에 저장되었습니다.")

                _pb_first_head = (pb_res.get("headlines") or [last_pb.get("negative_issue", "")])[0]
                _render_final_article_upload_box(
                    prefix="tab3_pb",
                    default_doc_type="기획자료" if "기획" in str(last_pb.get("material_type", "")) else "보도자료",
                    default_title=str(_pb_first_head or "").strip()[:80],
                )

            render_accumulated_history_table(
                get_unified_external_response_items(),
                section_title="외부 대응 리스트",
                mode="unified",
                state_prefix="tab3_pb_ext_hist",
                page_size=10,
            )



# ======================================================================
# [탭 2] 팩트체크
# ======================================================================
with tab_factcheck:
    if budget_status.is_hard_capped:
        st.error(f"[하드캡 잠금] 월 누적 API 추정액이 ${budget_status.hard_cap_usd:.2f}에 도달해 팩트체크 실행이 잠금되었습니다.")

    _fc_up_nonce = int(st.session_state.get("fc_uploader_nonce", 0))
    _fc_rep_nonce = int(st.session_state.get("fc_replace_nonce", 0))
    _fc_att = st.session_state.get("fc_attached_file")

    with st.container(key="tab2_fc_box"):
        fc_left, fc_right = st.columns([4.2, 0.95], vertical_alignment="top")
        with fc_left:
            fc_url = st.text_input(
                "URL",
                label_visibility="collapsed",
                placeholder="URL",
                key="fc_url_input",
            )
            if _fc_att:
                fc_replaced = None
                with st.container(key="tab2_fc_file_bar"):
                    fcf_up, fcf_name, fcf_del = st.columns([0.72, 4.18, 0.44], vertical_alignment="center")
                    with fcf_up:
                        with st.container(key="tab2_fc_file_btn"):
                            fc_uploaded = st.file_uploader(
                                "파일",
                                label_visibility="collapsed",
                                key=f"fc_file_uploader_{_fc_up_nonce}",
                            )
                    with fcf_name:
                        st.markdown(
                            _render_file_bar_rows_html(
                                [
                                    (
                                        str(_fc_att.get("name") or "첨부파일"),
                                        f"{len(str(_fc_att.get('text') or '').strip()):,}자",
                                    )
                                ]
                            ),
                            unsafe_allow_html=True,
                        )
                    with fcf_del:
                        if st.button("", icon=":material/close:", help="파일 삭제", key="fc_f_del_btn", use_container_width=True):
                            st.session_state.pop("fc_attached_file", None)
                            if not str(st.session_state.get("fc_url_input", "") or "").strip():
                                st.session_state["fc_body_extracted"] = False
                                st.session_state["fc_article_title"] = ""
                                st.session_state["fc_article_media"] = ""
                                st.session_state["fc_article_body"] = ""
                                st.session_state["fc_title_edit"] = ""
                                st.session_state["fc_media_edit"] = ""
                                st.session_state["fc_body_edit"] = ""
                            st.rerun()
            else:
                fc_replaced = None
                with st.container(key="tab2_fc_dropzone"):
                    fc_uploaded = st.file_uploader(
                        "파일",
                        accept_multiple_files=True,
                        label_visibility="collapsed",
                        key=f"fc_file_uploader_{_fc_up_nonce}",
                    )
        with fc_right:
            with st.container(key="tab2_fc_run_wrap"):
                fc_load_clicked = st.button("본문 추출", use_container_width=True, key="fc_fetch_btn")

    _fc_incoming_raw = fc_replaced or fc_uploaded
    _fc_incoming = (
        _fc_incoming_raw[0]
        if isinstance(_fc_incoming_raw, list) and _fc_incoming_raw
        else (None if isinstance(_fc_incoming_raw, list) else _fc_incoming_raw)
    )
    if _fc_incoming is not None:
        try:
            _fc_raw_bytes = _fc_incoming.getvalue()
            _fc_ext = Path(_fc_incoming.name).suffix.lower()
            _fc_img_mimes = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
                ".gif": "image/gif",
                ".bmp": "image/bmp",
            }
            if _fc_ext in _fc_img_mimes:
                if not secrets.gemini_api_key:
                    raise RuntimeError("이미지 본문 추출을 위해 GEMINI_API_KEY 설정이 필요합니다.")
                with st.spinner("이미지에서 기사 제목·매체명·본문을 판독하는 중..."):
                    _img_res, _ = pr_engine.extract_article_from_image(
                        image_bytes=_fc_raw_bytes,
                        mime_type=_fc_img_mimes[_fc_ext],
                        filename=_fc_incoming.name,
                        actor_role=current_role,
                    )
                sync_usage_to_vault_silently("record factcheck image ocr api usage")
                extracted_fc = normalize_article_paragraphs(str(_img_res.get("body") or "").strip())
                inferred_title = str(_img_res.get("title") or "").strip() or Path(_fc_incoming.name).stem
                inferred_media = str(_img_res.get("media") or "").strip()
                if not extracted_fc:
                    raise ValueError("이미지에서 기사 본문 텍스트를 찾지 못했습니다. 해상도가 선명한 이미지를 올려주세요.")
            else:
                extracted_fc = normalize_article_paragraphs(
                    _extract_upload_text(_fc_incoming.name, _fc_raw_bytes, "").strip()
                )
                inferred_title = Path(_fc_incoming.name).stem
                inferred_media = ""
            st.session_state["fc_attached_file"] = {"name": _fc_incoming.name, "text": extracted_fc}
            st.session_state["fc_article_date"] = ""
            st.session_state["fc_article_title"] = inferred_title
            st.session_state["fc_article_media"] = inferred_media
            st.session_state["fc_article_body"] = extracted_fc
            st.session_state["fc_title_edit"] = inferred_title
            st.session_state["fc_media_edit"] = inferred_media
            st.session_state["fc_body_edit"] = extracted_fc
            st.session_state["fc_body_extracted"] = True
            st.session_state.pop("last_factcheck_result", None)
            if fc_replaced is not None:
                st.session_state["fc_replace_nonce"] = _fc_rep_nonce + 1
            else:
                st.session_state["fc_uploader_nonce"] = _fc_up_nonce + 1
            st.rerun()
        except Exception as exc:
            st.error(f"파일 본문 추출 실패: {exc}")

    _fc_url_clean = fc_url.strip()
    _fc_looks_like_url = bool(
        _fc_url_clean
        and (
            _fc_url_clean.startswith(("http://", "https://", "www."))
            or "http://" in _fc_url_clean
            or "https://" in _fc_url_clean
        )
    )
    _fc_auto_fetch_url = (
        _fc_looks_like_url
        and _fc_url_clean != str(st.session_state.get("_fc_last_fetched_url", "") or "")
    )

    if fc_load_clicked or _fc_auto_fetch_url:
        if _fc_url_clean:
            st.session_state["_fc_last_fetched_url"] = _fc_url_clean
            with st.spinner("기사 본문을 추출하는 중..."):
                fetched_art = fetch_article_from_url(_fc_url_clean)
            if fetched_art.ok:
                _norm_fc_body = normalize_article_paragraphs(fetched_art.body)
                st.session_state["fc_article_title"] = fetched_art.title
                st.session_state["fc_article_media"] = fetched_art.media
                st.session_state["fc_article_body"] = _norm_fc_body
                st.session_state["fc_title_edit"] = fetched_art.title
                st.session_state["fc_media_edit"] = fetched_art.media
                st.session_state["fc_body_edit"] = _norm_fc_body
                st.session_state["fc_body_extracted"] = True
                st.session_state["_fc_fetch_feedback"] = ("success", fetched_art.message)
                st.session_state["fc_article_date"] = str(getattr(fetched_art, "published", "") or "")
                st.session_state.pop("last_factcheck_result", None)
                st.rerun()
            else:
                _norm_fc_body = normalize_article_paragraphs(fetched_art.body or "")
                st.session_state["fc_article_title"] = fetched_art.title or ""
                st.session_state["fc_article_media"] = fetched_art.media or ""
                st.session_state["fc_article_body"] = _norm_fc_body
                st.session_state["fc_title_edit"] = fetched_art.title or ""
                st.session_state["fc_media_edit"] = fetched_art.media or ""
                st.session_state["fc_body_edit"] = _norm_fc_body
                st.session_state["fc_body_extracted"] = True
                st.session_state["_fc_fetch_feedback"] = ("warning", fetched_art.message)
                st.session_state["fc_article_date"] = str(getattr(fetched_art, "published", "") or "")
                st.rerun()
        elif _fc_att:
            inferred_title = Path(str(_fc_att.get("name") or "")).stem
            extracted_fc = normalize_article_paragraphs(str(_fc_att.get("text") or ""))
            st.session_state["fc_article_title"] = inferred_title
            st.session_state["fc_article_media"] = ""
            st.session_state["fc_article_body"] = extracted_fc
            st.session_state["fc_title_edit"] = inferred_title
            st.session_state["fc_media_edit"] = ""
            st.session_state["fc_body_edit"] = extracted_fc
            st.session_state["fc_body_extracted"] = True
            st.session_state["_fc_fetch_feedback"] = ("success", f"파일 본문 추출 완료 ({len(extracted_fc):,}자)")
            st.session_state.pop("last_factcheck_result", None)
            st.rerun()
        elif fc_load_clicked:
            st.warning("URL을 입력하거나 파일을 선택한 뒤 본문 추출을 누르세요.")

    _fc_fb = st.session_state.pop("_fc_fetch_feedback", None)
    if isinstance(_fc_fb, tuple) and len(_fc_fb) == 2:
        if _fc_fb[0] == "success":
            st.success(_fc_fb[1])
        else:
            st.warning(_fc_fb[1])

    _fc_show_extracted = bool(st.session_state.get("fc_body_extracted", False))
    if _fc_show_extracted:
        st.session_state.setdefault("fc_title_edit", st.session_state.get("fc_article_title", ""))
        st.session_state.setdefault("fc_media_edit", st.session_state.get("fc_article_media", ""))
        st.session_state.setdefault("fc_body_edit", st.session_state.get("fc_article_body", ""))
        fc_t1, fc_t2 = st.columns([2.5, 1.2])
        with fc_t1:
            fc_title = st.text_input(
                "제목",
                placeholder="제목",
                key="fc_title_edit",
                label_visibility="collapsed",
            )
        with fc_t2:
            fc_media = st.text_input(
                "매체명",
                placeholder="매체명",
                key="fc_media_edit",
                label_visibility="collapsed",
            )

        fc_body = st.text_area(
            "내용",
            placeholder="내용",
            height="content",
            key="fc_body_edit",
            label_visibility="collapsed",
        )
    else:
        fc_title = str(st.session_state.get("fc_article_title", "") or "")
        fc_media = str(st.session_state.get("fc_article_media", "") or "")
        fc_body = str(st.session_state.get("fc_article_body", "") or "")

    fc_request = st.text_area(
        "요청내용",
        placeholder="요청내용",
        height="content",
        key="fc_request_edit",
        label_visibility="collapsed",
    )

    def _reset_tab2_factcheck() -> None:
        _clear_persisted_keys(
            "fc_url_input",
            "fc_title_edit",
            "fc_media_edit",
            "fc_body_edit",
            "fc_request_edit",
        )
        st.session_state["fc_url_input"] = ""
        st.session_state["_fc_last_fetched_url"] = ""
        st.session_state["fc_article_date"] = ""
        st.session_state.pop("_fc_fetch_feedback", None)
        st.session_state["fc_request_edit"] = ""
        st.session_state["fc_article_title"] = ""
        st.session_state["fc_article_media"] = ""
        st.session_state["fc_article_body"] = ""
        st.session_state["fc_title_edit"] = ""
        st.session_state["fc_media_edit"] = ""
        st.session_state["fc_body_edit"] = ""
        st.session_state["fc_body_extracted"] = False
        st.session_state["fc_uploader_nonce"] = int(st.session_state.get("fc_uploader_nonce", 0)) + 1
        st.session_state.pop("fc_attached_file", None)
        st.session_state.pop("last_factcheck_result", None)

    fc_act_l, fc_act_r = st.columns([4.6, 0.85], vertical_alignment="center")
    with fc_act_l:
        fc_btn_slot = st.empty()
        fc_run_clicked = fc_btn_slot.button(
            "실행",
            type="primary",
            use_container_width=True,
            disabled=budget_status.is_hard_capped or not fc_body.strip(),
            key="fc_run_btn",
        )
    with fc_act_r:
        st.button(
            "초기화",
            key="tab2_reset_btn",
            use_container_width=True,
            on_click=_reset_tab2_factcheck,
        )
    if fc_run_clicked:
        if not secrets.gemini_api_key:
            st.error("GEMINI_API_KEY가 설정되지 않았습니다.")
        else:
            try:
                _render_busy_progress(fc_btn_slot, "실행", 0)
                _fc_req_clean = fc_request.strip()
                _fc_query_seed = (
                    f"[제목] {fc_title}\n[확인 요청] {_fc_req_clean}\n[본문]\n{fc_body[:4500]}"
                    if _fc_req_clean
                    else f"[제목] {fc_title}\n[본문]\n{fc_body[:4500]}"
                )
                try:
                    plan, _fc_flash_cost = pr_engine.analyze_query_with_flash(
                        query=_fc_query_seed,
                        issue_tag="팩트체크",
                        tone="중립",
                        actor_role=current_role,
                        max_keywords=16,
                    )
                except Exception:
                    plan = local_analyze_query(_fc_query_seed, "기타", "중립")
                    _fc_flash_cost = 0.0
                # 기사 전체 본문·제목·요청내용에서 공시·계약·주석·IR 대조 키워드를 복합어 분해와 함께 폭넓게 보강
                plan.keywords = extract_factcheck_keywords(
                    fc_title,
                    fc_body,
                    _fc_req_clean,
                    extra_keywords=plan.keywords,
                    max_keywords=60,
                )
                _render_busy_progress(fc_btn_slot, "실행", 25)
                ctx = build_selective_context(
                    db,
                    crypto,
                    stock_code=stock_code,
                    query=(
                        f"{fc_title}\n{_fc_req_clean}\n{fc_body[:8000]}"
                        if _fc_req_clean
                        else f"{fc_title}\n{fc_body[:8000]}"
                    ),
                    issue_tag="",
                    analysis=plan,
                    decrypted_archives=get_session_decrypted_archives(),
                    fact_check_mode=True,
                    dart_client=dart_client,
                )
                guidelines = db.get_guidelines(crypto)
                _render_busy_progress(fc_btn_slot, "실행", 55)
                fc_res, fc_meta = pr_engine.fact_check_article(
                    article_title=fc_title.strip(),
                    article_body=fc_body.strip(),
                    context_bundle=ctx,
                    guidelines=guidelines,
                    focus_request=_fc_req_clean,
                    actor_role=current_role,
                )
                fc_meta["cost_usd"] = float(fc_meta.get("cost_usd", 0.0)) + float(_fc_flash_cost or 0.0)
                _render_busy_progress(fc_btn_slot, "실행", 85)
                # 팩트체크 완료 즉시 아카이브에 자동 암호화 저장
                fc_items_auto = fc_res.get("items", [])
                corr_draft_auto = fc_res.get("correction_request_draft", "")
                detail_lines_auto = "\n".join(
                    f"- [{it.get('severity')}] 원문: {it.get('original_phrase')} -> 팩트: {it.get('corrected_fact')} ({it.get('source')})"
                    for it in fc_items_auto
                )
                src_label = (
                    fc_url.strip()
                    or (f"파일: {_fc_att['name']}" if _fc_att else "직접 입력")
                )
                saved_fc_aid = db.add_qa_archive(
                    crypto,
                    query=f"[팩트체크] {fc_title.strip() or fc_url.strip() or '기사 대조'}",
                    issue_tag="사건/사고/민원",
                    tone="부정",
                    status="검토 초안",
                    basic_comment=corr_draft_auto or fc_res.get("overall_summary", ""),
                    short_comment=fc_res.get("overall_summary", ""),
                    risk_comment=detail_lines_auto,
                    checkpoints=detail_lines_auto,
                    citations=f"- 출처: {src_label}",
                    memo=f"매체: {fc_media.strip() or '-'} | 검출: {len(fc_items_auto)}건",
                    author_role=current_role,
                )
                sync_vault_after_mutation(f"auto-save article factcheck #{saved_fc_aid}")
                _render_busy_progress(fc_btn_slot, "실행", 100)
                _fc_claims_out = list(fc_res.get("claims") or [])
                _fc_rnos_out = sorted(
                    {
                        *{str(r) for cl in _fc_claims_out for r in (cl.get("source_rcept_nos") or []) if str(r).strip()},
                        *{str(d.get("rcept_no") or "").strip() for d in (ctx.disclosures or []) if str(d.get("rcept_no") or "").strip()},
                        *{str(n.get("rcept_no") or "").strip() for n in (ctx.disclosure_notes or []) if str(n.get("rcept_no") or "").strip()},
                        *{str(c.get("rcept_no") or "").strip() for c in (getattr(ctx, "contract_matches", None) or []) if str(c.get("rcept_no") or "").strip()},
                    }
                )
                _fc_src_labels = db.get_disclosure_labels(_fc_rnos_out)
                st.session_state["last_factcheck_result"] = {
                    "published": str(st.session_state.get("fc_article_date", "") or ""),
                    "source_labels": _fc_src_labels,
                    "saved_archive_id": saved_fc_aid,
                    "url": fc_url.strip(),
                    "title": fc_title.strip(),
                    "media": fc_media.strip(),
                    "body": fc_body.strip(),
                    "result": fc_res,
                    "meta": fc_meta,
                    "matched_disclosures": [
                        {
                            "rcept_no": str(d.get("rcept_no", "")),
                            "rcept_dt": str(d.get("rcept_dt", "")),
                            "report_nm": str(d.get("report_nm", "")),
                            "dart_url": str(d.get("dart_url", "")),
                        }
                        for d in (ctx.disclosures or [])
                    ],
                    "matched_notes": [
                        {
                            "rcept_no": str(n.get("rcept_no", "")),
                            "rcept_dt": str(n.get("rcept_dt", "")),
                            "report_nm": str(n.get("report_nm", "")),
                            "section_title": str(n.get("section_title", "")),
                        }
                        for n in (ctx.disclosure_notes or [])
                    ],
                    "matched_contracts": [
                        {
                            "rcept_no": str(c.get("rcept_no", "")),
                            "rcept_dt": str(c.get("rcept_dt", "")),
                            "contract_name": str(c.get("contract_name", "") or c.get("report_nm", "")),
                            "partner": str(c.get("partner", "")),
                            "final_eok": round(float(c.get("final_krw", 0)) / 1e8, 2),
                            "delta_ex_vat_eok": round(float(c.get("delta_ex_vat_krw", 0)) / 1e8, 2),
                            "dart_url": str(c.get("dart_url", "")),
                        }
                        for c in (getattr(ctx, "contract_matches", None) or [])
                    ],
                    "matched_refs": [
                        {
                            "id": int(r.get("id")) if r.get("id") else None,
                            "doc_type": str(r.get("doc_type", "")),
                            "title": str(r.get("title", "")),
                            "release_date": str(r.get("release_date", "") or r.get("uploaded_at", "")),
                        }
                        for r in (ctx.reference_snippets or [])
                    ],
                    "matched_archives": [
                        {
                            "id": int(a.get("id")) if a.get("id") else None,
                            "updated_at": str(a.get("updated_at", "")),
                            "status": str(a.get("status", "")),
                            "query": str(a.get("query", "")),
                        }
                        for a in (ctx.archive_snippets or [])
                    ],
                    "matched_fin_count": len(ctx.financials or []),
                    "claims": _fc_claims_out,
                }
                st.session_state["tab2_fc_ext_hist_page"] = 1
                st.rerun()
            except BudgetHardCapError as exc:
                st.error(str(exc))
            except Exception as exc:
                st.error(f"기사 팩트체크 오류: {exc}")

    last_fc = st.session_state.get("last_factcheck_result")
    if last_fc:
        fc_res = last_fc["result"]
        fc_meta = last_fc["meta"]
        fc_items = fc_res.get("items", [])
        fc_contracts_used = last_fc.get("matched_contracts") or []
        fc_discs_used = last_fc.get("matched_disclosures") or []
        fc_notes_used = last_fc.get("matched_notes") or []
        fc_refs_used = last_fc.get("matched_refs") or []
        fc_arch_used = last_fc.get("matched_archives") or []
        fc_fin_cnt = int(last_fc.get("matched_fin_count") or 0)

        st.divider()
        st.markdown("### 팩트체크 결과")
        st.caption(
            f"검출 항목: {len(fc_items)}건 · 계약 공시: {len(fc_contracts_used)}건 · "
            f"일반 공시: {len(fc_discs_used)}건 · 주석·원문: {len(fc_notes_used)}건 · "
            f"업로드·IR 자료: {len(fc_refs_used)}건 · 재무: {fc_fin_cnt}건 · "
            f"모델: `{fc_meta.get('model_id')}` · 추정 비용 ${fc_meta.get('cost_usd', 0.0):.4f}"
        )

        if fc_contracts_used or fc_discs_used or fc_notes_used or fc_refs_used:
            with st.expander(
                f"대조에 사용된 공시·주석·IR 자료 보기 "
                f"(계약 {len(fc_contracts_used)}건 / 공시 {len(fc_discs_used)}건 / 주석 {len(fc_notes_used)}건 / 업로드·IR {len(fc_refs_used)}건)",
                expanded=False,
            ):
                if fc_contracts_used:
                    st.markdown("**대조 단일판매·공급계약체결 공시 (동일 계약 최신 기재정정 기준)**")
                    for _c in fc_contracts_used:
                        _cdt = _c.get("rcept_dt", "")
                        _cdt_f = f"{_cdt[:4]}-{_cdt[4:6]}-{_cdt[6:8]}" if len(_cdt) == 8 else _cdt
                        _curl = _c.get("dart_url", "")
                        _cname = _c.get("contract_name", "")
                        _cpart = _c.get("partner", "")
                        _cfinal = _c.get("final_eok", 0)
                        _cdelta = _c.get("delta_ex_vat_eok", 0)
                        _cmeta = f"상대: {_cpart} · 최종: {_cfinal:,.1f}억 · 신규/증액(부가세제외): {_cdelta:+,.1f}억"
                        if _curl:
                            st.markdown(f"- [{_cdt_f}] [{_cname}]({_curl}) ({_cmeta})")
                        else:
                            st.markdown(f"- [{_cdt_f}] {_cname} ({_cmeta})")
                if fc_discs_used:
                    st.markdown("**선별 일반·정기 공시**")
                    for _d in fc_discs_used:
                        _dt = _d.get("rcept_dt", "")
                        _dt_f = f"{_dt[:4]}-{_dt[4:6]}-{_dt[6:8]}" if len(_dt) == 8 else _dt
                        _url = _d.get("dart_url", "")
                        if _url:
                            st.markdown(f"- [{_dt_f}] [{_d.get('report_nm', '')}]({_url})")
                        else:
                            st.markdown(f"- [{_dt_f}] {_d.get('report_nm', '')}")
                if fc_notes_used:
                    st.markdown("**대조 사업보고서 주석·공시 원문**")
                    for _n in fc_notes_used:
                        _ndt = _n.get("rcept_dt", "")
                        _ndt_f = f"{_ndt[:4]}-{_ndt[4:6]}-{_ndt[6:8]}" if len(_ndt) == 8 else _ndt
                        st.markdown(f"- [{_ndt_f}] {_n.get('report_nm', '')} — {_n.get('section_title', '')}")
                if fc_refs_used:
                    st.markdown("**대조 업로드·IR 자료**")
                    for _ri, _r in enumerate(fc_refs_used):
                        _r_id = _r.get("id")
                        _r_lbl = f"[{_r.get('doc_type', '')} | {_r.get('release_date', '')}] {_r.get('title', '')}"
                        if _r_id:
                            if st.button(_escape_btn_label(_r_lbl), key=f"fc_used_ref_{_r_id}_{_ri}", type="tertiary"):
                                _rd_open = db.get_reference_doc(crypto, int(_r_id))
                                if _rd_open:
                                    open_ref_doc_dialog(_rd_open)
                        else:
                            st.markdown(f"- {_r_lbl}")
                if fc_arch_used:
                    st.markdown("**대조 코멘트 DB**")
                    for _ai, _a in enumerate(fc_arch_used):
                        _a_id = _a.get("id")
                        _a_lbl = f"[{str(_a.get('updated_at', ''))[:10]} | {_a.get('status', '')}] {str(_a.get('query', ''))[:60]}"
                        if _a_id:
                            if st.button(_escape_btn_label(_a_lbl), key=f"fc_used_arch_{_a_id}_{_ai}", type="tertiary"):
                                _arch_open = next(
                                    (it for it in get_session_decrypted_archives() if int(it.get("id", 0)) == int(_a_id)),
                                    None,
                                )
                                if _arch_open:
                                    open_comment_view_dialog(_arch_open)
                        else:
                            st.markdown(f"- {_a_lbl}")

        if last_fc.get("title"):
            st.markdown(f"**기사 제목:** {last_fc['title']}" + (f" ({last_fc['media']})" if last_fc.get("media") else ""))

        _fc_doc_sources: list[dict[str, Any]] = []
        for _c in fc_contracts_used:
            _fc_doc_sources.append(
                {
                    "kind": "dart",
                    "rcept_no": _c.get("rcept_no", ""),
                    "rcept_dt": _c.get("rcept_dt", ""),
                    "report_nm": _c.get("contract_name", ""),
                    "url": _c.get("dart_url", ""),
                }
            )
        for _d in fc_discs_used:
            _fc_doc_sources.append(
                {
                    "kind": "dart",
                    "rcept_no": _d.get("rcept_no", ""),
                    "rcept_dt": _d.get("rcept_dt", ""),
                    "report_nm": _d.get("report_nm", ""),
                    "url": _d.get("dart_url", ""),
                }
            )
        for _n in fc_notes_used:
            _nrno = str(_n.get("rcept_no", "") or "").strip()
            _fc_doc_sources.append(
                {
                    "kind": "dart",
                    "rcept_no": _nrno,
                    "rcept_dt": _n.get("rcept_dt", ""),
                    "report_nm": _n.get("report_nm", ""),
                    "url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={_nrno}" if _nrno else "",
                }
            )
        for _r in fc_refs_used:
            _fc_doc_sources.append(
                {
                    "kind": "ref",
                    "id": _r.get("id"),
                    "doc_type": _r.get("doc_type", ""),
                    "title": _r.get("title", ""),
                    "release_date": _r.get("release_date", ""),
                }
            )
        for _a in fc_arch_used:
            _fc_doc_sources.append(
                {
                    "kind": "archive",
                    "id": _a.get("id"),
                    "updated_at": _a.get("updated_at", ""),
                    "status": _a.get("status", ""),
                }
            )
        try:
            _hdr_host = str(st.context.headers.get("Host") or "").strip()
            _otr_base_url = (
                f"http://{_hdr_host}"
                if _hdr_host.startswith(("localhost", "127.0.0.1"))
                else (f"https://{_hdr_host}" if _hdr_host else "https://ontherecord-pr.streamlit.app")
            )
        except Exception:
            _otr_base_url = "https://ontherecord-pr.streamlit.app"

        _fc_claims_show = list(fc_res.get("claims") or [])
        if _fc_claims_show:
            _fc_vc = count_verdicts(_fc_claims_show)
            st.markdown(
                f"**주장 {len(_fc_claims_show)}건** · 불일치 {_fc_vc['불일치']} · 일치 {_fc_vc['일치']} · "
                f"일부 확인 {_fc_vc['일부 확인']} · 공시에서 확인 안 됨 {_fc_vc['공시에서 확인 안 됨']}"
            )
            _fc_report_html = build_factcheck_report_html(
                title=str(last_fc.get("title") or ""),
                media=str(last_fc.get("media") or ""),
                url=str(last_fc.get("url") or ""),
                published=str(last_fc.get("published") or ""),
                article_body=str(last_fc.get("body") or ""),
                claims=_fc_claims_show,
                source_labels=last_fc.get("source_labels") or {},
                summary=str(fc_res.get("overall_summary") or ""),
                correction=str(fc_res.get("correction_request_draft") or ""),
                doc_sources=_fc_doc_sources,
                app_base_url=_otr_base_url,
            )
            components.html(_fc_report_html, height=1100, scrolling=True)
        else:
            unmatched_items = render_fact_check_redline(last_fc["body"], fc_items)

            if unmatched_items:
                st.warning("본문 내 정확히 일치하지 않아 별도 표시된 항목:")
                for um in unmatched_items:
                    st.markdown(
                        f"- ~~{um.get('original_phrase', '')}~~ "
                        f"<span style='color:#DC2626;font-weight:700;'>[{um.get('corrected_fact', '')}]</span>",
                        unsafe_allow_html=True,
                    )

            st.markdown("#### 1. 팩트체크 총평")
            st.info(fc_res.get("overall_summary", "특이 불일치 사항 없음"))

            if fc_items:
                st.markdown("#### 2. 항목별 대조 상세표")
                fc_table = [
                    {
                        "유형": it.get("severity", ""),
                        "기사 원문": it.get("original_phrase", ""),
                        "DB 확인 팩트": it.get("corrected_fact", ""),
                        "근거 출처": it.get("source", ""),
                        "설명": it.get("explanation", ""),
                    }
                    for it in fc_items
                ]
                st.dataframe(pd.DataFrame(fc_table), use_container_width=True, hide_index=True)

        corr_draft = fc_res.get("correction_request_draft", "")
        if corr_draft:
            render_comment_card(
                title="3. 기자·데스크 정정 및 사실 보완 요청 문안",
                subtitle="감정 배제 · 팩트 중심 전달용",
                body=corr_draft,
                variant="risk",
                copy_label="정정 요청 문안 복사",
                copy_key="fc_corr_draft",
            )

        # 팩트체크 결과값 파일 저장·다운로드 (결과 전체를 텍스트 파일로 보관)
        _fc_file_lines: list[str] = [
            f"[팩트체크 결과] {last_fc.get('title') or '(제목 없음)'}",
            f"매체: {last_fc.get('media') or '-'} | URL: {last_fc.get('url') or '-'}",
            f"검출 항목: {len(fc_items)}건",
            "",
            "1. 팩트체크 총평",
            str(fc_res.get("overall_summary", "") or "특이 불일치 사항 없음"),
            "",
            "2. 항목별 대조 상세",
        ]
        for _i_fc, _it_fc in enumerate(fc_items, start=1):
            _fc_file_lines.extend(
                [
                    f"{_i_fc}. [{_it_fc.get('severity', '')}] 기사 원문: {_it_fc.get('original_phrase', '')}",
                    f"   확인 팩트: {_it_fc.get('corrected_fact', '')}",
                    f"   근거 출처: {_it_fc.get('source', '')}",
                    f"   설명: {_it_fc.get('explanation', '')}",
                ]
            )
        if not fc_items:
            _fc_file_lines.append("특이 불일치 항목 없음")
        if corr_draft:
            _fc_file_lines.extend(["", "3. 정정 및 사실 보완 요청 문안", str(corr_draft)])
        _fc_file_text = "\n".join(_fc_file_lines)
        _fc_file_stem = _re_mod.sub(r'[\\/:*?"<>|]+', "_", f"팩트체크결과_{last_fc.get('title') or '기사'}")[:80]
        _fc_pdf_bytes = build_factcheck_report_pdf(
            title=str(last_fc.get("title") or ""),
            media=str(last_fc.get("media") or ""),
            url=str(last_fc.get("url") or ""),
            published=str(last_fc.get("published") or ""),
            article_body=str(last_fc.get("body") or ""),
            claims=_fc_claims_show,
            source_labels=last_fc.get("source_labels") or {},
            summary=str(fc_res.get("overall_summary") or ""),
            correction=str(corr_draft or ""),
            legacy_items=fc_items,
            doc_sources=_fc_doc_sources,
            app_base_url=_otr_base_url,
        )
        with st.container(key="otr_fc_result_actions"):
            fcr_c1, fcr_c2 = st.columns([1, 1], vertical_alignment="center")
            with fcr_c1:
                st.download_button(
                    "",
                    data=_fc_pdf_bytes,
                    file_name=f"{_fc_file_stem}.pdf",
                    mime="application/pdf",
                    icon=":material/download:",
                    help="결과 파일 PDF 다운로드",
                    key="fc_result_download",
                    use_container_width=True,
                )
            with fcr_c2:
                if st.button(
                    "",
                    icon=":material/save:",
                    help="결과 파일 DB 저장 (파일 리스트 등록)",
                    key="fc_result_save_file",
                    use_container_width=True,
                ):
                    _fc_doc_id = db.add_reference_doc(
                        crypto,
                        title=f"[팩트체크 결과] {last_fc.get('title') or '기사'}"[:120],
                        doc_type="기타",
                        filename=f"{_fc_file_stem}.pdf",
                        content=_fc_file_text,
                        uploaded_by=current_role,
                        media_outlet=str(last_fc.get("media") or ""),
                        doc_date=datetime.now(KST).strftime("%Y-%m-%d"),
                        attachments=[
                            {
                                "name": f"{_fc_file_stem}.pdf",
                                "mime": "application/pdf",
                                "size": len(_fc_pdf_bytes),
                                "data_b64": base64.b64encode(_fc_pdf_bytes).decode("ascii"),
                            }
                        ],
                    )
                    sync_vault_after_mutation(f"save factcheck result file #{_fc_doc_id}")
                    st.success("팩트체크 결과 PDF 파일이 파일 리스트(기타)에 저장되었습니다.")

        if last_fc.get("saved_archive_id"):
            st.success(f"팩트체크 결과가 아카이브(#{last_fc['saved_archive_id']})에 자동 암호화 저장되었습니다.")

    render_accumulated_history_table(
        get_unified_external_response_items(),
        section_title="외부 대응 리스트",
        mode="unified",
        state_prefix="tab2_fc_ext_hist",
        page_size=10,
    )


# ======================================================================
# [탭 4] 데이터 검색 (DB 전체 통합 검색: 공시 · 사업보고서 주석 · 재무 · 업로드 자료 · 아카이브)
# ======================================================================
def _extract_keyword_snippet(text: str, keyword: str, radius: int = 180) -> str:
    clean = " ".join((text or "").split())
    if not clean:
        return ""
    tokens = [t.strip().lower() for t in (keyword or "").split() if t.strip()]
    if not tokens:
        return clean[: radius * 2] + ("..." if len(clean) > radius * 2 else "")
    low = clean.lower()
    pos = -1
    for tok in tokens:
        idx = low.find(tok)
        if idx != -1:
            pos = idx
            break
    if pos == -1:
        return clean[: radius * 2] + ("..." if len(clean) > radius * 2 else "")
    start = max(0, pos - radius)
    end = min(len(clean), pos + radius)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(clean) else ""
    return f"{prefix}{clean[start:end]}{suffix}"


with tab_search:
    if st.session_state.get("tab5_db_scope") in ("사업보고서 본문·주석", "재무제표"):
        st.session_state["tab5_db_scope"] = "공시"
    elif st.session_state.get("tab5_db_scope") == "아카이브":
        st.session_state["tab5_db_scope"] = "코멘트"

    with st.container(key="tab4_scope_wrap"):
        ds_scope = st.radio(
            "검색 대상",
            ["전체 통합", "공시", "업로드 자료", "코멘트", "Open Dart 브리핑 · 예상 Q&A"],
            horizontal=True,
            key="tab5_db_scope",
        )

    if ds_scope == "Open Dart 브리핑 · 예상 Q&A":
        sc_opt1, sc_opt2 = st.columns(2)
        with sc_opt1:
            auto_brief_opt = st.checkbox(
                "오늘 이후 신규 이슈 공시 자동 브리핑·예상 Q&A 생성",
                value=True,
                disabled=budget_status.is_hard_capped or not bool(secrets.gemini_api_key),
                key="tab5_auto_brief_opt",
            )
        with sc_opt2:
            ai_sum_opt = st.checkbox(
                "신규 공시 Flash 1줄 요약 동시 생성",
                value=False,
                disabled=budget_status.is_hard_capped or not bool(secrets.gemini_api_key),
                key="tab5_ai_sum_opt",
            )

        sb1, sb2, sb3 = st.columns(3)
        with sb1:
            if st.button("DART 공시 수동 동기화 (14일+주석)", type="primary", use_container_width=True, key="tab5_sync_btn"):
                if not secrets.dart_api_key:
                    st.error("DART_API_KEY가 설정되지 않았습니다.")
                else:
                    with st.spinner("Open DART에서 최근 14일 공시, 재무 및 사업보고서 주석을 수동 동기화하는 중..."):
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
                        msg = rep.message
                        if auto_brief_opt:
                            with st.spinner("오늘 이후 신규 이슈 공시 자동 브리핑 및 예상 Q&A 작성 중..."):
                                briefed = auto_brief_new_today_disclosures(max_items=3)
                            if briefed:
                                msg += f" / 자동 브리핑 {len(briefed)}건 생성 완료"
                        st.success(msg)
                        st.rerun()
                    else:
                        st.error(rep.message)
        with sb2:
            if st.button("DART 전체 기간 공시·주석 구축", use_container_width=True, key="tab5_full_btn"):
                if not secrets.dart_api_key:
                    st.error("DART_API_KEY가 설정되지 않았습니다.")
                else:
                    with st.spinner(f"{company_name}({stock_code}) 1999년~현재 전체 공시·재무·주석을 수집하는 중..."):
                        rep_full = dart_client.sync_full_history(db, stock_code=stock_code, company_name=company_name)
                    if rep_full.ok:
                        st.success(rep_full.message)
                        st.rerun()
                    else:
                        st.error(rep_full.message)
        with sb3:
            if st.button("사업보고서 주석·계약 본문 수집", use_container_width=True, key="tab5_notes_btn"):
                if not secrets.dart_api_key:
                    st.error("DART_API_KEY가 설정되지 않았습니다.")
                else:
                    with st.spinner("최근 사업보고서 본문·주석 및 전체 기간 단일판매·소송 본문을 수집하는 중..."):
                        added_n = dart_client.sync_periodic_notes(db, stock_code, max_reports=6)
                        added_cl, rem_cl = dart_client.sync_all_contract_and_lawsuit_notes(
                            db,
                            stock_code,
                            max_batch=80,
                            time_budget_sec=90.0,
                        )
                    st.success(
                        f"사업보고서 본문·주석 {added_n}섹션, 단일판매·소송 본문 {added_cl}건을 추가 저장했습니다. "
                        f"(누적 {db.count_disclosure_notes(stock_code)}섹션"
                        + (f", 미수집 잔여 {rem_cl}건 — 다시 누르시면 이어서 수집" if rem_cl > 0 else ", 전체 수집 완료")
                        + ")"
                    )
                    st.rerun()

        st.divider()

        all_briefings = db.list_disclosure_briefings(crypto, stock_code, limit=MAX_PAGE_SIZE)
        today_unbriefed, _ = db.search_disclosures(
            stock_code=stock_code,
            start_date=today_kst_yyyymmdd,
            only_watch=True,
            page=1,
            page_size=10,
        )
        pending_today = [d for d in today_unbriefed if not db.get_disclosure_briefing(crypto, d["rcept_no"])]
        if pending_today:
            st.warning(
                f"[신규 이슈 공시 감지] 오늘({today_kst_iso}) 이후 접수된 미브리핑 이슈 공시가 {len(pending_today)}건 있습니다."
            )
            if st.button(
                f"오늘 신규 이슈 공시 {len(pending_today)}건 일괄 브리핑 및 예상 Q&A 작성 (Pro)",
                type="primary",
                use_container_width=True,
                disabled=budget_status.is_hard_capped or not bool(secrets.gemini_api_key),
                key="tab5_brief_today_all",
            ):
                with st.spinner("오늘 신규 이슈 공시를 분석하고 브리핑·예상 Q&A를 작성하는 중..."):
                    done_list = auto_brief_new_today_disclosures(max_items=5)
                st.success(f"{len(done_list)}건의 신규 공시 브리핑 및 예상 Q&A가 완료되었습니다.")
                st.rerun()

        if all_briefings:
            with st.expander(f"최근 작성된 공시·업로드 자료 이슈 브리핑 모아보기 ({len(all_briefings)}건)", expanded=False):
                for br in all_briefings:
                    bdt = br["rcept_dt"]
                    bdt_fmt = f"{bdt[:4]}-{bdt[4:6]}-{bdt[6:8]}" if len(bdt) == 8 else bdt
                    src_url = (
                        ""
                        if br["rcept_no"].startswith("upload:")
                        else f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={br['rcept_no']}"
                    )
                    with st.expander(f"[위험도:{br['risk_level']}] [{bdt_fmt}] {br['report_nm']}", expanded=False):
                        render_briefing_block(br, source_url=src_url, key_prefix=f"allbr_{br['rcept_no']}")

        def _reset_tab4_dart_search() -> None:
            _clear_persisted_keys("tab5_kw", "tab5_ty", "tab5_only_watch", "tab5_use_dt")
            st.session_state["tab5_kw"] = ""
            st.session_state["tab5_ty"] = "공시유형"
            st.session_state["tab5_only_watch"] = False
            st.session_state["tab5_use_dt"] = False
            st.session_state["tab6_dart_page"] = 1

        dk1, dk2, dk3 = st.columns([3.8, 0.75, 0.75], vertical_alignment="center")
        with dk1:
            d_kw = st.text_input(
                "공시명 요약·키워드 검색",
                placeholder="공시명 요약·키워드 검색",
                key="tab5_kw",
                label_visibility="collapsed",
            )
        with dk2:
            if st.button("검색", key="tab5_kw_search_btn", use_container_width=True):
                st.session_state["tab6_dart_page"] = 1
        with dk3:
            st.button(
                "초기화",
                key="tab5_kw_reset_btn",
                use_container_width=True,
                on_click=_reset_tab4_dart_search,
            )

        df1, df2, df3 = st.columns([1.4, 1.2, 1.2], vertical_alignment="center")
        with df1:
            d_ty = st.selectbox(
                "공시유형",
                ["공시유형", "전체"] + list(PBLNTF_TYPE_LABELS.values()),
                index=0,
                key="tab5_ty",
                label_visibility="collapsed",
            )
        with df2:
            d_only_watch = st.checkbox("이슈·고관심 공시만", value=False, key="tab5_only_watch")
        with df3:
            d_use_dt = st.checkbox("접수일 기간 필터", value=False, key="tab5_use_dt")

        d_ty_query = "전체" if d_ty == "공시유형" else d_ty

        d_start = ""
        d_end = ""
        if d_use_dt:
            ddc1, ddc2 = st.columns(2)
            with ddc1:
                d_start = st.date_input("시작일", value=date.today() - timedelta(days=365), key="tab5_s").strftime("%Y%m%d")
            with ddc2:
                d_end = st.date_input("종료일", value=date.today(), key="tab5_e").strftime("%Y%m%d")

        dart_filter_sig = f"{d_kw}|{d_ty_query}|{d_only_watch}|{d_start}|{d_end}"
        if st.session_state.get("tab6_dart_filter_sig") != dart_filter_sig:
            st.session_state["tab6_dart_filter_sig"] = dart_filter_sig
            st.session_state["tab6_dart_page"] = 1

        dart_page_size = 10
        dart_cur_page = max(1, int(st.session_state.get("tab6_dart_page", 1)))
        disclosures, disc_total = db.search_disclosures(
            stock_code=stock_code,
            keyword=d_kw,
            pblntf_ty=d_ty_query,
            start_date=d_start,
            end_date=d_end,
            only_watch=d_only_watch,
            page=dart_cur_page,
            page_size=dart_page_size,
        )
        dart_total_pages = max(1, (disc_total + dart_page_size - 1) // dart_page_size)
        if dart_cur_page > dart_total_pages:
            dart_cur_page = dart_total_pages
            st.session_state["tab6_dart_page"] = dart_cur_page
            disclosures, disc_total = db.search_disclosures(
                stock_code=stock_code,
                keyword=d_kw,
                pblntf_ty=d_ty_query,
                start_date=d_start,
                end_date=d_end,
                only_watch=d_only_watch,
                page=dart_cur_page,
                page_size=dart_page_size,
            )

        existing_briefings = {b["rcept_no"]: b for b in all_briefings}
        dart_start_idx = (dart_cur_page - 1) * dart_page_size

        if not disclosures:
            st.info("조건에 일치하는 공시가 없습니다.")
        else:
            with st.container(border=True, key="otr_dart_tbl"):
                _dart_col_spec = [0.64, 0.96, 0.84, 3.23, 1.18]
                with st.container(key="otr_dart_hdr"):
                    dh1, dh2, dh3, dh4, dh5 = st.columns(_dart_col_spec, vertical_alignment="center")
                    dh1.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>No</div>", unsafe_allow_html=True)
                    dh2.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>접수일</div>", unsafe_allow_html=True)
                    dh3.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>유형</div>", unsafe_allow_html=True)
                    dh4.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>공시명</div>", unsafe_allow_html=True)
                    dh5.markdown("", unsafe_allow_html=True)

                for idx_d, d in enumerate(disclosures):
                    rno = d["rcept_no"]
                    row_no_d = disc_total - (dart_start_idx + idx_d)
                    raw_dt = str(d.get("rcept_dt", ""))
                    dt_fmt = f"{raw_dt[:4]}-{raw_dt[4:6]}-{raw_dt[6:8]}" if len(raw_dt) == 8 else raw_dt
                    saved_brief = existing_briefings.get(rno) or db.get_disclosure_briefing(crypto, rno)

                    badges_html = ""
                    if d.get("is_issue_watch"):
                        badges_html += (
                            f"<span style='display:inline-block;padding:0.06rem 0.36rem;margin-right:0.3rem;"
                            f"border-radius:4px;background:#FEF2F2;color:#B91C1C;font-size:0.74rem;font-weight:700;'>"
                            f"이슈·{_html_mod.escape(str(d.get('watch_severity', '중간')))}</span>"
                        )
                    if saved_brief:
                        badges_html += (
                            "<span style='display:inline-block;padding:0.06rem 0.36rem;margin-right:0.3rem;"
                            "border-radius:4px;background:#ECFDF5;color:#047857;font-size:0.74rem;font-weight:700;'>"
                            "완료</span>"
                        )
                    _dart_stripe = "even" if idx_d % 2 == 0 else "odd"
                    _dart_href = _html_mod.escape(str(d.get("dart_url") or ""), quote=True)
                    _dart_nm = _html_mod.escape(str(d.get("report_nm") or ""))
                    _dart_title_html = (
                        f"<a class='otr-tbl-title-link' href='{_dart_href}' target='_blank' rel='noopener noreferrer'>{_dart_nm}</a>"
                        if _dart_href
                        else _dart_nm
                    )
                    with st.container(key=f"otr_dart_row_{_dart_stripe}_{dart_cur_page}_{idx_d}"):
                        dr1, dr2, dr3, dr4, dr5 = st.columns(_dart_col_spec, vertical_alignment="center")
                        dr1.markdown(
                            f"<div style='text-align:center;font-size:0.86rem;white-space:nowrap;'>{row_no_d}</div>",
                            unsafe_allow_html=True,
                        )
                        dr2.markdown(
                            f"<div style='text-align:center;font-size:0.85rem;white-space:nowrap;'>{_html_mod.escape(dt_fmt)}</div>",
                            unsafe_allow_html=True,
                        )
                        dr3.markdown(
                            f"<div style='text-align:center;font-size:0.84rem;font-weight:600;color:#1B4F72;white-space:nowrap;'>"
                            f"{_html_mod.escape(str(d.get('pblntf_ty') or '-'))}</div>",
                            unsafe_allow_html=True,
                        )
                        dr4.markdown(
                            f"<div style='font-size:0.87rem;line-height:1.45;word-break:keep-all;'>"
                            f"{badges_html}{_dart_title_html}</div>",
                            unsafe_allow_html=True,
                        )
                        if saved_brief:
                            if dr5.button(
                                "브리핑 보기",
                                key=f"tab6_dart_view_{rno}_{dart_cur_page}",
                                use_container_width=True,
                            ):
                                st.session_state["tab6_selected_dart_rno"] = rno
                                st.session_state["tab6_selected_dart_meta"] = d
                        else:
                            if dr5.button(
                                "Q&A 작성",
                                key=f"tab6_dart_gen_{rno}_{dart_cur_page}",
                                type="primary",
                                use_container_width=True,
                                disabled=budget_status.is_hard_capped or not bool(secrets.gemini_api_key),
                            ):
                                try:
                                    with st.spinner("DART 공시 원문·주석 발췌 및 4대 매체 관점 브리핑·예상 Q&A 작성 중..."):
                                        excerpt = dart_client.fetch_disclosure_excerpt(rno, d["report_nm"], db=db)
                                        _, br_meta = run_briefing_for_item(
                                            item_key=rno,
                                            report_nm=d["report_nm"],
                                            rcept_dt=d["rcept_dt"],
                                            pblntf_ty=d["pblntf_ty"],
                                            watch_reason=d.get("watch_reason", ""),
                                            dart_url=d["dart_url"],
                                            excerpt_text=excerpt,
                                        )
                                    st.session_state["tab6_selected_dart_rno"] = rno
                                    st.session_state["tab6_selected_dart_meta"] = d
                                    st.success(f"브리핑 및 예상 Q&A 저장 완료 (${br_meta['cost_usd']:.4f})")
                                    st.rerun()
                                except BudgetHardCapError as exc:
                                    st.error(str(exc))
                                except Exception as exc:
                                    st.error(f"공시 브리핑 생성 오류: {exc}")

            if disc_total > 0:
                render_table_pagination(
                    cur_page=dart_cur_page,
                    total_pages=dart_total_pages,
                    state_key="tab6_dart_page",
                    key_prefix="tab6_dart",
                )

        # 선택된 공시의 이슈 브리핑 및 예상 Q&A 상세 표시
        sel_dart_rno = st.session_state.get("tab6_selected_dart_rno")
        if sel_dart_rno:
            sel_brief = db.get_disclosure_briefing(crypto, sel_dart_rno)
            sel_meta = st.session_state.get("tab6_selected_dart_meta") or {}
            if sel_brief:
                with st.container(border=True):
                    sb_top1, sb_top2, sb_top3 = st.columns([2.8, 1.2, 0.7], vertical_alignment="center")
                    with sb_top1:
                        st.markdown(f"##### {sel_brief.get('report_nm', '')}")
                    with sb_top2:
                        if st.button(
                            "브리핑·Q&A 재생성",
                            key=f"tab6_dart_regen_{sel_dart_rno}",
                            use_container_width=True,
                            disabled=budget_status.is_hard_capped or not bool(secrets.gemini_api_key),
                        ):
                            try:
                                with st.spinner("DART 공시 원문·주석 발췌 및 브리핑·예상 Q&A 재생성 중..."):
                                    excerpt = dart_client.fetch_disclosure_excerpt(
                                        sel_dart_rno, sel_brief.get("report_nm", ""), db=db
                                    )
                                    _, br_meta = run_briefing_for_item(
                                        item_key=sel_dart_rno,
                                        report_nm=sel_brief.get("report_nm", ""),
                                        rcept_dt=sel_brief.get("rcept_dt", ""),
                                        pblntf_ty=str(sel_meta.get("pblntf_ty", "")),
                                        watch_reason=str(sel_meta.get("watch_reason", "")),
                                        dart_url=f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={sel_dart_rno}",
                                        excerpt_text=excerpt,
                                    )
                                st.success(f"재생성 완료 (${br_meta['cost_usd']:.4f})")
                                st.rerun()
                            except BudgetHardCapError as exc:
                                st.error(str(exc))
                            except Exception as exc:
                                st.error(f"재생성 오류: {exc}")
                    with sb_top3:
                        if st.button("닫기", key=f"tab6_dart_close_{sel_dart_rno}", use_container_width=True):
                            st.session_state.pop("tab6_selected_dart_rno", None)
                            st.session_state.pop("tab6_selected_dart_meta", None)
                            st.rerun()
                    render_briefing_block(
                        sel_brief,
                        source_url=f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={sel_dart_rno}",
                        key_prefix=f"discbr_{sel_dart_rno}",
                    )

    else:
        def _reset_tab4_main_search() -> None:
            _clear_persisted_keys("tab5_db_search_kw")
            st.session_state["tab5_db_search_kw"] = ""
            st.session_state.pop("tab5_last_ai_answer", None)

        with st.container(key="tab5_search_bar"):
            ds_in_col, ds_btn_col, ds_rst_col = st.columns([3.1, 0.9, 0.75], vertical_alignment="center")
            with ds_in_col:
                ds_raw_input = st.text_input(
                    "자연어 질의 또는 키워드 검색",
                    key="tab5_db_search_kw",
                    label_visibility="collapsed",
                )
            with ds_btn_col:
                ds_btn_slot = st.empty()
                ds_ai_clicked = ds_btn_slot.button(
                    "검색",
                    type="primary",
                    use_container_width=True,
                    disabled=budget_status.is_hard_capped or not ds_raw_input.strip(),
                    key="tab5_ai_search_btn",
                )
            with ds_rst_col:
                st.button(
                    "초기화",
                    key="tab5_ai_reset_btn",
                    use_container_width=True,
                    on_click=_reset_tab4_main_search,
                )

        if ds_ai_clicked:
            if not secrets.gemini_api_key:
                st.error("GEMINI_API_KEY가 설정되지 않았습니다.")
            else:
                try:
                    _render_busy_progress(ds_btn_slot, "검색", 0)
                    _render_busy_progress(ds_btn_slot, "검색", 20)
                    ds_analysis, ds_flash_cost = pr_engine.analyze_query_with_flash(
                        query=ds_raw_input.strip(),
                        issue_tag="기타",
                        tone="중립",
                        actor_role=current_role,
                    )
                    _render_busy_progress(ds_btn_slot, "검색", 55)
                    ds_ctx = build_selective_context(
                        db,
                        crypto,
                        stock_code=stock_code,
                        query=ds_raw_input.strip(),
                        issue_tag="기타",
                        analysis=ds_analysis,
                        decrypted_archives=get_session_decrypted_archives(),
                        compact_mode=False,
                        search_scope=ds_scope,
                    )
                    _render_busy_progress(ds_btn_slot, "검색", 75)
                    ds_ans, ds_pro_meta = pr_engine.answer_db_natural_query(
                        question=ds_raw_input.strip(),
                        context_bundle=ds_ctx,
                        actor_role=current_role,
                    )
                    sync_usage_to_vault_silently("record db_natural_search api usage")
                    _render_busy_progress(ds_btn_slot, "검색", 100)
                    # 공시·주석 접수번호 기반 DART 원문 URL 매핑(공시 포함 범위일 때만)
                    src_url_pairs: list[tuple[str, str]] = []
                    for d_item in ds_ctx.disclosures:
                        if d_item.get("dart_url"):
                            src_url_pairs.append((str(d_item.get("report_nm", "")), str(d_item["dart_url"])))
                    for n_item in ds_ctx.disclosure_notes:
                        rno_n = str(n_item.get("rcept_no", "")).strip()
                        if rno_n:
                            src_url_pairs.append(
                                (
                                    str(n_item.get("report_nm", "")),
                                    f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rno_n}",
                                )
                            )

                    st.session_state["tab5_last_ai_answer"] = {
                        "question": ds_raw_input.strip(),
                        "scope": ds_scope,
                        "keywords": ds_analysis.keywords,
                        "years": ds_analysis.years,
                        "result": ds_ans,
                        "meta": ds_pro_meta,
                        "flash_cost": ds_flash_cost,
                        "src_url_pairs": src_url_pairs,
                        "counts": {
                            "disclosures": len(ds_ctx.disclosures),
                            "notes": len(ds_ctx.disclosure_notes),
                            "financials": len(ds_ctx.financials),
                            "refs": len(ds_ctx.reference_snippets),
                            "archives": len(ds_ctx.archive_snippets),
                        },
                    }
                    st.rerun()
                except BudgetHardCapError as exc:
                    st.error(str(exc))
                except Exception as exc:
                    st.error(f"자연어 DB 검색 오류: {exc}")

        def _resolve_citation_url(cite: dict[str, Any], fallback_pairs: list[tuple[str, str]]) -> str:
            raw_u = str(cite.get("url_or_note", "")).strip()
            m_http = _re_mod.search(r"https?://[^\s\)\]>]+", raw_u)
            if m_http:
                return m_http.group(0)
            sname = str(cite.get("source_name", "")).strip().lower()
            for rep_nm, url_val in fallback_pairs:
                rn_low = rep_nm.lower()
                if rn_low and (rn_low in sname or sname in rn_low):
                    return url_val
            if any(k in sname for k in ("사업보고서", "반기보고서", "분기보고서", "재무", "단일판매", "공급계약", "공시")):
                for _, url_val in fallback_pairs:
                    if url_val.startswith("http"):
                        return url_val
            return ""

        def _render_text_with_inline_source_buttons(
            text: str,
            citations: list[dict[str, Any]],
            fallback_pairs: list[tuple[str, str]],
            append_default_if_none: bool = True,
        ) -> str:
            escaped = _html_mod.escape(text or "")
            replaced_any = False

            def _make_pill(idx_1based: int) -> str:
                if 1 <= idx_1based <= len(citations):
                    c = citations[idx_1based - 1]
                    sname = str(c.get("source_name", "")).strip() or f"출처 {idx_1based}"
                    short_lbl = sname[:24] + ("..." if len(sname) > 24 else "")
                    url = _resolve_citation_url(c, fallback_pairs)
                    if url:
                        return (
                            f'<a class="otr-inline-src-btn" href="{_html_mod.escape(url)}" '
                            f'target="_blank" rel="noopener noreferrer">출처: {_html_mod.escape(short_lbl)}</a>'
                        )
                    return f'<span class="otr-inline-src-tag">출처: {_html_mod.escape(short_lbl)}</span>'
                return f'<span class="otr-inline-src-tag">출처 {idx_1based}</span>'

            def _repl(match: Any) -> str:
                nonlocal replaced_any
                replaced_any = True
                return _make_pill(int(match.group(1)))

            rendered = _re_mod.sub(r"\[출처\s*(\d+)\]", _repl, escaped)
            if not replaced_any and append_default_if_none and citations:
                pills = " ".join(_make_pill(i) for i in range(1, min(len(citations), 3) + 1))
                rendered = f"{rendered} {pills}"
            return rendered.replace("\n", "<br>")

        last_ds_ai = st.session_state.get("tab5_last_ai_answer")
        if (
            last_ds_ai
            and last_ds_ai.get("question") == ds_raw_input.strip()
            and last_ds_ai.get("scope", "전체 통합") == ds_scope
        ):
            ai_res = last_ds_ai["result"]
            ai_meta = last_ds_ai["meta"]
            ai_cnts = last_ds_ai.get("counts", {})
            ai_citations = ai_res.get("citations", []) or []
            src_pairs = last_ds_ai.get("src_url_pairs", []) or []
            tot_ai_cost = float(last_ds_ai.get("flash_cost", 0.0)) + float(ai_meta.get("cost_usd", 0.0))

            ans_html = _render_text_with_inline_source_buttons(
                ai_res.get("answer", ""),
                ai_citations,
                src_pairs,
                append_default_if_none=True,
            )
            if ds_scope == "업로드 자료":
                sub_txt = f"검색 대상: 업로드 자료 · 선별 자료 {ai_cnts.get('refs', 0)}건 | 추정 비용 ${tot_ai_cost:.4f}"
            elif ds_scope == "공시":
                sub_txt = (
                    f"검색 대상: 공시 · 공시 {ai_cnts.get('disclosures', 0)} · "
                    f"본문/주석 {ai_cnts.get('notes', 0)} · 재무 {ai_cnts.get('financials', 0)} | 추정 비용 ${tot_ai_cost:.4f}"
                )
            elif ds_scope == "코멘트":
                sub_txt = f"검색 대상: 코멘트 · 선별 코멘트 {ai_cnts.get('archives', 0)}건 | 추정 비용 ${tot_ai_cost:.4f}"
            else:
                sub_txt = (
                    f"근거 선별: 공시 {ai_cnts.get('disclosures', 0)} · 본문/주석 {ai_cnts.get('notes', 0)} · "
                    f"재무 {ai_cnts.get('financials', 0)} · 업로드자료 {ai_cnts.get('refs', 0)} · "
                    f"코멘트 {ai_cnts.get('archives', 0)} | 추정 비용 ${tot_ai_cost:.4f}"
                )
            st.markdown(
                f"""
                <div class="otr-card otr-card-basic">
                    <div class="otr-card-header">
                        <span class="otr-card-title">답변</span>
                        <span class="otr-card-sub">{_html_mod.escape(sub_txt)}</span>
                    </div>
                    <div class="otr-card-body">{ans_html}</div>
                </div>
                """,
                unsafe_allow_html=True,
            )
            if ai_res.get("answer"):
                from ui_components import render_copy_button

                render_copy_button(ai_res["answer"], label="답변 복사", key="tab5_ai_ans_copy")

            ai_facts = ai_res.get("key_facts", [])
            if ai_facts or ai_res.get("missing_note"):
                with st.container(border=True):
                    if ai_facts:
                        st.markdown("**핵심 팩트 근거**")
                        fact_html_lines = [
                            f"<div style='margin-bottom:0.35rem;line-height:1.65;'>- "
                            f"{_render_text_with_inline_source_buttons(str(f), ai_citations, src_pairs, append_default_if_none=False)}</div>"
                            for f in ai_facts
                            if f
                        ]
                        st.markdown("".join(fact_html_lines), unsafe_allow_html=True)
                    if ai_res.get("missing_note"):
                        st.warning(ai_res["missing_note"])

        # 자연어 문장 입력 시에는 자동으로 추출된 핵심 키워드로 하단 DB 필터링에도 연동
        if (
            last_ds_ai
            and last_ds_ai.get("question") == ds_raw_input.strip()
            and last_ds_ai.get("keywords")
        ):
            ds_kw = " ".join(last_ds_ai["keywords"][:4])
        elif len(ds_raw_input.strip().split()) >= 3:
            _local_ds = local_analyze_query(ds_raw_input.strip(), "기타", "중립")
            ds_kw = " ".join(_local_ds.keywords[:4]) if _local_ds.keywords else ds_raw_input.strip()
        else:
            ds_kw = ds_raw_input.strip()

        cnt_disc_all = db.count_disclosures(stock_code)
        cnt_notes_all = db.count_disclosure_notes(stock_code)
        cnt_fin_all = db.count_financials(stock_code)
        all_ref_docs_search = db.list_reference_docs(crypto, include_content=True)
        cnt_arch_all = db.count_qa_archive()

        kw_tokens = [t.strip().lower() for t in ds_kw.split() if t.strip()]

        def _filter_ref_docs(doc_type_filter: str = "전체") -> list[dict[str, Any]]:
            matched: list[dict[str, Any]] = []
            for rd in all_ref_docs_search:
                if doc_type_filter != "전체" and rd.get("doc_type") != doc_type_filter:
                    continue
                blob = f"{rd.get('title', '')} {rd.get('doc_type', '')} {rd.get('filename', '')} {rd.get('content', '')}".lower()
                if not kw_tokens or all(tok in blob for tok in kw_tokens):
                    matched.append(rd)
            return matched

        def _filter_financials() -> list[dict[str, Any]]:
            rows_f = db.get_financials(stock_code)
            if not kw_tokens:
                return rows_f
            return [
                r
                for r in rows_f
                if all(
                    tok in f"{r.get('bsns_year', '')} {r.get('period_label', '')} {r.get('account_nm', '')} {r.get('amount_display', '')}".lower()
                    for tok in kw_tokens
                )
            ]

        def _render_uploaded_files_section(matched_list: list[dict[str, Any]], scope_prefix: str) -> None:
            """파일 리스트(유형별 탭 · 10줄 표 · 열기/저장/수정 아이콘)를 렌더링합니다."""
            st.markdown(f"**파일 리스트 ({len(matched_list)}건)**")
            if not all_ref_docs_search:
                st.caption("업로드된 자료가 없습니다. [5. 업로드] 탭에서 파일을 등록하세요.")
                return

            _s_extra_types = [
                _normalize_doc_type(r.get("doc_type"))
                for r in matched_list
                if _normalize_doc_type(r.get("doc_type")) and _normalize_doc_type(r.get("doc_type")) not in UPLOAD_DOC_TYPES
            ]
            _s_ordered_types = list(UPLOAD_DOC_TYPES)
            for _sety in _s_extra_types:
                if _sety not in _s_ordered_types:
                    _s_ordered_types.append(_sety)

            def _render_search_uploaded_table(docs_subset: list[dict[str, Any]], tab_slug: str) -> None:
                up_total = len(docs_subset)
                if up_total == 0:
                    st.info("조건에 일치하는 업로드 자료가 없습니다.")
                    return

                up_page_size = 10
                up_total_pages = max(1, (up_total + up_page_size - 1) // up_page_size)
                page_state_key = f"tab5_upload_list_page_{scope_prefix}_{tab_slug}"
                up_cur_page = int(st.session_state.get(page_state_key, 1))
                up_cur_page = max(1, min(up_total_pages, up_cur_page))
                st.session_state[page_state_key] = up_cur_page
                up_start = (up_cur_page - 1) * up_page_size
                up_slice = docs_subset[up_start : up_start + up_page_size]

                with st.container(border=True, key=f"otr_file_tbl_{scope_prefix}_{tab_slug}"):
                    _up_col_spec = [0.50, 0.92, 0.78, 0.98, 3.92, 0.50]
                    with st.container(key=f"otr_file_hdr_{scope_prefix}_{tab_slug}"):
                        th1, th2, th3, th4, th5, th6 = st.columns(_up_col_spec, vertical_alignment="center")
                        th1.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>No</div>", unsafe_allow_html=True)
                        th2.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>날짜</div>", unsafe_allow_html=True)
                        th3.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>분류</div>", unsafe_allow_html=True)
                        th4.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>매체</div>", unsafe_allow_html=True)
                        th5.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>제목</div>", unsafe_allow_html=True)
                        th6.markdown("", unsafe_allow_html=True)
                    for idx_u, rd in enumerate(up_slice):
                        row_no_u = up_total - (up_start + idx_u)
                        rd_date_disp = _ref_doc_display_date(rd) or "-"
                        rd_outlet = str(rd.get("media_outlet") or "").strip() or extract_document_media_outlet(
                            rd.get("title", ""), rd.get("filename", "")
                        )
                        rd_type_clean = _normalize_doc_type(rd.get("doc_type"))
                        rd_title_clean = str(rd.get("title") or "").strip()
                        _fl_stripe = "even" if idx_u % 2 == 0 else "odd"
                        with st.container(key=f"otr_file_row_{_fl_stripe}_{scope_prefix}_{tab_slug}_{up_cur_page}_{idx_u}"):
                            r1, r2, r3, r4, r5, r6 = st.columns(_up_col_spec, vertical_alignment="center")
                            r1.markdown(
                                f"<div style='text-align:center;font-size:0.86rem;white-space:nowrap;'>{row_no_u}</div>",
                                unsafe_allow_html=True,
                            )
                            r2.markdown(
                                f"<div style='text-align:center;font-size:0.86rem;color:#0F172A;white-space:nowrap;'>"
                                f"{_html_mod.escape(rd_date_disp)}</div>",
                                unsafe_allow_html=True,
                            )
                            r3.markdown(
                                f"<div style='text-align:center;font-size:0.86rem;font-weight:600;color:#1B4F72;white-space:nowrap;'>"
                                f"{_html_mod.escape(rd_type_clean) if rd_type_clean else '-'}</div>",
                                unsafe_allow_html=True,
                            )
                            rd_reporter = str(rd.get("reporter") or "").strip()
                            r4.markdown(
                                _render_media_reporter_cell_html(rd_outlet, rd_reporter),
                                unsafe_allow_html=True,
                            )
                            if r5.button(
                                _escape_btn_label(rd_title_clean or "(제목 없음)"),
                                type="tertiary",
                                key=f"tab5_open_ref_{scope_prefix}_{tab_slug}_{rd['id']}_{up_cur_page}",
                                use_container_width=True,
                            ):
                                open_ref_doc_edit_dialog(rd)
                            dl_stem = _re_mod.sub(r'[\\/:*?"<>|]+', "_", str(rd.get("title") or rd.get("filename") or "document")).strip() or "document"
                            dl_bytes = ("\ufeff" + str(rd.get("content", ""))).encode("utf-8")
                            r6.download_button(
                                "",
                                data=dl_bytes,
                                file_name=f"{dl_stem}.txt",
                                mime="text/plain",
                                icon=":material/download:",
                                help="다운로드",
                                key=f"tab5_dl_ref_{scope_prefix}_{tab_slug}_{rd['id']}_{up_cur_page}",
                                use_container_width=True,
                            )

                if up_total > 0:
                    render_table_pagination(
                        cur_page=up_cur_page,
                        total_pages=up_total_pages,
                        state_key=page_state_key,
                        key_prefix=f"tab5_up_{scope_prefix}_{tab_slug}",
                    )

            _s_buckets: list[tuple[str, str, list[dict[str, Any]]]] = [
                ("all", f"전체 ({len(matched_list)})", matched_list)
            ]
            for _s_idx, _s_ty in enumerate(_s_ordered_types, start=1):
                _s_sub = [r for r in matched_list if _normalize_doc_type(r.get("doc_type")) == _s_ty]
                _s_buckets.append((f"st{_s_idx}", f"{_s_ty} ({len(_s_sub)})", _s_sub))

            _s_tabs = st.tabs([lbl for _, lbl, _ in _s_buckets])
            for _s_tab_obj, (_s_slug, _, _s_docs) in zip(_s_tabs, _s_buckets):
                with _s_tab_obj:
                    _render_search_uploaded_table(_s_docs, _s_slug)

        # (1) 전체 통합 검색
        if ds_scope == "전체 통합":
            u_discs, u_disc_tot = db.search_disclosures(stock_code, keyword=ds_kw, page=1, page_size=10)
            u_notes, u_note_tot = db.search_disclosure_notes(stock_code, keyword=ds_kw, page=1, page_size=10)
            u_fins = _filter_financials()
            u_docs = _filter_ref_docs("전체")

            if ds_kw.strip():
                st.info(
                    f"'{ds_kw.strip()}' 통합 검색 결과 — "
                    f"공시 {u_disc_tot}건 · 사업보고서 주석 {u_note_tot}섹션 · "
                    f"재무 {len(u_fins)}항목 · 파일 리스트(코멘트 포함) {len(u_docs)}건"
                )

            with st.expander(
                f"공시 (목록 {u_disc_tot}건 · 본문·주석 {u_note_tot}섹션 · 재무 {len(u_fins)}항목)",
                expanded=bool(ds_kw.strip() and (u_disc_tot > 0 or u_note_tot > 0 or len(u_fins) > 0)),
            ):
                st.markdown(f"**공시 목록 ({u_disc_tot}건)**")
                if not u_discs:
                    st.caption("일치하는 공시가 없습니다.")
                else:
                    for d in u_discs:
                        dt_raw = d["rcept_dt"]
                        dt_f = f"{dt_raw[:4]}-{dt_raw[4:6]}-{dt_raw[6:8]}" if len(dt_raw) == 8 else dt_raw
                        c_l, c_r = st.columns([3.4, 1.0], vertical_alignment="center")
                        with c_l:
                            st.markdown(f"**[{dt_f}] [{d['pblntf_ty']}] {d['report_nm']}**")
                            if d.get("summary"):
                                st.caption(d["summary"])
                        with c_r:
                            st.link_button("DART 원문", d["dart_url"], use_container_width=True)

                st.divider()
                st.markdown(f"**사업보고서 본문·주석 ({u_note_tot}섹션)**")
                if not u_notes:
                    st.caption("일치하는 사업보고서 본문·주석이 없습니다.")
                else:
                    for n in u_notes:
                        dt_raw = n["rcept_dt"]
                        dt_f = f"{dt_raw[:4]}-{dt_raw[4:6]}-{dt_raw[6:8]}" if len(dt_raw) == 8 else dt_raw
                        st.markdown(f"**[{dt_f}] {n['report_nm']} — {n['section_title']}**")
                        st.caption(_extract_keyword_snippet(n["content"], ds_kw, radius=200))

                st.divider()
                st.markdown(f"**재무제표 ({len(u_fins)}항목)**")
                if not u_fins:
                    st.caption("일치하는 재무 항목이 없습니다.")
                else:
                    fin_df_u = pd.DataFrame(u_fins)
                    piv_u = fin_df_u.pivot_table(
                        index="account_nm",
                        columns="period_label",
                        values="amount_display",
                        aggfunc="first",
                    ).fillna("-")
                    order_accts = ["매출액", "영업이익", "영업이익률(%)", "당기순이익", "자산총계", "부채총계", "자본총계", "부채비율(%)"]
                    existing_order = [a for a in order_accts if a in piv_u.index]
                    piv_u = piv_u.reindex(existing_order + [a for a in piv_u.index if a not in existing_order])
                    piv_u = piv_u[sorted(piv_u.columns, reverse=True)]
                    piv_u.index.name = "계정과목"
                    st.dataframe(piv_u, use_container_width=True)

            st.divider()
            _render_uploaded_files_section(u_docs, "allscope")

        # (2) 공시 통합 검색 (공시 목록 · 사업보고서 본문·주석 · 재무제표 통합)
        elif ds_scope == "공시":
            disc_sub_t1, disc_sub_t2, disc_sub_t3 = st.tabs(
                [
                    f"공시 목록 ({cnt_disc_all:,}건)",
                    f"사업보고서 본문·주석 ({cnt_notes_all}섹션)",
                    f"재무제표 ({cnt_fin_all}행)",
                ]
            )

            with disc_sub_t1:
                ds_f1, ds_f2, ds_f3, ds_f4 = st.columns([1.2, 1.3, 1.1, 0.9])
                with ds_f1:
                    ds_ty = st.selectbox("공시 유형", ["전체"] + list(PBLNTF_TYPE_LABELS.values()), key="tab5s_ty")
                with ds_f2:
                    ds_period = st.selectbox("기간", ["전체 기간", "최근 1년", "최근 3년", "최근 5년", "최근 30일"], index=0, key="tab5s_period")
                with ds_f3:
                    ds_watch = st.checkbox("이슈 공시만 보기", value=False, key="tab5s_watch")
                with ds_f4:
                    ds_page = st.number_input("페이지 (30건/쪽)", min_value=1, value=1, step=1, key="tab5s_page")

                ds_days_map = {"전체 기간": None, "최근 30일": 30, "최근 1년": 365, "최근 3년": 1095, "최근 5년": 1825}
                ds_days = ds_days_map[ds_period]
                ds_start = (datetime.now(KST) - timedelta(days=ds_days)).strftime("%Y%m%d") if ds_days is not None else ""
                disc_rows_s, disc_tot_s = db.search_disclosures(
                    stock_code,
                    keyword=ds_kw,
                    pblntf_ty=ds_ty,
                    start_date=ds_start,
                    only_watch=ds_watch,
                    page=int(ds_page),
                    page_size=MAX_PAGE_SIZE,
                )
                st.caption(f"공시 검색 결과: 총 {disc_tot_s}건 (현재 페이지 {len(disc_rows_s)}건 · 최대 {MAX_PAGE_SIZE}건 제한)")
                if not disc_rows_s:
                    st.info("조건에 일치하는 공시가 없습니다.")
                else:
                    for d in disc_rows_s:
                        dt_raw = d["rcept_dt"]
                        dt_f = f"{dt_raw[:4]}-{dt_raw[4:6]}-{dt_raw[6:8]}" if len(dt_raw) == 8 else dt_raw
                        w_tag = f"[이슈·{d['watch_severity']}] " if d.get("is_issue_watch") else ""
                        with st.expander(f"{w_tag}[{dt_f}] [{d['pblntf_ty']}] {d['report_nm']}", expanded=False):
                            st.markdown(f"**제출인:** {d['flr_nm'] or company_name} · **접수번호:** `{d['rcept_no']}`")
                            if d.get("watch_reason"):
                                st.warning(f"이슈 감시 사유: {d['watch_reason']}")
                            if d.get("summary"):
                                st.info(f"AI 1줄 요약: {d['summary']}")
                            st.link_button("DART 원문 보기", d["dart_url"], use_container_width=True)

            with disc_sub_t2:
                dn_page = st.number_input("페이지 (최대 30건/쪽)", min_value=1, value=1, step=1, key="tab5s_note_page")
                note_rows_s, note_tot_s = db.search_disclosure_notes(
                    stock_code,
                    keyword=ds_kw,
                    page=int(dn_page),
                    page_size=MAX_PAGE_SIZE,
                )
                st.caption(f"사업보고서 본문·주석 검색 결과: 총 {note_tot_s}섹션 (현재 페이지 {len(note_rows_s)}섹션)")
                if not note_rows_s:
                    st.info("일치하는 사업보고서 본문·주석이 없습니다. 필요 시 [Open Dart 브리핑 · 예상 Q&A]에서 DART 동기화를 실행하세요.")
                else:
                    for n in note_rows_s:
                        dt_raw = n["rcept_dt"]
                        dt_f = f"{dt_raw[:4]}-{dt_raw[4:6]}-{dt_raw[6:8]}" if len(dt_raw) == 8 else dt_raw
                        with st.expander(f"[{dt_f}] {n['report_nm']} — {n['section_title']}", expanded=False):
                            if ds_kw.strip():
                                st.info(_extract_keyword_snippet(n["content"], ds_kw, radius=240))
                            render_comment_card(
                                title=f"{n['report_nm']} | {n['section_title']}",
                                subtitle=f"접수일 {dt_f}",
                                body=n["content"][:4000],
                                variant="basic",
                                copy_label="주석 본문 복사",
                                copy_key=f"ds_note_copy_{n['id']}",
                            )

            with disc_sub_t3:
                fin_rows_s = _filter_financials()
                if not fin_rows_s:
                    st.info("조건에 일치하는 재무 데이터가 없습니다.")
                else:
                    fin_df_s = pd.DataFrame(fin_rows_s)
                    piv_s = fin_df_s.pivot_table(
                        index="account_nm",
                        columns="period_label",
                        values="amount_display",
                        aggfunc="first",
                    ).fillna("-")
                    order_accts = ["매출액", "영업이익", "영업이익률(%)", "당기순이익", "자산총계", "부채총계", "자본총계", "부채비율(%)"]
                    existing_order = [a for a in order_accts if a in piv_s.index]
                    piv_s = piv_s.reindex(existing_order + [a for a in piv_s.index if a not in existing_order])
                    piv_s = piv_s[sorted(piv_s.columns, reverse=True)]
                    piv_s.index.name = "계정과목"
                    st.dataframe(piv_s, use_container_width=True)

        # (5) 업로드 자료 검색 (유형별 탭 + 업로드된 파일 리스트 표 · 열기/수정 팝업 · 다운로드 아이콘 · 정보 수정)
        elif ds_scope == "업로드 자료":
            _render_uploaded_files_section(_filter_ref_docs("전체"), "refscope")

        # (6) 통합 코멘트 검색 및 관리 (코멘트·외부대응리스트·아카이브 통합)
        elif ds_scope == "코멘트":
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
                keyword=ds_kw,
                sort_by=f_sort,
                page=int(arch_page),
                page_size=MAX_PAGE_SIZE,
            )

            st.caption(f"검색 결과: 총 {arch_total}건 (현재 페이지 {len(arch_items)}건 표시 · 최대 {MAX_PAGE_SIZE}건 제한)")

            if not arch_items:
                st.info("조건에 일치하는 저장된 답변이 없습니다.")
            else:
                for item in arch_items:
                    aid = item["id"]
                    badges: list[str] = []
                    if item["is_pinned"]:
                        badges.append("[고정]")
                    badges.append("[공식 확정]" if item["status"] == "팀 공식 확정" else "[초안]")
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
                            title="1. 기본형 코멘트",
                            subtitle=item["status"],
                            body=item["basic_comment"],
                            variant="basic",
                            copy_label="기본형 복사",
                            copy_key=f"arch_basic_{aid}",
                        )
                        if item["short_comment"]:
                            render_comment_card(
                                title="2. 축약형 (단신·인용용)",
                                subtitle="1~2문장",
                                body=item["short_comment"],
                                variant="short",
                                copy_label="축약형 복사",
                                copy_key=f"arch_short_{aid}",
                            )
                        if item["risk_comment"]:
                            render_comment_card(
                                title="3. 리스크 방어형",
                                subtitle="비판·우려 대응",
                                body=item["risk_comment"],
                                variant="risk",
                                copy_label="방어형 복사",
                                copy_key=f"arch_risk_{aid}",
                            )
                        if item["checkpoints"]:
                            st.markdown("**4. 리스크 관리 체크포인트**")
                            st.markdown(item["checkpoints"])
                        if item["citations"]:
                            st.markdown("**5. 인용 근거 및 출처**")
                            st.markdown(item["citations"])
                        if item["followup_qa"]:
                            st.markdown("**예상 후속 질문 Q&A**")
                            st.text(item["followup_qa"])

                        act1, act2, act3 = st.columns(3)
                        with act1:
                            pin_lbl = "고정 해제" if item["is_pinned"] else "상단 고정"
                            if st.button(pin_lbl, key=f"arch_pin_{aid}", use_container_width=True):
                                db.toggle_archive_pin(aid)
                                sync_vault_after_mutation(f"toggle pin #{aid}")
                                st.rerun()
                        with act2:
                            next_status = "검토 초안" if item["status"] == "팀 공식 확정" else "팀 공식 확정"
                            st_lbl = "초안 전환" if item["status"] == "팀 공식 확정" else "공식 확정 전환"
                            if st.button(st_lbl, key=f"arch_status_{aid}", use_container_width=True):
                                db.set_archive_status(aid, next_status)
                                sync_vault_after_mutation(f"set status #{aid}")
                                st.rerun()
                        with act3:
                            if st.button("활용 기록 (+1)", key=f"arch_view_{aid}", use_container_width=True):
                                db.increment_archive_view(aid)
                                invalidate_session_archive_cache()
                                st.rerun()

                        edit_open = st.checkbox("이 답변 내용 직접 수정", key=f"arch_edit_chk_{aid}")
                        if edit_open:
                            with st.form(f"arch_edit_form_{aid}"):
                                e_query = st.text_area("질의 원문", value=item["query"], height="content")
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
                                e_basic = st.text_area("1. 기본형", value=item["basic_comment"], height="content")
                                e_short = st.text_area("2. 축약형", value=item["short_comment"], height="content")
                                e_risk = st.text_area("3. 리스크 방어형", value=item["risk_comment"], height="content")
                                e_check = st.text_area("4. 체크포인트", value=item["checkpoints"], height="content")
                                e_cite = st.text_area("5. 인용 근거", value=item["citations"], height="content")
                                e_fq = st.text_area("예상 후속 Q&A", value=item["followup_qa"], height="content")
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
                                _upsert_comment_ref_doc(
                                    aid,
                                    query_text=e_query.strip(),
                                    issue_tag=e_tag,
                                    tone=e_tone,
                                    basic_comment=e_basic.strip(),
                                    short_comment=e_short.strip(),
                                    risk_comment=e_risk.strip(),
                                    checkpoints=e_check.strip(),
                                    citations=e_cite.strip(),
                                    created_date=str(item.get("created_at") or "")[:10] or today_kst_iso,
                                    author_role=current_role,
                                )
                                sync_vault_after_mutation(f"update comment #{aid}")
                                st.success("수정 내용이 암호화 저장되었습니다.")
                                st.rerun()

                        del_confirm = st.checkbox("삭제 확인 (체크 후 아래 삭제 버튼 활성화)", key=f"arch_del_chk_{aid}")
                        if del_confirm:
                            if st.button("코멘트 영구 삭제 실행", key=f"arch_del_btn_{aid}", use_container_width=True):
                                _delete_comment_everywhere(aid)
                                db.log_audit(
                                    event_type="ARCHIVE_DELETED",
                                    actor_role=current_role,
                                    success=True,
                                    detail=f"코멘트 #{aid} 삭제 (태그: {item['issue_tag']}, 상태: {item['status']})",
                                )
                                sync_vault_after_mutation(f"delete comment #{aid}")
                                st.warning(f"코멘트 #{aid}가 삭제되었습니다.")
                                st.rerun()


# ======================================================================
# [탭 5] 업로드 (데이터 업로드 · 코멘트 등록 · 기사 스터디)
# ======================================================================
with tab_db:
    def _reset_tab5_upload() -> None:
        cur_umode = st.session_state.get("tab5_upload_mode", "데이터 업로드")
        if cur_umode == "데이터 업로드":
            _clear_persisted_keys(
                "tab6_du_title",
                "tab6_du_type",
                "tab6_du_date",
                "tab6_du_media",
                "tab6_du_reporter",
                "tab6_du_owner_team",
                "tab6_du_owner_name",
                "tab6_du_pasted",
                "tab6_du_auto_brief",
            )
            st.session_state["tab6_du_title"] = ""
            st.session_state["tab6_du_type"] = UPLOAD_DOC_TYPES[0]
            st.session_state["tab6_du_date"] = datetime.now(KST).date()
            st.session_state["tab6_du_media"] = ""
            st.session_state["tab6_du_reporter"] = ""
            st.session_state["tab6_du_owner_team"] = ""
            st.session_state["tab6_du_owner_name"] = ""
            st.session_state["tab6_du_pasted"] = ""
            st.session_state["tab6_du_auto_brief"] = False
            st.session_state["tab5_du_staged_files"] = []
            st.session_state["tab5_du_up_nonce"] = int(st.session_state.get("tab5_du_up_nonce", 0)) + 1
            st.session_state.pop("last_bulk_upload_notice", None)
            st.session_state.pop("last_bulk_upload_errors", None)
            st.session_state.pop("last_upload_briefing_key", None)
        elif cur_umode == "코멘트 등록":
            _clear_persisted_keys(
                "tab5_mc_query",
                "m_tag",
                "m_tone",
                "m_status",
                "tab5_mc_owner_team",
                "tab5_mc_owner_name",
                "tab5_mc_basic",
                "tab5_mc_pin",
            )
            st.session_state["tab5_mc_query"] = ""
            st.session_state["m_tag"] = ISSUE_TAGS[0]
            st.session_state["m_tone"] = "부정" if "부정" in TONE_OPTIONS else TONE_OPTIONS[0]
            st.session_state["m_status"] = "팀 공식 확정" if "팀 공식 확정" in ARCHIVE_STATUSES else ARCHIVE_STATUSES[0]
            st.session_state["tab5_mc_owner_team"] = ""
            st.session_state["tab5_mc_owner_name"] = ""
            st.session_state["tab5_mc_basic"] = ""
            st.session_state["tab5_mc_pin"] = False

    up_r_col, up_rst_col = st.columns([4.4, 0.85], vertical_alignment="center")
    with up_r_col:
        tab5_upload_mode = st.radio(
            "업로드 메뉴",
            ["데이터 업로드", "코멘트 등록", "기사 스터디"],
            horizontal=True,
            key="tab5_upload_mode",
            label_visibility="collapsed",
        )
    with up_rst_col:
        st.button(
            "초기화",
            key="tab5_upload_reset_btn",
            use_container_width=True,
            on_click=_reset_tab5_upload,
        )

    # ------------------------------------------------------------------
    # 6-1) 데이터 업로드 (업로드 시 자동 이슈 브리핑 & 예상 Q&A 작동)
    # ------------------------------------------------------------------
    if tab5_upload_mode == "데이터 업로드":
        upload_doc_types = UPLOAD_DOC_TYPES

        _du_up_nonce = int(st.session_state.get("tab5_du_up_nonce", 0))
        _du_rep_nonce = int(st.session_state.get("tab5_du_rep_nonce", 0))
        _du_staged = list(st.session_state.get("tab5_du_staged_files") or [])

        with st.container(border=True):
            du_c1, du_c2 = st.columns([2, 1])
            with du_c1:
                du_title = st.text_input(
                    "제목",
                    placeholder="제목",
                    key="tab6_du_title",
                    label_visibility="collapsed",
                )
            with du_c2:
                du_type = st.selectbox(
                    "유형",
                    upload_doc_types,
                    key="tab6_du_type",
                    label_visibility="collapsed",
                )
            du_d1, du_d2, du_d3 = st.columns([1, 1, 1])
            with du_d1:
                if "tab6_du_date" not in st.session_state:
                    st.session_state["tab6_du_date"] = datetime.now(KST).date()
                du_date = st.date_input(
                    "날짜",
                    key="tab6_du_date",
                    label_visibility="collapsed",
                    help="자료 날짜 (기본값: 오늘)",
                )
            with du_d2:
                du_media = st.text_input(
                    "매체명",
                    placeholder="매체명",
                    key="tab6_du_media",
                    label_visibility="collapsed",
                )
            with du_d3:
                du_reporter = st.text_input(
                    "기자명",
                    placeholder="기자명",
                    key="tab6_du_reporter",
                    label_visibility="collapsed",
                )
            du_o1, du_o2 = st.columns(2)
            with du_o1:
                du_owner_team = st.text_input(
                    "담당팀",
                    placeholder="담당팀",
                    key="tab6_du_owner_team",
                    label_visibility="collapsed",
                )
            with du_o2:
                du_owner_name = st.text_input(
                    "담당자",
                    placeholder="담당자",
                    key="tab6_du_owner_name",
                    label_visibility="collapsed",
                )

            if _du_staged:
                du_replaced = None
                with st.container(key="tab5_du_file_bar"):
                    duf_up, duf_name, duf_del = st.columns([0.68, 4.38, 0.44], vertical_alignment="center")
                    with duf_up:
                        with st.container(key="tab5_du_file_btn"):
                            du_uploaded = st.file_uploader(
                                "파일",
                                accept_multiple_files=True,
                                key=f"tab6_du_files_{_du_up_nonce}",
                                label_visibility="collapsed",
                            )
                    with duf_name:
                        st.markdown(
                            _render_file_bar_rows_html(
                                [
                                    (it["name"], f"{max(1, len(it['data']) // 1024):,}KB")
                                    for it in _du_staged
                                ]
                            ),
                            unsafe_allow_html=True,
                        )
                    with duf_del:
                        if st.button("", icon=":material/close:", help="파일 삭제", key="tab5_du_del_all", use_container_width=True):
                            st.session_state["tab5_du_staged_files"] = []
                            st.rerun()
            else:
                du_replaced = None
                with st.container(key="tab5_du_dropzone_full"):
                    du_uploaded = st.file_uploader(
                        "파일",
                        accept_multiple_files=True,
                        key=f"tab6_du_files_{_du_up_nonce}",
                        label_visibility="collapsed",
                    )

            if du_uploaded:
                _cur_du = list(st.session_state.get("tab5_du_staged_files") or [])
                for _df in list(du_uploaded):
                    _raw_b = _df.getvalue()
                    _eidx = next((idx for idx, it in enumerate(_cur_du) if it.get("name") == _df.name), None)
                    _entry = {"name": _df.name, "data": _raw_b}
                    if _eidx is not None:
                        _cur_du[_eidx] = _entry
                    else:
                        _cur_du.append(_entry)
                st.session_state["tab5_du_staged_files"] = _cur_du
                st.session_state["tab5_du_up_nonce"] = _du_up_nonce + 1
                st.rerun()

            if du_replaced:
                st.session_state["tab5_du_staged_files"] = [
                    {"name": _df.name, "data": _df.getvalue()} for _df in list(du_replaced)
                ]
                st.session_state["tab5_du_rep_nonce"] = _du_rep_nonce + 1
                st.rerun()

            du_pasted = st.text_area(
                "내용",
                placeholder="내용",
                height=312,
                key="tab6_du_pasted",
                label_visibility="collapsed",
            )
            du_auto_brief = st.checkbox(
                "예상 Q&A 작성",
                value=False,
                disabled=budget_status.is_hard_capped or not bool(secrets.gemini_api_key),
                key="tab6_du_auto_brief",
            )
            du_btn_slot = st.empty()
            du_submit = du_btn_slot.button(
                "실행 및 저장",
                type="primary",
                use_container_width=True,
                key="tab6_du_submit",
            )

        if du_submit:
            class _StagedFileAdapter:
                def __init__(self, name: str, raw: bytes) -> None:
                    self.name = name
                    self.type = mimetypes.guess_type(name)[0] or "application/octet-stream"
                    self._raw = raw

                def getvalue(self) -> bytes:
                    return self._raw

            uploaded_list = [_StagedFileAdapter(it["name"], it["data"]) for it in _du_staged]
            if not uploaded_list and not du_pasted.strip():
                st.error("파일을 선택하거나 텍스트를 직접 입력하세요.")
            else:
                _up_prog_seq = [0]

                def _set_upload_progress(pct: int) -> None:
                    _up_prog_seq[0] += 1
                    clamped = max(0, min(100, int(pct)))
                    du_btn_slot.button(
                        f"실행중...({clamped}%)",
                        type="primary",
                        use_container_width=True,
                        disabled=True,
                        key=f"tab6_du_busy_{_up_prog_seq[0]}_{clamped}",
                    )

                try:
                    _set_upload_progress(0)
                    _vision_notes: list[str] = []

                    # 단일/다중 파일 모두 한 게시물로 통합 저장하고, 모든 원본 파일을 첨부파일로 보관
                    _set_upload_progress(20)
                    if uploaded_list:
                        _parts: list[str] = []
                        for uf_k in uploaded_list:
                            _txt_k = _extract_upload_text(uf_k.name, uf_k.getvalue(), du_type, notice=_vision_notes).strip()
                            if _txt_k:
                                _parts.append(f"[{uf_k.name}]\n{_txt_k}" if len(uploaded_list) > 1 else _txt_k)
                        if du_pasted.strip():
                            _parts.append(du_pasted.strip())
                        extracted = "\n\n".join(_parts).strip()
                        fname = uploaded_list[0].name if len(uploaded_list) == 1 else ", ".join(u.name for u in uploaded_list)
                        default_title = Path(uploaded_list[0].name).stem
                        doc_atts, _att_warns = _build_memo_attachments(uploaded_list)
                        _vision_notes.extend(_att_warns)
                    else:
                        extracted = du_pasted.strip()
                        fname = "direct_input.txt"
                        default_title = fname
                        doc_atts = []

                    final_title = du_title.strip() or default_title
                    _set_upload_progress(45)
                    if du_type == "코멘트":
                        new_cid = db.add_qa_archive(
                            crypto,
                            query=final_title,
                            issue_tag="기타",
                            tone="중립",
                            status="팀 공식 확정",
                            basic_comment=extracted,
                            short_comment="",
                            risk_comment="",
                            checkpoints="",
                            citations=f"- 업로드 파일: {fname}",
                            followup_qa="",
                            memo="",
                            author_role=current_role,
                            media_outlet=du_media.strip(),
                            reporter=du_reporter.strip(),
                            owner_team=du_owner_team.strip(),
                            owner_name=du_owner_name.strip(),
                        )
                        doc_id = db.add_reference_doc(
                            crypto,
                            title=final_title,
                            doc_type="코멘트",
                            filename=f"comment_archive_{new_cid}.txt",
                            content=extracted,
                            uploaded_by=current_role,
                            media_outlet=du_media.strip(),
                            doc_date=du_date.strftime("%Y-%m-%d"),
                            reporter=du_reporter.strip(),
                            owner_team=du_owner_team.strip(),
                            owner_name=du_owner_name.strip(),
                            attachments=doc_atts or None,
                        )
                    else:
                        doc_id = db.add_reference_doc(
                            crypto,
                            title=final_title,
                            doc_type=du_type,
                            filename=fname,
                            content=extracted,
                            uploaded_by=current_role,
                            media_outlet=du_media.strip(),
                            doc_date=du_date.strftime("%Y-%m-%d"),
                            reporter=du_reporter.strip(),
                            owner_team=du_owner_team.strip(),
                            owner_name=du_owner_name.strip(),
                            attachments=doc_atts or None,
                        )
                    _set_upload_progress(60)
                    sync_vault_after_mutation(f"upload ref_doc #{doc_id}")

                    att_cnt_msg = f" · 첨부 {len(doc_atts)}개" if doc_atts else ""
                    notice_msg = f"'{final_title}' ({len(extracted):,}자{att_cnt_msg}) 암호화 저장 완료."
                    if _vision_notes:
                        notice_msg += " " + " / ".join(_vision_notes)
                    if du_auto_brief and secrets.gemini_api_key and not cost_tracker.is_hard_capped():
                        _set_upload_progress(75)
                        _, br_meta = run_briefing_for_item(
                            item_key=f"upload:{doc_id}",
                            report_nm=f"[업로드 자료] {final_title}",
                            rcept_dt=today_kst_yyyymmdd,
                            pblntf_ty=du_type,
                            watch_reason="신규 업로드 자료 사전 쟁점 검토 — 네이버뉴스 동일 키워드·이슈 분석 및 4대 매체 타사 유사 이슈 비교",
                            dart_url="",
                            excerpt_text=extracted[:7500],
                        )
                        st.session_state["last_upload_briefing_key"] = f"upload:{doc_id}"
                        notice_msg += (
                            f" 네이버뉴스 {br_meta.get('naver_count', 0)}건 · "
                            f"4대 매체 {br_meta.get('peer_count', 0)}건 대조 · "
                            f"예상 Q&A 작성 완료 (${br_meta['cost_usd']:.4f})"
                        )
                    _set_upload_progress(100)
                    st.session_state["last_bulk_upload_notice"] = notice_msg
                    st.rerun()
                except BudgetHardCapError as exc:
                    st.error(str(exc))
                except Exception as exc:
                    st.error(f"데이터 업로드 처리 실패: {exc}")

        bulk_notice = st.session_state.pop("last_bulk_upload_notice", "")
        if bulk_notice:
            st.success(bulk_notice)
        bulk_errs = st.session_state.pop("last_bulk_upload_errors", None)
        if bulk_errs:
            st.warning("일부 파일 추출 실패:\n" + "\n".join(f"- {e}" for e in bulk_errs))

        last_up_key = st.session_state.get("last_upload_briefing_key")
        if last_up_key:
            last_up_brief = db.get_disclosure_briefing(crypto, last_up_key)
            if last_up_brief:
                with st.expander(f"방금 분석한 업로드 자료 브리핑 · 예상 Q&A: {last_up_brief.get('report_nm', '')}", expanded=True):
                    render_briefing_block(last_up_brief, source_url="", key_prefix=f"latest_up_{last_up_key}")

    # ------------------------------------------------------------------
    # 6-2) 코멘트 등록 (통합 코멘트 DB · 외부 대응 리스트 · 파일 리스트 동시 반영)
    # ------------------------------------------------------------------
    elif tab5_upload_mode == "코멘트 등록":
        with st.form("manual_qa_create_form", clear_on_submit=False):
            m_query = st.text_area(
                "질의",
                placeholder="질의",
                height=144,
                key="tab5_mc_query",
                label_visibility="collapsed",
            )
            mc1, mc2, mc3 = st.columns(3)
            with mc1:
                m_tag = st.selectbox("이슈 태그", ISSUE_TAGS, key="m_tag", label_visibility="collapsed")
            with mc2:
                if "m_tone" not in st.session_state:
                    st.session_state["m_tone"] = "부정" if "부정" in TONE_OPTIONS else TONE_OPTIONS[0]
                m_tone = st.selectbox(
                    "기사 성향",
                    TONE_OPTIONS,
                    key="m_tone",
                    label_visibility="collapsed",
                )
            with mc3:
                if "m_status" not in st.session_state:
                    st.session_state["m_status"] = "팀 공식 확정" if "팀 공식 확정" in ARCHIVE_STATUSES else ARCHIVE_STATUSES[0]
                m_status = st.selectbox(
                    "상태",
                    ARCHIVE_STATUSES,
                    key="m_status",
                    label_visibility="collapsed",
                )
            mo1, mo2 = st.columns(2)
            with mo1:
                m_owner_team = st.text_input(
                    "담당팀",
                    placeholder="담당팀",
                    key="tab5_mc_owner_team",
                    label_visibility="collapsed",
                )
            with mo2:
                m_owner_name = st.text_input(
                    "담당자",
                    placeholder="담당자",
                    key="tab5_mc_owner_name",
                    label_visibility="collapsed",
                )
            m_basic = st.text_area(
                "코멘트",
                placeholder="코멘트",
                height=240,
                key="tab5_mc_basic",
                label_visibility="collapsed",
            )
            m_pin = st.checkbox("상단 고정(Pin)", value=False, key="tab5_mc_pin")
            m_submit = st.form_submit_button("코멘트 등록", type="primary", use_container_width=True)

        if m_submit:
            if not m_query.strip() or not m_basic.strip():
                st.error("질의와 코멘트는 필수 입력 항목입니다.")
            else:
                aid = db.add_qa_archive(
                    crypto,
                    query=m_query.strip(),
                    issue_tag=m_tag,
                    tone=m_tone,
                    status=m_status,
                    basic_comment=m_basic.strip(),
                    short_comment="",
                    risk_comment="",
                    checkpoints="",
                    citations="",
                    followup_qa="",
                    memo="",
                    is_pinned=m_pin,
                    author_role=current_role,
                    owner_team=m_owner_team.strip(),
                    owner_name=m_owner_name.strip(),
                )
                _upsert_comment_ref_doc(
                    aid,
                    query_text=m_query.strip(),
                    issue_tag=m_tag,
                    tone=m_tone,
                    basic_comment=m_basic.strip(),
                    short_comment="",
                    risk_comment="",
                    checkpoints="",
                    citations="",
                    created_date=today_kst_iso,
                    author_role=current_role,
                    owner_team=m_owner_team.strip(),
                    owner_name=m_owner_name.strip(),
                )
                sync_vault_after_mutation(f"manual add comment #{aid}")
                st.success(f"코멘트(#{aid})가 통합 DB(외부 대응 리스트 · 파일 리스트)에 등록되었습니다.")
                st.rerun()

    # ------------------------------------------------------------------
    # 6-4) 기사 스터디 (4대 매체 수집·스터디 요약·수동 추가)
    # ------------------------------------------------------------------
    elif tab5_upload_mode == "기사 스터디":
        media_articles = db.list_media_articles(stock_code, limit=MAX_PAGE_SIZE)
        media_study_summary = db.get_media_study_summary(crypto)
        st.caption(
            f"수집 기사 {len(media_articles)}건 · "
            f"스터디 요약 {'완료' if media_study_summary else '기본 플레이북 적용'}"
        )

        ms1, ms2 = st.columns(2)
        with ms1:
            if st.button("최신 기사 수집 (무료)", use_container_width=True, key="tab5_fetch_media"):
                with st.spinner(f"'{company_name}' 관련 더벨·딜사이트·한국경제·매일경제 기사를 수집하는 중..."):
                    fetched, src_lbl = fetch_target_media_articles(company_name, max_per_outlet=8)
                    added = db.upsert_media_articles(stock_code, fetched)
                if fetched:
                    st.success(f"{src_lbl}에서 {len(fetched)}건 조회(신규 {added}건 저장)")
                    st.rerun()
                else:
                    st.warning("자동 RSS에서 기사가 조회되지 않았습니다. 아래 수동 추가를 이용하거나 NAVER API 키를 설정하세요.")
        with ms2:
            if st.button(
                "스터디 요약 갱신 (Flash)",
                use_container_width=True,
                disabled=budget_status.is_hard_capped or not bool(secrets.gemini_api_key),
                key="tab5_synth_media",
            ):
                try:
                    with st.spinner("Flash 모델로 기사 논조·핵심 쟁점을 스터디하는 중..."):
                        study_txt, study_meta = pr_engine.synthesize_media_study(
                            articles=media_articles,
                            actor_role=current_role,
                        )
                    db.save_media_study_summary(crypto, study_txt, updated_by=current_role)
                    sync_vault_after_mutation("update 4-outlet media study")
                    st.success(f"기사 스터디 요약 갱신 완료 (${study_meta['cost_usd']:.4f})")
                    st.rerun()
                except BudgetHardCapError as exc:
                    st.error(str(exc))
                except Exception as exc:
                    st.error(f"스터디 요약 실패: {exc}")

        if media_study_summary:
            st.markdown("**기사 스터디 요약 (암호화 저장)**")
            st.info(media_study_summary)
        else:
            st.caption("기본 내장된 더벨·딜사이트·한국경제·매일경제 취재 체크리스트가 자동 적용됩니다.")

        with st.expander("기사 수동 추가", expanded=False):
            with st.form("tab5_manual_media_form", clear_on_submit=True):
                mm_col1, mm_col2 = st.columns([1, 2])
                with mm_col1:
                    mm_outlet = st.selectbox("매체", ["더벨", "딜사이트", "한국경제", "매일경제"], key="mm_outlet")
                with mm_col2:
                    mm_date = st.date_input("보도일", value=date.today(), key="mm_date").strftime("%Y-%m-%d")
                mm_title = st.text_input("기사 제목 *")
                mm_snippet = st.text_area("기사 핵심 요지 / 기자 질의 포인트", height="content")
                mm_url = st.text_input("기사 URL (선택)")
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
            mf_outlet = st.selectbox("매체 필터", ["전체", "더벨", "딜사이트", "한국경제", "매일경제"], key="tab5_m_filter")
            filtered_ma = [m for m in media_articles if mf_outlet == "전체" or m["outlet"] == mf_outlet]
            for ma in filtered_ma[:15]:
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


# ======================================================================
# [탭 6] KGC (코오롱글로벌 최근 일주일·한달 이슈 분석 및 홍보아이템 도출)
# ======================================================================
with tab_kgc:
    if budget_status.is_hard_capped:
        st.error(f"[하드캡 잠금] 월 누적 API 추정액이 ${budget_status.hard_cap_usd:.2f}에 도달해 분석 실행이 잠금되었습니다.")

    def _reset_tab6_kgc() -> None:
        _clear_persisted_keys("tab7_kgc_period", "tab7_kgc_start", "tab7_kgc_end")
        st.session_state["tab7_kgc_period"] = "최근 일주일"
        st.session_state["tab7_kgc_start"] = date.today() - timedelta(days=14)
        st.session_state["tab7_kgc_end"] = date.today()
        st.session_state.pop("tab7_last_kgc", None)

    kgc_c1, kgc_c2, kgc_c3 = st.columns([2.4, 1.0, 0.75], vertical_alignment="bottom")
    with kgc_c1:
        kgc_period = st.radio(
            "분석 기간",
            ["최근 일주일", "최근 한달", "직접 선택"],
            horizontal=True,
            key="tab7_kgc_period",
        )
    with kgc_c2:
        kgc_btn_slot = st.empty()
        kgc_run_clicked = kgc_btn_slot.button(
            "분석 실행",
            type="primary",
            use_container_width=True,
            disabled=budget_status.is_hard_capped,
            key="tab7_kgc_run_btn",
        )
    with kgc_c3:
        st.button(
            "초기화",
            key="tab7_kgc_reset_btn",
            use_container_width=True,
            on_click=_reset_tab6_kgc,
        )

    kgc_start_str = ""
    kgc_end_str = ""
    if kgc_period == "직접 선택":
        kd1, kd2 = st.columns(2)
        with kd1:
            kgc_dt_start = st.date_input("시작일", value=date.today() - timedelta(days=14), key="tab7_kgc_start")
            kgc_start_str = kgc_dt_start.strftime("%Y-%m-%d")
        with kd2:
            kgc_dt_end = st.date_input("종료일", value=date.today(), key="tab7_kgc_end")
            kgc_end_str = kgc_dt_end.strftime("%Y-%m-%d")

    if kgc_run_clicked:
        if not secrets.gemini_api_key:
            st.error("GEMINI_API_KEY가 설정되지 않았습니다.")
        elif kgc_period == "직접 선택" and kgc_start_str > kgc_end_str:
            st.error("시작일이 종료일보다 늦을 수 없습니다.")
        else:
            try:
                p_days = 7 if kgc_period == "최근 일주일" else 30
                period_lbl = f"{kgc_start_str} ~ {kgc_end_str}" if kgc_period == "직접 선택" else kgc_period
                _render_busy_progress(kgc_btn_slot, "실행", 0)
                _render_busy_progress(kgc_btn_slot, "실행", 25)
                kgc_articles = fetch_kgc_period_news(
                    company_name,
                    period_days=p_days,
                    max_articles=25,
                    start_date=kgc_start_str,
                    end_date=kgc_end_str,
                )
                _render_busy_progress(kgc_btn_slot, "실행", 50)
                if kgc_period == "직접 선택":
                    start_dt_kgc = kgc_start_str.replace("-", "")
                    end_dt_kgc = kgc_end_str.replace("-", "")
                else:
                    start_dt_kgc = (datetime.now(KST) - timedelta(days=p_days)).strftime("%Y%m%d")
                    end_dt_kgc = ""
                raw_recent_discs, _ = db.search_disclosures(
                    stock_code,
                    start_date=start_dt_kgc,
                    end_date=end_dt_kgc,
                    page=1,
                    page_size=25,
                )
                recent_discs_dedup = deduplicate_disclosures_prefer_latest(raw_recent_discs, limit=15)
                fin_kgc = db.get_financials(stock_code)
                gl_kgc = db.get_guidelines(crypto)
                _render_busy_progress(kgc_btn_slot, "실행", 75)
                kgc_res, kgc_meta = pr_engine.analyze_kgc_issues_and_pr_items(
                    period_label=period_lbl,
                    articles=kgc_articles,
                    recent_disclosures=recent_discs_dedup,
                    financials=fin_kgc,
                    guidelines=gl_kgc,
                    actor_role=current_role,
                )
                sync_usage_to_vault_silently("record kgc analysis api usage")
                _render_busy_progress(kgc_btn_slot, "실행", 100)
                st.session_state["tab7_last_kgc"] = {
                    "period": period_lbl,
                    "articles": kgc_articles,
                    "disclosures_count": len(recent_discs_dedup),
                    "result": kgc_res,
                    "meta": kgc_meta,
                }
                st.rerun()
            except BudgetHardCapError as exc:
                st.error(str(exc))
            except Exception as exc:
                st.error(f"KGC 이슈 분석 오류: {exc}")

    last_kgc = st.session_state.get("tab7_last_kgc")
    if last_kgc:
        k_res = last_kgc["result"]
        k_meta = last_kgc["meta"]
        k_arts = last_kgc.get("articles", [])
        st.divider()
        st.caption(
            f"분석 기간: {last_kgc['period']} · 수집 기사 {len(k_arts)}건 · "
            f"모델: `{k_meta.get('model_id')}` · 추정 비용 ${k_meta.get('cost_usd', 0.0):.4f}"
        )
        render_comment_card(
            title=f"1. {company_name} 이슈 총평 ({last_kgc['period']})",
            subtitle="기사·공시·재무 종합 분석",
            body=k_res.get("executive_summary", ""),
            variant="basic",
            copy_label="총평 복사",
            copy_key="tab7_kgc_sum",
        )
        k_issues = k_res.get("key_issues", [])
        if k_issues:
            with st.container(border=True):
                st.markdown("#### 2. 주요 이슈 및 보도 논조 분석")
                st.markdown("\n".join(f"- {iss}" for iss in k_issues))

        pr_ideas = k_res.get("pr_items", [])
        if pr_ideas:
            st.markdown("#### 3. 도출된 홍보 아이템")
            for idx_p, idea in enumerate(pr_ideas, start=1):
                idea_body = (
                    f"[기획 각도]\n{idea.get('angle', '')}\n\n"
                    f"[팩트 근거]\n{idea.get('fact_basis', '')}\n\n"
                    f"[추천 배포 형태·매체]\n{idea.get('target_format', '')}"
                )
                render_comment_card(
                    title=f"아이템 {idx_p}. {idea.get('title', '')}",
                    subtitle=idea.get("target_format", "홍보 기획안"),
                    body=idea_body,
                    variant="short",
                    copy_label=f"아이템 {idx_p} 복사",
                    copy_key=f"tab7_pr_item_{idx_p}",
                )

        k_risks = k_res.get("risk_watch", [])
        if k_risks:
            with st.container(border=True):
                st.markdown("#### 4. 리스크 모니터링 및 주의 사항")
                st.markdown("\n".join(f"- {r}" for r in k_risks))

        if k_arts:
            with st.expander(f"분석에 활용한 {company_name} 기사 목록 ({len(k_arts)}건)", expanded=False):
                art_df_k = pd.DataFrame(
                    [
                        {
                            "날짜": a.get("published_at", "-"),
                            "매체": a.get("outlet", ""),
                            "제목": a.get("title", ""),
                            "링크": a.get("url", ""),
                        }
                        for a in k_arts
                    ]
                )
                st.dataframe(
                    art_df_k,
                    use_container_width=True,
                    hide_index=True,
                    column_config={"링크": st.column_config.LinkColumn("원문", display_text="기사 보기")},
                )

        # 가장 마지막 섹션: CEO 주간회의 보고용 주간 아젠다 (주간회의 Summary 양식 + 보고서 작성 가이드 v1.2)
        ceo_agenda_items = list(k_res.get("ceo_weekly_agenda") or [])
        if ceo_agenda_items:
            st.divider()
            st.markdown("#### 5. CEO 주간회의 보고 — 주간 아젠다 (커뮤니케이션팀)")
            _now_kst = datetime.now(KST)
            _summary_dt = f"{_now_kst.year}. {_now_kst.month}. {_now_kst.day}"
            _agenda_html_rows: list[str] = []
            _agenda_copy_lines: list[str] = []
            for _ag in ceo_agenda_items:
                _ag_title = str(_ag.get("agenda_title") or "").strip()
                _ag_subs = [str(s).strip() for s in (_ag.get("sub_bullets") or []) if str(s).strip()]
                if not _ag_title:
                    continue
                _agenda_copy_lines.append(f"• {_ag_title}")
                _sub_html = "".join(
                    f"<div style='margin:3px 0 3px 14px; text-indent:-10px; padding-left:10px; "
                    f"font-size:0.9rem; color:#1E293B; line-height:1.55;'>- {_html_mod.escape(sb)}</div>"
                    for sb in _ag_subs
                )
                for sb in _ag_subs:
                    _agenda_copy_lines.append(f"  - {sb}")
                _agenda_html_rows.append(
                    f"<div style='margin-bottom:10px;'>"
                    f"<div style='font-size:0.94rem; font-weight:700; color:#0F172A; line-height:1.5;'>"
                    f"• {_html_mod.escape(_ag_title)}</div>"
                    f"{_sub_html}"
                    f"</div>"
                )
            _summary_table_html = (
                "<div style='background:#FFFFFF; border:1px solid #CBD5E1; border-radius:10px; padding:18px 20px; margin-bottom:10px;'>"
                "<div style='text-align:center; font-size:1.18rem; font-weight:800; color:#0F172A; "
                "text-decoration:underline; text-underline-offset:4px; margin-bottom:4px;'>주간회의 Summary</div>"
                f"<div style='text-align:right; font-size:0.84rem; color:#475569; margin-bottom:10px;'>{_summary_dt}</div>"
                "<table style='width:100%; border-collapse:collapse; table-layout:fixed;'>"
                "<thead>"
                "<tr style='background:#E2E8F0;'>"
                "<th style='width:22%; border:1px solid #475569; padding:8px 10px; text-align:center; font-size:0.9rem; font-weight:700; color:#0F172A;'>구분</th>"
                "<th style='width:78%; border:1px solid #475569; padding:8px 10px; text-align:center; font-size:0.9rem; font-weight:700; color:#0F172A;'>주요 현안</th>"
                "</tr>"
                "</thead>"
                "<tbody>"
                "<tr>"
                "<td style='border:1px solid #475569; padding:12px 10px; text-align:center; vertical-align:top; "
                "font-size:0.92rem; font-weight:700; color:#0F172A;'>커뮤니케이션팀</td>"
                f"<td style='border:1px solid #475569; padding:12px 14px; vertical-align:top;'>{''.join(_agenda_html_rows)}</td>"
                "</tr>"
                "</tbody>"
                "</table>"
                "</div>"
            )
            st.markdown(_summary_table_html, unsafe_allow_html=True)
            render_comment_card(
                title="CEO 주간회의 Summary 복사용 텍스트 (커뮤니케이션팀)",
                subtitle=f"코오롱글로벌 커뮤니케이션팀 보고서 작성 가이드 v1.2 기준 · {last_kgc['period']}",
                body="\n".join(_agenda_copy_lines),
                variant="short",
                copy_label="주간 아젠다 복사",
                copy_key="tab7_kgc_ceo_agenda",
            )


# ======================================================================
# [탭 7] 업계 (시공능력평가 상위 20위 건설사 최근 일주일·한달 동향 및 이슈 분석)
# ======================================================================
with tab_industry:
    if budget_status.is_hard_capped:
        st.error(f"[하드캡 잠금] 월 누적 API 추정액이 ${budget_status.hard_cap_usd:.2f}에 도달해 분석 실행이 잠금되었습니다.")

    def _reset_tab7_industry() -> None:
        _clear_persisted_keys("tab8_ind_period", "tab8_ind_start", "tab8_ind_end")
        st.session_state["tab8_ind_period"] = "최근 일주일"
        st.session_state["tab8_ind_start"] = date.today() - timedelta(days=14)
        st.session_state["tab8_ind_end"] = date.today()
        st.session_state.pop("tab8_last_ind", None)

    ind_c1, ind_c2, ind_c3 = st.columns([2.4, 1.0, 0.75], vertical_alignment="bottom")
    with ind_c1:
        ind_period = st.radio(
            "분석 기간",
            ["최근 일주일", "최근 한달", "직접 선택"],
            horizontal=True,
            key="tab8_ind_period",
        )
    with ind_c2:
        ind_btn_slot = st.empty()
        ind_run_clicked = ind_btn_slot.button(
            "분석 실행",
            type="primary",
            use_container_width=True,
            disabled=budget_status.is_hard_capped,
            key="tab8_ind_run_btn",
        )
    with ind_c3:
        st.button(
            "초기화",
            key="tab8_ind_reset_btn",
            use_container_width=True,
            on_click=_reset_tab7_industry,
        )

    ind_start_str = ""
    ind_end_str = ""
    if ind_period == "직접 선택":
        id1, id2 = st.columns(2)
        with id1:
            ind_dt_start = st.date_input("시작일", value=date.today() - timedelta(days=14), key="tab8_ind_start")
            ind_start_str = ind_dt_start.strftime("%Y-%m-%d")
        with id2:
            ind_dt_end = st.date_input("종료일", value=date.today(), key="tab8_ind_end")
            ind_end_str = ind_dt_end.strftime("%Y-%m-%d")

    with st.expander("분석 대상: 시공능력평가 상위 20위 건설사 (2026년 기준)", expanded=False):
        top20_text = " · ".join(f"{rank}위 {name}" for rank, name, _ in TOP20_CONSTRUCTORS_2026)
        st.caption(top20_text)

    if ind_run_clicked:
        if not secrets.gemini_api_key:
            st.error("GEMINI_API_KEY가 설정되지 않았습니다.")
        elif ind_period == "직접 선택" and ind_start_str > ind_end_str:
            st.error("시작일이 종료일보다 늦을 수 없습니다.")
        else:
            try:
                p_days_ind = 7 if ind_period == "최근 일주일" else 30
                ind_period_lbl = f"{ind_start_str} ~ {ind_end_str}" if ind_period == "직접 선택" else ind_period
                _render_busy_progress(ind_btn_slot, "실행", 0)
                _render_busy_progress(ind_btn_slot, "실행", 30)
                ind_articles = fetch_top20_industry_news(
                    period_days=p_days_ind,
                    max_articles=45,
                    start_date=ind_start_str,
                    end_date=ind_end_str,
                )
                _render_busy_progress(ind_btn_slot, "실행", 65)
                gl_ind = db.get_guidelines(crypto)
                ind_res, ind_meta = pr_engine.analyze_top20_industry_trends(
                    period_label=ind_period_lbl,
                    articles=ind_articles,
                    guidelines=gl_ind,
                    actor_role=current_role,
                )
                sync_usage_to_vault_silently("record industry analysis api usage")
                _render_busy_progress(ind_btn_slot, "실행", 100)
                st.session_state["tab8_last_ind"] = {
                    "period": ind_period_lbl,
                    "articles": ind_articles,
                    "result": ind_res,
                    "meta": ind_meta,
                }
                st.rerun()
            except BudgetHardCapError as exc:
                st.error(str(exc))
            except Exception as exc:
                st.error(f"업계 동향 분석 오류: {exc}")

    last_ind = st.session_state.get("tab8_last_ind")
    if last_ind:
        i_res = last_ind["result"]
        i_meta = last_ind["meta"]
        i_arts = last_ind.get("articles", [])
        st.divider()
        st.caption(
            f"분석 기간: {last_ind['period']} · 시공능력평가 상위 20위 수집 기사 {len(i_arts)}건 · "
            f"모델: `{i_meta.get('model_id')}` · 추정 비용 ${i_meta.get('cost_usd', 0.0):.4f}"
        )
        render_comment_card(
            title=f"1. 건설업계 핵심 동향 총평 ({last_ind['period']})",
            subtitle="시공능력평가 상위 20위 건설사 기준",
            body=i_res.get("executive_summary", ""),
            variant="basic",
            copy_label="동향 총평 복사",
            copy_key="tab8_ind_sum",
        )
        if i_res.get("major_trends"):
            with st.container(border=True):
                st.markdown("#### 2. 업계 공통 주요 트렌드 및 이슈")
                st.markdown("\n".join(f"- {tr}" for tr in i_res["major_trends"]))
        if i_res.get("notable_peer_moves"):
            with st.container(border=True):
                st.markdown("#### 3. 주요 건설사별 주목할 움직임")
                st.markdown("\n".join(f"- {mv}" for mv in i_res["notable_peer_moves"]))
        if i_res.get("kgc_implications"):
            render_comment_card(
                title=f"4. {company_name} 홍보팀 시사점 및 벤치마킹 기회",
                subtitle="업계 동향 기반 선제 대응 방향",
                body="\n".join(f"- {imp}" for imp in i_res["kgc_implications"]),
                variant="short",
                copy_label="시사점 복사",
                copy_key="tab8_ind_imp",
            )
        if i_arts:
            with st.expander(f"수집된 상위 20위 건설사 기사 목록 ({len(i_arts)}건)", expanded=False):
                art_df_i = pd.DataFrame(
                    [
                        {
                            "건설사": a.get("company", ""),
                            "날짜": a.get("published_at", "-"),
                            "매체": a.get("outlet", ""),
                            "제목": a.get("title", ""),
                            "링크": a.get("url", ""),
                        }
                        for a in i_arts
                    ]
                )
                st.dataframe(
                    art_df_i,
                    use_container_width=True,
                    hide_index=True,
                    column_config={"링크": st.column_config.LinkColumn("원문", display_text="기사 보기")},
                )


# ======================================================================
# [탭 9] 메모 (영구 암호화 메모장 · 파일 첨부 · 검색 · 상단 고정 · 스티커 연동)
# ======================================================================
with tab_memo:
    def _reset_tab9_memo() -> None:
        _clear_persisted_keys("tab9_new_title", "tab9_new_pin", "tab9_new_body")
        st.session_state["tab9_new_title"] = ""
        st.session_state["tab9_new_pin"] = False
        st.session_state["tab9_new_body"] = ""
        st.session_state["tab9_mm_staged_files"] = []
        st.session_state["tab9_mm_up_nonce"] = int(st.session_state.get("tab9_mm_up_nonce", 0)) + 1

    _mm_up_nonce = int(st.session_state.get("tab9_mm_up_nonce", 0))
    _mm_rep_nonce = int(st.session_state.get("tab9_mm_rep_nonce", 0))
    _mm_staged = list(st.session_state.get("tab9_mm_staged_files") or [])

    with st.container(border=True):
        mc1, mc2 = st.columns([3.0, 1.0], vertical_alignment="center")
        with mc1:
            new_memo_title = st.text_input(
                "제목",
                placeholder="제목",
                key="tab9_new_title",
                label_visibility="collapsed",
            )
        with mc2:
            new_memo_pin = st.checkbox("상단 고정", value=False, key="tab9_new_pin")
        new_memo_body = st.text_area(
            "내용",
            placeholder="내용",
            height=240,
            key="tab9_new_body",
            label_visibility="collapsed",
        )

        if _mm_staged:
            mm_replaced = None
            with st.container(key="tab9_memo_file_bar"):
                mmf_up, mmf_name, mmf_del = st.columns([0.68, 4.38, 0.44], vertical_alignment="center")
                with mmf_up:
                    with st.container(key="tab9_memo_file_btn"):
                        mm_uploaded = st.file_uploader(
                            "파일",
                            accept_multiple_files=True,
                            key=f"tab9_mm_files_{_mm_up_nonce}",
                            label_visibility="collapsed",
                        )
                with mmf_name:
                    st.markdown(
                        _render_file_bar_rows_html(
                            [
                                (
                                    str(_ma.get("name") or "첨부파일"),
                                    _format_file_size_label(int(_ma.get("size") or 0)),
                                )
                                for _ma in _mm_staged
                            ]
                        ),
                        unsafe_allow_html=True,
                    )
                with mmf_del:
                    if st.button("", icon=":material/close:", help="파일 삭제", key="tab9_mm_del_all", use_container_width=True):
                        st.session_state["tab9_mm_staged_files"] = []
                        st.rerun()
        else:
            mm_replaced = None
            with st.container(key="tab9_memo_dropzone_full"):
                mm_uploaded = st.file_uploader(
                    "파일",
                    accept_multiple_files=True,
                    key=f"tab9_mm_files_{_mm_up_nonce}",
                    label_visibility="collapsed",
                )

        if mm_uploaded:
            _new_staged, _mm_warns = _encode_memo_uploaded_files(list(mm_uploaded), existing=_mm_staged)
            if _mm_warns:
                st.session_state["tab9_mm_flash_warns"] = _mm_warns
            st.session_state["tab9_mm_staged_files"] = _new_staged
            st.session_state["tab9_mm_up_nonce"] = _mm_up_nonce + 1
            st.rerun()
        if mm_replaced:
            _rep_staged, _mm_warns = _encode_memo_uploaded_files(list(mm_replaced), existing=[])
            if _mm_warns:
                st.session_state["tab9_mm_flash_warns"] = _mm_warns
            st.session_state["tab9_mm_staged_files"] = _rep_staged
            st.session_state["tab9_mm_rep_nonce"] = _mm_rep_nonce + 1
            st.rerun()

        for _mw in st.session_state.pop("tab9_mm_flash_warns", []):
            st.warning(_mw)

        mm_act_l, mm_act_r = st.columns([4.6, 0.85], vertical_alignment="center")
        with mm_act_l:
            mm_save_clicked = st.button("저장", type="primary", use_container_width=True, key="tab9_new_save")
        with mm_act_r:
            st.button(
                "초기화",
                key="tab9_memo_reset_btn",
                use_container_width=True,
                on_click=_reset_tab9_memo,
            )

        if mm_save_clicked:
            if not new_memo_title.strip() and not new_memo_body.strip() and not _mm_staged:
                st.error("제목, 내용 또는 첨부파일 중 하나 이상을 입력하세요.")
            else:
                if new_memo_title.strip():
                    auto_title = new_memo_title.strip()
                elif new_memo_body.strip():
                    auto_title = new_memo_body.strip().splitlines()[0][:40]
                elif _mm_staged:
                    auto_title = Path(str(_mm_staged[0].get("name") or "첨부파일")).stem or "제목 없음"
                else:
                    auto_title = "제목 없음"
                mid = db.add_memo(
                    crypto,
                    title=auto_title,
                    content=new_memo_body,
                    attachments=_mm_staged,
                    is_sticky=False,
                    is_pinned=new_memo_pin,
                    author_role=current_role,
                )
                sync_vault_after_mutation(f"add memo #{mid}")
                st.success("메모가 암호화 저장되었습니다.")
                st.rerun()

    all_memos = db.list_memos(crypto, is_sticky=False)
    ms_hdr, ms_inp, ms_btn = st.columns([2.3, 2.1, 0.72], vertical_alignment="center")
    memo_hdr_slot = ms_hdr.empty()
    with ms_inp:
        memo_kw = st.text_input(
            "메모 검색",
            placeholder="",
            key="tab9_memo_kw",
            label_visibility="collapsed",
        )
    with ms_btn:
        if st.button("검색", key="tab9_memo_search_btn", use_container_width=True):
            st.session_state["tab9_memo_page"] = 1
            st.rerun()
    if memo_kw.strip():
        _mk = memo_kw.strip().lower()
        filtered_memos = [
            m
            for m in all_memos
            if _mk in (
                f"{m['title']} {m['content']} "
                + " ".join(str(a.get("name") or "") for a in (m.get("attachments") or []))
            ).lower()
        ]
    else:
        filtered_memos = all_memos

    memo_hdr_slot.markdown(f"**저장된 메모 ({len(filtered_memos)}건)**")
    if not filtered_memos:
        st.caption("저장된 메모가 없습니다.")
    else:
        m_page_size = 10
        m_total = len(filtered_memos)
        m_total_pages = max(1, (m_total + m_page_size - 1) // m_page_size)
        m_cur_page = max(1, min(m_total_pages, int(st.session_state.get("tab9_memo_page", 1))))
        st.session_state["tab9_memo_page"] = m_cur_page
        m_start = (m_cur_page - 1) * m_page_size
        m_slice = filtered_memos[m_start : m_start + m_page_size]

        with st.container(border=True, key="otr_memo_tbl"):
            _mm_col_spec = [0.60, 1.00, 4.30, 0.50, 0.50]
            with st.container(key="otr_memo_hdr"):
                mh1, mh2, mh3, mh4, mh5 = st.columns(_mm_col_spec, vertical_alignment="center")
                mh1.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>No</div>", unsafe_allow_html=True)
                mh2.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>날짜</div>", unsafe_allow_html=True)
                mh3.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>제목</div>", unsafe_allow_html=True)
                mh4.markdown("", unsafe_allow_html=True)
                mh5.markdown("", unsafe_allow_html=True)

            for m_off, mm in enumerate(m_slice):
                row_no = m_total - (m_start + m_off)
                mid = int(mm["id"])
                m_dt_short = str(mm.get("updated_at") or mm.get("created_at") or "")[:10]
                m_title_clean = str(mm.get("title") or "(제목 없음)").strip()
                m_atts = list(mm.get("attachments") or [])
                _mm_lbl = m_title_clean
                if mm.get("is_pinned"):
                    _mm_lbl = f"[고정] {_mm_lbl}"
                if m_atts:
                    _mm_lbl = f"{_mm_lbl} [첨부 {len(m_atts)}]"
                _mm_stripe = "even" if m_off % 2 == 0 else "odd"
                with st.container(key=f"otr_memo_row_{_mm_stripe}_{m_cur_page}_{m_off}"):
                    mr1, mr2, mr3, mr4, mr5 = st.columns(_mm_col_spec, vertical_alignment="center")
                    mr1.markdown(
                        f"<div style='text-align:center;font-size:0.86rem;white-space:nowrap;'>{row_no}</div>",
                        unsafe_allow_html=True,
                    )
                    mr2.markdown(
                        f"<div style='text-align:center;font-size:0.85rem;white-space:nowrap;'>{_html_mod.escape(m_dt_short or '-')}</div>",
                        unsafe_allow_html=True,
                    )
                    if mr3.button(
                        _escape_btn_label(_mm_lbl),
                        type="tertiary",
                        help="원문 보기",
                        key=f"tab9_memo_open_{mid}_{m_cur_page}",
                        use_container_width=True,
                    ):
                        open_memo_view_dialog(mm)
                    _att_names_line = (
                        "\n[첨부파일] " + ", ".join(str(a.get("name") or "") for a in m_atts)
                        if m_atts
                        else ""
                    )
                    _m_dl_body = f"[제목] {m_title_clean}\n[날짜] {m_dt_short}{_att_names_line}\n\n{str(mm.get('content') or '')}"
                    _m_dl_stem = _re_mod.sub(r'[\\/:*?"<>|]+', "_", m_title_clean).strip() or f"memo_{mid}"
                    mr4.download_button(
                        "",
                        data=("\ufeff" + _m_dl_body).encode("utf-8"),
                        file_name=f"{_m_dl_stem}.txt",
                        mime="text/plain",
                        icon=":material/download:",
                        help="메모 텍스트 다운로드",
                        key=f"tab9_memo_dl_{mid}_{m_cur_page}",
                        use_container_width=True,
                    )
                    if mr5.button(
                        "",
                        icon=":material/edit:",
                        help="수정 / 삭제",
                        key=f"tab9_memo_edit_{mid}_{m_cur_page}",
                        use_container_width=True,
                    ):
                        open_memo_edit_dialog(mm)

        if m_total > 0:
            render_table_pagination(
                cur_page=m_cur_page,
                total_pages=m_total_pages,
                state_key="tab9_memo_page",
                key_prefix="tab9_memo",
            )


# ======================================================================
# [탭 9] 통계 (기간별 당사 뉴스 보도량 · 논조 · 주제 · 매체 · 키워드 통계 분석)
# ======================================================================
with tab_stats:
    _STATS_POS_HINTS = (
        "수주", "계약", "착공", "준공", "완판", "흑자", "성장", "확대", "돌파", "수상",
        "선정", "협약", "MOU", "개선", "호조", "친환경", "풍력", "모듈러", "신사업",
        "흥행", "청약", "최고", "상승", "반등", "강화", "배당", "혁신", "출시", "개최",
    )
    _STATS_NEG_HINTS = (
        "사고", "사망", "추락", "붕괴", "화재", "중대재해", "소송", "갈등", "분쟁", "피해",
        "적자", "손실", "하락", "급감", "위기", "리스크", "부실", "우려", "압수수색", "조사",
        "과징금", "담합", "비리", "리베이트", "파업", "미분양", "지연", "철회", "경고", "제재",
    )
    _STATS_CAT_RULES: list[tuple[str, tuple[str, ...]]] = [
        ("안전·규제·리스크", ("안전", "중대재해", "사고", "화재", "붕괴", "소송", "공정위", "담합", "리베이트", "과징금", "제재", "조사", "분쟁", "갈등", "하자")),
        ("수주·분양", ("수주", "시공권", "재건축", "재개발", "정비사업", "분양", "청약", "하늘채", "모델하우스", "착공", "준공", "공급계약", "도급", "입주")),
        ("실적·재무", ("실적", "매출", "영업이익", "순이익", "적자", "흑자", "PF", "부채", "차입", "신용등급", "유상증자", "회사채", "배당", "주가", "IR")),
        ("신사업·ESG", ("풍력", "수소", "모듈러", "수처리", "친환경", "신재생", "탄소", "ESG", "스마트건설", "에너지", "태양광", "해상풍력", "바이오")),
        ("경영·인사·지배구조", ("대표이사", "사장", "인사", "임원", "주총", "주주총회", "이사회", "합병", "지배구조", "조직개편", "코오롱그룹", "계열사")),
        ("브랜드·사회공헌", ("캠페인", "봉사", "기부", "후원", "장학", "수상", "디자인", "브랜드", "사회공헌", "스포츠", "골프", "마라톤")),
    ]
    _STATS_STOPWORDS = frozenset({
        "코오롱글로벌", "코오롱", "글로벌", "건설", "건설사", "기자", "뉴스", "보도", "관련", "올해",
        "지난해", "최근", "이번", "통해", "대해", "위해", "따라", "기준", "대비", "이상", "이하",
        "국내", "해외", "시장", "업계", "기업", "그룹", "사업", "추진", "진행", "예정", "밝혀",
        "전망", "기록", "달성", "규모", "억원", "만원", "퍼센트", "종합", "단독", "속보", "포토",
    })

    def _classify_news_local(art: dict[str, Any]) -> tuple[str, str]:
        blob = f"{art.get('title', '')} {art.get('snippet', '')}"
        pos_hits = sum(1 for kw in _STATS_POS_HINTS if kw in blob)
        neg_hits = sum(1 for kw in _STATS_NEG_HINTS if kw in blob)
        if neg_hits > pos_hits and neg_hits >= 1:
            tone = "부정"
        elif pos_hits > neg_hits and pos_hits >= 1:
            tone = "긍정"
        else:
            tone = "중립"

        cat = "기타"
        for cname, kws in _STATS_CAT_RULES:
            if any(kw in blob for kw in kws):
                cat = cname
                break
        return tone, cat

    def _extract_stats_keywords(arts: list[dict[str, Any]], top_n: int | None = None) -> list[tuple[str, int]]:
        counts: dict[str, int] = {}
        for a in arts:
            txt = f"{a.get('title', '')} {a.get('snippet', '')}"
            tokens = _re_mod.findall(r"[가-힣]{2,}|[A-Za-z]{2,}", txt)
            seen_in_art: set[str] = set()
            for tok in tokens:
                tok_clean = tok.strip()
                if len(tok_clean) < 2 or tok_clean in _STATS_STOPWORDS or tok_clean == company_name:
                    continue
                if tok_clean in seen_in_art:
                    continue
                seen_in_art.add(tok_clean)
                counts[tok_clean] = counts.get(tok_clean, 0) + 1
        ordered = sorted(counts.items(), key=lambda x: (-x[1], x[0]))
        return ordered[:top_n] if top_n is not None else ordered

    def _reset_tab8_stats() -> None:
        _clear_persisted_keys(
            "tab9_stats_period",
            "tab9_stats_start",
            "tab9_stats_end",
            "tab9_sf_tone",
            "tab9_sf_cat",
        )
        st.session_state["tab9_stats_period"] = "최근 일주일"
        st.session_state["tab9_stats_start"] = date.today() - timedelta(days=30)
        st.session_state["tab9_stats_end"] = date.today()
        st.session_state["tab9_sf_tone"] = "전체"
        st.session_state["tab9_sf_cat"] = "전체"
        st.session_state["tab9_stats_page"] = 1
        st.session_state["tab8_ol_page"] = 1
        st.session_state["tab8_kw_page"] = 1
        st.session_state.pop("tab9_last_news_stats", None)

    st_c1, st_c2, st_c3 = st.columns([2.5, 1.05, 0.75], vertical_alignment="bottom")
    with st_c1:
        stats_period = st.radio(
            "통계 분석 기간",
            ["최근 일주일", "최근 한달", "최근 3개월", "직접 선택"],
            horizontal=True,
            key="tab9_stats_period",
        )
    with st_c2:
        stats_btn_slot = st.empty()
        stats_run_clicked = stats_btn_slot.button(
            "통계 분석 실행",
            type="primary",
            use_container_width=True,
            key="tab9_stats_run_btn",
        )
    with st_c3:
        st.button(
            "초기화",
            key="tab9_stats_reset_btn",
            use_container_width=True,
            on_click=_reset_tab8_stats,
        )

    stats_start_str = ""
    stats_end_str = ""
    if stats_period == "직접 선택":
        sd1, sd2 = st.columns(2)
        with sd1:
            stats_dt_start = st.date_input("시작일", value=date.today() - timedelta(days=30), key="tab9_stats_start")
            stats_start_str = stats_dt_start.strftime("%Y-%m-%d")
        with sd2:
            stats_dt_end = st.date_input("종료일", value=date.today(), key="tab9_stats_end")
            stats_end_str = stats_dt_end.strftime("%Y-%m-%d")

    stats_use_ai = st.checkbox(
        "AI 논조·주제 심층 분석 및 종합 리포트 포함",
        value=bool(secrets.gemini_api_key and not budget_status.is_hard_capped),
        disabled=budget_status.is_hard_capped or not bool(secrets.gemini_api_key),
        key="tab9_stats_use_ai",
    )

    if stats_run_clicked:
        if stats_period == "직접 선택" and stats_start_str > stats_end_str:
            st.error("시작일이 종료일보다 늦을 수 없습니다.")
        else:
            try:
                _render_busy_progress(stats_btn_slot, "실행", 0)
                if stats_period == "최근 일주일":
                    s_days = 7
                    s_start_iso = (date.today() - timedelta(days=7)).strftime("%Y-%m-%d")
                    s_end_iso = date.today().strftime("%Y-%m-%d")
                elif stats_period == "최근 한달":
                    s_days = 30
                    s_start_iso = (date.today() - timedelta(days=30)).strftime("%Y-%m-%d")
                    s_end_iso = date.today().strftime("%Y-%m-%d")
                elif stats_period == "최근 3개월":
                    s_days = 90
                    s_start_iso = (date.today() - timedelta(days=90)).strftime("%Y-%m-%d")
                    s_end_iso = date.today().strftime("%Y-%m-%d")
                else:
                    s_start_iso = stats_start_str
                    s_end_iso = stats_end_str
                    s_days = max(1, (date.fromisoformat(s_end_iso) - date.fromisoformat(s_start_iso)).days + 1)

                period_lbl_s = f"{s_start_iso} ~ {s_end_iso}"
                _render_busy_progress(stats_btn_slot, "실행", 25)

                fetched_news = fetch_kgc_period_news(
                    company_name,
                    period_days=s_days,
                    max_articles=80,
                    start_date=s_start_iso if stats_period == "직접 선택" else "",
                    end_date=s_end_iso if stats_period == "직접 선택" else "",
                )
                # DB에 수집·저장된 기사 중 해당 기간 기사도 중복 제거해 병합
                merged_news: list[dict[str, Any]] = []
                seen_norm_titles: set[str] = set()
                for _fa in fetched_news:
                    _tn = _re_mod.sub(r"\s+", " ", str(_fa.get("title") or "")).strip()
                    if not _tn or _tn in seen_norm_titles:
                        continue
                    seen_norm_titles.add(_tn)
                    merged_news.append(
                        {
                            "title": _tn,
                            "outlet": str(_fa.get("outlet") or "미상").strip() or "미상",
                            "published_at": str(_fa.get("published_at") or "-")[:10],
                            "snippet": str(_fa.get("snippet") or "").strip(),
                            "url": str(_fa.get("url") or "").strip(),
                        }
                    )
                for _da in db.list_media_articles(stock_code, limit=300):
                    _d_pub = str(_da.get("published_at") or "")[:10]
                    if len(_d_pub) == 10 and s_start_iso <= _d_pub <= s_end_iso:
                        _tn = _re_mod.sub(r"\s+", " ", str(_da.get("title") or "")).strip()
                        if not _tn or _tn in seen_norm_titles:
                            continue
                        seen_norm_titles.add(_tn)
                        merged_news.append(
                            {
                                "title": _tn,
                                "outlet": str(_da.get("outlet") or "미상").strip() or "미상",
                                "published_at": _d_pub,
                                "snippet": str(_da.get("snippet") or "").strip(),
                                "url": str(_da.get("url") or "").strip(),
                            }
                        )
                merged_news.sort(key=lambda x: x.get("published_at", ""), reverse=True)
                _render_busy_progress(stats_btn_slot, "실행", 55)

                ai_report: dict[str, Any] | None = None
                ai_meta_s: dict[str, Any] = {}
                cls_map: dict[int, tuple[str, str]] = {}

                if merged_news and stats_use_ai and secrets.gemini_api_key and not budget_status.is_hard_capped:
                    _render_busy_progress(stats_btn_slot, "실행", 75)
                    ai_res_s, ai_meta_s = pr_engine.analyze_company_news_statistics(
                        period_label=period_lbl_s,
                        articles=merged_news[:80],
                        actor_role=current_role,
                    )
                    sync_usage_to_vault_silently("record news statistics api usage")
                    ai_report = ai_res_s
                    for _ci in ai_res_s.get("article_classifications") or []:
                        _idx_i = int(_ci.get("index") or 0)
                        _t_val = str(_ci.get("tone") or "").strip()
                        _c_val = str(_ci.get("category") or "").strip()
                        if _t_val not in ("긍정", "중립", "부정"):
                            _t_val = "중립"
                        if not _c_val:
                            _c_val = "기타"
                        if _idx_i >= 1:
                            cls_map[_idx_i] = (_t_val, _c_val)

                enriched_news: list[dict[str, Any]] = []
                for idx_a, art in enumerate(merged_news, start=1):
                    if idx_a in cls_map:
                        t_lbl, c_lbl = cls_map[idx_a]
                    else:
                        t_lbl, c_lbl = _classify_news_local(art)
                    enriched_news.append({**art, "tone": t_lbl, "category": c_lbl})

                _render_busy_progress(stats_btn_slot, "실행", 100)
                st.session_state["tab9_last_news_stats"] = {
                    "period_label": period_lbl_s,
                    "period_days": s_days,
                    "articles": enriched_news,
                    "ai_report": ai_report,
                    "ai_meta": ai_meta_s,
                    "generated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"),
                }
                st.session_state["tab9_stats_page"] = 1
                st.session_state["tab8_ol_page"] = 1
                st.session_state["tab8_kw_page"] = 1
                st.rerun()
            except BudgetHardCapError as exc:
                st.error(str(exc))
            except Exception as exc:
                st.error(f"뉴스 통계 분석 오류: {exc}")

    last_stats = st.session_state.get("tab9_last_news_stats")
    if last_stats:
        s_arts = list(last_stats.get("articles") or [])
        s_period_lbl = str(last_stats.get("period_label") or "")
        s_period_days = max(1, int(last_stats.get("period_days") or 1))
        s_ai_rep = last_stats.get("ai_report")
        s_ai_meta = last_stats.get("ai_meta") or {}

        st.divider()
        st.caption(f"기간: {s_period_lbl} ({s_period_days}일)")

        if not s_arts:
            st.info("선택한 기간에 수집된 당사 뉴스 기사가 없습니다. 기간을 넓혀 다시 실행해 보세요.")
        else:
            tot_cnt = len(s_arts)
            daily_avg = tot_cnt / float(s_period_days)
            pos_cnt = sum(1 for a in s_arts if a.get("tone") == "긍정")
            neu_cnt = sum(1 for a in s_arts if a.get("tone") == "중립")
            neg_cnt = sum(1 for a in s_arts if a.get("tone") == "부정")
            pos_pct = (pos_cnt / tot_cnt) * 100.0
            neu_pct = (neu_cnt / tot_cnt) * 100.0
            neg_pct = (neg_cnt / tot_cnt) * 100.0

            outlet_counts: dict[str, int] = {}
            for a in s_arts:
                ol = str(a.get("outlet") or "미상").strip() or "미상"
                outlet_counts[ol] = outlet_counts.get(ol, 0) + 1
            top_outlets = sorted(outlet_counts.items(), key=lambda x: (-x[1], x[0]))
            top_ol_name = top_outlets[0][0] if top_outlets else "-"
            top_ol_cnt = top_outlets[0][1] if top_outlets else 0
            top_ol_pct = (top_ol_cnt / tot_cnt) * 100.0 if tot_cnt else 0.0

            # 1) 핵심 KPI 카드 4열 (동일 높이 · 말줄임 방지 · 가운데 정렬 3단 구조)
            kpi_html = f"""
            <div class="otr-stats-kpi-grid" style="display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin:6px 0 18px 0;">
                <div class="otr-stats-kpi-card" style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:10px;padding:14px 16px;display:flex;flex-direction:column;justify-content:space-between;align-items:center;text-align:center;min-height:98px;box-sizing:border-box;">
                    <div class="otr-stats-kpi-label" style="font-size:0.80rem;font-weight:600;color:#64748B;">총 보도 건수</div>
                    <div class="otr-stats-kpi-val" style="font-size:1.38rem;font-weight:700;color:#0F172A;line-height:1.25;margin:4px 0;">{tot_cnt:,}건</div>
                    <div class="otr-stats-kpi-sub" style="font-size:0.78rem;color:#64748B;">분석 기간 {s_period_days}일</div>
                </div>
                <div class="otr-stats-kpi-card" style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:10px;padding:14px 16px;display:flex;flex-direction:column;justify-content:space-between;align-items:center;text-align:center;min-height:98px;box-sizing:border-box;">
                    <div class="otr-stats-kpi-label" style="font-size:0.80rem;font-weight:600;color:#64748B;">일평균 보도량</div>
                    <div class="otr-stats-kpi-val" style="font-size:1.38rem;font-weight:700;color:#0F172A;line-height:1.25;margin:4px 0;">{daily_avg:.1f}건/일</div>
                    <div class="otr-stats-kpi-sub" style="font-size:0.78rem;color:#64748B;">보도 매체 {len(outlet_counts):,}곳</div>
                </div>
                <div class="otr-stats-kpi-card" style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:10px;padding:14px 16px;display:flex;flex-direction:column;justify-content:space-between;align-items:center;text-align:center;min-height:98px;box-sizing:border-box;">
                    <div class="otr-stats-kpi-label" style="font-size:0.80rem;font-weight:600;color:#64748B;">긍정 / 부정 비중</div>
                    <div class="otr-stats-kpi-val" style="font-size:1.32rem;font-weight:700;line-height:1.25;margin:4px 0;white-space:nowrap;">
                        <span style="color:#0F766E;">{pos_pct:.0f}%</span>
                        <span style="color:#CBD5E1;font-weight:400;margin:0 3px;">/</span>
                        <span style="color:#DC2626;">{neg_pct:.0f}%</span>
                    </div>
                    <div class="otr-stats-kpi-sub" style="font-size:0.78rem;color:#64748B;">중립 {neu_pct:.0f}% ({neu_cnt}건)</div>
                </div>
                <div class="otr-stats-kpi-card" style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:10px;padding:14px 16px;display:flex;flex-direction:column;justify-content:space-between;align-items:center;text-align:center;min-height:98px;box-sizing:border-box;">
                    <div class="otr-stats-kpi-label" style="font-size:0.80rem;font-weight:600;color:#64748B;">최다 보도 매체</div>
                    <div class="otr-stats-kpi-val" style="font-size:1.22rem;font-weight:700;color:#0F172A;line-height:1.25;margin:4px 0;word-break:keep-all;">{_html_mod.escape(top_ol_name)}</div>
                    <div class="otr-stats-kpi-sub" style="font-size:0.78rem;color:#64748B;">{top_ol_cnt}건 ({top_ol_pct:.1f}%)</div>
                </div>
            </div>
            """
            st.markdown(kpi_html, unsafe_allow_html=True)

            # 2) 일자별 보도량 추이 (가로 날짜 라벨 · 논조별 스택 막대 차트)
            st.markdown("**일자별 보도량 추이**")
            daily_rows: dict[str, dict[str, int]] = {}
            for a in s_arts:
                dt_k = str(a.get("published_at") or "-")[:10]
                if len(dt_k) != 10:
                    continue
                bucket = daily_rows.setdefault(dt_k, {"긍정": 0, "중립": 0, "부정": 0})
                t_k = a.get("tone", "중립")
                if t_k not in bucket:
                    t_k = "중립"
                bucket[t_k] += 1
            if daily_rows:
                sorted_dts = sorted(daily_rows.keys())
                multi_year = len({d[:4] for d in sorted_dts}) > 1
                chart_records: list[dict[str, Any]] = []
                ordered_labels: list[str] = []
                for d_iso in sorted_dts:
                    d_lbl = f"{d_iso[2:4]}.{d_iso[5:7]}.{d_iso[8:10]}" if multi_year else f"{d_iso[5:7]}.{d_iso[8:10]}"
                    ordered_labels.append(d_lbl)
                    for tone_k in ("긍정", "중립", "부정"):
                        cnt_val = int(daily_rows[d_iso].get(tone_k, 0))
                        if cnt_val > 0:
                            chart_records.append(
                                {
                                    "일자": d_lbl,
                                    "전체날짜": d_iso,
                                    "논조": tone_k,
                                    "건수": cnt_val,
                                }
                            )
                label_angle = 0 if len(ordered_labels) <= 14 else -35
                bar_sz = 26 if len(ordered_labels) <= 12 else 14
                max_daily_tot = max(
                    sum(int(daily_rows[d_iso].get(tk, 0)) for tk in ("긍정", "중립", "부정"))
                    for d_iso in sorted_dts
                )
                y_max = max(5, int(max_daily_tot * 1.26) + 2)
                st.vega_lite_chart(
                    chart_records,
                    {
                        "height": 290,
                        "layer": [
                            {
                                "mark": {
                                    "type": "bar",
                                    "cornerRadiusTopLeft": 3,
                                    "cornerRadiusTopRight": 3,
                                    "size": bar_sz,
                                },
                                "encoding": {
                                    "x": {
                                        "field": "일자",
                                        "type": "ordinal",
                                        "sort": ordered_labels,
                                        "axis": {
                                            "title": None,
                                            "labelAngle": label_angle,
                                            "labelFontSize": 12,
                                            "labelColor": "#334155",
                                            "labelPadding": 8,
                                            "labelOverlap": "parity",
                                        },
                                    },
                                    "y": {
                                        "field": "건수",
                                        "type": "quantitative",
                                        "scale": {"domain": [0, y_max]},
                                        "axis": {
                                            "title": "기사 수(건)",
                                            "titleAngle": 0,
                                            "titleAlign": "left",
                                            "titleAnchor": "end",
                                            "titleX": -24,
                                            "titleY": -4,
                                            "titleFontSize": 12,
                                            "titleFontWeight": 600,
                                            "titleColor": "#475569",
                                            "labelFontSize": 12,
                                            "labelColor": "#475569",
                                            "tickMinStep": 1,
                                            "format": "d",
                                            "gridColor": "#E2E8F0",
                                        },
                                    },
                                    "color": {
                                        "field": "논조",
                                        "type": "nominal",
                                        "scale": {
                                            "domain": ["긍정", "중립", "부정"],
                                            "range": ["#0D9488", "#94A3B8", "#DC2626"],
                                        },
                                        "legend": {
                                            "title": None,
                                            "orient": "top-right",
                                            "direction": "horizontal",
                                            "offset": 4,
                                            "padding": 4,
                                            "fillColor": "rgba(255,255,255,0.88)",
                                            "cornerRadius": 6,
                                            "labelFontSize": 12,
                                            "labelColor": "#334155",
                                        },
                                    },
                                    "tooltip": [
                                        {"field": "전체날짜", "type": "nominal", "title": "날짜"},
                                        {"field": "논조", "type": "nominal", "title": "논조"},
                                        {"field": "건수", "type": "quantitative", "title": "건수"},
                                    ],
                                },
                            },
                            {
                                "mark": {
                                    "type": "text",
                                    "dy": -7,
                                    "fontSize": 12,
                                    "fontWeight": 700,
                                    "color": "#0F172A",
                                },
                                "encoding": {
                                    "x": {"field": "일자", "type": "ordinal", "sort": ordered_labels},
                                    "y": {"aggregate": "sum", "field": "건수", "type": "quantitative"},
                                    "text": {"aggregate": "sum", "field": "건수", "type": "quantitative", "format": "d"},
                                },
                            },
                        ],
                        "config": {"view": {"stroke": "transparent"}},
                    },
                    use_container_width=True,
                )
            else:
                st.caption("일자 정보가 포함된 기사가 없어 일별 추이 차트를 생략합니다.")

            def _match_articles_by_kw(keyword_tok: str) -> list[dict[str, Any]]:
                matched_kw_arts: list[dict[str, Any]] = []
                for _art_k in s_arts:
                    _toks = set(_re_mod.findall(r"[가-힣]{2,}|[A-Za-z]{2,}", f"{_art_k.get('title', '')} {_art_k.get('snippet', '')}"))
                    if keyword_tok in _toks:
                        matched_kw_arts.append(_art_k)
                return matched_kw_arts

            # 3) 논조 분포 & 주제(카테고리) 분포 (2열 · 헤더/논조 가운데 정렬 · 건수 클릭 시 해당 기사 보기)
            cat_counts: dict[str, int] = {}
            for a in s_arts:
                ck = str(a.get("category") or "기타")
                cat_counts[ck] = cat_counts.get(ck, 0) + 1
            cat_sorted = sorted(cat_counts.items(), key=lambda x: (-x[1], x[0]))
            cat_df = pd.DataFrame(
                [
                    {"주제": k, "건수": v, "비중(%)": round((v / tot_cnt) * 100.0, 1)}
                    for k, v in cat_sorted
                ]
            )
            st_col_l, st_col_r = st.columns([1.0, 1.2])
            with st_col_l:
                st.markdown("**논조별 분포**")
                with st.container(border=True, key="otr_st_tbl_tone"):
                    _t_spec = [1.2, 0.9, 1.0]
                    with st.container(key="otr_st_hdr_tone"):
                        th1, th2, th3 = st.columns(_t_spec, vertical_alignment="center")
                        th1.markdown("<div style='text-align:center;font-size:0.81rem;font-weight:700;color:#475569;white-space:nowrap;'>논조</div>", unsafe_allow_html=True)
                        th2.markdown("<div style='text-align:center;font-size:0.81rem;font-weight:700;color:#475569;white-space:nowrap;'>건수</div>", unsafe_allow_html=True)
                        th3.markdown("<div style='text-align:center;font-size:0.81rem;font-weight:700;color:#475569;white-space:nowrap;'>비중(%)</div>", unsafe_allow_html=True)
                    _tone_rows_meta = [
                        ("긍정", pos_cnt, pos_pct, "#0F766E"),
                        ("중립", neu_cnt, neu_pct, "#475569"),
                        ("부정", neg_cnt, neg_pct, "#DC2626"),
                    ]
                    for _ti, (_t_nm, _t_cnt, _t_pct, _t_clr) in enumerate(_tone_rows_meta):
                        _st_sp = "even" if _ti % 2 == 0 else "odd"
                        with st.container(key=f"otr_st_row_{_st_sp}_tone_{_ti}"):
                            tr1, tr2, tr3 = st.columns(_t_spec, vertical_alignment="center")
                            tr1.markdown(
                                f"<div style='text-align:center;font-size:0.83rem;font-weight:700;color:{_t_clr};white-space:nowrap;'>{_t_nm}</div>",
                                unsafe_allow_html=True,
                            )
                            if _t_cnt > 0:
                                if tr2.button(f"{_t_cnt}", key=f"st_btn_tone_{_ti}", type="tertiary", help=f"{_t_nm} 기사 보기", use_container_width=True):
                                    open_stats_articles_dialog(f"논조: {_t_nm}", [a for a in s_arts if a.get("tone") == _t_nm])
                            else:
                                tr2.markdown("<div style='text-align:center;font-size:0.83rem;color:#94A3B8;'>0</div>", unsafe_allow_html=True)
                            tr3.markdown(
                                f"<div style='text-align:center;font-size:0.83rem;color:#475569;white-space:nowrap;'>{_t_pct:.1f}%</div>",
                                unsafe_allow_html=True,
                            )

            with st_col_r:
                st.markdown("**주제별 분포**")
                with st.container(border=True, key="otr_st_tbl_cat"):
                    _c_spec = [1.8, 0.85, 0.95]
                    with st.container(key="otr_st_hdr_cat"):
                        ch1, ch2, ch3 = st.columns(_c_spec, vertical_alignment="center")
                        ch1.markdown("<div style='text-align:center;font-size:0.81rem;font-weight:700;color:#475569;white-space:nowrap;'>주제</div>", unsafe_allow_html=True)
                        ch2.markdown("<div style='text-align:center;font-size:0.81rem;font-weight:700;color:#475569;white-space:nowrap;'>건수</div>", unsafe_allow_html=True)
                        ch3.markdown("<div style='text-align:center;font-size:0.81rem;font-weight:700;color:#475569;white-space:nowrap;'>비중(%)</div>", unsafe_allow_html=True)
                    for _ci, (_c_nm, _c_cnt) in enumerate(cat_sorted):
                        _st_sp = "even" if _ci % 2 == 0 else "odd"
                        with st.container(key=f"otr_st_row_{_st_sp}_cat_{_ci}"):
                            cr1, cr2, cr3 = st.columns(_c_spec, vertical_alignment="center")
                            cr1.markdown(
                                f"<div style='text-align:left;font-size:0.83rem;font-weight:600;color:#0F172A;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;' title='{_html_mod.escape(_c_nm)}'>{_html_mod.escape(_c_nm)}</div>",
                                unsafe_allow_html=True,
                            )
                            if cr2.button(f"{_c_cnt}", key=f"st_btn_cat_{_ci}", type="tertiary", help=f"{_c_nm} 기사 보기", use_container_width=True):
                                open_stats_articles_dialog(f"주제: {_c_nm}", [a for a in s_arts if str(a.get("category") or "기타") == _c_nm])
                            cr3.markdown(
                                f"<div style='text-align:center;font-size:0.83rem;color:#475569;white-space:nowrap;'>{(_c_cnt / tot_cnt) * 100.0:.1f}%</div>",
                                unsafe_allow_html=True,
                            )

            # 4) 매체별 보도 건수 전체 & 핵심 키워드 전체 (10줄씩 페이지네이션 · 건수 클릭 시 해당 기사 보기)
            outlet_rows = []
            for ol_nm, ol_cnt in top_outlets:
                ol_pos = sum(1 for a in s_arts if (str(a.get("outlet") or "미상").strip() or "미상") == ol_nm and a.get("tone") == "긍정")
                ol_neg = sum(1 for a in s_arts if (str(a.get("outlet") or "미상").strip() or "미상") == ol_nm and a.get("tone") == "부정")
                outlet_rows.append(
                    {
                        "매체명": ol_nm,
                        "건수": ol_cnt,
                        "비중(%)": round((ol_cnt / tot_cnt) * 100.0, 1),
                        "긍정": ol_pos,
                        "부정": ol_neg,
                    }
                )
            top_kws = _extract_stats_keywords(s_arts, top_n=None)
            st.markdown("<div style='height:0.65rem;'></div>", unsafe_allow_html=True)
            st_m_l, st_m_r = st.columns([1.50, 0.90])
            with st_m_l:
                st.markdown("**매체별 보도 건수**")
                ol_total = len(outlet_rows)
                ol_page_size = 10
                ol_total_pages = max(1, (ol_total + ol_page_size - 1) // ol_page_size)
                ol_cur_page = max(1, min(ol_total_pages, int(st.session_state.get("tab8_ol_page", 1))))
                st.session_state["tab8_ol_page"] = ol_cur_page
                ol_start = (ol_cur_page - 1) * ol_page_size
                ol_slice = outlet_rows[ol_start : ol_start + ol_page_size]

                with st.container(border=True, key="otr_st_tbl_outlet"):
                    _o_spec = [1.85, 0.58, 0.82, 0.58, 0.58]
                    with st.container(key="otr_st_hdr_outlet"):
                        oh1, oh2, oh3, oh4, oh5 = st.columns(_o_spec, vertical_alignment="center")
                        oh1.markdown("<div style='text-align:center;font-size:0.81rem;font-weight:700;color:#475569;white-space:nowrap;'>매체명</div>", unsafe_allow_html=True)
                        oh2.markdown("<div style='text-align:center;font-size:0.81rem;font-weight:700;color:#475569;white-space:nowrap;'>건수</div>", unsafe_allow_html=True)
                        oh3.markdown("<div style='text-align:center;font-size:0.81rem;font-weight:700;color:#475569;white-space:nowrap;'>비중</div>", unsafe_allow_html=True)
                        oh4.markdown("<div style='text-align:center;font-size:0.81rem;font-weight:700;color:#475569;white-space:nowrap;'>긍정</div>", unsafe_allow_html=True)
                        oh5.markdown("<div style='text-align:center;font-size:0.81rem;font-weight:700;color:#475569;white-space:nowrap;'>부정</div>", unsafe_allow_html=True)
                    for _oi, _orow in enumerate(ol_slice):
                        _ol_nm = str(_orow["매체명"])
                        _ol_cnt = int(_orow["건수"])
                        _ol_pos = int(_orow["긍정"])
                        _ol_neg = int(_orow["부정"])
                        _st_sp = "even" if _oi % 2 == 0 else "odd"
                        with st.container(key=f"otr_st_row_{_st_sp}_outlet_{ol_cur_page}_{_oi}"):
                            or1, or2, or3, or4, or5 = st.columns(_o_spec, vertical_alignment="center")
                            or1.markdown(
                                f"<div style='text-align:left;font-size:0.83rem;color:#0F172A;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;' title='{_html_mod.escape(_ol_nm)}'>{_html_mod.escape(_ol_nm)}</div>",
                                unsafe_allow_html=True,
                            )
                            if or2.button(f"{_ol_cnt}", key=f"st_btn_ol_all_{ol_cur_page}_{_oi}", type="tertiary", help=f"{_ol_nm} 전체 기사 보기", use_container_width=True):
                                open_stats_articles_dialog(
                                    f"매체: {_ol_nm}",
                                    [a for a in s_arts if (str(a.get("outlet") or "미상").strip() or "미상") == _ol_nm],
                                )
                            or3.markdown(
                                f"<div style='text-align:center;font-size:0.82rem;color:#475569;white-space:nowrap;'>{_orow['비중(%)']:.1f}%</div>",
                                unsafe_allow_html=True,
                            )
                            if _ol_pos > 0:
                                if or4.button(f"{_ol_pos}", key=f"st_btn_ol_pos_{ol_cur_page}_{_oi}", type="tertiary", help=f"{_ol_nm} 긍정 기사 보기", use_container_width=True):
                                    open_stats_articles_dialog(
                                        f"매체: {_ol_nm} · 긍정",
                                        [a for a in s_arts if (str(a.get("outlet") or "미상").strip() or "미상") == _ol_nm and a.get("tone") == "긍정"],
                                    )
                            else:
                                or4.markdown("<div style='text-align:center;font-size:0.82rem;color:#94A3B8;'>0</div>", unsafe_allow_html=True)
                            if _ol_neg > 0:
                                if or5.button(f"{_ol_neg}", key=f"st_btn_ol_neg_{ol_cur_page}_{_oi}", type="tertiary", help=f"{_ol_nm} 부정 기사 보기", use_container_width=True):
                                    open_stats_articles_dialog(
                                        f"매체: {_ol_nm} · 부정",
                                        [a for a in s_arts if (str(a.get("outlet") or "미상").strip() or "미상") == _ol_nm and a.get("tone") == "부정"],
                                    )
                            else:
                                or5.markdown("<div style='text-align:center;font-size:0.82rem;color:#94A3B8;'>0</div>", unsafe_allow_html=True)
                if ol_total > 0:
                    render_table_pagination(
                        cur_page=ol_cur_page,
                        total_pages=ol_total_pages,
                        state_key="tab8_ol_page",
                        key_prefix="tab8_ol",
                    )

            with st_m_r:
                st.markdown("**핵심 키워드**")
                if top_kws:
                    kw_total = len(top_kws)
                    kw_page_size = 10
                    kw_total_pages = max(1, (kw_total + kw_page_size - 1) // kw_page_size)
                    kw_cur_page = max(1, min(kw_total_pages, int(st.session_state.get("tab8_kw_page", 1))))
                    st.session_state["tab8_kw_page"] = kw_cur_page
                    kw_start = (kw_cur_page - 1) * kw_page_size
                    kw_slice = top_kws[kw_start : kw_start + kw_page_size]

                    with st.container(border=True, key="otr_st_tbl_kw"):
                        _k_spec = [1.55, 0.85]
                        with st.container(key="otr_st_hdr_kw"):
                            kh1, kh2 = st.columns(_k_spec, vertical_alignment="center")
                            kh1.markdown("<div style='text-align:center;font-size:0.81rem;font-weight:700;color:#475569;white-space:nowrap;'>키워드</div>", unsafe_allow_html=True)
                            kh2.markdown("<div style='text-align:center;font-size:0.81rem;font-weight:700;color:#475569;white-space:nowrap;'>건수</div>", unsafe_allow_html=True)
                        for _ki, (_kw_txt, _kw_cnt) in enumerate(kw_slice):
                            _st_sp = "even" if _ki % 2 == 0 else "odd"
                            with st.container(key=f"otr_st_row_{_st_sp}_kw_{kw_cur_page}_{_ki}"):
                                kr1, kr2 = st.columns(_k_spec, vertical_alignment="center")
                                kr1.markdown(
                                    f"<div style='text-align:left;font-size:0.83rem;font-weight:600;color:#0F172A;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;' title='{_html_mod.escape(_kw_txt)}'>{_html_mod.escape(_kw_txt)}</div>",
                                    unsafe_allow_html=True,
                                )
                                if kr2.button(f"{_kw_cnt}", key=f"st_btn_kw_{kw_cur_page}_{_ki}", type="tertiary", help=f"'{_kw_txt}' 포함 기사 보기", use_container_width=True):
                                    open_stats_articles_dialog(f"키워드: {_kw_txt}", _match_articles_by_kw(_kw_txt))
                    render_table_pagination(
                        cur_page=kw_cur_page,
                        total_pages=kw_total_pages,
                        state_key="tab8_kw_page",
                        key_prefix="tab8_kw",
                        win_size=5,
                    )
                else:
                    st.caption("추출된 키워드가 없습니다.")

            # 5) AI 뉴스 동향 종합 리포트
            if s_ai_rep:
                st.divider()
                render_comment_card(
                    title=f"{company_name} 뉴스 동향 종합 리포트 ({s_period_lbl})",
                    subtitle=f"수집 기사 {tot_cnt}건 분석 (긍정 {pos_cnt} · 중립 {neu_cnt} · 부정 {neg_cnt})",
                    body=str(s_ai_rep.get("executive_summary") or ""),
                    variant="basic",
                    copy_label="종합 리포트 복사",
                    copy_key="tab9_stats_report_copy",
                )
                def _short_issue_date(dt_raw: str) -> str:
                    s = _re_mod.sub(r"\s+", "", dt_raw).replace("-", ".")
                    m_rng = _re_mod.match(r"^(?:\d{2})?(\d{2}\.\d{2}\.\d{2})~(?:(?:\d{2})?(\d{2})\.)?(\d{2}\.\d{2})$", s)
                    if m_rng:
                        d1, y2, md2 = m_rng.group(1), m_rng.group(2), m_rng.group(3)
                        if y2 and y2 != d1[:2]:
                            return f"{d1}~{y2}.{md2}"
                        return f"{d1}~{md2}"
                    m_one = _re_mod.match(r"^(?:\d{2})?(\d{2}\.\d{2}\.\d{2})$", s)
                    if m_one:
                        return m_one.group(1)
                    return s

                def _fmt_issue_line(raw_issue: Any) -> str:
                    """이슈 발생일을 '내용 (YY.MM.DD)' 형식으로 문장 끝에 표기합니다."""
                    txt = str(raw_issue or "").strip()
                    m_lead = _re_mod.match(
                        r"^\[?(\d{2,4}[-.]\d{2}[-.]\d{2}(?:\s*~\s*(?:\d{2,4}[-.])?\d{2}[-.]\d{2})?)\]?\s*[|\-:·]?\s*(.+)$",
                        txt,
                    )
                    if m_lead:
                        return f"- {m_lead.group(2).strip()} ({_short_issue_date(m_lead.group(1))})"
                    m_trail = _re_mod.match(
                        r"^(.+?)\s*[\[(]?(\d{2,4}[-.]\d{2}[-.]\d{2}(?:\s*~\s*(?:\d{2,4}[-.])?\d{2}[-.]\d{2})?)[\])]?$",
                        txt,
                    )
                    if m_trail:
                        return f"- {m_trail.group(1).strip()} ({_short_issue_date(m_trail.group(2))})"
                    return f"- {txt}"

                r_c1, r_c2 = st.columns(2)
                with r_c1:
                    with st.container(border=True):
                        st.markdown("**긍정 이슈**")
                        _p_drvs = s_ai_rep.get("positive_drivers") or []
                        st.markdown("\n".join(_fmt_issue_line(x) for x in _p_drvs) if _p_drvs else "- 특이 사항 없음")
                with r_c2:
                    with st.container(border=True):
                        st.markdown("**부정 이슈**")
                        _n_drvs = s_ai_rep.get("risk_drivers") or []
                        st.markdown("\n".join(_fmt_issue_line(x) for x in _n_drvs) if _n_drvs else "- 특이 부정 이슈 없음")
                _imp_list = s_ai_rep.get("pr_implications") or []
                if _imp_list:
                    with st.container(border=True):
                        st.markdown("**홍보·리스크 대응 시사점**")
                        st.markdown("\n".join(f"- {x}" for x in _imp_list))

            # 6) 수집 기사 전체 리스트 (필터 + 10줄 표 + 엑셀 다운로드)
            st.divider()
            sl_h1, sl_h2, sl_h3, sl_h4 = st.columns([1.8, 1.0, 1.2, 1.0], vertical_alignment="center")
            with sl_h1:
                st.markdown(f"**수집 뉴스 리스트 ({tot_cnt}건)**")
            with sl_h2:
                sf_tone = st.selectbox("논조", ["전체", "긍정", "중립", "부정"], key="tab9_sf_tone", label_visibility="collapsed")
            with sl_h3:
                _all_cats = ["전체"] + sorted({str(a.get("category") or "기타") for a in s_arts})
                sf_cat = st.selectbox("주제", _all_cats, key="tab9_sf_cat", label_visibility="collapsed")
            with sl_h4:
                _stats_xl_bytes = build_excel_bytes(
                    {
                        "뉴스목록": [
                            {
                                "날짜": a.get("published_at", ""),
                                "매체명": a.get("outlet", ""),
                                "논조": a.get("tone", ""),
                                "주제": a.get("category", ""),
                                "제목": a.get("title", ""),
                                "링크": a.get("url", ""),
                            }
                            for a in s_arts
                        ],
                        "매체통계": outlet_rows,
                        "주제통계": cat_df.to_dict(orient="records"),
                    }
                )
                st.download_button(
                    "엑셀 저장",
                    data=_stats_xl_bytes,
                    file_name=f"{company_name}_뉴스통계_{s_period_lbl.replace(' ', '')}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                    key="tab9_stats_xl_dl",
                )

            filtered_s_arts = [
                a
                for a in s_arts
                if (sf_tone == "전체" or a.get("tone") == sf_tone)
                and (sf_cat == "전체" or a.get("category") == sf_cat)
            ]
            sf_total = len(filtered_s_arts)
            sf_page_size = 10
            sf_total_pages = max(1, (sf_total + sf_page_size - 1) // sf_page_size)
            sf_cur_page = max(1, min(sf_total_pages, int(st.session_state.get("tab9_stats_page", 1))))
            st.session_state["tab9_stats_page"] = sf_cur_page
            sf_start = (sf_cur_page - 1) * sf_page_size
            sf_slice = filtered_s_arts[sf_start : sf_start + sf_page_size]

            if not sf_slice:
                st.info("선택한 필터 조건에 일치하는 기사가 없습니다.")
            else:
                with st.container(border=True, key="otr_file_tbl_stats"):
                    _st_col_spec = [0.50, 0.90, 0.88, 0.62, 0.95, 3.20]
                    with st.container(key="otr_file_hdr_stats"):
                        sh1, sh2, sh3, sh4, sh5, sh6 = st.columns(_st_col_spec, vertical_alignment="center")
                        sh1.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>No</div>", unsafe_allow_html=True)
                        sh2.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>날짜</div>", unsafe_allow_html=True)
                        sh3.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>매체</div>", unsafe_allow_html=True)
                        sh4.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>논조</div>", unsafe_allow_html=True)
                        sh5.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>주제</div>", unsafe_allow_html=True)
                        sh6.markdown("<div style='text-align:center;font-weight:700;white-space:nowrap;'>제목</div>", unsafe_allow_html=True)

                    for idx_sa, sa in enumerate(sf_slice):
                        sa_no = sf_total - (sf_start + idx_sa)
                        sa_tone = str(sa.get("tone") or "중립")
                        sa_tone_color = {"긍정": "#0F766E", "부정": "#DC2626", "중립": "#475569"}.get(sa_tone, "#475569")
                        _sa_stripe = "even" if idx_sa % 2 == 0 else "odd"
                        _sa_href = _html_mod.escape(str(sa.get("url") or ""), quote=True)
                        _sa_title = _html_mod.escape(str(sa.get("title") or ""))
                        _sa_title_html = (
                            f"<a class='otr-tbl-title-link' href='{_sa_href}' target='_blank' rel='noopener noreferrer'>{_sa_title}</a>"
                            if _sa_href
                            else _sa_title
                        )
                        with st.container(key=f"otr_file_row_{_sa_stripe}_stats_{sf_cur_page}_{idx_sa}"):
                            sr1, sr2, sr3, sr4, sr5, sr6 = st.columns(_st_col_spec, vertical_alignment="center")
                            sr1.markdown(f"<div style='text-align:center;font-size:0.85rem;'>{sa_no}</div>", unsafe_allow_html=True)
                            sr2.markdown(f"<div style='text-align:center;font-size:0.84rem;white-space:nowrap;'>{_html_mod.escape(str(sa.get('published_at') or '-'))}</div>", unsafe_allow_html=True)
                            sr3.markdown(f"<div style='text-align:center;font-size:0.84rem;word-break:keep-all;'>{_html_mod.escape(str(sa.get('outlet') or '-'))}</div>", unsafe_allow_html=True)
                            sr4.markdown(f"<div style='text-align:center;font-size:0.83rem;font-weight:700;color:{sa_tone_color};white-space:nowrap;'>{_html_mod.escape(sa_tone)}</div>", unsafe_allow_html=True)
                            sr5.markdown(f"<div style='text-align:center;font-size:0.82rem;color:#1B4F72;word-break:keep-all;'>{_html_mod.escape(str(sa.get('category') or '기타'))}</div>", unsafe_allow_html=True)
                            sr6.markdown(f"<div style='font-size:0.87rem;line-height:1.42;word-break:keep-all;'>{_sa_title_html}</div>", unsafe_allow_html=True)

                if sf_total > 0:
                    render_table_pagination(
                        cur_page=sf_cur_page,
                        total_pages=sf_total_pages,
                        state_key="tab9_stats_page",
                        key_prefix="tab9_stats",
                    )


# ======================================================================
# [탭 10] 스티커 (PC · 모바일 공통 스티커 메모 탭)
# ======================================================================
with tab_sticky:
    with st.container(key="otr_sticky_tab_wrap"):
        _render_sticky_cards_body(key_prefix="", mobile_mode=True)
