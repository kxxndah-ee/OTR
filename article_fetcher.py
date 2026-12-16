"""
OTR (On The Record) 기사 URL 본문 추출 모듈 (기사 팩트체크 메뉴용).

지원 대상: 네이버 뉴스(n.news.naver.com), 한국경제, 매일경제, 더벨, 딜사이트 및 일반 한국 언론사 기사 페이지.
유료 기사·접근 제한 매체의 경우 예외 메시지를 반환하고 사용자가 본문을 직접 붙여넣어 팩트체크할 수 있도록 지원합니다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup


@dataclass
class FetchedArticle:
    ok: bool
    url: str
    title: str = ""
    media: str = ""
    body: str = ""
    message: str = ""


_BODY_SELECTORS = [
    "#dic_area",  # 네이버 뉴스 표준 본문
    "#newsct_article",
    "#articeBody",
    "#articleBodyContents",
    "#article-view-content-div",  # 딜사이트 등 NDSoft 계열
    ".article-body",
    ".article_body",
    ".news_cnt_detail_wrap",  # 매일경제
    ".article-txt",
    ".view_cont",
    ".viewBox",  # 더벨 일부
    "[itemprop='articleBody']",
    "article",
]

_TITLE_SELECTORS = [
    "#title_area",
    "h2.media_end_head_headline",
    "h1.headline",
    "h1.heading",
    "h1.news_ttl",
    "h1",
    "meta[property='og:title']",
]


def _clean_article_text(text: str) -> str:
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    kept = [ln for ln in lines if ln and len(ln) >= 2]
    joined = "\n\n".join(kept)
    return joined[:18_000]


def fetch_article_from_url(url: str) -> FetchedArticle:
    """기사 URL에서 제목·매체명·본문 텍스트를 안전하게 추출합니다."""
    clean_url = (url or "").strip()
    if not clean_url or not clean_url.startswith(("http://", "https://")):
        return FetchedArticle(ok=False, url=clean_url, message="http:// 또는 https://로 시작하는 기사 링크를 입력하세요.")

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8",
    }

    try:
        resp = requests.get(clean_url, headers=headers, timeout=15)
        if resp.status_code != 200:
            return FetchedArticle(
                ok=False,
                url=clean_url,
                message=f"기사 페이지를 불러오지 못했습니다 (HTTP {resp.status_code}). 아래 입력란에 기사 본문을 직접 붙여넣어 주세요.",
            )
        # 인코딩 자동 보정
        if resp.encoding is None or resp.encoding.lower() == "iso-8859-1":
            resp.encoding = resp.apparent_encoding or "utf-8"
        html_text = resp.text
    except requests.RequestException as exc:
        return FetchedArticle(
            ok=False,
            url=clean_url,
            message=f"기사 링크 접속 실패({exc}). 아래 입력란에 기사 본문을 직접 붙여넣어 주세요.",
        )

    soup = BeautifulSoup(html_text, "html.parser")

    # 제목 추출
    title = ""
    for sel in _TITLE_SELECTORS:
        el = soup.select_one(sel)
        if el is not None:
            cand = el.get("content", "") if el.name == "meta" else el.get_text(" ", strip=True)
            if cand and len(cand.strip()) >= 4:
                title = cand.strip()
                break
    if not title and soup.title:
        title = soup.title.get_text(" ", strip=True)

    # 매체명 추정
    media = ""
    site_meta = soup.select_one("meta[property='og:site_name']")
    if site_meta and site_meta.get("content"):
        media = str(site_meta.get("content")).strip()
    if not media:
        media = urlparse(clean_url).netloc

    # 불필요 요소 제거
    for tag in soup.select("script, style, noscript, iframe, aside, nav, footer, .img_desc, .end_photo_org, .reporter_area, .copyright"):
        tag.decompose()

    # 본문 추출
    body = ""
    for sel in _BODY_SELECTORS:
        el = soup.select_one(sel)
        if el is not None:
            # br 태그를 줄바꿈으로 변환해 문단 유지
            for br in el.find_all("br"):
                br.replace_with("\n")
            cand = _clean_article_text(el.get_text("\n"))
            if len(cand) >= 120:
                body = cand
                break

    if not body:
        # <p> 태그 폴백
        p_texts = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
        long_ps = [t for t in p_texts if len(t) >= 35]
        body = _clean_article_text("\n\n".join(long_ps))

    if len(body) < 80:
        return FetchedArticle(
            ok=False,
            url=clean_url,
            title=title,
            media=media,
            body=body,
            message="기사 본문을 자동으로 충분히 추출하지 못했습니다(유료·로그인 기사 또는 동적 렌더링 페이지). 아래 본문 입력란에 기사 내용을 직접 붙여넣고 팩트체크를 실행하세요.",
        )

    return FetchedArticle(
        ok=True,
        url=clean_url,
        title=title,
        media=media,
        body=body,
        message=f"기사 본문 추출 완료 ({len(body):,}자)",
    )
