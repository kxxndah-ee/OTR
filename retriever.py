"""
OTR (On The Record) 토큰 절감 선별 조회 및 중복 질의 사전 매칭 모듈.

1. [0단계 — 무료 로컬 매칭]: AI 호출 전 답변 아카이브에서 키워드가 겹치는 기존 답변 상위 3건 즉시 추출
2. [1단계 — Flash 분석 / 로컬 폴백]: 질의에서 검색 키워드·연도·분기·공시유형·리스크 민감도를 JSON으로 추출
3. [2단계 — Python/SQLite 선별 조회]: DB 전체를 절대 넘기지 않고 관련 공시 상위 5건 + 해당 기간 재무 +
   일치하는 아카이브·참고자료 스니펫만 압축 구성 + 30,000토큰 초과 사전 경고
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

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
    """참고자료 원문 전체 대신 키워드가 밀집된 구간 스니펫만 압축 추출합니다."""
    if not content:
        return ""
    if len(content) <= max_chars:
        return content

    lower = content.lower()
    _noise = {"코오롱글로벌", "코오롱", "글로벌", "당사", "회사", "기업", "기자", "기사", "보도"}
    eff_kws = [kw.lower() for kw in keywords if kw and kw.lower() not in _noise]
    if not eff_kws:
        eff_kws = [kw.lower() for kw in keywords if kw]

    # 팩트체크 등 긴 컨텍스트(>= 1800자)에서는 서로 떨어진 2개 핵심 구간을 함께 발췌해 표·수치 누락 방지
    if max_chars >= 1800 and len(content) > max_chars + 400 and eff_kws:
        half = max_chars // 2
        step = 200
        windows: list[tuple[int, int]] = []
        for start in range(0, max(1, len(content) - half + 1), step):
            w = lower[start : start + half]
            hits = sum(1 for kw in eff_kws if kw in w)
            if hits > 0:
                windows.append((hits, start))
        if windows:
            windows.sort(key=lambda pair: (pair[0], -pair[1]), reverse=True)
            pos1 = windows[0][1]
            pos2 = -1
            for _, cand_pos in windows[1:]:
                if abs(cand_pos - pos1) >= half:
                    pos2 = cand_pos
                    break
            if pos2 >= 0:
                p_first, p_second = sorted((pos1, pos2))
                s1 = content[p_first : p_first + half].strip()
                s2 = content[p_second : p_second + half].strip()
                pre1 = "..." if p_first > 0 else ""
                suf2 = "..." if (p_second + half) < len(content) else ""
                return f"{pre1}{s1}\n[...중략...]\n{s2}{suf2}"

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
    "모듈러",
    "하늘채",
    "대표이사",
    "최대주주",
    "엠오디",
    "엘에스아이",
)


def extract_factcheck_keywords(
    article_title: str,
    article_body: str,
    focus_request: str = "",
    *,
    extra_keywords: list[str] | None = None,
    max_keywords: int = 24,
) -> list[str]:
    """
    기사 제목·요청내용·본문 전체에서 공시·주석 대조에 필요한 핵심 키워드(사업명·재무항목·공시유형·고유명사)를
    앞부분 절단 없이 폭넓게 추출합니다.
    """
    merged: list[str] = []
    seen: set[str] = set()

    def _is_non_search_token(tok: str) -> bool:
        if len(tok) < 2:
            return True
        if tok in _FACTCHECK_NOISE_WORDS or tok in _STOPWORDS:
            return True
        # 순수 1~3자리 숫자 또는 금액 표기('300억원', '12조', '3조원') 제외
        if tok.isdigit() and len(tok) < 4:
            return True
        if re.fullmatch(r"\d+(?:조|억|만|천|백만|원|억원|조원|만원|개월|년|월|일|건|배|곳)", tok):
            return True
        # 한국어 서술어 어미(동사/형용사 활용형) 제외 -> 고유명사·명사 위주 보존
        if re.search(r"(했다|였다|됐다|이다|이었다|었고|졌다|있다|없다|한다|된다|하며|하고|에서|으로|까지|부터)$", tok):
            return True
        return False

    def _add(tok: str) -> None:
        clean = (tok or "").strip().lower()
        if _is_non_search_token(clean):
            return
        if clean not in seen:
            seen.add(clean)
            merged.append(clean)

    # 1) Flash 분석 키워드 및 사용자 요청내용 키워드 최우선 반영
    for kw in extra_keywords or []:
        _add(kw)
    for tok in tokenize_korean_query(focus_request or ""):
        _add(tok)

    # 2) 본문 전체에 등장하는 핵심 재무·공시 도메인 용어 우선 포착
    full_low = f"{article_title or ''}\n{focus_request or ''}\n{article_body or ''}".lower()
    for dterm in _FACTCHECK_DOMAIN_PRIORITY_TERMS:
        if dterm in full_low:
            _add(dterm)

    # 3) 제목 키워드
    for tok in tokenize_korean_query(article_title or ""):
        _add(tok)

    # 4) 본문 전체에서 빈도·고유명사(현장명·프로젝트명·자회사명 등) 상위 토큰 추출
    body_tokens = tokenize_korean_query((article_body or "")[:8000])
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
        key=lambda t: (freq[t] >= 2, len(t) >= 3, freq[t], -first_pos[t]),
        reverse=True,
    )
    for tok in ranked_body:
        _add(tok)
        if len(merged) >= max_keywords:
            break

    return merged[:max_keywords]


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
        disc_limit = 12
        note_limit = 14
        note_chars = 2400
        arch_limit = 3
        ref_limit = 5
        snippet_chars = 1000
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
    financials: list[dict[str, Any]] = []
    if include_disclosures:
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

        # 1-2) 사업보고서·반기·분기보고서 주석(Notes) 및 핵심 공시 원문 선별 (최신 기재정정 우선 + 관련도 순위 유지)
        raw_notes_all = db.search_disclosure_notes_for_retrieval(
            stock_code=stock_code,
            keywords=analysis.keywords,
            years=analysis.years,
            limit=min(30, note_limit * 3),
        )
        raw_notes_dedup = deduplicate_notes_prefer_latest(
            raw_notes_all,
            limit=note_limit + 10 if fact_check_mode else note_limit,
            preserve_input_order=True,
        )
        # 팩트체크 모드: 동일 주석 제목이 5~6개 분기에 걸쳐 반복 점유하지 않도록 동일 section_title 최대 2개 결산기까지만 포함
        if fact_check_mode:
            raw_notes: list[dict[str, Any]] = []
            sec_counts: dict[str, int] = {}
            for n in raw_notes_dedup:
                nm = str(n.get("report_nm", ""))
                sec = str(n.get("section_title", "")).strip()
                if any(k in nm for k in ("사업보고서", "반기보고서", "분기보고서")):
                    if sec_counts.get(sec, 0) >= 2:
                        continue
                    sec_counts[sec] = sec_counts.get(sec, 0) + 1
                raw_notes.append(n)
                if len(raw_notes) >= note_limit:
                    break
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

    # 4) 일치하는 업로드 참고자료 스니펫 (실제 배포·기준일 및 배포 매체 자동 판별 + 연도·최신순 우선 정렬)
    reference_snippets: list[dict[str, Any]] = []
    if include_refs:
        docs = db.list_reference_docs(crypto, include_content=True)
        scored_docs: list[tuple[float, str, dict[str, Any], str, str]] = []
        target_years = set(analysis.years or [])
        kw_pool = [kw for kw in (analysis.keywords or []) if kw]
        if not kw_pool and query.strip():
            kw_pool = [t.strip() for t in query.strip().split() if len(t.strip()) >= 2]
        for doc in docs:
            title_str = str(doc.get("title", ""))
            fname_str = str(doc.get("filename", ""))
            content_str = str(doc.get("content", ""))
            saved_outlet = str(doc.get("media_outlet", "") or "").strip()
            media_outlet = saved_outlet or extract_document_media_outlet(title_str, fname_str)
            text_low = f"{title_str} {fname_str} {media_outlet} {content_str}".lower()
            hits = sum(1 for kw in kw_pool if kw and kw.lower() in text_low)
            if hits <= 0:
                continue
            release_dt = extract_document_release_date(title_str, fname_str, content_str)
            score = float(hits)
            if target_years and release_dt:
                if release_dt[:4] in target_years:
                    score += 5.0
                else:
                    score -= 1.5
            sort_dt = release_dt or str(doc.get("uploaded_at", ""))[:10]
            scored_docs.append((score, sort_dt, doc, release_dt, media_outlet))
        scored_docs.sort(key=lambda tup: (tup[0], tup[1]), reverse=True)

        for _, _, doc, release_dt, media_outlet in scored_docs[:ref_limit]:
            reference_snippets.append(
                {
                    "title": doc["title"],
                    "doc_type": doc["doc_type"],
                    "release_date": release_dt,
                    "media_outlet": media_outlet,
                    "uploaded_at": doc["uploaded_at"][:10],
                    "snippet": _extract_relevant_snippet(
                        doc.get("content", ""), kw_pool, max_chars=snippet_chars
                    ),
                }
            )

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

    formatted = "\n".join(lines)
    est_tokens = estimate_tokens(formatted) + estimate_tokens(query) + 1200  # 시스템 프롬프트 여유치 포함

    return RetrievedContextBundle(
        analysis=analysis,
        disclosures=disclosures,
        disclosure_notes=disclosure_notes,
        financials=financials,
        archive_snippets=archive_snippets,
        reference_snippets=reference_snippets,
        formatted_context=formatted,
        estimated_input_tokens=est_tokens,
        exceeds_token_warning=est_tokens > MAX_INPUT_TOKEN_WARNING,
        compact_mode=compact_mode,
    )
