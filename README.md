# KAT Call

KAT Cloud AI 상담원이 지정한 번호로 전화를 걸어 대화하고, 통화가 끝나면 대화 기록(받아쓰기)을 가져와 저장하는 최소 스크립트입니다.

기본 시나리오: 외국인 환자(가명 "에밀리") 대신 A피부과에 리쥬란 상담 예약을 문의합니다. 전화를 받은 사람은 병원 데스크 직원 역할로 대화하면 됩니다.

## 준비

1. Python 3 설치
2. 패키지 설치
   ```bash
   pip install -r requirements.txt
   ```
3. `.env.example`을 `.env`로 복사한 뒤 값 채우기

| 변수 | 설명 |
|------|------|
| `KATCLOUD_API_KEY` | KAT Cloud API 키 |
| `KAT_GROUP_ID` | 그룹 ID |
| `KAT_AGENT_ID` | AI 상담원 ID |
| `KAT_CALLER_CHANNEL_ID` | 발신 채널 ID |
| `ALLOWED_TEST_NUMBERS` | 발신을 허용할 번호 (쉼표로 여러 개) |
| `KAT_MAX_CALL_SEC` | 최대 통화 시간(초), 기본 180 |
| `TRANSCRIPT_WAIT_SEC` | 통화 후 받아쓰기를 기다리는 최대 시간(초), 기본 300 |

> `.env`에는 API 키가 들어 있으므로 커밋하거나 공유하지 마세요.

## 실행

```bash
python call.py                 # 받을 전화번호를 입력받음
python call.py 010-1234-5678   # 번호를 바로 지정
python call.py --fetch         # 마지막 통화의 대화 기록을 다시 가져오기
```

흐름: 상담원 지시문 설정 → 발신 확인(y/N) → 전화 → 통화 종료 후 대화 기록 출력 → `transcripts/` 폴더에 저장

### 안전장치

- `ALLOWED_TEST_NUMBERS`에 없는 번호로는 걸지 않습니다.
- 발신 전에 y/N으로 한 번 더 확인합니다 (통화료 발생).

## 실행 파일(.exe) 만들기 (Windows)

`build_exe.bat`을 더블클릭하면 `KATCall.exe`가 생성됩니다. `call.py`를 수정한 뒤에는 다시 실행하세요.

- `.env`는 exe에 포함되지 않습니다. `KATCall.exe`와 같은 폴더에 두세요.

## 시나리오 바꾸기

`call.py` 상단의 `PROMPT`(상담원 지시문)와 `GREETING`(첫 마디)을 수정하면 됩니다.
