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

        # 3) 팀원 비밀번호 로그인 성공 → 6개 메인 업무 탭 정상 렌더링
        at.text_input[0].input("team-pass-123")
        at.button[0].click().run()
        assert not at.exception, f"로그인 후 예외 발생: {at.exception}"
        assert len(at.tabs) == 6, (
            f"6개 메인 탭이 렌더링되어야 함 (실제: {len(at.tabs)}, "
            f"errors={[e.value for e in at.error]}, auth={at.session_state.get('auth_authenticated')})"
        )

        # 4) 상단 [관리자] 버튼 클릭 시 관리자 설정 패널로 정상 전환
        admin_btns = [b for b in at.button if b.key == "otr_header_admin_toggle"]
        assert len(admin_btns) == 1, "상단 헤더에 관리자 버튼이 있어야 함"
        admin_btns[0].click().run()
        assert not at.exception, f"관리자 패널 전환 예외 발생: {at.exception}"
        assert len(at.tabs) == 0, "관리자 패널 표시 시 업무 탭이 숨겨져야 함"

    print("STREAMLIT APPTEST AUTH GATE, 6-TAB & HEADER PILL ADMIN SMOKE TEST PASSED!")


if __name__ == "__main__":
    main()
