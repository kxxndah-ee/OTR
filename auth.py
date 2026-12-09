"""
OTR (On The Record) 다층 인증·권한 분리 및 세션 보호 모듈.

- 미인증 상태에서 사이드바·탭·DB 내용이 한 줄도 렌더링되지 않도록 st.stop() 완전 차단
- hmac.compare_digest 검증 + 5회 연속 오입력 시 60초 잠금(쿨다운)
- 30분 무활동 시 자동 로그아웃 및 세션 메모리 초기화
- 일반 팀원(APP_PASSWORD) vs 관리자(ADMIN_PASSWORD) 권한 분리 + 관리자 민감 작업 재인증
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from config import (
    APP_NAME,
    APP_TAGLINE,
    LOGIN_LOCKOUT_SECONDS,
    MAX_LOGIN_ATTEMPTS,
    SESSION_TIMEOUT_MINUTES,
    RuntimeSecrets,
)
from database import OTRDatabase
from security import verify_secret

ADMIN_REAUTH_WINDOW_SECONDS = 15 * 60


@dataclass
class AuthDecision:
    authenticated: bool
    role: str  # "none" | "member" | "admin"
    locked: bool = False
    remaining_lockout_sec: int = 0
    attempts_used: int = 0
    message: str = ""


class LoginThrottleState:
    """실패 횟수 및 60초 잠금 상태 관리 (단위 테스트와 Streamlit 세션 공용)."""

    def __init__(self, max_attempts: int = MAX_LOGIN_ATTEMPTS, lockout_seconds: int = LOGIN_LOCKOUT_SECONDS):
        self.max_attempts = max_attempts
        self.lockout_seconds = lockout_seconds
        self.failed_attempts = 0
        self.lockout_until = 0.0

    def remaining_lockout(self, now: float | None = None) -> int:
        ts = time.time() if now is None else now
        if self.lockout_until > ts:
            return int(self.lockout_until - ts) + 1
        return 0

    def is_locked(self, now: float | None = None) -> bool:
        return self.remaining_lockout(now) > 0

    def record_failure(self, now: float | None = None) -> tuple[int, bool]:
        ts = time.time() if now is None else now
        self.failed_attempts += 1
        if self.failed_attempts >= self.max_attempts:
            self.lockout_until = ts + self.lockout_seconds
            return self.failed_attempts, True
        return self.failed_attempts, False

    def reset(self) -> None:
        self.failed_attempts = 0
        self.lockout_until = 0.0


def evaluate_login(
    password: str,
    secrets: RuntimeSecrets,
    throttle: LoginThrottleState,
    db: OTRDatabase | None = None,
    now: float | None = None,
) -> AuthDecision:
    """비밀번호 검증, 잠금 처리, 권한 판별 및 감사 로그 기록을 수행합니다."""
    ts = time.time() if now is None else now

    if throttle.is_locked(ts):
        rem = throttle.remaining_lockout(ts)
        if db:
            db.log_audit(
                event_type="LOGIN_BLOCKED",
                actor_role="anonymous",
                success=False,
                detail=f"60초 잠금 중 로그인 시도 (남은 시간: {rem}초)",
            )
        return AuthDecision(
            authenticated=False,
            role="none",
            locked=True,
            remaining_lockout_sec=rem,
            attempts_used=throttle.failed_attempts,
            message=f"비밀번호 5회 연속 오입력으로 잠금 상태입니다. {rem}초 후 다시 시도하세요.",
        )

    if verify_secret(password, secrets.admin_password):
        throttle.reset()
        if db:
            db.log_audit(
                event_type="LOGIN_SUCCESS",
                actor_role="admin",
                success=True,
                detail="관리자 비밀번호로 로그인 성공",
            )
        return AuthDecision(authenticated=True, role="admin", message="관리자 권한으로 로그인되었습니다.")

    if verify_secret(password, secrets.app_password):
        throttle.reset()
        if db:
            db.log_audit(
                event_type="LOGIN_SUCCESS",
                actor_role="member",
                success=True,
                detail="일반 팀원 비밀번호로 로그인 성공",
            )
        return AuthDecision(authenticated=True, role="member", message="팀원 권한으로 로그인되었습니다.")

    attempts, newly_locked = throttle.record_failure(ts)
    if db:
        db.log_audit(
            event_type="LOGIN_FAILURE",
            actor_role="anonymous",
            success=False,
            detail=f"비밀번호 오입력 ({attempts}/{throttle.max_attempts}회)"
            + (" — 60초 잠금 발동" if newly_locked else ""),
        )
    if newly_locked:
        return AuthDecision(
            authenticated=False,
            role="none",
            locked=True,
            remaining_lockout_sec=throttle.lockout_seconds,
            attempts_used=attempts,
            message=f"비밀번호를 {throttle.max_attempts}회 연속 잘못 입력하여 {throttle.lockout_seconds}초간 잠금됩니다.",
        )
    remaining_tries = throttle.max_attempts - attempts
    return AuthDecision(
        authenticated=False,
        role="none",
        locked=False,
        attempts_used=attempts,
        message=f"비밀번호가 올바르지 않습니다. (남은 시도 횟수: {remaining_tries}회)",
    )


def is_session_expired(last_activity_ts: float, now: float | None = None) -> bool:
    """30분 무활동 만료 여부를 검사합니다."""
    ts = time.time() if now is None else now
    return (ts - last_activity_ts) > (SESSION_TIMEOUT_MINUTES * 60)


# ----------------------------------------------------------------------
# Streamlit 전용 인증 게이트 및 관리자 재인증 UI
# ----------------------------------------------------------------------
_GLOBAL_THROTTLE = LoginThrottleState()


def clear_session_auth() -> None:
    """로그아웃 또는 세션 만료 시 민감 세션 메모리를 완전히 초기화합니다."""
    import streamlit as st

    for key in list(st.session_state.keys()):
        if key not in ("_otr_logout_notice",):
            del st.session_state[key]


def logout_user(db: OTRDatabase, reason: str = "사용자 수동 로그아웃") -> None:
    import streamlit as st

    role = st.session_state.get("auth_role", "member")
    db.log_audit(event_type="LOGOUT", actor_role=role, success=True, detail=reason)
    clear_session_auth()
    st.session_state["_otr_logout_notice"] = reason
    st.rerun()


def require_auth(db: OTRDatabase, secrets: RuntimeSecrets) -> str:
    """
    app.py 최상단에서 호출되는 필수 인증 게이트.
    미인증 상태에서는 사이드바·탭·DB 내용이 단 한 줄도 렌더링되지 않도록 st.stop()으로 차단합니다.
    인증 성공 시 현재 권한('member' 또는 'admin')을 반환합니다.
    """
    import streamlit as st

    missing = secrets.missing_required()
    if missing:
        st.markdown(
            "<style>[data-testid='stSidebar']{display:none!important;}</style>",
            unsafe_allow_html=True,
        )
        st.error(
            "필수 보안 환경변수(Secrets)가 설정되지 않아 앱을 시작할 수 없습니다.\n\n"
            f"누락된 항목: `{', '.join(missing)}`\n\n"
            "Streamlit Cloud의 **Settings → Secrets** 또는 로컬 `.env` 파일을 확인하세요."
        )
        st.stop()

    now = time.time()

    # 30분 무활동 세션 만료 검사
    if st.session_state.get("auth_authenticated"):
        last_act = float(st.session_state.get("auth_last_activity", now))
        if is_session_expired(last_act, now):
            role = st.session_state.get("auth_role", "member")
            db.log_audit(
                event_type="SESSION_TIMEOUT",
                actor_role=role,
                success=True,
                detail=f"{SESSION_TIMEOUT_MINUTES}분 무활동으로 자동 로그아웃",
            )
            clear_session_auth()
            st.session_state["_otr_logout_notice"] = (
                f"{SESSION_TIMEOUT_MINUTES}분 동안 활동이 없어 보안을 위해 자동 로그아웃되었습니다."
            )
        else:
            st.session_state["auth_last_activity"] = now
            return str(st.session_state.get("auth_role", "member"))

    # 미인증 상태: 사이드바 숨김 + 로그인 카드만 단독 렌더링 후 st.stop()
    st.markdown(
        """
        <style>
        [data-testid="stSidebar"], [data-testid="collapsedControl"] {
            display: none !important;
        }
        .otr-login-card {
            max-width: 440px;
            margin: 2.5rem auto 1rem auto;
            padding: 2rem 1.75rem 1.5rem 1.75rem;
            background: #FFFFFF;
            border: 1px solid #E2E8F0;
            border-radius: 16px;
            box-shadow: 0 10px 30px rgba(15, 23, 42, 0.08);
        }
        .otr-login-badge {
            display: inline-block;
            font-size: 0.72rem;
            font-weight: 700;
            letter-spacing: 0.08em;
            color: #1B4F72;
            background: #EBF5FB;
            padding: 0.25rem 0.65rem;
            border-radius: 999px;
            margin-bottom: 0.75rem;
        }
        .otr-login-title {
            font-size: 1.55rem;
            font-weight: 800;
            color: #0F172A;
            margin: 0 0 0.35rem 0;
        }
        .otr-login-sub {
            font-size: 0.9rem;
            color: #475569;
            margin: 0;
        }
        </style>
        <div class="otr-login-card">
            <div class="otr-login-badge">PR RISK &amp; FACT DESK</div>
            <div class="otr-login-title">"""
        + APP_NAME
        + """</div>
            <p class="otr-login-sub">"""
        + APP_TAGLINE
        + """</p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    notice = st.session_state.pop("_otr_logout_notice", None)
    if notice:
        st.info(notice)

    col_l, col_m, col_r = st.columns([0.5, 4, 0.5])
    with col_m:
        if _GLOBAL_THROTTLE.is_locked(now):
            rem = _GLOBAL_THROTTLE.remaining_lockout(now)
            st.error(f"보안 잠금 중입니다. {rem}초 후 다시 시도하세요.")
            if st.button("잠금 상태 새로고침", use_container_width=True):
                st.rerun()
            st.stop()

        with st.form("otr_login_form", clear_on_submit=True):
            pwd = st.text_input(
                "접속 비밀번호 (팀원 또는 관리자)",
                type="password",
                placeholder="비밀번호를 입력하세요",
            )
            submitted = st.form_submit_button("OTR 접속하기", type="primary", use_container_width=True)

        if submitted:
            decision = evaluate_login(pwd, secrets, _GLOBAL_THROTTLE, db=db, now=now)
            if decision.authenticated:
                st.session_state["auth_authenticated"] = True
                st.session_state["auth_role"] = decision.role
                st.session_state["auth_last_activity"] = time.time()
                # 최초 관리자 로그인 시에도 민감 작업은 명시적 재인증을 거치도록 admin_reauth_until은 별도 관리
                st.session_state["admin_reauth_until"] = 0.0
                st.rerun()
            else:
                st.error(decision.message)

        st.caption(
            "보안 정책: 5회 연속 오입력 시 60초 자동 잠금 · 30분 무활동 시 자동 로그아웃 · "
            "민감 아카이브/가이드라인 Fernet 암호화 보호"
        )

    st.stop()


def is_admin_reauthenticated() -> bool:
    """관리자 민감 기능(엑셀/백업 내보내기, 가이드라인 수정, 종목/모델 변경, 하드캡 해제, 감사로그) 재인증 여부."""
    import streamlit as st

    until = float(st.session_state.get("admin_reauth_until", 0.0))
    return time.time() < until


def render_admin_reauth_gate(
    db: OTRDatabase,
    secrets: RuntimeSecrets,
    *,
    purpose_label: str,
    key_prefix: str,
) -> bool:
    """
    관리자 전용 기능 진입 전 관리자 비밀번호 재인증 UI를 표시합니다.
    재인증이 유효하면 True, 아니면 False를 반환합니다.
    """
    import streamlit as st

    if is_admin_reauthenticated():
        rem_min = max(1, int((float(st.session_state["admin_reauth_until"]) - time.time()) // 60) + 1)
        col1, col2 = st.columns([3, 1])
        with col1:
            st.success(f"관리자 재인증 활성 상태 (남은 유효시간 약 {rem_min}분)")
        with col2:
            if st.button("관리자 잠금", key=f"{key_prefix}_relock", use_container_width=True):
                st.session_state["admin_reauth_until"] = 0.0
                st.rerun()
        return True

    st.warning(f"[관리자 인증 필요] **{purpose_label}** 기능은 **관리자 비밀번호 재인증** 후에만 사용할 수 있습니다.")
    with st.form(f"{key_prefix}_admin_reauth_form", clear_on_submit=True):
        admin_pwd = st.text_input(
            "관리자 비밀번호 재입력",
            type="password",
            key=f"{key_prefix}_admin_pwd_input",
        )
        ok = st.form_submit_button("관리자 권한 확인", type="primary", use_container_width=True)

    if ok:
        if _GLOBAL_THROTTLE.is_locked():
            st.error(f"보안 잠금 중입니다. {_GLOBAL_THROTTLE.remaining_lockout()}초 후 다시 시도하세요.")
            return False
        if verify_secret(admin_pwd, secrets.admin_password):
            _GLOBAL_THROTTLE.reset()
            st.session_state["admin_reauth_until"] = time.time() + ADMIN_REAUTH_WINDOW_SECONDS
            st.session_state["auth_role"] = "admin"
            db.log_audit(
                event_type="ADMIN_ELEVATION",
                actor_role="admin",
                success=True,
                detail=f"관리자 재인증 성공 ({purpose_label})",
            )
            st.rerun()
        else:
            attempts, locked = _GLOBAL_THROTTLE.record_failure()
            db.log_audit(
                event_type="ADMIN_ELEVATION_FAILED",
                actor_role=st.session_state.get("auth_role", "member"),
                success=False,
                detail=f"관리자 재인증 실패 ({purpose_label}, {attempts}/{_GLOBAL_THROTTLE.max_attempts}회)",
            )
            if locked:
                st.error(f"5회 연속 오입력으로 {_GLOBAL_THROTTLE.lockout_seconds}초간 잠금됩니다.")
            else:
                st.error("관리자 비밀번호가 일치하지 않습니다.")
    return False
