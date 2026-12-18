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


_PUBLIC_CACHE_META_MEM: dict[tuple[str, int, str], dict[str, Any]] = {}


def load_public_dart_cache(db: OTRDatabase, stock_code: str, cache_path: Path = DART_PUBLIC_CACHE_PATH) -> int:
    """GitHub Actions가 생성한 공개 DART 캐시 파일이 있으면 SQLite에 단일 트랜잭션으로 고속 병합합니다."""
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
    note_rows = data.get("disclosure_notes", [])
    if note_rows:
        if hasattr(db, "upsert_disclosure_notes_bulk"):
            db.upsert_disclosure_notes_bulk(stock_code, note_rows)
        else:
            grouped_notes: dict[str, list[dict[str, Any]]] = {}
            for nr in note_rows:
                rno = str(nr.get("rcept_no", "")).strip()
                if rno:
                    grouped_notes.setdefault(rno, []).append(nr)
            for rno, items_n in grouped_notes.items():
                db.upsert_disclosure_notes(
                    rcept_no=rno,
                    stock_code=stock_code,
                    report_nm=str(items_n[0].get("report_nm", "")),
                    rcept_dt=str(items_n[0].get("rcept_dt", "")),
                    sections=[(str(x.get("section_title", "")), str(x.get("content", ""))) for x in items_n],
                )
    if data.get("synced_at"):
        db.set_setting("last_dart_sync", str(data["synced_at"]))
        db.set_setting("last_public_cache_synced_at", str(data["synced_at"]))
    if data.get("full_history_loaded"):
        db.set_setting(f"full_history_loaded_{stock_code}", "1")
    return inserted


def get_public_dart_cache_meta(stock_code: str, cache_path: Path = DART_PUBLIC_CACHE_PATH) -> dict[str, Any]:
    """공개 DART 캐시 파일의 동기화 시각 및 건수 메타데이터를 mtime 기반 메모리 캐시로 즉시 반환합니다."""
    if not cache_path.exists():
        return {}
    try:
        mtime_ns = cache_path.stat().st_mtime_ns
        mem_key = (str(cache_path), mtime_ns, stock_code)
        cached = _PUBLIC_CACHE_META_MEM.get(mem_key)
        if cached is not None:
            return cached
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("stock_code") != stock_code:
            return {}
        meta = {
            "synced_at": str(data.get("synced_at", "")),
            "disclosures_count": len(data.get("disclosures", [])),
            "notes_count": len(data.get("disclosure_notes", [])),
            "financials_count": len(data.get("financials", [])),
        }
        _PUBLIC_CACHE_META_MEM.clear()
        _PUBLIC_CACHE_META_MEM[mem_key] = meta
        return meta
    except Exception:
        return {}


def save_public_dart_cache(db: OTRDatabase, stock_code: str, cache_path: Path = DART_PUBLIC_CACHE_PATH) -> None:
    """공개 공시·재무·사업보고서 본문/주석·공개 기사 헤드라인만 JSON 캐시로 저장합니다."""
    disclosures = db.get_all_disclosures_for_admin_export(stock_code)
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
    # 최근 사업보고서·반기·분기보고서 본문/주석 및 전체 기간 단일판매·공급계약체결·소송 본문을 공개 캐시에 포함
    notes_rows = db.get_disclosure_notes_for_cache(stock_code, limit=650)
    payload = {
        "stock_code": stock_code,
        "company_name": company_name,
        "synced_at": now_kst_str(),
        "full_history_loaded": db.get_setting(f"full_history_loaded_{stock_code}", "") == "1",
        "disclosures": normalized_disclosures,
        "financials": financials,
        "media_articles": media_articles,
        "disclosure_notes": notes_rows,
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

    def document_all(self, rcept_no: str) -> list[str]:
        """ZIP 내 모든 XML 문서(본문 + 연결/별도 재무제표 주석 + 감사보고서)를 빠짐없이 추출합니다."""
        resp = requests.get(
            "https://opendart.fss.or.kr/api/document.xml",
            params={"crtfc_key": self.api_key, "rcept_no": str(rcept_no).strip()},
            timeout=45,
        )
        resp.raise_for_status()
        if not resp.content.startswith(b"PK"):
            return []
        texts: list[str] = []
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            for name in sorted(zf.namelist()):
                raw = zf.read(name)
                decoded = ""
                for enc in ("utf-8", "euc-kr", "cp949"):
                    try:
                        decoded = raw.decode(enc)
                        break
                    except UnicodeDecodeError:
                        continue
                if not decoded:
                    decoded = raw.decode("utf-8", errors="ignore")
                if decoded.strip():
                    texts.append(decoded)
        return texts

    def document(self, rcept_no: str) -> str:
        docs = self.document_all(rcept_no)
        return "\n\n".join(docs) if docs else ""


def _strip_xml_to_plain(raw_xml: str) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_xml, flags=re.S | re.I)
    text = re.sub(r"</(p|div|tr|li|h[1-6]|title|section)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;|&#160;", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# 사업보고서·반기·분기보고서 주석(Notes) 핵심 섹션 추출 키워드
_PERIODIC_NOTE_TOPICS: list[tuple[str, list[str]]] = [
    ("주석: 우발부채·약정사항·PF·책임준공", ["우발부채", "우발채무", "약정사항", "책임준공", "지급보증", "채무보증", "자금보충", "PF"]),
    ("주석: 차입금·사채·유동성위험", ["단기차입금", "장기차입금", "사채", "유동성위험", "만기분석", "금융부채"]),
    ("주석: 건설계약·미청구공사·수주잔고", ["미청구공사", "초과청구공사", "건설계약", "진행기준", "수주상황", "수주잔고"]),
    ("주석: 매출채권·대손충당금·원가", ["대손충당금", "매출채권", "공사미수금", "매출원가", "충당부채"]),
    ("주석: 특수관계자 거래", ["특수관계자", "지배기업", "관계기업", "내부거래"]),
    ("주석: 소송·분쟁·하자보수", ["계류중인 소송", "소송사건", "하자보수충당부채", "중요한 소송"]),
    ("주석: 영업부문별 실적·포트폴리오", ["부문별", "영업부문", "주택", "건축", "토목", "플랜트", "하이테크"]),
]


def _best_heading_window(full_plain: str, marker: str, signal_words: tuple[str, ...], win_len: int) -> Optional[int]:
    """목차·본문 중복 출현 헤더 중 뒤따르는 구간에 실제 데이터(신호어·숫자)가 가장 많은 위치를 선택합니다."""
    best_pos: Optional[int] = None
    best_score = 0.0
    start = 0
    while True:
        pos = full_plain.find(marker, start)
        if pos == -1:
            break
        start = pos + len(marker)
        win = full_plain[pos : pos + win_len]
        score = sum(win.count(w) for w in signal_words) * 3.0
        score += len(re.findall(r"\d{2,}", win)) * 0.15
        if score > best_score:
            best_score = score
            best_pos = pos
    return best_pos if best_score > 0 else None


_HEADCOUNT_MARKERS = (
    "직원 등 현황",
    "직원의 현황",
    "직원 현황",
    "임원 및 직원 등에 관한 사항",
    "임원 및 직원의 현황",
    "종업원 현황",
)


def _extract_headcount_sections(full_plain: str) -> list[tuple[str, str]]:
    """
    정기보고서에서 사업부문·사업본부별 직원수(예: 하이테크사업본부 543명) 표를 강건하게 추출합니다.
    1) '직원 현황' 계열 헤더 중 직원수·성별·근속연수 신호어와 숫자가 가장 많은 구간 선택
    2) '건축/공공/하이테크 사업본부 + 숫자' 형태가 등장하는 모든 구간 보강
    """
    results: list[tuple[str, str]] = []
    signal = ("직원수", "정규직", "계약직", "평균 근속", "근속연수", "연간급여", "합 계", "합계", "사업부문", "사업본부", "성별", "남", "여")

    scored: list[tuple[float, int]] = []
    for mk in _HEADCOUNT_MARKERS:
        s = 0
        while True:
            pos = full_plain.find(mk, s)
            if pos == -1:
                break
            s = pos + len(mk)
            win = full_plain[pos : pos + 3500]
            sc = sum(win.count(w) for w in signal) * 2.0 + len(re.findall(r"\d{2,}", win)) * 0.2
            scored.append((sc, pos))
    scored.sort(reverse=True)
    picked: list[int] = []
    for sc, pos in scored:
        if sc < 8:
            break
        if any(abs(pos - p) < 4500 for p in picked):
            continue
        picked.append(pos)
        if len(picked) >= 2:
            break
    for pos in sorted(picked):
        txt = full_plain[max(0, pos - 100) : pos + 6500].strip()
        if txt:
            results.append(("본문: 임원 및 직원의 현황", txt))

    # 사업본부명 + 인원 숫자 패턴(조직 인력 현황) 보강
    bu_re = re.compile(r"(?:건축|공공|하이테크|상사|ECO|주택)\s*사업\s*본부[^\d]{0,60}(\d{2,4})")
    seen_pos: list[int] = []
    for m in bu_re.finditer(full_plain):
        if any(abs(m.start() - p) < 3000 for p in seen_pos):
            continue
        seen_pos.append(m.start())
        if len(seen_pos) >= 3:
            break
    for i, pos in enumerate(seen_pos):
        txt = full_plain[max(0, pos - 400) : pos + 2600].strip()
        results.append((f"본문: 사업본부별 인원·조직 #{i + 1}", txt))
    return results


def extract_report_note_sections(xml_texts: list[str], report_nm: str) -> list[tuple[str, str]]:
    """
    사업보고서·반기·분기보고서의 전체 XML(본문 + 연결/별도 재무제표 주석)에서
    주석 원문과 핵심 재무·리스크 섹션을 구조화해 추출합니다.
    """
    full_plain = "\n\n".join(_strip_xml_to_plain(x) for x in xml_texts if x)
    if not full_plain:
        return []

    is_periodic = any(k in report_nm for k in ("사업보고서", "반기보고서", "분기보고서"))
    if not is_periodic:
        # 불필요한 연속 빈 줄 정리 (단일판매·공급계약체결·소송 원문을 깔끔하고 가볍게 보관)
        compact_lines = [re.sub(r"\s+", " ", ln).strip() for ln in full_plain.splitlines()]
        compact_plain = "\n".join(ln for ln in compact_lines if ln)
        from retriever import extract_filing_identity_meta

        meta = extract_filing_identity_meta(compact_plain, report_nm)
        if any(k in report_nm for k in ("단일판매", "공급계약")) and meta.get("contract_name"):
            sec_lbl = f"계약 원문 | {meta['contract_name'][:60]}"
        elif any(k in report_nm for k in ("소송", "판결")) and meta.get("case_id"):
            sec_lbl = f"소송 원문 | {meta['case_id'][:60]}"
        else:
            sec_lbl = "공시 원문 전체"
        return [(sec_lbl, compact_plain[:10_000])]

    sections: list[tuple[str, str]] = []

    # 1) '연결재무제표 주석' 또는 '재무제표 주석' 시작 지점 탐색
    note_start_idx = -1
    for marker in ("연결재무제표 주석", "연결재무제표에 대한 주석", "재무제표 주석", "재무제표에 대한 주석"):
        pos = full_plain.find(marker)
        if pos != -1:
            note_start_idx = pos
            break

    # 1-A) 사업보고서 앞부분 핵심 본문(I. 회사의 개요, II. 사업의 내용, IV. 이사의 경영진단)도 누락 없이 저장
    biz_start = -1
    for marker in ("II. 사업의 내용", "Ⅱ. 사업의 내용", "2. 사업의 내용", "사업의 내용"):
        pos = full_plain.find(marker)
        if pos != -1 and (note_start_idx == -1 or pos < note_start_idx):
            biz_start = pos
            break
    if biz_start != -1:
        biz_end = note_start_idx if (note_start_idx != -1 and note_start_idx > biz_start) else min(len(full_plain), biz_start + 48_000)
        biz_zone = full_plain[biz_start:biz_end]
        for idx_b in range(6):
            b_start = idx_b * 6500
            if b_start >= len(biz_zone):
                break
            b_txt = biz_zone[b_start : b_start + 6500].strip()
            if b_txt:
                sections.append((f"본문: 사업의 내용·현황 #{idx_b + 1}", b_txt))

    mda_start = -1
    for marker in ("이사의 경영진단 및 분석의견", "경영진단 및 분석의견"):
        pos = full_plain.find(marker)
        if pos != -1:
            mda_start = pos
            break
    if mda_start != -1:
        mda_txt = full_plain[mda_start : mda_start + 9000].strip()
        if mda_txt:
            sections.append(("본문: 이사의 경영진단 및 분석의견", mda_txt))

    # 1-B) 연구개발활동 및 임원·직원 현황(사업본부별 인원수 등)도 누락 없이 추출
    #      (재무제표 주석 구간 25청크(20만자) 밖에 위치한 '임원 및 직원 등에 관한 사항'이 통째로 누락되던 문제 해결)
    sections.extend(_extract_headcount_sections(full_plain))
    rnd_pos = -1
    for mk in ("연구개발활동", "연구개발 실적", "연구개발현황"):
        cand_pos = _best_heading_window(full_plain, mk, ("연구개발", "개발기간", "연구과제", "연구결과", "기술"), 7000)
        if cand_pos is not None:
            rnd_pos = cand_pos
            break
    if rnd_pos != -1 and rnd_pos is not None:
        rnd_txt = full_plain[max(0, rnd_pos - 120) : rnd_pos + 7000].strip()
        if rnd_txt:
            sections.append(("본문: 연구개발활동", rnd_txt))

    note_zone = full_plain[note_start_idx:] if note_start_idx != -1 else full_plain

    # 2) 핵심 주석 주제별 심층 구간 추출 (주석 영역 우선, 없으면 본문 포함)
    for sec_title, kws in _PERIODIC_NOTE_TOPICS:
        snippets: list[str] = []
        used_spans: list[tuple[int, int]] = []
        for kw in kws:
            search_pos = 0
            found_for_kw = 0
            while found_for_kw < 2 and len(snippets) < 4:
                idx = note_zone.lower().find(kw.lower(), search_pos)
                if idx == -1:
                    break
                start = max(0, idx - 350)
                end = min(len(note_zone), idx + 1450)
                search_pos = end
                if any(not (end <= s or start >= e) for s, e in used_spans):
                    continue
                used_spans.append((start, end))
                snippets.append(note_zone[start:end].strip())
                found_for_kw += 1
        if snippets:
            combined = "\n...\n".join(snippets)[:5500]
            sections.append((sec_title, combined))

    # 3) 연결·별도 재무제표 주석 전문 전체 순차 청크(최대 25개 x 8,000자 = 200,000자) 저장
    chunk_size = 8000
    max_chunks = 25
    for idx_c in range(max_chunks):
        c_start = idx_c * chunk_size
        if c_start >= len(note_zone):
            break
        chunk_txt = note_zone[c_start : c_start + chunk_size].strip()
        if chunk_txt:
            sections.append((f"재무제표 주석 전문 #{idx_c + 1}", chunk_txt))

    # 4) 주석 구간 25청크(20만자)를 넘는 보고서 후반부(임원·직원, 계열회사, 기타 투자판단 사항 등)도 최대 6청크 추가 보존
    tail_start = max_chunks * chunk_size
    for idx_t in range(6):
        t_start = tail_start + idx_t * chunk_size
        if t_start >= len(note_zone):
            break
        tail_txt = note_zone[t_start : t_start + chunk_size].strip()
        if tail_txt:
            sections.append((f"본문: 보고서 후반부 #{idx_t + 1}", tail_txt))

    return sections


class DartClient:
    """OpenDartReader 래퍼 (미설치·버전 불일치 시 공식 Open DART REST API 자동 폴백)."""

    def __init__(self, api_key: Optional[str]):
        self.api_key = (api_key or "").strip()
        self._dart = None

    def _get_reader(self):
        if not self.api_key:
            raise ValueError("DART_API_KEY가 설정되지 않았습니다.")
        if self._dart is None:
            self._dart = _DirectOpenDartReader(self.api_key)
        return self._dart

    def _fetch_raw_xml_docs(self, rcept_no: str) -> list[str]:
        if not self.api_key or not rcept_no:
            return []
        try:
            direct = _DirectOpenDartReader(self.api_key)
            return direct.document_all(rcept_no)
        except Exception:
            try:
                dart = self._get_reader()
                doc_all_fn = getattr(dart, "document_all", None)
                if callable(doc_all_fn):
                    res = doc_all_fn(rcept_no)
                    return res if isinstance(res, list) else ([res] if res else [])
                one = dart.document(rcept_no)
                return [one] if one else []
            except Exception:
                return []

    def sync_periodic_notes(
        self,
        db: OTRDatabase,
        stock_code: str,
        max_reports: int = 6,
    ) -> int:
        """
        최근 사업보고서·반기·분기보고서(사업의 내용 + 재무제표 주석 전체) 및 핵심 수주 공시의 원문을
        Open DART에서 수집해 disclosure_notes 테이블에 저장합니다.
        """
        if not self.api_key:
            return 0

        # 1) 정기공시(사업보고서·반기보고서·분기보고서)를 별도 직접 조회해 최근 3개년 사업보고서가 누락되지 않도록 보장
        periodic_rows, _ = db.search_disclosures(
            stock_code=stock_code,
            pblntf_ty="정기공시",
            page=1,
            page_size=20,
        )
        # 연간 사업보고서(최우선) + 최신 반기/분기보고서 순으로 중복 제거 정렬
        annual_reports = [d for d in periodic_rows if "사업보고서" in d["report_nm"]][:4]
        other_periodic = [
            d for d in periodic_rows
            if any(k in d["report_nm"] for k in ("반기보고서", "분기보고서"))
        ][:4]

        recent_watch, _ = db.search_disclosures(
            stock_code=stock_code,
            only_watch=True,
            page=1,
            page_size=15,
        )
        key_contracts = [
            d for d in recent_watch
            if any(k in d["report_nm"] for k in ("단일판매", "공급계약", "채무보증"))
        ][:4]

        prioritized: list[dict[str, Any]] = []
        seen_rnos: set[str] = set()
        for d in annual_reports + other_periodic + key_contracts:
            rno = d["rcept_no"]
            if rno not in seen_rnos:
                seen_rnos.add(rno)
                prioritized.append(d)

        saved_sections_total = 0
        processed_reports = 0
        for d in prioritized:
            if processed_reports >= max_reports:
                break
            rno = d["rcept_no"]
            is_periodic = any(k in d["report_nm"] for k in ("사업보고서", "반기보고서", "분기보고서"))
            existing_notes = db.get_disclosure_notes_by_rcept(rno)
            if existing_notes:
                # 정기보고서가 구버전(본문 섹션 미포함)으로만 저장돼 있으면 최신 전체 파서로 1회 보강
                has_body = any(str(n.get("section_title", "")).startswith("본문:") for n in existing_notes)
                if (not is_periodic) or has_body:
                    continue
            xml_docs = self._fetch_raw_xml_docs(rno)
            if not xml_docs:
                continue
            sections = extract_report_note_sections(xml_docs, d["report_nm"])
            saved = db.upsert_disclosure_notes(
                rcept_no=rno,
                stock_code=stock_code,
                report_nm=d["report_nm"],
                rcept_dt=d["rcept_dt"],
                sections=sections,
            )
            saved_sections_total += saved
            processed_reports += 1
        return saved_sections_total

    def sync_all_contract_and_lawsuit_notes(
        self,
        db: OTRDatabase,
        stock_code: str,
        max_batch: int = 260,
        time_budget_sec: float = 240.0,
    ) -> tuple[int, int]:
        """
        전체 기간(1999~현재) 단일판매·공급계약체결 및 소송·판결 공시의 본문 전체를
        Open DART에서 증분 수집합니다. (이미 저장된 접수번호는 건너뛰어 재실행 시 초고속 동작)
        반환: (이번에 신규 저장된 건수, 아직 미수집 잔여 건수)
        """
        import time as _time

        if not self.api_key:
            return 0, 0
        targets = db.get_contract_and_lawsuit_disclosures(stock_code)
        missing: list[dict[str, Any]] = []
        for d in targets:
            rno = d["rcept_no"]
            existing = db.get_disclosure_notes_by_rcept(rno)
            if existing:
                # 구버전 라벨("공시 원문 전체")만 있고 계약명/사건명 라벨이 없는 극소수 최신건은 그대로 유지 가능
                continue
            missing.append(d)

        if not missing:
            return 0, 0

        started = _time.monotonic()
        saved_count = 0
        for idx, d in enumerate(missing):
            if idx >= max_batch:
                break
            if (_time.monotonic() - started) >= time_budget_sec:
                break
            rno = d["rcept_no"]
            xml_docs = self._fetch_raw_xml_docs(rno)
            if not xml_docs:
                continue
            sections = extract_report_note_sections(xml_docs, d["report_nm"])
            if sections:
                db.upsert_disclosure_notes(
                    rcept_no=rno,
                    stock_code=stock_code,
                    report_nm=d["report_nm"],
                    rcept_dt=d["rcept_dt"],
                    sections=sections,
                )
                saved_count += 1

        remaining = max(0, len(missing) - saved_count)
        return saved_count, remaining

    def fetch_disclosure_excerpt(
        self,
        rcept_no: str,
        report_nm: str = "",
        max_chars: int = 9000,
        db: Optional[OTRDatabase] = None,
    ) -> str:
        """
        공시 원문(사업보고서 주석 포함, 단일판매공급계약체결 등)을 가져와
        토큰 절감을 위해 핵심 구간 중심으로 압축 발췌합니다.
        """
        if db is not None:
            saved_notes = db.get_disclosure_notes_by_rcept(rcept_no)
            if saved_notes:
                parts = [f"[{n['section_title']}]\n{n['content'][:1600]}" for n in saved_notes[:6]]
                joined = "\n\n".join(parts)
                if joined.strip():
                    return joined[:max_chars]

        xml_docs = self._fetch_raw_xml_docs(rcept_no)
        if not xml_docs:
            return ""
        sections = extract_report_note_sections(xml_docs, report_nm)
        if sections:
            parts = [f"[{title}]\n{body[:1800]}" for title, body in sections[:6]]
            return "\n\n".join(parts)[:max_chars]
        return _strip_xml_to_plain("\n".join(xml_docs))[:max_chars]

    def fetch_periodic_extra_sections(
        self,
        rcept_no: str,
        report_nm: str,
        target_titles: tuple[str, ...] = ("본문: 임원 및 직원의 현황", "본문: 사업본부별 인원·조직", "본문: 연구개발활동"),
    ) -> list[tuple[str, str]]:
        """정기보고서 XML에서 임원·직원 현황·사업본부별 인원·연구개발활동·보고서 후반부 등 캐시 누락 섹션만 추출합니다."""
        if not self.api_key or not rcept_no:
            return []
        xml_docs = self._fetch_raw_xml_docs(rcept_no)
        if not xml_docs:
            return []
        all_secs = extract_report_note_sections(xml_docs, report_nm)
        prefixes = tuple(target_titles)
        return [
            (t, b)
            for t, b in all_secs
            if b.strip() and (t in prefixes or any(t.startswith(p.split(" #")[0]) for p in prefixes))
        ]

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
            notes_cnt = self.sync_periodic_notes(db, stock_code, max_reports=8)
            db.set_setting("last_dart_sync", now_kst_str())
            db.set_setting(f"full_history_loaded_{stock_code}", "1")
            return DartSyncReport(
                ok=True,
                inserted_disclosures=inserted,
                total_fetched_disclosures=len(items),
                updated_financial_rows=fin_count,
                message=(
                    f"전체 기간 공시 구축 완료: 총 {len(items)}건 조회(신규 {inserted}건 반영), "
                    f"재무 {fin_count}행, 사업보고서 주석·원문 {notes_cnt}섹션 저장"
                ),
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

            notes_cnt = self.sync_periodic_notes(db, stock_code, max_reports=6)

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
                    + (f", 사업보고서 주석·원문 {notes_cnt}섹션 저장" if notes_cnt else "")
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
        """
        최초 실행 시 공개 캐시(data/dart_public_cache.json)를 0.1초 만에 즉시 로드합니다.
        캐시에도 데이터가 전혀 없을 때만 Open DART 실시간 수집을 수행해 접속 지연을 방지합니다.
        """
        if db.count_disclosures(stock_code) == 0 or db.count_financials(stock_code) == 0:
            load_public_dart_cache(db, stock_code)

        need_disclosures = db.count_disclosures(stock_code) == 0
        need_financials = db.count_financials(stock_code) == 0
        if not need_disclosures and not need_financials:
            return DartSyncReport(ok=True, message="공시 및 재무 캐시 로드 완료")

        if not self.api_key:
            return DartSyncReport(
                ok=False,
                message="DART_API_KEY가 설정되지 않아 초기 공시·재무 구축을 건너뜁니다.",
            )

        try:
            inserted = 0
            fetched = 0
            fin_count = 0
            if need_disclosures:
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
                message=f"초기 공시 DB 구축 완료: 총 {fetched}건(신규 {inserted}건), 재무 {fin_count}행",
            )
        except Exception as exc:
            return DartSyncReport(ok=False, message=f"초기 Auto-Bootstrap 실패: {exc}")
