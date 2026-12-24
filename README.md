# 🚂 Agent-Conductor

> **"기차의 차장(Conductor)은 승객의 안전하고 편안한 여정을 조율하고, 오케스트라의 지휘자(Conductor)는 수많은 악기의 호흡을 모아 완벽한 하모니를 만들어냅니다."**

**Agent-Conductor**는 철도 여정을 준비하는 모든 이를 위한 **지능형 철도 여정 오케스트레이터(Autonomous Rail Journey Orchestrator)**입니다.

반복되는 화면 새로고침과 일정 확인의 피로감에서 벗어나세요. 일상의 자연스러운 대화 한마디로 원하는 열차 일정과 최적의 좌석을 지능적으로 탐색하고 확보합니다. 백그라운드 분산 프로세스, 자연어 해석 AI, 적응형 서킷 브레이커가 조화롭게 맞물려, 당신이 오직 **'여정의 설렘'**에만 온전히 집중할 수 있도록 돕습니다.

> [!NOTE]
> 본 프로젝트는 대화형 AI 인터페이스와 분산 프로세스를 결합한 **개인 Agent 설계 및 아키텍처 연구 목적**으로만 공개·활용됩니다. 연구 및 학습 목적 외의 다른 용도로 사용하여 발생하는 모든 문제와 결과에 대해 일체의 책임을 지지 않으며, 모든 이용에 따른 책임은 사용자 본인에게 있습니다.

---

## ✨ 주요 기능

- **자연어 기반 여정 파싱**: 일상 문장("내일 저녁 부산 2명")이나 직관적인 인라인 메뉴를 통한 간편한 여정 등록
- **다양한 열차 및 좌석 지원**: 고속열차(Flagship) 및 일반열차(Entry/전체), 시간대 범위, 일반실·특실 우선순위 맞춤 설정
- **유연한 인원 구성**: 성인 1~9인, 연속 좌석 또는 1석씩 개별 좌석 확보 모드 지원
- **백그라운드 지능형 좌석 탐색**: 백그라운드 워커가 빈자리를 실시간으로 감지하고 즉시 확보
- **인플라이트(In-Flight) 자연어 여정 수정**: 탐색이 실행 중인 상태에서도 별도의 메뉴 조작 없이 채팅창에 일상 문장("시간대 19시로 바꿔줘", "2명으로 변경")으로 바로 말하면 실시간으로 조건을 갱신하고 새 세션으로 즉시 재시작
- **인증정보 관리** — 비밀번호 메시지 삭제를 요청하며 메시지 원문은 웹훅 로그에서 제외합니다. 세션 비밀번호는 Redis에 Fernet으로 암호화하고, 인증정보가 포함된 세션의 만료 시간은 저장할 때마다 최대 1시간으로 제한합니다. 작업 종료와 취소 시 현재 세션을 정리합니다. Redis 백업이나 과거 로그까지 삭제하는 기능은 없습니다.
- **결제 알림**은 결제 후 `결제완료`를 입력하면 종료됩니다. 단일 예약 알림 시간이 지나면 예약번호로 발권 여부를 확인합니다. 확인할 수 없으면 공식 앱에서 확인하도록 안내하며, 예약을 취소하거나 다시 탐색하지 않습니다.
- **적응형 트래픽 보호 및 응답 무결성**: 요청 간격 무작위 지터, 429 쿨다운, 차단 감지 서킷 브레이커, 정기 점검 모드 감지 및 비표준 인코딩(모지바케) 자동 UTF-8 복구 훅 내장
- **선택형 AI 오류 분석**: 예외 상황 발생 시 LLM을 통한 자동 상황 분석 및 자율 복구 정책 수립

---

## 🏛️ 시스템 아키텍처

```mermaid
flowchart LR
    User[여행자 / 사용자] --> Chat[대화형 메신저 인터페이스]
    Chat --> Ngrok[HTTPS 터널 / Webhook]
    Ngrok --> Core[Agent-Conductor 코어]
    Core <--> Storage[(Redis 세션·상태 저장소)]
    Core --> Worker[사용자별 독립 워커 프로세스]
    Worker --> RailAPI[철도 네트워크 시스템]
    Worker -. 선택 .-> AI[OmniRoute / LLM Gateway]
    Worker --> Chat
```

---

## 🚀 빠른 시작

### 1. 준비물

- Docker Engine & Docker Compose v2
- 메신저 API 토큰 (BotFather 발급)
- ngrok 인증 토큰 및 고정 도메인
- 철도 회원 계정
- (선택 사항) 로컬 OmniRoute 게이트웨이 또는 외부 LLM API 키 (기본 모드에서는 AI 없이도 100% 작동)

### 2. 환경 설정

```bash
git clone https://github.com/Skystar728/agent-conductor.git
cd agent-conductor
cp .env.example .env
```

`.env` 파일에서 기본 연동 정보를 설정합니다 (`NGROK_DOMAIN`은 `https://` 없이 입력):

```env
BOTTOKEN=your_messenger_token
TELEGRAM_WEBHOOK_SECRET=
ADMIN_PASSWORD=
FLASK_DEBUG=False
NGROK_AUTHTOKEN=your_ngrok_auth_token
NGROK_DOMAIN=your-domain.ngrok-free.app

# 접근을 허용할 휴대전화번호 (비워둘 시 전체 허용)
ALLOW_LIST=010-1234-5678

# AI 게이트웨이 설정 (기본값: none - AI 없이 결정론적 안전 모드로 동작)
AI_GATEWAY=none

# 표준 OpenAI SDK 호환 LLM 설정 (OpenAI, Ollama, vLLM, OmniRoute 등 모든 OpenAI 호환 엔드포인트 지원)
# AI_GATEWAY=openai (또는 omniroute)
# OPENAI_API_KEY=your_openai_or_gateway_key
# OPENAI_BASE_URL=https://api.openai.com/v1
# OPENAI_MODEL=gpt-4o-mini

# Redis 보안 설정 (선택: 지정 시 Redis 컨테이너 인증 활성화)
# REDIS_PASSWORD=your_secure_password
```

### 3. 컨테이너 실행

#### A. 코어 모드 (AI 없이 실행 - 권장)
별도의 AI 게이트웨이나 API 키 없이도 지능형 지터와 서킷 브레이커 기반으로 완벽하게 동작합니다.

```bash
docker compose up -d --build
```

#### B. 표준 OpenAI API / 외부 LLM 연동 모드
OpenAI 또는 OpenAI API 규격을 지원하는 서비스(Groq, Ollama, DeepSeek 등)를 직접 사용할 수 있습니다:
1. `.env`에 설정 추가:
   ```env
   AI_GATEWAY=openai
   OPENAI_API_KEY=sk-...
   OPENAI_BASE_URL=https://api.openai.com/v1
   OPENAI_MODEL=gpt-4o-mini
   ```
2. 컨테이너 실행:
   ```bash
   docker compose up -d --build
   ```

#### C. 로컬 OmniRoute AI 게이트웨이 연동 모드 (자체 호스팅)
내장된 OmniRoute 멀티 프로바이더 라우터를 컨테이너로 함께 기동하여 자체 LLM이나 무료 모델로 오류 분석 및 HITL(Human-In-The-Loop)을 사용하려면:

1. OmniRoute 환경 파일 준비:
   ```bash
   cp .env.omniroute.example .env.omniroute
   ```
2. 아래 명령어로 시크릿 키들을 생성하여 `.env.omniroute`에 입력합니다:
   ```bash
   openssl rand -base64 48  # JWT_SECRET
   openssl rand -hex 32     # API_KEY_SECRET
   openssl rand -hex 32     # STORAGE_ENCRYPTION_KEY
   openssl rand -base64 48  # OMNIROUTE_WS_BRIDGE_SECRET
   ```
3. `.env.omniroute`의 `INITIAL_PASSWORD`에 대시보드 관리자 비밀번호를 설정합니다.
4. `.env` 파일에서 `AI_GATEWAY=omniroute`로 변경합니다.
5. OmniRoute 프로파일을 포함하여 실행:
   ```bash
   docker compose --profile omniroute up -d --build
   ```
6. 웹 브라우저에서 `http://localhost:20128`에 접속하여 `admin`과 설정한 `INITIAL_PASSWORD`로 로그인합니다.
7. 대시보드에서 원하는 Upstream Provider(OpenAI, Anthropic, Google, Ollama 등)를 연결하고 활성화된 모델명을 `.env`의 `OPENAI_MODEL`에 지정합니다.

### 4. 인증 전환 및 운영 전 확인

1. 배포 전에 기존 탐색과 결제 대기가 끝났는지 확인하세요. 구버전 작업은 새 Redis 이벤트 형식을 사용할 수 없습니다.
2. `openssl rand -hex 32`로 별도의 값을 생성해 `.env`의 `TELEGRAM_WEBHOOK_SECRET`에 설정하세요. 영문·숫자·밑줄·하이픈 32~256자만 허용합니다. 설정하지 않으면 앱이 시작되지 않습니다. 관리자 인증을 사용하려면 열차 계정과 별개의 `ADMIN_PASSWORD`도 설정하세요.
3. [Telegram setWebhook](https://core.telegram.org/bots/api#setwebhook)으로 기존 HTTPS 주소의 `/telebot`에 동일한 `secret_token`을 등록하세요. 앱 교체와 등록을 같은 점검 시간에 진행하세요. 기존 업데이트를 삭제하지 마세요. 롤백 시 웹훅 설정도 이전 값으로 복원하세요.
4. Telegram 업데이트는 Redis에 ID를 48시간 기록해 한 번만 접수합니다. 인증 불일치는 403, ID 누락은 400, Redis 접수 실패는 503입니다. 이미 접수한 업데이트는 처리 도중 장애가 발생해도 자동으로 재실행하지 않습니다.

예약 결과는 공개 HTTP 경로를 통하지 않습니다. 내부 GET 콜백과 공개 결제 조회 경로는 제거했습니다. Redis에 저장한 암호화된 결과를 순서대로 처리하며 발송이 실패하면 최초 시도 포함 최대 6회까지 알림만 전송합니다. 최종 실패 건은 `undelivered:*`에 24시간 보관합니다. 발송 성공 직후 프로세스가 중단되면 알림이 중복 도착할 수 있습니다. 일별 처리 통계는 한국 날짜 기준 `operations:YYYYMMDD`에 14일간 보관합니다.

결제 버튼은 해당 대화와 예약·좌석 상태에만 유효합니다. 과거 버튼은 새 예약을 확인하지 않습니다. 현재 버튼은 `/status`에서 다시 받을 수 있습니다. 사용자 확인만으로 발권 완료가 되지 않습니다.

---

## 💬 조율 명령어 (Commands)

### 🗣️ 실행 중 실시간 자연어 수정 (In-Flight Modification)
여정 탐색이 백그라운드에서 실행 중일 때, 번거로운 메뉴 조작이나 `/edit` 명령 없이도 채팅창에 변경할 내용을 일상 대화로 입력하면 Conductor가 즉시 새로운 조건으로 탐색을 재시작합니다:
- *"시간대 19시로 바꿔줘"* ➔ 출발 시각 19:00으로 즉시 변경 및 재시작
- *"2명으로 변경해줘"* ➔ 탐색 인원 2명으로 즉시 변경 및 재시작
- *"내일로 날짜 변경"* ➔ 출발일을 내일 날짜로 갱신 및 재시작
- *"특실로 바꿔줘"* ➔ 좌석 옵션을 특실 우선으로 즉시 변경
- *"1석씩 따로 앉기로 변경"* ➔ 좌석 배치를 랜덤/개별 모드로 전환

### 여정 조율 명령

| 명령어 | 설명 |
|---|---|
| `/start` | 새로운 여정 조율 시작 (보안을 위해 계정 정보는 상시 재입력 요구) |
| `/status` | 현재 사용자의 여정 탐색 상태, 계정, 조건 실시간 확인 (메신저 공식 메뉴 등록) |
| `/cancel` | 진행 중인 대화 및 백그라운드 탐색 취소 (세션 및 인증 정보 즉시 파기) |
| `/edit` | 진행 중인 여정의 설정 필드별 수동 수정 메뉴 |
| `/seat 1` | 연속 좌석 확보 모드로 즉시 변경 |
| `/seat 2` | 1석씩 개별 좌석 확보 모드로 변경 |
| `/help` | 사용 안내 및 가이드 확인 |

*관리자 기능: 여정 시작 시 `"마스터로그인"`(또는 `"관리자로그인"`)을 입력하면 환경변수 계정으로 즉시 자동 로그인되며, 원격 관리자 명령(`/admin`, `/subscribe`, `/allusers`, `/cancelall`, `/broadcast`, `/flushredis`, `/debug_on`, `/debug_off`)은 관리자 인증 후 이용할 수 있습니다.*

---

## 🛡️ 안정성 및 트래픽 보호 체계

Agent-Conductor는 과도한 부하를 유발하지 않도록 다양한 보호 메커니즘을 내장하고 있습니다.

| 상황 | 지능형 대응 동작 |
|---|---|
| **정상 조회** | `3.5~5.5초` 범위의 무작위 지터(Jitter)를 적용하여 고정 주기로 인한 탐지 패턴을 완화합니다. *(패턴 완화 시도이며 원천 차단 방지를 보장하지는 않으므로 과도한 요청은 자제해야 합니다)* |
| **일시적 트래픽 혼잡 (429)** | `10초` 쿨다운 후 안전하게 재시도 |
| **대기열 응답 누락·오류·시간 초과** | 승인을 확인할 수 없으면 해당 작업을 중단합니다. |
| **접근 거부 (403 또는 -2000)** | 첫 거부에서 해당 작업 종료 및 사용자 알림. 자동 재로그인과 재탐색 없음 |
| **중복 예약 또는 예약 응답 유실** | 다음 열차 예약을 중단합니다. 공식 예약 내역과 발권 승차권을 확인하세요. 이미 확보한 좌석의 알림은 유지됩니다. |
| **결제 확인** | ‘결제완료’는 사용자 확인으로 기록됩니다. 발권 목록에서 예약번호가 일치해야 발권 확인으로 표시됩니다. ‘결제 중단’ 입력은 예약이나 알림을 취소하지 않습니다. |
| **정기 점검 시간** | `180~300초` 완만한 인터벌로 상태 점검 후 정상화 시 자동 재개 |

---

## ⚙️ 운영 및 트래픽 튜닝 환경변수

필요에 따라 `.env`에서 다음 변수들을 조절하여 운영 환경에 맞게 최적화할 수 있습니다:

| 환경변수 | 기본값 | 설명 |
|---|---:|---|
| `TRAIN_SEARCH_MIN_INTERVAL` | `3.5` | 최소 탐색 주기(초). 고정 주기 완화를 위한 지터 하한값 (구 `KORAIL_SEARCH_MIN_INTERVAL` 호환) |
| `TRAIN_SEARCH_MAX_INTERVAL` | `5.5` | 최대 탐색 주기(초). 지터 상한값 (구 `KORAIL_SEARCH_MAX_INTERVAL` 호환) |
| `RATE_LIMIT_COOLDOWN_SECONDS` | `10` | HTTP 429 또는 일시 트래픽 혼잡 응답 시 대기 시간(초) |
| `MAINTENANCE_CHECK_MIN_INTERVAL` | `180` | 서버 정기 점검 시 상태 프로브 최소 대기 주기(초) |
| `MAINTENANCE_CHECK_MAX_INTERVAL` | `300` | 서버 정기 점검 시 상태 프로브 최대 대기 주기(초) |
| `PAYMENT_REMINDER_INTERVAL` | `30` | 결제 리마인더 확인 및 알림 주기(초) |
| `REDIS_PASSWORD` | 빈 값 | Redis 인증 비밀번호 (설정 시 컨테이너에 `--requirepass` 적용) |
| `ENCRYPTION_KEY` | 빈 값 | `train_pw` 암호화용 사용자 정의 Fernet 키 (미설정 시 봇 토큰에서 파생) |

---

## 🧪 테스트 및 품질 검증

저장소 루트에서 아래 명령을 실행합니다. 테스트는 새 Redis와 전용 네트워크를 사용하고 `src`와 `tests`만 읽기 전용으로 연결합니다. 운영 컨테이너 안에서 테스트를 실행하지 마세요.

```sh
docker build -t agent-conductor:test .
TEST_IMAGE=agent-conductor:test sh tests/run_isolated.sh
```

GitHub Actions에서 PR과 main·master 푸시 시 동일한 격리 테스트를 실행합니다. 배포 작업은 기존 master 푸시 또는 수동 실행에 한정하며 테스트 통과 후에만 시작합니다.


---

## 📂 프로젝트 구조

```text
.
├── docker-compose.yml
├── Dockerfile
├── .env.example
├── .env.omniroute.example
├── src/
│   ├── app.py                  # 엔트리포인트 및 서비스 조율
│   ├── api/                    # Webhook 엔드포인트 및 콜백 라우팅
│   ├── config/                 # 환경 설정 및 파라미터 로더
│   ├── handlers/               # 대화 흐름 제어 및 상태 머신
│   ├── models/                 # 세션 및 여정 도메인 엔티티
│   ├── services/               # 철도 인터페이스, 좌석 탐색기, AI 서비스
│   ├── storage/                # Redis 기반 분산 저장소
│   ├── telegramBot/            # 백그라운드 탐색 워커 프로세스
│   └── utils/                  # 암호화(Fernet/AES), 로깅, 유효성 검증
└── tests/
    ├── unit/                   # 149개 단위 테스트 스위트
    ├── integration/            # 65개 통합 테스트 스위트
    └── e2e/                    # 7개 종단간 테스트 스위트
```

---

## 🤝 Credits

- 본 프로젝트는 [GeunSam2/korail_KTX_macro_telegrambot](https://github.com/GeunSam2/korail_KTX_macro_telegrambot)의 초기 구조를 기반으로 개발되었습니다.
- [carpedm20/korail2](https://github.com/carpedm20/korail2)
- [diegosouza/omniroute](https://github.com/diegosouza/omniroute)
- [redis/redis](https://github.com/redis/redis)
- [pallets/flask](https://github.com/pallets/flask)


## 결제 및 예약대기 알림

결제 알림은 예약별 결제 기한(한국 시각)을 사용하며 마지막 10분에 반복됩니다. 기한까지 기존 인증정보 보유 한도(`PAYMENT_TIMEOUT_MINUTES`, 기본 10분)보다 오래 남았다면 자동 발권 확인용 로그인 정보를 유지하지 않습니다. 기한이 누락되면 타이머를 추정하지 않습니다. `/status`에서 사용자 결제 확인과 실제 발권 확인을 구분합니다. 봇 재시작 후에는 알림 일정을 복원하지만 계정 정보를 보관하지 않아 발권 확인이 필요할 수 있습니다.

코레일+에서 직접 예약대기를 신청한 뒤 아래 명령으로 알림을 관리합니다. 시각은 한국 시각이며 예시 날짜를 실제 날짜로 바꿔 주세요.

- `/waitlist 20261227 0900 서울→부산 KTX` — 지정한 시각에 배정 여부를 확인하도록 한 번 알립니다.
- `/waitlist` — 등록 번호와 일정, 사용법을 표시합니다.
- `/waitlist assigned 1234abcd 20261227 1800` — 직접 확인한 배정 건의 결제 기한을 등록합니다. 기한 5분 전 또는 이미 5분 이내라면 즉시 알립니다.
- `/waitlist cancel 1234abcd` — 해당 알림만 삭제합니다. 실제 예약에는 영향을 주지 않습니다.

대화당 최대 10개를 등록할 수 있으며, 등록한 시각이 지나고 24시간 뒤 삭제됩니다. 코레일 서버에서 배정 여부를 자동 조회하지 않습니다.

## 코레일+ 연결과 출발·도착 알림

- `/korail`에서 공식 예매 사이트와 예약 내역을 열 수 있습니다. `NGROK_DOMAIN`에 HTTPS 공개 도메인이 설정되면 `/static/korail.html` 연결 페이지도 표시됩니다. 이 페이지는 계정이나 여정 정보를 받지 않습니다. Android 7.1.5 앱 리소스에서 확인한 예매·승차권 링크를 사용하며, 기기에서 앱이 열리지 않으면 공식 웹이나 앱스토어를 이용하세요.
- 봇 예약 결과의 **출발·도착 알림 설정**에서 알림을 켜세요. 출발·도착 시각이 모두 확인된 여정만 목록에 추가하며 기본은 꺼짐입니다. 여정 복사 버튼은 열차와 구간, 예정 시각만 복사합니다.
- 직접 등록하려면 `/trip 20261227 1830 2107 서울→부산 KTX 123`처럼 날짜와 출발·도착 시각, 이름을 입력하세요. 수동 등록은 기본적으로 출발과 도착 알림을 켭니다. 도착 시각이 더 이르면 다음 날로 계산합니다.
- `/trip`에서 일정을 눌러 출발만, 도착만, 모두, 중단 중 하나를 고르거나 일정을 삭제하세요. 대화당 최대 10개이며 예정 도착 시각에 자동 삭제됩니다. 알림은 실제 예약과 독립적이므로 승차권 변경·취소 시 직접 수정하세요.
- 한국 시각 기준 출발 전날 20시, 출발 60·30·10분 전과 도착 15·5분 전에 안내합니다. 출발 전이 되는 하차 알림과 이미 지나간 알림은 건너뜁니다. Redis에 저장해 재시작 후 남은 알림만 이어서 처리합니다. 실시간 지연은 반영하지 않습니다.
