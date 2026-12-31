"""
OTR (On The Record) 모바일·PC 반응형 UI 컴포넌트 헬퍼 (이모지 미사용).

- assets/style.css 주입 (static/ 정적 서빙 경로 미사용)
- 모바일(iOS/Android)·PC 브라우저 모두 동작하는 원터치 클립보드 복사 버튼
- 카드 UI, 월 $10 예산 게이지, 관리자 전용 메모리 내 엑셀(.xlsx) 생성기
"""

from __future__ import annotations

import html
import io
import json
import re
from typing import Any, Optional

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from config import APP_NAME, APP_TAGLINE, ASSETS_DIR
from cost_tracker import BudgetStatus

_TOP_HEADER_BUDGET_ENABLED = True


_CSS_CACHE: dict[str, tuple[int, str]] = {}


def inject_responsive_css() -> None:
    css_path = ASSETS_DIR / "style.css"
    if css_path.exists():
        mtime_ns = css_path.stat().st_mtime_ns
        key = str(css_path)
        cached = _CSS_CACHE.get(key)
        if cached and cached[0] == mtime_ns:
            css_text = cached[1]
        else:
            css_text = css_path.read_text(encoding="utf-8")
            _CSS_CACHE[key] = (mtime_ns, css_text)
        st.markdown(f"<style>{css_text}</style>", unsafe_allow_html=True)


def render_top_header_with_admin_button(
    company_name: str,
    stock_code: str,
    admin_open: bool,
    budget_status: Optional[BudgetStatus] = None,
) -> bool:
    """
    상단 고정 헤더 안에 좌측 OTR 브랜드, 우측(Share 왼쪽)에 월 API 예산 게이지·AI Studio 결제/크레딧 버튼·[관리자] 버튼을 한 줄로 배치합니다.
    """
    _ = (company_name, stock_code)
    clicked = False

    with st.container(key="otr_top_banner"):
        if budget_status is not None:
            col_left, col_budget, col_right = st.columns([2.2, 2.4, 0.7], vertical_alignment="center")
        else:
            col_left, col_right = st.columns([3.0, 1.0], vertical_alignment="center")
            col_budget = None

        with col_left:
            st.markdown(
                f'<div class="otr-brand-title"><span>{html.escape(APP_NAME)}</span></div>',
                unsafe_allow_html=True,
            )

        if col_budget is not None and budget_status is not None:
            pct = min(100.0, max(0.0, float(budget_status.usage_pct)))
            if budget_status.is_hard_capped:
                color = "#DC2626"
                state_text = "하드캡 잠금"
            elif pct >= 75.0:
                color = "#D97706"
                state_text = "예산 주의"
            else:
                color = "#0D9488"
                state_text = "정상 운영 중"
            if budget_status.is_override_active:
                state_text = f"한시 해제 ~{budget_status.override_until[5:16]}"

            if getattr(budget_status, "wallet_mode", False):
                next_dt = str(getattr(budget_status, "wallet_next_grant_date", "") or "")
                next_mmdd = next_dt[5:].replace("-", "/") if len(next_dt) >= 10 else budget_status.month_key
                grant_usd = float(getattr(budget_status, "wallet_monthly_grant_usd", 40.0) or 40.0)
                chip_title = "API 크레딧"
                chip_sub = f"({next_mmdd}충전)"
                tooltip = html.escape(
                    f"누적 API 크레딧 지갑 · {state_text} · "
                    f"사용 ${budget_status.used_usd:.3f} / 보유 ${budget_status.budget_usd:.2f} · "
                    f"잔여 ${budget_status.remaining_usd:.2f} · "
                    f"다음 자동충전 {next_dt or '-'} (+${grant_usd:.0f})"
                )
            else:
                chip_title = "월 API 예산"
                chip_sub = f"({budget_status.month_key})"
                tooltip = html.escape(
                    f"월 API 예산 ({budget_status.month_key}) · {state_text} · "
                    f"사용 ${budget_status.used_usd:.3f} / ${budget_status.budget_usd:.2f} · "
                    f"잔여 ${budget_status.remaining_usd:.3f}"
                )
            with col_budget:
                st.markdown(
                    f"""
                    <div class="otr-top-budget-wrap">
                        <div class="otr-top-budget-chip" title="{tooltip}">
                            <span class="otr-top-budget-label">{html.escape(chip_title)} <span class="otr-top-budget-month">{html.escape(chip_sub)}</span></span>
                            <span class="otr-top-budget-bar"><span class="otr-top-budget-fill" style="width:{pct:.1f}%;background:{color};"></span></span>
                            <span class="otr-top-budget-val" style="color:{color};">${budget_status.used_usd:.3f} / ${budget_status.budget_usd:.2f}</span>
                            <span class="otr-top-budget-rem">잔여 ${budget_status.remaining_usd:.3f}</span>
                        </div>
                        <a class="otr-top-billing-btn" href="https://aistudio.google.com/billing" target="_blank" rel="noopener noreferrer">AI Studio 결제·크레딧 확인</a>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )

        with col_right:
            btn_label = "업무 화면" if admin_open else "관리자"
            clicked = st.button(btn_label, key="otr_header_admin_toggle", use_container_width=True)

    return clicked


def render_fact_check_redline(article_body: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    기사 본문에서 DB와 다른 구절에 취소선을 긋고 바로 옆에 빨간색 폰트로 팩트를 표기해 렌더링합니다.
    본문에서 정확히 매칭되지 못한 항목이 있으면 별도 표시용 목록으로 반환합니다.
    """
    import re

    escaped_body = html.escape(article_body or "")
    unmatched: list[dict[str, Any]] = []

    # 긴 구절부터 치환해 중첩·부분 치환 왜곡 방지
    sorted_items = sorted(items, key=lambda x: len(str(x.get("original_phrase", ""))), reverse=True)
    for item in sorted_items:
        orig = str(item.get("original_phrase", "")).strip()
        fact = str(item.get("corrected_fact", "")).strip()
        if not orig or not fact:
            continue

        esc_orig = html.escape(orig)
        esc_fact = html.escape(fact)
        replacement_html = (
            f'<del class="otr-fc-del">{esc_orig}</del>'
            f'<span class="otr-fc-fact">[{esc_fact}]</span>'
        )

        if esc_orig in escaped_body:
            escaped_body = escaped_body.replace(esc_orig, replacement_html, 1)
        else:
            # 공백 차이 허용 매칭 폴백
            tokens = [re.escape(html.escape(tok)) for tok in orig.split() if tok]
            if tokens:
                pattern = re.compile(r"\s+".join(tokens))
                m = pattern.search(escaped_body)
                if m:
                    matched_str = m.group(0)
                    rep = (
                        f'<del class="otr-fc-del">{matched_str}</del>'
                        f'<span class="otr-fc-fact">[{esc_fact}]</span>'
                    )
                    escaped_body = escaped_body[: m.start()] + rep + escaped_body[m.end() :]
                else:
                    unmatched.append(item)
            else:
                unmatched.append(item)

    st.markdown(f'<div class="otr-fc-box">{escaped_body}</div>', unsafe_allow_html=True)
    return unmatched


def render_copy_button(text: str, label: str = "원터치 복사", key: str = "copy") -> None:
    """
    모바일(iOS Safari / Android Chrome) 및 PC 브라우저 호환 원터치 클립보드 복사 버튼.
    텍스트는 JSON 직렬화로 안전하게 이스케이프해 XSS 및 줄바꿈 깨짐을 차단합니다.
    """
    safe_id = "otr_cp_" + "".join(ch if ch.isalnum() else "_" for ch in key)
    js_payload = json.dumps(text or "", ensure_ascii=False).replace("</", "<\\/")
    safe_label = html.escape(label)

    widget_html = f"""
    <div style="margin:0;padding:0;width:100%;">
      <button id="{safe_id}" type="button" style="
        width:100%;
        padding:8px 12px;
        background:#F1F5F9;
        color:#0F172A;
        border:1px solid #CBD5E1;
        border-radius:8px;
        font-size:13px;
        font-weight:600;
        cursor:pointer;
        font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
        transition:all 0.15s ease;
      ">{safe_label}</button>
    </div>
    <script>
      (function() {{
        const btn = document.getElementById({json.dumps(safe_id)});
        const textToCopy = {js_payload};
        const defaultLabel = {json.dumps(label, ensure_ascii=False)};
        if (!btn) return;
        btn.addEventListener("click", async function() {{
          let ok = false;
          try {{
            if (navigator.clipboard && window.isSecureContext) {{
              await navigator.clipboard.writeText(textToCopy);
              ok = true;
            }}
          }} catch (e) {{
            ok = false;
          }}
          if (!ok) {{
            try {{
              const ta = document.createElement("textarea");
              ta.value = textToCopy;
              ta.style.position = "fixed";
              ta.style.top = "-9999px";
              ta.style.left = "-9999px";
              document.body.appendChild(ta);
              ta.focus();
              ta.select();
              ok = document.execCommand("copy");
              document.body.removeChild(ta);
            }} catch (e2) {{
              ok = false;
            }}
          }}
          if (ok) {{
            btn.textContent = "[복사 완료] 클립보드에 복사되었습니다";
            btn.style.background = "#DCFCE7";
            btn.style.borderColor = "#86EFAC";
            btn.style.color = "#166534";
          }} else {{
            btn.textContent = "복사 권한 차단됨 - 텍스트를 직접 선택하세요";
            btn.style.background = "#FEF3C7";
            btn.style.borderColor = "#FCD34D";
            btn.style.color = "#92400E";
          }}
          setTimeout(() => {{
            btn.textContent = defaultLabel;
            btn.style.background = "#F1F5F9";
            btn.style.borderColor = "#CBD5E1";
            btn.style.color = "#0F172A";
          }}, 2000);
        }});
      }})();
    </script>
    """
    components.html(widget_html, height=44)


_LIST_LINE_RE = re.compile(r"^(?:[-·•*]|\d+[\.\)]|부제\s*\d+\s*:|\[.+?\])$")
_SUBHEAD_LINE_RE = re.compile(r"^\*\*([^*\n]{2,60})\*\*$")
_INLINE_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")
_QA_BOLD_NUM_RE = re.compile(r"^\*\*(?:Q\d+|\d+)[\.\):]\s", re.I)
_QA_NUM_LINE_RE = re.compile(r"^(?:\*\*)?((?:Q\d+|\d+)[\.\):]\s+.+?)(?:\*\*)?$", re.I)
_QA_ARROW_LINE_RE = re.compile(r"^(?:→|->|A\d+[\.\):]\s*)", re.I)
_QA_Q_ONLY_LINE_RE = re.compile(r"^(?:\*\*)?(Q\d+[\.\):]\s+.+?)(?:\*\*)?$", re.I)


def _is_list_or_label_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return False
    return bool(
        re.match(r"^(?:[-·•]\s|(?:\*\*)?\d+[\.\)]\s|(?:→|->)\s*|(?:\*\*)?[QA]\d+[\.\):]\s|부제\s*\d+\s*:|\[(?:메인 제목|헤드라인|부제|기획 각도|팩트 근거|추천 배포))", s, re.I)
    )


def format_body_paragraphs(text: str) -> str:
    """
    생성된 보도자료·밀어내기·코멘트 텍스트가 한 덩어리로 붙어 보이지 않도록
    문단과 소제목 사이를 빈 줄(\\n\\n)로 깔끔하게 정리합니다.
    """
    if not text:
        return ""
    norm = str(text).replace("\r\n", "\n").replace("\r", "\n")
    # JSON 직렬화 과정에서 이스케이프된 리터럴 \n이 남아 있으면 실제 줄바꿈으로 복원
    if "\\n" in norm and "\n" not in norm:
        norm = norm.replace("\\n", "\n")
    norm = norm.strip()
    if not norm:
        return ""

    # 1) 이미 빈 줄(\n\n) 구분이 있는 경우 과도한 공백만 정리
    if "\n\n" in norm:
        blocks = [re.sub(r"[ \t]+\n", "\n", b).strip() for b in re.split(r"\n{2,}", norm) if b.strip()]
        # 한 블록 안에 단일 줄바꿈으로 소제목이나 긴 문단이 붙어 있는 경우도 분리
        refined: list[str] = []
        for blk in blocks:
            sub_lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
            if len(sub_lines) <= 1:
                refined.append(blk)
                continue
            if all(_is_list_or_label_line(ln) for ln in sub_lines):
                refined.append("\n".join(sub_lines))
                continue
            buf: list[str] = []
            for ln in sub_lines:
                is_subhead = bool(_SUBHEAD_LINE_RE.match(ln)) and not bool(_QA_BOLD_NUM_RE.match(ln))
                if is_subhead:
                    if buf:
                        refined.append("\n".join(buf))
                        buf = []
                    refined.append(ln)
                elif _is_list_or_label_line(ln):
                    buf.append(ln)
                else:
                    if buf and all(_is_list_or_label_line(b) for b in buf):
                        refined.append("\n".join(buf))
                        buf = []
                        refined.append(ln)
                    elif buf:
                        refined.append("\n".join(buf))
                        buf = []
                        refined.append(ln)
                    else:
                        refined.append(ln)
            if buf:
                refined.append("\n".join(buf))
        return "\n\n".join(refined)

    # 2) 단일 줄바꿈(\n)만 있는 경우: 리스트/라벨 그룹은 유지하고 일반 문단·소제목은 \n\n로 구분
    lines = [ln.strip() for ln in norm.splitlines() if ln.strip()]
    if len(lines) > 1:
        blocks: list[str] = []
        list_buf: list[str] = []
        for ln in lines:
            if _is_list_or_label_line(ln):
                list_buf.append(ln)
            else:
                if list_buf:
                    blocks.append("\n".join(list_buf))
                    list_buf = []
                blocks.append(ln)
        if list_buf:
            blocks.append("\n".join(list_buf))
        return "\n\n".join(blocks)

    # 3) 줄바꿈이 전혀 없는 긴 한 덩어리 텍스트(>= 260자)인 경우 2~3문장 단위로 자동 문단 분리
    if len(norm) >= 260:
        sentences = [s.strip() for s in re.split(r'(?<=[다요죠][\."”])\s+|(?<=[다요죠]\.)\s+', norm) if s.strip()]
        if len(sentences) >= 4:
            paras: list[str] = []
            # 첫 문장은 전체 요약 리드문(단독 1문장)으로 배치, 이후 2문장씩 묶어 가독성 확보
            paras.append(sentences[0])
            idx = 1
            while idx < len(sentences):
                chunk = sentences[idx : idx + 2]
                paras.append(" ".join(chunk))
                idx += 2
            return "\n\n".join(paras)

    return norm


def _render_paragraphs_html(body: str) -> str:
    """문단별 <p> 태그와 굵은 소제목 스타일로 안전하게 HTML을 렌더링합니다 (XSS 차단)."""
    formatted = format_body_paragraphs(body)
    if not formatted:
        return '<p class="otr-card-para">(내용 없음)</p>'

    html_parts: list[str] = []
    for block in re.split(r"\n{2,}", formatted):
        blk = block.strip()
        if not blk:
            continue
        m_sub = _SUBHEAD_LINE_RE.match(blk)
        if m_sub and not _QA_BOLD_NUM_RE.match(blk):
            html_parts.append(f'<div class="otr-card-subhead-line">{html.escape(m_sub.group(1).strip())}</div>')
            continue
        blk_lines = blk.split("\n")
        rendered_lines: list[str] = []
        for idx, raw_ln in enumerate(blk_lines):
            stripped_ln = raw_ln.strip()
            m_q_only = _QA_Q_ONLY_LINE_RE.match(stripped_ln)
            m_q = _QA_NUM_LINE_RE.match(stripped_ln)
            has_next_arrow = (idx + 1 < len(blk_lines)) and bool(_QA_ARROW_LINE_RE.match(blk_lines[idx + 1].strip()))
            if m_q_only:
                rendered_lines.append(f'<strong class="otr-card-subhead">{html.escape(m_q_only.group(1).strip())}</strong>')
            elif m_q and has_next_arrow:
                rendered_lines.append(f'<strong class="otr-card-subhead">{html.escape(m_q.group(1).strip())}</strong>')
            else:
                esc_ln = html.escape(raw_ln)
                esc_ln = _INLINE_BOLD_RE.sub(r'<strong class="otr-card-subhead">\1</strong>', esc_ln)
                rendered_lines.append(esc_ln)
        html_parts.append(f'<p class="otr-card-para">{"<br>".join(rendered_lines)}</p>')
    return "".join(html_parts)


def render_comment_card(
    *,
    title: str,
    subtitle: str,
    body: str,
    variant: str = "basic",
    copy_label: str = "복사",
    copy_key: str = "card",
) -> None:
    variant_cls = {
        "basic": "otr-card-basic",
        "short": "otr-card-short",
        "risk": "otr-card-risk",
        "match": "otr-card-match",
    }.get(variant, "otr-card-basic")

    formatted_copy = _INLINE_BOLD_RE.sub(r"\1", format_body_paragraphs(body or ""))
    body_html = _render_paragraphs_html(body or "")
    header_html = ""
    if title or subtitle:
        header_html = (
            f'<div class="otr-card-header">'
            f'<span class="otr-card-title">{html.escape(title)}</span>'
            f'<span class="otr-card-sub">{html.escape(subtitle)}</span>'
            f"</div>"
        )

    card_html = (
        f'<div class="otr-card {variant_cls}">'
        f"{header_html}"
        f'<div class="otr-card-body">{body_html}</div>'
        f"</div>"
    )
    st.markdown(card_html, unsafe_allow_html=True)
    if formatted_copy:
        render_copy_button(formatted_copy, label=copy_label, key=copy_key)


def render_budget_gauge(status: BudgetStatus, compact: bool = True) -> None:
    pct = min(100.0, max(0.0, status.usage_pct))
    if status.is_hard_capped:
        color = "#DC2626"
        state_text = "[잠금] 하드캡 도달"
    elif pct >= 75.0:
        color = "#D97706"
        state_text = "[주의] 예산 주의 구간"
    else:
        color = "#0D9488"
        state_text = "정상 운영 중"

    if status.is_override_active:
        state_text = f"[한시 해제] ~{status.override_until[5:16]}"

    cal_note = ""
    last_cal = str(getattr(status, "last_calibrated_at", "") or "")
    ext_offset = float(getattr(status, "external_offset_usd", 0.0) or 0.0)
    if last_cal and abs(ext_offset) > 1e-6:
        cal_note = (
            f"<div style='font-size:0.72rem;color:#64748B;margin-top:0.2rem;'>"
            f"AI Studio 보정 반영 ({html.escape(last_cal[5:16])})</div>"
        )

    detail_line = (
        cal_note
        if compact
        else f"<div style='font-size:0.75rem;color:#64748B;margin-top:0.25rem;'>"
        f"호출 {status.total_calls}회 · 입력 {status.total_input_tokens:,} / 출력 {status.total_output_tokens:,} tok</div>"
        + cal_note
    )

    if getattr(status, "wallet_mode", False):
        _w_next = str(getattr(status, "wallet_next_grant_date", "") or "-")
        _w_grant = float(getattr(status, "wallet_monthly_grant_usd", 40.0) or 40.0)
        _gauge_title = f"누적 API 크레딧 (다음 충전 {_w_next} +${_w_grant:.0f})"
    else:
        _gauge_title = f"월 API 예산 ({status.month_key})"

    st.markdown(
        f"""
        <div class="otr-gauge-box">
            <div style="display:flex;justify-content:space-between;align-items:center;font-size:0.8rem;font-weight:700;color:#0F172A;">
                <span>{html.escape(_gauge_title)}</span>
                <span style="color:{color};">${status.used_usd:.3f} / ${status.budget_usd:.2f}</span>
            </div>
            <div class="otr-gauge-bar-bg">
                <div class="otr-gauge-bar-fill" style="width:{pct:.1f}%;background:{color};"></div>
            </div>
            <div style="display:flex;justify-content:space-between;font-size:0.75rem;color:#475569;">
                <span>{html.escape(state_text)}</span>
                <span>잔여 ${status.remaining_usd:.3f}</span>
            </div>
            {detail_line}
        </div>
        """,
        unsafe_allow_html=True,
    )


def build_excel_bytes(sheets: dict[str, list[dict[str, Any]]]) -> bytes:
    """관리자 전용: 디스크에 평문 .xlsx를 남기지 않고 메모리(BytesIO)에서 엑셀 바이트를 생성합니다."""
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        for sheet_name, rows in sheets.items():
            safe_sheet = sheet_name[:31]
            df = pd.DataFrame(rows) if rows else pd.DataFrame([{"안내": "데이터 없음"}])
            df.to_excel(writer, index=False, sheet_name=safe_sheet)
    buf.seek(0)
    return buf.getvalue()


_STICKY_RICH_EDITOR_HTML = """
<div class="otr-se-wrap">
  <div class="otr-se-editor" contenteditable="true" spellcheck="false" role="textbox" aria-multiline="true" aria-label="스티커 메모 내용"></div>
  <div class="otr-se-toolbar" role="toolbar" aria-label="서식 도구">
    <button type="button" class="otr-se-btn otr-se-btn-bold" data-cmd="bold" title="굵게 (Ctrl+B)">B</button>
    <button type="button" class="otr-se-btn otr-se-btn-strike" data-cmd="strikeThrough" title="취소선 (Ctrl+Shift+X)">S</button>
    <button type="button" class="otr-se-btn otr-se-btn-bullet" data-cmd="insertUnorderedList" title="글머리기호 (Ctrl+Shift+8)">
      <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
        <circle cx="2.5" cy="4" r="1.35" fill="currentColor"></circle>
        <circle cx="2.5" cy="8" r="1.35" fill="currentColor"></circle>
        <circle cx="2.5" cy="12" r="1.35" fill="currentColor"></circle>
        <rect x="5.5" y="3.2" width="8.5" height="1.6" rx="0.8" fill="currentColor"></rect>
        <rect x="5.5" y="7.2" width="8.5" height="1.6" rx="0.8" fill="currentColor"></rect>
        <rect x="5.5" y="11.2" width="8.5" height="1.6" rx="0.8" fill="currentColor"></rect>
      </svg>
    </button>
  </div>
</div>
"""

_STICKY_RICH_EDITOR_CSS = """
.otr-se-wrap {
    background: rgba(255, 255, 255, 0.52);
    border: 1px solid rgba(15, 23, 42, 0.11);
    border-radius: 6px;
    overflow: hidden;
    display: flex;
    flex-direction: column;
    transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

.otr-se-wrap:focus-within {
    border-color: rgba(27, 79, 114, 0.45);
    box-shadow: 0 0 0 1px rgba(27, 79, 114, 0.14);
}

.otr-se-editor {
    height: max(220px, calc(100vh - 22.0rem));
    min-height: 220px;
    max-height: max(220px, calc(100vh - 22.0rem));
    overflow-y: auto;
    padding: 8px 10px;
    font-size: 0.88rem !important;
    line-height: 1.55 !important;
    color: #1E293B;
    outline: none;
    word-break: break-word;
    overflow-wrap: anywhere;
    font-family: inherit;
    box-sizing: border-box;
}

.otr-se-editor div,
.otr-se-editor p,
.otr-se-editor span {
    margin: 0;
    padding: 0;
    font-size: 0.88rem !important;
    line-height: 1.55 !important;
}

.otr-se-editor b,
.otr-se-editor strong {
    font-weight: 700 !important;
    font-size: 0.88rem !important;
    line-height: 1.55 !important;
    color: #0F172A;
}

.otr-se-editor s,
.otr-se-editor strike,
.otr-se-editor del {
    text-decoration: line-through !important;
    font-size: 0.88rem !important;
    line-height: 1.55 !important;
    color: #64748B;
}

.otr-se-editor ul {
    margin: 0.18rem 0 !important;
    padding: 0 0 0 1.35rem !important;
    list-style-type: disc !important;
    list-style-position: outside !important;
    font-size: 0.88rem !important;
    line-height: 1.55 !important;
}

.otr-se-editor li {
    display: list-item !important;
    list-style-type: disc !important;
    margin: 0.08rem 0 !important;
    padding: 0 !important;
    font-size: 0.88rem !important;
    line-height: 1.55 !important;
}

.otr-se-toolbar {
    display: flex;
    align-items: center;
    gap: 4px;
    padding: 4px 6px;
    border-top: 1px solid rgba(15, 23, 42, 0.08);
    background: rgba(255, 255, 255, 0.36);
}

.otr-se-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 26px;
    height: 24px;
    padding: 0;
    border: 1px solid transparent;
    border-radius: 4px;
    background: transparent;
    color: #334155;
    font-size: 0.8rem;
    line-height: 1;
    cursor: pointer;
    user-select: none;
    transition: background 0.12s ease, color 0.12s ease, border-color 0.12s ease;
}

.otr-se-btn:hover {
    background: rgba(15, 23, 42, 0.08);
    color: #0F172A;
}

.otr-se-btn.is-active {
    background: rgba(27, 79, 114, 0.15);
    color: #1B4F72;
    border-color: rgba(27, 79, 114, 0.32);
}

.otr-se-btn-bold {
    font-weight: 800;
}

.otr-se-btn-strike {
    font-weight: 700;
    text-decoration: line-through;
}
"""

_STICKY_RICH_EDITOR_JS = """
export default function(component) {
    const { parentElement, data, setStateValue } = component;
    const editor = parentElement.querySelector('.otr-se-editor');
    const buttons = parentElement.querySelectorAll('.otr-se-btn');
    if (!editor) return;

    function escapeHtml(str) {
        return String(str)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function formatInlineMd(escapedLine) {
        let s = escapedLine;
        s = s.replace(/\\*\\*(.+?)\\*\\*/g, '<b>$1</b>');
        s = s.replace(/~~(.+?)~~/g, '<s>$1</s>');
        return s;
    }

    function mdToHtml(md) {
        const norm = String(md || '').replace(/\\r\\n/g, '\\n').replace(/\\r/g, '\\n');
        if (!norm) return '';
        const lines = norm.split('\\n');
        const out = [];
        let inList = false;

        for (let i = 0; i < lines.length; i++) {
            const raw = lines[i];
            const mBullet = raw.match(/^\\s*[-*]\\s+(.*)$/);
            const mEmptyBullet = !mBullet && raw.match(/^\\s*[-*]\\s*$/);
            if (mBullet || mEmptyBullet) {
                if (!inList) {
                    out.push('<ul>');
                    inList = true;
                }
                const itemTxt = mBullet ? mBullet[1] : '';
                out.push('<li>' + (itemTxt ? formatInlineMd(escapeHtml(itemTxt)) : '<br>') + '</li>');
            } else {
                if (inList) {
                    out.push('</ul>');
                    inList = false;
                }
                if (raw === '') {
                    out.push('<div><br></div>');
                } else {
                    out.push('<div>' + formatInlineMd(escapeHtml(raw)) + '</div>');
                }
            }
        }
        if (inList) out.push('</ul>');
        return out.join('');
    }

    function wrapInline(text, marker) {
        if (!text || !text.trim()) return text;
        return text.split('\\n').map((part) => {
            if (!part.trim()) return part;
            const m = part.match(/^(\\s*)([\\s\\S]*?)(\\s*)$/);
            if (!m || !m[2]) return part;
            return m[1] + marker + m[2] + marker + m[3];
        }).join('\\n');
    }

    function inlineToMd(node) {
        if (!node) return '';
        if (node.nodeType === 3) {
            return (node.nodeValue || '').replace(/\\u200B/g, '');
        }
        if (node.nodeType !== 1) return '';
        const tag = node.tagName.toUpperCase();
        if (tag === 'BR') return '\\n';
        if (tag === 'UL' || tag === 'OL') return '';

        let inner = '';
        for (const child of node.childNodes) {
            inner += inlineToMd(child);
        }

        const style = node.style || {};
        const fw = String(style.fontWeight || '').toLowerCase();
        const td = String(style.textDecoration || style.textDecorationLine || '').toLowerCase();
        const isBold = tag === 'B' || tag === 'STRONG' || fw === 'bold' || (parseInt(fw, 10) >= 600);
        const isStrike = tag === 'S' || tag === 'STRIKE' || tag === 'DEL' || td.includes('line-through');

        if (isStrike) inner = wrapInline(inner, '~~');
        if (isBold) inner = wrapInline(inner, '**');
        return inner;
    }

    function extractLiLines(liEl) {
        const lines = [];
        let buf = '';
        const children = Array.from(liEl.childNodes);
        for (let i = 0; i < children.length; i++) {
            const ch = children[i];
            if (ch.nodeType === 1) {
                const t = ch.tagName.toUpperCase();
                if (t === 'UL' || t === 'OL') {
                    if (buf !== '' || lines.length === 0) {
                        lines.push('- ' + buf.replace(/\\n+$/, ''));
                        buf = '';
                    }
                    lines.push(...extractListLines(ch));
                    continue;
                }
                if (t === 'BR' && i === children.length - 1) {
                    continue;
                }
            }
            buf += inlineToMd(ch);
        }
        if (buf !== '' || lines.length === 0) {
            lines.push('- ' + buf.replace(/\\n+$/, ''));
        }
        return lines;
    }

    function extractListLines(listEl) {
        const lines = [];
        for (const ch of listEl.childNodes) {
            if (ch.nodeType !== 1) continue;
            const t = ch.tagName.toUpperCase();
            if (t === 'LI') {
                lines.push(...extractLiLines(ch));
            } else if (t === 'UL' || t === 'OL') {
                lines.push(...extractListLines(ch));
            }
        }
        return lines;
    }

    function domToMd(root) {
        const rawText = (root.innerText || '').replace(/\\u200B/g, '');
        if (!rawText.trim() && !root.querySelector('li')) {
            return '';
        }
        const lines = [];
        let inlineBuf = '';

        function flushInlineBuf() {
            if (inlineBuf !== '') {
                lines.push(inlineBuf);
                inlineBuf = '';
            }
        }

        function walkContainer(container) {
            const children = Array.from(container.childNodes);
            for (let i = 0; i < children.length; i++) {
                const ch = children[i];
                if (ch.nodeType === 3) {
                    inlineBuf += (ch.nodeValue || '').replace(/\\u200B/g, '');
                    continue;
                }
                if (ch.nodeType !== 1) continue;
                const tag = ch.tagName.toUpperCase();
                if (tag === 'UL' || tag === 'OL') {
                    flushInlineBuf();
                    lines.push(...extractListLines(ch));
                } else if (tag === 'DIV' || tag === 'P') {
                    flushInlineBuf();
                    const hasBlockChild = Array.from(ch.childNodes).some(
                        (n) => n.nodeType === 1 && ['DIV', 'P', 'UL', 'OL'].includes(n.tagName.toUpperCase())
                    );
                    if (hasBlockChild) {
                        walkContainer(ch);
                        flushInlineBuf();
                    } else {
                        const isPlaceholderEmpty =
                            ch.childNodes.length === 1 &&
                            ch.childNodes[0].nodeType === 1 &&
                            ch.childNodes[0].tagName.toUpperCase() === 'BR';
                        if (isPlaceholderEmpty) {
                            lines.push('');
                        } else {
                            let divTxt = '';
                            const sub = Array.from(ch.childNodes);
                            for (let j = 0; j < sub.length; j++) {
                                if (
                                    j === sub.length - 1 &&
                                    sub[j].nodeType === 1 &&
                                    sub[j].tagName.toUpperCase() === 'BR'
                                ) {
                                    continue;
                                }
                                divTxt += inlineToMd(sub[j]);
                            }
                            lines.push(divTxt);
                        }
                    }
                } else if (tag === 'BR') {
                    const isTrailingBr = i === children.length - 1;
                    if (isTrailingBr && inlineBuf === '' && lines.length > 0) {
                        continue;
                    }
                    lines.push(inlineBuf);
                    inlineBuf = '';
                } else {
                    inlineBuf += inlineToMd(ch);
                }
            }
        }

        walkContainer(root);
        flushInlineBuf();
        return lines.join('\\n');
    }

    const incomingMd = data && typeof data.value === 'string' ? data.value : '';
    const incomingRev = String((data && data.rev) || '0');
    const noteId = String((data && data.noteId) || 'default');
    const lsKey = 'otr_sticky_draft_v2_' + noteId;

    function readLocalDraft() {
        try {
            return window.localStorage.getItem(lsKey) || '';
        } catch (_err) {
            return '';
        }
    }

    function writeLocalDraft(md) {
        try {
            if (md) {
                window.localStorage.setItem(lsKey, md);
            } else {
                window.localStorage.removeItem(lsKey);
            }
        } catch (_err) {
            // ignore storage quota errors
        }
    }

    if (!editor.dataset.inited || editor.dataset.rev !== incomingRev) {
        const isExplicitClear = Boolean(editor.dataset.inited) && editor.dataset.rev !== incomingRev && incomingMd === '';
        if (isExplicitClear) {
            writeLocalDraft('');
            editor.innerHTML = '';
            editor.dataset.lastMd = '';
        } else {
            let initialMd = incomingMd;
            if (!initialMd && incomingRev === '0') {
                const cached = readLocalDraft();
                if (cached) {
                    initialMd = cached;
                }
            }
            editor.innerHTML = mdToHtml(initialMd);
            editor.dataset.lastMd = incomingMd;
            if (initialMd && initialMd !== incomingMd) {
                editor.dataset.lastMd = initialMd;
                setTimeout(() => setStateValue('value', initialMd), 60);
            }
        }
        editor.dataset.rev = incomingRev;
        editor.dataset.inited = '1';
    } else if (document.activeElement !== editor && !editor.contains(document.activeElement) && incomingMd !== editor.dataset.lastMd) {
        editor.innerHTML = mdToHtml(incomingMd);
        editor.dataset.lastMd = incomingMd;
        writeLocalDraft(incomingMd);
    }

    let isComposing = false;
    let saveTimer = null;
    const AUTO_SAVE_DELAY_MS = 10000;

    function findAncestorLi(node) {
        let cur = node && node.nodeType === 3 ? node.parentElement : node;
        while (cur && cur !== editor) {
            if (cur.tagName && cur.tagName.toUpperCase() === 'LI') return cur;
            cur = cur.parentElement;
        }
        return null;
    }

    function ensureSelectionInEditor() {
        if (document.activeElement !== editor && !editor.contains(document.activeElement)) {
            editor.focus();
        }
        const sel = window.getSelection();
        if (!sel) return null;
        if (sel.rangeCount === 0 || !editor.contains(sel.anchorNode)) {
            const range = document.createRange();
            range.selectNodeContents(editor);
            range.collapse(false);
            sel.removeAllRanges();
            sel.addRange(range);
        }
        return sel;
    }

    function placeCaretAtEnd(el) {
        const sel = window.getSelection();
        if (!sel || !el) return;
        const range = document.createRange();
        if (el.childNodes.length === 1 && el.childNodes[0].nodeType === 1 && el.childNodes[0].tagName.toUpperCase() === 'BR') {
            range.setStart(el, 0);
            range.collapse(true);
        } else {
            range.selectNodeContents(el);
            range.collapse(false);
        }
        sel.removeAllRanges();
        sel.addRange(range);
    }

    function updateToolbarState() {
        const focused = editor.contains(document.activeElement) || document.activeElement === editor;
        const sel = window.getSelection();
        const inLi = Boolean(focused && sel && sel.anchorNode && findAncestorLi(sel.anchorNode));
        buttons.forEach((btn) => {
            const cmd = btn.getAttribute('data-cmd');
            let active = false;
            if (focused && cmd) {
                if (cmd === 'insertUnorderedList') {
                    active = inLi;
                } else {
                    try {
                        active = document.queryCommandState(cmd);
                    } catch (_err) {
                        active = false;
                    }
                }
            }
            btn.classList.toggle('is-active', Boolean(active));
        });
    }

    function commitValue() {
        if (saveTimer) {
            clearTimeout(saveTimer);
            saveTimer = null;
        }
        const md = domToMd(editor);
        writeLocalDraft(md);
        if (md !== editor.dataset.lastMd) {
            editor.dataset.lastMd = md;
            setStateValue('value', md);
        }
    }

    function scheduleSave(delayMs) {
        writeLocalDraft(domToMd(editor));
        if (saveTimer) clearTimeout(saveTimer);
        saveTimer = setTimeout(() => {
            saveTimer = null;
            if (!isComposing) {
                commitValue();
            }
        }, delayMs);
    }

    function toggleBulletList() {
        const sel = ensureSelectionInEditor();
        if (!sel) return;
        const curLi = findAncestorLi(sel.anchorNode);

        if (curLi) {
            try {
                document.execCommand('insertUnorderedList', false, null);
            } catch (_err) {
                // fallback below
            }
            const afterSel = window.getSelection();
            if (afterSel && afterSel.anchorNode && findAncestorLi(afterSel.anchorNode)) {
                const liNow = findAncestorLi(afterSel.anchorNode);
                const ul = liNow && liNow.parentElement;
                if (liNow && ul && ul.parentElement) {
                    const div = document.createElement('div');
                    while (liNow.firstChild) div.appendChild(liNow.firstChild);
                    if (!div.childNodes.length) div.appendChild(document.createElement('br'));
                    ul.parentElement.insertBefore(div, ul.nextSibling);
                    liNow.remove();
                    if (!ul.querySelector('li')) ul.remove();
                    placeCaretAtEnd(div);
                }
            }
            updateToolbarState();
            scheduleSave(AUTO_SAVE_DELAY_MS);
            return;
        }

        try {
            document.execCommand('insertUnorderedList', false, null);
        } catch (_err) {
            // fallback below
        }

        const afterSel = window.getSelection();
        if (afterSel && afterSel.anchorNode && findAncestorLi(afterSel.anchorNode)) {
            updateToolbarState();
            scheduleSave(AUTO_SAVE_DELAY_MS);
            return;
        }

        // 수동 폴백: 빈 에디터 또는 단일 줄에서 execCommand가 리스트를 만들지 못한 경우 직접 <ul><li> 생성
        const anchor = afterSel && afterSel.anchorNode ? afterSel.anchorNode : null;
        let blockEl = null;
        if (anchor && anchor !== editor && editor.contains(anchor)) {
            let cur = anchor.nodeType === 3 ? anchor.parentElement : anchor;
            while (cur && cur.parentElement && cur.parentElement !== editor) {
                cur = cur.parentElement;
            }
            if (cur && cur !== editor && cur.nodeType === 1 && ['DIV', 'P'].includes(cur.tagName.toUpperCase())) {
                blockEl = cur;
            }
        }

        const ul = document.createElement('ul');
        const li = document.createElement('li');
        if (blockEl) {
            while (blockEl.firstChild) li.appendChild(blockEl.firstChild);
            if (!li.childNodes.length) li.appendChild(document.createElement('br'));
            ul.appendChild(li);
            editor.replaceChild(ul, blockEl);
        } else if (!editor.childNodes.length || (editor.innerText || '').trim() === '') {
            li.appendChild(document.createElement('br'));
            ul.appendChild(li);
            editor.innerHTML = '';
            editor.appendChild(ul);
        } else {
            const frag = document.createDocumentFragment();
            while (editor.firstChild && !(editor.firstChild.nodeType === 1 && ['DIV', 'P', 'UL', 'OL'].includes(editor.firstChild.tagName.toUpperCase()))) {
                frag.appendChild(editor.firstChild);
            }
            li.appendChild(frag);
            if (!li.childNodes.length) li.appendChild(document.createElement('br'));
            ul.appendChild(li);
            editor.insertBefore(ul, editor.firstChild);
        }
        placeCaretAtEnd(li);
        updateToolbarState();
        scheduleSave(AUTO_SAVE_DELAY_MS);
    }

    function maybeConvertDashToBullet() {
        if (isComposing) return;
        const sel = window.getSelection();
        if (!sel || !sel.isCollapsed || !sel.anchorNode) return;
        const node = sel.anchorNode;
        if (node.nodeType !== 3) return;
        const txt = node.nodeValue || '';
        if (sel.anchorOffset !== 2 || txt.slice(0, 2) !== '- ') return;
        if (findAncestorLi(node)) return;
        if (node.previousSibling) return;

        const range = document.createRange();
        range.setStart(node, 0);
        range.setEnd(node, 2);
        range.deleteContents();
        toggleBulletList();
    }

    function execFormat(cmd) {
        if (cmd === 'insertUnorderedList') {
            toggleBulletList();
            return;
        }
        ensureSelectionInEditor();
        try {
            document.execCommand(cmd, false, null);
        } catch (_err) {
            // ignore unsupported command errors
        }
        updateToolbarState();
        scheduleSave(AUTO_SAVE_DELAY_MS);
    }

    buttons.forEach((btn) => {
        btn.onmousedown = (e) => {
            e.preventDefault();
        };
        btn.onclick = (e) => {
            e.preventDefault();
            const cmd = btn.getAttribute('data-cmd');
            if (cmd) execFormat(cmd);
        };
    });

    editor.oncompositionstart = () => {
        isComposing = true;
        if (saveTimer) {
            clearTimeout(saveTimer);
            saveTimer = null;
        }
    };

    editor.oncompositionend = () => {
        isComposing = false;
        scheduleSave(AUTO_SAVE_DELAY_MS);
    };

    editor.oninput = () => {
        maybeConvertDashToBullet();
        updateToolbarState();
        if (!isComposing) {
            scheduleSave(AUTO_SAVE_DELAY_MS);
        }
    };

    editor.onkeydown = (e) => {
        if (saveTimer) {
            clearTimeout(saveTimer);
            saveTimer = null;
        }
        const mod = e.ctrlKey || e.metaKey;
        const keyLower = (e.key || '').toLowerCase();
        if (mod && !e.shiftKey && keyLower === 'b') {
            e.preventDefault();
            execFormat('bold');
        } else if ((mod && e.shiftKey && keyLower === 'x') || (e.altKey && e.shiftKey && e.key === '5')) {
            e.preventDefault();
            execFormat('strikeThrough');
        } else if (mod && e.shiftKey && (e.key === '8' || e.code === 'Digit8')) {
            e.preventDefault();
            execFormat('insertUnorderedList');
        }
    };

    editor.onpaste = (e) => {
        e.preventDefault();
        const plain = (e.clipboardData || window.clipboardData).getData('text/plain') || '';
        document.execCommand('insertText', false, plain);
        scheduleSave(AUTO_SAVE_DELAY_MS);
    };

    editor.onkeyup = updateToolbarState;
    editor.onmouseup = updateToolbarState;
    editor.onfocus = updateToolbarState;
    editor.onblur = () => {
        updateToolbarState();
        commitValue();
    };

    const onSelectionChange = () => {
        if (document.activeElement === editor || editor.contains(document.activeElement)) {
            updateToolbarState();
        }
    };
    const onVisibilityOrUnload = () => {
        commitValue();
    };
    const onVisibilityChange = () => {
        if (document.hidden) {
            commitValue();
        }
    };
    document.addEventListener('selectionchange', onSelectionChange);
    document.addEventListener('visibilitychange', onVisibilityChange);
    window.addEventListener('pagehide', onVisibilityOrUnload);

    return () => {
        if (saveTimer) clearTimeout(saveTimer);
        document.removeEventListener('selectionchange', onSelectionChange);
        document.removeEventListener('visibilitychange', onVisibilityChange);
        window.removeEventListener('pagehide', onVisibilityOrUnload);
    };
}
"""

_STICKY_RICH_EDITOR_VERSION = 5
_STICKY_RICH_EDITOR_COMPONENT = None


def _get_sticky_rich_editor_component():
    """Streamlit components.v2 기반 리치 스티커 메모 에디터를 앱당 1회만 등록합니다."""
    global _STICKY_RICH_EDITOR_COMPONENT
    if _STICKY_RICH_EDITOR_COMPONENT is None and hasattr(st.components, "v2"):
        _STICKY_RICH_EDITOR_COMPONENT = st.components.v2.component(
            "otr_sticky_rich_editor_v5",
            html=_STICKY_RICH_EDITOR_HTML,
            css=_STICKY_RICH_EDITOR_CSS,
            js=_STICKY_RICH_EDITOR_JS,
            isolate_styles=False,
        )
    return _STICKY_RICH_EDITOR_COMPONENT


def render_sticky_rich_editor(
    *,
    value: str,
    key: str,
    rev: int = 0,
    note_id: int | str = 0,
    on_change: Any = None,
) -> str:
    """볼드·취소선·글머리기호를 지원하는 윈도우 스티커 메모 리치 에디터를 렌더링합니다."""
    comp = _get_sticky_rich_editor_component()
    if comp is None:
        return st.text_area(
            "스티커 메모 내용",
            value=value,
            height="content",
            key=key,
            label_visibility="collapsed",
            on_change=on_change,
        )

    res = comp(
        key=key,
        data={"value": value, "rev": rev, "noteId": str(note_id)},
        default={"value": value},
        width="stretch",
        height="content",
        on_value_change=on_change if on_change is not None else (lambda: None),
    )
    if res is not None and hasattr(res, "value") and isinstance(res.value, str):
        return res.value
    if isinstance(res, dict) and isinstance(res.get("value"), str):
        return res["value"]
    return value
