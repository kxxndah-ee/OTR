"""팩트체크 고도화 기능 검증: 계산 추론 · 환율 · 공시 원문 전문 · 리포트 HTML · PDF 이미지 판독 · claims 스키마."""

from __future__ import annotations

import io
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cryptography.fernet import Fernet  # noqa: E402
from pypdf import PdfReader, PdfWriter  # noqa: E402

import dart_fulltext  # noqa: E402
import fx_rate  # noqa: E402
from ai_engine import (  # noqa: E402
    PREngine,
    PressReleaseSchema,
    PushbackMaterialSchema,
    PushbackProposalResultSchema,
    _schema_with_required,
)
from ai_provider import AIResponse, BaseAIProvider, _is_empty_or_missing_core_json  # noqa: E402
from database import OTRDatabase  # noqa: E402
from factcheck_report import (  # noqa: E402
    build_factcheck_report_html,
    build_factcheck_report_pdf,
    count_verdicts,
    normalize_article_paragraphs,
)
from retriever import extract_numeric_claims, find_numeric_evidence  # noqa: E402
from test_otr_core import _make_secrets  # noqa: E402


class _VisionMock(BaseAIProvider):
    provider_name = "mock-vision"

    def __init__(self) -> None:
        self.file_calls = 0

    def generate_text(self, *, model, system_instruction, user_prompt):  # type: ignore[override]
        return AIResponse(text="ok", input_tokens=10, output_tokens=5, model_id=model, provider=self.provider_name)

    def generate_json(self, *, model, system_instruction, user_prompt, json_schema):  # type: ignore[override]
        resp = AIResponse(text="{}", input_tokens=10, output_tokens=5, model_id=model, provider=self.provider_name)
        resp.parsed_json = {
            "overall_summary": "총평",
            "correction_request_draft": "정정 요청",
            "claims": [
                {
                    "item_label": "하이테크사업본부 직원 수",
                    "sentence": "직원은 547명이다.",
                    "article_phrase": "547명",
                    "verdict": "불일치",
                    "article_value": "547명",
                    "db_value": "543명",
                    "source_rcept_nos": ["20261117000120"],
                    "source_notes": "",
                    "reasoning": "",
                },
                {
                    "item_label": "수주 비중",
                    "sentence": "비중은 54.3%였다.",
                    "article_phrase": "54.3%",
                    "verdict": "일치",
                    "article_value": "54.3%",
                    "db_value": "54.3%",
                    "source_rcept_nos": [],
                    "source_notes": "IR 자료",
                    "reasoning": "",
                },
            ],
        }
        return resp

    def generate_text_with_file(self, *, model, system_instruction, user_prompt, file_bytes, mime_type):
        self.file_calls += 1
        return AIResponse(
            text="[IR p.x] 비주택 비중 (%) 51.2 52.0 54.3 51.0",
            input_tokens=900,
            output_tokens=300,
            model_id=model,
            provider=self.provider_name,
        )


def main() -> None:
    # 1) 계산 추론
    claims = extract_numeric_claims("환경·플랜트 부문 매출은 전년 동기 대비 21% 증가했다. 수주잔고는 2배 늘었다.")
    ir = "환경·플랜트 부문 실적\n구분 3Q25 3Q26\n환경·플랜트 매출액 1,000 1,210\n" + "기타 " * 120 + "\n수주잔고 추이 2025 2.0 2026 4.0 수주잔고"
    res = find_numeric_evidence(claims, [{"label": "IR", "text": ir}])
    assert any(r["raw"] == "21%" and r["derived"] for r in res)
    assert any(r["raw"] == "2배" and r["derived"] for r in res)

    # 2) 공시 원문 전문
    class _Fake:
        api_key = "k"

        def _fetch_raw_xml_docs(self, rno: str):
            return [f"<BODY><P>원문 {rno} 계약금액 111,000,000,000</P></BODY>"]

    with tempfile.TemporaryDirectory() as td:
        dart_fulltext.FULLTEXT_DIR = Path(td) / "full"
        out = dart_fulltext.backfill(
            _Fake(), [{"rcept_no": "20261207800379", "report_nm": "x", "rcept_dt": "20261207"}], max_docs=5, time_budget_sec=20, sleep_sec=0
        )
        assert out["saved"] == 1 and dart_fulltext.has_fulltext("20261207800379")

    # 3) 환율 폴백
    db_stub = type("S", (), {"d": {}, "get_setting": lambda self, k, d="": self.d.get(k, d), "set_setting": lambda self, k, v: self.d.__setitem__(k, v)})()
    val, _ = fx_rate.get_usd_krw(db_stub)
    assert 900 <= val <= 2200

    # 4) PDF 이미지 판독 + claims 스키마
    with tempfile.TemporaryDirectory() as td:
        db = OTRDatabase(db_path=Path(td) / "t.db")
        key = Fernet.generate_key().decode()
        mock = _VisionMock()
        engine = PREngine(db=db, secrets=_make_secrets(key), provider=mock)
        w = PdfWriter()
        for _ in range(17):
            w.add_blank_page(width=200, height=200)
        buf = io.BytesIO()
        w.write(buf)
        text, meta = engine.transcribe_pdf_visuals(pdf_bytes=buf.getvalue(), filename="ir.pdf", pages_per_call=8)
        assert meta["calls"] == 3 and meta["pages"] == 17 and "54.3" in text and meta["cost_usd"] > 0
        assert mock.file_calls == 3

        from retriever import RetrievedContextBundle, QueryAnalysis

        bundle = RetrievedContextBundle(
            analysis=QueryAnalysis(keywords=[], years=[], quarters=[], disclosure_types=[], risk_sensitivity="낮음", intent_summary="", source="local"),
            formatted_context="ctx",
        )
        fc, _ = engine.fact_check_article(
            article_title="t", article_body="직원은 547명이다. 비중은 54.3%였다.", context_bundle=bundle, guidelines={}, actor_role="admin"
        )
        assert len(fc["claims"]) == 2 and len(fc["items"]) == 1 and fc["items"][0]["severity"] == "수치·사실 오류"
        assert count_verdicts(fc["claims"])["불일치"] == 1

        # 4-1) PPTX 텍스트 추출 + 소유자 암호화 PDF 판독 + 이미지 전사 + 기획자료 스키마 관용 파싱
        import zipfile
        from doc_parser import extract_text_from_bytes

        pptx_buf = io.BytesIO()
        with zipfile.ZipFile(pptx_buf, "w") as zf:
            zf.writestr(
                "ppt/slides/slide1.xml",
                '<p:sld xmlns:p="urn:p" xmlns:a="urn:a"><p:cSld><p:spTree><p:sp><p:txBody>'
                "<a:p><a:r><a:t>코오롱글로벌 기획자료</a:t></a:r></a:p>"
                "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>",
            )
            zf.writestr(
                "ppt/slides/slide2.xml",
                '<p:sld xmlns:p="urn:p" xmlns:a="urn:a"><p:cSld><p:spTree><p:sp><p:txBody>'
                "<a:p><a:r><a:t>하이테크 수주 확대</a:t></a:r></a:p>"
                "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>",
            )
            zf.writestr(
                "ppt/notesSlides/notesSlide1.xml",
                '<p:notes xmlns:p="urn:p" xmlns:a="urn:a"><p:cSld><p:spTree><p:sp><p:txBody>'
                "<a:p><a:r><a:t>발표자 참고 메모</a:t></a:r></a:p>"
                "</p:txBody></p:sp></p:spTree></p:cSld></p:notes>",
            )
        pptx_txt = extract_text_from_bytes("plan.pptx", pptx_buf.getvalue())
        assert "[슬라이드 1]" in pptx_txt and "코오롱글로벌 기획자료" in pptx_txt
        assert "발표자 참고 메모" in pptx_txt and "[슬라이드 2]" in pptx_txt

        enc_w = PdfWriter()
        enc_w.add_blank_page(width=200, height=200)
        enc_w.encrypt("", "owner_pw")
        enc_buf = io.BytesIO()
        enc_w.write(enc_buf)
        enc_txt, enc_meta = engine.transcribe_pdf_visuals(pdf_bytes=enc_buf.getvalue(), filename="locked.pdf")
        assert enc_meta["pages"] == 1 and "54.3" in enc_txt

        img_txt, img_meta = engine.transcribe_image_file(
            image_bytes=b"\x89PNG\r\n\x1a\n", mime_type="image/png", filename="chart.png"
        )
        assert "54.3" in img_txt and img_meta["cost_usd"] > 0

        class _PartialPressProvider(BaseAIProvider):
            provider_name = "mock-partial-press"

            def generate_text(self, *, model, system_instruction, user_prompt):  # type: ignore[override]
                return AIResponse(text="ok", input_tokens=1, output_tokens=1, model_id=model, provider=self.provider_name)

            def generate_json(self, *, model, system_instruction, user_prompt, json_schema):  # type: ignore[override]
                resp = AIResponse(text="{}", input_tokens=50, output_tokens=40, model_id=model, provider=self.provider_name)
                resp.parsed_json = {
                    "headlines": ["[포털 SEO용] 테스트 제목"],
                    "subheadlines": None,
                    "body": "리드문입니다.\n\n본문입니다.",
                    "risk_checklist": None,
                }
                return resp

        partial_engine = PREngine(db=db, secrets=_make_secrets(key), provider=_PartialPressProvider())
        pr_out, _ = partial_engine.generate_press_release(
            category="자동 판별",
            topic="첨부 기반 기획기사",
            key_points="",
            embargo_note="",
            context_bundle=bundle,
            guidelines={},
            article_type="기획자료",
        )
        assert pr_out["headlines"] == ["[포털 SEO용] 테스트 제목"]
        assert pr_out["subheadlines"] == [] and pr_out["risk_checklist"] == [] and pr_out["citations"] == []

        # 4-2) 엑셀 수식(SUM/COUNTA/COUNTIF/SUMIF/비율) 및 다중 요약 시트 추출
        import openpyxl

        wb = openpyxl.Workbook()
        ws1 = wb.active
        ws1.title = "사업지 목록"
        ws1.append(["지역", "사업방식", "사업지명", "세대수"])
        ws1.append(["창원", "리모델링", "성원토월그랜드타운", 7136])
        ws1.append(["서울", "가로주택", "번동1구역", 146])
        ws1.append(["합계", "", '=COUNTA(C2:C3)&"개 사업지"', "=SUM(D2:D3)"])
        ws1["D4"].number_format = "#,##0"
        ws2 = wb.create_sheet("요약 통계")
        ws2["A1"] = "정비사업 지역별·사업방식별 요약"
        ws2["A3"] = "1. 지역별 현황"
        ws2.append(["지역", "사업지 수", "세대수 합계", "세대수 비중"])
        ws2.append(["창원", "=COUNTIF('사업지 목록'!$A$2:$A$3, A5)", "=SUMIF('사업지 목록'!$A$2:$A$3, A5, '사업지 목록'!$D$2:$D$3)", "=C5/$C$7"])
        ws2.append(["서울", "=COUNTIF('사업지 목록'!$A$2:$A$3, A6)", "=SUMIF('사업지 목록'!$A$2:$A$3, A6, '사업지 목록'!$D$2:$D$3)", "=C6/$C$7"])
        ws2.append(["합계", "=SUM(B5:B6)", "=SUM(C5:C6)", "=SUM(D5:D6)"])
        for rr in (5, 6, 7):
            ws2[f"D{rr}"].number_format = "0.0%"
        xlsx_buf = io.BytesIO()
        wb.save(xlsx_buf)
        xlsx_txt = extract_text_from_bytes("정비사업.xlsx", xlsx_buf.getvalue())
        assert "2개 사업지" in xlsx_txt and "7,282" in xlsx_txt
        assert "98.0%" in xlsx_txt and "100.0%" in xlsx_txt and "Unnamed:" not in xlsx_txt

        # 4-3) 표·이미지 기반 밀어내기 아이템 제안 및 자료 작성 (부분/None 필드 방어 포함)
        class _PartialPushbackProvider(BaseAIProvider):
            provider_name = "mock-partial-pushback"

            def generate_text(self, *, model, system_instruction, user_prompt):  # type: ignore[override]
                return AIResponse(text="ok", input_tokens=1, output_tokens=1, model_id=model, provider=self.provider_name)

            def generate_json(self, *, model, system_instruction, user_prompt, json_schema):  # type: ignore[override]
                resp = AIResponse(text="{}", input_tokens=40, output_tokens=30, model_id=model, provider=self.provider_name)
                if "proposals" in (json_schema.get("properties") or {}):
                    resp.parsed_json = {
                        "article_risk_assessment": None,
                        "neutral_target_keywords": ["코오롱글로벌", "정비사업"],
                        "proposals": None,
                    }
                else:
                    resp.parsed_json = {
                        "strategy_summary": "표 수치 기반 성과 전환",
                        "target_keywords": None,
                        "headlines": ["[포털 SEO용] 코오롱글로벌 정비사업 40곳 확대"],
                        "body": "리드문입니다.\n\n본문입니다.",
                        "key_facts": None,
                        "defense_qa": None,
                        "risk_warnings": None,
                    }
                return resp

        pb_engine = PREngine(db=db, secrets=_make_secrets(key), provider=_PartialPushbackProvider())
        prop_out, _ = pb_engine.propose_pushback_items(
            negative_issue="[기사 파일: 사업지목록.pdf]\n지역 사업방식 사업지명 세대수",
            target_media="종합경제지",
            positive_angles="",
            context_bundle=bundle,
            guidelines={},
        )
        assert prop_out["article_risk_assessment"] == "" and prop_out["proposals"] == []
        pb_out, _ = pb_engine.generate_pushback_material(
            negative_issue="[기사 파일: 사업지목록.png]\n지역 사업방식 사업지명 세대수",
            material_type="긍정 성과 확산형 (포지티브 기획기사·보도자료)",
            target_media="종합경제지",
            positive_angles="",
            context_bundle=bundle,
            media_study_context="",
            guidelines={},
        )
        assert pb_out["headlines"] == ["[포털 SEO용] 코오롱글로벌 정비사업 40곳 확대"]
        assert pb_out["key_facts"] == [] and pb_out["defense_qa"] == []

        # 4-4) 스키마 required 강제, 빈 JSON 방어, 중첩 래퍼 언래핑 및 손상 PDF 폴백
        pr_sch = _schema_with_required(PressReleaseSchema)
        pb_prop_sch = _schema_with_required(PushbackProposalResultSchema)
        pb_mat_sch = _schema_with_required(PushbackMaterialSchema)
        assert "body" in (pr_sch.get("required") or []) and "headlines" in (pr_sch.get("required") or [])
        assert "proposals" in (pb_prop_sch.get("required") or [])
        assert "body" in (pb_mat_sch.get("required") or [])
        assert _is_empty_or_missing_core_json({}, pr_sch) is True
        assert _is_empty_or_missing_core_json({"body": ""}, pr_sch) is True
        assert _is_empty_or_missing_core_json({"body": "본문"}, pr_sch) is False

        class _NestedAndEmptyProvider(BaseAIProvider):
            provider_name = "mock-nested-empty"

            def __init__(self, payload: dict) -> None:
                self.payload = payload

            def generate_text(self, *, model, system_instruction, user_prompt):  # type: ignore[override]
                return AIResponse(text="ok", input_tokens=1, output_tokens=1, model_id=model, provider=self.provider_name)

            def generate_json(self, *, model, system_instruction, user_prompt, json_schema):  # type: ignore[override]
                resp = AIResponse(text="{}", input_tokens=20, output_tokens=10, model_id=model, provider=self.provider_name)
                resp.parsed_json = self.payload
                return resp

        nested_engine = PREngine(
            db=db,
            secrets=_make_secrets(key),
            provider=_NestedAndEmptyProvider(
                {"press_release": {"headlines": ["[포털 SEO용] 테스트"], "body": "리드문입니다.\n\n본문입니다."}}
            ),
        )
        nested_out, _ = nested_engine.generate_press_release(
            category="자동 판별",
            topic="첨부 기반 기획기사",
            key_points="",
            embargo_note="",
            context_bundle=bundle,
            guidelines={},
            article_type="기획자료",
        )
        assert nested_out["headlines"] == ["[포털 SEO용] 테스트"] and "본문입니다." in nested_out["body"]

        empty_engine = PREngine(db=db, secrets=_make_secrets(key), provider=_NestedAndEmptyProvider({}))
        empty_raised = False
        try:
            empty_engine.generate_press_release(
                category="자동 판별",
                topic="첨부 기반 기획기사",
                key_points="",
                embargo_note="",
                context_bundle=bundle,
                guidelines={},
                article_type="기획자료",
            )
        except RuntimeError:
            empty_raised = True
        assert empty_raised, "빈 JSON 본문 응답 시 RuntimeError가 발생해야 함"

        corrupt_txt, corrupt_meta = engine.transcribe_pdf_visuals(
            pdf_bytes=b"%PDF-1.7\ncorrupt-stream", filename="corrupt.pdf"
        )
        assert corrupt_meta["pages"] == 1 and "54.3" in corrupt_txt

        # 4-5) 질의응답 기본형 Q1./A1. 문답형 포맷 옵션 및 질문 볼드·단락 보존 검증
        captured_prompts: list[tuple[str, str, dict]] = []

        class _CaptureCommentProvider(BaseAIProvider):
            provider_name = "mock-capture-comment"

            def generate_text(self, *, model, system_instruction, user_prompt):  # type: ignore[override]
                return AIResponse(text="ok", input_tokens=1, output_tokens=1, model_id=model, provider=self.provider_name)

            def generate_json(self, *, model, system_instruction, user_prompt, json_schema):  # type: ignore[override]
                captured_prompts.append((system_instruction, user_prompt, json_schema))
                resp = AIResponse(text="{}", input_tokens=20, output_tokens=20, model_id=model, provider=self.provider_name)
                resp.parsed_json = {
                    "basic_comment": "**Q1. 질문입니다.**\nA1. 답변입니다.",
                    "short_comment": "축약형입니다.",
                    "risk_comment": "리스크 방어형입니다.",
                    "risk_checkpoints": ["점검 1"],
                    "citations": [],
                }
                return resp

        cap_engine = PREngine(db=db, secrets=_make_secrets(key), provider=_CaptureCommentProvider())
        cap_engine.generate_pr_comments(
            query="수주 현황 알려주세요",
            issue_tag="수주",
            tone="중립",
            context_bundle=bundle,
            guidelines={},
            qa_format_basic=True,
        )
        cap_engine.generate_pr_comments(
            query="원보이스 대응",
            issue_tag="기타",
            tone="중립",
            context_bundle=bundle,
            guidelines={},
            qa_format_basic=False,
        )
        assert "[기본형 코멘트(basic_comment) 문답형 출력 형식" in captured_prompts[0][0]
        assert "Q1. 질문" in captured_prompts[0][1] and "A1. 답변" in captured_prompts[0][1]
        assert "Q1. 질문" in captured_prompts[0][2]["properties"]["basic_comment"]["description"]
        assert "[기본형 코멘트(basic_comment) 문답형 출력 형식" not in captured_prompts[1][0] and "A1. 답변" not in captured_prompts[1][1]

        from ui_components import _render_paragraphs_html, format_body_paragraphs

        qa_sample = "Q1. 질문1\nA1. 답변1\n\nQ2. 질문2\nA2. 답변2"
        assert format_body_paragraphs(qa_sample) == qa_sample
        qa_bold_sample = "**Q1. 질문1**\nA1. 답변1\n\n**Q2. 질문2**\nA2. 답변2"
        assert format_body_paragraphs(qa_bold_sample) == qa_bold_sample
        for _sample in (qa_sample, qa_bold_sample):
            _rendered = _render_paragraphs_html(_sample)
            assert '<strong class="otr-card-subhead">Q1. 질문1</strong><br>A1. 답변1' in _rendered
            assert '<strong class="otr-card-subhead">Q2. 질문2</strong><br>A2. 답변2' in _rendered
            assert "otr-card-subhead-line" not in _rendered and "**" not in _rendered

        legacy_rendered = _render_paragraphs_html("1. 질문1\n→ 답변1\n\n2. 질문2\n→ 답변2")
        assert '<strong class="otr-card-subhead">1. 질문1</strong><br>→ 답변1' in legacy_rendered

        # 4-6) 재무제표 원 단위 반올림·차액 계산 추론 및 오류 수치 주변창 탐지 + 코멘트 질의 전제 검증
        cf_doc = (
            "연결 현금흐름표\n제 67 기 3분기 2026.01.01 부터 2026.09.30 까지\n(단위 : 원)\n"
            "영업활동으로 인한 자산 부채의 변동 (157,580,702,946) 4,170,888,391\n"
            "매출채권의 증가 (243,265,456,463) (209,695,907,435)\n"
            "재고자산의 감소(증가) (96,102,458,903) (11,781,286,104)\n"
        )
        ok_q = "매출채권 증가에 따른 현금유출액은 2433억원으로 전년 대비 336억원가량 증가했는데 원인이 궁금."
        ok_claims = extract_numeric_claims(ok_q)
        ok_ev = find_numeric_evidence(ok_claims, [{"label": "분기보고서 (2026.09)", "text": cf_doc}])
        assert len(ok_ev) == 2
        assert all(item["derived"] for item in ok_ev), f"반올림/차액 추론 실패: {ok_ev}"

        bad_q = "매출채권 증가에 따른 현금유출액은 3500억원으로 전년 대비 800억원 증가했는데 원인이 궁금."
        bad_claims = extract_numeric_claims(bad_q)
        bad_ev = find_numeric_evidence(bad_claims, [{"label": "분기보고서 (2026.09)", "text": cf_doc}])
        assert all(not item["evidence"] and not item["derived"] and item["context_rows"] for item in bad_ev)
        assert "243,265,456,463" in bad_ev[0]["context_rows"][0]["snippet"]
        assert "[질의 전제·수치 사전 팩트 검증 필수 규칙]" in captured_prompts[0][0]
        from retriever import extract_factcheck_keywords

        assert "매출채권" in extract_factcheck_keywords("", ok_q, max_keywords=16)
        assert "매출채권" in extract_factcheck_keywords(ok_q, max_keywords=16)

        # 4-7) 기획자료(5대 메이저 매체 박스·기획기사 구조, 발표체 금지) vs 보도자료(2단 도입 유지) 분리 검증
        captured_articles: list[tuple[str, str, dict]] = []

        class _CaptureArticleProvider(BaseAIProvider):
            provider_name = "mock-capture-article"

            def generate_text(self, *, model, system_instruction, user_prompt):  # type: ignore[override]
                return AIResponse(text="ok", input_tokens=1, output_tokens=1, model_id=model, provider=self.provider_name)

            def generate_json(self, *, model, system_instruction, user_prompt, json_schema):  # type: ignore[override]
                captured_articles.append((system_instruction, user_prompt, json_schema))
                resp = AIResponse(text="{}", input_tokens=30, output_tokens=30, model_id=model, provider=self.provider_name)
                resp.parsed_json = {"headlines": ["[포털 SEO용] 테스트"], "body": "리드문입니다.\n\n본문입니다."}
                return resp

        art_engine = PREngine(db=db, secrets=_make_secrets(key), provider=_CaptureArticleProvider())
        art_engine.generate_press_release(
            category="자동 판별",
            topic="도시정비 사업지 목록",
            key_points="",
            embargo_note="",
            context_bundle=bundle,
            guidelines={},
            article_type="기획자료",
        )
        art_engine.generate_press_release(
            category="자동 판별",
            topic="수주 공시",
            key_points="",
            embargo_note="",
            context_bundle=bundle,
            guidelines={},
            article_type="보도자료",
        )
        feat_sys, _, feat_sch = captured_articles[0]
        pr_sys, _, pr_sch_out = captured_articles[1]
        assert "조선일보" in feat_sys and "너트그래프" in feat_sys
        assert "발표 구조를 절대 쓰지 마세요" in feat_sys or "발표체 절대 금지" in feat_sch["properties"]["body"]["description"]
        assert "대표이사 사장 정항기" in pr_sch_out["properties"]["body"]["description"]
        assert "코오롱글로벌(대표이사 사장 정항기)" in pr_sys

    # 5) 리포트 HTML + 본문 줄바꿈 재결합 + 양쪽정렬 + PDF 생성
    broken_body = (
        "2026년 12월 15일\n"
        "송호길 기자\n"
        "삼성전자 평택서 계약금액 6775억원 확대 용인·청주 등 사업장 넓히며 고객사 다변화 반도체 특화기\n"
        "술 개발...핵심시설 진출 추진\n"
        "지난달 25일 평택 사무6동 신축공사 계약금액을 4515억원 증액했다. 이달 7\n"
        "일에는 1110억원 규모의 P5 사외\n"
        "연결전력구 건설공사 수주를 공시했다.\n"
        "26. 12. 17. 오전 8:57 인쇄 - 반도체 인프라 키우는 코오롱글로벌"
    )
    norm_body = normalize_article_paragraphs(broken_body)
    assert "특화기술 개발" in norm_body
    assert "이달 7일에는" in norm_body
    assert "P5 사외 연결전력구" in norm_body
    assert "2026년 12월 15일\n송호길 기자\n" in norm_body
    assert "\n26. 12. 17. 오전 8:57 인쇄" in norm_body

    _test_doc_sources = [
        {"kind": "archive", "id": 77, "updated_at": "2026-12-16", "status": "검토 초안"},
        {"kind": "ref", "id": 88, "doc_type": "IR 자료", "title": "2025년 4분기 IR", "release_date": "2026-02-10"},
    ]
    _test_claims = [
        {
            "item_label": "직원",
            "sentence": "직원은 547명이다.",
            "article_phrase": "547명",
            "verdict": "불일치",
            "article_value": "547명",
            "db_value": "금융감독원 전자공시시스템(DART) 543명",
            "source_rcept_nos": ["20261117000120"],
            "source_notes": "선별 코멘트 DB (2026-12-16 검토 초안)",
            "reasoning": "",
        },
        {
            "item_label": "수주",
            "sentence": "비중은 54.3%였다.",
            "article_phrase": "54.3%",
            "verdict": "일치",
            "article_value": "54.3%",
            "db_value": "54.3%",
            "source_rcept_nos": [],
            "source_notes": "2025년 4분기 IR",
            "reasoning": "",
        },
        {
            "item_label": "시스템",
            "sentence": "코오롱글로벌 전자공시시스템에 따르면",
            "article_phrase": "코오롱글로벌 전자공시시스템",
            "verdict": "불일치",
            "article_value": "코오롱글로벌 전자공시시스템",
            "db_value": "금융감독원 전자공시시스템(DART)",
            "source_rcept_nos": [],
            "source_notes": "선별 코멘트 DB (2026-12-16 검토 초안)",
            "reasoning": "",
        },
    ]

    html = build_factcheck_report_html(
        title="t",
        media="m",
        url="",
        published="2026-12-15",
        article_body="직원은 547명이다. 비중은 54.3%였다. 코오롱글로벌 전자공시시스템에 따르면",
        claims=_test_claims,
        source_labels={"20261117000120": {"report_nm": "[기재정정]분기보고서 (2026.09)", "rcept_dt": "20261117", "dart_url": ""}},
        doc_sources=_test_doc_sources,
        app_base_url="https://ontherecord-pr.streamlit.app",
    )
    assert "<del>547명</del>" in html and "rcpNo=20261117000120" in html and "11월17일" in html
    assert "text-align:justify" in html and "word-break:keep-all" in html
    assert "뉴스 팩트체크 결과</h1>" not in html and "취소선: 공시와 다른 숫자" not in html
    assert "https://ontherecord-pr.streamlit.app/?view_comment=77" in html
    assert "https://ontherecord-pr.streamlit.app/?view_doc=88" in html
    assert "dart.fss.or.kr/dsab007/main.do" in html

    pdf_bytes = build_factcheck_report_pdf(
        title="테스트 기사 & 제목",
        media="테스트매체",
        url="https://example.com/news?a=1&b=2",
        published="2026-12-15",
        article_body=broken_body + "\n직원은 547명이다. 비중은 54.3%였다. 코오롱글로벌 전자공시시스템에 따르면",
        claims=_test_claims,
        source_labels={"20261117000120": {"report_nm": "[기재정정]분기보고서 (2026.09)", "rcept_dt": "20261117", "dart_url": ""}},
        summary="총평 요약입니다.",
        correction="정정 요청 문안입니다.",
        doc_sources=_test_doc_sources,
        app_base_url="https://ontherecord-pr.streamlit.app",
    )
    assert pdf_bytes.startswith(b"%PDF-")
    pdf_reader = PdfReader(io.BytesIO(pdf_bytes))
    assert len(pdf_reader.pages) >= 1
    pdf_text = "\n".join(p.extract_text() or "" for p in pdf_reader.pages)
    assert "547" in pdf_text and "543" in pdf_text
    assert "뉴스 팩트체크 결과" not in pdf_text and "취소선: 공시와 다른 숫자" not in pdf_text
    pdf_uris: list[str] = []
    for _pg in pdf_reader.pages:
        for _ann in _pg.get("/Annots") or []:
            _obj = _ann.get_object()
            _act = _obj.get("/A") or {}
            if "/URI" in _act:
                pdf_uris.append(str(_act["/URI"]))
    assert any("?view_comment=77" in u for u in pdf_uris)
    assert any("?view_doc=88" in u for u in pdf_uris)
    assert any("dart.fss.or.kr" in u for u in pdf_uris)
    print("FACTCHECK FEATURE TESTS PASSED!")


if __name__ == "__main__":
    main()
