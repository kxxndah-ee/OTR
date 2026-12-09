"""
OTR (On The Record) 설정 및 시크릿 로더.

클라우드(Streamlit Community Cloud)에서는 `st.secrets`를,
로컬 및 GitHub Actions 환경에서는 `.env` / 환경변수를 자동 로드합니다.
코드 내에 어떤 API 키나 비밀번호도 하드코딩하지 않습니다.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

# 로컬 개발 환경용 .env 자동 로드 (존재하지 않으면 무시)
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
ASSETS_DIR = BASE_DIR / "assets"
DB_PATH = Path(os.getenv("OTR_DB_PATH", str(DATA_DIR / "otr.db")))

load_dotenv(BASE_DIR / ".env", override=False)

# 앱 브랜딩 및 기본 정책 상수
APP_NAME = "OTR (On The Record)"
APP_SHORT_NAME = "OTR"
APP_TAGLINE = "팩트 기반 언론 코멘트 작성 · 공식 답변 아카이브"

DEFAULT_COMPANY_NAME = "코오롱글로벌"
DEFAULT_STOCK_CODE = "003070"

# 최신 Google GenAI SDK 기본 모델 (관리자 설정에서 변경 가능)
DEFAULT_FLASH_MODEL = "gemini-3.5-flash-lite"
DEFAULT_PRO_MODEL = "gemini-4-argon"
DEFAULT_AI_PROVIDER = "gemini"

# 기본 100만 토큰당 단가 (USD) — 관리자 설정에서 변경 가능
DEFAULT_PRICING: dict[str, dict[str, float]] = {
    "flash": {"input_per_1m": 0.10, "output_per_1m": 0.40},
    "pro": {"input_per_1m": 1.25, "output_per_1m": 5.00},
}

# 예산 및 보안 정책 상수
MONTHLY_BUDGET_USD = 10.00
HARD_CAP_USD = 9.50
MAX_INPUT_TOKEN_WARNING = 30_000
MAX_PAGE_SIZE = 30
MAX_LOGIN_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 60
SESSION_TIMEOUT_MINUTES = 30

# 분류 선택지
TONE_OPTIONS = ["중립", "우호", "비판·우려"]
ISSUE_TAGS = [
    "주택",
    "하이테크·비주택",
    "실적·재무",
    "수주",
    "리스크·이슈",
    "기타",
]
ARCHIVE_STATUSES = ["검토 초안", "팀 공식 확정"]

# 기본 홍보 가이드라인 (최초 실행 시 DB에 암호화 저장)
DEFAULT_GUIDELINES = {
    "forbidden_expressions": (
        "- '탈주택', '주택사업 철수/축소' 등 기존 핵심 사업 포기로 오독될 수 있는 표현\n"
        "- 공시되지 않은 예상 매출·영업이익·수주 목표 수치의 임의 추정 또는 단정\n"
        "- 경쟁사 비교 비방, 미확정 소송·분쟁·PF 사업장 관련 예단성 표현\n"
        "- '무조건', '완벽히', '전혀 문제없다' 등 과도한 단정 표현"
    ),
    "core_messages": (
        "- 기존 주택 사업의 선별적 수주·리스크 관리와 비주택·하이테크·인프라 영역 확대를 통한 "
        "'균형 잡힌 포트폴리오 다각화' 기조 유지\n"
        "- 공시된 팩트와 재무 수치를 근거로 투명하고 절제된 공식 입장 전달\n"
        "- 시장 변동성에 대비한 선제적 유동성·원가 관리 및 수익성 중심 내실 경영 강조"
    ),
    "response_stance": (
        "- 확인되지 않은 시장 루머·미확정 계약은 '공시 및 공식 확인된 사항 외 구체적 언급이 어렵다'는 "
        "원칙적 톤 유지\n"
        "- 비판·우려 기사 대응 시 감정적 반박을 지양하고, 객관적 수치·개선 추진 현황·리스크 통제 체계를 "
        "차분하게 설명\n"
        "- 단신 인용 문구는 오독 여지가 없도록 주어·시점·근거를 명확히 표기"
    ),
}


def get_secret(key: str, default: Optional[str] = None) -> Optional[str]:
    """Streamlit secrets 우선, 이후 OS 환경변수(.env 포함)에서 시크릿을 안전하게 조회합니다."""
    try:
        import streamlit as st

        # st.secrets 접근 시 secrets.toml이 없으면 예외가 발생할 수 있으므로 안전하게 처리
        if key in st.secrets:
            val = st.secrets[key]
            if val is not None and str(val).strip() != "":
                return str(val).strip()
    except Exception:
        pass

    env_val = os.getenv(key)
    if env_val is not None and env_val.strip() != "":
        return env_val.strip()
    return default


@dataclass(frozen=True)
class RuntimeSecrets:
    app_password: Optional[str]
    admin_password: Optional[str]
    db_encryption_key: Optional[str]
    dart_api_key: Optional[str]
    gemini_api_key: Optional[str]
    github_token: Optional[str]
    github_repo: Optional[str]
    github_branch: str
    github_vault_path: str

    @property
    def has_github_sync(self) -> bool:
        return bool(self.github_token and self.github_repo)

    def missing_required(self) -> list[str]:
        required_map = {
            "APP_PASSWORD": self.app_password,
            "ADMIN_PASSWORD": self.admin_password,
            "DB_ENCRYPTION_KEY": self.db_encryption_key,
        }
        return [k for k, v in required_map.items() if not v]


def load_secrets() -> RuntimeSecrets:
    """실행 시점의 모든 시크릿을 로드합니다."""
    return RuntimeSecrets(
        app_password=get_secret("APP_PASSWORD"),
        admin_password=get_secret("ADMIN_PASSWORD"),
        db_encryption_key=get_secret("DB_ENCRYPTION_KEY"),
        dart_api_key=get_secret("DART_API_KEY"),
        gemini_api_key=get_secret("GEMINI_API_KEY"),
        github_token=get_secret("GITHUB_TOKEN"),
        github_repo=get_secret("GITHUB_REPO"),
        github_branch=get_secret("GITHUB_BRANCH", "main") or "main",
        github_vault_path=get_secret("GITHUB_VAULT_PATH", "vault/otr_vault.enc")
        or "vault/otr_vault.enc",
    )
