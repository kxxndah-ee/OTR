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
    headers = {"User-Agent": "OTR-PR-Monitor/1.0"}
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
    return deduped
