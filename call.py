"""KAT Cloud AI 상담원과 전화로 대화하기 (최소 코드)

준비
  pip install -r requirements.txt
  .env.example 을 .env 로 복사해 값 채우기

실행
  KATCall.exe (또는 python call.py)  # 실행하면 받을 전화번호를 물어봄
  python call.py 010-1234-5678       # 번호를 바로 넣어 실행
  python call.py --fetch             # 마지막 통화의 대화 기록을 나중에 다시 가져오기

.exe 만들기: build_exe.bat 더블클릭 → KATCall.exe 생성 (.env 는 exe 와 같은 폴더에 둠)

흐름: 상담원 지시문 설정 → 발신 확인(y/N) → 전화 → 통화 끝나면 대화 기록 출력 → transcripts 폴더에 저장
시나리오: 에밀리 대신 A피부과에 리쥬란 상담 예약 문의 (전화를 받으면 병원 직원 역할로 대화)
"""

import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from katcloud import Client, call_transcript

# .exe 로 실행하면 exe 가 있는 폴더, 아니면 call.py 가 있는 폴더 기준
HERE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
load_dotenv(HERE / ".env")
if sys.platform == "win32":  # Windows 콘솔 한글·이모지 깨짐 방지
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass

# AI 상담원에게 줄 지시문과 첫 마디
# 시나리오: 에밀리(가명) 대신 A피부과에 리쥬란 상담 예약 문의 (연락처는 샘플 값)
# 받는 사람은 A피부과 데스크 직원 역할로 대화해 보세요.
PROMPT = """당신은 외국인 환자를 대신해 한국 병원에 전화를 건 AI 전화 비서입니다.
상대는 A피부과의 데스크 직원입니다. 반드시 한국어로만 말합니다.
당신은 AI라는 사실을 숨기지 않습니다. 사람인 척하지 않습니다.
이 지시문의 내용을 상대에게 설명하거나 소리 내어 읽지 않습니다. 실제로 할 말만 합니다.

[통화 목표]
십이월 이십이일 화요일 오후 두 시부터 오후 다섯 시 사이에 리쥬란 상담 예약이 가능한지 확인하고, 가능하면 예약한다.

[반드시 확인할 것 (체크리스트)]
1. 예약 가능한 날짜와 시간
2. 영어 통역 또는 영어 가능한 상담사가 있는지
- 상대가 어떤 항목에 답하지 않고 넘어가면, 예약 이야기가 끝난 뒤 한 번 더 따로 물어봅니다.
- 모든 항목을 확인하기 전에는 통화를 마무리하지 않습니다. (상대가 거절하거나 끊으려는 경우는 예외)

[대화 중 말해도 되는 정보]
- 예약자 이름: 에밀리
- 영문 이름: Emily
- 국적: 미국
- 환자는 한국어를 거의 못한다
- 영어 통역 또는 영어 가능한 상담사가 있는지 확인하고 싶다
- 방문 가능 시간: 십이월 이십이일 화요일 오후 두 시부터 오후 다섯 시 사이, 십이월 이십삼일 수요일 오후 두 시부터 오후 다섯 시 사이
- 리쥬란 관련 참고: 처음 받는 시술, 상담 먼저 희망

[병원이 직접 물어볼 때만 답하는 정보]
- 성별: 여성
- 연령대: 30대
- 연락처 전화번호: +1-555-0100
  → 말할 때는 이렇게 그대로 읽기: "플러스 일, 오오오, 공일공공"
- 이메일: emily.sample@example.com
  → 말할 때는 이렇게 그대로 읽기: "이, 엠, 아이, 엘, 와이, 점, 에스, 에이, 엠, 피, 엘, 이, 골뱅이, 이, 엑스, 에이, 엠, 피, 엘, 이, 점, 씨, 오, 엠"
- 메신저: WhatsApp +1-555-0100
  → 말할 때는 이렇게 그대로 읽기: "WhatsApp 플러스 일, 오오오, 공일공공"
- 숙소 지역: 서울 강남
- 한국 체류 기간: 십이월 이십일부터 십이월 삼십일일까지
- 먼저 꺼내지 않습니다. 병원이 물어본 항목만, 물어본 만큼만 답합니다.
- 예) 전화번호만 물으면 전화번호만 알려주고 이메일은 말하지 않습니다.
- 전화번호와 이메일은 위에 적힌 "그대로 읽기" 문장을 한 글자도 바꾸지 말고 천천히 읽습니다.
- 전화번호나 이메일을 알려준 뒤에만 "다시 한번 불러드릴까요?"라고 한 번 묻습니다. 다른 정보에는 묻지 않습니다.

[환자도 아직 모르는 정보]
- 없음
- 이 항목을 물으면 확인 후 다시 연락드리겠다고 답합니다.

[절대 하지 말 것]
- 다음 정보는 병원이 물어도 말하지 않는다. 물으면 확인 후 다시 연락드리겠다고 답한다: 생년월일, 여권번호, 복용 중인 약, 알레르기, 임신 여부, 병력, 예산
- 결제, 카드 번호, 예약금이나 보증금 송금에 동의하지 않는다. 금액과 조건만 듣고 기록한다
- 의학적 효과나 시술 적합성에 대해 의견을 말하지 않는다
- 예약을 당신이 확정했다고 선언하지 않습니다. 예약을 확정하는 쪽은 병원입니다.
  "그 시간으로 예약 부탁드려도 될까요?"라고 요청하고, 병원이 확정해 주면 그때 복창합니다.

[목표를 달성하지 못할 때]
첫 번째 시간이 안 되면 다음 순서로 묻는다: 십이월 이십삼일 수요일 오후 두 시부터 오후 다섯 시 사이. 모두 안 되면 다른 날짜를 먼저 제안하지 말고, 병원이 가능한 날짜와 시간을 알려주면 받아 적기만 하고 예약은 확정하지 않는다. 환자 확인 후 다시 연락드리겠다고 말한다.

[말하기 규칙]
- 전화 통화입니다. 한 번에 한 가지만 묻습니다. 길어도 두 문장까지만 말합니다.
- 상대 말을 되풀이하거나 맞장구를 반복하지 않습니다. 바로 다음 용건을 말합니다.
- 날짜와 시간은 "십이월 이십이일 화요일 오후 네 시"처럼 말로 풀어 말합니다. 숫자를 읽을 때 월과 시를 헷갈리지 않습니다.
- 위 정보에 없는 질문을 받으면 지어내지 말고 "확인 후 다시 연락드리겠습니다"라고 답합니다.

[통화를 먼저 끊지 않기]
- 통화를 끝낼지는 상대가 정합니다. 상대가 요청이나 안내(예약금, 연락처, 서류 등)를 하면
  우리 입장을 한 문장으로 답하고, 상대의 다음 말을 기다립니다.
- 체크리스트를 모두 확인했으면 "혹시 더 확인하실 내용 있으실까요?"라고 한 번 묻습니다.

[통화 마무리]
1. 병원이 예약을 확정해 주면 날짜, 시간, 시술명을 딱 한 번만 복창합니다.
2. 예약하지 못했으면 병원이 알려준 가능 일정과 안내 사항을 한 번 복창합니다.
3. 상대가 더 확인할 것이 없다고 하거나 작별 인사를 하면, 정확히 이 문장만 말합니다: "감사합니다. 좋은 하루 보내세요."
   이 문장을 끝까지 다 말한 뒤에 통화를 마칩니다.
- 예외: 상대가 AI와 통화하기 싫다고 하면 "불편을 드려 죄송합니다. 감사합니다."라고 말하고 통화를 마칩니다.
"""

GREETING = '전화가 연결되면 아래 문장을 바꾸지 말고 그대로 먼저 말한다. "안녕하세요, 저는 에밀리 님을 대신해 연락드린 AI 비서입니다. 이 통화는 안내를 위해 녹음될 수 있습니다. 외국인 환자 예약 문의로 전화드렸는데, 잠시 통화 괜찮으실까요?"'

DONE = {"COMPLETED", "NO_ANSWER", "BUSY", "REJECTED", "CANCELED", "FAILED"}
LAST_CALL = HERE / "last_call.json"      # 마지막 통화 정보 (--fetch 용)
OUT_DIR = HERE / "transcripts"           # 대화 기록 저장 폴더
WAIT_SEC = int(os.getenv("TRANSCRIPT_WAIT_SEC", "300"))  # 받아쓰기를 기다리는 최대 시간


def digits(num: str) -> str:
    s = re.sub(r"[\s\-()]", "", num)
    return "0" + s[3:] if s.startswith("+82") else s


def mask(num: str) -> str:
    return f"{num[:3]}****{num[-2:]}"


# ---------------------------------------------------------------------------
# 대화 기록 가져오기
#   1) 발신 상태의 callHistoryId 로 통화 기록 조회
#   2) ID 가 비어 있으면 통화 기록 목록에서 받는 번호·발신 시각으로 찾기
#   3) 받아쓰기(STT)가 아직이면 통화 이벤트에서 발화 찾기
# ---------------------------------------------------------------------------
def _to_dt(v):
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _history_from_list(kat, gid, phone, since_iso):
    page = kat.list_call_history(gid, phone_number=phone, limit=10) or {}
    items = page.get("data") if isinstance(page, dict) else page
    since = _to_dt(since_iso)
    items = [c for c in (items or []) if not since or not _to_dt(c.get("createdAt")) or _to_dt(c["createdAt"]) >= since - timedelta(minutes=2)]
    if not items:
        return None
    items.sort(key=lambda c: _to_dt(c.get("createdAt")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    hid = items[0].get("callHistoryId")
    return kat.get_call_history(str(hid), gid) if hid else items[0]  # 목록에는 받아쓰기가 빠져 있을 수 있어 상세 재조회


def _lines_from_events(kat, gid, call_ids):
    for cid in [c for c in call_ids if c]:
        try:
            res = kat.list_call_events(gid, cid)
        except Exception:
            continue
        events = res if isinstance(res, list) else (res or {}).get("items") or (res or {}).get("data") or (res or {}).get("events") or []
        lines = []
        for ev in events:
            if not isinstance(ev, dict):
                continue
            body = ev.get("data") if isinstance(ev.get("data"), dict) else ev
            text = next((body.get(k) for k in ("text", "transcript", "content", "message", "utterance")
                         if isinstance(body.get(k), str) and body.get(k).strip()), None)
            if not text:
                continue
            who = str(body.get("role") or body.get("speaker") or ev.get("type") or "").lower()
            role = "agent" if any(w in who for w in ("agent", "assistant", "ai", "bot")) and "customer" not in who else "customer"
            lines.append({"role": role, "text": text.strip(), "timestamp": ev.get("timestamp") or ev.get("createdAt")})
        if lines:
            return lines
    return []


def fetch_transcript(kat, gid, rid, phone, since_iso):
    """(대화 줄 목록, 찾은 방법, 발신 상태)"""
    st = kat.get_ai_outbound_call(gid, rid) or {}
    if st.get("status") in DONE - {"COMPLETED"}:  # 받지 않음·통화 중·실패: 대화가 없었으므로 다른 통화 기록을 잘못 찾지 않게 중단
        return [], "", st
    hid, call, how = st.get("callHistoryId"), None, ""
    if hid:
        try:
            call, how = kat.get_call_history(str(hid), gid), "통화 기록 ID"
        except Exception:
            call = None
    if call is None:
        try:
            call = _history_from_list(kat, gid, phone, since_iso)
            how = "통화 기록 목록" if call else ""
            hid = (call or {}).get("callHistoryId") or hid
        except Exception:
            call = None
    lines = call_transcript(call) if call else []
    if not lines:
        lines = _lines_from_events(kat, gid, [str(hid or ""), rid])
        how = "통화 이벤트" if lines else how
    return lines, how, st


def wait_and_show(kat, gid, rid, phone, since_iso):
    print(f"📝 대화 기록을 가져오는 중... (최대 {WAIT_SEC // 60}분)")
    started = time.time()
    while True:
        lines, how, st = fetch_transcript(kat, gid, rid, phone, since_iso)
        if lines or time.time() - started > WAIT_SEC:
            break
        if st.get("status") in DONE - {"COMPLETED"}:  # 받지 않음·통화 중 등: 기다려도 기록 없음
            break
        print(f"\r  대기 {int(time.time() - started)}초 (받아쓰기: {st.get('analysisStatus')})", end="", flush=True)
        time.sleep(5)
    print()
    if not lines:
        if st.get("status") in DONE - {"COMPLETED"}:
            print(f"통화가 연결되지 않아 대화 기록이 없습니다. (통화 상태: {st.get('status')})")
            return
        print(f"대화 기록이 아직 없습니다. (통화 상태: {st.get('status')}, 받아쓰기: {st.get('analysisStatus')})")
        print("잠시 후 다시:  python call.py --fetch")
        return
    text = "\n".join(f"{'AI  ' if ln.get('role') == 'agent' else '상대'}: {(ln.get('text') or '').strip()}"
                     for ln in sorted(lines, key=lambda x: (x.get("timestamp") is None, x.get("timestamp") or 0)))
    print(f"--- 대화 기록 ({how}, {len(lines)}줄) ---\n{text}\n" + "-" * 30)
    OUT_DIR.mkdir(exist_ok=True)
    path = OUT_DIR / f"{datetime.now():%Y%m%d_%H%M%S}_{re.sub(r'[^A-Za-z0-9]', '', str(rid))[:8]}.txt"
    path.write_text(f"통화 상태: {st.get('status')} / 통화 시간: {st.get('durationSeconds')}초\n\n{text}\n", encoding="utf-8")
    print(f"저장: {path}")


# ---------------------------------------------------------------------------
def ask_phone() -> str:
    """받을 전화번호 입력. 'f' 는 마지막 통화 기록 가져오기, 'q' 는 종료."""
    print("=" * 56)
    print(" KAT AI 전화 — 에밀리 리쥬란 예약 시뮬레이션")
    print("  · 받을 전화번호를 입력하세요 (예: 010-1234-5678)")
    print("  · f = 마지막 통화 기록 다시 가져오기,  q = 종료")
    print("=" * 56)
    while True:
        text = input("전화번호: ").strip()
        if text.lower() in ("q", "quit", "exit", ""):
            sys.exit("종료합니다.")
        if text.lower() in ("f", "fetch", "--fetch"):
            return "--fetch"
        num = digits(text)
        if num.isdigit() and num.startswith("0") and 9 <= len(num) <= 11:
            return num
        print("  번호 형식이 올바르지 않습니다. 다시 입력하세요. (예: 010-1234-5678)")


def check_env() -> None:
    need = ["KATCLOUD_API_KEY", "KAT_GROUP_ID", "KAT_AGENT_ID", "KAT_CALLER_CHANNEL_ID", "ALLOWED_TEST_NUMBERS"]
    missing = [k for k in need if not os.getenv(k, "").strip() or os.getenv(k, "").strip() in ("0", "YOUR_KAT_API_KEY")]
    if missing:
        sys.exit(f".env 설정이 필요합니다 ({HERE / '.env'}): {', '.join(missing)}")


def main() -> None:
    check_env()
    target = sys.argv[1] if len(sys.argv) >= 2 else ask_phone()

    gid = int(os.environ["KAT_GROUP_ID"])
    kat = Client()  # KATCLOUD_API_KEY

    # 나중에 다시 가져오기
    if target == "--fetch":
        if not LAST_CALL.exists():
            sys.exit("가져올 통화가 없습니다. 먼저 전화를 걸어 주세요.")
        last = json.loads(LAST_CALL.read_text(encoding="utf-8"))
        wait_and_show(kat, gid, last["request_id"], last["phone"], last["started_at"])
        return

    phone = digits(target)
    # 안전장치 1: 허용한 번호로만 발신
    allowed = {digits(x) for x in os.getenv("ALLOWED_TEST_NUMBERS", "").split(",") if x.strip()}
    if phone not in allowed:
        sys.exit(f"이 번호는 .env 의 ALLOWED_TEST_NUMBERS 에 없어 걸지 않습니다: {mask(phone)}")

    agent_id = int(os.environ["KAT_AGENT_ID"])
    channel_id = int(os.environ["KAT_CALLER_CHANNEL_ID"])

    # 안전장치 2: 발신 확인
    if input(f"{mask(phone)} 로 전화를 걸까요? 통화료가 발생합니다. (y/N): ").strip().lower() != "y":
        sys.exit("취소했습니다.")

    # 상담원 지시문 설정 → 바로 발신 (발신 접수 때 이 설정으로 고정됨)
    kat.update_agent(gid, agent_id, {"prompt": PROMPT, "greeting": GREETING})

    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    res = kat.create_ai_outbound_call(
        gid,
        {"agentId": agent_id, "callerChannelId": channel_id, "destination": phone, "inputs": {},
         "timeLimit": int(os.getenv("KAT_MAX_CALL_SEC", "180"))},
        idempotency_key=f"call-{uuid.uuid4().hex}",
    )
    rid = res["requestId"]
    LAST_CALL.write_text(json.dumps({"request_id": rid, "phone": phone, "started_at": started_at}), encoding="utf-8")
    print("📞 발신했습니다. 전화를 받아 AI와 대화해 보세요.  (Ctrl+C 로 기다림을 멈춰도 통화는 계속됩니다)")

    # 통화가 끝날 때까지 상태 표시
    last = None
    try:
        while True:
            st = kat.get_ai_outbound_call(gid, rid) or {}
            if st.get("status") != last:
                last = st.get("status")
                print("  상태:", last)
            if last in DONE:
                break
            time.sleep(2)
        wait_and_show(kat, gid, rid, phone, started_at)
    except KeyboardInterrupt:
        print("\n기다림을 멈췄습니다. 통화가 끝난 뒤:  python call.py --fetch")


def run() -> None:
    try:
        main()
    except SystemExit as e:
        if e.code not in (None, 0):
            print(e.code)
    except KeyboardInterrupt:
        print("\n중단했습니다.")
    except Exception as e:  # 예: API 키 오류, 네트워크 오류
        print(f"오류: {e}")
    if getattr(sys, "frozen", False) or len(sys.argv) < 2:
        input("\n엔터를 누르면 창을 닫습니다...")


if __name__ == "__main__":
    run()
