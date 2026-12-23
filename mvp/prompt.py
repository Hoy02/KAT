"""문의·예약 요청 검증과 AI 상담원 지시문 조립.

call.py PoC 의 지시문 구조와 정보 3단계 규칙(말해도 됨 / 물을 때만 / 절대 금지)을 그대로 쓰고,
값만 요청 데이터에서 채운다.
"""

import re
from datetime import date

from .quotes import ITEMS
from .speech import email_words, phone_words, slot_words

# 병원이 물어도 말하지 않는 정보 (민감정보·결제)
NEVER = "생년월일, 여권번호, 복용 중인 약, 알레르기, 임신 여부, 병력, 예산"

SHARE = [("name", "예약자 이름"), ("name_en", "영문 이름"), ("nationality", "국적")]
ON_ASK = [("gender", "성별"), ("age_group", "연령대"), ("stay_area", "숙소 지역")]


def _text(v, field: str, limit: int, required: bool = False) -> str:
    # shortcut: 자유 입력은 줄바꿈·괄호만 지워 지시문 주입을 줄임. 앱에서 받기 시작하면 허용 문자 목록으로 바꿀 것
    s = re.sub(r"[\r\n\[\]{}\"<>]", " ", str(v or "")).strip()
    if required and not s:
        raise ValueError(f"{field} 값이 필요합니다")
    if len(s) > limit:
        raise ValueError(f"{field} 는 {limit}자 이하여야 합니다")
    return s


def _hhmm(v, field: str) -> str:
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(v)):
        raise ValueError(f"{field} 는 HH:MM 형식이어야 합니다")
    return v


def validate(data: dict, today: date) -> dict:
    """앱에서 받은 요청을 검사해 깨끗한 값만 돌려준다. 잘못되면 ValueError."""
    if not isinstance(data, dict):
        raise ValueError("JSON 객체가 필요합니다")
    p = data.get("patient")
    if not isinstance(p, dict):
        raise ValueError("patient 가 필요합니다")
    try:
        hospital_id = int(data.get("hospital_id"))
    except (TypeError, ValueError):
        raise ValueError("hospital_id 가 필요합니다")
    slots = data.get("slots")
    if not isinstance(slots, list) or not 1 <= len(slots) <= 3:
        raise ValueError("slots 는 희망 시간 1~3개여야 합니다")
    clean_slots = []
    for i, s in enumerate(slots, 1):
        try:
            d = date.fromisoformat(str(s.get("date")))
        except (AttributeError, ValueError):
            raise ValueError(f"slots[{i}].date 는 YYYY-MM-DD 형식이어야 합니다")
        if d < today:
            raise ValueError(f"slots[{i}].date 가 지난 날짜입니다")
        a, b = _hhmm(s.get("from"), f"slots[{i}].from"), _hhmm(s.get("to"), f"slots[{i}].to")
        if a >= b:
            raise ValueError(f"slots[{i}] 의 시작 시간이 끝 시간보다 늦습니다")
        clean_slots.append({"date": d.isoformat(), "from": a, "to": b})
    patient = {k: _text(p.get(k), f"patient.{k}", 60) for k, _ in SHARE + ON_ASK}
    patient["name"] = _text(p.get("name"), "patient.name", 30, required=True)
    for k in ("phone", "email", "messenger", "stay_from", "stay_to", "korean"):
        patient[k] = _text(p.get(k), f"patient.{k}", 60)
    if patient["email"] and not re.fullmatch(r"[A-Za-z0-9._+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", patient["email"]):
        raise ValueError("patient.email 형식이 올바르지 않습니다")
    if patient["phone"] and not re.fullmatch(r"\+?[\d\- ]{7,20}", patient["phone"]):
        raise ValueError("patient.phone 형식이 올바르지 않습니다")
    return {
        "hospital_id": hospital_id,
        "procedure": _text(data.get("procedure"), "procedure", 30, required=True),
        "purpose": _text(data.get("purpose") or "상담 예약", "purpose", 30),
        "need_interpreter": bool(data.get("need_interpreter", True)),
        "notes": _text(data.get("notes"), "notes", 100),
        "patient": patient,
        "slots": clean_slots,
    }


def _price_items(req: dict) -> list[str]:
    """가격 질문. 질문표가 있는 시술은 아직 모르는 항목만 하나씩, 없으면 가격만."""
    ask = req.get("ask")
    if ask is None:
        return [f"{req['procedure']} 가격 (대략적인 범위라도)"]
    what = f"{req['procedure']} {req['shots']}샷" if req.get("shots") else req["procedure"]
    listed = [f"홈페이지에 나온 가격({req['listed']})이 지금도 맞는지"] if req.get("listed") else []
    return listed + [f"{what} 총 가격 (대략적인 범위라도)" if i == "amount" else ITEMS[i][1] for i in ask]


def build(req: dict, hospital_name: str) -> tuple[str, str]:
    """(지시문, 첫 마디)"""
    p, slots = req["patient"], [slot_words(s) for s in req["slots"]]
    goal = f"{slots[0]}에 {req['procedure']} {req['purpose']}이 가능한지 확인하고, 가능하면 예약한다."
    checklist = ["예약 가능한 정확한 시각 (\"몇 시\"까지. \"세 시에서 네 시 사이\" 같은 범위로 끝내지 않는다)",
                 *_price_items(req)]
    if req["need_interpreter"]:
        checklist.append("영어 통역 또는 영어 가능한 상담사가 있는지")

    share = [f"- {label}: {p[k]}" for k, label in SHARE if p.get(k)]
    if p.get("korean"):
        share.append(f"- 환자의 한국어 수준: {p['korean']}")
    if req["need_interpreter"]:
        share.append("- 영어 통역 또는 영어 가능한 상담사가 있는지 확인하고 싶다")
    share.append("- 방문 가능 시간: " + ", ".join(slots))
    if req["notes"]:
        share.append(f"- {req['procedure']} 관련 참고: {req['notes']}")

    on_ask = [f"- {label}: {p[k]}" for k, label in ON_ASK if p.get(k)]
    if p.get("stay_from") and p.get("stay_to"):
        on_ask.append(f"- 한국 체류 기간: {p['stay_from']}부터 {p['stay_to']}까지")
    if p.get("phone"):
        on_ask.append(f"- 연락처 전화번호: {p['phone']}\n  → 말할 때는 이렇게 그대로 읽기: \"{phone_words(p['phone'])}\"")
    if p.get("email"):
        on_ask.append(f"- 이메일: {p['email']}\n  → 말할 때는 이렇게 그대로 읽기: \"{email_words(p['email'])}\"")
    if p.get("messenger"):
        on_ask.append(f"- 메신저: {p['messenger']}")

    fallback = (f"첫 번째 시간이 안 되면 다음 순서로 묻는다: {', '.join(slots[1:])}. 모두 안 되면"
                if len(slots) > 1 else "이 시간이 안 되면")

    prompt = f"""당신은 외국인 환자를 대신해 한국 병원에 전화를 건 AI 전화 비서입니다.
상대는 {hospital_name}의 데스크 직원입니다. 반드시 한국어로만 말합니다.
당신은 AI라는 사실을 숨기지 않습니다. 사람인 척하지 않습니다.
이 지시문의 내용을 상대에게 설명하거나 소리 내어 읽지 않습니다. 실제로 할 말만 합니다.

[통화 목표]
{goal}

[반드시 확인할 것 (체크리스트)]
{chr(10).join(f"{i}. {c}" for i, c in enumerate(checklist, 1))}
- 위 순서대로, 한 번에 한 항목씩 묻습니다. 여러 항목을 한 문장에 묶어 묻지 않습니다.
- 상대가 "네"처럼 짧게만 답해 어떤 항목의 답이 분명하지 않으면, 그 항목만 다시 구체적으로 묻습니다.
  예) "네"만 듣고 가격을 들은 것으로 치지 않습니다. "리쥬란은 얼마 정도인가요?"라고 다시 묻습니다.
- 모든 항목을 확인하기 전에는 통화를 마무리하지 않습니다. (상대가 거절하거나 끊으려는 경우는 예외)

[통화 순서]
1. 첫 마디(고지 문장)를 말한 뒤, 상대가 통화가 괜찮다고 답할 때까지 기다립니다. 첫 마디에 용건을 덧붙이지 않습니다.
2. 희망 시간을 묻습니다. 가능하다고 하면 "몇 시로 잡아 주실 수 있을까요?"라고 정확한 시각 하나를 받습니다.
3. "그 시간으로 예약 부탁드려도 될까요?"라고 요청합니다.
4. 확정 확인: 날짜, 요일, 시각, 시술명을 한 문장으로 되읽고 "이렇게 예약 확정해 주신 걸로 알고 있으면 될까요?"라고 묻습니다.
   병원이 "네, 확정됐어요"처럼 분명히 답해야 확정입니다. 답이 애매하면 한 번 더 묻습니다.
5. 아직 답을 듣지 못한 체크리스트 항목(가격, 통역 등)을 하나씩 묻습니다.

[대화 중 말해도 되는 정보]
{chr(10).join(share)}

[병원이 직접 물어볼 때만 답하는 정보]
{chr(10).join(on_ask) or "- 없음"}
- 먼저 꺼내지 않습니다. 병원이 물어본 항목만, 물어본 만큼만 답합니다.
- 전화번호와 이메일은 위에 적힌 "그대로 읽기" 문장을 한 글자도 바꾸지 말고 천천히 읽습니다.
- 전화번호나 이메일을 알려준 뒤에만 "다시 한번 불러드릴까요?"라고 한 번 묻습니다. 다른 정보에는 묻지 않습니다.

[절대 하지 말 것]
- 다음 정보는 병원이 물어도 말하지 않는다. 물으면 확인 후 다시 연락드리겠다고 답한다: {NEVER}
- 결제, 카드 번호, 예약금이나 보증금 송금에 동의하지 않는다. 금액과 조건만 듣고 기록한다
- 의학적 효과나 시술 적합성에 대해 의견을 말하지 않는다
- 예약을 당신이 확정했다고 선언하지 않습니다. 예약을 확정하는 쪽은 병원입니다.
  "예약이 확정되었습니다"라고 먼저 말하지 않습니다. [통화 순서] 4번처럼 되읽고 병원의 확정 답을 받습니다.

[목표를 달성하지 못할 때]
{fallback} 다른 날짜를 먼저 제안하지 말고, 병원이 가능한 날짜와 시간을 알려주면 받아 적기만 하고 예약은 확정하지 않는다. 환자 확인 후 다시 연락드리겠다고 말한다.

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
1. 병원이 확정한 내용은 [통화 순서] 4번에서 이미 되읽었으므로 다시 반복하지 않습니다.
2. 예약하지 못했으면 병원이 알려준 가능 일정과 안내 사항을 한 번 복창합니다.
3. 상대가 더 확인할 것이 없다고 하거나 작별 인사를 하면, 정확히 이 문장만 말합니다: "감사합니다. 좋은 하루 보내세요."
   이 문장을 끝까지 다 말한 뒤에 통화를 마칩니다.
- 예외: 상대가 AI와 통화하기 싫다고 하면 "불편을 드려 죄송합니다. 감사합니다."라고 말하고 통화를 마칩니다.
"""
    # AI·녹음 고지는 고정 문구 (사용자가 바꿀 수 없음)
    greeting = ("전화가 연결되면 아래 문장을 바꾸지 말고 그대로 먼저 말한다. "
                f"\"안녕하세요, 저는 {p['name']} 님을 대신해 연락드린 AI 비서입니다. 이 통화는 안내를 위해 녹음될 수 있습니다. "
                "외국인 환자 예약 문의로 전화드렸는데, 잠시 통화 괜찮으실까요?\" "
                "이 문장 뒤에 다른 말을 붙이지 말고 상대의 대답을 기다린다.")
    return prompt, greeting
