"""
OTR (On The Record) 금융감독원 Open DART 연동 모듈.

- OpenDartReader 기반 최근 2년 공시 + 5개년 주요 재무제표 Auto-Bootstrap
- 최근 14일 치 공시 증분 동기화 및 Flash 모델 기반 한 줄 요약 지원
- 공개 DART 데이터 전용 캐시(data/dart_public_cache.json) 로드/저장 지원
  (민감 아카이브·가이드라인은 절대 포함하지 않음)
"""

from __future__ import annotations

import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

import pandas as pd
import requests

from config import DATA_DIR
from database import KST, OTRDatabase, now_kst_str

DART_PUBLIC_CACHE_PATH = DATA_DIR / "dart_public_cache.json"

# 공시 유형 코드 매핑
PBLNTF_TYPE_LABELS: dict[str, str] = {
    "A": "정기공시",
    "B": "주요사항보고",
    "C": "발행공시",
    "D": "지분공시",
    "E": "기타공시",
    "F": "외부감사관련",
    "G": "펀드공시",
    "H": "자산유동화",
    "I": "거래소공시",
    "J": "공정위공시",
}

# 추출 대상 핵심 재무 계정 매핑 (표준 계정명 -> 검색 키워드 목록)
KEY_FINANCIAL_ACCOUNTS: list[tuple[str, list[str]]] = [
    ("매출액", ["매출액", "영업수익", "수익(매출액)"]),
    ("영업이익", ["영업이익", "영업이익(손실)"]),
    ("당기순이익", ["당기순이익", "당기순이익(손실)", "반기순이익", "분기순이익"]),
    ("자산총계", ["자산총계"]),
    ("부채총계", ["부채총계"]),
    ("자본총계", ["자본총계"]),
]

REPRT_CODE_LABELS = {
    "11011": "연간(사업보고서)",
    "11014": "3분기 누적",
    "11012": "반기(2분기)",
    "11013": "1분기",
}


@dataclass
class DartSyncReport:
    ok: bool
    inserted_disclosures: int = 0
    total_fetched_disclosures: int = 0
    updated_financial_rows: int = 0
    summarized_count: int = 0
    message: str = ""


def _parse_krw_amount(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "").replace(" ", "")
    if not s or s in ("-", "nan", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _format_eok(amount_krw: Optional[float]) -> str:
    if amount_krw is None:
        return "-"
    eok = amount_krw / 1e8
    if abs(eok) >= 100:
        return f"{eok:,.0f}억원"
    return f"{eok:,.1f}억원"


def _infer_pblntf_label(report_nm: str, raw_ty: str = "") -> str:
    if raw_ty and raw_ty in PBLNTF_TYPE_LABELS:
        return PBLNTF_TYPE_LABELS[raw_ty]
    nm = report_nm or ""
    if any(k in nm for k in ("사업보고서", "반기보고서", "분기보고서")):
        return "정기공시"
    if any(k in nm for k in ("주요사항보고서", "유상증자", "전환사채", "합병", "분할")):
        return "주요사항보고"
    if any(k in nm for k in ("단일판매", "공급계약", "수주", "조회공시", "잠정", "영업(잠정)실적", "채무보증", "담보제공")):
        return "거래소공시"
    if any(k in nm for k in ("최대주주", "임원", "주식등의대량보유")):
        return "지분공시"
    return "기타공시"


def load_public_dart_cache(db: OTRDatabase, stock_code: str, cache_path: Path = DART_PUBLIC_CACHE_PATH) -> int:
    """GitHub Actions가 생성한 공개 DART 캐시 파일이 있으면 SQLite에 병합합니다."""
    if not cache_path.exists():
        return 0
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return 0
    if not isinstance(data, dict) or data.get("stock_code") != stock_code:
        return 0

    inserted = db.upsert_disclosures(data.get("disclosures", []))
    fin_rows = data.get("financials", [])
    if fin_rows:
        db.upsert_financials(fin_rows)
    media_rows = data.get("media_articles", [])
    if media_rows:
        db.upsert_media_articles(stock_code, media_rows)
    if data.get("synced_at"):
        db.set_setting("last_dart_sync", str(data["synced_at"]))
    if data.get("full_history_loaded"):
        db.set_setting(f"full_history_loaded_{stock_code}", "1")
    return inserted


def save_public_dart_cache(db: OTRDatabase, stock_code: str, cache_path: Path = DART_PUBLIC_CACHE_PATH) -> None:
    """공개 공시·재무·공개 기사 헤드라인만 JSON 캐시로 저장합니다(비공개 아카이브·가이드라인·브리핑 절대 제외)."""
    disclosures = db.get_all_disclosures_for_admin_export(stock_code)
    # stock_code, corp_name 필드 보강
    company_name = db.get_setting("company_name", "")
    normalized_disclosures = [
        {
            "rcept_no": d["rcept_no"],
            "stock_code": stock_code,
            "corp_name": company_name,
            "report_nm": d["report_nm"],
            "rcept_dt": d["rcept_dt"],
            "flr_nm": d.get("flr_nm", ""),
            "pblntf_ty": d.get("pblntf_ty", ""),
            "summary": d.get("summary", ""),
            "dart_url": d["dart_url"],
        }
        for d in disclosures
    ]
    financials = db.get_financials(stock_code)
    media_articles = db.list_media_articles(stock_code, limit=30)
    payload = {
        "stock_code": stock_code,
        "company_name": company_name,
        "synced_at": now_kst_str(),
        "full_history_loaded": db.get_setting(f"full_history_loaded_{stock_code}", "") == "1",
        "disclosures": normalized_disclosures,
        "financials": financials,
        "media_articles": media_articles,
    }
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


class _DirectOpenDartReader:
    """
    금융감독원 Open DART 공식 REST API 직접 호출 폴백 리더.
    OpenDartReader 패키지 버전/모듈명 차이(Python 3.13 / Linux 대소문자 등)가 발생해도
    동일한 list / finstate / document 인터페이스로 중단 없이 동작합니다.
    """

    def __init__(self, api_key: str):
        self.api_key = api_key
        self._corp_map: dict[str, str] = {}

    def _load_corp_codes(self) -> None:
        if self._corp_map:
            return
        resp = requests.get(
            "https://opendart.fss.or.kr/api/corpCode.xml",
            params={"crtfc_key": self.api_key},
            timeout=30,
        )
        resp.raise_for_status()
        # 오류 XML 응답 검사
        if not resp.content.startswith(b"PK"):
            try:
                tree = ET.fromstring(resp.content)
                msg = tree.findtext("message") or "Open DART corpCode 오류"
                status = tree.findtext("status") or ""
                raise ValueError(f"Open DART 오류({status}): {msg}")
            except ET.ParseError as exc:
                raise ValueError("Open DART 고유번호 ZIP 응답을 해석할 수 없습니다.") from exc

        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            xml_bytes = zf.read("CORPCODE.xml")
        root = ET.fromstring(xml_bytes)
        for item in root.findall("list"):
            sc = (item.findtext("stock_code") or "").strip()
            cc = (item.findtext("corp_code") or "").strip()
            cn = (item.findtext("corp_name") or "").strip()
            if sc and cc:
                self._corp_map[sc] = cc
            if cn and cc:
                self._corp_map[cn] = cc

    def find_corp_code(self, corp: str) -> str:
        key = str(corp or "").strip()
        if len(key) == 8 and key.isdigit():
            return key
        self._load_corp_codes()
        cc = self._corp_map.get(key, "")
        if not cc:
            raise ValueError(f"Open DART에서 종목/기업 '{key}'의 고유번호를 찾을 수 없습니다.")
        return cc

    def list(self, corp: str, start: str, end: Optional[str] = None) -> pd.DataFrame:
        corp_code = self.find_corp_code(corp)
        bgn_de = re.sub(r"[^0-9]", "", str(start))[:8]
        end_de = re.sub(r"[^0-9]", "", str(end or datetime.now(KST).strftime("%Y%m%d")))[:8]
        url = "https://opendart.fss.or.kr/api/list.json"
        all_rows: list[dict[str, Any]] = []
        page_no = 1
        while True:
            resp = requests.get(
                url,
                params={
                    "crtfc_key": self.api_key,
                    "corp_code": corp_code,
                    "bgn_de": bgn_de,
                    "end_de": end_de,
                    "last_reprt_at": "Y",
                    "page_no": page_no,
                    "page_count": 100,
                },
                timeout=20,
            )
            resp.raise_for_status()
            jo = resp.json()
            status = str(jo.get("status", ""))
            if status == "013":  # 조회된 데이터 없음
                break
            if status != "000":
                raise ValueError(f"Open DART 공시 조회 오류({status}): {jo.get('message', '')}")
            rows = jo.get("list") or []
            all_rows.extend(rows)
            total_page = int(jo.get("total_page", 1))
            if page_no >= total_page or page_no >= 20:
                break
            page_no += 1
        return pd.DataFrame(all_rows)

    def finstate(self, corp: str, bsns_year: str, reprt_code: str = "11011") -> pd.DataFrame:
        corp_code = self.find_corp_code(corp)
        resp = requests.get(
            "https://opendart.fss.or.kr/api/fnlttSinglAcnt.json",
            params={
                "crtfc_key": self.api_key,
                "corp_code": corp_code,
                "bsns_year": str(bsns_year),
                "reprt_code": str(reprt_code),
            },
            timeout=20,
        )
        resp.raise_for_status()
        jo = resp.json()
        if str(jo.get("status", "")) != "000" or "list" not in jo:
            return pd.DataFrame()
        return pd.DataFrame(jo["list"])

    def document(self, rcept_no: str) -> str:
        resp = requests.get(
            "https://opendart.fss.or.kr/api/document.xml",
            params={"crtfc_key": self.api_key, "rcept_no": str(rcept_no).strip()},
            timeout=30,
        )
        resp.raise_for_status()
        if not resp.content.startswith(b"PK"):
            return ""
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            names = sorted(zf.namelist())
            if not names:
                return ""
            raw = zf.read(names[0])
        for enc in ("utf-8", "euc-kr", "cp949"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="ignore")


class DartClient:
    """OpenDartReader 래퍼 (미설치·버전 불일치 시 공식 Open DART REST API 자동 폴백)."""

    def __init__(self, api_key: Optional[str]):
        self.api_key = (api_key or "").strip()
        self._dart = None

    def _get_reader(self):
        if not self.api_key:
            raise ValueError("DART_API_KEY가 설정되지 않았습니다.")
        if self._dart is None:
            try:
                import OpenDartReader

                self._dart = OpenDartReader(self.api_key)
            except Exception:
                self._dart = _DirectOpenDartReader(self.api_key)
        return self._dart

    def fetch_disclosure_excerpt(
        self,
        rcept_no: str,
        report_nm: str = "",
        max_chars: int = 7500,
    ) -> str:
        """
        공시 원문(사업보고서·단일판매공급계약체결 등)을 Open DART에서 가져와
        토큰 절감을 위해 더벨·딜사이트 핵심 점검 키워드 구간 중심으로 압축 발췌합니다.
        """
        if not self.api_key or not rcept_no:
            return ""
        try:
            dart = self._get_reader()
            raw_xml = dart.document(rcept_no)
            if not raw_xml or not isinstance(raw_xml, str):
                return ""
        except Exception:
            return ""

        # XML/HTML 태그 제거 및 공백 정리
        text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_xml, flags=re.S | re.I)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"&nbsp;|&#160;", " ", text)
        text = re.sub(r"\s+", " ", text).strip()

        if len(text) <= max_chars:
            return text

        # 사업보고서 등 대용량 문서는 앞부분 개요 + 핵심 이슈 키워드 주변 구간만 압축 발췌
        head_budget = int(max_chars * 0.35)
        chunks: list[str] = [f"[공시 앞부분 요약]\n{text[:head_budget]}"]

        focus_keywords = (
            [
                "계약금액",
                "최근 매출액",
                "계약상대방",
                "계약기간",
                "정정사유",
                "정정전",
                "정정후",
                "선급금",
                "대금지급",
                "해지",
            ]
            if any(k in report_nm for k in ("단일판매", "공급계약"))
            else [
                "우발채무",
                "채무보증",
                "책임준공",
                "PF",
                "미청구공사",
                "수주잔고",
                "원가율",
                "단기차입금",
                "유동성",
                "소송",
                "대손충당금",
                "특수관계자",
            ]
        )

        body = text[head_budget:]
        used_ranges: list[tuple[int, int]] = []
        remaining = max_chars - len(chunks[0]) - 100

        for kw in focus_keywords:
            if remaining < 300:
                break
            idx = body.lower().find(kw.lower())
            if idx == -1:
                continue
            start = max(0, idx - 180)
            end = min(len(body), idx + 520)
            if any(not (end <= s or start >= e) for s, e in used_ranges):
                continue
            used_ranges.append((start, end))
            snippet = f"[{kw} 관련 발췌] ...{body[start:end].strip()}..."
            if len(snippet) <= remaining:
                chunks.append(snippet)
                remaining -= len(snippet) + 2

        return "\n\n".join(chunks)[:max_chars]

    def fetch_disclosures(
        self,
        stock_code: str,
        company_name: str,
        start_date: str,
        end_date: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """지정 기간의 공시 목록을 수집합니다."""
        dart = self._get_reader()
        end_dt = end_date or datetime.now(KST).strftime("%Y-%m-%d")
        df = dart.list(stock_code, start=start_date, end=end_dt)
        if df is None or not isinstance(df, pd.DataFrame) or df.empty:
            return []

        items: list[dict[str, Any]] = []
        for _, row in df.iterrows():
            rcept_no = str(row.get("rcept_no", "")).strip()
            if not rcept_no:
                continue
            report_nm = str(row.get("report_nm", "")).strip()
            rcept_dt = re.sub(r"[^0-9]", "", str(row.get("rcept_dt", "")))[:8]
            raw_ty = str(row.get("pblntf_ty", "")).strip()
            items.append(
                {
                    "rcept_no": rcept_no,
                    "stock_code": stock_code,
                    "corp_name": str(row.get("corp_name", "")).strip() or company_name,
                    "report_nm": report_nm,
                    "rcept_dt": rcept_dt,
                    "flr_nm": str(row.get("flr_nm", "")).strip(),
                    "pblntf_ty": _infer_pblntf_label(report_nm, raw_ty),
                    "rm": str(row.get("rm", "")).strip(),
                    "summary": "",
                    "dart_url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}",
                }
            )
        return items

    def fetch_financials(self, stock_code: str, years_count: int = 5) -> list[dict[str, Any]]:
        """최근 N개년 주요 재무제표(연결 우선, 별도 폴백)를 수집합니다."""
        dart = self._get_reader()
        current_year = datetime.now(KST).year
        target_years = [str(current_year - i) for i in range(years_count + 1)]
        collected: list[dict[str, Any]] = []
        found_years: set[str] = set()

        for yr in target_years:
            if len(found_years) >= years_count:
                break
            # 당해 연도는 최신 분기/반기 보고서 우선 탐색, 과거 연도는 사업보고서(11011) 우선
            reprt_candidates = (
                ["11011", "11014", "11012", "11013"]
                if int(yr) >= current_year - 1
                else ["11011"]
            )
            for reprt_code in reprt_candidates:
                try:
                    df = dart.finstate(stock_code, yr, reprt_code=reprt_code)
                except Exception:
                    continue
                if df is None or not isinstance(df, pd.DataFrame) or df.empty:
                    continue

                # 연결(CFS) 우선, 없으면 별도(OFS)
                fs_div = "CFS"
                if "fs_div" in df.columns:
                    cfs_df = df[df["fs_div"] == "CFS"]
                    if not cfs_df.empty:
                        work_df = cfs_df
                        fs_div = "CFS"
                    else:
                        work_df = df[df["fs_div"] == "OFS"] if not df[df["fs_div"] == "OFS"].empty else df
                        fs_div = "OFS"
                else:
                    work_df = df

                extracted_map: dict[str, float] = {}
                period_label = f"{yr} {REPRT_CODE_LABELS.get(reprt_code, reprt_code)}"

                for std_name, aliases in KEY_FINANCIAL_ACCOUNTS:
                    matched_val: Optional[float] = None
                    for alias in aliases:
                        sub = work_df[work_df["account_nm"].astype(str).str.strip() == alias]
                        if not sub.empty:
                            # 누적(thstrm_add_amount)이 분기/반기 손익에 있으면 우선 고려, 아니면 당기(thstrm_amount)
                            row0 = sub.iloc[0]
                            if reprt_code in ("11012", "11014") and std_name in ("매출액", "영업이익", "당기순이익"):
                                matched_val = _parse_krw_amount(row0.get("thstrm_add_amount")) or _parse_krw_amount(
                                    row0.get("thstrm_amount")
                                )
                            else:
                                matched_val = _parse_krw_amount(row0.get("thstrm_amount"))
                            if matched_val is not None:
                                break
                    if matched_val is not None:
                        extracted_map[std_name] = matched_val
                        collected.append(
                            {
                                "stock_code": stock_code,
                                "bsns_year": yr,
                                "reprt_code": reprt_code,
                                "period_label": period_label,
                                "fs_div": fs_div,
                                "account_nm": std_name,
                                "amount_krw": matched_val,
                                "amount_display": _format_eok(matched_val),
                                "unit": "억원",
                            }
                        )

                # 파생 핵심 비율 계산 (영업이익률, 부채비율)
                if "매출액" in extracted_map and "영업이익" in extracted_map and extracted_map["매출액"]:
                    opm = (extracted_map["영업이익"] / extracted_map["매출액"]) * 100.0
                    collected.append(
                        {
                            "stock_code": stock_code,
                            "bsns_year": yr,
                            "reprt_code": reprt_code,
                            "period_label": period_label,
                            "fs_div": fs_div,
                            "account_nm": "영업이익률(%)",
                            "amount_krw": round(opm, 2),
                            "amount_display": f"{opm:.2f}%",
                            "unit": "%",
                        }
                    )
                if "부채총계" in extracted_map and "자본총계" in extracted_map and extracted_map["자본총계"]:
                    debt_ratio = (extracted_map["부채총계"] / extracted_map["자본총계"]) * 100.0
                    collected.append(
                        {
                            "stock_code": stock_code,
                            "bsns_year": yr,
                            "reprt_code": reprt_code,
                            "period_label": period_label,
                            "fs_div": fs_div,
                            "account_nm": "부채비율(%)",
                            "amount_krw": round(debt_ratio, 1),
                            "amount_display": f"{debt_ratio:.1f}%",
                            "unit": "%",
                        }
                    )

                if extracted_map:
                    found_years.add(yr)
                    break  # 해당 연도의 최신 보고서 확보 완료

        return collected

    def fetch_all_history_disclosures(
        self,
        stock_code: str,
        company_name: str,
        start_year: int = 1999,
    ) -> list[dict[str, Any]]:
        """
        Open DART 전체 기간(1999년~현재)의 공시를 3년 단위 구간으로 분할 조회해
        타임아웃·페이지 누락 없이 전체 DB를 구축합니다.
        """
        current_year = datetime.now(KST).year
        today_str = datetime.now(KST).strftime("%Y-%m-%d")
        all_items: list[dict[str, Any]] = []
        seen_rcept: set[str] = set()

        yr = start_year
        while yr <= current_year:
            end_yr = min(current_year, yr + 2)
            seg_start = f"{yr}-01-01"
            seg_end = today_str if end_yr == current_year else f"{end_yr}-12-31"
            try:
                seg_items = self.fetch_disclosures(
                    stock_code,
                    company_name,
                    start_date=seg_start,
                    end_date=seg_end,
                )
            except Exception:
                seg_items = []
            for item in seg_items:
                rno = item.get("rcept_no", "")
                if rno and rno not in seen_rcept:
                    seen_rcept.add(rno)
                    all_items.append(item)
            yr = end_yr + 1
        return all_items

    def sync_full_history(
        self,
        db: OTRDatabase,
        stock_code: str,
        company_name: str,
    ) -> DartSyncReport:
        """전체 기간(1999년~현재) 공시 및 최근 5개년 재무제표를 일괄 구축합니다."""
        if not self.api_key:
            return DartSyncReport(ok=False, message="DART_API_KEY가 설정되지 않았습니다.")
        try:
            items = self.fetch_all_history_disclosures(stock_code, company_name, start_year=1999)
            inserted = db.upsert_disclosures(items)
            fin_rows = self.fetch_financials(stock_code, years_count=5)
            fin_count = db.upsert_financials(fin_rows)
            db.set_setting("last_dart_sync", now_kst_str())
            db.set_setting(f"full_history_loaded_{stock_code}", "1")
            return DartSyncReport(
                ok=True,
                inserted_disclosures=inserted,
                total_fetched_disclosures=len(items),
                updated_financial_rows=fin_count,
                message=f"전체 기간 공시 구축 완료: 총 {len(items)}건 조회(신규 {inserted}건 반영), 재무 {fin_count}행",
            )
        except Exception as exc:
            return DartSyncReport(ok=False, message=f"전체 기간 공시 구축 실패: {exc}")

    def sync_incremental(
        self,
        db: OTRDatabase,
        stock_code: str,
        company_name: str,
        days: int = 14,
        include_financials: bool = False,
        summarizer_fn: Optional[Callable[[dict[str, Any]], str]] = None,
        max_summarize: int = 5,
    ) -> DartSyncReport:
        """최근 N일 치 신규 공시를 증분 수집하고 선택적으로 Flash 1줄 요약을 생성합니다."""
        start_dt = (datetime.now(KST) - timedelta(days=days)).strftime("%Y-%m-%d")
        try:
            items = self.fetch_disclosures(stock_code, company_name, start_date=start_dt)
            inserted = db.upsert_disclosures(items)

            fin_count = 0
            if include_financials:
                fin_rows = self.fetch_financials(stock_code, years_count=5)
                fin_count = db.upsert_financials(fin_rows)

            summarized = 0
            if summarizer_fn and items:
                for item in items[:max_summarize]:
                    existing_rows, _ = db.search_disclosures(stock_code, keyword=item["report_nm"], page=1, page_size=5)
                    target = next((r for r in existing_rows if r["rcept_no"] == item["rcept_no"]), None)
                    if target and not target.get("summary"):
                        try:
                            one_liner = summarizer_fn(item)
                            if one_liner:
                                db.update_disclosure_summary(item["rcept_no"], one_liner)
                                summarized += 1
                        except Exception:
                            break

            db.set_setting("last_dart_sync", now_kst_str())
            return DartSyncReport(
                ok=True,
                inserted_disclosures=inserted,
                total_fetched_disclosures=len(items),
                updated_financial_rows=fin_count,
                summarized_count=summarized,
                message=(
                    f"동기화 완료: 공시 조회 {len(items)}건(신규 {inserted}건)"
                    + (f", 재무 {fin_count}행 반영" if fin_count else "")
                    + (f", AI 요약 {summarized}건" if summarized else "")
                ),
            )
        except Exception as exc:
            return DartSyncReport(ok=False, message=f"DART 동기화 오류: {exc}")

    def bootstrap_if_empty(
        self,
        db: OTRDatabase,
        stock_code: str,
        company_name: str,
    ) -> DartSyncReport:
        """최초 실행 시 공개 캐시 로드 후 전체 기간(1999~현재) 공시 및 5개년 재무를 자동 구축합니다."""
        if db.count_disclosures(stock_code) == 0:
            load_public_dart_cache(db, stock_code)

        full_loaded = db.get_setting(f"full_history_loaded_{stock_code}", "") == "1"
        need_full = (not full_loaded) or (db.count_disclosures(stock_code) == 0)
        need_financials = db.count_financials(stock_code) == 0
        if not need_full and not need_financials:
            return DartSyncReport(ok=True, message="전체 기간 공시 및 재무 DB가 이미 준비되어 있습니다.")

        if not self.api_key:
            return DartSyncReport(
                ok=False,
                message="DART_API_KEY가 설정되지 않아 초기 공시·재무 구축을 건너뜁니다.",
            )

        try:
            inserted = 0
            fetched = 0
            fin_count = 0
            if need_full:
                items = self.fetch_all_history_disclosures(stock_code, company_name, start_year=1999)
                fetched = len(items)
                inserted = db.upsert_disclosures(items)
                db.set_setting(f"full_history_loaded_{stock_code}", "1")
            if need_financials:
                fin_rows = self.fetch_financials(stock_code, years_count=5)
                fin_count = db.upsert_financials(fin_rows)

            db.set_setting("last_dart_sync", now_kst_str())
            return DartSyncReport(
                ok=True,
                inserted_disclosures=inserted,
                total_fetched_disclosures=fetched,
                updated_financial_rows=fin_count,
                message=f"전체 기간 공시 DB 구축 완료: 총 {fetched}건(신규 {inserted}건), 재무 {fin_count}행",
            )
        except Exception as exc:
            return DartSyncReport(ok=False, message=f"초기 Auto-Bootstrap 실패: {exc}")
