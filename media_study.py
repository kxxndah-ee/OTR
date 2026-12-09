"""
OTR (On The Record) 더벨(thebell)·딜사이트(dealsite) 기사 스터디 및 공시 이슈 스크리닝 모듈.

기능:
1. 네이버 뉴스 오픈 API(NAVER_CLIENT_ID/SECRET 설정 시) 또는 공개 RSS(Google News RSS)를 통해
   네이버 노출 더벨·딜사이트의 대상 기업 관련 최신 기사 메타데이터(제목·요약·링크·날짜) 수집
   (CAPTCHA·우회 기법 미사용, 표준 API/RSS만 사용)
2. 더벨·딜사이트 자본시장 전문지 특유의 취재 문법(사업보고서·단일판매공급계약체결·PF·유동성·원가율·지배구조 등)
   체크리스트를 기본 내장하고, 수집된 실제 기사·수동 입력 기사와 결합해 스터디 프로파일 생성
3. 신규 공시 중 이슈·질의 가능성이 높은 핵심 공시(사업보고서, 단일판매·공급계약체결, 채무보증 등) 자동 판별
"""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Optional
from urllib.parse import quote_plus

import requests

from config import get_secret

# 더벨·딜사이트 자본시장 전문지 핵심 취재 포인트 (내장 스터디 프레임워크)
THEBELL_DEALSITE_PLAYBOOK = """[더벨(thebell)·딜사이트(dealsite) 건설·종합기업 공시 취재 핵심 체크포인트]

1. 사업보고서 / 반기·분기보고서 (정기공시) 집중 점검 포인트
   - [수익성·원가율] 매출 외형 대비 원가율 상승 여부, 도급증액 반영 시점, 영업이익률 변동 원인
   - [미청구공사·운전자본] 미청구공사·공사미수금·매출채권 증감 추이 및 대손충당금 적립 수준
   - [재무건전성·유동성] 부채비율, 순차입금, 1년 내 만기 도래 단기차입금·회사채 규모 대비 현금성자산(유동성 커버리지), 이자보상배율
   - [PF 우발채무·책임준공] PF 지급보증·채무인수·자금보충·책임준공 미이행 약정 규모, 브릿지론→본PF 전환 현황, 미분양 사업장 리스크
   - [수주잔고·사업 포트폴리오] 주택 vs 비주택(하이테크·산업플랜트·풍력·인프라) 수주잔고 비중 변화 ('탈주택' 오독 프레임 차단 필수)
   - [특수관계자·지배구조·소송] 계열사 내부거래·지분 변동·계류 중인 소송·하자보수충당부채 변동

2. 단일판매·공급계약체결 (및 정정/해지 공시) 집중 점검 포인트
   - [규모·매출기여] 최근 매출액 대비 계약금액 비율, 계약기간(매출 인식 속도), 착공·인도 조건
   - [수익성·계약조건] 계약금/선급금 유무, 공사대금 회수 안정성, 저가 수주·원가 상승 리스크 여부
   - [계약상대방] 발주처 신용도, 특수관계인(계열사·관계사·자체 PFV) 거래 여부
   - [정정·해지 공시] 계약기간 연장(착공·분양 지연 신호?), 계약금액 감액/증액(도급증액 vs 물량 축소), 계약 해지 사유

3. 기타 고관심 공시 (채무보증·담보제공·차입·잠정실적·유상증자·사채·조회공시)
   - 자금조달 목적(운영자금 vs 채무상환), 조달 금리 수준, 신용등급 및 재무구조에 미치는 영향
   - 잠정실적·손익구조 30% 변동 시 일회성 손실(대손·충당금·평가손) 반영 여부 및 향후 턴어라운드 시점
"""

# 신규 공시 자동 이슈 스크리닝 규칙: (키워드 리스트, 중요도, 감시 사유)
ISSUE_WATCH_RULES: list[tuple[list[str], str, str]] = [
    (
        ["사업보고서", "반기보고서", "분기보고서"],
        "높음",
        "정기공시(사업/반기/분기보고서) — 더벨·딜사이트 원가율·미청구공사·PF우발채무·유동성 집중 점검 대상",
    ),
    (
        ["단일판매", "공급계약체결", "공급계약"],
        "높음",
        "단일판매·공급계약 공시 — 계약규모·발주처·정정(기간연장/금액변동)·비주택 포트폴리오 비중 질의 예상",
    ),
    (
        ["채무보증", "담보제공", "책임준공", "자금보충", "pf"],
        "높음",
        "PF·채무보증·담보 관련 공시 — 우발채무 및 신용·유동성 리스크 질의 고위험",
    ),
    (
        ["영업(잠정)실적", "잠정실적", "매출액또는손익구조", "손익구조"],
        "높음",
        "실적·손익구조 변동 공시 — 수익성·원가율·일회성 비용 및 가이던스 질의 집중",
    ),
    (
        ["유상증자", "전환사채", "신주인수권부사채", "단기차입금", "사채발행", "주요사항보고서"],
        "높음",
        "자금조달·주요사항 공시 — 차환 부담·재무구조 개선·지분 희석 질의 예상",
    ),
    (
        ["소송", "횡령", "배임", "조회공시", "공정거래", "과징금", "영업정지", "행정처분", "신용등급"],
        "높음",
        "법무·제재·조회공시 — 평판·리스크 관리 대응 최우선 공시",
    ),
    (
        ["최대주주변경", "대표이사변경", "임원변동", "합병", "분할", "영업양수도", "타법인주식"],
        "중간",
        "지배구조·경영진·M&A 공시 — 계열 전략 및 재무 영향 질의 가능",
    ),
]


def classify_disclosure_watch(report_nm: str, pblntf_ty: str = "") -> tuple[bool, str, str]:
    """
    공시명과 유형을 분석해 (이슈 감시 여부, 위험도('높음'|'중간'|'낮음'), 사유)를 반환합니다.
    """
    nm_low = (report_nm or "").lower()
    is_correction = "정정" in nm_low or "기재정정" in nm_low

    for keywords, severity, reason in ISSUE_WATCH_RULES:
        if any(kw.lower() in nm_low for kw in keywords):
            if is_correction and any(k in nm_low for k in ("단일판매", "공급계약", "사업보고서", "채무보증")):
                return True, "높음", f"[정정공시 주의] {reason}"
            return True, severity, reason

    if pblntf_ty in ("정기공시", "주요사항보고"):
        return True, "중간", f"{pblntf_ty} — 자본시장 전문지 후속 확인 가능성 있음"
    return False, "낮음", ""


def _strip_html(raw: str) -> str:
    text = html.unescape(raw or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _parse_pubdate(raw: str) -> str:
    if not raw:
        return ""
    try:
        dt = parsedate_to_datetime(raw)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return raw[:10]


@dataclass
class MediaFetchReport:
    ok: bool
    source_used: str
    fetched_count: int
    inserted_count: int
    message: str


def fetch_thebell_dealsite_articles(
    company_name: str,
    max_per_outlet: int = 12,
) -> tuple[list[dict[str, Any]], str]:
    """
    네이버 뉴스 오픈 API(설정 시) 또는 공개 Google News RSS를 사용해
    더벨(thebell)·딜사이트(dealsite)의 대상 기업 기사를 수집합니다.
    """
    naver_id = get_secret("NAVER_CLIENT_ID")
    naver_secret = get_secret("NAVER_CLIENT_SECRET")

    if naver_id and naver_secret:
        items = _fetch_via_naver_api(company_name, naver_id, naver_secret, max_per_outlet=max_per_outlet)
        if items:
            return items, "네이버 뉴스 오픈 API"

    items = _fetch_via_google_news_rss(company_name, max_per_outlet=max_per_outlet)
    return items, "공개 뉴스 RSS (더벨·딜사이트 필터)"


def _fetch_via_naver_api(
    company_name: str,
    client_id: str,
    client_secret: str,
    max_per_outlet: int = 12,
) -> list[dict[str, Any]]:
    url = "https://openapi.naver.com/v1/search/news.json"
    headers = {
        "X-Naver-Client-Id": client_id,
        "X-Naver-Client-Secret": client_secret,
    }
    collected: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for outlet_name, domain_hint in [("더벨", "thebell.co.kr"), ("딜사이트", "dealsite.co.kr")]:
        params = {
            "query": f"{company_name} {outlet_name}",
            "display": min(30, max_per_outlet * 2),
            "sort": "date",
        }
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=12)
            if resp.status_code != 200:
                continue
            data = resp.json()
        except Exception:
            continue

        count = 0
        for row in data.get("items", []):
            orig = str(row.get("originallink") or row.get("link") or "").strip()
            link = str(row.get("link") or orig).strip()
            title = _strip_html(row.get("title", ""))
            desc = _strip_html(row.get("description", ""))
            if not title or link in seen_urls:
                continue
            # 해당 언론사 도메인 또는 기사 텍스트에 언론사명이 포함된 결과만 유지
            if domain_hint not in orig.lower() and outlet_name not in title and outlet_name not in desc:
                continue
            seen_urls.add(link)
            collected.append(
                {
                    "outlet": outlet_name,
                    "title": title,
                    "snippet": desc,
                    "url": link,
                    "published_at": _parse_pubdate(str(row.get("pubDate", ""))),
                    "source_type": "naver_api",
                }
            )
            count += 1
            if count >= max_per_outlet:
                break

    return collected


def _fetch_via_google_news_rss(company_name: str, max_per_outlet: int = 12) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    headers = {"User-Agent": "OTR-PR-Monitor/1.0"}

    queries = [
        ("더벨", f'"{company_name}" (더벨 OR site:thebell.co.kr)'),
        ("딜사이트", f'"{company_name}" (딜사이트 OR site:dealsite.co.kr)'),
    ]

    for outlet_name, q in queries:
        rss_url = f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=ko&gl=KR&ceid=KR:ko"
        try:
            resp = requests.get(rss_url, headers=headers, timeout=12)
            if resp.status_code != 200:
                continue
            root = ET.fromstring(resp.content)
        except Exception:
            continue

        count = 0
        for item in root.findall(".//item"):
            raw_title = _strip_html(item.findtext("title") or "")
            link = (item.findtext("link") or "").strip()
            desc = _strip_html(item.findtext("description") or "")
            pub_dt = _parse_pubdate(item.findtext("pubDate") or "")
            source_el = item.find("source")
            source_name = _strip_html(source_el.text if source_el is not None and source_el.text else "")

            # 제목 뒤 " - 언론사명" 정리
            clean_title = re.sub(r"\s*-\s*(더벨|thebell|딜사이트|dealsite).*$", "", raw_title, flags=re.I).strip()
            if not clean_title or clean_title in seen_titles:
                continue

            # 더벨/딜사이트 매체 확인
            check_blob = f"{raw_title} {source_name} {desc}".lower()
            if outlet_name == "더벨" and not any(k in check_blob for k in ("더벨", "thebell")):
                continue
            if outlet_name == "딜사이트" and not any(k in check_blob for k in ("딜사이트", "dealsite")):
                continue

            seen_titles.add(clean_title)
            collected.append(
                {
                    "outlet": outlet_name,
                    "title": clean_title,
                    "snippet": desc[:350],
                    "url": link,
                    "published_at": pub_dt,
                    "source_type": "rss",
                }
            )
            count += 1
            if count >= max_per_outlet:
                break

    return collected


def build_media_study_context(
    articles: list[dict[str, Any]],
    study_summary: str = "",
    max_articles: int = 12,
) -> str:
    """AI 브리핑 프롬프트에 넣을 더벨·딜사이트 스터디 컨텍스트를 압축 구성합니다."""
    parts = [THEBELL_DEALSITE_PLAYBOOK.strip()]
    if study_summary.strip():
        parts.append("\n[당사 대상 더벨·딜사이트 최근 기사 스터디 요약]\n" + study_summary.strip())
    if articles:
        lines = ["\n[최근 수집된 더벨·딜사이트 기사 헤드라인]"]
        for a in articles[:max_articles]:
            dt = a.get("published_at") or "-"
            outlet = a.get("outlet") or "매체"
            title = a.get("title") or ""
            snip = (a.get("snippet") or "")[:140]
            lines.append(f"- [{dt} | {outlet}] {title}" + (f" ({snip})" if snip else ""))
        parts.append("\n".join(lines))
    return "\n".join(parts)
