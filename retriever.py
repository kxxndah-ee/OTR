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


def _extract_relevant_snippet(content: str, keywords: list[str], max_chars: int = 700) -> str:
    """참고자료 원문 전체 대신 키워드가 밀집된 구간 스니펫만 압축 추출합니다."""
    if not content:
        return ""
    if len(content) <= max_chars:
        return content

    lower = content.lower()
    best_pos = 0
    best_hits = -1
    step = 200
    for start in range(0, max(1, len(content) - max_chars + 1), step):
        window = lower[start : start + max_chars]
        hits = sum(1 for kw in keywords if kw and kw.lower() in window)
        if hits > best_hits:
            best_hits = hits
            best_pos = start
            if hits == len(keywords) and hits > 0:
                break

    snippet = content[best_pos : best_pos + max_chars].strip()
    prefix = "..." if best_pos > 0 else ""
    suffix = "..." if (best_pos + max_chars) < len(content) else ""
    return f"{prefix}{snippet}{suffix}"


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
) -> RetrievedContextBundle:
    """
    2단계 Python/SQLite 선별 조회:
    관련 공시 상위 5건(축소 시 3건) + 해당 기간 핵심 재무 + 관련 아카이브·참고자료 스니펫만 압축 추출합니다.
    """
    disc_limit = 3 if compact_mode else 5
    note_limit = 3 if compact_mode else 8
    note_chars = 700 if compact_mode else 1500
    arch_limit = 1 if compact_mode else 3
    ref_limit = 2 if compact_mode else 4
    snippet_chars = 400 if compact_mode else 850

    # 1) 관련 공시 선별
    disclosures = db.get_disclosures_for_retrieval(
        stock_code=stock_code,
        keywords=analysis.keywords,
        years=analysis.years,
        limit=disc_limit,
    )

    # 1-2) 사업보고서·반기·분기보고서 주석(Notes) 및 핵심 공시 원문 선별
    raw_notes = db.search_disclosure_notes_for_retrieval(
        stock_code=stock_code,
        keywords=analysis.keywords,
        years=analysis.years,
        limit=note_limit,
    )
    disclosure_notes: list[dict[str, Any]] = [
        {
            "rcept_no": n["rcept_no"],
            "report_nm": n["report_nm"],
            "rcept_dt": n["rcept_dt"],
            "section_title": n["section_title"],
            "snippet": _extract_relevant_snippet(n["content"], analysis.keywords, max_chars=note_chars),
        }
        for n in raw_notes
    ]

    # 2) 해당 기간 핵심 재무 선별 (연도 미지정 시 최근 3개년 또는 축소 모드 2개년)
    cur_yr = datetime.now(KST).year
    target_years = analysis.years if analysis.years else [
        str(cur_yr - i) for i in range(3 if compact_mode else 4)
    ]
    financials = db.get_financials(stock_code=stock_code, years=target_years)
    if not financials:
        # 지정 연도 데이터가 없으면 DB에 있는 최신 재무 일부 조회
        all_fin = db.get_financials(stock_code=stock_code)
        financials = all_fin[: (16 if compact_mode else 28)]

    # 3) 일치하는 기존 아카이브 스니펫 (공식 확정/고정 우선)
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

    # 4) 일치하는 업로드 참고자료 스니펫
    docs = db.list_reference_docs(crypto, include_content=True)
    scored_docs: list[tuple[int, dict[str, Any]]] = []
    for doc in docs:
        text_low = (doc.get("title", "") + " " + doc.get("content", "")).lower()
        hits = sum(1 for kw in analysis.keywords if kw and kw.lower() in text_low)
        if hits > 0:
            scored_docs.append((hits, doc))
    scored_docs.sort(key=lambda pair: pair[0], reverse=True)

    reference_snippets: list[dict[str, Any]] = []
    for _, doc in scored_docs[:ref_limit]:
        reference_snippets.append(
            {
                "title": doc["title"],
                "doc_type": doc["doc_type"],
                "uploaded_at": doc["uploaded_at"][:10],
                "snippet": _extract_relevant_snippet(
                    doc.get("content", ""), analysis.keywords, max_chars=snippet_chars
                ),
            }
        )

    # 5) 압축 컨텍스트 문자열 조립
    lines: list[str] = []
    lines.append("### [선별 공시 자료 (상위 최대 5건)]")
    if disclosures:
        for i, d in enumerate(disclosures, start=1):
            dt = d["rcept_dt"]
            dt_fmt = f"{dt[:4]}-{dt[4:6]}-{dt[6:8]}" if len(dt) == 8 else dt
            summary_part = f" | 요약: {d['summary']}" if d.get("summary") else ""
            lines.append(
                f"{i}. [{dt_fmt}] {d['report_nm']} (유형: {d['pblntf_ty']}){summary_part} | DART: {d['dart_url']}"
            )
    else:
        lines.append("- 관련 공시 데이터 없음")

    lines.append("\n### [선별 사업보고서·분기보고서 주석(Notes) 및 공시 원문]")
    if disclosure_notes:
        for n in disclosure_notes:
            ndt = n["rcept_dt"]
            ndt_fmt = f"{ndt[:4]}-{ndt[4:6]}-{ndt[6:8]}" if len(ndt) == 8 else ndt
            lines.append(f"- [{ndt_fmt} | {n['report_nm']} | {n['section_title']}]\n  {n['snippet']}")
    else:
        lines.append("- 저장된 주석 데이터 없음 (Data Upload 및 이슈 브리핑 탭에서 DART 동기화 시 자동 구축)")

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

    lines.append("\n### [참고 가능한 기존 답변 아카이브]")
    if archive_snippets:
        for a in archive_snippets:
            lines.append(
                f"- [{a['status']} / {a['updated_at']} / {a['issue_tag']}] 질의: {a['query']}\n"
                f"  · 기존 기본형: {a['basic_comment']}\n"
                f"  · 기존 방어형: {a['risk_comment']}"
            )
    else:
        lines.append("- 일치하는 기존 아카이브 없음")

    lines.append("\n### [참고 자료 발췌 (IR·보도자료·기존 Q&A)]")
    if reference_snippets:
        for r in reference_snippets:
            lines.append(f"- [{r['doc_type']}] {r['title']} ({r['uploaded_at']}):\n  {r['snippet']}")
    else:
        lines.append("- 일치하는 업로드 참고자료 없음")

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
