"""
OTR 팩트체크 결과 리포트(HTML) 생성 모듈.

기사 원문 전체를 그대로 보여주면서
- 공시·자료와 다른 숫자에는 취소선 + 번호 배지 + 공시 링크(다트 전자공시)와 확인된 값을 붙이고
- 사람이 확인해야 할 부분(일부 확인 / 공시에서 확인 안 됨)은 노란색으로 표시하며
- 하단에 불일치 표 / 확인 필요 표 / 일치 항목 표를 제공하는 독립 실행형 HTML 문서를 만듭니다.
"""

from __future__ import annotations

import html as _html
import io as _io
import re as _re
from pathlib import Path as _Path
from typing import Any

_VERDICT_ORDER = ("불일치", "일치", "일부 확인", "공시에서 확인 안 됨")
_DART_CORP_SEARCH_URL = (
    "https://dart.fss.or.kr/dsab007/main.do?option=corp&textCrpNm=%EC%BD%94%EC%98%A4%EB%A1%B1%EA%B8%80%EB%A1%9C%EB%B2%8C"
)

_STANDALONE_KO_1CHAR = frozenset(
    "것수등및더또그이저한두세네큰새전현총약안못잘다각매별간내외중상하앞뒤"
)
_KO_SYL_RE = r"[가-힣]"
_SENT_END_RE = _re.compile(r'[.!?…]["”\'’)\]]*$')
_NXT_BOUNDARY_RE = _re.compile(
    r"^(?:[\[\(\-•·▪※▶■○]|https?://|\d{2,4}\s*[./년]\s*\d{1,2}\s*[./월])"
)

_CSS = """
body{margin:0;background:#f4f5f7;color:#1f2328;font:17px/1.85 'Malgun Gothic','Apple SD Gothic Neo',sans-serif}
main{max-width:860px;margin:0 auto;padding:12px 16px 40px}
h1{font-size:22px;margin:0 0 8px} h2{font-size:21px;line-height:1.5;margin:0 0 4px} h3{font-size:17px;margin:28px 0 8px}
.meta{color:#59636e;font-size:14px;line-height:1.7;margin:0 0 18px;padding:0;list-style:none}
article{background:#fff;border:1px solid #d9dee3;border-radius:8px;padding:24px 28px;margin:0 0 20px}
article p{margin:0 0 14px;text-align:justify;text-justify:inter-word;word-break:keep-all;overflow-wrap:break-word;line-height:1.85}
del{color:#b42318;text-decoration:line-through;text-decoration-thickness:2px}
.no{display:inline-block;min-width:20px;padding:0 5px;box-sizing:border-box;border-radius:10px;background:#b42318;color:#fff;
 font-size:12px;line-height:20px;font-weight:700;text-align:center;margin:0 3px;vertical-align:2px}
.no.chkno{background:#7a4d00}
.src{color:#475569;font-size:14px;font-weight:500} .src a,td a{color:#0b5394;font-weight:600;text-decoration:underline;cursor:pointer}
mark{background:#fff1b8;color:inherit;padding:0 2px} .chk{color:#7a4d00;font-size:14px}
.wrap{overflow-x:auto} table{border-collapse:collapse;width:100%;font-size:14px;line-height:1.6}
th,td{border:1px solid #d9dee3;padding:8px 10px;text-align:left;vertical-align:top;word-break:keep-all;overflow-wrap:break-word} th{background:#f4f5f7;white-space:nowrap}
details{margin:24px 0} summary{cursor:pointer;font-weight:700;font-size:16px}
.summary-box{background:#fff;border:1px solid #d9dee3;border-radius:8px;padding:14px 18px;font-size:15px;line-height:1.75;margin:16px 0;text-align:justify;text-justify:inter-word;word-break:keep-all;overflow-wrap:break-word}
@media(max-width:600px){article{padding:20px 16px}}
"""


def _should_join_no_space(prev: str, nxt: str) -> bool:
    """PDF/웹 인쇄물 줄바꿈으로 단어나 숫자+단위가 잘린 경우 공백 없이 이어 붙입니다."""
    if not prev or not nxt:
        return False
    if prev[-1].isdigit() and nxt[0] in "일월년명건원억조배개위차호단동층%":
        return True
    m_prev = _re.search(r"(?:^|\s)([가-힣])$", prev)
    if m_prev and m_prev.group(1) not in _STANDALONE_KO_1CHAR and _re.match(_KO_SYL_RE, nxt[0]):
        return True
    m_nxt = _re.match(r"^([가-힣])(?:\s|[.,!?…·\"'”’\)\]]|$)", nxt)
    if (
        _re.match(_KO_SYL_RE, prev[-1])
        and m_nxt
        and m_nxt.group(1) not in _STANDALONE_KO_1CHAR
    ):
        return True
    return False


def normalize_article_paragraphs(text: str) -> str:
    """PDF·인쇄 기사 본문의 강제 줄바꿈을 문단 단위로 자연스럽게 재결합합니다."""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not raw.strip():
        return ""
    paragraphs: list[str] = []
    cur = ""
    for raw_line in raw.split("\n"):
        ln = _re.sub(r"^\[p\.\d+\]\s*", "", raw_line)
        ln = _re.sub(r"[ \t]+", " ", ln).strip()
        if not ln:
            if cur:
                paragraphs.append(cur)
                cur = ""
            continue
        if not cur:
            cur = ln
            continue
        can_join = (
            len(cur) >= 34
            and not _SENT_END_RE.search(cur)
            and ("..." not in cur or len(cur) >= 48)
            and not _NXT_BOUNDARY_RE.match(ln)
        )
        if can_join:
            joiner = "" if _should_join_no_space(cur, ln) else " "
            cur = f"{cur}{joiner}{ln}"
        else:
            paragraphs.append(cur)
            cur = ln
    if cur:
        paragraphs.append(cur)
    return "\n".join(paragraphs)


def _esc(text: Any) -> str:
    return _html.escape(str(text or ""), quote=True)


def _dart_url(rcept_no: str) -> str:
    return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={_esc(rcept_no)}"


def _label_for(rno: str, labels: dict[str, dict[str, str]]) -> str:
    meta = labels.get(rno) or {}
    dt = str(meta.get("rcept_dt", ""))
    nm = str(meta.get("report_nm", "")) or "공시"
    if len(dt) == 8 and dt.isdigit():
        return f"{int(dt[4:6])}월{int(dt[6:8]):02d}일 {nm}"
    return nm


def _links_html(rnos: list[str], labels: dict[str, dict[str, str]]) -> str:
    anchors = [
        f'<a href="{_dart_url(r)}" target="_blank" rel="noopener">{_esc(_label_for(r, labels))}</a>'
        for r in rnos
        if str(r).strip()
    ]
    return ", ".join(anchors)


def _one_line(text: Any) -> str:
    return " ".join(str(text or "").split())


def _locate(body: str, claim: dict[str, Any], taken: list[tuple[int, int]]) -> tuple[int, int] | None:
    phrase = str(claim.get("article_phrase") or "").strip()
    if not phrase or "\n" in phrase:
        return None
    sent = str(claim.get("sentence") or "").strip()
    start = -1
    if sent:
        s_idx = body.find(sent)
        if s_idx >= 0:
            start = body.find(phrase, s_idx, s_idx + len(sent) + 2)
            if start >= 0:
                end = start + len(phrase)
                if not any(not (end <= a or start >= b) for a, b in taken):
                    return start, end
    # 문장 매칭 실패 시 본문 전체에서 겹치지 않는 첫 출현 위치
    pos = 0
    while True:
        start = body.find(phrase, pos)
        if start < 0:
            return None
        end = start + len(phrase)
        if not any(not (end <= a or start >= b) for a, b in taken):
            return start, end
        pos = start + 1


def count_verdicts(claims: list[dict[str, Any]]) -> dict[str, int]:
    out = {v: 0 for v in _VERDICT_ORDER}
    for c in claims:
        v = str(c.get("verdict", ""))
        if v in out:
            out[v] += 1
    return out


def _resolve_note_link(
    note_text: str,
    *,
    source_labels: dict[str, dict[str, str]],
    doc_sources: list[dict[str, Any]],
    app_base_url: str,
) -> str:
    """source_notes 또는 DB 출처 문구에 연결 가능한 실제 URL(공시·업로드 파일·코멘트)을 찾습니다."""
    txt = str(note_text or "").strip()
    if not txt:
        return ""
    m_rno = _re.search(r"\b(20\d{12})\b", txt)
    if m_rno:
        return _dart_url(m_rno.group(1))
    base = (app_base_url or "https://ontherecord-pr.streamlit.app").rstrip("/")
    low = txt.lower()
    for src in doc_sources or []:
        kind = str(src.get("kind") or "")
        if kind == "dart":
            rno = str(src.get("rcept_no") or "").strip()
            rnm = str(src.get("report_nm") or "").strip()
            rdt = str(src.get("rcept_dt") or "").strip()
            dt_iso = f"{rdt[:4]}-{rdt[4:6]}-{rdt[6:8]}" if len(rdt) == 8 else ""
            dt_dot = dt_iso.replace("-", ".") if dt_iso else ""
            if (rno and rno in txt) or (rnm and len(rnm) >= 3 and rnm.lower() in low) or (dt_iso and (dt_iso in txt or dt_dot in txt)):
                return str(src.get("url") or (f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rno}" if rno else ""))
        elif kind == "ref":
            rid = src.get("id")
            rtitle = str(src.get("title") or "").strip()
            rtype = str(src.get("doc_type") or "").strip()
            rdate = str(src.get("release_date") or "").strip()
            if not rid:
                continue
            if (rtitle and len(rtitle) >= 3 and rtitle.lower() in low) or (
                rtype and rtype.lower() in low and (not rdate or rdate[:7] in txt or rdate.replace("-", ".")[:7] in txt)
            ) or (rdate and (rdate in txt or rdate.replace("-", ".") in txt)):
                return f"{base}/?view_doc={rid}"
        elif kind == "archive":
            aid = src.get("id")
            udate = str(src.get("updated_at") or "")[:10]
            ustatus = str(src.get("status") or "").strip()
            if not aid:
                continue
            if "코멘트" in txt and ((udate and udate in txt) or (ustatus and ustatus in txt) or "코멘트 db" in low):
                return f"{base}/?view_comment={aid}"
    if any(k in txt for k in ("DART", "전자공시", "공시")):
        return _DART_CORP_SEARCH_URL
    return ""


def _format_note_html(
    note_text: str,
    *,
    source_labels: dict[str, dict[str, str]],
    doc_sources: list[dict[str, Any]],
    app_base_url: str,
) -> str:
    clean = _one_line(note_text)
    if not clean:
        return ""
    href = _resolve_note_link(clean, source_labels=source_labels, doc_sources=doc_sources, app_base_url=app_base_url)
    if href:
        return f'<a href="{_esc(href)}" target="_blank" rel="noopener noreferrer">{_esc(clean)}</a>'
    return _esc(clean)


def _format_note_pdf(
    note_text: str,
    *,
    source_labels: dict[str, dict[str, str]],
    doc_sources: list[dict[str, Any]],
    app_base_url: str,
) -> str:
    clean = _one_line(note_text)
    if not clean:
        return ""
    href = _resolve_note_link(clean, source_labels=source_labels, doc_sources=doc_sources, app_base_url=app_base_url)
    if href:
        return f'<link href="{_esc(href)}" color="#0b5394"><u>{_esc(clean)}</u></link>'
    return _esc(clean)


def _format_dbv_html(db_val: str, has_rnos: bool) -> str:
    clean = _one_line(db_val)
    if not clean:
        return ""
    if not has_rnos and any(k in clean for k in ("DART", "전자공시")):
        return f'<a href="{_esc(_DART_CORP_SEARCH_URL)}" target="_blank" rel="noopener noreferrer">{_esc(clean)}</a>'
    return _esc(clean)


def _format_dbv_pdf(db_val: str, has_rnos: bool) -> str:
    clean = _one_line(db_val)
    if not clean:
        return ""
    if not has_rnos and any(k in clean for k in ("DART", "전자공시")):
        return f'<link href="{_esc(_DART_CORP_SEARCH_URL)}" color="#0b5394"><u>{_esc(clean)}</u></link>'
    return _esc(clean)


def build_factcheck_report_html(
    *,
    title: str,
    media: str,
    url: str,
    published: str,
    article_body: str,
    claims: list[dict[str, Any]],
    source_labels: dict[str, dict[str, str]],
    summary: str = "",
    correction: str = "",
    doc_sources: list[dict[str, Any]] | None = None,
    app_base_url: str = "https://ontherecord-pr.streamlit.app",
) -> str:
    body = normalize_article_paragraphs(article_body or "")
    counts = count_verdicts(claims)
    _docs = list(doc_sources or [])

    # 번호 부여: 불일치(기사 등장 순) -> 확인 필요(일부 확인 · 공시에서 확인 안 됨)
    def _order_key(c: dict[str, Any]) -> int:
        idx = body.find(str(c.get("sentence") or "").strip()) if c.get("sentence") else -1
        return idx if idx >= 0 else 10**9

    mismatch = sorted([c for c in claims if c.get("verdict") == "불일치"], key=_order_key)
    needcheck = sorted([c for c in claims if c.get("verdict") in ("일부 확인", "공시에서 확인 안 됨")], key=_order_key)
    matched = [c for c in claims if c.get("verdict") == "일치"]
    numbered: list[dict[str, Any]] = []
    for i, c in enumerate(mismatch + needcheck, start=1):
        cc = dict(c)
        cc["_no"] = i
        numbered.append(cc)

    # 본문 마킹 구간 계산
    taken: list[tuple[int, int]] = []
    marks: list[tuple[int, int, dict[str, Any]]] = []
    for c in numbered:
        span = _locate(body, c, taken)
        if span is not None:
            taken.append(span)
            marks.append((span[0], span[1], c))
    marks.sort(key=lambda t: t[0])

    pieces: list[str] = []
    cursor = 0
    for start, end, c in marks:
        pieces.append(_esc(body[cursor:start]))
        phrase = _esc(body[start:end])
        no = c["_no"]
        rnos = [str(r) for r in (c.get("source_rcept_nos") or [])]
        if c.get("verdict") == "불일치":
            prefix_parts: list[str] = []
            if rnos:
                prefix_parts.append("다트 전자공시 " + _links_html(rnos, source_labels))
            if c.get("source_notes"):
                prefix_parts.append(
                    _format_note_html(c["source_notes"], source_labels=source_labels, doc_sources=_docs, app_base_url=app_base_url)
                )
            inner = " ".join(prefix_parts)
            dbv = _format_dbv_html(str(c.get("db_value") or ""), bool(rnos))
            if dbv:
                inner = f"{inner} · {dbv}" if inner else dbv
            pieces.append(
                f'<del>{phrase}</del><span class="no">{no}</span><span class="src">[{inner}]</span>'
            )
        else:
            reason = _one_line(c.get("reasoning")) or (
                "공시·IR 자료에서 확인되지 않아 담당자 확인이 필요합니다." if c.get("verdict") == "공시에서 확인 안 됨" else "일부만 확인되었습니다."
            )
            pieces.append(
                f'<mark>{phrase}</mark><span class="no chkno">{no}</span><span class="chk">[확인 필요: {_esc(reason)}]</span>'
            )
        cursor = end
    pieces.append(_esc(body[cursor:]))
    marked_html = "".join(pieces)
    paragraphs = "\n".join(f"<p>{ln}</p>" for ln in marked_html.split("\n") if ln.strip())

    meta_items: list[str] = []
    if published:
        meta_items.append(f"발행일 {_esc(published)}")
    if media:
        meta_items.append(f"매체 {_esc(media)}")
    if url:
        meta_items.append(f'<a href="{_esc(url)}" target="_blank" rel="noopener">기사 원문 링크</a>')
    meta_items.append(
        f"주장 {len(claims)}건: 불일치 {counts['불일치']}, 일치 {counts['일치']}, 일부 확인 {counts['일부 확인']}, 공시에서 확인 안 됨 {counts['공시에서 확인 안 됨']}"
    )
    meta_html = "".join(f"<li>{m}</li>" for m in meta_items)

    parts: list[str] = [
        "<!DOCTYPE html><html lang=ko><head><meta charset=utf-8>",
        "<meta name=viewport content='width=device-width,initial-scale=1'>",
        f"<title>뉴스 팩트체크 결과</title><style>{_CSS}</style></head><body><main>",
        "<article>",
    ]
    if title:
        parts.append(f"<h2>{_esc(title)}</h2>")
    parts.append(f"<ul class=meta>{meta_html}</ul>")
    parts.append(paragraphs)
    parts.append("</article>")

    if summary:
        parts.append(f'<h3>총평</h3><div class="summary-box">{_esc(summary)}</div>')

    if mismatch:
        rows: list[str] = []
        for c in numbered:
            if c.get("verdict") != "불일치":
                continue
            rnos = [str(r) for r in (c.get("source_rcept_nos") or [])]
            src_cell = _links_html(rnos, source_labels)
            if c.get("source_notes"):
                _sn_html = _format_note_html(c["source_notes"], source_labels=source_labels, doc_sources=_docs, app_base_url=app_base_url)
                src_cell = (src_cell + "<br>" if src_cell else "") + _sn_html
            db_cell = _format_dbv_html(str(c.get("db_value") or ""), bool(rnos))
            if c.get("reasoning"):
                db_cell += f"<br><span class='chk'>{_esc(_one_line(c['reasoning']))}</span>"
            rows.append(
                f'<tr><td><span class="no">{c["_no"]}</span></td><td>{_esc(c.get("item_label"))}</td>'
                f'<td>{_esc(c.get("article_value"))}</td><td>{db_cell}</td><td>{src_cell}</td></tr>'
            )
        parts.append(
            '<h3>공시와 다른 부분</h3><div class="wrap"><table><tr><th>번호</th><th>항목</th><th>기사</th><th>공시</th><th>출처</th></tr>'
            + "".join(rows)
            + "</table></div>"
        )

    if needcheck:
        rows = []
        for c in numbered:
            if c.get("verdict") not in ("일부 확인", "공시에서 확인 안 됨"):
                continue
            rnos = [str(r) for r in (c.get("source_rcept_nos") or [])]
            src_cell = _links_html(rnos, source_labels)
            if c.get("source_notes"):
                _sn_html = _format_note_html(c["source_notes"], source_labels=source_labels, doc_sources=_docs, app_base_url=app_base_url)
                src_cell = (src_cell + "<br>" if src_cell else "") + _sn_html
            note = _esc(_one_line(c.get("reasoning")))
            dbv = _esc(_one_line(c.get("db_value")))
            judge = f"{_esc(c.get('verdict'))}" + (f"<br>확인된 값: {dbv}" if dbv else "")
            rows.append(
                f'<tr><td><span class="no chkno">{c["_no"]}</span></td><td>{_esc(c.get("item_label"))}</td>'
                f'<td>{_esc(c.get("article_value"))}</td><td>{judge}</td><td>{note}</td><td>{src_cell}</td></tr>'
            )
        parts.append(
            '<h3>사람이 확인할 부분</h3><div class="wrap"><table><tr><th>번호</th><th>항목</th><th>기사</th><th>판정</th><th>사유·계산</th><th>출처</th></tr>'
            + "".join(rows)
            + "</table></div>"
        )

    if matched:
        rows = []
        for c in matched:
            rnos = [str(r) for r in (c.get("source_rcept_nos") or [])]
            src_cell = _links_html(rnos, source_labels)
            if c.get("source_notes"):
                _sn_html = _format_note_html(c["source_notes"], source_labels=source_labels, doc_sources=_docs, app_base_url=app_base_url)
                src_cell = (src_cell + "<br>" if src_cell else "") + _sn_html
            rows.append(
                f'<tr><td>{_esc(c.get("item_label"))}</td><td>{_esc(c.get("article_value"))}</td>'
                f'<td>{_esc(_one_line(c.get("db_value")))}</td><td>{_esc(_one_line(c.get("reasoning")))}</td><td>{src_cell}</td></tr>'
            )
        parts.append(
            f'<details><summary>일치로 확인된 주장 {len(matched)}건</summary><div class="wrap"><table>'
            "<tr><th>항목</th><th>기사</th><th>확인된 값</th><th>근거·계산</th><th>출처</th></tr>"
            + "".join(rows)
            + "</table></div></details>"
        )

    if correction:
        parts.append(f'<h3>기자·데스크 정정 및 보완 요청 문안</h3><div class="summary-box">{_esc(correction)}</div>')

    parts.append("</main></body></html>")
    return "".join(parts)


def _register_korean_fonts() -> tuple[str, str]:
    """Windows/Linux/macOS 환경에서 사용 가능한 한글 TTF 폰트를 등록하고 (regular, bold) 이름을 반환합니다."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfbase.ttfonts import TTFont

    candidates = [
        (_Path("C:/Windows/Fonts/malgun.ttf"), _Path("C:/Windows/Fonts/malgunbd.ttf")),
        (_Path("/usr/share/fonts/truetype/nanum/NanumGothic.ttf"), _Path("/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf")),
        (_Path("/usr/share/fonts/truetype/nanum/NanumBarunGothic.ttf"), _Path("/usr/share/fonts/truetype/nanum/NanumBarunGothicBold.ttf")),
        (_Path("/System/Library/Fonts/Supplemental/AppleGothic.ttf"), _Path("/System/Library/Fonts/Supplemental/AppleGothic.ttf")),
    ]
    for reg_path, bold_path in candidates:
        if reg_path.exists():
            reg_name = "OTRKorean"
            bold_name = "OTRKoreanBold"
            try:
                if reg_name not in pdfmetrics.getRegisteredFontNames():
                    pdfmetrics.registerFont(TTFont(reg_name, str(reg_path)))
                if bold_path.exists():
                    if bold_name not in pdfmetrics.getRegisteredFontNames():
                        pdfmetrics.registerFont(TTFont(bold_name, str(bold_path)))
                else:
                    bold_name = reg_name
                pdfmetrics.registerFontFamily(
                    reg_name,
                    normal=reg_name,
                    bold=bold_name,
                    italic=reg_name,
                    boldItalic=bold_name,
                )
                return reg_name, bold_name
            except Exception:
                continue

    cid_name = "HYGothic-Medium"
    try:
        if cid_name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(UnicodeCIDFont(cid_name))
    except Exception:
        pass
    return cid_name, cid_name


def _pdf_links_markup(rnos: list[str], labels: dict[str, dict[str, str]]) -> str:
    anchors = [
        f'<link href="{_dart_url(r)}" color="#0b5394"><u>{_esc(_label_for(r, labels))}</u></link>'
        for r in rnos
        if str(r).strip()
    ]
    return ", ".join(anchors)


def build_factcheck_report_pdf(
    *,
    title: str,
    media: str,
    url: str,
    published: str,
    article_body: str,
    claims: list[dict[str, Any]],
    source_labels: dict[str, dict[str, str]],
    summary: str = "",
    correction: str = "",
    legacy_items: list[dict[str, Any]] | None = None,
    doc_sources: list[dict[str, Any]] | None = None,
    app_base_url: str = "https://ontherecord-pr.streamlit.app",
) -> bytes:
    """팩트체크 결과 전체(마킹된 기사 본문·총평·대조표·정정 요청 문안)를 한글 PDF 바이트로 생성합니다."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_JUSTIFY, TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    reg_font, bold_font = _register_korean_fonts()
    body = normalize_article_paragraphs(article_body or "")
    counts = count_verdicts(claims)
    _docs = list(doc_sources or [])

    def _order_key(c: dict[str, Any]) -> int:
        idx = body.find(str(c.get("sentence") or "").strip()) if c.get("sentence") else -1
        return idx if idx >= 0 else 10**9

    mismatch = sorted([c for c in claims if c.get("verdict") == "불일치"], key=_order_key)
    needcheck = sorted([c for c in claims if c.get("verdict") in ("일부 확인", "공시에서 확인 안 됨")], key=_order_key)
    matched = [c for c in claims if c.get("verdict") == "일치"]
    numbered: list[dict[str, Any]] = []
    for i, c in enumerate(mismatch + needcheck, start=1):
        cc = dict(c)
        cc["_no"] = i
        numbered.append(cc)

    buf = _io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title="뉴스 팩트체크 결과",
    )
    avail_w = A4[0] - 32 * mm

    st_h1 = ParagraphStyle(
        "otr_h1", fontName=bold_font, fontSize=15, leading=21, textColor=colors.HexColor("#0F2942"), spaceAfter=4
    )
    st_h2 = ParagraphStyle(
        "otr_h2", fontName=bold_font, fontSize=13, leading=19, textColor=colors.HexColor("#1F2328"), spaceAfter=4
    )
    st_h3 = ParagraphStyle(
        "otr_h3", fontName=bold_font, fontSize=11, leading=16, textColor=colors.HexColor("#0F2942"), spaceBefore=10, spaceAfter=4
    )
    st_meta = ParagraphStyle(
        "otr_meta", fontName=reg_font, fontSize=8.5, leading=13, textColor=colors.HexColor("#59636E"), spaceAfter=4
    )
    st_body = ParagraphStyle(
        "otr_body",
        fontName=reg_font,
        fontSize=9.5,
        leading=16,
        alignment=TA_JUSTIFY,
        textColor=colors.HexColor("#1F2328"),
        spaceAfter=6,
        splitLongWords=1,
    )
    st_tbl_hdr = ParagraphStyle(
        "otr_th", fontName=bold_font, fontSize=8.2, leading=12, alignment=TA_LEFT, textColor=colors.HexColor("#1F2328")
    )
    st_tbl_cell = ParagraphStyle(
        "otr_td", fontName=reg_font, fontSize=8.2, leading=12.5, alignment=TA_LEFT, textColor=colors.HexColor("#1F2328"), splitLongWords=1
    )

    story: list[Any] = []

    if title:
        story.append(Paragraph(_esc(title), st_h2))
    meta_parts: list[str] = []
    if published:
        meta_parts.append(f"발행일 {_esc(published)}")
    if media:
        meta_parts.append(f"매체 {_esc(media)}")
    if url:
        meta_parts.append(f'<link href="{_esc(url)}" color="#0b5394"><u>기사 원문 링크</u></link>')
    if claims:
        meta_parts.append(
            f"주장 {len(claims)}건 (불일치 {counts['불일치']} · 일치 {counts['일치']} · "
            f"일부 확인 {counts['일부 확인']} · 공시에서 확인 안 됨 {counts['공시에서 확인 안 됨']})"
        )
    elif legacy_items:
        meta_parts.append(f"검출 항목 {len(legacy_items)}건")
    if meta_parts:
        story.append(Paragraph(" | ".join(meta_parts), st_meta))
        story.append(Spacer(1, 4))

    # 본문 마킹 생성
    if numbered:
        taken: list[tuple[int, int]] = []
        marks: list[tuple[int, int, dict[str, Any]]] = []
        for c in numbered:
            span = _locate(body, c, taken)
            if span is not None:
                taken.append(span)
                marks.append((span[0], span[1], c))
        marks.sort(key=lambda t: t[0])
        pieces: list[str] = []
        cursor = 0
        for start, end, c in marks:
            pieces.append(_esc(body[cursor:start]))
            phrase = _esc(body[start:end])
            no = c["_no"]
            rnos = [str(r) for r in (c.get("source_rcept_nos") or [])]
            if c.get("verdict") == "불일치":
                prefix_parts: list[str] = []
                if rnos:
                    prefix_parts.append("다트 전자공시 " + _pdf_links_markup(rnos, source_labels))
                if c.get("source_notes"):
                    prefix_parts.append(
                        _format_note_pdf(c["source_notes"], source_labels=source_labels, doc_sources=_docs, app_base_url=app_base_url)
                    )
                inner = " ".join(prefix_parts)
                dbv = _format_dbv_pdf(str(c.get("db_value") or ""), bool(rnos))
                if dbv:
                    inner = f"{inner} · {dbv}" if inner else dbv
                pieces.append(
                    f'<strike><font color="#b42318">{phrase}</font></strike>'
                    f' <font color="#b42318"><b>[{no}]</b></font>'
                    f' <font color="#475569" size="8">[{inner}]</font>'
                )
            else:
                reason = _one_line(c.get("reasoning")) or (
                    "공시·IR 자료에서 확인되지 않아 담당자 확인이 필요합니다."
                    if c.get("verdict") == "공시에서 확인 안 됨"
                    else "일부만 확인되었습니다."
                )
                pieces.append(
                    f'<font backColor="#fff1b8">{phrase}</font>'
                    f' <font color="#7a4d00"><b>[{no}]</b></font>'
                    f' <font color="#7a4d00" size="8">[확인 필요: {_esc(reason)}]</font>'
                )
            cursor = end
        pieces.append(_esc(body[cursor:]))
        marked_text = "".join(pieces)
    elif legacy_items:
        taken = []
        leg_marks: list[tuple[int, int, dict[str, Any]]] = []
        for it in legacy_items:
            phrase = str(it.get("original_phrase") or "").strip()
            if not phrase or "\n" in phrase:
                continue
            pos = 0
            while True:
                s_idx = body.find(phrase, pos)
                if s_idx < 0:
                    break
                e_idx = s_idx + len(phrase)
                if not any(not (e_idx <= a or s_idx >= b) for a, b in taken):
                    taken.append((s_idx, e_idx))
                    leg_marks.append((s_idx, e_idx, it))
                    break
                pos = s_idx + 1
        leg_marks.sort(key=lambda t: t[0])
        pieces = []
        cursor = 0
        for s_idx, e_idx, it in leg_marks:
            pieces.append(_esc(body[cursor:s_idx]))
            fact_txt = _esc(_one_line(it.get("corrected_fact")))
            pieces.append(
                f'<strike><font color="#b42318">{_esc(body[s_idx:e_idx])}</font></strike>'
                f' <font color="#b42318"><b>[{fact_txt}]</b></font>'
            )
            cursor = e_idx
        pieces.append(_esc(body[cursor:]))
        marked_text = "".join(pieces)
    else:
        marked_text = _esc(body)

    body_paras = [Paragraph(ln, st_body) for ln in marked_text.split("\n") if ln.strip()]
    if body_paras:
        art_tbl = Table([[p] for p in body_paras], colWidths=[avail_w])
        art_tbl.setStyle(
            TableStyle(
                [
                    ("BOX", (0, 0), (-1, -1), 0.7, colors.HexColor("#D9DEE3")),
                    ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                    ("LEFTPADDING", (0, 0), (-1, -1), 10),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                    ("TOPPADDING", (0, 0), (0, 0), 8),
                    ("BOTTOMPADDING", (0, -1), (-1, -1), 8),
                    ("TOPPADDING", (0, 1), (-1, -1), 1),
                    ("BOTTOMPADDING", (0, 0), (-1, -2), 1),
                ]
            )
        )
        story.append(art_tbl)
        story.append(Spacer(1, 6))

    if summary:
        story.append(Paragraph("총평", st_h3))
        sum_tbl = Table([[Paragraph(_esc(summary).replace("\n", "<br/>"), st_body)]], colWidths=[avail_w])
        sum_tbl.setStyle(
            TableStyle(
                [
                    ("BOX", (0, 0), (-1, -1), 0.7, colors.HexColor("#D9DEE3")),
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
                    ("LEFTPADDING", (0, 0), (-1, -1), 10),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                    ("TOPPADDING", (0, 0), (-1, -1), 8),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ]
            )
        )
        story.append(sum_tbl)

    def _add_grid_table(heading: str, headers: list[str], rows_data: list[list[str]], col_widths: list[float]) -> None:
        if not rows_data:
            return
        story.append(Paragraph(heading, st_h3))
        tbl_rows = [[Paragraph(_esc(h), st_tbl_hdr) for h in headers]]
        for r in rows_data:
            tbl_rows.append([Paragraph(cell, st_tbl_cell) for cell in r])
        tbl = Table(tbl_rows, colWidths=col_widths, repeatRows=1)
        tbl.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#D9DEE3")),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F4F5F7")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ]
            )
        )
        story.append(tbl)

    if mismatch:
        m_rows: list[list[str]] = []
        for c in numbered:
            if c.get("verdict") != "불일치":
                continue
            rnos = [str(r) for r in (c.get("source_rcept_nos") or [])]
            src_cell = _pdf_links_markup(rnos, source_labels)
            if c.get("source_notes"):
                _sn_pdf = _format_note_pdf(c["source_notes"], source_labels=source_labels, doc_sources=_docs, app_base_url=app_base_url)
                src_cell = (src_cell + "<br/>" if src_cell else "") + _sn_pdf
            db_cell = _format_dbv_pdf(str(c.get("db_value") or ""), bool(rnos))
            if c.get("reasoning"):
                db_cell += f"<br/><font color='#7a4d00'>{_esc(_one_line(c['reasoning']))}</font>"
            m_rows.append(
                [
                    f"<font color='#b42318'><b>{c['_no']}</b></font>",
                    _esc(c.get("item_label")),
                    _esc(c.get("article_value")),
                    db_cell,
                    src_cell or "-",
                ]
            )
        _add_grid_table(
            "공시와 다른 부분",
            ["번호", "항목", "기사", "공시", "출처"],
            m_rows,
            [avail_w * 0.07, avail_w * 0.16, avail_w * 0.19, avail_w * 0.32, avail_w * 0.26],
        )

    if needcheck:
        n_rows: list[list[str]] = []
        for c in numbered:
            if c.get("verdict") not in ("일부 확인", "공시에서 확인 안 됨"):
                continue
            rnos = [str(r) for r in (c.get("source_rcept_nos") or [])]
            src_cell = _pdf_links_markup(rnos, source_labels)
            if c.get("source_notes"):
                _sn_pdf = _format_note_pdf(c["source_notes"], source_labels=source_labels, doc_sources=_docs, app_base_url=app_base_url)
                src_cell = (src_cell + "<br/>" if src_cell else "") + _sn_pdf
            note = _esc(_one_line(c.get("reasoning")))
            dbv = _esc(_one_line(c.get("db_value")))
            judge = f"{_esc(c.get('verdict'))}" + (f"<br/>확인된 값: {dbv}" if dbv else "")
            n_rows.append(
                [
                    f"<font color='#7a4d00'><b>{c['_no']}</b></font>",
                    _esc(c.get("item_label")),
                    _esc(c.get("article_value")),
                    judge,
                    note or "-",
                    src_cell or "-",
                ]
            )
        _add_grid_table(
            "사람이 확인할 부분",
            ["번호", "항목", "기사", "판정", "사유·계산", "출처"],
            n_rows,
            [avail_w * 0.07, avail_w * 0.14, avail_w * 0.16, avail_w * 0.17, avail_w * 0.26, avail_w * 0.20],
        )

    if matched:
        ok_rows: list[list[str]] = []
        for c in matched:
            rnos = [str(r) for r in (c.get("source_rcept_nos") or [])]
            src_cell = _pdf_links_markup(rnos, source_labels)
            if c.get("source_notes"):
                _sn_pdf = _format_note_pdf(c["source_notes"], source_labels=source_labels, doc_sources=_docs, app_base_url=app_base_url)
                src_cell = (src_cell + "<br/>" if src_cell else "") + _sn_pdf
            ok_rows.append(
                [
                    _esc(c.get("item_label")),
                    _esc(c.get("article_value")),
                    _esc(_one_line(c.get("db_value"))),
                    _esc(_one_line(c.get("reasoning"))),
                    src_cell or "-",
                ]
            )
        _add_grid_table(
            f"일치로 확인된 주장 ({len(matched)}건)",
            ["항목", "기사", "확인된 값", "근거·계산", "출처"],
            ok_rows,
            [avail_w * 0.16, avail_w * 0.16, avail_w * 0.18, avail_w * 0.28, avail_w * 0.22],
        )
    elif legacy_items and not claims:
        leg_rows = [
            [
                _esc(it.get("severity")),
                _esc(it.get("original_phrase")),
                _esc(it.get("corrected_fact")),
                _esc(it.get("source")),
                _esc(it.get("explanation")),
            ]
            for it in legacy_items
        ]
        _add_grid_table(
            "항목별 대조 상세표",
            ["유형", "기사 원문", "DB 확인 팩트", "근거 출처", "설명"],
            leg_rows,
            [avail_w * 0.13, avail_w * 0.20, avail_w * 0.20, avail_w * 0.18, avail_w * 0.29],
        )

    if correction:
        story.append(Paragraph("기자·데스크 정정 및 보완 요청 문안", st_h3))
        corr_tbl = Table([[Paragraph(_esc(correction).replace("\n", "<br/>"), st_body)]], colWidths=[avail_w])
        corr_tbl.setStyle(
            TableStyle(
                [
                    ("BOX", (0, 0), (-1, -1), 0.7, colors.HexColor("#D9DEE3")),
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FFFBEB")),
                    ("LEFTPADDING", (0, 0), (-1, -1), 10),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                    ("TOPPADDING", (0, 0), (-1, -1), 8),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ]
            )
        )
        story.append(corr_tbl)

    doc.build(story)
    return buf.getvalue()
