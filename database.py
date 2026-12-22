"""
OTR (On The Record) SQLite 데이터베이스 관리 모듈.

보안 원칙:
1. 모든 SQL 쿼리는 반드시 파라미터 바인딩(?)만 사용 (SQL 인젝션 원천 차단)
2. 답변 아카이브, 홍보 가이드라인, 업로드 참고자료 원문은 CryptoManager로 암호화 저장
3. 조회 API는 페이지당 최대 30건(MAX_PAGE_SIZE)으로 제한해 대량 스크래핑 차단
4. DB 파일은 data/otr.db에 보관하며 static/ 정적 경로에 절대 노출하지 않음
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Iterator, Optional

from config import (
    DB_PATH,
    DEFAULT_AI_PROVIDER,
    DEFAULT_COMPANY_NAME,
    DEFAULT_FLASH_MODEL,
    DEFAULT_GUIDELINES,
    DEFAULT_PRICING,
    DEFAULT_PRO_MODEL,
    DEFAULT_STOCK_CODE,
    MAX_PAGE_SIZE,
)
from security import CryptoManager

KST = timezone(timedelta(hours=9))


def now_kst_str() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")


def current_month_key() -> str:
    return datetime.now(KST).strftime("%Y-%m")


def clamp_limit(limit: int) -> int:
    return max(1, min(int(limit), MAX_PAGE_SIZE))


_SCHEMA_READY_PATHS: set[str] = set()


class OTRDatabase:
    """암호화 지원 SQLite 저장소."""

    def __init__(self, db_path: Path | str = DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        resolved_key = str(self.db_path.resolve())
        if resolved_key not in _SCHEMA_READY_PATHS or not self.db_path.exists():
            self._init_schema()
            _SCHEMA_READY_PATHS.add(resolved_key)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS disclosures (
                    rcept_no TEXT PRIMARY KEY,
                    stock_code TEXT NOT NULL,
                    corp_name TEXT NOT NULL,
                    report_nm TEXT NOT NULL,
                    rcept_dt TEXT NOT NULL,
                    flr_nm TEXT DEFAULT '',
                    pblntf_ty TEXT DEFAULT '',
                    rm TEXT DEFAULT '',
                    summary TEXT DEFAULT '',
                    dart_url TEXT NOT NULL,
                    is_issue_watch INTEGER NOT NULL DEFAULT 0,
                    watch_severity TEXT NOT NULL DEFAULT '낮음',
                    watch_reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_disclosures_stock_dt
                    ON disclosures (stock_code, rcept_dt DESC);

                CREATE TABLE IF NOT EXISTS media_articles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    stock_code TEXT NOT NULL,
                    outlet TEXT NOT NULL,
                    title TEXT NOT NULL,
                    snippet TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    published_at TEXT NOT NULL DEFAULT '',
                    source_type TEXT NOT NULL DEFAULT 'rss',
                    created_at TEXT NOT NULL,
                    UNIQUE(stock_code, outlet, title)
                );
                CREATE INDEX IF NOT EXISTS idx_media_articles_stock
                    ON media_articles (stock_code, published_at DESC, id DESC);

                CREATE TABLE IF NOT EXISTS disclosure_briefings (
                    rcept_no TEXT PRIMARY KEY,
                    stock_code TEXT NOT NULL,
                    report_nm TEXT NOT NULL,
                    rcept_dt TEXT NOT NULL,
                    risk_level TEXT NOT NULL DEFAULT '중간',
                    briefing_enc TEXT NOT NULL,
                    issues_enc TEXT NOT NULL,
                    qa_json_enc TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS disclosure_notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rcept_no TEXT NOT NULL,
                    stock_code TEXT NOT NULL,
                    report_nm TEXT NOT NULL,
                    rcept_dt TEXT NOT NULL,
                    section_title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    char_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    UNIQUE(rcept_no, section_title)
                );
                CREATE INDEX IF NOT EXISTS idx_disclosure_notes_stock
                    ON disclosure_notes (stock_code, rcept_dt DESC);

                CREATE TABLE IF NOT EXISTS financials (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    stock_code TEXT NOT NULL,
                    bsns_year TEXT NOT NULL,
                    reprt_code TEXT NOT NULL,
                    period_label TEXT NOT NULL,
                    fs_div TEXT NOT NULL,
                    account_nm TEXT NOT NULL,
                    amount_krw REAL,
                    amount_display TEXT NOT NULL,
                    unit TEXT NOT NULL DEFAULT '억원',
                    updated_at TEXT NOT NULL,
                    UNIQUE(stock_code, bsns_year, reprt_code, fs_div, account_nm)
                );
                CREATE INDEX IF NOT EXISTS idx_financials_stock_year
                    ON financials (stock_code, bsns_year DESC);

                CREATE TABLE IF NOT EXISTS qa_archive (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    issue_tag TEXT NOT NULL,
                    tone TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT '검토 초안',
                    is_pinned INTEGER NOT NULL DEFAULT 0,
                    view_count INTEGER NOT NULL DEFAULT 0,
                    query_enc TEXT NOT NULL,
                    basic_comment_enc TEXT NOT NULL,
                    short_comment_enc TEXT NOT NULL,
                    risk_comment_enc TEXT NOT NULL,
                    checkpoints_enc TEXT NOT NULL,
                    citations_enc TEXT NOT NULL,
                    followup_qa_enc TEXT NOT NULL DEFAULT '',
                    memo_enc TEXT NOT NULL DEFAULT '',
                    author_role TEXT NOT NULL DEFAULT 'member',
                    media_outlet TEXT NOT NULL DEFAULT '',
                    reporter TEXT NOT NULL DEFAULT '',
                    owner_team TEXT NOT NULL DEFAULT '',
                    owner_name TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_qa_archive_meta
                    ON qa_archive (is_pinned DESC, updated_at DESC);

                CREATE TABLE IF NOT EXISTS guidelines (
                    key TEXT PRIMARY KEY,
                    content_enc TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    updated_by TEXT NOT NULL DEFAULT 'system'
                );

                CREATE TABLE IF NOT EXISTS reference_docs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    doc_type TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    content_enc TEXT NOT NULL,
                    char_count INTEGER NOT NULL DEFAULT 0,
                    uploaded_at TEXT NOT NULL,
                    uploaded_by TEXT NOT NULL DEFAULT 'member',
                    media_outlet TEXT NOT NULL DEFAULT '',
                    doc_date TEXT NOT NULL DEFAULT '',
                    reporter TEXT NOT NULL DEFAULT '',
                    owner_team TEXT NOT NULL DEFAULT '',
                    owner_name TEXT NOT NULL DEFAULT '',
                    attachments_enc TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS api_usage_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    month_key TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model_tier TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL NOT NULL DEFAULT 0.0,
                    actor_role TEXT NOT NULL DEFAULT 'member'
                );
                CREATE INDEX IF NOT EXISTS idx_usage_month
                    ON api_usage_logs (month_key, created_at DESC);

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor_role TEXT NOT NULL,
                    success INTEGER NOT NULL,
                    detail TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audit_created
                    ON audit_logs (created_at DESC);

                CREATE TABLE IF NOT EXISTS memos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title_enc TEXT NOT NULL,
                    content_enc TEXT NOT NULL,
                    attachments_enc TEXT NOT NULL DEFAULT '',
                    is_sticky INTEGER NOT NULL DEFAULT 0,
                    is_pinned INTEGER NOT NULL DEFAULT 0,
                    color TEXT NOT NULL DEFAULT 'yellow',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    author_role TEXT NOT NULL DEFAULT 'member'
                );
                CREATE INDEX IF NOT EXISTS idx_memos_sticky_pin
                    ON memos (is_sticky, is_pinned DESC, updated_at DESC);
                """
            )
        self._migrate_disclosures_watch_columns()
        self._ensure_default_settings()

    def _migrate_disclosures_watch_columns(self) -> None:
        """기존 SQLite DB에 이슈 공시 감시 컬럼이 없을 경우 안전하게 마이그레이션합니다."""
        with self._connect() as conn:
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(disclosures)").fetchall()
            }
            if "is_issue_watch" not in cols:
                conn.execute("ALTER TABLE disclosures ADD COLUMN is_issue_watch INTEGER NOT NULL DEFAULT 0")
            if "watch_severity" not in cols:
                conn.execute("ALTER TABLE disclosures ADD COLUMN watch_severity TEXT NOT NULL DEFAULT '낮음'")
            if "watch_reason" not in cols:
                conn.execute("ALTER TABLE disclosures ADD COLUMN watch_reason TEXT NOT NULL DEFAULT ''")
            ref_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(reference_docs)").fetchall()
            }
            if "media_outlet" not in ref_cols:
                conn.execute("ALTER TABLE reference_docs ADD COLUMN media_outlet TEXT NOT NULL DEFAULT ''")
            if "doc_date" not in ref_cols:
                conn.execute("ALTER TABLE reference_docs ADD COLUMN doc_date TEXT NOT NULL DEFAULT ''")
            if "reporter" not in ref_cols:
                conn.execute("ALTER TABLE reference_docs ADD COLUMN reporter TEXT NOT NULL DEFAULT ''")
            if "owner_team" not in ref_cols:
                conn.execute("ALTER TABLE reference_docs ADD COLUMN owner_team TEXT NOT NULL DEFAULT ''")
            if "owner_name" not in ref_cols:
                conn.execute("ALTER TABLE reference_docs ADD COLUMN owner_name TEXT NOT NULL DEFAULT ''")
            if "attachments_enc" not in ref_cols:
                conn.execute("ALTER TABLE reference_docs ADD COLUMN attachments_enc TEXT NOT NULL DEFAULT ''")
            memo_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(memos)").fetchall()
            }
            if "attachments_enc" not in memo_cols:
                conn.execute("ALTER TABLE memos ADD COLUMN attachments_enc TEXT NOT NULL DEFAULT ''")
            qa_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(qa_archive)").fetchall()
            }
            if "media_outlet" not in qa_cols:
                conn.execute("ALTER TABLE qa_archive ADD COLUMN media_outlet TEXT NOT NULL DEFAULT ''")
            if "reporter" not in qa_cols:
                conn.execute("ALTER TABLE qa_archive ADD COLUMN reporter TEXT NOT NULL DEFAULT ''")
            if "owner_team" not in qa_cols:
                conn.execute("ALTER TABLE qa_archive ADD COLUMN owner_team TEXT NOT NULL DEFAULT ''")
            if "owner_name" not in qa_cols:
                conn.execute("ALTER TABLE qa_archive ADD COLUMN owner_name TEXT NOT NULL DEFAULT ''")

    def _ensure_default_settings(self) -> None:
        defaults = {
            "company_name": DEFAULT_COMPANY_NAME,
            "stock_code": DEFAULT_STOCK_CODE,
            "corp_code": "",
            "ai_provider": DEFAULT_AI_PROVIDER,
            "flash_model": DEFAULT_FLASH_MODEL,
            "pro_model": DEFAULT_PRO_MODEL,
            "flash_input_price": str(DEFAULT_PRICING["flash"]["input_per_1m"]),
            "flash_output_price": str(DEFAULT_PRICING["flash"]["output_per_1m"]),
            "pro_input_price": str(DEFAULT_PRICING["pro"]["input_per_1m"]),
            "pro_output_price": str(DEFAULT_PRICING["pro"]["output_per_1m"]),
            "hardcap_override_month": "",
            "hardcap_override_until": "",
            "last_dart_sync": "",
            "last_vault_sync": "",
        }
        now = now_kst_str()
        with self._connect() as conn:
            for k, v in defaults.items():
                conn.execute(
                    "INSERT OR IGNORE INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (k, v, now),
                )

    def ensure_default_guidelines(self, crypto: CryptoManager) -> None:
        """가이드라인이 비어 있으면 기본 PR 가드레일을 암호화해 초기 저장합니다."""
        now = now_kst_str()
        with self._connect() as conn:
            for key, text in DEFAULT_GUIDELINES.items():
                row = conn.execute(
                    "SELECT key FROM guidelines WHERE key = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO guidelines (key, content_enc, updated_at, updated_by) VALUES (?, ?, ?, ?)",
                        (key, crypto.encrypt_str(text), now, "system"),
                    )

    def upgrade_system_default_guidelines(
        self, crypto: CryptoManager, guide_map: dict[str, str]
    ) -> int:
        """관리자가 수동 수정하지 않은 기본 작성 가이드(updated_by='system')를 최신 권장본으로 갱신합니다."""
        now = now_kst_str()
        updated = 0
        with self._connect() as conn:
            for key, text in guide_map.items():
                row = conn.execute(
                    "SELECT updated_by FROM guidelines WHERE key = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO guidelines (key, content_enc, updated_at, updated_by) VALUES (?, ?, ?, ?)",
                        (key, crypto.encrypt_str(text), now, "system"),
                    )
                    updated += 1
                elif str(row["updated_by"] or "") in ("", "system"):
                    conn.execute(
                        "UPDATE guidelines SET content_enc = ?, updated_at = ?, updated_by = 'system' WHERE key = ?",
                        (crypto.encrypt_str(text), now, key),
                    )
                    updated += 1
        return updated

    # ------------------------------------------------------------------
    # App Settings
    # ------------------------------------------------------------------
    def get_setting(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?",
                (key,),
            ).fetchone()
            return str(row["value"]) if row is not None else default

    def get_all_settings(self) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
            return {str(r["key"]): str(r["value"]) for r in rows}

    def set_setting(self, key: str, value: str) -> None:
        now = now_kst_str()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, str(value), now),
            )

    # ------------------------------------------------------------------
    # Disclosures & Financials (Open DART)
    # ------------------------------------------------------------------
    def count_disclosures(self, stock_code: Optional[str] = None) -> int:
        with self._connect() as conn:
            if stock_code:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM disclosures WHERE stock_code = ?",
                    (stock_code,),
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM disclosures").fetchone()
            return int(row["cnt"]) if row else 0

    def count_financials(self, stock_code: Optional[str] = None) -> int:
        with self._connect() as conn:
            if stock_code:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM financials WHERE stock_code = ?",
                    (stock_code,),
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM financials").fetchone()
            return int(row["cnt"]) if row else 0

    def upsert_disclosures(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        from media_study import classify_disclosure_watch

        now = now_kst_str()
        params_list: list[tuple[Any, ...]] = []
        rcept_nos: list[str] = []
        for item in items:
            rcept_no = str(item.get("rcept_no", "")).strip()
            if not rcept_no:
                continue
            rcept_nos.append(rcept_no)
            dart_url = item.get("dart_url") or f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"
            report_nm = str(item.get("report_nm", "")).strip()
            pblntf_ty = str(item.get("pblntf_ty", "")).strip()
            is_watch, severity, reason = classify_disclosure_watch(report_nm, pblntf_ty)
            params_list.append(
                (
                    rcept_no,
                    str(item.get("stock_code", "")).strip(),
                    str(item.get("corp_name", "")).strip(),
                    report_nm,
                    str(item.get("rcept_dt", "")).strip(),
                    str(item.get("flr_nm", "")).strip(),
                    pblntf_ty,
                    str(item.get("rm", "")).strip(),
                    str(item.get("summary", "")).strip(),
                    dart_url,
                    1 if is_watch else 0,
                    severity,
                    reason,
                    now,
                )
            )
        if not params_list:
            return 0
        with self._connect() as conn:
            existing = {
                str(r[0]) for r in conn.execute("SELECT rcept_no FROM disclosures").fetchall()
            }
            inserted = sum(1 for rno in set(rcept_nos) if rno not in existing)
            conn.executemany(
                """
                INSERT INTO disclosures (
                    rcept_no, stock_code, corp_name, report_nm, rcept_dt,
                    flr_nm, pblntf_ty, rm, summary, dart_url,
                    is_issue_watch, watch_severity, watch_reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rcept_no) DO UPDATE SET
                    report_nm = excluded.report_nm,
                    flr_nm = excluded.flr_nm,
                    pblntf_ty = excluded.pblntf_ty,
                    rm = excluded.rm,
                    summary = CASE
                        WHEN excluded.summary != '' THEN excluded.summary
                        ELSE disclosures.summary
                    END,
                    dart_url = excluded.dart_url,
                    is_issue_watch = excluded.is_issue_watch,
                    watch_severity = excluded.watch_severity,
                    watch_reason = excluded.watch_reason
                """,
                params_list,
            )
        return inserted

    def update_disclosure_summary(self, rcept_no: str, summary: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE disclosures SET summary = ? WHERE rcept_no = ?",
                (summary.strip(), rcept_no),
            )

    def search_disclosures(
        self,
        stock_code: str,
        keyword: str = "",
        pblntf_ty: str = "",
        start_date: str = "",
        end_date: str = "",
        only_watch: bool = False,
        page: int = 1,
        page_size: int = MAX_PAGE_SIZE,
    ) -> tuple[list[dict[str, Any]], int]:
        """공시 목록을 페이지네이션(최대 30건)으로 안전하게 조회합니다."""
        limit = clamp_limit(page_size)
        offset = max(0, (max(1, int(page)) - 1) * limit)

        clauses = ["stock_code = ?"]
        params: list[Any] = [stock_code]

        if keyword.strip():
            like = f"%{keyword.strip()}%"
            clauses.append("(report_nm LIKE ? OR summary LIKE ? OR flr_nm LIKE ? OR watch_reason LIKE ?)")
            params.extend([like, like, like, like])
        if pblntf_ty and pblntf_ty != "전체":
            clauses.append("pblntf_ty = ?")
            params.append(pblntf_ty)
        if only_watch:
            clauses.append("is_issue_watch = 1")
        if start_date:
            clauses.append("rcept_dt >= ?")
            params.append(start_date.replace("-", ""))
        if end_date:
            clauses.append("rcept_dt <= ?")
            params.append(end_date.replace("-", ""))

        where_sql = " AND ".join(clauses)
        with self._connect() as conn:
            total_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM disclosures WHERE {where_sql}",
                tuple(params),
            ).fetchone()
            total = int(total_row["cnt"]) if total_row else 0

            rows = conn.execute(
                f"""
                SELECT rcept_no, stock_code, corp_name, report_nm, rcept_dt,
                       flr_nm, pblntf_ty, rm, summary, dart_url,
                       is_issue_watch, watch_severity, watch_reason
                FROM disclosures
                WHERE {where_sql}
                ORDER BY rcept_dt DESC, rcept_no DESC
                LIMIT ? OFFSET ?
                """,
                tuple(params + [limit, offset]),
            ).fetchall()
        return [dict(r) for r in rows], total

    def get_all_disclosures_for_admin_export(self, stock_code: str) -> list[dict[str, Any]]:
        """관리자 인증 후 엑셀 내보내기 전용 전체 공시 조회."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT rcept_dt, report_nm, pblntf_ty, flr_nm, summary, dart_url, rcept_no
                FROM disclosures
                WHERE stock_code = ?
                ORDER BY rcept_dt DESC, rcept_no DESC
                """,
                (stock_code,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_disclosures_for_retrieval(
        self,
        stock_code: str,
        keywords: list[str],
        years: list[str],
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """선별 조회용 관련 공시 상위 N건(기본 5건)을 조회합니다. (전 기간 공시 + 공시원문/주석 매칭 + DART 용어 매핑 반영)"""
        safe_limit = clamp_limit(limit)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT rcept_no, stock_code, corp_name, report_nm, rcept_dt,
                       flr_nm, pblntf_ty, summary, dart_url
                FROM disclosures
                WHERE stock_code = ?
                ORDER BY rcept_dt DESC, rcept_no DESC
                """,
                (stock_code,),
            ).fetchall()
            note_title_rows = conn.execute(
                """
                SELECT rcept_no, section_title, substr(content, 1, 2000) AS content_head
                FROM disclosure_notes
                WHERE stock_code = ?
                """,
                (stock_code,),
            ).fetchall()

        notes_text_by_rcept: dict[str, list[str]] = {}
        for nr in note_title_rows:
            rno = str(nr["rcept_no"] or "")
            if rno and len(notes_text_by_rcept.get(rno, ())) < 3:
                notes_text_by_rcept.setdefault(rno, []).append(
                    f"{nr['section_title'] or ''} {nr['content_head'] or ''}".lower()
                )

        # 단일 기업 DB에서 모든 공시에 공통 출현해 변별력이 없는 회사명/보도 관용어 제외
        _noise_kws = {
            "코오롱글로벌",
            "코오롱",
            "글로벌",
            "당사",
            "회사",
            "기업",
            "기자",
            "기사",
            "보도",
            "단독",
            "업계",
        }
        clean_kws = [
            k.strip().lower()
            for k in keywords
            if k and len(k.strip()) >= 2 and k.strip().lower() not in _noise_kws
        ]
        clean_years = [str(y).strip() for y in years if str(y).strip().isdigit()]

        # 기사 일상 용어 -> Open DART 공식 공시명(report_nm) 연관어 확장
        _dart_synonym_map: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
            (("배당", "배당금", "주당배당", "현금배당"), ("배당",)),
            (("합병", "흡수합병", "인수", "분할", "엠오디", "엘에스아이"), ("합병", "분할", "주요사항보고서", "영업양수", "영업양도")),
            (("실적", "매출", "매출액", "영업이익", "순이익", "당기순이익", "적자", "흑자", "부채비율", "부채", "유동성", "현금흐름"), ("영업(잠정)실적", "매출액또는손익구조", "분기보고서", "반기보고서", "사업보고서")),
            (("채무보증", "지급보증", "pf", "우발채무", "우발부채", "책임준공", "보증"), ("채무보증", "분기보고서", "반기보고서", "사업보고서")),
            (("소송", "판결", "분쟁", "청구", "손해배상", "부당이득", "과징금", "공정위", "제재", "압수", "행정처분"), ("소송", "판결", "과징금", "행정처분", "영업정지", "풍문")),
            (("수주", "계약", "공사", "착공", "해지", "도급", "정비사업", "재개발", "재건축"), ("단일판매", "공급계약")),
            (("중대재해", "재해", "사망", "안전사고", "산재"), ("중대재해",)),
            (("자사주", "자기주식", "소각"), ("자기주식",)),
            (("유상증자", "증자", "전환사채", "신주인수권", "회사채", "사채"), ("유상증자", "사채", "주요사항보고서")),
            (("대표이사", "사장", "임원", "지분", "최대주주", "주주총회", "주총"), ("대표이사", "최대주주", "주주총회", "임원")),
            (("풍문", "해명", "조회공시", "매각", "철수"), ("풍문", "해명", "조회공시", "투자판단")),
            (("자산매각", "유형자산", "양도", "양수"), ("유형자산", "양도", "양수")),
        ]
        kw_joined = " ".join(clean_kws)
        dart_report_boost_terms: set[str] = set()
        for triggers, targets in _dart_synonym_map:
            if any(t in kw_joined for t in triggers):
                dart_report_boost_terms.update(targets)

        scored: list[tuple[float, dict[str, Any]]] = []
        for idx, row in enumerate(rows):
            d = dict(row)
            nm_low = str(d["report_nm"] or "").lower()
            sum_low = str(d["summary"] or "").lower()
            ty_low = str(d["pblntf_ty"] or "").lower()
            rno = str(d["rcept_no"] or "")
            is_periodic = any(k in nm_low for k in ("사업보고서", "반기보고서", "분기보고서"))
            is_contract = any(k in nm_low for k in ("단일판매", "공급계약"))
            note_blob = "" if is_periodic else " ".join(notes_text_by_rcept.get(rno, []))
            # 단일판매·공급계약 서식에 공통 인쇄되는 일반 양식어는 특정 계약 매칭 점수에서 제외해 무관한 과거 계약이 배당·실적·합병 공시를 밀어내지 않도록 방지
            _contract_form_words = {"계약", "계약금액", "매출", "매출액", "수주", "공사", "공급", "단일판매"}

            kw_score = 0.0
            distinct_hits = 0
            for kw in clean_kws:
                if kw in nm_low:
                    kw_score += 5.5
                    distinct_hits += 1
                elif note_blob and kw in note_blob:
                    if is_contract and kw in _contract_form_words:
                        continue
                    kw_score += 4.8
                    distinct_hits += 1
                elif kw in sum_low or kw in ty_low:
                    if is_contract and kw in _contract_form_words:
                        continue
                    kw_score += 2.0
                    distinct_hits += 1

            # DART 공식 공시명 매핑 보너스 (예: 기사 '배당' -> '현금ㆍ현물배당결정', '매출' -> '분기보고서/잠정실적')
            for term in dart_report_boost_terms:
                if term in nm_low:
                    kw_score += 2.8 if is_periodic else (1.8 if is_contract else 4.2)
                    break

            # 다중 키워드 동시 적중 보너스
            if distinct_hits >= 2:
                kw_score += min(4.0, (distinct_hits - 1) * 1.2)

            score = kw_score
            if clean_years and any(str(d["rcept_dt"]).startswith(y) for y in clean_years):
                score += 2.5 if kw_score > 0 else 0.8

            # 동일 건 기재정정·최신 공시 우선 가중치: 키워드가 전혀 안 맞은 공시가 관련 공시를 덮어쓰지 않도록 제한
            if "기재정정" in nm_low or "정정" in nm_low:
                score += 1.4 if kw_score > 0 else 0.15

            recency_bonus = max(0.0, 1.5 - idx * 0.004)
            scored.append((score + recency_bonus, d))

        scored.sort(key=lambda pair: (pair[0], pair[1]["rcept_dt"], pair[1]["rcept_no"]), reverse=True)
        # 동일 공시유형(단일판매·채무보증·배당 등)이 전체 슬롯을 독식해 타 관련 공시가 밀려나는 현상 방지
        max_per_family = 3 if safe_limit >= 10 else safe_limit
        selected: list[dict[str, Any]] = []
        overflow: list[dict[str, Any]] = []
        family_counts: dict[str, int] = {}
        for _, d in scored:
            raw_nm = str(d.get("report_nm", ""))
            if any(k in raw_nm for k in ("단일판매", "공급계약")):
                fam_key = "__contract__"
            elif "채무보증" in raw_nm:
                fam_key = "__guarantee__"
            elif "배당" in raw_nm:
                fam_key = "__dividend__"
            elif any(k in raw_nm for k in ("사업보고서", "반기보고서", "분기보고서")):
                fam_key = "__periodic__"
            elif any(k in raw_nm for k in ("잠정", "손익구조")):
                fam_key = "__earnings__"
            else:
                fam_key = re.sub(r"\[[^\]]*(?:정정|첨부)[^\]]*\]", "", raw_nm)
                fam_key = re.sub(r"[\sㆍ·,()\-]+", "", fam_key).lower()
            cnt = family_counts.get(fam_key, 0)
            if cnt < max_per_family:
                family_counts[fam_key] = cnt + 1
                selected.append(d)
                if len(selected) >= safe_limit:
                    break
            else:
                overflow.append(d)
        if len(selected) < safe_limit and overflow:
            selected.extend(overflow[: safe_limit - len(selected)])
        return selected[:safe_limit]

    def upsert_financials(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        now = now_kst_str()
        count = 0
        with self._connect() as conn:
            for item in items:
                conn.execute(
                    """
                    INSERT INTO financials (
                        stock_code, bsns_year, reprt_code, period_label, fs_div,
                        account_nm, amount_krw, amount_display, unit, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(stock_code, bsns_year, reprt_code, fs_div, account_nm)
                    DO UPDATE SET
                        period_label = excluded.period_label,
                        amount_krw = excluded.amount_krw,
                        amount_display = excluded.amount_display,
                        unit = excluded.unit,
                        updated_at = excluded.updated_at
                    """,
                    (
                        str(item["stock_code"]).strip(),
                        str(item["bsns_year"]).strip(),
                        str(item["reprt_code"]).strip(),
                        str(item["period_label"]).strip(),
                        str(item["fs_div"]).strip(),
                        str(item["account_nm"]).strip(),
                        item.get("amount_krw"),
                        str(item.get("amount_display", "-")),
                        str(item.get("unit", "억원")),
                        now,
                    ),
                )
                count += 1
        return count

    def get_financials(
        self,
        stock_code: str,
        years: Optional[list[str]] = None,
        fs_div: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses = ["stock_code = ?"]
        params: list[Any] = [stock_code]
        if years:
            placeholders = ",".join("?" for _ in years)
            clauses.append(f"bsns_year IN ({placeholders})")
            params.extend([str(y) for y in years])
        if fs_div:
            clauses.append("fs_div = ?")
            params.append(fs_div)

        where_sql = " AND ".join(clauses)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT stock_code, bsns_year, reprt_code, period_label, fs_div,
                       account_nm, amount_krw, amount_display, unit, updated_at
                FROM financials
                WHERE {where_sql}
                ORDER BY bsns_year DESC, reprt_code DESC, account_nm ASC
                """,
                tuple(params),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Disclosure Notes (사업보고서·반기·분기보고서 주석 및 핵심 공시 원문)
    # ------------------------------------------------------------------
    def count_disclosure_notes(self, stock_code: Optional[str] = None) -> int:
        with self._connect() as conn:
            if stock_code:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM disclosure_notes WHERE stock_code = ?",
                    (stock_code,),
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM disclosure_notes").fetchone()
            return int(row["cnt"]) if row else 0

    def has_disclosure_notes(self, rcept_no: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM disclosure_notes WHERE rcept_no = ? LIMIT 1",
                (rcept_no,),
            ).fetchone()
            return row is not None

    def upsert_disclosure_notes_bulk(
        self,
        stock_code: str,
        note_rows: list[dict[str, Any]],
    ) -> int:
        """대량의 사업보고서 본문·주석 행을 단일 SQLite 트랜잭션(executemany)으로 고속 적재합니다."""
        if not note_rows:
            return 0
        now = now_kst_str()
        params_list: list[tuple[Any, ...]] = []
        for nr in note_rows:
            rno = str(nr.get("rcept_no", "")).strip()
            sec_title = str(nr.get("section_title", "")).strip()[:160]
            sec_body = str(nr.get("content", "")).strip()
            if not rno or not sec_title or not sec_body:
                continue
            params_list.append(
                (
                    rno,
                    stock_code,
                    str(nr.get("report_nm", "")).strip(),
                    str(nr.get("rcept_dt", "")).strip(),
                    sec_title,
                    sec_body,
                    len(sec_body),
                    now,
                )
            )
        if not params_list:
            return 0
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO disclosure_notes (
                    rcept_no, stock_code, report_nm, rcept_dt,
                    section_title, content, char_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rcept_no, section_title) DO UPDATE SET
                    content = excluded.content,
                    char_count = excluded.char_count,
                    updated_at = excluded.updated_at
                """,
                params_list,
            )
        return len(params_list)

    def upsert_disclosure_notes(
        self,
        *,
        rcept_no: str,
        stock_code: str,
        report_nm: str,
        rcept_dt: str,
        sections: list[tuple[str, str]],
    ) -> int:
        if not sections:
            return 0
        now = now_kst_str()
        saved = 0
        with self._connect() as conn:
            for title, content in sections:
                sec_title = str(title).strip()[:160]
                sec_body = str(content).strip()
                if not sec_title or not sec_body:
                    continue
                conn.execute(
                    """
                    INSERT INTO disclosure_notes (
                        rcept_no, stock_code, report_nm, rcept_dt,
                        section_title, content, char_count, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(rcept_no, section_title) DO UPDATE SET
                        content = excluded.content,
                        char_count = excluded.char_count,
                        updated_at = excluded.updated_at
                    """,
                    (
                        rcept_no,
                        stock_code,
                        report_nm,
                        rcept_dt,
                        sec_title,
                        sec_body,
                        len(sec_body),
                        now,
                    ),
                )
                saved += 1
        return saved

    def get_disclosure_notes_by_rcept(self, rcept_no: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT rcept_no, stock_code, report_nm, rcept_dt, section_title, content, char_count
                FROM disclosure_notes
                WHERE rcept_no = ?
                ORDER BY id ASC
                """,
                (rcept_no,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_latest_periodic_reports(self, stock_code: str, limit: int = 3) -> list[dict[str, Any]]:
        """최신 정기보고서(분기·반기·사업보고서)를 접수일 최신순으로 조회합니다. 동일 결산기 기재정정은 최신 1건만 유지합니다."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT rcept_no, report_nm, rcept_dt
                FROM disclosures
                WHERE stock_code = ?
                  AND (report_nm LIKE '%분기보고서%' OR report_nm LIKE '%반기보고서%' OR report_nm LIKE '%사업보고서%')
                ORDER BY rcept_dt DESC, rcept_no DESC
                LIMIT 20
                """,
                (stock_code,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for r in rows:
            nm = str(r["report_nm"] or "")
            key = re.sub(r"\[[^\]]*(?:정정|첨부)[^\]]*\]", "", nm)
            key = re.sub(r"\s+", "", key)
            if key in seen:
                continue
            seen.add(key)
            out.append(dict(r))
            if len(out) >= max(1, int(limit)):
                break
        return out

    def get_disclosure_labels(self, rcept_nos: list[str]) -> dict[str, dict[str, str]]:
        """접수번호 목록의 공시명·접수일·DART URL을 조회합니다. (팩트체크 출처 링크 표기용)"""
        nos = [str(n).strip() for n in rcept_nos if str(n).strip()]
        if not nos:
            return {}
        placeholders = ",".join("?" for _ in nos)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT rcept_no, report_nm, rcept_dt, dart_url FROM disclosures WHERE rcept_no IN ({placeholders})",
                tuple(nos),
            ).fetchall()
        return {
            str(r["rcept_no"]): {
                "report_nm": str(r["report_nm"] or ""),
                "rcept_dt": str(r["rcept_dt"] or ""),
                "dart_url": str(r["dart_url"] or ""),
            }
            for r in rows
        }

    def list_disclosures_since(self, stock_code: str, since_dt: str, limit: int = 400) -> list[dict[str, Any]]:
        """지정 접수일(YYYYMMDD) 이후 공시 목록(접수번호·공시명·접수일)을 최신순으로 조회합니다."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT rcept_no, report_nm, rcept_dt
                FROM disclosures
                WHERE stock_code = ? AND rcept_dt >= ?
                ORDER BY rcept_dt DESC, rcept_no DESC
                LIMIT ?
                """,
                (stock_code, str(since_dt), int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_notes_for_scan(self, stock_code: str) -> list[dict[str, Any]]:
        """수치 직접 대조(전수 검색)용 공시 주석·원문 전체를 조회합니다."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT rcept_no, report_nm, rcept_dt, section_title, content
                FROM disclosure_notes
                WHERE stock_code = ?
                ORDER BY rcept_dt DESC, id ASC
                """,
                (stock_code,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_all_contract_notes(self, stock_code: str) -> list[dict[str, Any]]:
        """단일판매·공급계약체결 및 해지 공시 원문 전체를 최신순으로 조회합니다 (팩트체크 계약 합산·대조 전용)."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT n.rcept_no, n.stock_code, n.report_nm, n.rcept_dt, n.section_title, n.content,
                       COALESCE(d.dart_url, '') AS dart_url
                FROM disclosure_notes n
                LEFT JOIN disclosures d
                  ON d.rcept_no = n.rcept_no AND d.stock_code = n.stock_code
                WHERE n.stock_code = ?
                  AND (n.report_nm LIKE '%단일판매%' OR n.report_nm LIKE '%공급계약%')
                ORDER BY n.rcept_dt DESC, n.rcept_no DESC, n.id ASC
                """,
                (stock_code,),
            ).fetchall()
        return [dict(r) for r in rows]

    def search_disclosure_notes_for_retrieval(
        self,
        stock_code: str,
        keywords: list[str],
        years: list[str],
        limit: int = 5,
        exclude_contracts: bool = False,
    ) -> list[dict[str, Any]]:
        """질의 키워드·연도와 일치하는 사업보고서 주석(Notes) 및 공시 원문 섹션 상위 N건을 IDF 희소어 가중치로 선별 조회합니다."""
        safe_limit = clamp_limit(limit)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT rcept_no, stock_code, report_nm, rcept_dt, section_title, content
                FROM disclosure_notes
                WHERE stock_code = ?
                ORDER BY rcept_dt DESC, id ASC
                """,
                (stock_code,),
            ).fetchall()

        _noise_kws = {
            "코오롱글로벌",
            "코오롱",
            "글로벌",
            "당사",
            "회사",
            "기업",
            "기자",
            "기사",
            "보도",
            "단독",
            "업계",
        }
        clean_kws: list[str] = []
        seen_kw: set[str] = set()
        for k in keywords:
            ck = (k or "").strip().lower()
            if len(ck) >= 2 and ck not in _noise_kws and ck not in seen_kw:
                seen_kw.add(ck)
                clean_kws.append(ck)
        clean_years = [str(y).strip() for y in years if str(y).strip().isdigit()]

        items: list[tuple[int, dict[str, Any], str, str]] = []
        for idx, row in enumerate(rows):
            d = dict(row)
            nm_str = str(d.get("report_nm", ""))
            if exclude_contracts and ("단일판매" in nm_str or "공급계약" in nm_str):
                continue
            title_low = f"{nm_str} {d['section_title']}".lower()
            body_low = d["content"].lower()
            items.append((idx, d, title_low, body_low))

        # IDF 희소어 가중치 계산: 전체 문서의 25% 이상에 흔히 나오는 단어('사업/매출/계약/3분기')는 낮은 가중치,
        # 소수 문서에만 등장하는 희소 고유어('난분해성/하이테크사업본부/분리막/심텍')는 강한 가중치 부여
        total_docs = max(1, len(items))
        kw_idf: dict[str, float] = {}
        for kw in clean_kws:
            df = sum(1 for _, _, tl, bl in items if kw in tl or kw in bl)
            if df > 0:
                ratio = df / total_docs
                if ratio > 0.25:
                    kw_idf[kw] = 0.5
                else:
                    raw_idf = math.log((total_docs + 1.0) / (df + 0.5))
                    kw_idf[kw] = max(1.0, min(14.0, (raw_idf ** 1.45)))

        scored: list[tuple[float, dict[str, Any]]] = []
        for idx, d, title_low, body_low in items:
            kw_score = 0.0
            distinct_hits = 0
            for kw in clean_kws:
                w = kw_idf.get(kw, 0.0)
                if w <= 0:
                    continue
                if kw in title_low:
                    kw_score += w * 2.2
                    distinct_hits += 1
                elif kw in body_low:
                    kw_score += w
                    distinct_hits += 1
            if distinct_hits >= 2:
                kw_score += min(4.5, (distinct_hits - 1) * 1.1)
            score = kw_score
            if clean_years and any(d["rcept_dt"].startswith(y) or y in d["report_nm"] for y in clean_years):
                score += 1.6 if kw_score > 0 else 0.4
            if kw_score > 0 and ("기재정정" in title_low or "정정" in title_low):
                score += 0.6
            if score > 0 or not clean_kws:
                recency = max(0.0, 1.4 - idx * 0.0025)
                scored.append((score + recency, d))

        scored.sort(key=lambda pair: (pair[0], pair[1]["rcept_dt"]), reverse=True)
        return [d for _, d in scored[:safe_limit]]

    def search_disclosure_notes(
        self,
        stock_code: str,
        *,
        keyword: str = "",
        page: int = 1,
        page_size: int = MAX_PAGE_SIZE,
    ) -> tuple[list[dict[str, Any]], int]:
        """사업보고서·반기·분기보고서 주석(Notes) 원문에서 키워드로 검색합니다. (최대 30건/쪽)"""
        limit = clamp_limit(page_size)
        offset = max(0, (max(1, int(page)) - 1) * limit)
        clauses = ["stock_code = ?"]
        params: list[Any] = [stock_code]

        kw = (keyword or "").strip()
        if kw:
            tokens = [t for t in kw.split() if t]
            for tok in tokens[:6]:
                like = f"%{tok}%"
                clauses.append("(report_nm LIKE ? OR section_title LIKE ? OR content LIKE ?)")
                params.extend([like, like, like])

        where_sql = " AND ".join(clauses)
        with self._connect() as conn:
            total_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM disclosure_notes WHERE {where_sql}",
                tuple(params),
            ).fetchone()
            total = int(total_row["cnt"]) if total_row else 0
            rows = conn.execute(
                f"""
                SELECT id, rcept_no, stock_code, report_nm, rcept_dt, section_title, content
                FROM disclosure_notes
                WHERE {where_sql}
                ORDER BY rcept_dt DESC, id ASC
                LIMIT ? OFFSET ?
                """,
                tuple(params + [limit, offset]),
            ).fetchall()
        return [dict(r) for r in rows], total

    def get_disclosure_notes_for_cache(
        self,
        stock_code: str,
        limit: int = 650,
    ) -> list[dict[str, Any]]:
        """공개 DART 캐시 저장용(내부 동기화 전용)으로 최근 사업보고서 본문·주석 및 단일판매·소송 전체 원문을 조회합니다."""
        safe_lim = max(1, min(900, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT rcept_no, stock_code, report_nm, rcept_dt, section_title, content
                FROM disclosure_notes
                WHERE stock_code = ?
                ORDER BY rcept_dt DESC, id ASC
                LIMIT ?
                """,
                (stock_code, safe_lim),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_contract_and_lawsuit_disclosures(self, stock_code: str) -> list[dict[str, Any]]:
        """전체 기간 단일판매·공급계약체결 및 소송·판결 공시 목록을 최신순으로 조회합니다 (본문 일괄 수집용)."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT rcept_no, stock_code, report_nm, rcept_dt, pblntf_ty
                FROM disclosures
                WHERE stock_code = ?
                  AND (
                      report_nm LIKE '%단일판매%'
                      OR report_nm LIKE '%공급계약%'
                      OR report_nm LIKE '%소송%'
                      OR report_nm LIKE '%판결%'
                  )
                ORDER BY rcept_dt DESC, rcept_no DESC
                """,
                (stock_code,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # QA Archive (Encrypted at Rest)
    # ------------------------------------------------------------------
    def _decrypt_archive_row(self, row: sqlite3.Row, crypto: CryptoManager) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "issue_tag": str(row["issue_tag"]),
            "tone": str(row["tone"]),
            "status": str(row["status"]),
            "is_pinned": bool(row["is_pinned"]),
            "view_count": int(row["view_count"]),
            "query": crypto.decrypt_str(row["query_enc"]),
            "basic_comment": crypto.decrypt_str(row["basic_comment_enc"]),
            "short_comment": crypto.decrypt_str(row["short_comment_enc"]),
            "risk_comment": crypto.decrypt_str(row["risk_comment_enc"]),
            "checkpoints": crypto.decrypt_str(row["checkpoints_enc"]),
            "citations": crypto.decrypt_str(row["citations_enc"]),
            "followup_qa": crypto.decrypt_str(row["followup_qa_enc"]),
            "memo": crypto.decrypt_str(row["memo_enc"]),
            "author_role": str(row["author_role"]),
            "media_outlet": str(row["media_outlet"] or "") if "media_outlet" in row.keys() else "",
            "reporter": str(row["reporter"] or "") if "reporter" in row.keys() else "",
            "owner_team": str(row["owner_team"] or "") if "owner_team" in row.keys() else "",
            "owner_name": str(row["owner_name"] or "") if "owner_name" in row.keys() else "",
        }

    def add_qa_archive(
        self,
        crypto: CryptoManager,
        *,
        query: str,
        issue_tag: str,
        tone: str,
        status: str,
        basic_comment: str,
        short_comment: str,
        risk_comment: str,
        checkpoints: str = "",
        citations: str = "",
        followup_qa: str = "",
        memo: str = "",
        is_pinned: bool = False,
        author_role: str = "member",
        media_outlet: str = "",
        reporter: str = "",
        owner_team: str = "",
        owner_name: str = "",
    ) -> int:
        now = now_kst_str()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO qa_archive (
                    created_at, updated_at, issue_tag, tone, status, is_pinned, view_count,
                    query_enc, basic_comment_enc, short_comment_enc, risk_comment_enc,
                    checkpoints_enc, citations_enc, followup_qa_enc, memo_enc, author_role,
                    media_outlet, reporter, owner_team, owner_name
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    now,
                    issue_tag,
                    tone,
                    status,
                    1 if is_pinned else 0,
                    crypto.encrypt_str(query),
                    crypto.encrypt_str(basic_comment),
                    crypto.encrypt_str(short_comment),
                    crypto.encrypt_str(risk_comment),
                    crypto.encrypt_str(checkpoints),
                    crypto.encrypt_str(citations),
                    crypto.encrypt_str(followup_qa),
                    crypto.encrypt_str(memo),
                    author_role,
                    str(media_outlet or "").strip(),
                    str(reporter or "").strip(),
                    str(owner_team or "").strip(),
                    str(owner_name or "").strip(),
                ),
            )
            return int(cur.lastrowid)

    def update_qa_archive(
        self,
        archive_id: int,
        crypto: CryptoManager,
        *,
        query: str,
        issue_tag: str,
        tone: str,
        status: str,
        basic_comment: str,
        short_comment: str,
        risk_comment: str,
        checkpoints: str,
        citations: str,
        followup_qa: str,
        memo: str,
        is_pinned: bool,
        created_at: Optional[str] = None,
        media_outlet: Optional[str] = None,
        reporter: Optional[str] = None,
        owner_team: Optional[str] = None,
        owner_name: Optional[str] = None,
    ) -> None:
        now = now_kst_str()
        sets = [
            "updated_at = ?",
            "issue_tag = ?",
            "tone = ?",
            "status = ?",
            "is_pinned = ?",
            "query_enc = ?",
            "basic_comment_enc = ?",
            "short_comment_enc = ?",
            "risk_comment_enc = ?",
            "checkpoints_enc = ?",
            "citations_enc = ?",
            "followup_qa_enc = ?",
            "memo_enc = ?",
        ]
        params: list[Any] = [
            now,
            issue_tag,
            tone,
            status,
            1 if is_pinned else 0,
            crypto.encrypt_str(query),
            crypto.encrypt_str(basic_comment),
            crypto.encrypt_str(short_comment),
            crypto.encrypt_str(risk_comment),
            crypto.encrypt_str(checkpoints),
            crypto.encrypt_str(citations),
            crypto.encrypt_str(followup_qa),
            crypto.encrypt_str(memo),
        ]
        if created_at is not None and str(created_at).strip():
            sets.append("created_at = ?")
            params.append(str(created_at).strip())
        if media_outlet is not None:
            sets.append("media_outlet = ?")
            params.append(str(media_outlet).strip())
        if reporter is not None:
            sets.append("reporter = ?")
            params.append(str(reporter).strip())
        if owner_team is not None:
            sets.append("owner_team = ?")
            params.append(str(owner_team).strip())
        if owner_name is not None:
            sets.append("owner_name = ?")
            params.append(str(owner_name).strip())
        params.append(int(archive_id))
        with self._connect() as conn:
            conn.execute(
                f"UPDATE qa_archive SET {', '.join(sets)} WHERE id = ?",
                tuple(params),
            )

    def toggle_archive_pin(self, archive_id: int) -> bool:
        now = now_kst_str()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT is_pinned FROM qa_archive WHERE id = ?",
                (int(archive_id),),
            ).fetchone()
            if not row:
                return False
            new_val = 0 if int(row["is_pinned"]) else 1
            conn.execute(
                "UPDATE qa_archive SET is_pinned = ?, updated_at = ? WHERE id = ?",
                (new_val, now, int(archive_id)),
            )
            return bool(new_val)

    def set_archive_status(self, archive_id: int, status: str) -> None:
        now = now_kst_str()
        with self._connect() as conn:
            conn.execute(
                "UPDATE qa_archive SET status = ?, updated_at = ? WHERE id = ?",
                (status, now, int(archive_id)),
            )

    def increment_archive_view(self, archive_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE qa_archive SET view_count = view_count + 1 WHERE id = ?",
                (int(archive_id),),
            )

    def delete_qa_archive(self, archive_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM qa_archive WHERE id = ?",
                (int(archive_id),),
            )
            return cur.rowcount > 0

    def list_qa_archive_decrypted(
        self,
        crypto: CryptoManager,
        *,
        issue_tag: str = "전체",
        status_filter: str = "전체",
        tone: str = "전체",
        start_date: str = "",
        end_date: str = "",
        keyword: str = "",
        sort_by: str = "최신순",
        page: int = 1,
        page_size: int = MAX_PAGE_SIZE,
    ) -> tuple[list[dict[str, Any]], int]:
        """
        메타데이터 SQL 필터링 후 인증된 세션 메모리에서 복호화·키워드 검색을 수행합니다.
        반환 결과는 페이지당 최대 30건으로 제한됩니다.
        """
        clauses: list[str] = ["1=1"]
        params: list[Any] = []

        if issue_tag and issue_tag != "전체":
            clauses.append("issue_tag = ?")
            params.append(issue_tag)
        if status_filter == "팀 공식 확정만":
            clauses.append("status = ?")
            params.append("팀 공식 확정")
        elif status_filter == "자주 쓰는 답변(고정)":
            clauses.append("is_pinned = 1")
        if tone and tone != "전체":
            clauses.append("tone = ?")
            params.append(tone)
        if start_date:
            clauses.append("substr(created_at, 1, 10) >= ?")
            params.append(start_date)
        if end_date:
            clauses.append("substr(created_at, 1, 10) <= ?")
            params.append(end_date)

        order_sql = (
            "is_pinned DESC, view_count DESC, updated_at DESC"
            if sort_by == "조회순"
            else "is_pinned DESC, updated_at DESC, id DESC"
        )

        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM qa_archive WHERE {' AND '.join(clauses)} ORDER BY {order_sql}",
                tuple(params),
            ).fetchall()

        items = [self._decrypt_archive_row(r, crypto) for r in rows]

        kw = keyword.strip().lower()
        if kw:
            tokens = [t for t in kw.split() if t]
            filtered: list[dict[str, Any]] = []
            for item in items:
                blob = " ".join(
                    [
                        item["query"],
                        item["basic_comment"],
                        item["short_comment"],
                        item["risk_comment"],
                        item["checkpoints"],
                        item["issue_tag"],
                        item["memo"],
                    ]
                ).lower()
                if all(tok in blob for tok in tokens):
                    filtered.append(item)
            items = filtered

        total = len(items)
        limit = clamp_limit(page_size)
        offset = max(0, (max(1, int(page)) - 1) * limit)
        return items[offset : offset + limit], total

    def get_all_archive_for_memory_matching(self, crypto: CryptoManager) -> list[dict[str, Any]]:
        """사전 유사 답변 매칭(세션 메모리 전용)을 위해 아카이브를 복호화해 반환합니다."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM qa_archive ORDER BY is_pinned DESC, updated_at DESC"
            ).fetchall()
        return [self._decrypt_archive_row(r, crypto) for r in rows]

    def count_qa_archive(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM qa_archive").fetchone()
            return int(row["cnt"]) if row else 0

    # ------------------------------------------------------------------
    # Guidelines & Reference Docs (Encrypted at Rest)
    # ------------------------------------------------------------------
    def get_guidelines(self, crypto: CryptoManager) -> dict[str, str]:
        self.ensure_default_guidelines(crypto)
        with self._connect() as conn:
            rows = conn.execute("SELECT key, content_enc FROM guidelines").fetchall()
        return {str(r["key"]): crypto.decrypt_str(r["content_enc"]) for r in rows}

    def save_guidelines(
        self,
        crypto: CryptoManager,
        guidelines: dict[str, str],
        updated_by: str = "admin",
    ) -> None:
        now = now_kst_str()
        with self._connect() as conn:
            for key, text in guidelines.items():
                conn.execute(
                    """
                    INSERT INTO guidelines (key, content_enc, updated_at, updated_by)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        content_enc = excluded.content_enc,
                        updated_at = excluded.updated_at,
                        updated_by = excluded.updated_by
                    """,
                    (key, crypto.encrypt_str(text), now, updated_by),
                )

    @staticmethod
    def _decrypt_attachments_json(raw_enc: str, crypto: CryptoManager) -> list[dict[str, Any]]:
        if not raw_enc:
            return []
        try:
            parsed = json.loads(crypto.decrypt_str(raw_enc))
            if isinstance(parsed, list):
                return [x for x in parsed if isinstance(x, dict)]
        except Exception:
            pass
        return []

    def add_reference_doc(
        self,
        crypto: CryptoManager,
        *,
        title: str,
        doc_type: str,
        filename: str,
        content: str,
        uploaded_by: str = "member",
        media_outlet: str = "",
        doc_date: str = "",
        reporter: str = "",
        owner_team: str = "",
        owner_name: str = "",
        attachments: Optional[list[dict[str, Any]]] = None,
    ) -> int:
        now = now_kst_str()
        att_enc = (
            crypto.encrypt_str(json.dumps(attachments, ensure_ascii=False))
            if attachments
            else ""
        )
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO reference_docs (
                    title, doc_type, filename, content_enc, char_count, uploaded_at, uploaded_by,
                    media_outlet, doc_date, reporter, owner_team, owner_name, attachments_enc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    title.strip(),
                    doc_type.strip(),
                    filename.strip(),
                    crypto.encrypt_str(content),
                    len(content),
                    now,
                    uploaded_by,
                    str(media_outlet or "").strip(),
                    str(doc_date or "").strip()[:10],
                    str(reporter or "").strip(),
                    str(owner_team or "").strip(),
                    str(owner_name or "").strip(),
                    att_enc,
                ),
            )
            return int(cur.lastrowid)

    def get_reference_doc(self, crypto: CryptoManager, doc_id: int) -> Optional[dict[str, Any]]:
        """단일 참고자료의 복호화된 본문과 원본 첨부파일 목록을 함께 조회합니다."""
        with self._connect() as conn:
            r = conn.execute(
                """
                SELECT id, title, doc_type, filename, content_enc, char_count, uploaded_at, uploaded_by,
                       media_outlet, doc_date, reporter, owner_team, owner_name, attachments_enc
                FROM reference_docs
                WHERE id = ?
                """,
                (int(doc_id),),
            ).fetchone()
        if r is None:
            return None
        return {
            "id": int(r["id"]),
            "title": str(r["title"]),
            "doc_type": str(r["doc_type"]),
            "filename": str(r["filename"]),
            "content": crypto.decrypt_str(r["content_enc"]),
            "char_count": int(r["char_count"]),
            "uploaded_at": str(r["uploaded_at"]),
            "uploaded_by": str(r["uploaded_by"]),
            "media_outlet": str(r["media_outlet"] or ""),
            "doc_date": str(r["doc_date"] or ""),
            "reporter": str(r["reporter"] or ""),
            "owner_team": str(r["owner_team"] or "") if "owner_team" in r.keys() else "",
            "owner_name": str(r["owner_name"] or "") if "owner_name" in r.keys() else "",
            "attachments": self._decrypt_attachments_json(str(r["attachments_enc"] or ""), crypto),
        }

    def list_reference_docs(
        self,
        crypto: CryptoManager,
        include_content: bool = False,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if limit is not None and int(limit) > 0:
                rows = conn.execute(
                    """
                    SELECT id, title, doc_type, filename, content_enc, char_count, uploaded_at, uploaded_by,
                           media_outlet, doc_date, reporter, owner_team, owner_name
                    FROM reference_docs
                    ORDER BY uploaded_at DESC, id DESC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, title, doc_type, filename, content_enc, char_count, uploaded_at, uploaded_by,
                           media_outlet, doc_date, reporter, owner_team, owner_name
                    FROM reference_docs
                    ORDER BY uploaded_at DESC, id DESC
                    """
                ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            item = {
                "id": int(r["id"]),
                "title": str(r["title"]),
                "doc_type": str(r["doc_type"]),
                "filename": str(r["filename"]),
                "char_count": int(r["char_count"]),
                "uploaded_at": str(r["uploaded_at"]),
                "uploaded_by": str(r["uploaded_by"]),
                "media_outlet": str(r["media_outlet"] or ""),
                "doc_date": str(r["doc_date"] or ""),
                "reporter": str(r["reporter"] or ""),
                "owner_team": str(r["owner_team"] or "") if "owner_team" in r.keys() else "",
                "owner_name": str(r["owner_name"] or "") if "owner_name" in r.keys() else "",
            }
            if include_content:
                item["content"] = crypto.decrypt_str(r["content_enc"])
            result.append(item)
        return result

    def update_reference_doc_type(self, doc_id: int, new_doc_type: str) -> bool:
        """업로드된 참고자료의 유형(doc_type)을 변경합니다."""
        clean_type = str(new_doc_type or "").strip()
        if not clean_type:
            return False
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE reference_docs SET doc_type = ? WHERE id = ?",
                (clean_type, int(doc_id)),
            )
            return cur.rowcount > 0

    def update_reference_doc_info(
        self,
        crypto: CryptoManager,
        doc_id: int,
        *,
        title: str,
        doc_type: str,
        filename: Optional[str] = None,
        content: Optional[str] = None,
        media_outlet: Optional[str] = None,
        doc_date: Optional[str] = None,
        reporter: Optional[str] = None,
        owner_team: Optional[str] = None,
        owner_name: Optional[str] = None,
        attachments: Optional[list[dict[str, Any]]] = None,
    ) -> bool:
        """업로드된 참고자료의 제목·분류(유형)·날짜·매체·기자·담당팀·담당자·파일명·본문 내용·첨부파일을 수정합니다."""
        clean_title = str(title or "").strip()
        clean_type = str(doc_type or "").strip()
        if not clean_title or not clean_type:
            return False
        sets = ["title = ?", "doc_type = ?"]
        params: list[Any] = [clean_title, clean_type]
        if filename is not None:
            sets.append("filename = ?")
            params.append(str(filename).strip())
        if media_outlet is not None:
            sets.append("media_outlet = ?")
            params.append(str(media_outlet).strip())
        if doc_date is not None:
            sets.append("doc_date = ?")
            params.append(str(doc_date).strip()[:10])
        if reporter is not None:
            sets.append("reporter = ?")
            params.append(str(reporter).strip())
        if owner_team is not None:
            sets.append("owner_team = ?")
            params.append(str(owner_team).strip())
        if owner_name is not None:
            sets.append("owner_name = ?")
            params.append(str(owner_name).strip())
        if attachments is not None:
            sets.append("attachments_enc = ?")
            params.append(
                crypto.encrypt_str(json.dumps(attachments, ensure_ascii=False))
                if attachments
                else ""
            )
        if content is not None:
            sets.append("content_enc = ?")
            sets.append("char_count = ?")
            params.append(crypto.encrypt_str(content))
            params.append(len(content))
        params.append(int(doc_id))
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE reference_docs SET {', '.join(sets)} WHERE id = ?",
                tuple(params),
            )
            return cur.rowcount > 0

    def rename_reference_doc_by_exact_title(
        self,
        old_title: str,
        new_title: str,
        *,
        uploaded_date_prefix: str = "",
    ) -> list[int]:
        """제목이 정확히 일치하는 업로드 참고자료의 제목을 변경합니다."""
        clean_old = str(old_title or "").strip()
        clean_new = str(new_title or "").strip()
        if not clean_old or not clean_new:
            return []
        updated_ids: list[int] = []
        with self._connect() as conn:
            if uploaded_date_prefix:
                rows = conn.execute(
                    "SELECT id FROM reference_docs WHERE title = ? AND uploaded_at LIKE ?",
                    (clean_old, f"{uploaded_date_prefix}%"),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id FROM reference_docs WHERE title = ?",
                    (clean_old,),
                ).fetchall()
            for r in rows:
                conn.execute(
                    "UPDATE reference_docs SET title = ? WHERE id = ?",
                    (clean_new, int(r["id"])),
                )
                updated_ids.append(int(r["id"]))
        return updated_ids

    def update_reference_doc_type_by_pattern(
        self,
        *,
        year_tokens: list[str],
        doc_token_regex: str,
        new_doc_type: str,
    ) -> list[int]:
        """제목·파일명이 지정된 연도 토큰과 문서 정규식에 일치하는 참고자료의 유형을 일괄 변경합니다."""
        import re

        clean_type = str(new_doc_type or "").strip()
        if not clean_type:
            return []
        pat = re.compile(doc_token_regex, re.IGNORECASE)
        updated_ids: list[int] = []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, title, filename, doc_type FROM reference_docs"
            ).fetchall()
            for r in rows:
                if str(r["doc_type"] or "").strip() == clean_type:
                    continue
                blob = f"{r['title'] or ''} {r['filename'] or ''}".lower()
                if any(tok.lower() in blob for tok in year_tokens) and pat.search(blob):
                    conn.execute(
                        "UPDATE reference_docs SET doc_type = ? WHERE id = ?",
                        (clean_type, int(r["id"])),
                    )
                    updated_ids.append(int(r["id"]))
        return updated_ids

    def delete_reference_doc(self, doc_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM reference_docs WHERE id = ?", (int(doc_id),))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # API Usage Logs & Audit Logs
    # ------------------------------------------------------------------
    def log_api_usage(
        self,
        *,
        provider: str,
        model_tier: str,
        model_id: str,
        task_type: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float,
        actor_role: str = "member",
    ) -> None:
        now = now_kst_str()
        month_key = current_month_key()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO api_usage_logs (
                    created_at, month_key, provider, model_tier, model_id,
                    task_type, input_tokens, output_tokens, cost_usd, actor_role
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    month_key,
                    provider,
                    model_tier,
                    model_id,
                    task_type,
                    int(input_tokens),
                    int(output_tokens),
                    float(cost_usd),
                    actor_role,
                ),
            )

    def get_monthly_usage_summary(self, month_key: Optional[str] = None) -> dict[str, Any]:
        mk = month_key or current_month_key()
        with self._connect() as conn:
            total_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS calls,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(cost_usd), 0.0) AS total_cost_usd
                FROM api_usage_logs
                WHERE month_key = ?
                """,
                (mk,),
            ).fetchone()
            by_tier_rows = conn.execute(
                """
                SELECT model_tier, model_id,
                       COUNT(*) AS calls,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(cost_usd), 0.0) AS cost_usd
                FROM api_usage_logs
                WHERE month_key = ?
                GROUP BY model_tier, model_id
                ORDER BY cost_usd DESC
                """,
                (mk,),
            ).fetchall()
        return {
            "month_key": mk,
            "calls": int(total_row["calls"]) if total_row else 0,
            "input_tokens": int(total_row["input_tokens"]) if total_row else 0,
            "output_tokens": int(total_row["output_tokens"]) if total_row else 0,
            "total_cost_usd": float(total_row["total_cost_usd"]) if total_row else 0.0,
            "by_model": [dict(r) for r in by_tier_rows],
        }

    def get_usage_summary_since(self, since_ts: str) -> dict[str, Any]:
        """지정 시각(YYYY-MM-DD HH:MM:SS, KST) 이후의 누적 API 사용량을 조회합니다 (누적 지갑 모드 전용)."""
        with self._connect() as conn:
            total_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS calls,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(cost_usd), 0.0) AS total_cost_usd
                FROM api_usage_logs
                WHERE created_at >= ?
                """,
                (str(since_ts),),
            ).fetchone()
            by_tier_rows = conn.execute(
                """
                SELECT model_tier, model_id,
                       COUNT(*) AS calls,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(cost_usd), 0.0) AS cost_usd
                FROM api_usage_logs
                WHERE created_at >= ?
                GROUP BY model_tier, model_id
                ORDER BY cost_usd DESC
                """,
                (str(since_ts),),
            ).fetchall()
        return {
            "since_ts": str(since_ts),
            "calls": int(total_row["calls"]) if total_row else 0,
            "input_tokens": int(total_row["input_tokens"]) if total_row else 0,
            "output_tokens": int(total_row["output_tokens"]) if total_row else 0,
            "total_cost_usd": float(total_row["total_cost_usd"]) if total_row else 0.0,
            "by_model": [dict(r) for r in by_tier_rows],
        }

    def list_recent_usage_logs(
        self, month_key: Optional[str] = None, limit: int = MAX_PAGE_SIZE
    ) -> list[dict[str, Any]]:
        mk = month_key or current_month_key()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, created_at, model_tier, model_id, task_type,
                       input_tokens, output_tokens, cost_usd, actor_role
                FROM api_usage_logs
                WHERE month_key = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (mk, clamp_limit(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def log_audit(
        self,
        *,
        event_type: str,
        actor_role: str,
        success: bool,
        detail: str,
    ) -> None:
        now = now_kst_str()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_logs (created_at, event_type, actor_role, success, detail)
                VALUES (?, ?, ?, ?, ?)
                """,
                (now, event_type, actor_role, 1 if success else 0, detail[:500]),
            )

    def list_audit_logs(
        self, page: int = 1, page_size: int = MAX_PAGE_SIZE
    ) -> tuple[list[dict[str, Any]], int]:
        limit = clamp_limit(page_size)
        offset = max(0, (max(1, int(page)) - 1) * limit)
        with self._connect() as conn:
            total_row = conn.execute("SELECT COUNT(*) AS cnt FROM audit_logs").fetchone()
            total = int(total_row["cnt"]) if total_row else 0
            rows = conn.execute(
                """
                SELECT id, created_at, event_type, actor_role, success, detail
                FROM audit_logs
                ORDER BY created_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
        return [dict(r) for r in rows], total

    # ------------------------------------------------------------------
    # Media Study (더벨·딜사이트 기사) & Disclosure Briefings (암호화 저장)
    # ------------------------------------------------------------------
    def upsert_media_articles(self, stock_code: str, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        now = now_kst_str()
        inserted = 0
        with self._connect() as conn:
            for item in items:
                title = str(item.get("title", "")).strip()
                outlet = str(item.get("outlet", "")).strip() or "더벨"
                if not title:
                    continue
                exists = conn.execute(
                    "SELECT 1 FROM media_articles WHERE stock_code = ? AND outlet = ? AND title = ?",
                    (stock_code, outlet, title),
                ).fetchone()
                conn.execute(
                    """
                    INSERT INTO media_articles (
                        stock_code, outlet, title, snippet, url, published_at, source_type, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(stock_code, outlet, title) DO UPDATE SET
                        snippet = CASE WHEN excluded.snippet != '' THEN excluded.snippet ELSE media_articles.snippet END,
                        url = CASE WHEN excluded.url != '' THEN excluded.url ELSE media_articles.url END,
                        published_at = CASE WHEN excluded.published_at != '' THEN excluded.published_at ELSE media_articles.published_at END
                    """,
                    (
                        stock_code,
                        outlet,
                        title,
                        str(item.get("snippet", "")).strip()[:500],
                        str(item.get("url", "")).strip(),
                        str(item.get("published_at", "")).strip()[:10],
                        str(item.get("source_type", "rss")).strip(),
                        now,
                    ),
                )
                if not exists:
                    inserted += 1
        return inserted

    def list_media_articles(
        self,
        stock_code: str,
        outlet: str = "전체",
        limit: int = MAX_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        clauses = ["stock_code = ?"]
        params: list[Any] = [stock_code]
        if outlet and outlet != "전체":
            clauses.append("outlet = ?")
            params.append(outlet)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, stock_code, outlet, title, snippet, url, published_at, source_type, created_at
                FROM media_articles
                WHERE {' AND '.join(clauses)}
                ORDER BY published_at DESC, id DESC
                LIMIT ?
                """,
                tuple(params + [clamp_limit(limit)]),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_media_article(self, article_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM media_articles WHERE id = ?", (int(article_id),))
            return cur.rowcount > 0

    def get_media_study_summary(self, crypto: CryptoManager) -> str:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT content_enc FROM guidelines WHERE key = ?",
                ("media_study_thebell_dealsite",),
            ).fetchone()
        return crypto.decrypt_str(row["content_enc"]) if row else ""

    def save_media_study_summary(
        self, crypto: CryptoManager, summary_text: str, updated_by: str = "member"
    ) -> None:
        now = now_kst_str()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO guidelines (key, content_enc, updated_at, updated_by)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    content_enc = excluded.content_enc,
                    updated_at = excluded.updated_at,
                    updated_by = excluded.updated_by
                """,
                ("media_study_thebell_dealsite", crypto.encrypt_str(summary_text), now, updated_by),
            )

    def save_disclosure_briefing(
        self,
        crypto: CryptoManager,
        *,
        rcept_no: str,
        stock_code: str,
        report_nm: str,
        rcept_dt: str,
        risk_level: str,
        briefing: str,
        issues_list: list[str],
        qa_items: list[dict[str, str]],
    ) -> None:
        now = now_kst_str()
        issues_json = json.dumps(issues_list, ensure_ascii=False)
        qa_json = json.dumps(qa_items, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO disclosure_briefings (
                    rcept_no, stock_code, report_nm, rcept_dt, risk_level,
                    briefing_enc, issues_enc, qa_json_enc, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rcept_no) DO UPDATE SET
                    risk_level = excluded.risk_level,
                    briefing_enc = excluded.briefing_enc,
                    issues_enc = excluded.issues_enc,
                    qa_json_enc = excluded.qa_json_enc,
                    updated_at = excluded.updated_at
                """,
                (
                    rcept_no,
                    stock_code,
                    report_nm,
                    rcept_dt,
                    risk_level,
                    crypto.encrypt_str(briefing),
                    crypto.encrypt_str(issues_json),
                    crypto.encrypt_str(qa_json),
                    now,
                    now,
                ),
            )

    def _decrypt_briefing_row(self, row: sqlite3.Row, crypto: CryptoManager) -> dict[str, Any]:
        issues_raw = crypto.decrypt_str(row["issues_enc"])
        qa_raw = crypto.decrypt_str(row["qa_json_enc"])
        try:
            issues = json.loads(issues_raw) if issues_raw else []
        except json.JSONDecodeError:
            issues = [issues_raw] if issues_raw else []
        try:
            qa_items = json.loads(qa_raw) if qa_raw else []
        except json.JSONDecodeError:
            qa_items = []
        return {
            "rcept_no": str(row["rcept_no"]),
            "stock_code": str(row["stock_code"]),
            "report_nm": str(row["report_nm"]),
            "rcept_dt": str(row["rcept_dt"]),
            "risk_level": str(row["risk_level"]),
            "briefing": crypto.decrypt_str(row["briefing_enc"]),
            "issues": issues,
            "qa_items": qa_items,
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def get_disclosure_briefing(
        self, crypto: CryptoManager, rcept_no: str
    ) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM disclosure_briefings WHERE rcept_no = ?",
                (rcept_no,),
            ).fetchone()
        return self._decrypt_briefing_row(row, crypto) if row else None

    def list_disclosure_briefings(
        self, crypto: CryptoManager, stock_code: str, limit: int = MAX_PAGE_SIZE
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM disclosure_briefings
                WHERE stock_code = ?
                ORDER BY rcept_dt DESC, updated_at DESC
                LIMIT ?
                """,
                (stock_code, clamp_limit(limit)),
            ).fetchall()
        return [self._decrypt_briefing_row(r, crypto) for r in rows]

    # ------------------------------------------------------------------
    # Memos & Sticky Notes (Encrypted at Rest + Cloud Vault Persisted)
    # ------------------------------------------------------------------
    def _decrypt_memo_row(self, row: sqlite3.Row, crypto: CryptoManager) -> dict[str, Any]:
        att_raw = ""
        try:
            att_enc = row["attachments_enc"]
            if att_enc:
                att_raw = crypto.decrypt_str(att_enc)
        except Exception:
            att_raw = ""
        attachments: list[dict[str, Any]] = []
        if att_raw:
            try:
                parsed = json.loads(att_raw)
                if isinstance(parsed, list):
                    attachments = [a for a in parsed if isinstance(a, dict) and a.get("name")]
            except Exception:
                attachments = []
        return {
            "id": int(row["id"]),
            "title": crypto.decrypt_str(row["title_enc"]),
            "content": crypto.decrypt_str(row["content_enc"]),
            "attachments": attachments,
            "is_sticky": bool(row["is_sticky"]),
            "is_pinned": bool(row["is_pinned"]),
            "color": str(row["color"] or "yellow"),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "author_role": str(row["author_role"] or "member"),
        }

    def add_memo(
        self,
        crypto: CryptoManager,
        *,
        title: str = "",
        content: str = "",
        attachments: Optional[list[dict[str, Any]]] = None,
        is_sticky: bool = False,
        is_pinned: bool = False,
        color: str = "yellow",
        author_role: str = "member",
    ) -> int:
        now = now_kst_str()
        att_enc = (
            crypto.encrypt_str(json.dumps(attachments, ensure_ascii=False))
            if attachments
            else ""
        )
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO memos (
                    title_enc, content_enc, attachments_enc, is_sticky, is_pinned, color,
                    created_at, updated_at, author_role
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    crypto.encrypt_str(str(title or "").strip()),
                    crypto.encrypt_str(str(content or "")),
                    att_enc,
                    1 if is_sticky else 0,
                    1 if is_pinned else 0,
                    str(color or "yellow"),
                    now,
                    now,
                    author_role,
                ),
            )
            return int(cur.lastrowid)

    def update_memo(
        self,
        crypto: CryptoManager,
        memo_id: int,
        *,
        title: Optional[str] = None,
        content: Optional[str] = None,
        attachments: Optional[list[dict[str, Any]]] = None,
        is_pinned: Optional[bool] = None,
        color: Optional[str] = None,
        is_sticky: Optional[bool] = None,
    ) -> bool:
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [now_kst_str()]
        if title is not None:
            sets.append("title_enc = ?")
            params.append(crypto.encrypt_str(str(title).strip()))
        if content is not None:
            sets.append("content_enc = ?")
            params.append(crypto.encrypt_str(str(content)))
        if attachments is not None:
            sets.append("attachments_enc = ?")
            params.append(
                crypto.encrypt_str(json.dumps(attachments, ensure_ascii=False))
                if attachments
                else ""
            )
        if is_pinned is not None:
            sets.append("is_pinned = ?")
            params.append(1 if is_pinned else 0)
        if color is not None:
            sets.append("color = ?")
            params.append(str(color))
        if is_sticky is not None:
            sets.append("is_sticky = ?")
            params.append(1 if is_sticky else 0)
        params.append(int(memo_id))
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE memos SET {', '.join(sets)} WHERE id = ?",
                tuple(params),
            )
            return cur.rowcount > 0

    def delete_memo(self, memo_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM memos WHERE id = ?", (int(memo_id),))
            return cur.rowcount > 0

    def get_memo(self, crypto: CryptoManager, memo_id: int) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM memos WHERE id = ?",
                (int(memo_id),),
            ).fetchone()
        if row is None:
            return None
        return self._decrypt_memo_row(row, crypto)

    def list_memos(
        self,
        crypto: CryptoManager,
        *,
        is_sticky: Optional[bool] = None,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if is_sticky is None:
                rows = conn.execute(
                    "SELECT * FROM memos ORDER BY is_pinned DESC, updated_at DESC, id DESC"
                ).fetchall()
            elif is_sticky:
                rows = conn.execute(
                    "SELECT * FROM memos WHERE is_sticky = 1 ORDER BY is_pinned DESC, id ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM memos WHERE is_sticky = 0 ORDER BY is_pinned DESC, updated_at DESC, id DESC"
                ).fetchall()
        return [self._decrypt_memo_row(r, crypto) for r in rows]

    # ------------------------------------------------------------------
    # Encrypted Vault Snapshot Export / Import (Cloud Persistence)
    # ------------------------------------------------------------------
    def export_vault_payload(self, crypto: CryptoManager) -> dict[str, Any]:
        """아카이브·가이드라인·참고자료·공시브리핑·메모/스티커·설정을 안전하게 스냅샷 dict로 내보냅니다."""
        with self._connect() as conn:
            qa_rows = conn.execute("SELECT * FROM qa_archive ORDER BY id ASC").fetchall()
            gl_rows = conn.execute("SELECT * FROM guidelines ORDER BY key ASC").fetchall()
            doc_rows = conn.execute("SELECT * FROM reference_docs ORDER BY id ASC").fetchall()
            usage_rows = conn.execute("SELECT * FROM api_usage_logs ORDER BY id ASC").fetchall()
            setting_rows = conn.execute("SELECT * FROM app_settings ORDER BY key ASC").fetchall()
            brief_rows = conn.execute("SELECT * FROM disclosure_briefings ORDER BY rcept_dt DESC").fetchall()
            memo_rows = conn.execute("SELECT * FROM memos ORDER BY id ASC").fetchall()

        return {
            "schema_version": 3,
            "exported_at": now_kst_str(),
            "app_settings": [dict(r) for r in setting_rows],
            "qa_archive": [self._decrypt_archive_row(r, crypto) for r in qa_rows],
            "guidelines": [
                {
                    "key": str(r["key"]),
                    "content": crypto.decrypt_str(r["content_enc"]),
                    "updated_at": str(r["updated_at"]),
                    "updated_by": str(r["updated_by"]),
                }
                for r in gl_rows
            ],
            "reference_docs": [
                {
                    "title": str(r["title"]),
                    "doc_type": str(r["doc_type"]),
                    "filename": str(r["filename"]),
                    "content": crypto.decrypt_str(r["content_enc"]),
                    "char_count": int(r["char_count"]),
                    "uploaded_at": str(r["uploaded_at"]),
                    "uploaded_by": str(r["uploaded_by"]),
                    "media_outlet": str(r["media_outlet"] or ""),
                    "doc_date": str(r["doc_date"] or "") if "doc_date" in r.keys() else "",
                    "reporter": str(r["reporter"] or "") if "reporter" in r.keys() else "",
                    "owner_team": str(r["owner_team"] or "") if "owner_team" in r.keys() else "",
                    "owner_name": str(r["owner_name"] or "") if "owner_name" in r.keys() else "",
                    "attachments": self._decrypt_attachments_json(
                        str(r["attachments_enc"] or "") if "attachments_enc" in r.keys() else "",
                        crypto,
                    ),
                }
                for r in doc_rows
            ],
            "disclosure_briefings": [self._decrypt_briefing_row(r, crypto) for r in brief_rows],
            "api_usage_logs": [dict(r) for r in usage_rows],
            "memos": [self._decrypt_memo_row(r, crypto) for r in memo_rows],
        }

    def import_vault_payload(
        self, payload: dict[str, Any], crypto: CryptoManager, replace_existing: bool = True
    ) -> dict[str, int]:
        """복호화된 스냅샷 payload를 재암호화하여 로컬 SQLite DB에 복원합니다."""
        counts = {
            "qa_archive": 0,
            "guidelines": 0,
            "reference_docs": 0,
            "disclosure_briefings": 0,
            "api_usage_logs": 0,
            "memos": 0,
        }
        with self._connect() as conn:
            if replace_existing:
                conn.execute("DELETE FROM qa_archive")
                conn.execute("DELETE FROM guidelines")
                conn.execute("DELETE FROM reference_docs")
                conn.execute("DELETE FROM disclosure_briefings")
                conn.execute("DELETE FROM api_usage_logs")
                if "memos" in payload:
                    conn.execute("DELETE FROM memos")

            for s in payload.get("app_settings", []):
                conn.execute(
                    """
                    INSERT INTO app_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (str(s["key"]), str(s["value"]), str(s.get("updated_at", now_kst_str()))),
                )

            for item in payload.get("qa_archive", []):
                conn.execute(
                    """
                    INSERT INTO qa_archive (
                        created_at, updated_at, issue_tag, tone, status, is_pinned, view_count,
                        query_enc, basic_comment_enc, short_comment_enc, risk_comment_enc,
                        checkpoints_enc, citations_enc, followup_qa_enc, memo_enc, author_role,
                        media_outlet, reporter, owner_team, owner_name
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(item.get("created_at", now_kst_str())),
                        str(item.get("updated_at", now_kst_str())),
                        str(item.get("issue_tag", "기타")),
                        str(item.get("tone", "중립")),
                        str(item.get("status", "검토 초안")),
                        1 if item.get("is_pinned") else 0,
                        int(item.get("view_count", 0)),
                        crypto.encrypt_str(str(item.get("query", ""))),
                        crypto.encrypt_str(str(item.get("basic_comment", ""))),
                        crypto.encrypt_str(str(item.get("short_comment", ""))),
                        crypto.encrypt_str(str(item.get("risk_comment", ""))),
                        crypto.encrypt_str(str(item.get("checkpoints", ""))),
                        crypto.encrypt_str(str(item.get("citations", ""))),
                        crypto.encrypt_str(str(item.get("followup_qa", ""))),
                        crypto.encrypt_str(str(item.get("memo", ""))),
                        str(item.get("author_role", "member")),
                        str(item.get("media_outlet", "")),
                        str(item.get("reporter", "")),
                        str(item.get("owner_team", "")),
                        str(item.get("owner_name", "")),
                    ),
                )
                counts["qa_archive"] += 1

            for gl in payload.get("guidelines", []):
                conn.execute(
                    """
                    INSERT INTO guidelines (key, content_enc, updated_at, updated_by)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        content_enc = excluded.content_enc,
                        updated_at = excluded.updated_at,
                        updated_by = excluded.updated_by
                    """,
                    (
                        str(gl["key"]),
                        crypto.encrypt_str(str(gl.get("content", ""))),
                        str(gl.get("updated_at", now_kst_str())),
                        str(gl.get("updated_by", "restore")),
                    ),
                )
                counts["guidelines"] += 1

            for doc in payload.get("reference_docs", []):
                content = str(doc.get("content", ""))
                d_atts = doc.get("attachments") or []
                d_att_enc = (
                    crypto.encrypt_str(json.dumps(d_atts, ensure_ascii=False))
                    if d_atts
                    else ""
                )
                conn.execute(
                    """
                    INSERT INTO reference_docs (
                        title, doc_type, filename, content_enc, char_count, uploaded_at, uploaded_by,
                        media_outlet, doc_date, reporter, owner_team, owner_name, attachments_enc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(doc.get("title", "참고자료")),
                        str(doc.get("doc_type", "기타")),
                        str(doc.get("filename", "unknown")),
                        crypto.encrypt_str(content),
                        int(doc.get("char_count", len(content))),
                        str(doc.get("uploaded_at", now_kst_str())),
                        str(doc.get("uploaded_by", "restore")),
                        str(doc.get("media_outlet", "")),
                        str(doc.get("doc_date", "")),
                        str(doc.get("reporter", "")),
                        str(doc.get("owner_team", "")),
                        str(doc.get("owner_name", "")),
                        d_att_enc,
                    ),
                )
                counts["reference_docs"] += 1

            for br in payload.get("disclosure_briefings", []):
                conn.execute(
                    """
                    INSERT INTO disclosure_briefings (
                        rcept_no, stock_code, report_nm, rcept_dt, risk_level,
                        briefing_enc, issues_enc, qa_json_enc, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(rcept_no) DO UPDATE SET
                        risk_level = excluded.risk_level,
                        briefing_enc = excluded.briefing_enc,
                        issues_enc = excluded.issues_enc,
                        qa_json_enc = excluded.qa_json_enc,
                        updated_at = excluded.updated_at
                    """,
                    (
                        str(br["rcept_no"]),
                        str(br.get("stock_code", "")),
                        str(br.get("report_nm", "")),
                        str(br.get("rcept_dt", "")),
                        str(br.get("risk_level", "중간")),
                        crypto.encrypt_str(str(br.get("briefing", ""))),
                        crypto.encrypt_str(json.dumps(br.get("issues", []), ensure_ascii=False)),
                        crypto.encrypt_str(json.dumps(br.get("qa_items", []), ensure_ascii=False)),
                        str(br.get("created_at", now_kst_str())),
                        str(br.get("updated_at", now_kst_str())),
                    ),
                )
                counts["disclosure_briefings"] += 1

            for u in payload.get("api_usage_logs", []):
                conn.execute(
                    """
                    INSERT INTO api_usage_logs (
                        created_at, month_key, provider, model_tier, model_id,
                        task_type, input_tokens, output_tokens, cost_usd, actor_role
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(u.get("created_at", now_kst_str())),
                        str(u.get("month_key", current_month_key())),
                        str(u.get("provider", "gemini")),
                        str(u.get("model_tier", "flash")),
                        str(u.get("model_id", "")),
                        str(u.get("task_type", "")),
                        int(u.get("input_tokens", 0)),
                        int(u.get("output_tokens", 0)),
                        float(u.get("cost_usd", 0.0)),
                        str(u.get("actor_role", "member")),
                    ),
                )
                counts["api_usage_logs"] += 1

            for mm in payload.get("memos", []):
                mm_atts = mm.get("attachments") or []
                mm_att_enc = (
                    crypto.encrypt_str(json.dumps(mm_atts, ensure_ascii=False))
                    if isinstance(mm_atts, list) and mm_atts
                    else ""
                )
                conn.execute(
                    """
                    INSERT INTO memos (
                        title_enc, content_enc, attachments_enc, is_sticky, is_pinned, color,
                        created_at, updated_at, author_role
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        crypto.encrypt_str(str(mm.get("title", ""))),
                        crypto.encrypt_str(str(mm.get("content", ""))),
                        mm_att_enc,
                        1 if mm.get("is_sticky") else 0,
                        1 if mm.get("is_pinned") else 0,
                        str(mm.get("color", "yellow")),
                        str(mm.get("created_at", now_kst_str())),
                        str(mm.get("updated_at", now_kst_str())),
                        str(mm.get("author_role", "member")),
                    ),
                )
                counts["memos"] += 1

        return counts
