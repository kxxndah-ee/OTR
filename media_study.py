"""
OTR (On The Record) 4대 핵심 언론(더벨·딜사이트·한국경제·매일경제) 기사 스터디 및 공시 이슈 스크리닝 모듈.

기능:
1. 네이버 뉴스 오픈 API(NAVER_CLIENT_ID/SECRET 설정 시) 또는 공개 뉴스 RSS를 통해
   더벨(thebell), 딜사이트(dealsite), 한국경제(hankyung), 매일경제(mk)의 대상 기업 최신 기사 수집
2. 4대 매체의 자본시장·산업·재무 취재 체크리스트를 기본 내장하고, 수집 기사와 결합해 스터디 프로파일 생성
3. 신규 공시 중 언론 이슈 및 질의 가능성이 높은 핵심 공시(사업보고서, 단일판매·공급계약체결, PF 등) 자동 판별
"""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote_plus

import requests

from config import get_secret

TARGET_MEDIA_OUTLETS: list[tuple[str, str, str]] = [
    ("더벨", "thebell.co.kr", '(더벨 OR site:thebell.co.kr)'),
    ("딜사이트", "dealsite.co.kr", '(딜사이트 OR site:dealsite.co.kr)'),
    ("한국경제", "hankyung.com", '(한국경제 OR 한경 OR site:hankyung.com)'),
    ("매일경제", "mk.co.kr", '(매일경제 OR 매경 OR site:mk.co.kr)'),
]

MEDIA_PLAYBOOK_4_OUTLETS = """[4대 핵심 언론(더벨·딜사이트·한국경제·매일경제) 건설·종합기업 취재 체크포인트]

1. 더벨(thebell) · 딜사이트(dealsite) — 자본시장·IB·신용·재무 심층 관점
   - [사업보고서·정기공시] 원가율 추이, 미청구공사·공사미수금 및 대손충당금 적립 수준, 영업이익률 변동
   - [유동성·차입] 부채비율, 순차입금, 1년 내 만기 단기차입금·회사채 대비 현금성자산, 이자보상배율, 차환 리스크
   - [PF 우발채무] PF 지급보증·채무인수·자금보충·책임준공 미이행 약정 규모, 브릿지론->본PF 전환, 미분양 사업장
   - [단일판매·공급계약 정정] 계약기간 연장(착공·분양 지연 여부), 계약금액 감액/해지, 발주처 신용도 및 특수관계인 거래

2. 한국경제(한경) · 매일경제(매경) — 산업·부동산·기업전략·시장 반응 관점
   - [사업 포트폴리오] 주택 경기 대응 전략, 비주택(하이테크·산업플랜트·풍력·인프라) 수주 확대 성과
     (주의: '탈주택', '주택사업 축소' 오독 프레임을 차단하고 '균형 잡힌 포트폴리오 다각화' 기조 유지)
   - [수주·실적 모멘텀] 대형 단일판매·공급계약의 최근 매출액 대비 비중, 수익성(마진), 중장기 실적 기여 시점
   - [대외 신뢰·리스크] 신용등급 전망, 그룹 계열 시너지 및 지배구조, 안전·품질·하자·소송 이슈 대응
"""

# 신규 공시 자동 이슈 스크리닝 규칙: (키워드 리스트, 중요도, 감시 사유)
ISSUE_WATCH_RULES: list[tuple[list[str], str, str]] = [
    (
        ["사업보고서", "반기보고서", "분기보고서"],
        "높음",
        "정기공시(사업/반기/분기보고서) — 4대 매체 원가율·미청구공사·PF우발채무·유동성 집중 점검 대상",
    ),
    (
        ["단일판매", "공급계약체결", "공급계약"],
        "높음",
        "단일판매·공급계약 공시 — 계약규모·발주처·정정(기간연장/금액변동)·포트폴리오 비중 질의 예상",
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
    """공시명과 유형을 분석해 (이슈 감시 여부, 위험도('높음'|'중간'|'낮음'), 사유)를 반환합니다."""
    nm_low = (report_nm or "").lower()
    is_correction = "정정" in nm_low or "기재정정" in nm_low

    for keywords, severity, reason in ISSUE_WATCH_RULES:
        if any(kw.lower() in nm_low for kw in keywords):
            if is_correction and any(k in nm_low for k in ("단일판매", "공급계약", "사업보고서", "채무보증")):
                return True, "높음", f"[정정공시 주의] {reason}"
            return True, severity, reason

    if pblntf_ty in ("정기공시", "주요사항보고"):
        return True, "중간", f"{pblntf_ty} — 주요 경제지·자본시장 매체 후속 확인 가능성 있음"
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


def fetch_target_media_articles(
    company_name: str,
    max_per_outlet: int = 8,
) -> tuple[list[dict[str, Any]], str]:
    """
    네이버 뉴스 오픈 API(설정 시) 또는 공개 Google News RSS를 사용해
    더벨·딜사이트·한국경제·매일경제 4대 매체의 대상 기업 기사를 수집합니다.
    """
    naver_id = get_secret("NAVER_CLIENT_ID")
    naver_secret = get_secret("NAVER_CLIENT_SECRET")

    if naver_id and naver_secret:
        items = _fetch_via_naver_api(company_name, naver_id, naver_secret, max_per_outlet=max_per_outlet)
        if items:
            return items, "네이버 뉴스 오픈 API (더벨·딜사이트·한국경제·매일경제)"

    items = _fetch_via_google_news_rss(company_name, max_per_outlet=max_per_outlet)
    return items, "공개 뉴스 RSS (더벨·딜사이트·한국경제·매일경제)"


# 하위 호환 별칭
fetch_thebell_dealsite_articles = fetch_target_media_articles
THEBELL_DEALSITE_PLAYBOOK = MEDIA_PLAYBOOK_4_OUTLETS


def _fetch_via_naver_api(
    company_name: str,
    client_id: str,
    client_secret: str,
    max_per_outlet: int = 8,
) -> list[dict[str, Any]]:
    url = "https://openapi.naver.com/v1/search/news.json"
    headers = {
        "X-Naver-Client-Id": client_id,
        "X-Naver-Client-Secret": client_secret,
    }
    collected: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for outlet_name, domain_hint, _ in TARGET_MEDIA_OUTLETS:
        params = {
            "query": f"{company_name} {outlet_name}",
            "display": min(30, max_per_outlet * 3),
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


def _fetch_via_google_news_rss(company_name: str, max_per_outlet: int = 8) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    headers = {"User-Agent": "OTR-PR-Monitor/1.0"}

    outlet_match_tokens = {
        "더벨": ("더벨", "thebell"),
        "딜사이트": ("딜사이트", "dealsite"),
        "한국경제": ("한국경제", "한경", "hankyung"),
        "매일경제": ("매일경제", "매경", "mk.co.kr"),
    }

    for outlet_name, _, query_clause in TARGET_MEDIA_OUTLETS:
        q = f'"{company_name}" {query_clause}'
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

            clean_title = re.sub(
                r"\s*-\s*(더벨|thebell|딜사이트|dealsite|한국경제|한경닷컴|매일경제|매경).*$",
                "",
                raw_title,
                flags=re.I,
            ).strip()
            if not clean_title or clean_title in seen_titles:
                continue

            check_blob = f"{raw_title} {source_name} {desc}".lower()
            tokens = outlet_match_tokens[outlet_name]
            if not any(tok in check_blob for tok in tokens):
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
    max_articles: int = 16,
) -> str:
    """AI 브리핑 프롬프트에 넣을 4대 매체(더벨·딜사이트·한국경제·매일경제) 스터디 컨텍스트를 압축 구성합니다."""
    parts = [MEDIA_PLAYBOOK_4_OUTLETS.strip()]
    if study_summary.strip():
        parts.append("\n[당사 대상 4대 매체(더벨·딜사이트·한국경제·매일경제) 최근 기사 스터디 요약]\n" + study_summary.strip())
    if articles:
        lines = ["\n[최근 수집된 4대 매체 기사 헤드라인]"]
        for a in articles[:max_articles]:
            dt = a.get("published_at") or "-"
            outlet = a.get("outlet") or "매체"
            title = a.get("title") or ""
            snip = (a.get("snippet") or "")[:140]
            lines.append(f"- [{dt} | {outlet}] {title}" + (f" ({snip})" if snip else ""))
        parts.append("\n".join(lines))
    return "\n".join(parts)
