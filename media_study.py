"""
OTR (On The Record) 4대 핵심 언론(더벨·딜사이트·한국경제·매일경제) 기사 스터디 및 공시 이슈 스크리닝 모듈.

기능:
1. 네이버 뉴스 오픈 API(NAVER_CLIENT_ID/SECRET 설정 시) 또는 공개 뉴스 RSS를 통해
   더벨(thebell), 딜사이트(dealsite), 한국경제(hankyung), 매일경제(mk)의 대상 기업 최신 기사 수집
2. 4대 매체의 자본시장·산업·재무 취재 체크리스트를 기본 내장하고, 수집 기사와 결합해 스터디 프로파일 생성
3. 신규 공시 중 언론 이슈 및 질의 가능성이 높은 핵심 공시(사업보고서, 단일판매·공급계약체결, PF 등) 자동 판별
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import html
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote_plus

import requests

from config import get_secret

# 국토교통부 시공능력평가 상위 20위 건설사 (2026년 기준)
TOP20_CONSTRUCTORS_2026: list[tuple[int, str, str]] = [
    (1, "삼성물산", "삼성물산 건설"),
    (2, "현대건설", "현대건설"),
    (3, "GS건설", "GS건설"),
    (4, "현대엔지니어링", "현대엔지니어링"),
    (5, "대우건설", "대우건설"),
    (6, "DL이앤씨", "DL이앤씨"),
    (7, "롯데건설", "롯데건설"),
    (8, "포스코이앤씨", "포스코이앤씨"),
    (9, "SK에코플랜트", "SK에코플랜트"),
    (10, "HDC현대산업개발", "HDC현대산업개발"),
    (11, "한화", "한화 건설부문"),
    (12, "호반건설", "호반건설"),
    (13, "DL건설", "DL건설"),
    (14, "계룡건설산업", "계룡건설"),
    (15, "두산에너빌리티", "두산에너빌리티"),
    (16, "서희건설", "서희건설"),
    (17, "제일건설", "제일건설"),
    (18, "우미건설", "우미건설"),
    (19, "쌍용건설", "쌍용건설"),
    (20, "효성중공업", "효성중공업 건설"),
]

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


# 타사 유사 이슈 검색용 건설·종합기업 언론 관심·리스크 분류표
# (주제 라벨, 본문 매칭 키워드 리스트, 4대 매체 검색 쿼리)
PEER_ISSUE_TAXONOMY: list[tuple[str, list[str], str]] = [
    (
        "PF·우발채무·책임준공",
        ["pf", "프로젝트파이낸싱", "책임준공", "우발채무", "지급보증", "채무보증", "자금보충", "브릿지론", "채무인수"],
        "건설사 PF 우발채무 책임준공",
    ),
    (
        "실적·원가율·수익성",
        ["영업이익", "적자", "원가율", "미청구공사", "잠정실적", "손익구조", "대손충당금", "어닝", "순손실", "매출액"],
        "건설사 원가율 영업이익 미청구공사",
    ),
    (
        "단일판매·수주·계약정정",
        ["단일판매", "공급계약", "수주", "기재정정", "계약기간", "계약금액", "해지", "수주잔고", "공사도급"],
        "건설사 단일판매 공급계약 정정 수주",
    ),
    (
        "유동성·차입·신용등급",
        ["유상증자", "회사채", "단기차입", "차환", "부채비율", "신용등급", "유동성", "전환사채", "사채", "현금흐름"],
        "건설사 유동성 회사채 차환 신용등급",
    ),
    (
        "비주택·하이테크·신사업",
        ["하이테크", "비주택", "데이터센터", "플랜트", "풍력", "수소", "인프라", "산업시설", "신사업", "포트폴리오"],
        "건설사 하이테크 비주택 데이터센터 수주",
    ),
    (
        "주택·분양·정비사업",
        ["분양", "미분양", "재건축", "재개발", "정비사업", "공사비", "주택", "아파트", "도급증액", "청약"],
        "건설사 분양 미분양 공사비 정비사업",
    ),
    (
        "안전·하자·법무리스크",
        ["안전", "사고", "중대재해", "하자", "민원", "소송", "과징금", "공정위", "영업정지", "행정처분", "부실시공"],
        "건설사 안전사고 하자 소송 과징금",
    ),
    (
        "지배구조·자산매각·배당",
        ["자산매각", "구조조정", "합병", "분할", "최대주주", "지배구조", "배당", "계열사", "특수관계인", "레저", "골프"],
        "건설사 자산매각 구조조정 지배구조 배당",
    ),
]


def extract_peer_issue_queries(
    title: str,
    doc_type: str,
    excerpt_text: str,
    max_queries: int = 2,
) -> list[tuple[str, str]]:
    """
    업로드된 보도자료·IR자료·공시에서 언론이 관심을 갖거나 문제 삼을 수 있는
    핵심 이슈 주제를 점수화해 타사 유사 이슈 검색용 (주제 라벨, 검색 쿼리) 목록을 반환합니다.
    """
    title_low = (title or "").lower()
    body_low = (excerpt_text or "")[:6000].lower()
    type_low = (doc_type or "").lower()

    scored: list[tuple[int, str, str]] = []
    for label, keywords, query in PEER_ISSUE_TAXONOMY:
        score = 0
        for kw in keywords:
            kl = kw.lower()
            if kl in title_low:
                score += 5
            if kl in body_low:
                score += min(4, body_low.count(kl))
            if kl in type_low:
                score += 2
        if score > 0:
            scored.append((score, label, query))

    scored.sort(key=lambda x: x[0], reverse=True)
    selected = [(lbl, q) for _, lbl, q in scored[:max_queries]]

    if not selected:
        if any(k in type_low for k in ("ir", "실적", "재무")):
            selected = [("실적·원가율·수익성", "건설사 원가율 영업이익 실적")]
        elif "보도자료" in type_low:
            selected = [("비주택·수주·포트폴리오", "건설사 수주 실적 사업 전략")]
        else:
            selected = [("건설사 공시·리스크", "건설사 공시 실적 리스크")]
    return selected


def fetch_peer_similar_issues(
    *,
    title: str,
    doc_type: str,
    excerpt_text: str,
    company_name: str,
    max_per_outlet: int = 2,
    max_total: int = 12,
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    더벨·딜사이트·한국경제·매일경제 4대 매체에서 업로드 자료·공시와 유사한
    타사(동종업계) 이슈 기사를 검색해 반환합니다. (당사 기사 제외)
    """
    topic_queries = extract_peer_issue_queries(title, doc_type, excerpt_text, max_queries=2)
    topic_labels = [lbl for lbl, _ in topic_queries]
    company_norm = (company_name or "").strip().lower()

    naver_id = get_secret("NAVER_CLIENT_ID")
    naver_secret = get_secret("NAVER_CLIENT_SECRET")

    collected: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    outlet_counts: dict[str, int] = {name: 0 for name, _, _ in TARGET_MEDIA_OUTLETS}

    outlet_match_tokens = {
        "더벨": ("더벨", "thebell"),
        "딜사이트": ("딜사이트", "dealsite"),
        "한국경제": ("한국경제", "한경", "hankyung"),
        "매일경제": ("매일경제", "매경", "mk.co.kr"),
    }
    headers = {"User-Agent": "OTR-PR-Monitor/1.0"}

    for topic_label, base_query in topic_queries:
        if len(collected) >= max_total:
            break
        for outlet_name, domain_hint, query_clause in TARGET_MEDIA_OUTLETS:
            if len(collected) >= max_total or outlet_counts[outlet_name] >= max_per_outlet:
                continue

            found_for_pair = False
            # 1) Naver News API 우선 (설정된 경우)
            if naver_id and naver_secret:
                try:
                    resp = requests.get(
                        "https://openapi.naver.com/v1/search/news.json",
                        headers={
                            "X-Naver-Client-Id": naver_id,
                            "X-Naver-Client-Secret": naver_secret,
                        },
                        params={
                            "query": f"{base_query} {outlet_name}",
                            "display": 10,
                            "sort": "date",
                        },
                        timeout=8,
                    )
                    if resp.status_code == 200:
                        for row in resp.json().get("items", []):
                            orig = str(row.get("originallink") or row.get("link") or "").strip()
                            link = str(row.get("link") or orig).strip()
                            art_title = _strip_html(row.get("title", ""))
                            desc = _strip_html(row.get("description", ""))
                            if not art_title or art_title in seen_titles:
                                continue
                            if company_norm and company_norm in f"{art_title} {desc}".lower():
                                continue
                            if domain_hint not in orig.lower() and outlet_name not in art_title and outlet_name not in desc:
                                continue
                            seen_titles.add(art_title)
                            collected.append(
                                {
                                    "outlet": outlet_name,
                                    "title": art_title,
                                    "snippet": desc[:300],
                                    "url": link,
                                    "published_at": _parse_pubdate(str(row.get("pubDate", ""))),
                                    "topic_label": topic_label,
                                    "source_type": "peer_naver",
                                }
                            )
                            outlet_counts[outlet_name] += 1
                            found_for_pair = True
                            if outlet_counts[outlet_name] >= max_per_outlet or len(collected) >= max_total:
                                break
                except Exception:
                    pass

            if found_for_pair or outlet_counts[outlet_name] >= max_per_outlet or len(collected) >= max_total:
                continue

            # 2) 공개 Google News RSS 폴백
            q = f"{base_query} {query_clause}"
            rss_url = f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=ko&gl=KR&ceid=KR:ko"
            try:
                resp = requests.get(rss_url, headers=headers, timeout=8)
                if resp.status_code != 200:
                    continue
                root = ET.fromstring(resp.content)
            except Exception:
                continue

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
                if company_norm and company_norm in f"{clean_title} {desc}".lower():
                    continue
                check_blob = f"{raw_title} {source_name} {desc}".lower()
                if not any(tok in check_blob for tok in outlet_match_tokens[outlet_name]):
                    continue

                seen_titles.add(clean_title)
                collected.append(
                    {
                        "outlet": outlet_name,
                        "title": clean_title,
                        "snippet": desc[:300],
                        "url": link,
                        "published_at": pub_dt,
                        "topic_label": topic_label,
                        "source_type": "peer_rss",
                    }
                )
                outlet_counts[outlet_name] += 1
                if outlet_counts[outlet_name] >= max_per_outlet or len(collected) >= max_total:
                    break

    return collected, topic_labels


def format_peer_issues_context(
    peer_articles: list[dict[str, Any]],
    topic_labels: list[str] | None = None,
) -> str:
    """수집된 4대 매체 타사 유사 이슈 기사를 AI 프롬프트용 압축 블록으로 포맷합니다."""
    topics_str = ", ".join(topic_labels or []) or "일반 산업·재무 이슈"
    if not peer_articles:
        return (
            f"[감지된 언론 관심·리스크 주제: {topics_str}]\n"
            "- 실시간 4대 매체 타사 유사 기사 조회 결과 없음 (4대 매체 일반 취재 문법 기준으로 분석하되, 확인되지 않은 타사 기사명·수치는 지어내지 말 것)"
        )
    lines = [f"[감지된 언론 관심·리스크 주제: {topics_str}]"]
    for art in peer_articles[:12]:
        dt = art.get("published_at") or "-"
        outlet = art.get("outlet") or "매체"
        topic = art.get("topic_label") or ""
        t = art.get("title") or ""
        snip = (art.get("snippet") or "")[:140]
        url = art.get("url") or ""
        lines.append(
            f"- [{dt} | {outlet} | {topic}] {t}"
            + (f" ({snip})" if snip else "")
            + (f" | 링크: {url}" if url else "")
        )
    return "\n".join(lines)


# ----------------------------------------------------------------------
# 업로드 자료(보도자료·공시자료·IR자료) 키워드·이슈 기반 네이버뉴스 사전 쟁점 검색
# ----------------------------------------------------------------------
_DOC_KEYWORD_STOPWORDS = {
    "업로드",
    "자료",
    "보도자료",
    "공시",
    "공시자료",
    "기재정정",
    "첨부정정",
    "초안",
    "관련",
    "대해",
    "대한",
    "통해",
    "위해",
    "따라",
    "기준",
    "예정",
    "계획",
    "진행",
    "추진",
    "발표",
    "제공",
    "기자",
    "언론",
    "당사",
    "회사",
    "기업",
    "부문",
    "사업",
    "내용",
    "사항",
    "현황",
    "결과",
    "안내",
    "보고서",
    "주식회사",
    "대표이사",
    "관계자",
    "밝혔다",
    "전했다",
    "설명했다",
    "말했다",
    "있다",
    "없다",
    "한다",
    "된다",
    "하는",
    "있는",
    "이번",
    "올해",
    "내년",
    "지난",
    "최근",
    "현재",
    "향후",
    "국내",
    "글로벌",
    "시장",
    "확대",
    "강화",
    "기대",
    "규모",
    "이상",
    "미만",
    "약",
    "총",
    "pdf",
    "docx",
    "xlsx",
    "txt",
    "direct",
    "input",
}

_DOC_PARTICLE_SUFFIX_RE = re.compile(
    r"(에서는|으로는|에서도|까지는|부터는|이라고|라는|에서|으로|에게|한테|까지|부터|처럼|보다|으로|은|는|이|가|을|를|의|에|로|와|과|도|만)$"
)

_DOC_ISSUE_BOOST_TERMS = {
    "분양",
    "미분양",
    "견본주택",
    "청약",
    "분양가",
    "재건축",
    "재개발",
    "정비사업",
    "공사비",
    "도급",
    "수주",
    "단일판매",
    "공급계약",
    "기재정정",
    "계약해지",
    "수주잔고",
    "원가율",
    "영업이익",
    "매출액",
    "당기순이익",
    "적자",
    "흑자",
    "미청구공사",
    "충당금",
    "pf",
    "우발채무",
    "책임준공",
    "채무보증",
    "지급보증",
    "브릿지론",
    "회사채",
    "유상증자",
    "전환사채",
    "차입금",
    "부채비율",
    "신용등급",
    "유동성",
    "데이터센터",
    "하이테크",
    "비주택",
    "풍력",
    "수소",
    "플랜트",
    "인프라",
    "안전",
    "사고",
    "중대재해",
    "하자",
    "민원",
    "소송",
    "과징금",
    "공정위",
    "자산매각",
    "배당",
    "지배구조",
    "하늘채",
    "아파트",
    "오피스텔",
    "골프",
    "레저",
}

_TAXONOMY_RISK_ANGLES: dict[str, str] = {
    "PF·우발채무·책임준공": "PF 우발채무 리스크",
    "실적·원가율·수익성": "원가율 수익성 논란",
    "단일판매·수주·계약정정": "수주 계약 정정 수익성",
    "유동성·차입·신용등급": "차입 유동성 신용등급",
    "비주택·하이테크·신사업": "비주택 수주 수익성",
    "주택·분양·정비사업": "분양가 미분양 논란",
    "안전·하자·법무리스크": "하자 안전 민원 논란",
    "지배구조·자산매각·배당": "지배구조 자산매각 이슈",
}


_DART_FORM_BOILERPLATE = {
    "단일판매",
    "공급계약체결",
    "공급계약",
    "매출액대비",
    "최근매출액",
    "정정신고",
    "정정일자",
    "정정사유",
    "정정사항",
    "정정항목",
    "정정전",
    "정정후",
    "정정관련",
    "공시서류",
    "공시서류제출일",
    "계약내역",
    "계약금액",
    "계약기간",
    "계약상대",
    "계약조건",
    "체결계약명",
    "대금지급",
    "판매",
    "공급지역",
    "대규모법인여부",
    "공시유보",
    "유보사유",
    "유보기한",
    "관련내용",
    "투자판단",
    "중요사항",
    "관련공시",
    "기타",
    "해당",
    "기성불",
    "선급금",
    "계약금",
    "공사수주",
    "부가세",
    "포함되지",
    "연결",
    "따른",
    "정정",
    "체결",
    "종료일",
    "시작일",
    "착공일",
    "실착공일",
    "일원",
    "사업개요",
    "회사와",
    "관계",
    "상기",
    "상황",
    "변경될",
    "있습니다",
    "입니다",
    "않은",
    "금액",
    "구분",
    "유무",
    "일자",
    "건설공사",
}


def _extract_dart_structured_highlights(body: str) -> tuple[list[str], list[str]]:
    """
    공시 본문에서 핵심 고유명사(체결계약명·계약상대·사건명)와 핵심 사유(정정사유)를 우선 추출합니다.
    반환: (고유명사 텍스트 리스트, 사유 텍스트 리스트)
    """
    if not body:
        return [], []
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in body.splitlines()]
    lines = [ln for ln in lines if ln]

    def _find_vals(labels: list[str]) -> list[str]:
        found: list[str] = []
        for i, ln in enumerate(lines):
            low = ln.lower()
            for lbl in labels:
                if lbl.lower() in low:
                    m_in = re.search(re.escape(lbl) + r"\s*[:：]\s*(.+)", ln, flags=re.I)
                    if m_in and m_in.group(1).strip() not in ("-", ""):
                        found.append(m_in.group(1).strip())
                        break
                    for j in range(1, 3):
                        if i + j < len(lines):
                            cand = lines[i + j].strip()
                            if cand and cand not in ("-", ":", "ㆍ") and not any(
                                cand.startswith(p) for p in ("1.", "2.", "3.", "4.", "5.", "6.", "7.", "8.", "9.")
                            ):
                                found.append(cand)
                                break
                    break
        return found

    entity_texts = _find_vals(["체결계약명", "공사명", "판매ㆍ공급계약 내용", "계약상대", "사건의 명칭", "사건명"])
    reason_texts = _find_vals(["정정사유", "해지사유", "청구내용"])
    return entity_texts, reason_texts


def extract_doc_issue_keywords_and_queries(
    title: str,
    doc_type: str,
    excerpt_text: str,
    company_name: str = "",
    max_queries: int = 3,
) -> tuple[list[tuple[str, str]], list[str]]:
    """
    업로드된 보도자료·공시자료·IR자료의 제목과 본문에서 실제 핵심 키워드·고유명사·이슈를 추출해
    네이버뉴스 사전 쟁점 검색용 (검색 관점 라벨, 검색 쿼리) 목록과 핵심 키워드 리스트를 반환합니다.
    """
    clean_title = re.sub(r"\[[^\]]+\]", " ", title or "")
    clean_title = re.sub(r"\.(pdf|docx|xlsx|xls|txt|md|csv)$", "", clean_title, flags=re.I)
    body_sample = (excerpt_text or "")[:8000]
    company_low = (company_name or "").strip().lower()
    is_dart_doc = any(
        k in (title or "") + " " + (doc_type or "") + " " + body_sample[:600]
        for k in ("단일판매", "공급계약", "정정신고", "체결계약명", "공시서류", "사업보고서", "주요사항보고")
    )

    def _tokenize(raw: str, filter_dart: bool = False) -> list[str]:
        tokens: list[str] = []
        for tok in re.findall(r"[가-힣A-Za-z0-9]{2,14}", raw):
            low = tok.lower()
            if low.isdigit() or re.fullmatch(r"(?:19|20)\d{2}년?|\d+[년월일조억원명호층배개건개월]+", low):
                continue
            stripped = _DOC_PARTICLE_SUFFIX_RE.sub("", low)
            cand = stripped if len(stripped) >= 2 else low
            if cand in _DOC_KEYWORD_STOPWORDS or (company_low and cand == company_low):
                continue
            if filter_dart and cand in _DART_FORM_BOILERPLATE:
                continue
            if len(cand) < 2:
                continue
            tokens.append(cand)
        return tokens

    scores: dict[str, int] = {}
    display_form: dict[str, str] = {}

    # 0) DART 공시 핵심 필드(체결계약명·계약상대·정정사유·사건명) 최우선 가중치
    entity_texts, reason_texts = _extract_dart_structured_highlights(body_sample)
    entity_tokens_ordered: list[str] = []
    for et in entity_texts:
        for tok in _tokenize(et, filter_dart=True):
            scores[tok] = scores.get(tok, 0) + 14
            display_form.setdefault(tok, tok)
            if tok not in entity_tokens_ordered:
                entity_tokens_ordered.append(tok)
    for rt in reason_texts:
        for tok in _tokenize(rt, filter_dart=True):
            scores[tok] = scores.get(tok, 0) + 9
            display_form.setdefault(tok, tok)

    for tok in _tokenize(clean_title, filter_dart=is_dart_doc):
        scores[tok] = scores.get(tok, 0) + 7
        display_form.setdefault(tok, tok)

    for tok in _tokenize(body_sample, filter_dart=is_dart_doc):
        scores[tok] = scores.get(tok, 0) + 1
        display_form.setdefault(tok, tok)

    for tok in list(scores.keys()):
        if tok in _DOC_ISSUE_BOOST_TERMS or any(bt in tok for bt in _DOC_ISSUE_BOOST_TERMS if len(bt) >= 2):
            scores[tok] += 4

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], -len(kv[0]), kv[0]))
    top_keywords = [display_form[k] for k, _ in ranked[:8]]

    # 분류표 기반 쟁점 주제 병행 추출
    tax_queries = extract_peer_issue_queries(clean_title, doc_type, body_sample, max_queries=2)
    primary_tax_label = tax_queries[0][0] if tax_queries else ""
    primary_tax_query = tax_queries[0][1] if tax_queries else ""
    risk_angle = _TAXONOMY_RISK_ANGLES.get(primary_tax_label, "건설 이슈 논란")

    queries: list[tuple[str, str]] = []
    seen_q: set[str] = set()

    def _add_query(label: str, q: str) -> None:
        q_clean = re.sub(r"\s+", " ", (q or "")).strip()
        if not q_clean or q_clean.lower() in seen_q:
            return
        seen_q.add(q_clean.lower())
        queries.append((label, q_clean))

    # 1) 업로드 자료/공시 고유 핵심 키워드 조합 검색 (DART 고유명사·계약상대 우선)
    if len(entity_tokens_ordered) >= 2:
        # 계약상대(예: 삼성전자) + 프로젝트 핵심어(예: 평택, 고덕) 조합 우선
        primary_q_tokens = entity_tokens_ordered[:4]
        _add_query("자료 핵심 키워드", " ".join(primary_q_tokens[:3]))
    elif len(top_keywords) >= 2:
        _add_query("자료 핵심 키워드", " ".join(top_keywords[:3]))
    elif len(top_keywords) == 1:
        _add_query("자료 핵심 키워드", f"{top_keywords[0]} 건설")

    # 2) 핵심 키워드 + 잠재 쟁점/리스크(또는 정정사유) 결합 검색
    if entity_tokens_ordered:
        # 계약상대(보통 뒤쪽)와 앞 키워드를 묶어 검색 범위 확보
        anchor_toks = [entity_tokens_ordered[-1], entity_tokens_ordered[0]] if len(entity_tokens_ordered) >= 2 else entity_tokens_ordered[:2]
        anchor = " ".join(dict.fromkeys(anchor_toks))
        risk_words = [w for w in risk_angle.split() if w.lower() not in anchor.lower()][:2]
        if risk_words:
            _add_query(f"사전 쟁점 점검 ({primary_tax_label or '일반'})", f"{anchor} {' '.join(risk_words)}")
    elif top_keywords:
        anchor = " ".join(top_keywords[:2])
        risk_words = [w for w in risk_angle.split() if w.lower() not in anchor.lower()][:2]
        if risk_words:
            _add_query(f"사전 쟁점 점검 ({primary_tax_label or '일반'})", f"{anchor} {' '.join(risk_words)}")

    # 3) 동일 이슈 업계 쟁점 검색
    if primary_tax_query:
        _add_query(f"동일 이슈 보도 ({primary_tax_label})", primary_tax_query)

    if not queries:
        _add_query("일반 건설 이슈", "건설사 실적 수주 이슈")

    return queries[:max_queries], top_keywords[:6]


def _parse_naver_news_search_html(html_text: str, query_label: str, limit: int = 5) -> list[dict[str, Any]]:
    """공개 네이버뉴스 검색 결과 HTML에서 기사 제목·언론사·요약·링크를 안전하게 추출합니다."""
    if not html_text:
        return []
    try:
        from bs4 import BeautifulSoup
    except Exception:
        return []

    soup = BeautifulSoup(html_text, "html.parser")
    results: list[dict[str, Any]] = []
    seen_titles: set[str] = set()

    # 1) 클래식 네이버 뉴스 검색 카드 (.news_area / .bx)
    for card in soup.select("div.news_area, li.bx"):
        title_el = card.select_one("a.news_tit")
        if title_el is None:
            continue
        title = _strip_html(title_el.get("title") or title_el.get_text(" ", strip=True))
        url = str(title_el.get("href") or "").strip()
        if not title or title in seen_titles or not url.startswith("http"):
            continue

        press_el = card.select_one("a.info.press, span.info.press")
        outlet = _strip_html(press_el.get_text(" ", strip=True)) if press_el else "네이버뉴스"
        outlet = re.sub(r"언론사\s*선정$", "", outlet).strip() or "네이버뉴스"

        dsc_el = card.select_one("a.api_txt_lines.dsc_txt_wrap, div.news_dsc, a.dsc_txt")
        snippet = _strip_html(dsc_el.get_text(" ", strip=True)) if dsc_el else ""

        # 네이버 뉴스 원문 링크(n.news.naver.com)가 있으면 우선 사용
        naver_link_el = card.select_one("a[href*='n.news.naver.com']")
        if naver_link_el and naver_link_el.get("href"):
            url = str(naver_link_el.get("href")).strip()

        pub_dt = ""
        for info_el in card.select("span.info"):
            txt = info_el.get_text(" ", strip=True)
            m_dt = re.search(r"(20\d{2})\.(\d{1,2})\.(\d{1,2})", txt)
            if m_dt:
                pub_dt = f"{m_dt.group(1)}-{int(m_dt.group(2)):02d}-{int(m_dt.group(3)):02d}"
                break
            if any(u in txt for u in ("시간 전", "분 전", "일 전")):
                pub_dt = txt
                break

        seen_titles.add(title)
        results.append(
            {
                "outlet": outlet,
                "title": title,
                "snippet": snippet[:280],
                "url": url,
                "published_at": pub_dt or "-",
                "topic_label": query_label,
                "source_type": "naver_search",
            }
        )
        if len(results) >= limit:
            return results

    # 2) 최신 네이버 뉴스 검색 UI 폴백 (n.news.naver.com 앵커 기반)
    if not results:
        for a in soup.select("a[href*='n.news.naver.com/mnews/article'], a[href*='n.news.naver.com/article']"):
            txt = _strip_html(a.get("title") or a.get_text(" ", strip=True))
            url = str(a.get("href") or "").strip()
            if (
                not txt
                or len(txt) < 12
                or "새 창 열림" in txt
                or txt in ("네이버뉴스", "기사원문", "언론사 홈페이지")
                or txt in seen_titles
            ):
                continue
            seen_titles.add(txt)
            results.append(
                {
                    "outlet": "네이버뉴스",
                    "title": txt[:140],
                    "snippet": "",
                    "url": url,
                    "published_at": "-",
                    "topic_label": query_label,
                    "source_type": "naver_search",
                }
            )
            if len(results) >= limit:
                break

    return results


def fetch_naver_news_by_keywords(
    *,
    title: str,
    doc_type: str,
    excerpt_text: str,
    company_name: str = "",
    max_total: int = 12,
) -> tuple[list[dict[str, Any]], list[str], str]:
    """
    업로드된 보도자료·공시자료·IR자료에서 추출한 동일 키워드·이슈로
    네이버뉴스 전체 언론사 기사를 검색해 사전 쟁점 검토용 근거 기사 목록을 반환합니다.

    수집 우선순위:
    1. 네이버 뉴스 검색 오픈 API (NAVER_CLIENT_ID/SECRET 설정 시)
    2. 네이버 뉴스 공개 검색 페이지 (search.naver.com?where=news)
    3. 공개 Google News RSS 폴백 (n.news.naver.com 및 국내 주요 언론사)
    """
    queries, extracted_keywords = extract_doc_issue_keywords_and_queries(
        title=title,
        doc_type=doc_type,
        excerpt_text=excerpt_text,
        company_name=company_name,
        max_queries=3,
    )
    naver_id = get_secret("NAVER_CLIENT_ID")
    naver_secret = get_secret("NAVER_CLIENT_SECRET")

    collected: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    used_sources: set[str] = set()
    per_query_cap = max(3, (max_total + max(1, len(queries)) - 1) // max(1, len(queries)))

    browser_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8",
    }

    for q_label, q_text in queries:
        if len(collected) >= max_total:
            break
        q_added = 0

        # 1) 네이버 뉴스 검색 오픈 API (설정된 경우 최우선)
        if naver_id and naver_secret:
            try:
                resp = requests.get(
                    "https://openapi.naver.com/v1/search/news.json",
                    headers={
                        "X-Naver-Client-Id": naver_id,
                        "X-Naver-Client-Secret": naver_secret,
                    },
                    params={"query": q_text, "display": 10, "sort": "sim"},
                    timeout=8,
                )
                if resp.status_code == 200:
                    for row in resp.json().get("items", []):
                        orig = str(row.get("originallink") or row.get("link") or "").strip()
                        link = str(row.get("link") or orig).strip()
                        art_title = _strip_html(row.get("title", ""))
                        desc = _strip_html(row.get("description", ""))
                        if not art_title or art_title in seen_titles:
                            continue
                        seen_titles.add(art_title)
                        collected.append(
                            {
                                "outlet": "네이버뉴스",
                                "title": art_title,
                                "snippet": desc[:280],
                                "url": link,
                                "published_at": _parse_pubdate(str(row.get("pubDate", ""))),
                                "topic_label": f"{q_label}: {q_text}",
                                "source_type": "naver_api",
                            }
                        )
                        used_sources.add("네이버 뉴스 오픈 API")
                        q_added += 1
                        if q_added >= per_query_cap or len(collected) >= max_total:
                            break
            except Exception:
                pass

        # 2) 네이버 뉴스 공개 검색 결과 페이지 조회
        if q_added < per_query_cap and len(collected) < max_total:
            try:
                search_url = f"https://search.naver.com/search.naver?where=news&sm=tab_jum&sort=0&query={quote_plus(q_text)}"
                resp = requests.get(search_url, headers=browser_headers, timeout=8)
                if resp.status_code == 200:
                    parsed_items = _parse_naver_news_search_html(
                        resp.text,
                        query_label=f"{q_label}: {q_text}",
                        limit=per_query_cap - q_added,
                    )
                    for item in parsed_items:
                        if item["title"] in seen_titles:
                            continue
                        seen_titles.add(item["title"])
                        collected.append(item)
                        used_sources.add("네이버뉴스 검색")
                        q_added += 1
                        if q_added >= per_query_cap or len(collected) >= max_total:
                            break
            except Exception:
                pass

        # 3) Google News RSS 폴백 (네이버뉴스 페이지 제한 시)
        if q_added < per_query_cap and len(collected) < max_total:
            rss_url = f"https://news.google.com/rss/search?q={quote_plus(q_text + ' when:90d')}&hl=ko&gl=KR&ceid=KR:ko"
            try:
                resp = requests.get(rss_url, headers={"User-Agent": "OTR-PR-Monitor/1.0"}, timeout=8)
                if resp.status_code == 200:
                    root = ET.fromstring(resp.content)
                    for item in root.findall(".//item"):
                        raw_title = _strip_html(item.findtext("title") or "")
                        link = (item.findtext("link") or "").strip()
                        desc = _strip_html(item.findtext("description") or "")
                        pub_dt = _parse_pubdate(item.findtext("pubDate") or "")
                        source_el = item.find("source")
                        source_name = _strip_html(source_el.text if source_el is not None and source_el.text else "")
                        clean_title = raw_title
                        if source_name and clean_title.endswith(f"- {source_name}"):
                            clean_title = clean_title[: -(len(source_name) + 2)].strip()
                        if not clean_title or clean_title in seen_titles:
                            continue
                        seen_titles.add(clean_title)
                        collected.append(
                            {
                                "outlet": source_name or "국내언론",
                                "title": clean_title,
                                "snippet": desc[:280],
                                "url": link,
                                "published_at": pub_dt or "-",
                                "topic_label": f"{q_label}: {q_text}",
                                "source_type": "google_rss_fallback",
                            }
                        )
                        used_sources.add("공개 뉴스 RSS 보완")
                        q_added += 1
                        if q_added >= per_query_cap or len(collected) >= max_total:
                            break
            except Exception:
                pass

    source_label = " + ".join(sorted(used_sources)) if used_sources else "네이버뉴스 검색"
    return collected[:max_total], extracted_keywords, source_label


def format_naver_keyword_issues_context(
    naver_articles: list[dict[str, Any]],
    extracted_keywords: list[str] | None = None,
    source_label: str = "",
) -> str:
    """업로드 자료 키워드·이슈로 검색한 네이버뉴스 기사 목록을 AI 프롬프트용 블록으로 포맷합니다."""
    kw_str = ", ".join(extracted_keywords or []) or "자료 핵심 주제"
    src_note = f" ({source_label})" if source_label else ""
    if not naver_articles:
        return (
            f"[추출 키워드: {kw_str}{src_note}]\n"
            "- 네이버뉴스 실시간 검색 결과 없음 (업로드 자료 원문과 일반 언론 취재 관점 기준으로 잠재 쟁점을 점검하되, 확인되지 않은 기사명·수치는 지어내지 말 것)"
        )
    lines = [f"[추출 키워드: {kw_str}{src_note}]"]
    for art in naver_articles[:12]:
        dt = art.get("published_at") or "-"
        outlet = art.get("outlet") or "네이버뉴스"
        topic = art.get("topic_label") or ""
        t = art.get("title") or ""
        snip = (art.get("snippet") or "")[:150]
        url = art.get("url") or ""
        lines.append(
            f"- [{dt} | {outlet} | {topic}] {t}"
            + (f" ({snip})" if snip else "")
            + (f" | 링크: {url}" if url else "")
        )
    return "\n".join(lines)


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


def _within_date_range(
    pub_yyyy_mm_dd: str,
    *,
    days: int = 7,
    start_date: str = "",
    end_date: str = "",
) -> bool:
    if not pub_yyyy_mm_dd or len(pub_yyyy_mm_dd) < 10:
        return True
    p = pub_yyyy_mm_dd[:10]
    if start_date and end_date:
        return start_date <= p <= end_date
    try:
        dt = datetime.strptime(p, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        cutoff = datetime.now(timezone.utc) - timedelta(days=days + 1)
        return dt >= cutoff
    except Exception:
        return True


def _build_rss_date_filter(period_days: int = 7, start_date: str = "", end_date: str = "") -> str:
    """Google News RSS 기간 필터 문자열(when:7d / when:30d / after:... before:...)을 생성합니다."""
    if start_date and end_date:
        try:
            end_plus1 = (datetime.strptime(end_date[:10], "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        except Exception:
            end_plus1 = end_date[:10]
        return f"after:{start_date[:10]} before:{end_plus1}"
    return "when:7d" if period_days <= 7 else "when:30d"


def _fetch_google_rss_raw(query: str, timeout: int = 9) -> list[dict[str, Any]]:
    rss_url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=ko&gl=KR&ceid=KR:ko"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8",
    }
    try:
        resp = requests.get(rss_url, headers=headers, timeout=timeout)
        if resp.status_code != 200:
            return []
        root = ET.fromstring(resp.content)
    except Exception:
        return []

    out: list[dict[str, Any]] = []
    for item in root.findall(".//item"):
        raw_title = _strip_html(item.findtext("title") or "")
        link = (item.findtext("link") or "").strip()
        desc = _strip_html(item.findtext("description") or "")
        pub_dt = _parse_pubdate(item.findtext("pubDate") or "")
        source_el = item.find("source")
        source_name = _strip_html(source_el.text if source_el is not None and source_el.text else "")

        title = raw_title
        if source_name and title.endswith(f" - {source_name}"):
            title = title[: -(len(source_name) + 3)].strip()
        if not title:
            continue
        out.append(
            {
                "title": title,
                "outlet": source_name or "언론",
                "snippet": desc[:300],
                "url": link,
                "published_at": pub_dt,
            }
        )
    return out


def fetch_kgc_period_news(
    company_name: str,
    period_days: int = 7,
    max_articles: int = 25,
    start_date: str = "",
    end_date: str = "",
) -> list[dict[str, Any]]:
    """코오롱글로벌(대상 기업)의 최근 일주일(7일), 한달(30일), 또는 직접 선택 기간 기사를 수집합니다."""
    date_clause = _build_rss_date_filter(period_days=period_days, start_date=start_date, end_date=end_date)
    naver_id = get_secret("NAVER_CLIENT_ID")
    naver_secret = get_secret("NAVER_CLIENT_SECRET")

    collected: list[dict[str, Any]] = []
    seen_titles: set[str] = set()

    if naver_id and naver_secret:
        try:
            resp = requests.get(
                "https://openapi.naver.com/v1/search/news.json",
                headers={
                    "X-Naver-Client-Id": naver_id,
                    "X-Naver-Client-Secret": naver_secret,
                },
                params={"query": company_name, "display": min(80, max_articles * 3), "sort": "date"},
                timeout=9,
            )
            if resp.status_code == 200:
                for row in resp.json().get("items", []):
                    title = _strip_html(row.get("title", ""))
                    desc = _strip_html(row.get("description", ""))
                    link = str(row.get("link") or row.get("originallink") or "").strip()
                    pub_dt = _parse_pubdate(str(row.get("pubDate", "")))
                    if (
                        not title
                        or title in seen_titles
                        or not _within_date_range(pub_dt, days=period_days, start_date=start_date, end_date=end_date)
                    ):
                        continue
                    seen_titles.add(title)
                    collected.append(
                        {
                            "company": company_name,
                            "outlet": "네이버뉴스",
                            "title": title,
                            "snippet": desc[:300],
                            "url": link,
                            "published_at": pub_dt,
                        }
                    )
                    if len(collected) >= max_articles:
                        break
        except Exception:
            pass

    if len(collected) < max_articles:
        rss_items = _fetch_google_rss_raw(f'"{company_name}" {date_clause}', timeout=10)
        for row in rss_items:
            t = row["title"]
            if t in seen_titles or not _within_date_range(
                row["published_at"], days=period_days, start_date=start_date, end_date=end_date
            ):
                continue
            seen_titles.add(t)
            collected.append(
                {
                    "company": company_name,
                    "outlet": row["outlet"],
                    "title": t,
                    "snippet": row["snippet"],
                    "url": row["url"],
                    "published_at": row["published_at"],
                }
            )
            if len(collected) >= max_articles:
                break

    # 클라우드 서버 IP에서 Google News RSS가 제한되거나 기사 수가 부족할 때 네이버 뉴스 공개 검색 폴백
    if len(collected) < min(8, max_articles):
        browser_headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8",
        }
        try:
            search_url = f"https://search.naver.com/search.naver?where=news&sm=tab_jum&sort=1&query={quote_plus(company_name)}"
            resp = requests.get(search_url, headers=browser_headers, timeout=9)
            if resp.status_code == 200:
                parsed_nv = _parse_naver_news_search_html(
                    resp.text,
                    query_label=company_name,
                    limit=max_articles - len(collected),
                )
                for item in parsed_nv:
                    t = item["title"]
                    if not t or t in seen_titles:
                        continue
                    seen_titles.add(t)
                    collected.append(
                        {
                            "company": company_name,
                            "outlet": item.get("outlet") or "네이버뉴스",
                            "title": t,
                            "snippet": item.get("snippet", ""),
                            "url": item.get("url", ""),
                            "published_at": item.get("published_at") or "-",
                        }
                    )
                    if len(collected) >= max_articles:
                        break
        except Exception:
            pass

    collected.sort(key=lambda x: x.get("published_at", ""), reverse=True)
    return collected[:max_articles]


def fetch_top20_industry_news(
    period_days: int = 7,
    max_articles: int = 45,
    start_date: str = "",
    end_date: str = "",
) -> list[dict[str, Any]]:
    """시공능력평가 상위 20위 건설사의 최근 일주일(7일), 한달(30일), 또는 직접 선택 기간 기사를 병렬 수집합니다."""
    date_clause = _build_rss_date_filter(period_days=period_days, start_date=start_date, end_date=end_date)
    groups = [
        TOP20_CONSTRUCTORS_2026[0:5],
        TOP20_CONSTRUCTORS_2026[5:10],
        TOP20_CONSTRUCTORS_2026[10:15],
        TOP20_CONSTRUCTORS_2026[15:20],
    ]

    def _fetch_group(group: list[tuple[int, str, str]]) -> list[dict[str, Any]]:
        or_clause = " OR ".join(f'"{q}"' for _, _, q in group)
        raw_items = _fetch_google_rss_raw(f"({or_clause}) {date_clause}", timeout=10)
        tagged: list[dict[str, Any]] = []
        for item in raw_items:
            if not _within_date_range(
                item["published_at"], days=period_days, start_date=start_date, end_date=end_date
            ):
                continue
            blob = f"{item['title']} {item['snippet']}".lower()
            matched_co = ""
            for rank, name, q in group:
                if name.lower() in blob or q.split()[0].lower() in blob:
                    matched_co = f"{rank}위 {name}"
                    break
            if not matched_co:
                matched_co = "상위 20위권"
            tagged.append(
                {
                    "company": matched_co,
                    "outlet": item["outlet"],
                    "title": item["title"],
                    "snippet": item["snippet"],
                    "url": item["url"],
                    "published_at": item["published_at"],
                }
            )
        return tagged

    all_rows: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = [ex.submit(_fetch_group, g) for g in groups]
        for fut in as_completed(futures):
            try:
                all_rows.extend(fut.result())
            except Exception:
                continue

    deduped: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    all_rows.sort(key=lambda x: x.get("published_at", ""), reverse=True)
    for row in all_rows:
        t = row["title"]
        if t in seen_titles:
            continue
        seen_titles.add(t)
        deduped.append(row)
        if len(deduped) >= max_articles:
            break

    # Google RSS가 클라우드 IP에서 제한된 경우 네이버 뉴스 공개 검색으로 보완
    if len(deduped) < 8:
        browser_headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8",
        }
        fallback_queries = [
            "삼성물산 현대건설 대우건설 수주",
            "DL이앤씨 GS건설 현대엔지니어링 실적",
            "포스코이앤씨 롯데건설 SK에코플랜트 건설",
            "HDC현대산업개발 호반건설 한화 건설",
        ]
        for fq in fallback_queries:
            if len(deduped) >= max_articles:
                break
            try:
                resp = requests.get(
                    f"https://search.naver.com/search.naver?where=news&sm=tab_jum&sort=1&query={quote_plus(fq)}",
                    headers=browser_headers,
                    timeout=8,
                )
                if resp.status_code == 200:
                    for item in _parse_naver_news_search_html(resp.text, query_label=fq, limit=8):
                        t = item["title"]
                        if not t or t in seen_titles:
                            continue
                        seen_titles.add(t)
                        blob = f"{t} {item.get('snippet', '')}".lower()
                        matched_co = "상위 20위권"
                        for rank, name, q in TOP20_CONSTRUCTORS_2026:
                            if name.lower() in blob or q.split()[0].lower() in blob:
                                matched_co = f"{rank}위 {name}"
                                break
                        deduped.append(
                            {
                                "company": matched_co,
                                "outlet": item.get("outlet") or "네이버뉴스",
                                "title": t,
                                "snippet": item.get("snippet", ""),
                                "url": item.get("url", ""),
                                "published_at": item.get("published_at") or "-",
                            }
                        )
                        if len(deduped) >= max_articles:
                            break
            except Exception:
                continue

    return deduped
