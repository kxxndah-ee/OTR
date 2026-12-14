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


def inject_responsive_css() -> None:
    css_path = ASSETS_DIR / "style.css"
    if css_path.exists():
        css_text = css_path.read_text(encoding="utf-8")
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
            elif budget_status.used_usd >= 7.5:
                color = "#D97706"
                state_text = "예산 주의"
            else:
                color = "#0D9488"
                state_text = "정상 운영 중"
            if budget_status.is_override_active:
                state_text = f"한시 해제 ~{budget_status.override_until[5:16]}"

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
                            <span class="otr-top-budget-label">월 API 예산 <span class="otr-top-budget-month">({html.escape(budget_status.month_key)})</span></span>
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


def _is_list_or_label_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return False
    return bool(
        re.match(r"^(?:[-·•]\s|\d+[\.\)]\s|부제\s*\d+\s*:|\[(?:메인 제목|헤드라인|부제|기획 각도|팩트 근거|추천 배포))", s)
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
                is_subhead = bool(_SUBHEAD_LINE_RE.match(ln))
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
            # 첫 문장은 리드문으로 1~2문장 배치, 이후 2~3문장씩 묶어 가독성 확보
            paras.append(" ".join(sentences[:2]))
            idx = 2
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
        if m_sub:
            html_parts.append(f'<div class="otr-card-subhead-line">{html.escape(m_sub.group(1).strip())}</div>')
            continue
        escaped = html.escape(blk)
        # **굵은 강조** 안전 변환 (이미 html.escape 처리된 문자열에만 적용)
        escaped = _INLINE_BOLD_RE.sub(r'<strong class="otr-card-subhead">\1</strong>', escaped)
        escaped = escaped.replace("\n", "<br>")
        html_parts.append(f'<p class="otr-card-para">{escaped}</p>')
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

    st.markdown(
        f"""
        <div class="otr-card {variant_cls}">
            <div class="otr-card-header">
                <span class="otr-card-title">{html.escape(title)}</span>
                <span class="otr-card-sub">{html.escape(subtitle)}</span>
            </div>
            <div class="otr-card-body">{body_html}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    if formatted_copy:
        render_copy_button(formatted_copy, label=copy_label, key=copy_key)


def render_budget_gauge(status: BudgetStatus, compact: bool = True) -> None:
    pct = min(100.0, max(0.0, status.usage_pct))
    if status.is_hard_capped:
        color = "#DC2626"
        state_text = "[잠금] $9.50 하드캡 도달"
    elif status.used_usd >= 7.5:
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

    st.markdown(
        f"""
        <div class="otr-gauge-box">
            <div style="display:flex;justify-content:space-between;align-items:center;font-size:0.8rem;font-weight:700;color:#0F172A;">
                <span>월 API 예산 ({html.escape(status.month_key)})</span>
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
