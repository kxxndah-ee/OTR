"""
OTR (On The Record) 토큰 절감 선별 조회 및 중복 질의 사전 매칭 모듈.

1. [0단계 — 무료 로컬 매칭]: AI 호출 전 답변 아카이브에서 키워드가 겹치는 기존 답변 상위 3건 즉시 추출
2. [1단계 — Flash 분석 / 로컬 폴백]: 질의에서 검색 키워드·연도·분기·공시유형·리스크 민감도를 JSON으로 추출
3. [2단계 — Python/SQLite 선별 조회]: DB 전체를 절대 넘기지 않고 관련 공시 상위 5건 + 해당 기간 재무 +
   일치하는 아카이브·참고자료 스니펫만 압축 구성 + 30,000토큰 초과 사전 경고
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable

from config import MAX_INPUT_TOKEN_WARNING
from cost_tracker import estimate_tokens
from database import KST, OTRDatabase
from security import CryptoManager

# 한국어 조사/불용어 경량 필터
_STOPWORDS = {
    "기자",
    "질의",
    "문의",
    "관련",
    "대해",
    "대한",
    "입장",
    "코멘트",
    "확인",
    "부탁",
    "드립니다",
    "있나요",
    "있는지",
    "어떻게",
    "무엇",
    "최근",
    "현재",
    "기준",
    "회사",
    "당사",
    "기업",
    "기사",
    "내용",
    "설명",
    "요청",
    "가능",
    "여부",
}

_PARTICLE_SUFFIX_RE = re.compile(
    r"(은|는|이|가|을|를|의|에|에서|로|으로|와|과|도|만|까지|부터|에게|한테|처럼|보다|라고|이나|나)$"
)


def tokenize_korean_query(text: str) -> list[str]:
    """질의문에서 검색용 핵심 키워드 토큰을 추출합니다."""
    if not text:
        return []
    raw_tokens = re.findall(r"[가-힣A-Za-z0-9]{2,}", text)
    results: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        low = tok.lower()
        stripped = _PARTICLE_SUFFIX_RE.sub("", low)
        cand = stripped if len(stripped) >= 2 else low
        if cand in _STOPWORDS or len(cand) < 2:
            continue
        if cand not in seen:
            seen.add(cand)
            results.append(cand)
    return results


@dataclass
class ArchiveMatch:
    item: dict[str, Any]
    score: float
    matched_keywords: list[str]


def match_similar_archives(
    query: str,
    decrypted_archives: list[dict[str, Any]],
    *,
    issue_tag: str = "",
    top_k: int = 3,
) -> list[ArchiveMatch]:
    """
    AI API를 호출하기 전에 답변 아카이브에서 키워드가 겹치는 기존 답변 상위 3건을 찾습니다.
    (토큰 0 소모, 인증 세션 메모리 내 연산)
    """
    tokens = tokenize_korean_query(query)
    if not tokens and not issue_tag:
        return []

    matches: list[ArchiveMatch] = []
    for item in decrypted_archives:
        q_text = item.get("query", "").lower()
        body_text = " ".join(
            [
                item.get("basic_comment", ""),
                item.get("short_comment", ""),
                item.get("risk_comment", ""),
                item.get("memo", ""),
            ]
        ).lower()

        score = 0.0
        hit_kws: list[str] = []
        for tok in tokens:
            if tok in q_text:
                score += 3.5
                hit_kws.append(tok)
            elif tok in body_text:
                score += 1.5
                hit_kws.append(tok)

        if not hit_kws:
            continue

        if issue_tag and item.get("issue_tag") == issue_tag:
            score += 2.0
        if item.get("status") == "팀 공식 확정":
            score += 1.5
        if item.get("is_pinned"):
            score += 1.0

        matches.append(ArchiveMatch(item=item, score=round(score, 2), matched_keywords=hit_kws[:6]))

    matches.sort(key=lambda m: (m.score, m.item.get("updated_at", "")), reverse=True)
    return matches[:top_k]


@dataclass
class QueryAnalysis:
    keywords: list[str]
    years: list[str]
    quarters: list[str]
    disclosure_types: list[str]
    risk_sensitivity: str  # "낮음" | "보통" | "높음"
    intent_summary: str
    source: str = "local"  # "flash" | "local"


def local_analyze_query(query: str, issue_tag: str, tone: str) -> QueryAnalysis:
    """Flash API 미호출 시(미리보기 등) 사용하는 로컬 휴리스틱 질의 분석기."""
    keywords = tokenize_korean_query(query)[:8]
    if issue_tag and issue_tag != "기타":
        for part in re.split(r"[·/\s]+", issue_tag):
            if len(part) >= 2 and part.lower() not in keywords:
                keywords.append(part.lower())

    years = sorted(set(re.findall(r"(20[1-3][0-9])", query)), reverse=True)
    quarters = sorted(set(re.findall(r"([1-4]분기|반기|연간|상반기|하반기)", query)))

    high_risk_words = ("pf", "우발", "소송", "부실", "적자", "유동성", "사고", "하자", "제재", "압수", "부채", "워크아웃", "신용등급", "철수", "탈주택", "민원", "사건")
    is_neg = tone in ("부정", "비판·우려")
    risk = "높음" if (is_neg or any(w in query.lower() for w in high_risk_words)) else ("보통" if tone == "중립" else "낮음")

    return QueryAnalysis(
        keywords=keywords,
        years=years,
        quarters=quarters,
        disclosure_types=[],
        risk_sensitivity=risk,
        intent_summary=query.strip()[:120],
        source="local",
    )


@dataclass
class RetrievedContextBundle:
    analysis: QueryAnalysis
    disclosures: list[dict[str, Any]] = field(default_factory=list)
    disclosure_notes: list[dict[str, Any]] = field(default_factory=list)
    contract_matches: list[dict[str, Any]] = field(default_factory=list)
    numeric_evidence: list[dict[str, Any]] = field(default_factory=list)
    financials: list[dict[str, Any]] = field(default_factory=list)
    archive_snippets: list[dict[str, Any]] = field(default_factory=list)
    reference_snippets: list[dict[str, Any]] = field(default_factory=list)
    formatted_context: str = ""
    estimated_input_tokens: int = 0
    exceeds_token_warning: bool = False
    compact_mode: bool = False


def _try_valid_iso_date(year: int, month: int, day: int) -> str:
    if not (1995 <= year <= 2035 and 1 <= month <= 12 and 1 <= day <= 31):
        return ""
    try:
        return datetime(year, month, day).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _parse_date_from_title_or_filename(text: str) -> str:
    """제목·파일명에서 YYYY-MM-DD, YYYYMMDD, YYMMDD, YYYY년 M월 D일 형식의 배포·기준일을 추출합니다."""
    if not text:
        return ""
    s = str(text)

    # 1) YYYY[-._/]MM[-._/]DD (명시적 구분자 필수)
    m = re.search(r"(?<!\d)((?:199|20[0-3])\d)[\-\._/]([01]?\d)[\-\._/]([0-3]?\d)(?!\d)", s)
    if m:
        iso = _try_valid_iso_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if iso:
            return iso

    # 2) YYYY년 M월 D일
    m = re.search(r"((?:199|20[0-3])\d)\s*년\s*([01]?\d)\s*월\s*([0-3]?\d)\s*일", s)
    if m:
        iso = _try_valid_iso_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if iso:
            return iso

    # 3) 8자리 YYYYMMDD (예: 20221117_[보도자료])
    for m8 in re.finditer(r"(?<!\d)((?:199|20[0-3])\d)(\d{2})(\d{2})(?!\d)", s):
        iso = _try_valid_iso_date(int(m8.group(1)), int(m8.group(2)), int(m8.group(3)))
        if iso:
            return iso

    # 4) 6자리 YYMMDD (예: 220629_[보도자료], 220531_...)
    for m6 in re.finditer(r"(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)", s):
        yy, mm, dd = int(m6.group(1)), int(m6.group(2)), int(m6.group(3))
        year = (1900 + yy) if yy >= 95 else (2000 + yy)
        iso = _try_valid_iso_date(year, mm, dd)
        if iso:
            return iso

    return ""


def _parse_explicit_release_date_from_content(content: str) -> str:
    """문서 본문 상단의 명시적 배포일자(보도요청·배포일·배포일시·발표일·보도일 등)를 최우선 추출합니다."""
    if not content:
        return ""
    head = str(content)[:1000]
    label_re = re.compile(r"(보도요청|배포일시|배포일자|배포일|배포|발표일|보도일|작성일|기준일)")
    for lm in label_re.finditer(head):
        window = head[lm.start() : lm.start() + 90]
        m_kr = re.search(r"((?:199|20[0-3])\d)\s*년\s*([01]?\d)\s*월\s*([0-3]?\d)\s*일", window)
        if m_kr:
            iso = _try_valid_iso_date(int(m_kr.group(1)), int(m_kr.group(2)), int(m_kr.group(3)))
            if iso:
                return iso
        m_sep = re.search(r"(?<!\d)((?:199|20[0-3])\d)[\-\./]\s*([01]?\d)[\-\./]\s*([0-3]?\d)(?!\d)", window)
        if m_sep:
            iso = _try_valid_iso_date(int(m_sep.group(1)), int(m_sep.group(2)), int(m_sep.group(3)))
            if iso:
                return iso
    return ""


def _parse_fallback_date_from_content_header(content: str) -> str:
    """명시적 배포 라벨과 파일명 날짜가 모두 없을 때 본문 최상단 600자에서 최초 유효 날짜를 추출합니다."""
    if not content:
        return ""
    top600 = str(content)[:600]
    m_kr2 = re.search(r"((?:199|20[0-3])\d)\s*년\s*([01]?\d)\s*월\s*([0-3]?\d)\s*일", top600)
    if m_kr2:
        iso = _try_valid_iso_date(int(m_kr2.group(1)), int(m_kr2.group(2)), int(m_kr2.group(3)))
        if iso:
            return iso
    m_sep2 = re.search(r"(?<!\d)((?:199|20[0-3])\d)[\-\./]([01]?\d)[\-\./]([0-3]?\d)(?!\d)", top600)
    if m_sep2:
        iso = _try_valid_iso_date(int(m_sep2.group(1)), int(m_sep2.group(2)), int(m_sep2.group(3)))
        if iso:
            return iso
    return ""


def extract_document_release_date(title: str, filename: str = "", content: str = "") -> str:
    """
    업로드 자료의 실제 배포·기준일(YYYY-MM-DD)을 아래 우선순위로 자동 판별합니다.
    1순위: 본문 상단의 명시적 배포일자 (파일명 날짜와 상이할 경우 본문 배포일자를 최우선 채택)
    2순위: 제목·파일명에 표기된 날짜
    3순위: 본문 최상단 일반 날짜 폴백
    """
    explicit_body_dt = _parse_explicit_release_date_from_content(content)
    if explicit_body_dt:
        return explicit_body_dt
    for cand in (title, filename):
        found = _parse_date_from_title_or_filename(cand)
        if found:
            return found
    return _parse_fallback_date_from_content_header(content)


# 국내 주요 언론사·자본시장·건설전문 매체 표준 매핑 (별칭 -> 공식 매체명)
_KNOWN_MEDIA_ALIASES: list[tuple[str, str]] = [
    ("한국경제TV", "한국경제TV"),
    ("한국경제신문", "한국경제"),
    ("한국경제", "한국경제"),
    ("한경닷컴", "한국경제"),
    ("한경비즈니스", "한경비즈니스"),
    ("한경", "한국경제"),
    ("매일경제신문", "매일경제"),
    ("매일경제", "매일경제"),
    ("매경이코노미", "매경이코노미"),
    ("매경", "매일경제"),
    ("더벨", "더벨"),
    ("thebell", "더벨"),
    ("딜사이트", "딜사이트"),
    ("dealsite", "딜사이트"),
    ("서울경제", "서울경제"),
    ("서경", "서울경제"),
    ("머니투데이", "머니투데이"),
    ("머투", "머니투데이"),
    ("머니S", "머니S"),
    ("이데일리", "이데일리"),
    ("파이낸셜뉴스", "파이낸셜뉴스"),
    ("아시아경제", "아시아경제"),
    ("헤럴드경제", "헤럴드경제"),
    ("조선비즈", "조선비즈"),
    ("조선일보", "조선일보"),
    ("중앙일보", "중앙일보"),
    ("동아일보", "동아일보"),
    ("한겨레", "한겨레"),
    ("경향신문", "경향신문"),
    ("국민일보", "국민일보"),
    ("세계일보", "세계일보"),
    ("문화일보", "문화일보"),
    ("한국일보", "한국일보"),
    ("연합인포맥스", "연합인포맥스"),
    ("연합뉴스TV", "연합뉴스TV"),
    ("연합뉴스", "연합뉴스"),
    ("뉴시스", "뉴시스"),
    ("뉴스1", "뉴스1"),
    ("뉴스핌", "뉴스핌"),
    ("이투데이", "이투데이"),
    ("비즈워치", "비즈워치"),
    ("인베스트조선", "인베스트조선"),
    ("블로터", "블로터"),
    ("아이뉴스24", "아이뉴스24"),
    ("전자신문", "전자신문"),
    ("디지털타임스", "디지털타임스"),
    ("디지털투데이", "디지털투데이"),
    ("대한경제", "대한경제"),
    ("건설경제", "건설경제"),
    ("국토일보", "국토일보"),
    ("한스경제", "한스경제"),
    ("매일일보", "매일일보"),
    ("아주경제", "아주경제"),
    ("브릿지경제", "브릿지경제"),
    ("에너지경제", "에너지경제"),
    ("파이낸스투데이", "파이낸스투데이"),
    ("더팩트", "더팩트"),
    ("시사저널", "시사저널"),
    ("S저널", "S저널"),
    ("마켓인", "마켓인"),
    ("SBS Biz", "SBS Biz"),
    ("SBS", "SBS"),
    ("KBS", "KBS"),
    ("MBC", "MBC"),
    ("YTN", "YTN"),
    ("MBN", "MBN"),
    ("JTBC", "JTBC"),
    ("TV조선", "TV조선"),
    ("채널A", "채널A"),
]

_NON_MEDIA_TITLE_TOKENS = {
    "보도자료",
    "정정",
    "정정보도자료",
    "기획자료",
    "기획",
    "기획기사",
    "공시",
    "공시자료",
    "ir",
    "ir자료",
    "참고자료",
    "팩트시트",
    "초안",
    "최종",
    "최종본",
    "수정",
    "수정본",
    "코오롱",
    "코오롱글로벌",
    "하늘채",
    "단독",
    "엠바고",
    "배포",
    "배포용",
    "보도",
    "실적",
    "수주",
    "mou",
}


def extract_document_media_outlet(title: str, filename: str = "") -> str:
    """
    업로드 자료의 제목·파일명에서 날짜 옆에 표기된 배포 매체명을 자동 추출합니다.
    예: '220629_한국경제_[기획자료] ...' -> '한국경제', '20261210_매일경제_코오롱글로벌 ...' -> '매일경제'
    일반 전체 배포 보도자료('220629_[보도자료]코오롱글로벌 ...')처럼 매체명이 없으면 빈 문자열을 반환합니다.
    """
    for raw in (title, filename):
        if not raw:
            continue
        stem = re.sub(r"\.(hwp|hwpx|pdf|docx|txt|md|csv|xlsx|xls)$", "", str(raw), flags=re.I).strip()

        # 1) 날짜 토큰 바로 뒤(또는 앞) 영역에서 알려진 매체명 우선 매칭
        m_dt = re.search(
            r"(?:(?<!\d)(?:199|20[0-3])\d[\-\._/]?[01]?\d[\-\._/]?[0-3]?\d(?!\d)|(?<!\d)\d{6}(?!\d))",
            stem,
        )
        search_zones: list[str] = []
        if m_dt:
            after_dt = stem[m_dt.end() : m_dt.end() + 45]
            before_dt = stem[max(0, m_dt.start() - 25) : m_dt.start()]
            search_zones.extend([after_dt, before_dt])
        search_zones.append(stem)

        for zone in search_zones:
            z_low = zone.lower()
            for alias, canonical in _KNOWN_MEDIA_ALIASES:
                al_low = alias.lower()
                if al_low in z_low:
                    # 짧은 별칭(한경/매경/서경/머투/SBS 등)은 단어 경계로 오탐 방지
                    if len(alias) <= 3:
                        if re.search(r"(?:^|[\s_\-\[\(\/·,])" + re.escape(alias) + r"(?:$|[\s_\-\]\)\/·,])", zone, flags=re.I):
                            return canonical
                    else:
                        return canonical

        # 2) 사전에 없는 언론사라도 '날짜_매체명_[보도자료/기획자료/코오롱글로벌]' 구조이면 날짜 바로 옆 슬롯 추출
        if m_dt:
            tail = stem[m_dt.end() :].lstrip(" _-·/")
            m_slot = re.match(
                r"^(?:\[([^\[\]]{2,14})\]|\(([^\(\)]{2,14})\)|([가-힣A-Za-z0-9]{2,12}))(?:\s*[_\-\[\(])",
                tail,
            )
            if m_slot:
                cand = (m_slot.group(1) or m_slot.group(2) or m_slot.group(3) or "").strip()
                cand_norm = re.sub(r"\s+", "", cand).lower()
                if (
                    cand
                    and cand_norm not in _NON_MEDIA_TITLE_TOKENS
                    and not any(bad in cand_norm for bad in ("보도자료", "기획자료", "코오롱", "정정", "공시", "실적", "수주"))
                    and any(suffix in cand for suffix in ("일보", "경제", "신문", "뉴스", "타임스", "타임즈", "투데이", "저널", "헤럴드", "데일리", "미디어", "통신", "방송", "비즈"))
                ):
                    return cand

    return ""


def _extract_relevant_snippet(content: str, keywords: list[str], max_chars: int = 700) -> str:
    """참고자료 원문 전체 대신 키워드가 밀집된 구간 스니펫(장문은 최대 3개 비중첩 구간)을 압축 추출합니다."""
    if not content:
        return ""
    if len(content) <= max_chars:
        return content

    lower = content.lower()
    _noise = {"코오롱글로벌", "코오롱", "글로벌", "당사", "회사", "기업", "기자", "기사", "보도"}
    eff_kws = [kw.lower() for kw in keywords if kw and kw.lower() not in _noise]
    if not eff_kws:
        eff_kws = [kw.lower() for kw in keywords if kw]

    # 팩트체크 등 긴 컨텍스트(>= 1800자)에서는 서로 떨어진 2~3개 핵심 구간을 함께 발췌해 IR·주석 표/수치 누락 방지
    if max_chars >= 1800 and len(content) > max_chars + 400 and eff_kws:
        num_wins = 3 if (max_chars >= 2400 and len(content) >= max_chars * 1.6) else 2
        win_len = max_chars // num_wins
        step = 200
        # 문서 내 희소 출현 키워드에 더 높은 가중치를 주어 특정 수치·고유명사가 있는 슬라이드/표를 우선 포착
        kw_weights: list[tuple[str, float]] = []
        for kw in eff_kws:
            cnt = lower.count(kw)
            if cnt > 0:
                kw_weights.append((kw, 3.0 if cnt <= 3 else (1.8 if cnt <= 10 else 0.8)))
        if kw_weights:
            windows: list[tuple[float, int, set[str]]] = []
            last_start = max(0, len(content) - win_len)
            scan_starts = list(range(0, last_start + 1, step))
            if not scan_starts or scan_starts[-1] != last_start:
                scan_starts.append(last_start)
            for start in scan_starts:
                w = lower[start : start + win_len]
                matched_set = {kw for kw, _ in kw_weights if kw in w}
                if matched_set:
                    sc = sum(wt for kw, wt in kw_weights if kw in matched_set)
                    windows.append((sc, start, matched_set))
            if windows:
                chosen_positions: list[int] = []
                covered_kws: set[str] = set()
                for _ in range(num_wins):
                    best_item: tuple[float, int, set[str]] | None = None
                    best_eff_sc = -1.0
                    for sc, pos, mset in windows:
                        if any(abs(pos - cp) < win_len for cp in chosen_positions):
                            continue
                        # 이미 뽑은 구간에 없던 새로운 키워드를 덮는 구간에 보너스
                        new_kws = mset - covered_kws
                        eff_sc = sc + sum(wt * 1.4 for kw, wt in kw_weights if kw in new_kws)
                        if eff_sc > best_eff_sc:
                            best_eff_sc = eff_sc
                            best_item = (sc, pos, mset)
                    if best_item is None:
                        break
                    chosen_positions.append(best_item[1])
                    covered_kws.update(best_item[2])
                if len(chosen_positions) >= 2:
                    chosen_positions.sort()
                    parts = [content[p : p + win_len].strip() for p in chosen_positions]
                    pre = "..." if chosen_positions[0] > 0 else ""
                    suf = "..." if (chosen_positions[-1] + win_len) < len(content) else ""
                    return pre + "\n[...중략...]\n".join(parts) + suf

    best_pos = 0
    best_hits = -1
    step = 200
    for start in range(0, max(1, len(content) - max_chars + 1), step):
        window = lower[start : start + max_chars]
        hits = sum(1 for kw in eff_kws if kw in window)
        if hits > best_hits:
            best_hits = hits
            best_pos = start
            if hits == len(eff_kws) and hits > 0:
                break

    snippet = content[best_pos : best_pos + max_chars].strip()
    prefix = "..." if best_pos > 0 else ""
    suffix = "..." if (best_pos + max_chars) < len(content) else ""
    return f"{prefix}{snippet}{suffix}"


_FACTCHECK_NOISE_WORDS = {
    "코오롱글로벌",
    "코오롱",
    "글로벌",
    "단독",
    "기자",
    "입력",
    "수정",
    "보도",
    "언론",
    "매체",
    "업계",
    "올해",
    "지난해",
    "전년",
    "대비",
    "기록",
    "예정",
    "계획",
    "전망",
    "관계자",
    "밝혔다",
    "전했다",
    "따르면",
    "가운데",
    "통해",
    "대한",
    "관련",
    "기준",
    "수준",
    "규모",
    "이상",
    "미만",
    "약간",
    "최근",
    "현재",
    "이후",
    "이전",
    "당시",
    "이번",
    "지난",
    "한편",
    "특히",
    "또한",
    "하지만",
    "그러나",
    "따라",
    "위해",
    "대해",
    "건설사",
    "건설업계",
    "뉴스룸",
    "영상",
    "캡처",
    "전경",
    "현장",
    "속도",
    "확대",
    "키우",
    "늘리며",
    "먹거리",
    "차세대",
    "다각화",
    "포트폴리오",
    "추진",
    "육성",
    "강화",
    "확보",
    "전략",
    "설명",
    "말했",
    "스마트투데이",
    "스마트투데",
    "전자공시시스템",
    "지난달",
    "이달",
    "오는",
    "앞서",
    "이어",
    "이후",
    "부가가치세",
    "부가세",
    "제외하면",
    "포함",
    "제외",
    "달한다",
    "배경",
    "꼽았다",
    "웃돈다",
    "주목할",
    "부분",
    "맞춤형",
    "솔루션",
    "제안",
    "역량",
    "경험",
    "신뢰",
    "관계",
    "지속적",
    "중점",
    "성장동력",
    "분야",
    "무대",
    "다양한",
    "공종",
    "참여",
}

_FACTCHECK_DOMAIN_PRIORITY_TERMS = (
    "매출",
    "매출액",
    "영업이익",
    "영업손실",
    "순이익",
    "당기순이익",
    "적자",
    "흑자",
    "부채",
    "부채비율",
    "차입금",
    "유동성",
    "현금흐름",
    "수주",
    "수주잔고",
    "비주택",
    "하이테크",
    "반도체",
    "계약",
    "계약금액",
    "해지",
    "미청구공사",
    "pf",
    "채무보증",
    "지급보증",
    "우발부채",
    "우발채무",
    "책임준공",
    "배당",
    "배당금",
    "자사주",
    "자기주식",
    "합병",
    "흡수합병",
    "분할",
    "유상증자",
    "전환사채",
    "사채",
    "소송",
    "판결",
    "과징금",
    "공정위",
    "중대재해",
    "행정처분",
    "풍력",
    "수처리",
    "분리막",
    "난분해성",
    "폐수",
    "환경",
    "플랜트",
    "모듈러",
    "하늘채",
    "대표이사",
    "최대주주",
    "엠오디",
    "엘에스아이",
    "ir",
    "기업설명회",
    "zld",
    "osc",
    "클린룸",
    "직원",
    "사업본부",
)

# 복합 고유명사에서 공시/주석 원문과 정확히 매칭되도록 접미어를 분리할 패턴
_COMPOUND_SPLIT_SUFFIXES = (
    "캠퍼스",
    "코리아",
    "주식회사",
    "신축공사",
    "건설공사",
    "시설공사",
    "건축공사",
    "공급시설",
    "처리시설",
    "사업본부",
    "산업단지",
    "제조업체",
    "장비업체",
    "한국법인",
    "업무협약",
)


def _expand_compound_token(tok: str) -> list[str]:
    """복합 명사(예: '평택캠퍼스' -> '평택', '도쿄일렉트론코리아' -> '도쿄일렉트론')를 분해해 매칭 누락을 방지합니다."""
    out = [tok]
    for suf in _COMPOUND_SPLIT_SUFFIXES:
        if tok.endswith(suf) and len(tok) > len(suf) + 1:
            stem = tok[: -len(suf)].strip()
            if len(stem) >= 2:
                out.append(stem)
    # 예: '청주2지점' -> '청주', '사무6동' 유지 + '평택2단지' -> '평택'
    m_loc = re.match(r"^([가-힣]{2,4})\d+[가-힣]+$", tok)
    if m_loc:
        out.append(m_loc.group(1))
    return out


def extract_factcheck_keywords(
    article_title: str,
    article_body: str = "",
    focus_request: str = "",
    *,
    extra_keywords: list[str] | None = None,
    max_keywords: int = 60,
) -> list[str]:
    """
    기사 제목·요청내용·본문 전체에서 공시·계약·주석·IR 대조에 필요한 핵심 키워드(발주처·현장명·프로젝트명·재무·기술·지표)를
    앞부분 절단 없이 복합어 분해와 함께 폭넓게 추출합니다.
    """
    merged: list[str] = []
    seen: set[str] = set()

    def _is_non_search_token(tok: str) -> bool:
        if len(tok) < 2:
            return True
        if tok in _FACTCHECK_NOISE_WORDS or tok in _STOPWORDS:
            return True
        if tok.isdigit() and len(tok) < 3:
            return True
        if re.fullmatch(r"\d+(?:조|억|만|천|백만|원|억원|조원|만원|개월|년|월|일|건|배|곳|단계|기|년연속)", tok):
            return True
        if re.search(
            r"(했다|였다|됐다|이다|이었다|었고|졌다|있다|없다|한다|된다|하며|하고|에서|으로|까지|부터|으며|면서|위해|통해|따른|대한|위한|하는|되는|있는|없는)$",
            tok,
        ):
            return True
        return False

    def _add(tok: str) -> None:
        raw_clean = (tok or "").strip().lower()
        for piece in _expand_compound_token(raw_clean):
            if _is_non_search_token(piece):
                continue
            if piece not in seen:
                seen.add(piece)
                merged.append(piece)

    # 1) Flash 분석 키워드 및 사용자 요청내용 키워드 최우선 반영
    for kw in extra_keywords or []:
        _add(kw)
    for tok in tokenize_korean_query(focus_request or ""):
        _add(tok)

    # 2) 본문 전체에 등장하는 핵심 재무·공시·IR 도메인 용어 우선 포착
    full_text = f"{article_title or ''}\n{focus_request or ''}\n{article_body or ''}"
    full_low = full_text.lower()
    for dterm in _FACTCHECK_DOMAIN_PRIORITY_TERMS:
        if dterm in full_low:
            _add(dterm)

    # 3) 본문에 등장하는 영문 약어/프로젝트 코드(예: P5, Y-PJT, ZLD, OSC, IR, PCB) 포착
    for code_m in re.findall(r"\b[A-Za-z][A-Za-z0-9\-]{1,12}\b", full_text):
        low_c = code_m.lower()
        if low_c not in ("http", "https", "www", "com", "kr", "co", "html", "pdf"):
            _add(low_c)

    # 4) 본문 전체에서 기자 바이라인 줄(이메일 포함) 제외한 순수 본문 토큰 수집
    clean_body_lines = [
        ln for ln in (article_body or "").splitlines()
        if "@" not in ln and not ln.strip().startswith("#")
    ]
    clean_body_text = "\n".join(clean_body_lines)

    for tok in tokenize_korean_query(article_title or ""):
        _add(tok)

    # 5) 본문 전체에서 고유명사·현장명·발주처명·부서명·기술명 추출 (앞부분 편중 없이 전 문단 균등 커버)
    body_tokens = tokenize_korean_query(clean_body_text[:10_000])
    freq: dict[str, int] = {}
    first_pos: dict[str, int] = {}
    for idx, tok in enumerate(body_tokens):
        if _is_non_search_token(tok):
            continue
        freq[tok] = freq.get(tok, 0) + 1
        if tok not in first_pos:
            first_pos[tok] = idx

    ranked_body = sorted(
        freq.keys(),
        key=lambda t: (
            any(ch.isdigit() for ch in t) and any("가" <= ch <= "힣" or ch.isalpha() for ch in t),
            len(t) >= 3,
            freq[t] >= 2,
            freq[t],
            -first_pos[t],
        ),
        reverse=True,
    )
    for tok in ranked_body:
        _add(tok)
        if len(merged) >= max_keywords:
            break

    return merged[:max_keywords]


def _parse_krw_int(raw: str) -> int:
    """공시 금액 문자열(예: '1,015,012,900,000')을 원(int)으로 변환합니다."""
    m = re.search(r"(\d{1,3}(?:,\d{3})+|\d{6,})", str(raw or ""))
    if not m:
        return 0
    try:
        return int(m.group(1).replace(",", ""))
    except ValueError:
        return 0


def extract_contract_details_from_note(note: dict[str, Any]) -> dict[str, Any]:
    """
    단일판매·공급계약체결 공시 원문에서 체결계약명·계약상대·최종계약금액·정정전금액·증액분·부가세 포함/제외·계약기간을
    정확히 파싱하고 부가세(10%) 제외 환산액까지 자동 계산합니다.
    """
    content = str(note.get("content", "") or "")
    report_nm = str(note.get("report_nm", "") or "")
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in content.splitlines()]
    lines = [ln for ln in lines if ln]

    def _find_last_after(labels: tuple[str, ...]) -> str:
        val = ""
        for i, ln in enumerate(lines):
            if any(lbl in ln for lbl in labels):
                if i + 1 < len(lines) and lines[i + 1] not in ("-", ":", "ㆍ"):
                    val = lines[i + 1]
        return val

    contract_name = _find_last_after(("체결계약명", "판매ㆍ공급계약 내용", "판매·공급계약 내용", "공사명"))
    if not contract_name:
        sec_t = str(note.get("section_title", "") or "")
        if "|" in sec_t:
            contract_name = sec_t.split("|", 1)[1].strip()
    partner = _find_last_after(("3. 계약상대", "계약상대"))
    region = _find_last_after(("4. 판매ㆍ공급지역", "판매ㆍ공급지역", "판매·공급지역"))
    contract_dt = _find_last_after(("7. 계약(수주)일자", "계약(수주)일자", "계약일자"))
    start_dt = _find_last_after(("시작일",))
    end_dt = _find_last_after(("종료일",))

    # 최종 계약금액(본문 하단 2. 계약내역)
    final_krw = 0
    for i, ln in enumerate(lines):
        if "계약금액(원)" in ln and "정정" not in ln and "中" not in ln:
            if i + 1 < len(lines):
                cand = _parse_krw_int(lines[i + 1])
                if cand > 0:
                    final_krw = cand

    # 기재정정 공시의 정정전 -> 정정후 계약금액 파싱
    prev_krw = 0
    after_krw = 0
    is_correction = "기재정정" in report_nm or "정정신고" in content[:400]
    if is_correction:
        for i, ln in enumerate(lines):
            if "계약금액" in ln and ("中" in ln or "내역" in ln):
                nums: list[int] = []
                for j in range(1, 5):
                    if i + j < len(lines):
                        v = _parse_krw_int(lines[i + j])
                        if v > 0:
                            nums.append(v)
                        elif nums:
                            break
                if len(nums) >= 2:
                    prev_krw, after_krw = nums[0], nums[1]
                    if final_krw <= 0:
                        final_krw = after_krw
                    break

    if final_krw <= 0 and after_krw > 0:
        final_krw = after_krw

    # 부가세(VAT) 포함 / 제외 판별
    vat_included = False
    if re.search(r"부가(?:가치)?세가\s*포함된\s*금액|부가(?:가치)?세\s*포함", content) and not re.search(
        r"부가(?:가치)?세가?\s*(?:포함되지\s*않|제외)", content
    ):
        vat_included = True

    delta_krw = (final_krw - prev_krw) if (is_correction and prev_krw > 0 and final_krw > 0) else final_krw
    final_ex_vat_krw = (final_krw / 1.1) if vat_included else float(final_krw)
    delta_ex_vat_krw = (delta_krw / 1.1) if vat_included else float(delta_krw)

    return {
        "rcept_dt": str(note.get("rcept_dt", "")),
        "rcept_no": str(note.get("rcept_no", "")),
        "report_nm": report_nm,
        "dart_url": str(note.get("dart_url", "")),
        "is_correction": is_correction,
        "contract_name": contract_name[:120],
        "partner": partner[:80],
        "region": region[:100],
        "contract_dt": contract_dt[:20],
        "start_dt": start_dt[:20],
        "end_dt": end_dt[:20],
        "final_krw": final_krw,
        "prev_krw": prev_krw,
        "delta_krw": delta_krw,
        "vat_included": vat_included,
        "final_ex_vat_krw": final_ex_vat_krw,
        "delta_ex_vat_krw": delta_ex_vat_krw,
        "content_low": content.lower(),
    }


def build_factcheck_contract_matches(
    db: OTRDatabase,
    *,
    stock_code: str,
    article_text: str,
    keywords: list[str],
    limit: int = 18,
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    단일판매·공급계약체결 공시 원문 전체를 동일 계약 최신 [기재정정] 기준으로 중복 제거한 뒤,
    기사 내 발주처·현장·계약명과 일치하는 모든 계약과 자동 합산 요약(명목/부가세 제외 환산)을 생성합니다.
    """
    all_raw = db.get_all_contract_notes(stock_code)
    if not all_raw:
        return [], []

    deduped_notes = deduplicate_notes_prefer_latest(all_raw, limit=300, preserve_input_order=False)

    # 계약 매칭에서는 계약 양식에 항상 들어가는 일반어(계약/공사/매출/수주/건설/신축공사/건설공사 등) 제외
    _form_noise = {
        "계약",
        "계약금액",
        "매출",
        "매출액",
        "수주",
        "수주액",
        "공사",
        "건설",
        "건설공사",
        "신축",
        "신축공사",
        "건축",
        "건축공사",
        "시설",
        "시설공사",
        "변경계약",
        "공급",
        "단일판매",
        "사업",
        "규모",
        "증액",
        "증액분",
        "신규",
        "체결",
        "예정일",
        "비주택",
        "하이테크",
        "인프라",
        "환경",
        "플랜트",
        "직원",
        "사업본부",
        "ir",
        "기업설명회",
    }
    search_terms: list[str] = []
    seen_t: set[str] = set()
    for kw in keywords:
        ck = (kw or "").strip().lower()
        if len(ck) >= 2 and ck not in _form_noise and ck not in _FACTCHECK_NOISE_WORDS and ck not in seen_t:
            seen_t.add(ck)
            search_terms.append(ck)

    article_low = (article_text or "").lower()
    scored: list[tuple[float, dict[str, Any]]] = []
    for n in deduped_notes:
        if "해지" in str(n.get("report_nm", "")) and "해지" not in article_low:
            continue
        info = extract_contract_details_from_note(n)
        cname_low = info["contract_name"].lower()
        partner_low = info["partner"].lower()
        region_low = info["region"].lower()
        body_low = info["content_low"]
        header_blob = f"{cname_low} {partner_low} {region_low}"

        score = 0.0
        hits = 0
        for term in search_terms:
            if term in partner_low:
                score += 6.0
                hits += 1
            elif term in cname_low:
                score += 5.5
                hits += 1
            elif term in region_low:
                score += 3.5
                hits += 1
            elif len(term) >= 3 and term in body_low:
                score += 2.0
                hits += 1
        # 기사 본문에 계약상대(발주처 핵심명, 예: 삼성전자·심텍·도쿄일렉트론·한국수자원공사)가 직접 언급되면 강력 매칭
        partner_core = re.sub(r"\(주\)|㈜|주식회사", "", info["partner"]).strip().lower()
        if len(partner_core) >= 2 and partner_core in article_low:
            score += 7.0
            hits += 1

        if hits <= 0 or score < 4.5:
            continue
        # 최근 연도 공시 가산점 (2000년대 무관 과거 계약 방지)
        yr = info["rcept_dt"][:4]
        if yr >= "2024":
            score += 2.0
        elif yr < "2022":
            score -= 3.0
        if score >= 4.0:
            scored.append((score, info))

    scored.sort(key=lambda pair: (pair[0], pair[1]["rcept_dt"]), reverse=True)
    matched = [info for _, info in scored[:limit]]
    if not matched:
        return [], []

    # 포맷 조립: 개별 계약 상세 + 동일 발주처(예: 삼성전자)별 자동 합산(최근 35일 신규+증액 & 전체 최종계약액)
    lines: list[str] = []
    for i, c in enumerate(matched, start=1):
        dt = c["rcept_dt"]
        dt_fmt = f"{dt[:4]}-{dt[4:6]}-{dt[6:8]}" if len(dt) == 8 else dt
        vat_lbl = "부가세 포함" if c["vat_included"] else "부가세 제외"
        final_eok = c["final_krw"] / 1e8
        final_ex_eok = c["final_ex_vat_krw"] / 1e8
        amt_desc = f"최종계약액: {final_eok:,.2f}억원 ({vat_lbl}"
        if c["vat_included"]:
            amt_desc += f", 부가세 제외 환산: {final_ex_eok:,.2f}억원"
        amt_desc += ")"
        if c["is_correction"] and c["prev_krw"] > 0:
            prev_eok = c["prev_krw"] / 1e8
            delta_eok = c["delta_krw"] / 1e8
            delta_ex_eok = c["delta_ex_vat_krw"] / 1e8
            chg_desc = f" | 정정전: {prev_eok:,.2f}억 -> 정정후: {final_eok:,.2f}억 (증액분: {delta_eok:+,.2f}억원"
            if c["vat_included"]:
                chg_desc += f", 부가세 제외 환산 증액분: {delta_ex_eok:+,.2f}억원"
            chg_desc += ")"
        else:
            chg_desc = f" | 신규수주: {final_eok:,.2f}억원 ({vat_lbl})"
        period_str = f"{c['start_dt']}~{c['end_dt']}" if (c["start_dt"] or c["end_dt"]) else "-"
        corr_tag = " [최신 기재정정]" if c["is_correction"] else ""
        lines.append(
            f"{i}. [{dt_fmt}] {c['contract_name'] or c['report_nm']}{corr_tag} | 상대: {c['partner'] or '-'} | "
            f"지역: {c['region'] or '-'} | {amt_desc}{chg_desc} | 계약일: {c['contract_dt'] or '-'} | 기간: {period_str} | 접수번호: {c['rcept_no']}"
        )

    # 동일 발주처별 자동 합산 요약 (2건 이상 매칭된 발주처 대상)
    by_partner: dict[str, list[dict[str, Any]]] = {}
    for c in matched:
        pkey = re.sub(r"\(주\)|㈜|주식회사", "", c["partner"]).strip() or c["partner"]
        if pkey:
            by_partner.setdefault(pkey, []).append(c)

    sum_lines: list[str] = []
    for pkey, plist in by_partner.items():
        if len(plist) < 2:
            continue
        plist_sorted = sorted(plist, key=lambda x: x["rcept_dt"], reverse=True)
        latest_dt_str = plist_sorted[0]["rcept_dt"]
        total_final_eok = sum(x["final_krw"] for x in plist_sorted) / 1e8
        total_final_ex_eok = sum(x["final_ex_vat_krw"] for x in plist_sorted) / 1e8
        sum_lines.append(
            f"- [{pkey} 전체 매칭 {len(plist_sorted)}건 (동일 계약 최신 기재정정 기준, 중복제거)] "
            f"최종계약액 합계: {total_final_eok:,.2f}억원 (부가세 제외 환산 합계: {total_final_ex_eok:,.2f}억원)"
        )
        # 최신 공시일 기준 최근 35일 이내 신규+증액 합계 (기사의 "최근 한 달 새 ~ 증액·신규 수주 합계" 검증용)
        if len(latest_dt_str) == 8:
            try:
                ref_dt = datetime.strptime(latest_dt_str, "%Y%m%d")
                cutoff_35 = (ref_dt - timedelta(days=35)).strftime("%Y%m%d")
                recent_35 = [x for x in plist_sorted if x["rcept_dt"] >= cutoff_35]
                if len(recent_35) >= 2:
                    r35_nom = sum(x["delta_krw"] for x in recent_35) / 1e8
                    r35_ex = sum(x["delta_ex_vat_krw"] for x in recent_35) / 1e8
                    parts_txt = " + ".join(
                        f"{x['contract_name']}({x['rcept_dt'][4:6]}.{x['rcept_dt'][6:8]} {x['delta_ex_vat_krw']/1e8:+,.2f}억)"
                        for x in recent_35
                    )
                    sum_lines.append(
                        f"  · 최근 35일({recent_35[-1]['rcept_dt']}~{recent_35[0]['rcept_dt']}) 신규+증액 합계: "
                        f"부가세 제외 환산 {r35_ex:,.2f}억원 (명목 합계 {r35_nom:,.2f}억원) [{len(recent_35)}건: {parts_txt}]"
                    )
            except ValueError:
                pass

    if sum_lines:
        lines.append("\n[발주처별 자동 합산 요약 (동일 계약 최신 기재정정 기준)]")
        lines.extend(sum_lines)

    return matched, lines


LATEST_CORRECTION_RULE = (
    "[최신 기재정정 우선 원칙] 동일한 공시(단일판매·공급계약체결, 소송, 채무보증, 사업보고서·반기·분기보고서 등 모든 공시)에 대해 "
    "원공시와 [기재정정] 공시가 함께 존재하거나 접수일이 다른 동일 건이 있으면, "
    "반드시 접수일·접수번호가 가장 최신인 기재정정 공시의 수치·계약기간·소송 진행상황·결론만 최종 팩트로 채택하고 "
    "과거 원공시 수치는 구버전으로 간주해 사용하지 마세요."
)

NUMERIC_EQUIVALENCE_RULE = (
    "[한국어 숫자·단위 환산 및 반올림·반내림·어림수 허용 원칙]\n"
    "1. 명시적 단위 환산 기준 (반드시 원/억원 기준으로 통일 환산 후 비교):\n"
    "   - 1조원 = 10,000억원 = 1,000,000백만원 = 1,000,000,000천원 = 1,000,000,000,000원\n"
    "   - 1억원 = 100백만원 = 100,000천원 = 100,000,000원\n"
    "   - 1백만원 = 1,000천원 = 1,000,000원 | 1천원 = 1,000원 | 1만원 = 10,000원\n"
    "   - 공시·사업보고서 주석·재무제표 표에 `(단위: 백만원)`, `(단위: 천원)`, `(단위: 원)`, `(단위: 억원)`이 적혀 있으면 "
    "반드시 해당 표 단위를 적용해 원/억원으로 환산한 뒤 기사 수치와 대조하세요.\n"
    "2. 표기 동치 허용: 쉼표·띄어쓰기·단위 표현만 다른 동일 금액은 완전히 같은 수치입니다.\n"
    "   (예: `1조8900억원` = `1조 8,900억원` = `18,900억원` = `18900억원` = `1,890,000백만원` = `1,890,000,000천원` = `1,890,000,000,000원`)\n"
    "3. 반올림·반내림(버림/절사)·어림수 허용 (`약` 표현 유무 불문):\n"
    "   - 기사에 `약`, `가량`, `안팎`, `여`, `~대`, `수준` 같은 어림 표현이 없더라도, "
    "표시 자릿수 기준의 반올림·반내림(버림/절사)·어림수 범위 안에 DB 실제 수치가 포함되면 정상 표기로 간주하고 오류(`items`)에 넣지 마세요.\n"
    "   - 예: DB 실제 수치가 `1조 8,900억원`(1,890,000백만원)일 때 기사의 `약 1.9조원`, `1.9조`, `1.9조원`, `1.8조`, `1조 8,000억원`, `1조8000억원대`, `약 2조원` 등은 모두 정상(허용)입니다.\n"
    "   - 비율(%)·배수(배)도 소수점 자리 반올림·반내림(예: `12.87%` -> `12.9%`, `12.8%`, `약 13%`, `13%`)은 정상으로 간주하세요.\n"
    "4. 명백한 오류만 추출: 반올림·반내림·어림수 허용 범위를 벗어난 오차(예: `1조 8,900억원`을 `1.7조`나 `2.1조`로 기재), "
    "자릿수 착오(예: `18,900억원`을 `1,890억원`으로 10배 축소), 부호 반전(적자/흑자, 증가/감소), 단위 착오(`%` vs `%p`, 백만원 vs 억원), "
    "기준 시점 또는 연결/별도 기준 혼동만 `수치·사실 오류`로 추출하세요."
)

_APPROX_PREFIX_RE = re.compile(r"^(약|대략|근접|추산)\s*")
_APPROX_SUFFIX_RE = re.compile(r"(가량|안팎|수준|전후|내외|정도|규모)$")
_BAND_SUFFIX_RE = re.compile(r"(대|여\s*원?|이상|넘는|상회)$")

_KOREAN_AMOUNT_RE = re.compile(
    r"(?P<prefix>(?:약|대략|총|최대|최소)\s*)?"
    r"(?:"
    r"(?P<c_jo>\d+(?:,\d{3})*)\s*조\s*(?P<c_eok>\d+(?:,\d{3})*(?:\.\d+)?)\s*억(?:\s*(?P<c_man>\d+(?:,\d{3})*)\s*만)?\s*(?P<c_yeo>여\s*)?(?P<c_won>원)?"
    r"|(?P<jo>\d+(?:,\d{3})*(?:\.\d+)?)\s*조\s*(?P<jo_yeo>여\s*)?(?P<jo_won>원)?"
    r"|(?P<eok>\d+(?:,\d{3})*(?:\.\d+)?)\s*억\s*(?P<eok_yeo>여\s*)?(?P<eok_won>원)?"
    r"|(?P<baekman>\d+(?:,\d{3})*(?:\.\d+)?)\s*백만\s*원"
    r"|(?P<cheon>\d+(?:,\d{3})*(?:\.\d+)?)\s*천\s*원"
    r"|(?P<man>\d+(?:,\d{3})*(?:\.\d+)?)\s*만\s*(?P<man_yeo>여\s*)?원"
    r"|(?P<won>\d{1,3}(?:,\d{3})+|\d{4,})\s*원"
    r")"
    r"(?P<suffix>\s*(?:대|가량|안팎|수준|전후|내외|정도|이상|미만|규모))?"
)

_JO_NON_MONEY_NEXT = set("항문호목치정직성건사류기년월일")


def _calc_number_step(num_str: str, unit_krw: float) -> float:
    """숫자 문자열의 유효 자릿수(표시 단위 간격)를 원(KRW) 기준으로 계산합니다."""
    cleaned = (num_str or "").replace(",", "").replace(" ", "")
    if not cleaned:
        return unit_krw
    if "." in cleaned:
        dec_part = cleaned.split(".", 1)[1]
        dec_places = max(1, len(dec_part))
        return (10.0 ** (-dec_places)) * unit_krw
    trailing_zeros = len(cleaned) - len(cleaned.rstrip("0"))
    # 모든 자리가 0이면(예: "0") 기본 단위 반환
    if trailing_zeros >= len(cleaned):
        return unit_krw
    return (10.0 ** trailing_zeros) * unit_krw


def _format_krw_readable(krw: float) -> str:
    """원(KRW) 수치를 억원/조원/백만원과 함께 읽기 쉽게 포맷합니다."""
    eok = krw / 1e8
    if abs(eok) >= 10000:
        jo = krw / 1e12
        eok_str = f"{eok:,.0f}억원" if abs(eok - round(eok)) < 1e-6 else f"{eok:,.2f}억원"
        jo_str = f"{jo:,.4f}".rstrip("0").rstrip(".") + "조원"
        return f"{eok_str} ({jo_str})"
    if abs(eok) >= 1:
        return f"{eok:,.0f}억원" if abs(eok - round(eok)) < 1e-6 else f"{eok:,.2f}억원"
    baekman = krw / 1e6
    if abs(baekman) >= 1:
        return f"{baekman:,.0f}백만원" if abs(baekman - round(baekman)) < 1e-6 else f"{baekman:,.2f}백만원"
    return f"{krw:,.0f}원"


def extract_korean_amount_mentions(text: str) -> list[dict[str, Any]]:
    """
    텍스트에서 한국어 금액 표기(조/억/백만원/천원/만원/원, 복합 표기, 어림수)를 추출해
    원(KRW)·억원·백만원·조원 환산값과 반올림·반내림·어림수 허용 구간을 계산합니다.
    """
    if not text:
        return []

    results: list[dict[str, Any]] = []
    for m in _KOREAN_AMOUNT_RE.finditer(text):
        raw = m.group(0).strip()
        prefix = (m.group("prefix") or "").strip()
        suffix = (m.group("suffix") or "").strip()
        has_approx_word = bool(_APPROX_PREFIX_RE.match(prefix) or _APPROX_SUFFIX_RE.search(suffix))

        krw = 0.0
        step_krw = 1.0
        has_yeo = False

        if m.group("c_jo") is not None:
            jo_val = float(m.group("c_jo").replace(",", ""))
            eok_str = m.group("c_eok")
            eok_val = float(eok_str.replace(",", ""))
            man_str = m.group("c_man")
            man_val = float(man_str.replace(",", "")) if man_str else 0.0
            krw = jo_val * 1e12 + eok_val * 1e8 + man_val * 1e4
            if man_str:
                step_krw = _calc_number_step(man_str, 1e4)
            else:
                step_krw = _calc_number_step(eok_str, 1e8)
            has_yeo = bool(m.group("c_yeo"))
        elif m.group("jo") is not None:
            # 법령 조항("제1조", "1조항") 오탐 방지
            before_ctx = text[max(0, m.start() - 2) : m.start()]
            after_char = text[m.end() : m.end() + 1]
            if not m.group("jo_won") and ("제" in before_ctx or (after_char and after_char in _JO_NON_MONEY_NEXT)):
                continue
            jo_str = m.group("jo")
            krw = float(jo_str.replace(",", "")) * 1e12
            step_krw = _calc_number_step(jo_str, 1e12)
            has_yeo = bool(m.group("jo_yeo"))
        elif m.group("eok") is not None:
            eok_str = m.group("eok")
            krw = float(eok_str.replace(",", "")) * 1e8
            step_krw = _calc_number_step(eok_str, 1e8)
            has_yeo = bool(m.group("eok_yeo"))
        elif m.group("baekman") is not None:
            bm_str = m.group("baekman")
            krw = float(bm_str.replace(",", "")) * 1e6
            step_krw = _calc_number_step(bm_str, 1e6)
        elif m.group("cheon") is not None:
            ch_str = m.group("cheon")
            krw = float(ch_str.replace(",", "")) * 1e3
            step_krw = _calc_number_step(ch_str, 1e3)
        elif m.group("man") is not None:
            man_str = m.group("man")
            krw = float(man_str.replace(",", "")) * 1e4
            step_krw = _calc_number_step(man_str, 1e4)
            has_yeo = bool(m.group("man_yeo"))
        elif m.group("won") is not None:
            won_str = m.group("won")
            krw = float(won_str.replace(",", ""))
            step_krw = _calc_number_step(won_str, 1.0)
        else:
            continue

        if krw <= 0:
            continue

        is_band = suffix == "대" or has_yeo or suffix in ("이상",)
        # 반올림(round half up) + 반내림(floor/절사) + 어림수 허용 범위 계산
        if is_band:
            low_krw = krw
            high_krw = krw + step_krw
        else:
            # 기본: 약 표현 유무와 무관하게 표시 자릿수 기준 반올림(-0.5*step) 및 반내림(+1.0*step) 허용
            low_krw = max(0.0, krw - 0.5 * step_krw)
            high_krw = krw + step_krw
            # 표시 자릿수가 값 자체에 비해 지나치게 큰 경우(예: 단독 "1조원", "2조원") 과도한 오차 방지
            if step_krw / krw > 0.25:
                low_krw = max(low_krw, krw * 0.85)
                high_krw = min(high_krw, krw * (1.20 if not has_approx_word else 1.25))
            elif has_approx_word:
                # "약/가량/안팎/수준" 등 어림수 표현 시 최소 ±5% 보정 허용
                low_krw = min(low_krw, max(0.0, krw * 0.95))
                high_krw = max(high_krw, krw * 1.05)

        results.append(
            {
                "raw": raw,
                "krw": krw,
                "eok": krw / 1e8,
                "baekman": krw / 1e6,
                "jo": krw / 1e12,
                "step_krw": step_krw,
                "min_krw": low_krw,
                "max_krw": high_krw,
                "is_band": is_band,
                "has_approx": has_approx_word,
            }
        )
    return results


def is_korean_amount_equivalent(article_expr: str, db_krw: float) -> bool:
    """
    기사의 한국어 금액 표기(`article_expr`)가 DB 실제 원화 수치(`db_krw`)와
    동일 단위 환산 또는 반올림·반내림·어림수 허용 범위 내에서 일치하는지 판정합니다.
    """
    mentions = extract_korean_amount_mentions(article_expr)
    if not mentions:
        return False
    m = mentions[0]
    eps = max(1.0, abs(db_krw) * 1e-9)
    # 반내림(절사) 상한은 엄격히 미만(< high_krw)이지만 부동소수점 경계를 고려해 판정
    if abs(db_krw - m["krw"]) <= eps:
        return True
    if m["min_krw"] - eps <= db_krw < m["max_krw"] - eps:
        return True
    # 어림수 표현(약/가량/안팎 등)은 허용 상한 경계 포함
    if m["has_approx"] and (m["min_krw"] - eps <= db_krw <= m["max_krw"] + eps):
        return True
    return False


def format_article_numeric_normalization_block(article_body: str, max_items: int = 40) -> str:
    """
    기사 본문에서 추출한 금액 표기를 원·백만원·억원·조원 및 반올림·반내림 허용구간 참고표로 포맷합니다.
    """
    mentions = extract_korean_amount_mentions(article_body)
    if not mentions:
        return "- 기사 본문에서 자동 추출된 주요 한국어 금액 표기 없음"

    lines: list[str] = []
    seen_raw: set[str] = set()
    for m in mentions:
        key = m["raw"]
        if key in seen_raw:
            continue
        seen_raw.add(key)
        krw_str = f"{m['krw']:,.0f}원"
        eok_str = _format_krw_readable(m["krw"])
        bm_str = f"{m['baekman']:,.0f}백만원" if abs(m["baekman"] - round(m["baekman"])) < 1e-6 else f"{m['baekman']:,.2f}백만원"
        min_str = _format_krw_readable(m["min_krw"])
        max_str = _format_krw_readable(m["max_krw"])
        lines.append(
            f"- \"{key}\" = {krw_str} (= {eok_str} = {bm_str} | 반올림·반내림·어림수 허용구간: {min_str} ~ {max_str} 미만)"
        )
        if len(lines) >= max_items:
            break
    return "\n".join(lines)


def _normalize_disclosure_base_key(report_nm: str) -> str:
    """[기재정정]·[첨부정정]·공백·특수문자를 제거한 공시 기본 식별 키를 생성합니다."""
    cleaned = re.sub(r"\[[^\]]*(정정|첨부)[^\]]*\]", "", report_nm or "")
    cleaned = re.sub(r"[\sㆍ·,()\-]+", "", cleaned).lower()
    return cleaned


def _norm_entity_key(text: str) -> str:
    return re.sub(r"[\sㆍ·,()\[\]\-·\"']+", "", (text or "")).lower()[:80]


def extract_filing_identity_meta(content: str, report_nm: str = "") -> dict[str, str]:
    """
    Open DART 공시 본문에서 동일 건(원공시 ↔ 기재정정) 판별용 핵심 식별자를 추출합니다.
    - prev_submit_dt: 정정공시 상단의 '정정관련 공시서류제출일' (YYYYMMDD)
    - contract_name: 단일판매·공급계약체결의 '체결계약명' / '공사명' / '판매·공급계약 내용'
    - contract_dt: '계약(수주)일자' (YYYYMMDD)
    - case_id: 소송 공시의 '사건번호' 또는 '사건의 명칭(사건명)'
    """
    if not content:
        return {"prev_submit_dt": "", "contract_name": "", "contract_dt": "", "case_id": ""}

    # 줄바꿈·과도한 공백을 단일 줄바꿈으로 정리
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in content.splitlines()]
    lines = [ln for ln in lines if ln]

    def _find_after_label(patterns: list[str], max_lookahead: int = 3) -> str:
        for i, ln in enumerate(lines):
            low = ln.lower()
            for pat in patterns:
                if pat.lower() in low:
                    # 같은 줄에 콜론(:) 뒤에 값이 있는 경우
                    m_inline = re.search(re.escape(pat) + r"\s*[:：]\s*(.+)", ln, flags=re.I)
                    if m_inline and m_inline.group(1).strip() not in ("-", ""):
                        return m_inline.group(1).strip()
                    # 다음 비어있지 않은 줄에 값이 있는 표준 DART 표 형식
                    for j in range(1, max_lookahead + 1):
                        if i + j < len(lines):
                            cand = lines[i + j].strip()
                            if cand and cand not in ("-", ":", "ㆍ"):
                                return cand
        return ""

    raw_prev_dt = _find_after_label(["정정관련 공시서류제출일", "정정관련 공시서류 제출일", "최초 공시일"])
    m_pdt = re.search(r"(19|20)\d{2}[\-\.\s/년]*(\d{1,2})[\-\.\s/월]*(\d{1,2})", raw_prev_dt)
    prev_submit_dt = f"{m_pdt.group(0)[:4]}{int(m_pdt.group(2)):02d}{int(m_pdt.group(3)):02d}" if m_pdt else ""

    contract_name = _find_after_label(
        ["체결계약명", "판매ㆍ공급계약 내용", "판매·공급계약 내용", "공사명", "계약명"]
    )
    if contract_name and len(contract_name) > 120:
        contract_name = contract_name[:120]

    raw_cdt = _find_after_label(["계약(수주)일자", "계약일자", "수주일자"])
    m_cdt = re.search(r"(19|20)\d{2}[\-\.\s/년]*(\d{1,2})[\-\.\s/월]*(\d{1,2})", raw_cdt)
    contract_dt = f"{m_cdt.group(0)[:4]}{int(m_cdt.group(2)):02d}{int(m_cdt.group(3)):02d}" if m_cdt else ""

    case_id = ""
    if any(k in (report_nm or "") for k in ("소송", "판결")):
        case_id = _find_after_label(["사건번호", "사건의 명칭", "사건명"])
        if case_id and len(case_id) > 120:
            case_id = case_id[:120]

    return {
        "prev_submit_dt": prev_submit_dt,
        "contract_name": contract_name,
        "contract_dt": contract_dt,
        "case_id": case_id,
    }


def deduplicate_disclosures_prefer_latest(
    disclosures: list[dict[str, Any]],
    limit: int = 5,
    notes_by_rcept: dict[str, str] | None = None,
    preserve_input_order: bool = False,
) -> list[dict[str, Any]]:
    """
    동일 공시(사업보고서·반기·분기보고서, 단일판매·공급계약체결, 소송 등)에서
    본문의 체결계약명·사건명·정정관련 공시서류제출일과 공시명을 함께 대조해
    접수일·접수번호가 가장 최신인 [기재정정] 버전만 남기고 구버전 중복을 제거합니다.
    preserve_input_order=True이면 동일 건 중복 제거 후 입력(관련도 점수) 순서를 유지해 상위 limit건을 반환합니다.
    """
    if not disclosures:
        return []
    indexed = list(enumerate(disclosures))
    ordered = sorted(
        indexed,
        key=lambda pair: (str(pair[1].get("rcept_dt", "")), str(pair[1].get("rcept_no", ""))),
        reverse=True,
    )
    notes_map = notes_by_rcept or {}

    deduped_pairs: list[tuple[int, dict[str, Any]]] = []
    seen_periodic_keys: dict[str, int] = {}
    seen_contract_keys: dict[str, int] = {}
    seen_case_keys: dict[str, int] = {}
    superseded_base_dates: dict[tuple[str, str], int] = {}
    seen_fallback_base_year: dict[tuple[str, str], int] = {}

    def _bump_rank(slot_idx: int, new_rank: int) -> None:
        old_rank, old_doc = deduped_pairs[slot_idx]
        if new_rank < old_rank:
            deduped_pairs[slot_idx] = (new_rank, old_doc)

    for orig_idx, d in ordered:
        nm = str(d.get("report_nm", ""))
        base = _normalize_disclosure_base_key(nm)
        rcept_dt = str(d.get("rcept_dt", ""))
        rcept_no = str(d.get("rcept_no", ""))
        yr = rcept_dt[:4]

        # 정정 체인에서 이미 더 최신 정정공시가 대체(supersede)한 과거 제출일 공시면 제외 (관련도 순위는 최신 정정본에 승계)
        if (base, rcept_dt) in superseded_base_dates:
            _bump_rank(superseded_base_dates[(base, rcept_dt)], orig_idx)
            continue

        body_text = notes_map.get(rcept_no, "")
        meta = extract_filing_identity_meta(body_text, nm) if body_text else {
            "prev_submit_dt": "",
            "contract_name": "",
            "contract_dt": "",
            "case_id": "",
        }

        # 1) 정기보고서(사업/반기/분기보고서): 동일 결산기 최신 1건만 유지
        if any(k in nm for k in ("사업보고서", "반기보고서", "분기보고서")):
            if base in seen_periodic_keys:
                _bump_rank(seen_periodic_keys[base], orig_idx)
                continue
            slot_idx = len(deduped_pairs)
            seen_periodic_keys[base] = slot_idx

        # 2) 단일판매·공급계약체결: 체결계약명(본문 파싱) 기준 동일 계약 최신 1건만 유지
        #    (같은 날짜에 서로 다른 2개 공사가 올라와도 계약명이 다르면 둘 다 보존)
        elif any(k in nm for k in ("단일판매", "공급계약")):
            cname_key = _norm_entity_key(meta["contract_name"])
            if cname_key:
                if cname_key in seen_contract_keys:
                    _bump_rank(seen_contract_keys[cname_key], orig_idx)
                    continue
                slot_idx = len(deduped_pairs)
                seen_contract_keys[cname_key] = slot_idx
            else:
                slot_idx = len(deduped_pairs)

        # 3) 소송·판결: 사건번호/사건명 기준 동일 소송 최신 1건만 유지
        elif any(k in nm for k in ("소송", "판결")):
            case_key = _norm_entity_key(meta["case_id"])
            if case_key:
                if case_key in seen_case_keys:
                    _bump_rank(seen_case_keys[case_key], orig_idx)
                    continue
                slot_idx = len(deduped_pairs)
                seen_case_keys[case_key] = slot_idx
            else:
                key_sy = (base, yr)
                if key_sy in seen_fallback_base_year:
                    _bump_rank(seen_fallback_base_year[key_sy], orig_idx)
                    continue
                slot_idx = len(deduped_pairs)
                seen_fallback_base_year[key_sy] = slot_idx

        # 4) 잠정실적·손익구조·행정처분 등: 동일 연도·동일 공시명 최신 1건 유지
        elif any(k in nm for k in ("손익구조", "잠정", "영업정지", "행정처분", "과징금")):
            key_sy = (base, yr)
            if key_sy in seen_fallback_base_year:
                _bump_rank(seen_fallback_base_year[key_sy], orig_idx)
                continue
            slot_idx = len(deduped_pairs)
            seen_fallback_base_year[key_sy] = slot_idx
        else:
            slot_idx = len(deduped_pairs)

        if meta["prev_submit_dt"]:
            superseded_base_dates[(base, meta["prev_submit_dt"])] = slot_idx

        deduped_pairs.append((orig_idx, d))
        if not preserve_input_order and len(deduped_pairs) >= limit:
            break

    if preserve_input_order:
        deduped_pairs.sort(key=lambda pair: pair[0])
    return [d for _, d in deduped_pairs[:limit]]


def deduplicate_notes_prefer_latest(
    notes: list[dict[str, Any]],
    limit: int = 8,
    preserve_input_order: bool = False,
) -> list[dict[str, Any]]:
    """
    사업보고서 본문·주석 및 단일판매·소송 원문에서
    동일 보고서·동일 계약명·동일 소송사건·정정 체인의 최신 [기재정정] 버전만 남기고 구버전을 제거합니다.
    preserve_input_order=True이면 동일 건 중복 제거 후 입력(관련도 점수) 순서를 유지해 상위 limit건을 반환합니다.
    """
    if not notes:
        return []
    indexed = list(enumerate(notes))
    ordered = sorted(
        indexed,
        key=lambda pair: (str(pair[1].get("rcept_dt", "")), str(pair[1].get("rcept_no", ""))),
        reverse=True,
    )
    kept_pairs: list[tuple[int, dict[str, Any]]] = []
    seen_periodic_sec: dict[tuple[str, str], int] = {}
    seen_contract_keys: dict[str, int] = {}
    seen_case_keys: dict[str, int] = {}
    superseded_base_dates: dict[tuple[str, str], int] = {}

    def _bump_rank(slot_idx: int, new_rank: int) -> None:
        old_rank, old_note = kept_pairs[slot_idx]
        if new_rank < old_rank:
            kept_pairs[slot_idx] = (new_rank, old_note)

    for orig_idx, n in ordered:
        nm = str(n.get("report_nm", ""))
        base_rep = _normalize_disclosure_base_key(nm)
        rcept_dt = str(n.get("rcept_dt", ""))
        sec = str(n.get("section_title", "")).strip()
        content = str(n.get("content", ""))

        if (base_rep, rcept_dt) in superseded_base_dates:
            _bump_rank(superseded_base_dates[(base_rep, rcept_dt)], orig_idx)
            continue

        if any(k in nm for k in ("사업보고서", "반기보고서", "분기보고서")):
            k = (base_rep, sec)
            if k in seen_periodic_sec:
                _bump_rank(seen_periodic_sec[k], orig_idx)
                continue
            slot_idx = len(kept_pairs)
            seen_periodic_sec[k] = slot_idx
        elif any(k in nm for k in ("단일판매", "공급계약", "소송", "판결")):
            meta = extract_filing_identity_meta(content, nm)
            if any(k in nm for k in ("단일판매", "공급계약")):
                ck = _norm_entity_key(meta["contract_name"])
                if ck:
                    if ck in seen_contract_keys:
                        _bump_rank(seen_contract_keys[ck], orig_idx)
                        continue
                    slot_idx = len(kept_pairs)
                    seen_contract_keys[ck] = slot_idx
                else:
                    slot_idx = len(kept_pairs)
            else:
                sk = _norm_entity_key(meta["case_id"])
                if sk:
                    if sk in seen_case_keys:
                        _bump_rank(seen_case_keys[sk], orig_idx)
                        continue
                    slot_idx = len(kept_pairs)
                    seen_case_keys[sk] = slot_idx
                else:
                    slot_idx = len(kept_pairs)
            if meta["prev_submit_dt"]:
                superseded_base_dates[(base_rep, meta["prev_submit_dt"])] = slot_idx
        else:
            k = (base_rep, sec)
            if k in seen_periodic_sec:
                _bump_rank(seen_periodic_sec[k], orig_idx)
                continue
            slot_idx = len(kept_pairs)
            seen_periodic_sec[k] = slot_idx

        kept_pairs.append((orig_idx, n))
        if not preserve_input_order and len(kept_pairs) >= limit:
            break

    if preserve_input_order:
        kept_pairs.sort(key=lambda pair: pair[0])
    return [n for _, n in kept_pairs[:limit]]


_NUM_CLAIM_RE = re.compile(
    r"(?<![\w.,])(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s*(%p|%|퍼센트|명|억원|억|조원|조|백만원|만원|배)"
)
_RATIO_WORD_RE = re.compile(r"(두|세|네|다섯)\s*배")
_RATIO_WORD_VAL = {"두": 2.0, "세": 3.0, "네": 4.0, "다섯": 5.0}
_GROW_UP = ("증가", "늘", "상승", "확대", "성장", "급증", "증액", "뛰", "커졌", "높아", "올랐", "올라", "불어")
_GROW_DOWN = ("감소", "줄", "하락", "축소", "급감", "감액", "낮아", "떨어", "내렸", "내려")


def extract_numeric_claims(article_text: str, max_claims: int = 28) -> list[dict[str, Any]]:
    """기사에서 비율(%), 인원(명), 금액(억·조), 배수(배) 수치 주장을 문장 문맥·증감 방향과 함께 추출합니다."""
    text = article_text or ""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?다])\s+|\n+", text) if s.strip()]
    claims: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    prev_sent = ""

    def _direction(sent: str) -> str:
        if any(w in sent for w in _GROW_UP):
            return "up"
        if any(w in sent for w in _GROW_DOWN):
            return "down"
        return ""

    for sent in sentences:
        found: list[tuple[str, str, str]] = []  # (num, unit, raw)
        for m in _NUM_CLAIM_RE.finditer(sent):
            num = (m.group(1) or "") + (m.group(2) or "")
            unit = m.group(3) or ""
            if unit == "퍼센트":
                unit = "%"
            found.append((num, unit, f"{num}{unit}"))
        for m in _RATIO_WORD_RE.finditer(sent):
            val = _RATIO_WORD_VAL.get(m.group(1), 0.0)
            if val:
                found.append((f"{val:g}", "배", f"{m.group(1)} 배"))
        for num, unit, raw in found:
            key = (num.replace(",", ""), unit)
            if key in seen:
                continue
            seen.add(key)
            ctx_text = f"{prev_sent} {sent}"
            sent_kws = [
                k for k in tokenize_korean_query(ctx_text)
                if k not in _FACTCHECK_NOISE_WORDS and k not in _STOPWORDS and not re.fullmatch(r"[\d,.]+\S{0,6}", k)
            ]
            claims.append(
                {
                    "raw": raw,
                    "num": num,
                    "unit": unit,
                    "sentence": sent[:170],
                    "kws": list(dict.fromkeys(sent_kws))[:18],
                    "direction": _direction(sent),
                }
            )
            if len(claims) >= max_claims:
                return claims
        prev_sent = sent
    return claims


def _claim_patterns(claim: dict[str, Any]) -> list[tuple["re.Pattern[str]", bool]]:
    """수치 주장별 검색 정규식 목록: (패턴, 강한매칭 여부). 강한매칭=단위가 붙어 있거나 길이가 긴 숫자."""
    num = str(claim["num"]).replace(",", "")
    unit = str(claim["unit"])
    pats: list[tuple[re.Pattern[str], bool]] = []

    def _fmt_commas(n: int) -> str:
        return f"{n:,}"

    if unit in ("%", "%p"):
        core = re.escape(num)
        pats.append((re.compile(rf"(?<![\d.,]){core}\s*[%％]"), True))
        if "." in num:
            pats.append((re.compile(rf"(?<![\d.,]){core}(?!\d)"), False))
        else:
            pats.append((re.compile(rf"(?<![\d.,]){core}\.0+\s*[%％]"), True))
            pats.append((re.compile(rf"(?<![\d.,]){core}(?:\.\d+)?(?![\d])"), False))
    elif unit == "명":
        grp = _fmt_commas(int(float(num))) if float(num) >= 1000 else num
        pats.append((re.compile(rf"(?<![\d.,]){re.escape(grp)}\s*명"), True))
        pats.append((re.compile(rf"(?<![\d.,]){re.escape(grp)}(?![\d,]|\.\d)"), False))
    elif unit == "배":
        core = re.escape(num.rstrip("0").rstrip(".") if "." in num else num)
        pats.append((re.compile(rf"(?<![\d.,]){core}(?:\.0+)?\s*배"), True))
    elif unit in ("억원", "억", "조원", "조", "백만원", "만원"):
        try:
            v = float(num)
        except ValueError:
            return pats
        mult = {"억원": 1e8, "억": 1e8, "조원": 1e12, "조": 1e12, "백만원": 1e6, "만원": 1e4}[unit]
        won = int(round(v * mult))
        pats.append((re.compile(rf"(?<![\d.,]){re.escape(num)}\s*{unit}"), True))
        if won >= 10**8:
            pats.append((re.compile(rf"(?<![\d,]){re.escape(_fmt_commas(won))}(?![\d,])"), True))
            pats.append((re.compile(rf"(?<![\d,]){re.escape(_fmt_commas(won // 10**6))}(?![\d,])"), False))
            if won % 10**8 == 0:
                pats.append((re.compile(rf"(?<![\d,]){re.escape(_fmt_commas(won // 10**8))}\s*억"), True))
    return pats


_PLAIN_NUM_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?")


def _extract_series_numbers(window: str, limit: int = 16) -> list[float]:
    nums: list[float] = []
    for m in _PLAIN_NUM_RE.finditer(window):
        raw = (m.group(1) or "").replace(",", "")
        frac = m.group(2) or ""
        try:
            val = float(raw + frac)
        except ValueError:
            continue
        if val <= 0:
            continue
        if not frac and "," not in (m.group(1) or "") and 1990 <= val <= 2100:
            continue  # 연도 표기 제외
        nums.append(val)
        if len(nums) >= limit:
            break
    return nums


_UNIT_SCALE_MAP: dict[str, tuple[float, str]] = {
    "원": (1.0, "원"),
    "천원": (1e3, "천원"),
    "백만원": (1e6, "백만원"),
    "억원": (1e8, "억원"),
}


def _infer_table_unit_scale(text: str, pos: int) -> tuple[float, str] | None:
    """표·재무제표 주변(직전 4,000자~직후 200자)에서 '단위 : 원/천원/백만원/억원'을 찾아 환산 배율을 반환합니다."""
    head = text[max(0, pos - 4000) : min(len(text), pos + 200)]
    matches = list(re.finditer(r"단위\s*[:：]\s*(원|천원|백만원|억원)", head))
    if not matches:
        return None
    return _UNIT_SCALE_MAP.get(matches[-1].group(1))


def _derive_ratio_matches(
    text: str,
    claim: dict[str, Any],
    kws: list[str],
) -> list[tuple[int, str, str]]:
    """
    자료에 '2배'·'21% 증가' 같은 표현이 없어도 표·문장 속 이전/이후 수치(예: 2 -> 4, 1,000 -> 1,210)에서
    증감률·배수를 직접 계산해 기사 주장과 일치하는지 추론합니다. [(키워드적중수, 발췌문, 계산식)] 반환.
    """
    unit = str(claim.get("unit", ""))
    direction = str(claim.get("direction", ""))
    try:
        target = float(str(claim.get("num", "0")).replace(",", ""))
    except ValueError:
        return []
    if unit not in ("%", "배") or target <= 0:
        return []
    if unit == "%" and not direction:
        return []
    eff = [k.lower() for k in kws if k]
    if not eff:
        return []
    low = text.lower()
    cands: list[tuple[int, int]] = []
    win, step = 720, 280
    for start in range(0, max(1, len(text) - 120), step):
        w = low[start : start + win]
        hit = sum(1 for k in eff if k in w)
        if hit >= (2 if len(eff) >= 3 else 1):
            cands.append((hit, start))
    cands.sort(reverse=True)
    out: list[tuple[int, str, str]] = []
    for hit, start in cands[:14]:
        window = text[start : start + win]
        nums = _extract_series_numbers(window)
        calc = ""
        for i in range(len(nums)):
            for j in range(len(nums)):
                if i == j:
                    continue
                old, new = nums[i], nums[j]
                if old <= 0 or new <= 0 or old == new:
                    continue
                if unit == "배":
                    ratio = new / old
                    if ratio > 1 and abs(ratio - target) <= max(0.05, target * 0.03):
                        calc = f"{old:,.4g} -> {new:,.4g} = {ratio:.2f}배"
                elif direction == "up" and new > old:
                    g = (new - old) / old * 100.0
                    if abs(g - target) <= max(0.6, target * 0.03):
                        calc = f"{old:,.4g} -> {new:,.4g} = +{g:.1f}%"
                elif direction == "down" and new < old:
                    g = (old - new) / old * 100.0
                    if abs(g - target) <= max(0.6, target * 0.03):
                        calc = f"{old:,.4g} -> {new:,.4g} = -{g:.1f}%"
                if calc:
                    break
            if calc:
                break
        if calc:
            snippet = re.sub(r"\s+", " ", window).strip()[:300]
            out.append((hit, snippet, calc))
        if len(out) >= 2:
            break
    return out


def _derive_monetary_matches(
    text: str,
    claim: dict[str, Any],
    kws: list[str],
) -> list[tuple[int, str, str]]:
    """
    재무제표·공시 원문의 반올림 금액(예: 243,265,456,463원 -> 2,433억원)이나
    전년 대비 증감 차액(예: |243,265,456,463 - 209,695,907,435| -> 약 336억원)을 추론합니다.
    """
    unit = str(claim.get("unit", ""))
    mult_map = {"억원": 1e8, "억": 1e8, "조원": 1e12, "조": 1e12, "백만원": 1e6, "만원": 1e4}
    if unit not in mult_map:
        return []
    try:
        target = float(str(claim.get("num", "0")).replace(",", ""))
    except ValueError:
        return []
    if target <= 0:
        return []
    target_won = target * mult_map[unit]

    eff = [k.lower() for k in kws if k]
    if not eff:
        return []
    min_hits = 2 if len(eff) >= 3 else 1
    low = text.lower()
    if sum(1 for k in eff if k in low) < min_hits:
        return []

    cands: list[tuple[int, int]] = []
    win, step = 720, 280
    for start in range(0, max(1, len(text) - 80), step):
        w = low[start : start + win]
        hit = sum(1 for k in eff if k in w)
        if hit >= min_hits:
            cands.append((hit, start))
    cands.sort(reverse=True)

    out: list[tuple[int, str, str]] = []
    for hit, start in cands[:14]:
        window = text[start : start + win]
        nums = _extract_series_numbers(window, limit=24)
        if not nums:
            continue
        inferred = _infer_table_unit_scale(text, start)
        scale_cands = [inferred] if inferred is not None else [(1.0, "원"), (1e6, "백만원"), (1e8, "억원")]
        calc = ""
        for scale, u_lbl in scale_cands:
            for n in nums:
                if inferred is None:
                    if u_lbl == "원" and n < 1e7:
                        continue
                    if u_lbl == "백만원" and n < 10:
                        continue
                    if u_lbl == "억원" and n < 1:
                        continue
                if abs(n * scale - target_won) <= max(0.6e8, target_won * 0.015):
                    calc = f"{n:,.0f}({u_lbl}) = 약 {n * scale / 1e8:,.2f}억원"
                    break
            if calc:
                break
            for i in range(len(nums)):
                for j in range(i + 1, len(nums)):
                    a, b = nums[i], nums[j]
                    if inferred is None and u_lbl == "원" and (a < 1e7 or b < 1e7):
                        continue
                    if inferred is None and u_lbl == "백만원" and (a < 10 or b < 10):
                        continue
                    diff_val = abs(a - b)
                    diff_won = diff_val * scale
                    if diff_won > 0 and abs(diff_won - target_won) <= max(0.6e8, target_won * 0.02):
                        calc = f"|{a:,.0f} - {b:,.0f}|({u_lbl}) = {diff_val:,.0f} (약 {diff_won / 1e8:,.2f}억원)"
                        break
                if calc:
                    break
            if calc:
                break
        if calc:
            snippet = re.sub(r"\s+", " ", window).strip()[:320]
            out.append((hit, snippet, calc))
        if len(out) >= 2:
            break
    return out


_HAS_CONTEXT_NUM_RE = re.compile(r"\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?\s*(?:%|억원|백만원|조원|명)")


def _find_context_numeric_windows(text: str, kws: list[str]) -> list[tuple[int, str]]:
    """질의의 수치가 직접 일치하지 않을 때, 동일 항목의 실제 DB 수치가 담긴 주변 창을 반환합니다."""
    eff = [k.lower() for k in kws if k]
    if not eff:
        return []
    min_hits = 2 if len(eff) >= 3 else 1
    low = text.lower()
    if sum(1 for k in eff if k in low) < min_hits:
        return []

    cands: list[tuple[int, int]] = []
    win, step = 560, 260
    for start in range(0, max(1, len(text) - 80), step):
        w = low[start : start + win]
        hit = sum(1 for k in eff if k in w)
        if hit >= min_hits and _HAS_CONTEXT_NUM_RE.search(text[start : start + win]):
            cands.append((hit, start))
    cands.sort(reverse=True)

    out: list[tuple[int, str]] = []
    used_pos: list[int] = []
    for hit, start in cands[:6]:
        if any(abs(start - u) < 350 for u in used_pos):
            continue
        used_pos.append(start)
        unit_info = _infer_table_unit_scale(text, start)
        unit_prefix = f"(단위 : {unit_info[1]}) " if unit_info is not None else ""
        snippet = unit_prefix + re.sub(r"\s+", " ", text[start : start + win]).strip()[:320]
        out.append((hit, snippet))
        if len(out) >= 2:
            break
    return out


def find_numeric_evidence(
    claims: list[dict[str, Any]],
    sources: Iterable[dict[str, str]],
    *,
    per_claim: int = 3,
    window_before: int = 170,
    window_after: int = 230,
) -> list[dict[str, Any]]:
    """
    기사 수치 주장을 업로드 자료(IR·보도자료)와 공시 주석·원문 전문에서 전수 검색해 실제 근거 문장과
    (직접 표기가 없을 때) 증감률·배수 계산 추론 근거를 반환합니다. sources는 지연 로딩(generator)도 허용합니다.
    """
    prepared: list[dict[str, Any]] = []
    for claim in claims:
        prepared.append(
            {
                "claim": claim,
                "pats": _claim_patterns(claim),
                "kws": [k.lower() for k in claim.get("kws", [])],
                "found": [],
                "derived": [],
                "context_fallback": [],
            }
        )
    searched = 0
    for src in sources:
        text = src.get("text", "") or ""
        if not text:
            continue
        searched += 1
        label = src.get("label", "")
        low = text.lower()
        for pc in prepared:
            claim = pc["claim"]
            kws = pc["kws"]
            best_here: list[tuple[float, int]] = []
            for pat, strong in pc["pats"]:
                for m in pat.finditer(text):
                    a0 = max(0, m.start() - window_before)
                    b0 = min(len(text), m.end() + window_after)
                    win_low = low[a0:b0]
                    ctx = sum(1 for k in kws if k in win_low)
                    if not strong and ctx < 2:
                        continue
                    if strong and ctx < 1 and len(kws) >= 3:
                        continue
                    best_here.append((ctx * 2.0 + (3.0 if strong else 0.0), m.start()))
                    if len(best_here) > 40:
                        break
            best_here.sort(reverse=True)
            used: list[int] = []
            for score, pos in best_here:
                if any(abs(pos - u) < 250 for u in used):
                    continue
                used.append(pos)
                a0 = max(0, pos - window_before)
                b0 = min(len(text), pos + window_after)
                snippet = re.sub(r"\s+", " ", text[a0:b0]).strip()
                pc["found"].append((score, label, snippet))
                if len(used) >= 2:
                    break
            # 직접 표기가 없는 증감률·배수·반올림 금액·차액 주장: 자료 속 수치로 계산 추론
            if not best_here and len(pc["derived"]) < 3:
                c_unit = claim.get("unit")
                if c_unit in ("%", "배"):
                    for hit, snippet, calc in _derive_ratio_matches(text, claim, kws):
                        pc["derived"].append((hit, label, snippet, calc))
                elif c_unit in ("억원", "억", "조원", "조", "백만원", "만원"):
                    for hit, snippet, calc in _derive_monetary_matches(text, claim, kws):
                        pc["derived"].append((hit, label, snippet, calc))
            if not best_here and not pc["derived"] and len(pc["context_fallback"]) < 6 and searched <= 40:
                for hit, snippet in _find_context_numeric_windows(text, kws):
                    pc["context_fallback"].append((hit, label, snippet))
    results: list[dict[str, Any]] = []
    for pc in prepared:
        found = sorted(pc["found"], key=lambda t: t[0], reverse=True)[:per_claim]
        derived = sorted(pc["derived"], key=lambda t: t[0], reverse=True)[:2]
        ctx_rows = sorted(pc["context_fallback"], key=lambda t: t[0], reverse=True)[:2]
        results.append(
            {
                "raw": pc["claim"]["raw"],
                "sentence": pc["claim"]["sentence"],
                "evidence": [{"source": lbl, "snippet": snip} for _, lbl, snip in found],
                "derived": [{"source": lbl, "snippet": snip, "calc": calc} for _, lbl, snip, calc in derived],
                "context_rows": [{"source": lbl, "snippet": snip} for _, lbl, snip in ctx_rows],
                "searched": searched,
            }
        )
    return results


def format_numeric_evidence_block(results: list[dict[str, Any]]) -> list[str]:
    if not results:
        return []
    lines: list[str] = [
        "### [질의·기사 수치 직접 대조 근거 (업로드 IR·보도자료 + 공시 주석·원문 전문 전수 검색 결과)]",
        "(아래 '근거 있음' 수치는 DB에서 동일 수치가 실제 확인된 것이므로 `DB 근거 미확인`으로 분류하지 말고, 문맥(기간·항목)이 기사와 일치하는지만 판단하세요. "
        "'계산 추론'은 자료에 해당 표현이 없어도 반올림·차액·비율 계산으로 실제 공시·자료 수치와 일치함을 확인한 것입니다. "
        "반면 '동일 수치 미확인' 항목에 '실제 DB 관련 항목'이 제시되면 질의·기사 숫자가 잘못됐을 수 있으므로 실제 DB 수치와 반드시 대조하세요.)",
    ]
    for r in results:
        if r["evidence"]:
            lines.append(f"- 주장 수치 '{r['raw']}' (문장: {r['sentence']}) -> 근거 있음:")
            for ev in r["evidence"]:
                lines.append(f"    · [{ev['source']}] ...{ev['snippet']}...")
        elif r.get("derived"):
            lines.append(f"- 주장 수치 '{r['raw']}' (문장: {r['sentence']}) -> 직접 표기는 없으나 계산 추론 가능:")
            for dv in r["derived"]:
                lines.append(f"    · [계산 추론: {dv['calc']}] [{dv['source']}] ...{dv['snippet']}...")
        elif r.get("context_rows"):
            lines.append(f"- 주장 수치 '{r['raw']}' (문장: {r['sentence']}) -> 동일 수치 미확인 (아래 관련 항목의 실제 DB 수치와 대조해 수치 오류 여부 판정 필수):")
            for cr in r["context_rows"]:
                lines.append(f"    · [실제 DB 관련 항목] [{cr['source']}] ...{cr['snippet']}...")
        else:
            lines.append(f"- 주장 수치 '{r['raw']}' (문장: {r['sentence']}) -> 전수 검색 {r['searched']}건에서 동일 수치·계산 추론 근거 확인 안 됨")
    lines.append("")
    return lines


def build_selective_context(
    db: OTRDatabase,
    crypto: CryptoManager,
    *,
    stock_code: str,
    query: str,
    issue_tag: str,
    analysis: QueryAnalysis,
    decrypted_archives: list[dict[str, Any]],
    compact_mode: bool = False,
    search_scope: str = "전체 통합",
    fact_check_mode: bool = False,
    dart_client: Any = None,
) -> RetrievedContextBundle:
    """
    2단계 Python/SQLite 선별 조회:
    검색 범위(전체 통합 / 공시 / 업로드 자료 / 코멘트)에 따라 해당 DB 소스만 정확히 선별해 압축 추출합니다.
    fact_check_mode=True이면 기사 팩트체크용으로 공시·주석·재무 대조 폭을 확대하고,
    로컬 주석이 없는 핵심 매칭 공시는 Open DART 원문을 실시간 발췌·캐싱해 대조 정확도를 높입니다.
    """
    scope_norm = str(search_scope or "전체 통합").strip()
    if scope_norm not in ("전체 통합", "공시", "업로드 자료", "코멘트"):
        scope_norm = "전체 통합"

    include_disclosures = scope_norm in ("전체 통합", "공시")
    include_archives = scope_norm in ("전체 통합", "코멘트")
    include_refs = scope_norm in ("전체 통합", "업로드 자료")

    if fact_check_mode and not compact_mode:
        disc_limit = 10
        note_limit = 14
        note_chars = 2400
        arch_limit = 3
        ref_limit = 10
        snippet_chars = 2800
    else:
        disc_limit = 3 if compact_mode else (8 if scope_norm == "공시" else 5)
        note_limit = 3 if compact_mode else (10 if scope_norm == "공시" else 8)
        note_chars = 700 if compact_mode else 1500
        arch_limit = 1 if compact_mode else (8 if scope_norm == "코멘트" else 3)
        ref_limit = 2 if compact_mode else (8 if scope_norm == "업로드 자료" else 4)
        snippet_chars = 400 if compact_mode else (1600 if scope_norm == "업로드 자료" else 850)

    # 1) 관련 공시 선별 (본문 체결계약명·사건명·정정관련 공시서류제출일까지 대조해 최신 [기재정정] 우선 채택 + 관련도 순위 유지)
    disclosures: list[dict[str, Any]] = []
    disclosure_notes: list[dict[str, Any]] = []
    contract_matches: list[dict[str, Any]] = []
    contract_lines: list[str] = []
    financials: list[dict[str, Any]] = []
    if include_disclosures:
        # 1-0) 팩트체크 전용 버킷 1: 단일판매·공급계약체결 전수 정밀 매칭 + 동일 계약 최신 기재정정 기준 합산·부가세 환산표
        if fact_check_mode:
            contract_matches, contract_lines = build_factcheck_contract_matches(
                db,
                stock_code=stock_code,
                article_text=query,
                keywords=analysis.keywords,
                limit=18,
            )

        raw_disclosures = db.get_disclosures_for_retrieval(
            stock_code=stock_code,
            keywords=analysis.keywords,
            years=analysis.years,
            limit=min(30, disc_limit * 3),
        )
        notes_by_rcept: dict[str, str] = {}
        for rd in raw_disclosures:
            rno = str(rd.get("rcept_no", ""))
            if rno:
                nlist = db.get_disclosure_notes_by_rcept(rno)
                if nlist:
                    notes_by_rcept[rno] = str(nlist[0].get("content", ""))
        disclosures = deduplicate_disclosures_prefer_latest(
            raw_disclosures,
            limit=disc_limit + 6 if fact_check_mode else disc_limit,
            notes_by_rcept=notes_by_rcept,
            preserve_input_order=True,
        )
        # 팩트체크 모드: 정기보고서가 공시 목록을 독식하지 않도록 최대 3건으로 제한해 배당·계약·합병·소송 등 수시공시 보존
        if fact_check_mode and len(disclosures) > disc_limit:
            diverse_discs: list[dict[str, Any]] = []
            periodic_cnt = 0
            for d in disclosures:
                nm = str(d.get("report_nm", ""))
                if any(k in nm for k in ("사업보고서", "반기보고서", "분기보고서")):
                    if periodic_cnt >= 3:
                        continue
                    periodic_cnt += 1
                diverse_discs.append(d)
                if len(diverse_discs) >= disc_limit:
                    break
            disclosures = diverse_discs

        # 1-2) 사업보고서·반기·분기보고서 주석(Notes) 및 핵심 공시 원문 선별 (IDF 희소어 가중치 + 최신 기재정정 우선)
        raw_notes_all = db.search_disclosure_notes_for_retrieval(
            stock_code=stock_code,
            keywords=analysis.keywords,
            years=analysis.years,
            limit=min(30, note_limit * 3),
            exclude_contracts=bool(fact_check_mode and contract_matches),
        )
        raw_notes_dedup = deduplicate_notes_prefer_latest(
            raw_notes_all,
            limit=note_limit + 10 if fact_check_mode else note_limit,
            preserve_input_order=True,
        )
        # 팩트체크 모드: 다중 주장이 담긴 기사의 모든 근거(계약·연구개발·조직/인력·부문실적)를 빠짐없이 포착하도록
        # 동일 section_title 최대 2개 결산기 제한 + 미커버 키워드 최대 커버리지(Greedy Set-Cover) 재정렬 적용
        if fact_check_mode:
            pool_notes: list[dict[str, Any]] = []
            for n in raw_notes_dedup:
                pool_notes.append(n)
            # 희소 키워드(예: 난분해성·하이테크사업본부·분리막 등)가 상위 30건 밖에서 밀리지 않도록
            # 최신 정기보고서 내 특이 키워드 직접 보강 조회
            rare_kws = [
                kw for kw in (analysis.keywords or [])
                if kw and len(kw) >= 2 and kw.lower() not in {"매출", "수주", "계약", "사업", "건설", "공사", "3분기", "2026", "2025"}
            ]
            # Greedy Set-Cover: 이미 선택된 주석이 덮지 못한 새로운 키워드를 많이 포함하는 최신 주석을 우선 선별
            cov_kws: set[str] = set()
            raw_notes = []
            sec_counts: dict[str, int] = {}
            remaining = list(pool_notes)
            # 후보 문서별 키워드 집합 사전 계산
            cand_meta: list[tuple[dict[str, Any], set[str], float]] = []
            for idx_p, n in enumerate(remaining):
                blob = f"{n.get('report_nm', '')} {n.get('section_title', '')} {n.get('content', '')}".lower()
                hit_set = {kw.lower() for kw in rare_kws if kw.lower() in blob}
                rec_w = 2.0 if str(n.get("rcept_dt", "")) >= "20250101" else 0.5
                rank_w = max(0.0, 2.0 - idx_p * 0.08)
                cand_meta.append((n, hit_set, rec_w + rank_w))

            while cand_meta and len(raw_notes) < note_limit:
                best_i = -1
                best_sc = -1.0
                for ci, (n_cand, hset, base_w) in enumerate(cand_meta):
                    nm = str(n_cand.get("report_nm", ""))
                    sec = str(n_cand.get("section_title", "")).strip()
                    if any(k in nm for k in ("사업보고서", "반기보고서", "분기보고서")) and sec_counts.get(sec, 0) >= 2:
                        continue
                    new_hits = hset - cov_kws
                    overlap_hits = hset & cov_kws
                    sc = len(new_hits) * 4.0 + len(overlap_hits) * 0.35 + base_w
                    if sc > best_sc:
                        best_sc = sc
                        best_i = ci
                if best_i < 0:
                    break
                chosen_n, chosen_h, _ = cand_meta.pop(best_i)
                nm = str(chosen_n.get("report_nm", ""))
                sec = str(chosen_n.get("section_title", "")).strip()
                if any(k in nm for k in ("사업보고서", "반기보고서", "분기보고서")):
                    sec_counts[sec] = sec_counts.get(sec, 0) + 1
                raw_notes.append(chosen_n)
                cov_kws.update(chosen_h)
        else:
            raw_notes = raw_notes_dedup[:note_limit]
        disclosure_notes = [
            {
                "rcept_no": n["rcept_no"],
                "report_nm": n["report_nm"],
                "rcept_dt": n["rcept_dt"],
                "section_title": n["section_title"],
                "snippet": _extract_relevant_snippet(n["content"], analysis.keywords, max_chars=note_chars),
            }
            for n in raw_notes
        ]

        # 1-2B) 팩트체크 모드: 기사에 직원·인력·연구개발 언급 시 최신 정기보고서(최대 3건)에
        #       '임원 및 직원의 현황'·'사업본부별 인원'·'연구개발활동'·'보고서 후반부' 섹션이 없으면 DART 원문에서 실시간 보완
        if fact_check_mode and dart_client is not None and bool(getattr(dart_client, "api_key", "")):
            q_low = (query or "").lower()
            need_prefixes: list[str] = []
            if any(w in q_low for w in ("직원", "인력", "소속", "사업본부", "임원", "인원")) or re.search(r"\d{2,4}\s*명", q_low):
                need_prefixes.extend(["본문: 임원 및 직원의 현황", "본문: 사업본부별 인원·조직", "본문: 보고서 후반부"])
            if any(w in q_low for w in ("연구개발", "특화공정", "분리막", "난분해성", "특화기술")):
                need_prefixes.append("본문: 연구개발활동")
            if need_prefixes and hasattr(dart_client, "fetch_periodic_extra_sections"):
                periodic_reports = db.get_latest_periodic_reports(stock_code, limit=3)
                already_pairs = {
                    (str(n.get("rcept_no", "")), str(n.get("section_title", ""))) for n in disclosure_notes
                }
                extra_inject: list[dict[str, Any]] = []
                hc_found = False
                for rep in periodic_reports:
                    lp_rno = str(rep.get("rcept_no", ""))
                    lp_nm = str(rep.get("report_nm", ""))
                    lp_dt = str(rep.get("rcept_dt", ""))
                    existing_lp = db.get_disclosure_notes_by_rcept(lp_rno)
                    have = [str(x.get("section_title", "")) for x in existing_lp]
                    missing = [
                        pf for pf in need_prefixes
                        if not any(t.startswith(pf) for t in have)
                    ]
                    if missing:
                        try:
                            fetched_extras = dart_client.fetch_periodic_extra_sections(
                                lp_rno, lp_nm, target_titles=tuple(missing)
                            )
                            if fetched_extras:
                                db.upsert_disclosure_notes(
                                    rcept_no=lp_rno,
                                    stock_code=stock_code,
                                    report_nm=lp_nm,
                                    rcept_dt=lp_dt,
                                    sections=fetched_extras,
                                )
                                existing_lp = db.get_disclosure_notes_by_rcept(lp_rno)
                        except Exception:
                            pass
                    for ex_n in existing_lp:
                        sec_t = str(ex_n.get("section_title", ""))
                        if not any(sec_t.startswith(pf) for pf in need_prefixes):
                            continue
                        if (lp_rno, sec_t) in already_pairs:
                            continue
                        if sec_t.startswith("본문: 보고서 후반부"):
                            # 후반부 청크는 질의 키워드가 실제로 들어있을 때만 포함
                            if not any(kw.lower() in str(ex_n.get("content", "")).lower() for kw in ("직원", "사업본부")):
                                continue
                        if sec_t.startswith(("본문: 임원 및 직원", "본문: 사업본부별")):
                            hc_found = True
                        extra_inject.append(
                            {
                                "rcept_no": lp_rno,
                                "report_nm": lp_nm,
                                "rcept_dt": lp_dt,
                                "section_title": sec_t,
                                "snippet": _extract_relevant_snippet(
                                    str(ex_n.get("content", "")),
                                    list(analysis.keywords or []) + ["직원", "사업본부", "하이테크", "건축", "공공", "명"],
                                    max_chars=3200,
                                ),
                            }
                        )
                        already_pairs.add((lp_rno, sec_t))
                    if hc_found and len(extra_inject) >= 3:
                        break
                if extra_inject:
                    disclosure_notes = extra_inject[:6] + disclosure_notes

        # 1-3) 팩트체크 모드: 로컬 주석이 없는 핵심 매칭 공시(배당·잠정실적·채무보증·합병·해명·중대재해 등)는
        #      Open DART 원문을 실시간 발췌(최대 4건)해 로컬 캐시에 저장하고 컨텍스트에 즉시 포함
        if fact_check_mode and dart_client is not None and bool(getattr(dart_client, "api_key", "")):
            existing_note_rcepts = {str(n.get("rcept_no", "")) for n in disclosure_notes}
            live_added = 0
            live_notes: list[dict[str, Any]] = []
            for d in disclosures:
                if live_added >= 4:
                    break
                rno = str(d.get("rcept_no", ""))
                nm = str(d.get("report_nm", ""))
                if not rno or rno in existing_note_rcepts:
                    continue
                # 정기보고서는 별도 섹션 동기화 대상이므로 단건 공시 위주로 실시간 발췌
                if any(k in nm for k in ("사업보고서", "반기보고서", "분기보고서")):
                    continue
                local_existing = db.get_disclosure_notes_by_rcept(rno)
                if local_existing:
                    n0 = local_existing[0]
                    live_notes.append(
                        {
                            "rcept_no": n0["rcept_no"],
                            "report_nm": n0["report_nm"],
                            "rcept_dt": n0["rcept_dt"],
                            "section_title": n0["section_title"],
                            "snippet": _extract_relevant_snippet(n0["content"], analysis.keywords, max_chars=note_chars),
                        }
                    )
                    existing_note_rcepts.add(rno)
                    continue
                try:
                    excerpt = dart_client.fetch_disclosure_excerpt(
                        rno,
                        report_nm=nm,
                        max_chars=3200,
                        db=db,
                    )
                except Exception:
                    excerpt = ""
                if excerpt and excerpt.strip():
                    sec_label = f"공시 원문 발췌 | {nm[:60]}"
                    try:
                        db.upsert_disclosure_notes(
                            rcept_no=rno,
                            stock_code=stock_code,
                            report_nm=nm,
                            rcept_dt=str(d.get("rcept_dt", "")),
                            sections=[(sec_label, excerpt.strip())],
                        )
                    except Exception:
                        pass
                    live_notes.append(
                        {
                            "rcept_no": rno,
                            "report_nm": nm,
                            "rcept_dt": str(d.get("rcept_dt", "")),
                            "section_title": sec_label,
                            "snippet": _extract_relevant_snippet(excerpt.strip(), analysis.keywords, max_chars=note_chars),
                        }
                    )
                    existing_note_rcepts.add(rno)
                    live_added += 1
            if live_notes:
                disclosure_notes = (live_notes + disclosure_notes)[: (note_limit + 4)]

        # 2) 해당 기간 핵심 재무 선별
        #    팩트체크 모드에서는 기사에 단일 연도(예: 작성일 2026)가 언급되더라도 전년·과거 수치 대조를 위해 최근 5개년 전체 포함
        cur_yr = datetime.now(KST).year
        if fact_check_mode:
            base_years = {str(cur_yr - i) for i in range(5)}
            base_years.update(str(y) for y in (analysis.years or []) if str(y).isdigit())
            target_years_fin = sorted(base_years, reverse=True)
        else:
            target_years_fin = analysis.years if analysis.years else [
                str(cur_yr - i) for i in range(3 if compact_mode else 4)
            ]
        financials = db.get_financials(stock_code=stock_code, years=target_years_fin)
        if not financials:
            all_fin = db.get_financials(stock_code=stock_code)
            financials = all_fin[: (16 if compact_mode else 28)]

    # 3) 일치하는 기존 코멘트 스니펫 (공식 확정/고정 우선)
    archive_snippets: list[dict[str, Any]] = []
    if include_archives:
        matched_arch = match_similar_archives(
            query,
            decrypted_archives,
            issue_tag=issue_tag,
            top_k=arch_limit,
        )
        archive_snippets = [
            {
                "id": m.item["id"],
                "status": m.item["status"],
                "updated_at": m.item["updated_at"][:10],
                "issue_tag": m.item["issue_tag"],
                "query": m.item["query"][:180],
                "basic_comment": m.item["basic_comment"][:350],
                "risk_comment": m.item["risk_comment"][:300],
            }
            for m in matched_arch
        ]

    # 4) 일치하는 업로드 참고자료 스니펫 (실제 배포·기준일 및 배포 매체 자동 판별 + IDF 희소어·IR·수치 매칭 가중치)
    reference_snippets: list[dict[str, Any]] = []
    if include_refs:
        docs = db.list_reference_docs(crypto, include_content=True)
        scored_docs: list[tuple[float, str, dict[str, Any], str, str]] = []
        target_years = set(analysis.years or [])
        kw_pool = [kw for kw in (analysis.keywords or []) if kw]
        if not kw_pool and query.strip():
            kw_pool = [t.strip() for t in query.strip().split() if len(t.strip()) >= 2]

        q_low_ref = (query or "").lower()
        article_cites_ir = any(w in q_low_ref for w in ("ir", "기업설명회", "실적발표", "비주택", "수주 비중"))
        # 기사에 등장하는 핵심 비율·수치 토큰(예: 54.3%, 51%, 21%, 777억)을 IR/보도자료 매칭 보너스에 활용
        article_pct_tokens = list(dict.fromkeys(re.findall(r"\d+(?:\.\d+)?%", query or "")))[:12]

        prepared_docs: list[tuple[dict[str, Any], str, str, str, str]] = []
        for doc in docs:
            title_str = str(doc.get("title", ""))
            fname_str = str(doc.get("filename", ""))
            content_str = str(doc.get("content", ""))
            saved_outlet = str(doc.get("media_outlet", "") or "").strip()
            media_outlet = saved_outlet or extract_document_media_outlet(title_str, fname_str)
            text_low = f"{title_str} {fname_str} {media_outlet} {content_str}".lower()
            prepared_docs.append((doc, title_str, fname_str, media_outlet, text_low))

        # IDF 희소어 가중치 (IR 자료·명지대 MOU 보도자료·특화기술 보도자료 등 특이 키워드 매칭을 정확히 상위로 끌어올림)
        total_ref_docs = max(1, len(prepared_docs))
        ref_kw_idf: dict[str, float] = {}
        for kw in kw_pool:
            kl = kw.lower()
            df = sum(1 for _, _, _, _, tl in prepared_docs if kl in tl)
            if df > 0:
                ref_kw_idf[kl] = max(0.7, min(5.5, math.log((total_ref_docs + 1.0) / (df + 0.5)) + 0.7))

        for doc, title_str, fname_str, media_outlet, text_low in prepared_docs:
            content_str = str(doc.get("content", ""))
            title_low = f"{title_str} {fname_str}".lower()
            dtype_str = str(doc.get("doc_type", ""))
            score = 0.0
            hits = 0
            for kw in kw_pool:
                kl = kw.lower()
                w = ref_kw_idf.get(kl, 0.0)
                if w <= 0:
                    continue
                if kl in title_low:
                    score += w * 2.0
                    hits += 1
                elif kl in text_low:
                    score += w
                    hits += 1
            if fact_check_mode:
                if article_cites_ir and ("ir" in dtype_str.lower() or "ir" in title_low or "기업설명회" in title_low or "실적발표" in title_low):
                    score += 7.5
                    hits += 1
                for pct in article_pct_tokens:
                    if pct in content_str:
                        score += 3.5
                        hits += 1
            if hits <= 0:
                continue
            release_dt = extract_document_release_date(title_str, fname_str, content_str)
            if target_years and release_dt:
                if release_dt[:4] in target_years:
                    score += 4.0
                else:
                    score -= 1.2
            sort_dt = release_dt or str(doc.get("uploaded_at", ""))[:10]
            scored_docs.append((score, sort_dt, doc, release_dt, media_outlet))
        scored_docs.sort(key=lambda tup: (tup[0], tup[1]), reverse=True)

        snippet_kws = kw_pool + article_pct_tokens
        for _, _, doc, release_dt, media_outlet in scored_docs[:ref_limit]:
            reference_snippets.append(
                {
                    "id": doc["id"],
                    "title": doc["title"],
                    "doc_type": doc["doc_type"],
                    "release_date": release_dt,
                    "media_outlet": media_outlet,
                    "uploaded_at": doc["uploaded_at"][:10],
                    "snippet": _extract_relevant_snippet(
                        doc.get("content", ""), snippet_kws, max_chars=snippet_chars
                    ),
                }
            )

    # 4-B) 팩트체크 모드: 기사 수치(%·명·억원·배)를 업로드 IR·보도자료·공시 주석·공시 원문 전문에서 전수 검색한 직접 근거
    numeric_evidence: list[dict[str, Any]] = []
    if fact_check_mode:
        try:
            claims = extract_numeric_claims(query)
            if claims:
                ref_docs_for_scan = locals().get("docs") or (
                    db.list_reference_docs(crypto, include_content=True) if include_refs else []
                )

                def _gen_sources() -> Iterable[dict[str, str]]:
                    for rd in ref_docs_for_scan:
                        rd_dt = str(rd.get("doc_date") or "") or extract_document_release_date(
                            str(rd.get("title", "")), str(rd.get("filename", "")), str(rd.get("content", ""))
                        ) or str(rd.get("uploaded_at", ""))[:10]
                        yield {
                            "label": f"{rd.get('doc_type', '')} | {rd.get('title', '')} ({rd_dt})",
                            "text": str(rd.get("content", "")),
                        }
                    if not include_disclosures:
                        return
                    for nn in db.get_notes_for_scan(stock_code):
                        ndt0 = str(nn.get("rcept_dt", ""))
                        yield {
                            "label": f"{nn.get('report_nm', '')} | {nn.get('section_title', '')} (접수번호 {nn.get('rcept_no', '')}, {ndt0[:4]}-{ndt0[4:6]}-{ndt0[6:8]})",
                            "text": str(nn.get("content", "")),
                        }
                    # 공시 원문 전문(전체 공시 원문 보관 자료): 우선순위 대상 + 최근 2년 공시
                    try:
                        import dart_fulltext as _dft

                        prio: list[dict[str, Any]] = []
                        for c in contract_matches:
                            prio.append({"rcept_no": c.get("rcept_no", ""), "report_nm": c.get("report_nm", ""), "rcept_dt": c.get("rcept_dt", "")})
                        prio.extend(disclosures)
                        prio.extend(db.get_latest_periodic_reports(stock_code, limit=4))
                        since = (datetime.now(KST) - timedelta(days=730)).strftime("%Y%m%d")
                        rest = db.list_disclosures_since(stock_code, since, limit=300)
                        ordered_ft: list[dict[str, Any]] = []
                        seen_ft: set[str] = set()
                        for d0 in prio + rest:
                            rno0 = str(d0.get("rcept_no", ""))
                            if rno0 and rno0 not in seen_ft:
                                seen_ft.add(rno0)
                                ordered_ft.append(d0)
                        live_budget = 4
                        can_live = dart_client is not None and bool(getattr(dart_client, "api_key", ""))
                        for d0 in ordered_ft[:260]:
                            rno0 = str(d0.get("rcept_no", ""))
                            if not _dft.has_fulltext(rno0):
                                if can_live and live_budget > 0 and d0 in prio:
                                    live_budget -= 1
                                    try:
                                        _dft.fetch_and_store(
                                            dart_client, rno0, str(d0.get("report_nm", "")), str(d0.get("rcept_dt", "")), stock_code
                                        )
                                    except Exception:
                                        pass
                                if not _dft.has_fulltext(rno0):
                                    continue
                            loaded = _dft.load_fulltext(rno0)
                            if loaded is None:
                                continue
                            meta0, body0 = loaded
                            dt0 = str(meta0.get("rcept_dt", ""))
                            yield {
                                "label": f"{meta0.get('report_nm', '')} 원문 전문 (접수번호 {rno0}, {dt0[:4]}-{dt0[4:6]}-{dt0[6:8]})",
                                "text": body0,
                            }
                    except Exception:
                        return

                numeric_evidence = find_numeric_evidence(claims, _gen_sources())
        except Exception:
            numeric_evidence = []

    # 5) 압축 컨텍스트 문자열 조립 (선택된 검색 대상 섹션만 포함)
    lines: list[str] = []
    if scope_norm != "전체 통합":
        lines.append(
            f"[검색 대상 제한: {scope_norm} 전용] "
            f"반드시 아래 제공된 '{scope_norm}' 자료만 근거로 답변하세요. "
            "범위 외 데이터(예: 업로드 자료 검색 시 공시·재무)를 추론하거나 섞어 답변하지 마세요."
        )
        lines.append("")

    if include_disclosures:
        lines.append(LATEST_CORRECTION_RULE)
        lines.append("")
        if contract_lines:
            lines.append("### [선별 단일판매·공급계약체결 정밀 대조표 (동일 계약 최신 기재정정 기준)]")
            lines.extend(contract_lines)
            lines.append("")
        lines.append("### [선별 공시 자료 (동일 건 최신 기재정정 우선)]")
        if disclosures:
            for i, d in enumerate(disclosures, start=1):
                dt = d["rcept_dt"]
                dt_fmt = f"{dt[:4]}-{dt[4:6]}-{dt[6:8]}" if len(dt) == 8 else dt
                corr_tag = " [최신 기재정정 우선 적용]" if ("기재정정" in d["report_nm"] or "정정" in d["report_nm"]) else ""
                summary_part = f" | 요약: {d['summary']}" if d.get("summary") else ""
                lines.append(
                    f"{i}. [{dt_fmt}] {d['report_nm']}{corr_tag} (유형: {d['pblntf_ty']}, 접수번호: {d['rcept_no']}){summary_part} | DART: {d['dart_url']}"
                )
        else:
            lines.append("- 관련 공시 데이터 없음")

        lines.append("\n### [선별 사업보고서 본문·주석(Notes) 및 공시 원문 (최신 기재정정 우선)]")
        if disclosure_notes:
            for n in disclosure_notes:
                ndt = n["rcept_dt"]
                ndt_fmt = f"{ndt[:4]}-{ndt[4:6]}-{ndt[6:8]}" if len(ndt) == 8 else ndt
                corr_n = " [최신 기재정정]" if ("기재정정" in n["report_nm"] or "정정" in n["report_nm"]) else ""
                lines.append(f"- [{ndt_fmt} | {n['report_nm']}{corr_n} | {n['section_title']}]\n  {n['snippet']}")
        else:
            lines.append("- 저장된 주석 데이터 없음")

        lines.append("\n### [선별 핵심 재무 데이터]")
        if financials:
            grouped: dict[str, list[str]] = {}
            for f in financials:
                label = f"{f['period_label']} ({f['fs_div']})"
                grouped.setdefault(label, []).append(f"{f['account_nm']}: {f['amount_display']}")
            for label, metrics in grouped.items():
                lines.append(f"- {label} → " + ", ".join(metrics))
        else:
            lines.append("- 관련 재무 데이터 없음")

    if include_archives:
        lines.append("\n### [선별 코멘트 DB]")
        if archive_snippets:
            for a in archive_snippets:
                lines.append(
                    f"- [{a['status']} / {a['updated_at']} / {a['issue_tag']}] 질의: {a['query']}\n"
                    f"  · 기존 기본형: {a['basic_comment']}\n"
                    f"  · 기존 방어형: {a['risk_comment']}"
                )
        else:
            lines.append("- 일치하는 코멘트 없음")

    if include_refs:
        lines.append(
            "\n### [선별 업로드 자료 발췌 (보도자료·기획자료·IR·코멘트·기존 Q&A)] "
            "(주의: 자료의 시점은 반드시 '실제 배포·기준일'을 따르고, 과거 연도 자료를 현재 시점 팩트로 오인하지 마세요.)"
        )
        if reference_snippets:
            for r in reference_snippets:
                rel_dt = str(r.get("release_date") or "").strip()
                outlet = str(r.get("media_outlet") or "").strip()
                meta_parts: list[str] = [str(r["doc_type"])]
                if rel_dt:
                    meta_parts.append(f"실제 배포·기준일: {rel_dt}")
                if outlet:
                    meta_parts.append(f"배포 매체: {outlet}")
                meta_parts.append(
                    f"DB 업로드: {r['uploaded_at']}" + ("" if rel_dt else " (문서 내 배포일 미표기)")
                )
                lines.append(f"- [{' | '.join(meta_parts)}] {r['title']}:\n  {r['snippet']}")
        else:
            lines.append("- 일치하는 업로드 자료 없음")

    lines.extend(format_numeric_evidence_block(numeric_evidence))
    formatted = "\n".join(lines)
    est_tokens = estimate_tokens(formatted) + estimate_tokens(query) + 1200  # 시스템 프롬프트 여유치 포함

    return RetrievedContextBundle(
        analysis=analysis,
        disclosures=disclosures,
        disclosure_notes=disclosure_notes,
        contract_matches=contract_matches,
        numeric_evidence=numeric_evidence,
        financials=financials,
        archive_snippets=archive_snippets,
        reference_snippets=reference_snippets,
        formatted_context=formatted,
        estimated_input_tokens=est_tokens,
        exceeds_token_warning=est_tokens > MAX_INPUT_TOKEN_WARNING,
        compact_mode=compact_mode,
    )
