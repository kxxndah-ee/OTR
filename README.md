# 🎙️ OTR (On The Record)

건설·종합기업 홍보팀(기본 대상: **코오롱글로벌 / 종목코드 `003070`**, 관리자 설정에서 변경 가능)이 **PC와 스마트폰 브라우저 어디서나** 접속해 공시·재무 팩트 기반 언론 코멘트를 작성하고, 기존 공식 답변을 누적·검색·재활용할 수 있는 **Streamlit Community Cloud** 배포용 보안 웹 앱입니다.

---

## 주요 기능 요약

1. **다층 보안 및 DB 유출 방지**
   - 미인증 상태에서는 사이드바·탭·DB 내용이 단 한 줄도 노출되지 않음(`st.stop()` 완전 차단)
   - 일반 팀원(`APP_PASSWORD`) vs 관리자(`ADMIN_PASSWORD`) 권한 분리 + 5회 오입력 시 60초 잠금 + 30분 무활동 자동 로그아웃
   - 답변 아카이브(질의·코멘트·메모), 홍보 가이드라인, 업로드 참고자료 원문을 **Fernet 암호화(Encryption at Rest)**하여 SQLite에 저장
   - 파라미터 바인딩(`?`) 전용 쿼리, 페이지당 최대 30건 제한, 프롬프트 인젝션 방어 규칙, `store=False` 적용, 보안 감사 로그(Audit Log)
2. **기존 답변 아카이브 & 중복 질의 사전 차단**
   - 코멘트 생성 전 AI를 호출하지 않고(토큰 0 소모) 기존 답변 아카이브에서 키워드가 겹치는 상위 3건을 먼저 카드로 제시
   - `[답변 아카이브]` 전용 탭에서 실시간 통합 검색, 상태/태그/성향/기간 필터, 원터치 복사, 인라인 수정, 상단 고정(Pin), 수동 Q&A 등록 지원
3. **월 \$10 Gemini 크레딧 한도 최적화 & \$9.50 하드캡**
   - 2단계 선별 조회: 1단계 Flash 모델(`gemini-3.5-flash-lite`) 질의 분석 → 2단계 SQLite 상위 공시 5건·핵심 재무·스니펫만 압축 → Pro 모델(`gemini-4-argon`) 5단 고정 포맷 작성
   - 단일 요청 30,000토큰 초과 시 실행 전 경고 및 컨텍스트 축소 모드 제공
   - 월 누적 추정 사용액이 **\$9.50에 도달하면 API 호출을 자동 차단**(관리자 비밀번호로만 한시 해제)
4. **PC·모바일 반응형 UI & 영구 데이터 동기화**
   - 스마트폰 화면 최적화 카드 UI 및 모바일·PC 원터치 클립보드 복사 버튼
   - GitHub Actions가 **평일 오전 8시 ~ 오후 6시(KST) 1시간 단위**로 Open DART 신규 공시 및 더벨·딜사이트 최신 헤드라인을 자동 증분 수집
   - `[공시·재무 DB]` 탭에서 사업보고서·단일판매공급계약체결 등 이슈 공시를 자동 태깅하고 **더벨·딜사이트 관점 이슈 브리핑 & 예상 Q&A** 작성·아카이브 저장 지원
   - `GITHUB_TOKEN` 설정 시 암호화된 아카이브·가이드라인 스냅샷(`vault/otr_vault.enc`)을 비공개 저장소에 자동 동기화(미설정 시 원클릭 `.enc` 백업/복원 지원)

---

## 비개발자용 단계별 배포 가이드

아래 순서를 그대로 따라 하시면 코딩 지식 없이도 15분 내에 팀 전용 OTR 웹 앱을 배포할 수 있습니다.

---

### 1단계. 필수 API 키 및 비밀번호 준비

1. **Open DART API 키 발급 (`DART_API_KEY`)**
   - [금융감독원 Open DART](https://opendart.fss.or.kr/) 접속 → 회원가입/로그인 → **인증키 신청/관리**에서 무료 API 키 발급
2. **Google Gemini API 키 발급 (`GEMINI_API_KEY`)**
   - [Google AI Studio](https://aistudio.google.com/apikey) 접속 → Google 계정 로그인 → **Create API key** 클릭 후 발급
   - *(권장)* Google Cloud Billing에서 월 예산 알림을 \$10로 추가 설정해 두면 이중으로 안전합니다.
3. **접속 비밀번호 2종 정하기**
   - `APP_PASSWORD`: 홍보팀원이 공통으로 사용할 비밀번호 (예: 영문·숫자·특수문자 조합 10자 이상)
   - `ADMIN_PASSWORD`: 팀장/관리자만 아는 강력한 비밀번호 (가이드라인 수정, 엑셀 내보내기, 모델·종목 변경, \$9.50 하드캡 해제에 사용)

---

### 2단계. Fernet 암호화 키 (`DB_ENCRYPTION_KEY`) 생성

> **보안 주의:** 온라인 키 생성 사이트를 절대 사용하지 마세요. 반드시 본인 PC에서 직접 생성하세요.

PC의 터미널(Windows PowerShell 또는 macOS 터미널)에서 아래 명령 중 하나를 실행합니다.

```bash
# Python과 cryptography가 설치되어 있다면:
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

만약 `No module named 'cryptography'` 오류가 나면 먼저 설치 후 실행하세요:

```bash
pip install cryptography
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

출력되는 `=`로 끝나는 44자 문자열(예: `gAAAAAB...`가 아닌 44자 랜덤 키)을 안전한 메모장(비밀번호 관리자)에 보관하세요.
> ⚠️ **중요:** 이 `DB_ENCRYPTION_KEY`를 분실하면 암호화된 아카이브와 `.enc` 백업 파일을 복호화할 수 없습니다. 반드시 관리자 비밀번호 보관함에 별도 백업해 두세요.

---

### 3단계. GitHub 비공개(Private) 저장소 생성 및 업로드

1. [GitHub](https://github.com)에 로그인한 뒤 우측 상단 **`+` → `New repository`**를 클릭합니다.
2. Repository name에 `otr-pr-desk` 등 원하는 이름을 입력합니다.
3. **Visibility를 반드시 `Private`(비공개)**으로 선택하고 **`Create repository`**를 클릭합니다.
4. 본 프로젝트 폴더(`otr/`)의 파일들을 해당 비공개 저장소에 업로드합니다.
   - **Git 사용 시:**
     ```bash
     cd otr
     git init
     git add .
     git commit -m "feat: initial OTR (On The Record) app"
     git branch -M main
     git remote add origin https://github.com/<본인아이디>/<저장소이름>.git
     git push -u origin main
     ```
   - **웹 업로드 시:** 저장소 화면에서 `uploading an existing file`을 눌러 전체 파일을 올리되, **`.env`, `.streamlit/secrets.toml`, `*.db`, `*.xlsx`, `*.enc` 파일은 절대 올리지 마세요.** (`.gitignore`가 Git CLI 업로드 시 자동 차단합니다.)

#### (권장) 아카이브 영구 동기화용 `GITHUB_TOKEN` 발급
Streamlit Community Cloud는 서버가 유휴 상태가 되면 재시작(초기화)됩니다. 저장한 답변 아카이브와 가이드라인이 초기화되지 않도록 비공개 저장소 자동 동기화 토큰을 발급하는 것을 권장합니다.

1. GitHub 우측 상단 프로필 → **Settings** → 좌측 하단 **Developer settings** → **Personal access tokens** → **Fine-grained tokens** → **Generate new token**
2. **Repository access:** `Only select repositories` → 방금 만든 비공개 저장소 선택
3. **Permissions → Repository permissions → Contents:** `Read and write` 선택
4. **Generate token** 클릭 후 생성된 토큰(`github_pat_...`) 복사

---

### 4단계. Streamlit Community Cloud (`*.streamlit.app`) 배포

1. [Streamlit Community Cloud](https://share.streamlit.io/)에 GitHub 계정으로 로그인합니다.
2. 우측 상단 **`Create app`** → **`Deploy a public app from GitHub`** (또는 **`Yup, I have an app`**) 클릭
   - 비공개 저장소 접근 권한 요청 시 GitHub 연동 승인
3. 배포 옵션 입력:
   - **Repository:** 방금 만든 `<본인아이디>/<저장소이름>`
   - **Branch:** `main`
   - **Main file path:** `app.py`
   - **App URL (선택):** 원하는 주소 지정 (예: `otr-pr-desk.streamlit.app`)
4. **아직 `Deploy!`를 누르기 전에** 아래 **`Advanced settings...`**를 클릭합니다.

---

### 5단계. Streamlit Cloud Secrets 입력

`Advanced settings...` 창의 **Secrets** 입력란(또는 이미 배포한 경우 앱 우측 하단 **`Manage app` → `⋮` → `Settings` → `Secrets`**)에 아래 내용을 붙여넣고 실제 값으로 바꾼 뒤 **`Save`** → **`Deploy!`**를 클릭합니다.

```toml
APP_PASSWORD = "팀원용_비밀번호"
ADMIN_PASSWORD = "관리자용_강력한_비밀번호"
DB_ENCRYPTION_KEY = "2단계에서_생성한_44자_Fernet_키"
DART_API_KEY = "금융감독원_OpenDART_API_키"
GEMINI_API_KEY = "Google_AI_Studio_Gemini_API_키"

# [권장] 아래 4줄을 입력하면 아카이브·가이드라인이 암호화되어 비공개 GitHub에 자동 영구 저장됩니다.
GITHUB_TOKEN = "3단계에서_발급한_Fine_grained_토큰"
GITHUB_REPO = "본인아이디/저장소이름"
GITHUB_BRANCH = "main"
GITHUB_VAULT_PATH = "vault/otr_vault.enc"
```

배포가 완료되면(`1~3분 소요`) 브라우저에 **OTR (On The Record)** 로그인 화면이 나타납니다.
최초 로그인 시 최근 2년 공시와 5개년 재무제표가 자동으로 구축(Auto-Bootstrap)됩니다.

---

### 6단계. 평일 오후 6시 10분(KST) 자동 공시 수집 활성화 (GitHub Actions)

GitHub 비공개 저장소 상단 메뉴에서 **`Settings` → 좌측 `Secrets and variables` → `Actions`**로 이동합니다.

1. **`Secrets` 탭 → `New repository secret`**으로 아래 2개를 등록합니다:
   - `DART_API_KEY`: 금융감독원 Open DART API 키
   - `GEMINI_API_KEY`: (선택) 신규 공시 AI 1줄 자동 요약을 원할 경우 입력
2. *(대상 기업을 코오롱글로벌 `003070`에서 다른 기업으로 바꾸고 싶다면)* **`Variables` 탭 → `New repository variable`**에 등록:
   - `OTR_STOCK_CODE`: 6자리 종목코드 (예: `003070`)
   - `OTR_COMPANY_NAME`: 기업명 (예: `코오롱글로벌`)
3. 저장소 상단 **`Actions`** 탭 → **`Daily Open DART Sync (OTR)`** → **`Run workflow`**로 첫 수동 테스트를 실행해 정상 완료(녹색 체크)를 확인하세요.
   - 이후 매주 월~금 오후 6시 10분(한국시간)에 신규 공시만 자동 증분 수집되어 공개 캐시(`data/dart_public_cache.json`)가 갱신됩니다. (`*.db` 파일과 암호화 아카이브는 절대 건드리지 않습니다.)

---

### 7단계. 모바일 스마트폰 홈 화면에 앱처럼 추가하기

별도의 앱스토어 설치 없이 스마트폰 홈 화면에 아이콘을 올려 원터치로 접속할 수 있습니다.

#### iPhone (Safari 기준)
1. iPhone에서 **Safari** 브라우저로 배포된 `https://<앱주소>.streamlit.app`에 접속합니다.
2. 화면 하단 중앙의 **공유 버튼(`□↑`)**을 누릅니다.
3. 메뉴를 아래로 내려 **`홈 화면에 추가`**를 선택합니다.
4. 이름을 **`OTR`**로 확인한 뒤 우측 상단 **`추가`**를 누르면 홈 화면에 아이콘이 생성됩니다.

#### Android (Chrome 기준)
1. Android 스마트폰에서 **Chrome** 브라우저로 배포된 `https://<앱주소>.streamlit.app`에 접속합니다.
2. 우측 상단 **더보기(`⋮`)** 메뉴를 누릅니다.
3. **`홈 화면에 추가`**(또는 **`앱 설치`**)를 선택하고 **`추가`**를 누르면 홈 화면에 아이콘이 생성됩니다.

---

## 로컬 PC에서 실행하기 (선택)

```bash
cd otr
python -m venv .venv
# Windows: .venv\Scripts\activate  /  macOS·Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# .env 파일을 열어 실제 키·비밀번호 입력
streamlit run app.py
```

---

## 운영 및 보안 팁

- **\$9.50 하드캡 잠금 발생 시:** 월 누적 추정 사용액이 \$9.50에 도달하면 초과 과금을 막기 위해 AI 생성이 자동 차단됩니다. 긴급 대응이 필요하면 **`[가이드라인·설정·보안]` → 관리자 비밀번호 재인증 → `하드캡 24시간 한시 해제`**를 사용하세요.
- **GitHub 자동 동기화 미사용 시 백업:** `[가이드라인·설정·보안]` 탭의 관리자 구역에서 **`암호화 백업 파일(.enc) 다운로드`**를 주기적으로 내려받아 보관하면 서버 재시작 시 그대로 복원할 수 있습니다.
- **타 AI 모델 교체(Claude·OpenAI):** `ai_provider.py`의 `BaseAIProvider` 인터페이스를 구현하고 `create_ai_provider()`에 연결하면 나머지 UI·보안·아카이브 코드는 수정 없이 그대로 재사용할 수 있습니다.
