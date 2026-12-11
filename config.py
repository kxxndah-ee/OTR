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
# - Flash: gemini-3.5-flash-lite ($0.30 / $2.50 per 1M tokens)
# - Pro: gemini-4-hydrogen ($1.50 / $7.50 per 1M tokens, 월 $10 크레딧 최적 균형)
DEFAULT_FLASH_MODEL = "gemini-3.5-flash-lite"
DEFAULT_PRO_MODEL = "gemini-4-hydrogen"
DEFAULT_AI_PROVIDER = "gemini"

# 기본 100만 토큰당 공식 단가 (USD) — 관리자 설정에서 변경 가능
DEFAULT_PRICING: dict[str, dict[str, float]] = {
    "flash": {"input_per_1m": 0.30, "output_per_1m": 2.50},
    "pro": {"input_per_1m": 1.50, "output_per_1m": 7.50},
}

# 예산 및 보안 정책 상수
MONTHLY_BUDGET_USD = 10.00
HARD_CAP_USD = 9.50
MAX_INPUT_TOKEN_WARNING = 30_000
MAX_PAGE_SIZE = 30
MAX_LOGIN_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 60
SESSION_TIMEOUT_MINUTES = 30

# 분류 선택지 (코멘트·아카이브 공통 동기화)
TONE_OPTIONS = ["부정", "중립", "긍정"]
ISSUE_TAGS = [
    "사건/사고/민원",
    "하이테크",
    "비주택",
    "주택",
    "수주",
    "실적 및 재무",
    "레저",
    "기타",
]
ARCHIVE_STATUSES = ["검토 초안", "팀 공식 확정"]

# 기본 작성 가이드 (관리자 페이지에서 직접 수정·암호화 관리 가능)
DEFAULT_GUIDE_COMMENT = (
    "1. 팩트 엄수 · 공정공시 · 최신 기재정정 우선:\n"
    "   - 제공된 공시·사업보고서 주석(Notes)·재무·아카이브·참고자료·사용자 첨부 자료에 없는 수치, 미확정 수주 금액, "
    "미공개 실적 전망·목표치, 진행 중인 협상·소송 결과는 절대 지어내지 말고 `[DB 내 근거 없음 - 내부 확인 필요]`로 명시한다.\n"
    "   - 동일 공시에 원공시와 `[기재정정]` 공시가 함께 있으면 반드시 최신 기재정정 수치·기간만 사용한다.\n"
    "   - 모든 수치 인용 시 기준 시점(예: 2026년 3분기 연결 기준)과 단위(조원·억원·%)를 정확히 표기하고, 표 단위(백만원·천원)를 착오 없이 환산한다.\n"
    "   - 발주처(예: 삼성전자 등)·관계기관의 미공개 일정이나 계약상 비밀유지 사항은 당사가 대신 확인·단정하지 않는다.\n"
    "2. 사업보고서 주석(Notes) 정밀 반영:\n"
    "   - PF 우발채무·지급보증·채무인수·책임준공·미청구공사·단기차입금·소송·특수관계자 거래 질의 시 "
    "주석의 세부 조건(약정 한도 vs 실제 대출 잔액, 브릿지론 vs 본PF 구분 등)을 정확히 구분해 설명한다.\n"
    "3. 사건·사고·민원·하자 대응 원칙:\n"
    "   - 안전사고·중대재해·하자·입주민 민원 질의 시 원인 조사 완료 전에 책임을 예단하거나 발뺌·책임 회피성 표현을 절대 쓰지 않는다.\n"
    "   - 피해자·입주민 안전과 신속한 현장 조치를 최우선으로 두고, 관계기관 조사 협조 및 재발방지 대책 중심의 진중하고 절제된 톤을 유지한다.\n"
    "4. 기사 성향별 톤 분기 및 프레임 가드레일:\n"
    "   - [부정] 감정적 반박을 배제하고 오해 지점을 객관적 공시 팩트와 리스크 통제 현황으로 차분히 보완한다.\n"
    "   - [중립] 기자가 맥락을 정확히 이해할 수 있도록 사실관계·수치·사업 배경을 명료하게 설명한다.\n"
    "   - [긍정] 확인된 성과·수주·기술 경쟁력과 중장기 성장 동력을 과장 없이 설득력 있게 부각한다.\n"
    "   - '탈주택', '주택 철수/축소' 등 오독 프레임을 차단하고 '균형 잡힌 포트폴리오 다각화' 기조를 유지한다.\n"
    "5. 3종 코멘트 역할 차별화:\n"
    "   - 기본형: 기자가 기사 본문에 바로 풀어쓸 수 있는 3~5문장 공식 설명(배경 -> 공시·주석 팩트 -> 대응 방향).\n"
    "   - 축약형: 단신·따옴표 직접 인용용 1~2문장(70~130자 내외), 문맥이 잘려도 오독되지 않는 완결문.\n"
    "   - 리스크 방어형: 부정·우려 기사 대응 시 객관적 팩트 보완 + 리스크 통제 체계 + 중장기 건전성을 차분히 제시한다."
)

DEFAULT_GUIDE_QA = (
    "1. 예상 질문 유형 다각화 (3~5문항 균형 구성):\n"
    "   - [사실·수치 확인형] 계약금액·증감률·원가율·기준 시점·정정 사유 등 공시·자료의 핵심 숫자를 검증하는 질문.\n"
    "   - [압박·비판 프레임 유도형] '탈주택 여부', '수익성 악화·미청구공사·부채비율 우려', '공기 지연·하자 논란' 등 날카로운 질문.\n"
    "   - [타사·업계 비교형] 네이버뉴스·4대 매체의 동종 건설사 사례와 비교해 당사의 차별점·리스크 대응을 묻는 질문.\n"
    "   - [향후 전망·가이던스 유도형] 추가 수주·연간 실적 전망·배당 등 미공개 정보를 캐묻는 질문(원칙적 선 긋기 대비).\n"
    "2. 답변 3단 구조 (온더레코드 기준):\n"
    "   - [1문장 결론·원칙] 질문의 핵심에 대해 오해 소지 없이 명확히 선을 긋거나 공식 입장을 먼저 제시한다.\n"
    "   - [2~3문장 공시·DB 팩트] 최신 기재정정 공시·재무·주석·첨부 자료에서 확인된 정확한 수치와 조건으로 뒷받침한다.\n"
    "   - [1문장 브리지(핵심 메시지)] 당사의 리스크 통제 체계, '균형 잡힌 포트폴리오 다각화', 수익성 중심 내실 경영으로 마무리한다.\n"
    "3. 주의사항(caution) 및 레드라인 명시:\n"
    "   - 온더레코드(직접 인용 가능)와 백그라운드(내부 확인 후 참고 설명) 경계를 구분하고, DB에 없는 수치는 반드시 `[DB 내 근거 없음 - 내부 확인 필요]`를 표기한다.\n"
    "   - 공정공시 위반(미공개 실적 가이던스), 개별 현장 마진율·원가율 공개, 발주처 비밀유지 위반, 진행 중 소송·사고 원인 예단은 절대 금지한다.\n"
    "   - 출력 텍스트에는 이모지·이모티콘을 절대 사용하지 않는다."
)

DEFAULT_GUIDE_PRESS_RELEASE = (
    "1. GEO(생성형 AI 검색 최적화) 기반 브랜드 지배력 강화 문장 원칙:\n"
    "   - [명확한 엔티티 결합] 대명사('동사', '해당 사업', '이 프로젝트') 대신 기업명('코오롱글로벌'), 브랜드명('하늘채' 등), "
    "사업영역(하이테크·수처리·풍력·인프라·주택), 프로젝트명, 구체적 수치, 기준 시점을 한 문장에 명확히 결합해 "
    "ChatGPT·Gemini·Perplexity·네이버 AI 브리핑 등 생성형 AI가 브랜드와 카테고리 전문성을 정확히 학습·인용하도록 작성한다.\n"
    "   - [AI 인용 최적화 단문(Quotable Fact Sentence)] 각 문단 첫 문장은 40~65자 내외의 완결된 정의형·수치형 팩트 문장으로 구성해 "
    "AI 검색 요약이 별도 편집 없이 그대로 발췌 인용할 수 있게 만든다.\n"
    "   - [구조화된 팩트 밀도] 본문 중간에 핵심 수치·사업 규모·기술 특장점 3~4개를 간결한 불릿(핵심 요약)으로 구조화해 "
    "기자와 AI 파서 모두가 핵심 근거를 즉시 추출할 수 있도록 한다.\n"
    "   - [권위·신뢰 신호(E-E-A-T)] 공시·재무 수치·우량 발주처·누적 수행 실적·기술 인증 등 검증 가능한 근거와 관계자 공식 인용문을 결합한다.\n"
    "2. 역피라미드 신문 기사체 구조 엄수 (문체: '~했다', '~밝혔다', '~계획이다', 1문장 40~60자 간결체):\n"
    "   - [1문단 리드문] 누가, 언제, 무엇을, 얼마 규모로, 어떤 전략적 의미인지 2~3문장으로 완결(핵심 수치 선배치).\n"
    "   - [2문단 팩트·수치 상세 + 핵심 요약 불릿] 공시·사업보고서 주석·재무 DB에 근거한 계약 조건·규모·비율·배경 제시.\n"
    "   - [3문단 산업·전략 의미] 시장 맥락 속 당사의 경쟁력과 '균형 잡힌 포트폴리오 다각화' 의미 연결.\n"
    "   - [4문단 공식 인용문] '코오롱글로벌 관계자는 \"...\"라고 말했다.' 형식의 자연스럽고 절제된 직접 인용 1~2문장.\n"
    "   - [5문단 향후 계획] 무리한 실적 약속을 피하고 실현 가능한 사업 추진 방향 제시.\n"
    "3. 유형별 필수 팩트 및 법적 가드레일:\n"
    "   - [분양·견본주택] 위치·규모(지하/지상·세대수·전용면적)·청약일정 확인 및 표시광고법 위반(미확정 교통호재·시세차익·프리미엄 단정) 금지.\n"
    "   - [수주·계약] 계약금액(부가세 별도 여부)·매출 대비 비율·발주처·공사기간·사업지 명시 및 발주처 사전 보도 협의 체크.\n"
    "   - [실적·IR] 연결/별도 기준 및 전년 동기 대비 증감률(`%` vs `%p`) 정확 구분.\n"
    "4. 과장·자화자찬 금지 및 공정공시 점검:\n"
    "   - 근거 없는 '최초·최고·압도적·혁신적·파격적·독보적' 광고성 수식어를 배제하고, DB에 없는 수치·일정은 `[DB 내 근거 없음 - 내부 확인 필요]`로 명시한다.\n"
    "   - 헤드라인 3종은 28~42자 내외로 [1번 스트레이트 팩트형 / 2번 수치·성과 강조형 / 3번 GEO 브랜드·산업 확장형]으로 차별화한다.\n"
    "   - 배포 전 체크리스트에 '공시 전 보도자료 선배포(공정공시 위반) 금지', 금지 표현('탈주택' 등), 수치·단위·기준 시점 확인을 필수 명시한다."
)

DEFAULT_GUIDE_PUSHBACK = (
    "1. 위기 유형별 안전가드 (역효과·물타기 원천 차단):\n"
    "   - 인명 사고·중대재해·대규모 소비자 피해·수사 또는 행정처분 진행 중인 사안은 긍정 홍보성 밀어내기가 "
    "'은폐·물타기' 여론 역풍을 부를 수 있으므로, 이 경우 긍정 성과 확산 대신 '객관적 팩트 설명·현장 조치·재발방지 대책' 중심으로 전환할 것을 반드시 경고·권고한다.\n"
    "2. 부정 기사 분석 기반 포털(네이버 뉴스 등) 검색 상위 노출 알고리즘:\n"
    "   - [중립 검색 키워드 추출 및 부정어 제거] 입력된 부정 기사 제목·본문에서 독자가 실제로 검색하는 중립 키워드"
    "(기업명 + 지역/사업/부문명)만 추출해 제목 앞쪽 15자 이내와 리드문 첫 문장에 자연스럽게 배치하고, "
    "부정 자극어(적자·부실·위기·사고·논란·급락 등)는 절대 반복하지 않는다.\n"
    "   - [유사 클러스터 분리] 부정 기사와 같은 묶음 기사로 분류되지 않도록 긍정·성과 중심의 대체 앵커 키워드"
    "(하이테크 수주, 비주택 확대, 포트폴리오 다각화, 선제적 유동성, 수익성 개선, 내실 경영)를 제목·부제·소제목에 구조화 배치한다.\n"
    "   - [포털 뉴스 품질·체류시간 최적화] 제목 26~38자 내외(기업명 + 구체적 숫자/성과 1개 포함), 본문 800~1,300자, "
    "명확한 3~4개 문단, 공시·사업보고서 주석 기반 구체적 수치와 관계자 직접 인용문을 포함해 정보 밀도와 신뢰도를 극대화한다.\n"
    "   - [다매체 중복 필터 회피 및 시차 배포] 어뷰징 패널티를 피할 수 있도록 헤드라인 3종과 각도별 핵심 팩트를 차별화하고, "
    "시차 배포(스트레이트 -> 현장/성과 기획 -> 산업 트렌드) 및 고유 시각자료(현장 사진·실적 표·인포그래픽) 첨부를 권장한다.\n"
    "3. 스트라이샌드 효과 차단 및 자료 성격별 구조 분기:\n"
    "   - 부정 기사 매체명이나 비판 문구를 감정적으로 재인용·공격하지 않는다.\n"
    "   - [긍정 성과 확산형] 부정 이슈를 직접 언급하지 않고 DB에서 확인된 긍정 팩트(수주·신사업·재무 개선·ESG)를 기획기사 톤으로 전면 배치.\n"
    "   - [팩트 중심 오해 해소형] [시장 우려] -> [공시·주석 기반 객관적 팩트] -> [당사 리스크 통제 현황]의 건조한 3단 논리로 오해 정정.\n"
    "   - [기자 백그라운드 브리핑 노트형] 기자 통화·미팅 시 오프더레코드 설명용 핵심 논리 3~4포인트 및 주의 표현 정리.\n"
    "4. 절대 팩트 준수:\n"
    "   - DB에 없는 수치는 절대 지어내지 말고 `[DB 내 근거 없음 - 내부 확인 필요]`로 명시한다."
)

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
        "- 부정·우려 기사 대응 시 감정적 반박을 지양하고, 객관적 수치·개선 추진 현황·리스크 통제 체계를 "
        "차분하게 설명\n"
        "- 단신 인용 문구는 오독 여지가 없도록 주어·시점·근거를 명확히 표기"
    ),
    "guide_comment": DEFAULT_GUIDE_COMMENT,
    "guide_qa": DEFAULT_GUIDE_QA,
    "guide_press_release": DEFAULT_GUIDE_PRESS_RELEASE,
    "guide_pushback": DEFAULT_GUIDE_PUSHBACK,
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
