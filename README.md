# My K Clinic: KAT AI 에이전트 MVP

외국인 환자가 한국에서 피부과 시술을 찾고 예약할 수 있게 돕는 AI 컨시어지의 테스트 버전입니다.
Claude 에이전트가 대화에 맞춰 툴을 골라 병원을 찾고, 파트너 병원은 자체 예약 시스템으로, 비파트너 병원은 KAT Cloud AI 전화·문자로 문의·예약합니다.

> 병원명, 가격, 의료진, 전화번호는 모두 샘플입니다. 병원 데이터는 HIRA 공개 데이터 10건을 가명 처리했고, 전화번호는 `02-0000-0000` 입니다.

## 구성

| 경로 | 역할 |
|---|---|
| `mvp/web.py`, `mvp/web/` | 웹 테스트 콘솔 (환자 채팅 화면 `/`, 병원 관리자 대시보드 `/admin`) |
| `mvp/agent.py` | 에이전트 대화 루프, 시스템 지시문, 터미널용 CLI |
| `mvp/agent_tools.py` | 에이전트 툴 31개 (정의와 구현) |
| `mvp/agent_data.py`, `data/hira_sample10.csv`, `mvp/seed_mysql.py` | 샘플 병원·시술 데이터와 MySQL 적재 |
| `mvp/partner.py` | 파트너 병원 예약 시스템 (예약, 예약 가능 시간, 병원 정보, 예약 후 안내) |
| `mvp/mission.py` | 맡긴 예약: 한 번 승인하면 문자 → AI 전화 → 다음 병원으로 이어 가며 확정까지 진행. 화면을 닫아도 진행됨 |
| `mvp/images.py` | 병원 이미지. 파트너는 직접 올린 사진, 그 밖에는 OG 태그·카카오 이미지 검색·브라우저 캡처(24시간 뒤 삭제) 중 상황에 맞는 것 |
| `mvp/followup.py` | 방문 전 리마인더, 시술 후 경과 확인 |
| `mvp/sms.py` | 비파트너 병원과 문자 주고받기 (KAT 채팅방 API, 웹훅 수신, 영업시간 예약 발송) |
| `mvp/schedule.py` | 연락 시각 계산 (요일별 영업시간, 점심시간, 공휴일) |
| `mvp/hours.py` | 병원 영업시간 웹 조사 (환자 정보와 분리된 별도 Claude 호출) |
| `mvp/browser.py` | 자바스크립트로 그리는 페이지와 이미지 시간표를 Edge·Chrome(화면 없음)으로 열어 글자와 화면 캡처를 얻음 |
| `mvp/quotes.py` | 병원이 말한 가격 저장·만료, 시술별 질문표와 완료 판정 (지금은 울쎄라만) |
| `mvp/prices.py` | 병원 홈페이지의 가격 조사 (이벤트 페이지, 수가표 이미지. 지금은 울쎄라만) |
| `mvp/details.py` | 병원 상세 정보 조사 (오시는 길, 주차, 의료진, 예약·상담 링크, 통역·마취·결제)와 빈칸 |
| `mvp/registry.py` | 공공데이터 병원 명단 불러오기 (이상값 정리, 유치기관 명단·전문의 수) |
| `mvp/resolve.py`, `mvp/places.py` | 병원 정보가 확인될 때까지 다음 방법으로 넘어가는 과제 처리 (홈페이지 → 주소 변형 → 지도 서비스 → AI 검색 → 병원에 문자) |
| `mvp/verify.py` | 공공데이터를 병원 홈페이지·통화와 대조해 확인·수정하고 기록을 쌓음 (브라우저만 사용, 무료) |
| `mvp/homepage.py` | 홈페이지가 없는 병원의 공식 홈페이지를 웹에서 찾아 저장 (주소·이름·전화 대조, 병원 직접 운영 사이트인지 재확인) |
| `mvp/progress.py` | 환자 화면의 진행 로그 (툴과 홈페이지 조사가 지금 하는 일을 한 줄씩, 한국어·영어) |
| `mvp/assistant.py` | 회원별 대화 저장(암호화)과 비서의 기억 |
| `mvp/users.py` | 회원가입, 회원 정보 |
| `mvp/server.py`, `mvp/worker.py` | AI 전화 발신 작업자, KAT 웹훅 수신 |
| `mvp/prompt.py`, `mvp/speech.py`, `mvp/kat.py` | 통화 지시문 조립, 한국어 발음 변환, KAT 공용 함수 |
| `mvp/db.py`, `mvp/hospitals.py`, `docs/schema_mysql.sql` | MySQL 저장소, 병원 조회, 스키마 |
| `call.py` | 단독 AI 전화 PoC 스크립트 |

## 동작 흐름

```
환자 (웹 콘솔 채팅)
   │ 말하기
   ▼
Claude 에이전트 ── 툴 선택 ──┬─ 파트너 병원: 예약 요청 → 병원 관리자(/admin)가 확정·제안·거절
                            ├─ 비파트너 병원: AI 전화 (사용자 승인 → 발신 대기열 → mvp.server 가 KAT 로 발신)
                            └─ 비파트너 병원: 문자 (사용자 확인 → KAT 번호로 발송)
                                     │
   병원 응답 / 통화 결과 / 병원 문자(웹훅) / 리마인더 시각 도래
                                     ▼
                          agent_events (알림 대기열)
                                     ▼
                 에이전트가 먼저 말을 걸어 정리·안내 (로그인한 회원 것만)
```

1. **찾기:** 지역·시술·통역 언어로 병원을 찾고, 가격·의료진·위치(지도)·시술 정보를 안내합니다.
2. **예약 (파트너 병원):** 예약 가능 시간을 보고 사전 질문에 답을 받아 예약을 요청합니다. 병원이 관리자 화면에서 확정하면 에이전트가 병원이 등록한 "예약 후 안내"를 전합니다.
3. **문의·예약 (비파트너 병원):** 전화나 문자 중 상황에 맞게 고릅니다(급하면 전화, 간단하거나 영업시간 밖이면 문자). 전화는 영업시간을 보고 걸 시각을 정하고, 통화 기록을 읽어 결과(확정, 불가, 확인 필요)를 기록합니다. 확정 뒤 병원에 시술 전 안내를 문자로 요청할 수 있고, 병원 답장은 정리해서 알립니다.
   - **영업시간을 모르면** 병원 홈페이지 등을 찾아 출처·근거 문구와 함께 저장합니다. 출처끼리 다르면 겹치는 시간만 씁니다. 끝내 모르면 전화하지 않고 평일 낮에 문자로 묻습니다.
   - **영업시간이 아니면** 전화는 에이전트가 정한 시각에, 문자는 다음 영업시간에 나갑니다. 점심시간과 공휴일을 피합니다.
   - **받지 않으면** 다른 시간대에 한 번 더 걸고, 그래도 안 받으면 전화 승인 때 함께 확인한 문자로 문의합니다. 거절한 병원에는 문자를 보내지 않습니다.
4. **먼저 말 걸기:** 병원 확정·제안·거절, 통화 결과, 병원 문자 도착, 방문 전날 19시·당일 2시간 전 리마인더, 시술 다음 날·3일째 경과 확인 때 에이전트가 먼저 안내합니다.
5. **가격 기억과 완료 판정 (울쎄라):** 총액, 샷 수, 부가세, 추가 비용이 모두 차야 끝난 것으로 봅니다. 병원에 묻기 전에 홈페이지 가격부터 찾습니다. 병원이 말했거나 홈페이지에 적은 값만 저장하고, 빈칸이 있으면 환자 확인 뒤 한 번만 더 묻습니다. 저장한 가격은 다음 환자에게 확인일과 함께 안내합니다.
6. **안전:** 예약·변경·취소·전화·문자는 사용자 확인 뒤에만 합니다. 위험 신호(심한 통증, 출혈, 고열 등)를 들으면 다른 답보다 먼저 응급 안내를 합니다.

## 툴 목록 (25개)

| 구분 | 툴 | 하는 일 |
|---|---|---|
| 찾기·정보 | `search_hospitals` | 이름·지역·시술·통역 언어로 병원 찾기 |
| | `get_hospital_profile` | 파트너 병원이 등록한 가격·의료진·준비물·취소 정책·사전 질문, 비파트너 병원은 이미 확인해 둔 가격 |
| | `get_hospital_details` | 비파트너 병원의 상세 정보와 아직 모르는 것, 없으면 홈페이지에서 조사 |
| | `show_hospital_map` | 대화창에 카카오맵 지도 카드 띄우기 |
| | `get_procedure_card` | 시술 일반 정보·회복 기간·주의사항 |
| | `plan_itinerary` | 체류 기간과 회복 기간을 고려한 일정 계산 |
| 파트너 예약 | `get_slots` | 날짜별 예약 가능 시간 |
| | `request_booking` | 예약 요청 (사전 질문, 민감정보 동의 확인) |
| | `change_or_cancel` | 예약 변경·취소 |
| | `join_waitlist` | 빈자리 대기 등록 |
| | `notify_hospital` | 방문 당일 지각·도착 알림 |
| | `get_visit_guide` | 병원이 등록한 예약 후 안내 (확정 직후, 전날, 당일, 다음 날, 3일째) |
| 비파트너 문의 | `place_inquiry_call` | AI 전화 문의·예약 요청 (사용자 승인, 발신 시각 예약 가능) |
| | `send_inquiry_sms` | 문자로 문의·예약 요청 (사용자 확인) |
| | `record_call_outcome` | 통화 기록·문자 답장을 읽고 결과 기록 |
| | `send_hospital_message` | 문의한 병원에 추가 문자 (시술 전 안내 요청 등) |
| | `get_hospital_messages` | 병원과 주고받은 문자 기록 |
| | `check_hospital_hours` | 영업시간 확인, 모르거나 오래됐으면 웹에서 조사 |
| | `record_hospital_hours` | 병원이 문자·통화로 알려 준 영업시간 저장 |
| | `check_hospital_prices` | 저장된 울쎄라 가격 확인, 없으면 병원 홈페이지에서 조사 |
| | `record_hospital_fact` | 병원이 문자·통화로 답한 주차·통역·마취·결제 등 저장 |
| | `record_price_quote` | 병원이 문자·통화로 말한 울쎄라 가격 저장, 빈칸 확인 |
| 개인 비서 | `remember`, `forget` | 회원의 취향·계획·관심을 기억하고 지움 (건강 정보는 따로 동의한 경우만) |
| | `recall_past_chat` | 그 회원의 지난 대화에서 찾기 |
| 공통 | `list_my_bookings` | 로그인한 회원의 예약·문의·대기 목록 |
| | `get_request_status` | 예약(P-)·문의(C-) 상태와 통화 기록 |
| | `escalate_red_flag` | 위험 신호 시 119·병원 연락처 안내 |

예약과 문의를 읽거나 바꾸는 툴은 로그인한 회원 본인 것만 다룹니다.

## 실행 방법

### 1. 설치

```bash
pip install -r requirements.txt
cp .env.example .env    # 값 채우기 (.env 는 커밋·공유하지 마세요)
mysqlsh --sql -u <사용자> -D ai-call -f docs/schema_mysql.sql   # 테이블 생성 (있던 테이블은 지우고 새로 만듦)
python -m mvp.seed_mysql                                        # 샘플 병원·시술·파트너 정보 적재
python -m mvp.crypto newkey                                     # 나온 값을 .env 의 MVP_DATA_KEY 에
```

이미 쓰던 DB 라면 `schema_mysql.sql` 을 다시 실행하지 말고(데이터가 지워짐) 아래 중 아직 실행하지 않은 파일만 순서대로 한 번씩 실행합니다.

```bash
mysqlsh --sql -u <사용자> -D ai-call -f docs/migrations/2026-12-23_contact_hours.sql
mysqlsh --sql -u <사용자> -D ai-call -f docs/migrations/2026-12-23_price_quotes.sql
mysqlsh --sql -u <사용자> -D ai-call -f docs/migrations/2026-12-23_web_prices.sql
mysqlsh --sql -u <사용자> -D ai-call -f docs/migrations/2026-12-23_hospital_facts.sql
mysqlsh --sql -u <사용자> -D ai-call -f docs/migrations/2026-12-23_personal_assistant.sql
```

저장소는 MySQL 8.0 입니다 (`.env` 의 `MYSQL_*`, `MVP_DB=mysql:ai-call`). 테스트(`python -m unittest discover -s tests -t .`)는 별도 스키마 `ai-call_test` 를 만들어 씁니다.

Claude API 인증은 `ant auth login` 또는 `.env` 의 `ANTHROPIC_API_KEY` 로 합니다.

### 2. 웹 테스트 콘솔 (기본)

```bash
python -m mvp.web
```

- http://localhost:5173 : 환자 화면. 가입(샘플 채우기 가능) 후 채팅합니다. 오른쪽에 툴 호출 기록, 내 예약, 환자 프로필이 있습니다.
  답은 안내 멘트 → 진행 로그 → 답변(과 카드) → 추가 질문 순서로 나뉘어 나옵니다. 툴 이름, 인자, 판단 요약은 오른쪽 툴 기록에만 나옵니다.
- http://localhost:5173/admin : 파트너 병원 관리자 대시보드 (예약 요청 처리, 예약 가능 시간, 병원 정보·예약 후 안내 등록). 처음 들어가면 로그인 화면이 뜨고, **회원가입**에서 병원을 고르고 이메일·비밀번호로 관리자 계정을 만듭니다. 로그인하면 자기 병원만 보입니다.
- "내 예약" 탭의 **테스트 시계**(+3시간, +1일)로 리마인더와 경과 확인을 바로 볼 수 있고, **병원 문자 도착 흉내**로 병원 답장을 시험할 수 있습니다.
- 내 PC(127.0.0.1)에서만 열립니다. 전화는 대기열에만 들어갑니다. 문자는 `SMS_MODE` 가 `kat` 이면 허용 번호로 **실제 발송**되므로, 모의로 시험하려면 `$env:SMS_MODE="mock"` 을 먼저 실행합니다.

### 3. 실제 전화·문자 (선택)

```bash
python -m mvp.server                                  # 발신 작업자 + 웹훅 수신 (포트 8080)
cloudflared tunnel --url http://localhost:8080        # 웹훅용 외부 주소 열기
```

1. 터널이 출력한 `https://….trycloudflare.com/webhooks/kat` 를 KAT 그룹 웹훅으로 등록합니다 (`AI_OUTBOUND`, `MESSAGE_RECEIVED`).
2. 웹훅 서명 비밀값을 `.env` 의 `KAT_WEBHOOK_SECRET` 에 넣고 서버를 다시 시작합니다.
3. 문자를 실제로 보내려면 `SMS_MODE=kat`, `KAT_SMS_CHANNEL_ID` 를 설정합니다.
4. 웹 콘솔과 MVP 서버는 같은 MySQL 스키마(`MVP_DB`)를 쓰므로 둘 다 켜 둡니다.

Quick Tunnel 주소는 실행할 때마다 바뀌므로 다시 켜면 웹훅도 다시 등록해야 합니다.

### 4. 기타

```bash
python -m mvp.agent      # 터미널에서 에이전트와 대화 (승인은 y/N)
python call.py           # 단독 AI 전화 PoC
python -m mvp.hours 305           # 그 병원의 영업시간을 웹에서 조사 (유료: 검색 요금 + 토큰)
python -m mvp.registry data/HIRA_피부과_1477_공식데이터.csv --apply  # 공공데이터 병원 명단 넣기·갱신 (무료. --apply 를 빼면 보기만)
python -m mvp.resolve --status     # 확인 과제가 어디까지 됐고 무엇을 기다리는지. --next 20 진행, --asks 문안 보기, --send <번호> 승인 후 발송
python -m mvp.verify --next 20     # 공공데이터를 홈페이지와 대조해 확인·수정 (무료). --status 로 진행 상황
python -m mvp.homepage --missing 20  # 홈페이지가 없는 비파트너 병원을 최대 20곳 찾고, 찾으면 진료시간·상세 정보까지 조사 (유료)
python -m mvp.hours --missing 20  # 영업시간을 모르는 비파트너 병원을 최대 20곳 조사
```

## 환경 변수

| 변수 | 설명 |
|---|---|
| `KATCLOUD_API_KEY`, `KAT_GROUP_ID`, `KAT_AGENT_ID`, `KAT_CALLER_CHANNEL_ID` | KAT Cloud 계정·AI 상담원·발신 채널 |
| `ALLOWED_TEST_NUMBERS` | 테스트 모드에서 전화·문자를 보낼 수 있는 번호 (쉼표 구분) |
| `LIVE_CALLS` | `1` 이면 허용 번호 제한 없이 실제 발신. 비우면 테스트 모드 |
| `KAT_WEBHOOK_SECRET`, `MVP_API_TOKEN` | 웹훅 서명 검증, MVP API 토큰 |
| `SMS_MODE`, `KAT_SMS_CHANNEL_ID` | `kat` 이면 실제 문자 발송, 비우면 모의 발송 / 문자 채널 |
| `ANTHROPIC_API_KEY`, `AGENT_MODEL`, `AGENT_EFFORT` | Claude 인증, 모델(`claude-haiku-5-5` 권장: 반복 테스트), 추론 깊이 |
| `HOURS_MODEL` | 영업시간·홈페이지 가격 조사에 쓸 모델 (비우면 `AGENT_MODEL`) |
| `KAKAO_REST_KEY`, `NAVER_API_KEY_ID`, `NAVER_API_KEY` | (선택) 지도 서비스 장소 검색으로 병원 정보 대조 |
| `VERIFY_AI_DAILY` | 확인이 안 된 병원을 AI 로 검색할 하루 최대 병원 수. 유료라 기본 0 |
| `VERIFY_BACKGROUND` | 0 이면 웹 콘솔이 뒤에서 하는 자동 검증을 끔 |
| `KAKAO_JS_KEY` | 지도 카드용 카카오 JavaScript 키 (`http://localhost:5173` 도메인 등록) |
| `KAT_MAX_CALL_SEC`, `TRANSCRIPT_WAIT_SEC`, `MVP_DB`, `MVP_PORT`, `WEB_PORT` | 통화 시간, 받아쓰기 대기, DB 경로, 포트 |
| `MVP_DATA_KEY` | 사전 질문 답변 암호화 키 (`python -m mvp.crypto newkey`). 잃어버리면 복구 불가, 따로 백업 |
| `TRANSCRIPT_RETAIN_DAYS`, `ANSWER_RETAIN_DAYS`, `CHAT_RETAIN_DAYS` | 통화 기록, 예약 답변, 대화의 보관 기간(일, 기본 90). `python -m mvp.retention` 을 하루 한 번 실행해 파기 |

## 알아 둘 점

- **테스트 전용입니다.** 대화·기억·승인은 회원마다 분리되고 암호화해 저장됩니다. 로그인은 30일 유지됩니다. 테스트 시계는 모든 회원에게 함께 적용됩니다. 관리자 세션은 메모리에 있어 서버를 다시 켜면 다시 로그인해야 합니다. 외부에 공개하기 전에 HTTPS 와 테스트 기능 제거가 필요합니다.
- 실제 문자(`SMS_MODE=kat`)의 예약 발송은 `mvp.server` 가 켜져 있어야 나갑니다. 테스트 시계는 모의 문자에만 적용됩니다.
- 이미지 시간표와 자바스크립트 페이지는 서버 PC에 설치된 Edge 또는 Chrome으로 읽습니다. 둘 다 없으면 글자로 된 페이지만 읽습니다. 로그인·클릭이 필요한 화면, `robots.txt`가 막은 사이트는 읽지 않습니다.
- 읽은 시간은 한 번 더 따로 읽어 요일과 시작·종료 시각이 같을 때만 저장합니다. 두 번 모두 똑같이 잘못 읽으면 걸러지지 않으며, 끝내 확인하지 못하면 '모름'으로 둡니다.
- 저장한 가격은 30일 뒤(병원이 기한을 말했으면 그날, 최대 90일) 쓰지 않고 다시 확인합니다. 통화로 들은 가격을 다른 환자에게 보여 주는 것은 법무 검토가 필요합니다.
- 가격은 병원이 한 말에 금액이 분명히 있을 때만 저장합니다. "백삼십이요"처럼 단위가 없으면 저장하지 않습니다.
- 홈페이지 가격은 그 병원의 공식 홈페이지에서만 찾고, 두 번 읽어 같을 때만 저장합니다. 묶음 상품, "~부터" 가격, 체험가·회원가 같은 조건부 가격, 끝난 이벤트는 저장하지 않습니다. 병원이 통화·문자로 다르게 말하면 병원의 말을 씁니다. 못 찾은 병원은 7일 뒤 다시 찾습니다.
- 병원 상세 정보는 30일마다 다시 조사합니다. 병원이 직접 답한 항목은 180일 동안 홈페이지 내용으로 덮어쓰지 않습니다. 평점·후기와 외국인환자 유치기관 여부는 조사하지 않습니다. 찾은 임시 휴진일은 안내만 하고 연락 시각 계산에는 쓰지 않습니다.
- 임시공휴일은 `holidays` 패키지를 갱신해야 반영됩니다.
- 전화·문자는 비용이 듭니다. `LIVE_CALLS` 를 비워 두면 허용 번호로만 나갑니다.
- 회원가입 동의 문구, 건강 정보 처리, 병원 문자 보관 기간, 리마인더·경과 확인 문항은 샘플이며 법무·의료 검토가 필요합니다.
- 같은 병원에 여러 환자의 문자 문의가 동시에 열려 있으면 병원 답장은 가장 최근 건에 붙습니다.
