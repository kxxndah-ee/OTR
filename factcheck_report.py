"""
OTR 팩트체크 결과 리포트(HTML) 생성 모듈.

기사 원문 전체를 그대로 보여주면서
- 공시·자료와 다른 숫자에는 취소선 + 번호 배지 + 공시 링크(다트 전자공시)와 확인된 값을 붙이고
- 사람이 확인해야 할 부분(일부 확인 / 공시에서 확인 안 됨)은 노란색으로 표시하며
- 하단에 불일치 표 / 확인 필요 표 / 일치 항목 표를 제공하는 독립 실행형 HTML 문서를 만듭니다.
"""

from __future__ import annotations

import html as _html
from typing import Any

_VERDICT_ORDER = ("불일치", "일치", "일부 확인", "공시에서 확인 안 됨")

_CSS = """
body{margin:0;background:#f4f5f7;color:#1f2328;font:17px/1.85 'Malgun Gothic','Apple SD Gothic Neo',sans-serif}
main{max-width:860px;margin:0 auto;padding:32px 20px 64px}
h1{font-size:22px;margin:0 0 8px} h2{font-size:21px;line-height:1.5;margin:0 0 4px} h3{font-size:17px;margin:32px 0 8px}
.meta{color:#59636e;font-size:14px;line-height:1.7;margin:0 0 20px;padding:0;list-style:none}
article{background:#fff;border:1px solid #d9dee3;border-radius:8px;padding:28px 32px;margin:24px 0}
article p{margin:0 0 16px}
del{color:#b42318;text-decoration:line-through;text-decoration-thickness:2px}
.no{display:inline-block;min-width:20px;padding:0 5px;box-sizing:border-box;border-radius:10px;background:#b42318;color:#fff;
 font-size:12px;line-height:20px;font-weight:700;text-align:center;margin:0 3px;vertical-align:2px}
.no.chkno{background:#7a4d00}
.src{color:#0b5394;font-size:14px;font-weight:600} .src a,td a{color:#0b5394}
mark{background:#fff1b8;color:inherit;padding:0 2px} .chk{color:#7a4d00;font-size:14px}
.wrap{overflow-x:auto} table{border-collapse:collapse;width:100%;font-size:14px;line-height:1.6}
th,td{border:1px solid #d9dee3;padding:8px 10px;text-align:left;vertical-align:top} th{background:#f4f5f7;white-space:nowrap}
details{margin:24px 0} summary{cursor:pointer;font-weight:700;font-size:16px}
.summary-box{background:#fff;border:1px solid #d9dee3;border-radius:8px;padding:14px 18px;font-size:15px;line-height:1.75;margin:16px 0}
@media(max-width:600px){article{padding:20px 16px}}
"""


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
) -> str:
    body = (article_body or "").replace("\r\n", "\n").replace("\r", "\n")
    counts = count_verdicts(claims)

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
                prefix_parts.append(_esc(_one_line(c["source_notes"])))
            inner = " ".join(prefix_parts)
            dbv = _esc(_one_line(c.get("db_value")))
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
        "<h1>뉴스 팩트체크 결과</h1>",
        "<ul class=meta><li>취소선: 공시와 다른 숫자 / 노란색: 사람이 확인할 부분. 표시가 없는 문장이 모두 사실로 확인됐다는 뜻은 아닙니다.</li></ul>",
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
                src_cell = (src_cell + "<br>" if src_cell else "") + _esc(_one_line(c["source_notes"]))
            db_cell = _esc(str(c.get("db_value") or "")).replace("\n", "<br>")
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
                src_cell = (src_cell + "<br>" if src_cell else "") + _esc(_one_line(c["source_notes"]))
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
                src_cell = (src_cell + "<br>" if src_cell else "") + _esc(_one_line(c["source_notes"]))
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
