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


_ARTICLE_FETCHER_CLEAN_V2 = True

_NOISE_SELECTORS = (
    "script, style, noscript, iframe, aside, nav, footer, button, "
    ".img_desc, .end_photo_org, .reporter_area, .copyright, .article_copy, .article-copy, "
    ".byline, .writer, .journalist, .tag_area, .tags, .tag-list, .hashtag, .hash_tag, "
    ".article-tags, .news_tag, .article_tag, .related, .rel_article, .ad_wrap, "
    ".advertisement, .share, .sns_share, .quick-tool"
)

_BLOCK_TAGS = {
    "p",
    "div",
    "section",
    "article",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "li",
    "blockquote",
    "tr",
    "dt",
    "dd",
    "figcaption",
}

_EMAIL_ONLY_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_EMAIL_IN_LINE_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_HASHTAG_LINE_RE = re.compile(r"^(?:#\S+\s*)+$")
_BYLINE_ROLE_RE = re.compile(r"^(?:기자|특파원|인턴기자|수습기자|편집위원|논설위원|부장|팀장|차장)$")
_KR_NAME_RE = re.compile(r"^[가-힣]{2,4}$")


def _extract_block_aware_text(el) -> str:
    """인라인 태그(span/strong/a) 사이 불필요한 줄바꿈을 만들지 않고 실제 문단(블록·br) 단위로만 텍스트를 추출합니다."""
    for bad in el.select(_NOISE_SELECTORS):
        bad.decompose()
    for br in el.find_all("br"):
        br.replace_with("\n")
    for blk in el.find_all(_BLOCK_TAGS):
        blk.append("\n")
    return el.get_text("")


def _clean_article_text(text: str) -> str:
    """과도한 줄바꿈·해시태그 분산·기자명 쪼개짐을 정리해 자연스러운 기사 문단으로 정돈합니다."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    raw_lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in normalized.splitlines()]

    # 연속 빈 줄을 단일 빈 줄로 압축하되, 비어있지 않은 줄은 우선 보존
    compact_lines: list[str] = []
    for ln in raw_lines:
        if not ln:
            if compact_lines and compact_lines[-1] != "":
                compact_lines.append("")
            continue
        if len(ln) == 1 and ln in ("|", "/", "·", "•", "-", "▶", "■", "◆"):
            continue
        compact_lines.append(ln)
    while compact_lines and compact_lines[-1] == "":
        compact_lines.pop()

    # 비어있지 않은 줄 기준으로 쪼개진 해시태그(#태그)와 기자 바이라인(이름 + 기자 + 이메일) 병합
    non_empty = [ln for ln in compact_lines if ln]
    merged: list[str] = []
    i = 0
    n = len(non_empty)
    while i < n:
        cur = non_empty[i]
        # 1) 연속된 해시태그 줄(#코오롱글로벌 / #삼성전자 / ...) -> 한 줄로 병합
        if _HASHTAG_LINE_RE.match(cur):
            tags = [cur]
            while i + 1 < n and _HASHTAG_LINE_RE.match(non_empty[i + 1]):
                i += 1
                tags.append(non_empty[i])
            merged.append(" ".join(tags))
            i += 1
            continue

        # 2) 쪼개진 기자 바이라인("송호길" / "기자" / "hg@...") -> 한 줄로 병합
        if _KR_NAME_RE.match(cur) and i + 1 < n and _BYLINE_ROLE_RE.match(non_empty[i + 1]):
            parts = [cur, non_empty[i + 1]]
            i += 1
            if i + 1 < n and _EMAIL_ONLY_RE.match(non_empty[i + 1]):
                i += 1
                parts.append(non_empty[i])
            merged.append(" ".join(parts))
            i += 1
            continue

        # 3) 단독 이메일이 직전 기자명 줄 바로 뒤에 오면 같은 줄로 병합
        if _EMAIL_ONLY_RE.match(cur) and merged and ("기자" in merged[-1] or "특파원" in merged[-1]) and len(merged[-1]) <= 30:
            merged[-1] = f"{merged[-1]} {cur}"
            i += 1
            continue

        merged.append(cur)
        i += 1

    # 문단 조립: 짧은 메타/태그/소제목 줄은 단일 줄바꿈(\n), 본문 문단 사이는 깔끔한 문단 구분(\n\n)
    if not merged:
        return ""
    out_parts: list[str] = [merged[0]]
    for prev, cur in zip(merged, merged[1:]):
        prev_is_meta = bool(_HASHTAG_LINE_RE.match(prev) or _EMAIL_IN_LINE_RE.search(prev))
        cur_is_meta = bool(_HASHTAG_LINE_RE.match(cur) or _EMAIL_IN_LINE_RE.search(cur))
        if prev_is_meta and cur_is_meta:
            out_parts.append("\n" + cur)
        else:
            out_parts.append("\n\n" + cur)

    joined = "".join(out_parts)
    joined = re.sub(r"\n{3,}", "\n\n", joined).strip()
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
    for tag in soup.select(_NOISE_SELECTORS):
        tag.decompose()

    # 본문 추출 (인라인 태그 사이 과도한 줄바꿈 방지)
    body = ""
    for sel in _BODY_SELECTORS:
        el = soup.select_one(sel)
        if el is not None:
            cand = _clean_article_text(_extract_block_aware_text(el))
            if len(cand) >= 120:
                body = cand
                break

    if not body:
        # <p> 태그 폴백
        p_texts = [p.get_text("", strip=True) for p in soup.find_all("p")]
        long_ps = [re.sub(r"[ \t]+", " ", t).strip() for t in p_texts if len(t.strip()) >= 35]
        body = _clean_article_text("\n".join(long_ps))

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
