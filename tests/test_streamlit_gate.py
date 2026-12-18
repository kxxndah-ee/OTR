"""
Streamlit AppTest 기반 OTR 인증 게이트 및 4개 탭 렌더링 스모크 테스트.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet
from streamlit.testing.v1 import AppTest


def main() -> None:
    key = Fernet.generate_key().decode("utf-8")
    os.environ["APP_PASSWORD"] = "team-pass-123"
    os.environ["ADMIN_PASSWORD"] = "admin-pass-999"
    os.environ["DB_ENCRYPTION_KEY"] = key
    os.environ.pop("DART_API_KEY", None)
    os.environ.pop("GEMINI_API_KEY", None)
    os.environ.pop("GITHUB_TOKEN", None)
    os.environ.pop("GITHUB_REPO", None)

    app_path = str(Path(__file__).resolve().parent.parent / "app.py")

    with tempfile.TemporaryDirectory() as tmpdir:
        os.environ["OTR_DB_PATH"] = str(Path(tmpdir) / "apptest_otr.db")

        # 1) 미인증 상태: 탭·DB가 단 한 줄도 렌더링되지 않아야 함
        at = AppTest.from_file(app_path, default_timeout=20)
        at.run()
        assert not at.exception, f"미인증 화면 예외 발생: {at.exception}"
        assert len(at.tabs) == 0, f"미인증 상태에서 탭이 노출됨: {len(at.tabs)}"

        # 2) 잘못된 비밀번호 입력 시 차단 유지
        at.text_input[0].input("wrong-password")
        at.button[0].click().run()
        assert len(at.tabs) == 0, "오입력 후에도 탭이 노출되어서는 안 됨"
        assert len(at.error) >= 1, f"오입력 경고 메시지가 표시되어야 함 (errors={at.error})"

        # 3) 팀원 비밀번호 로그인 성공 → 8개 메인 업무 탭 + 검색/업로드 라디오 메뉴 정상 렌더링
        at.text_input[0].input("team-pass-123")
        at.button[0].click().run()
        assert not at.exception, f"로그인 후 예외 발생: {at.exception}"
        tab_labels = [t.label for t in at.tabs]
        expected_main = [
            "1. 코멘트",
            "2. 팩트체크",
            "3. 기사작성",
            "4. 데이터 검색",
            "5. 업로드",
            "6. KGC",
            "7. 업계",
            "8. 통계",
            "9. 메모",
        ]
        for lbl in expected_main:
            assert lbl in tab_labels, f"필수 탭 누락: {lbl} (실제: {tab_labels})"

        scope_radios = [r for r in at.radio if r.key == "tab5_db_scope"]
        assert len(scope_radios) == 1, "데이터 검색 라디오 메뉴가 있어야 함"
        assert "Open Dart 브리핑 · 예상 Q&A" in scope_radios[0].options, "Open Dart 브리핑 · 예상 Q&A가 데이터 검색에 있어야 함"

        upload_radios = [r for r in at.radio if r.key == "tab5_upload_mode"]
        assert len(upload_radios) == 1, "업로드 탭 라디오 메뉴가 있어야 함"
        assert list(upload_radios[0].options) == ["데이터 업로드", "코멘트 등록", "기사 스터디"]

        # 4) 상단 [관리자] 버튼 클릭 시 관리자 설정 패널로 정상 전환
        admin_btns = [b for b in at.button if b.key == "otr_header_admin_toggle"]
        assert len(admin_btns) == 1, "상단 헤더에 관리자 버튼이 있어야 함"
        admin_btns[0].click().run()
        assert not at.exception, f"관리자 패널 전환 예외 발생: {at.exception}"
        assert len(at.tabs) == 0, "관리자 패널 표시 시 업무 탭이 숨겨져야 함"

        # 5) 관리자 재인증 후 원클릭 크레딧 동기화(71440원) 및 전체 패널 렌더링 검증
        at.text_input[0].input("admin-pass-999")
        reauth_btns = [b for b in at.button if "관리자 권한 확인" in str(b.label)]
        assert len(reauth_btns) == 1, f"관리자 권한 확인 버튼이 있어야 함: {[b.label for b in at.button]}"
        reauth_btns[0].click().run()
        assert not at.exception, f"관리자 패널 잠금 해제 후 예외 발생: {at.exception}"

        oc_inputs = [n for n in at.number_input if "구글 사용 가능 크레딧 합계" in str(n.label)]
        assert len(oc_inputs) == 1, "구글 크레딧 합계 입력칸이 있어야 함"
        oc_inputs[0].set_value(71440)
        oc_btns = [b for b in at.button if "월 예산·하드캡·잔여액 한 번에 맞추기" in str(b.label)]
        assert len(oc_btns) == 1, "원클릭 크레딧 맞추기 버튼이 있어야 함"
        oc_btns[0].click().run()
        assert not at.exception, f"71440원 크레딧 동기화 후 예외 발생: {at.exception}"

    print("STREAMLIT APPTEST AUTH GATE, 6-TAB & HEADER PILL ADMIN SMOKE TEST PASSED!")


if __name__ == "__main__":
    main()
