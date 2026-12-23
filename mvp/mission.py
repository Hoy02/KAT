"""맡긴 예약: 환자가 한 번 승인하면 예약이 확정되거나 할 수 있는 방법을 다 쓸 때까지 이어 간다.

대화 모델은 병원의 답을 읽고 뜻을 보고할 뿐이고(report), 다음에 무엇을 할지는 여기 코드가 정한다.
  문자 → 답이 없으면 AI 전화 → 그래도 안 되면 다음 병원 → … → 확정, 또는 모두 안 됐다는 보고
환자가 대화창을 닫아도 tick() 이 시각에 맞춰 계속 진행한다. 멈춰 기다리는 경우는 환자만 정할 수 있는 것이 있을 때뿐이고, 그때도 기한이 지나면 다음 병원으로 간다.

승인한 범위(plan) 밖의 일은 하지 않는다: 희망 시간 밖의 예약, 금액 상한 초과, 예약금, 허락하지 않은 연락처·건강 정보 전달.
표 만들기: python -m mvp.mission --setup
"""

import json
import os
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import db, hospitals, quotes, sms, users
from .prompt import validate
from .schedule import KST, iso, next_open

MIGRATION = Path(__file__).resolve().parent.parent / "docs" / "migrations" / "2026-12-23_missions.sql"
MAX_CLINICS, MAX_REPLIES = 5, 4
CALL_SEC = 180
STUCK = timedelta(hours=1)        # 예약한 전화가 이만큼 지나도 걸리지 않으면 다른 방법으로
READ_AGAIN = timedelta(minutes=30)  # 병원 답이 왔는데 처리되지 않았을 때 다시 깨우는 간격
RESULTS = {"confirmed": "병원이 날짜와 시각을 분명히 확정함", "offered": "희망 시간 안의 시각이 가능하다고 함 (아직 확정 전)", "other_times": "희망 시간은 안 되고 다른 시간을 제안함",
           "declined": "예약할 수 없다고 함", "question": "병원이 되물음. reply 로 답할 수 있음", "needs_patient": "예약금, 연락처, 건강 정보처럼 환자가 정해야 하는 것을 요구함",
           "waiting": "확인하고 다시 연락하겠다고 함, 또는 예약과 관계없는 답"}
STATUS = {"active": "진행 중", "asking": "환자 답 기다림", "confirmed": "예약 확정", "ended": "예약하지 못하고 끝남", "canceled": "취소"}
STATE = {"next": "차례 기다림", "waiting": "답 기다리는 중", "heard": "답을 읽는 중", "asking": "환자 답 기다림", "confirmed": "확정", "passed": "넘어감"}
_lock = threading.RLock()  # tick 과 대화가 같은 일을 동시에 진행하지 않게

_YES = re.compile(r"^\W*(네(?!이버)|넵|넹|예(?!약)|옙|확정|그럼요|알겠|가능)")
_FIRM = re.compile(r"확정|예약\s*(이|은)?\s*(완료|됐|되었|되셨|되어|해\s*드렸|했습니다|잡|넣)|접수\s*(완료|됐|되었)|잡아\s*(드렸|놨|놓)")
_HARD = re.compile(r"않|안\s*(되|돼|됩)|어렵|불가|못|아니|까요|나요|[?？]")
_NOT = re.compile(_HARD.pattern + r"|확정\s*(은|이)?\s*(가능|도와|하려|전|대기)|(시|으)?려면|하시면|주시면|원하시면|입금|취소")
_MONEY = re.compile(r"예약금|보증금|입금|선결제|계좌|송금")
_FREE = re.compile(r"(예약금|보증금|선결제|입금)\s*(은|는|이|도)?\s*(없|안|필요\s*없|받지\s*않)")
_PRIVATE = re.compile(r"\d[\d\- ]{6,}\d|@|https?:|여권|주민|생년|카드\s*번호|계좌|복용|알레르기|병력|임신|입금하")
_HOUR = ["", "한", "두", "세", "네", "다섯", "여섯", "일곱", "여덟", "아홉", "열", "열한", "열두"]


# ---------------------------------------------------------------------------- 읽기
def _mission(path: str, mid: int, uid: int | None = None) -> dict | None:
    m = db.one(path, "SELECT * FROM missions WHERE id = ? AND (? IS NULL OR user_id = ?)", mid, uid, uid)
    return m and {**m, "plan": json.loads(m["plan"]), "result": json.loads(m["result"]) if m["result"] else None}


def _contacts(path: str, mid: int) -> list[dict]:
    return [{**c, "offered": json.loads(c["offered"]) if c["offered"] else None} for c in db.rows(
        path, "SELECT c.*, h.name AS hospital FROM mission_contacts c JOIN hospitals h ON h.id = c.hospital_id WHERE c.mission_id = ? ORDER BY c.id", mid)]


def of_request(path: str, rid: int) -> tuple[dict, dict] | None:
    """이 문의(C-)가 맡긴 예약의 것이면 (맡긴 예약, 병원 진행)."""
    r = db.one(path, "SELECT id, mission_id FROM mission_contacts WHERE call_request_id = ?", rid)
    return r and (_mission(path, r["mission_id"]), next(c for c in _contacts(path, r["mission_id"]) if c["id"] == r["id"]))


def is_open(path: str, rid: int) -> bool:
    """아직 진행 중인 맡긴 예약의 지금 차례인가."""
    got = of_request(path, rid)
    return bool(got and got[0]["status"] in ("active", "asking") and got[1]["state"] in ("waiting", "heard", "asking"))


def _said(path: str, rid: int | None) -> int:
    return sum(who == "병원" for who, _ in quotes.talk(path, rid)) if rid else 0


def view(path: str, m: dict) -> dict:
    p = m["plan"]
    return {"id": m["id"], "status": m["status"], "status_ko": STATUS[m["status"]], "procedure": p["procedure"], "slots": p["slots"], "result": m["result"],
            "contacts": [{"hospital_id": c["hospital_id"], "hospital": c["hospital"], "request_id": f"C-{c['call_request_id']}" if c["call_request_id"] else None,
                          "state": c["state"], "state_ko": STATE[c["state"]], "by": {"sms": "문자", "call": "전화"}.get(c["channel"]), "offered": c["offered"], "note": c["note"],
                          "until": _kst(c["due_at"]) if c["due_at"] and c["state"] in ("waiting", "asking") else None} for c in _contacts(path, m["id"])]}


def listing(path: str, uid: int | None, n: int = 5) -> list[dict]:
    return [view(path, _mission(path, r["id"])) for r in db.rows(path, "SELECT id FROM missions WHERE user_id = ? ORDER BY id DESC LIMIT ?", uid, n)] if uid else []


def briefing(path: str, uid: int) -> str:
    """대화 모델에게 늘 알려 줄 진행 상황 (진행 중인 것만)."""
    out = []
    for v in listing(path, uid):
        if v["status"] in ("active", "asking"):
            steps = "; ".join(f"{c['hospital']}({c['request_id'] or '아직'}) {c['state_ko']}" + (f", {c['by']}" if c["by"] else "") + (f", {c['note']}" if c["note"] else "") for c in v["contacts"])
            out.append(f"맡긴 예약 #{v['id']} ({v['status_ko']}) {v['procedure']}: {steps}")
    return " / ".join(out)


def unread(path: str, uid: int | None) -> str | None:
    """병원 답을 읽고도 보고하지 않은 것. 턴을 끝내기 전에 처리하게 한다."""
    for r in db.rows(path, "SELECT c.call_request_id AS rid, c.heard FROM mission_contacts c JOIN missions m ON m.id = c.mission_id "
                           "WHERE m.user_id = ? AND m.status IN ('active', 'asking') AND c.state IN ('waiting', 'heard', 'asking') AND c.call_request_id IS NOT NULL", uid) if uid else []:
        if _said(path, r["rid"]) > r["heard"]:
            return f"C-{r['rid']} 에 병원의 새 답이 있는데 처리하지 않았습니다. 기록(get_hospital_messages 또는 get_request_status)을 읽고 report_clinic_reply 로 보고하세요. 그래야 예약이 이어집니다."
    return None


def waiting_members(path: str, tries: int) -> list[int]:
    """화면을 보고 있지 않아도 비서를 깨워야 하는 회원: 맡긴 예약에 처리할 소식이 있다."""
    return [r["user_id"] for r in db.rows(path, "SELECT DISTINCT m.user_id FROM missions m JOIN mission_contacts c ON c.mission_id = m.id JOIN agent_events e ON e.call_request_id = c.call_request_id "
                                                "WHERE m.status IN ('active', 'asking') AND e.handled_at IS NULL AND e.attempts < ?", tries)]


# ---------------------------------------------------------------------------- 문안과 시각
def _dt(d: str, t: str) -> datetime:
    return datetime.fromisoformat(f"{d} {t}").replace(tzinfo=KST)


def _utc(v) -> datetime:
    d = v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _kst(v) -> str:
    return f"{_utc(v).astimezone(KST):%Y-%m-%d %H:%M}"


def _day(d: str, t: str = "") -> str:
    x = datetime.fromisoformat(d)
    return f"{x.month}월 {x.day}일({'월화수목금토일'[x.weekday()]}) {t}".strip()


def _limit(plan: dict) -> datetime:
    """이때가 지나면 희망 시간에 맞춰 예약할 수 없다."""
    return max(_dt(s["date"], s["to"]) for s in plan["slots"]) - timedelta(hours=1)


def _who(patient: dict) -> str:
    return f"{patient.get('nationality') or '외국인'} 환자 {patient.get('name_en') or patient['name']} 님"


def first_text(plan: dict, patient: dict) -> str:
    when = "\n".join(f"{i}) {_day(s['date'])} {s['from']}~{s['to']}" for i, s in enumerate(plan["slots"], 1))
    kind = quotes.kind(plan["procedure"])
    asks = ["예약 가능한 시각", quotes.questions(list(quotes.CHECKLIST[kind])) if kind else "가격(부가세 포함 여부)"] + ([f"{plan['language']} 상담 가능 여부"] if plan["language"] else [])
    shots = f" {plan['shots']}샷" if plan.get("shots") else ""
    return (f"안녕하세요. 외국인 환자의 예약을 돕는 AI 컨시어지입니다. {_who(patient)}이 {plan['procedure']}{shots} 예약을 원합니다.\n희망 시간\n{when}\n"
            + "\n".join(f"{i}. {a}" for i, a in enumerate(asks, 1)) + "\n답장 주시면 확인해 예약을 부탁드리겠습니다." + (f"\n참고: {plan['notes']}" if plan.get("notes") else ""))


def closing_text(plan: dict, patient: dict, d: str, t: str) -> str:
    return f"안녕하세요. {_who(patient)} {plan['procedure']} 건입니다. {_day(d, t)}에 예약 확정을 부탁드립니다. 확정되면 '확정'이라고 답장해 주시면 감사하겠습니다."


def leaving_text(plan: dict, patient: dict) -> str:
    return f"안녕하세요. {_who(patient)} {plan['procedure']} 문의 건은 진행하지 않기로 했습니다. 확인해 주셔서 감사합니다."


def _due(path: str, m: dict, hid: int, now: datetime, since: datetime | None = None) -> datetime:
    """답을 기다릴 기한: 남은 시간을 남은 병원 수로 나눈다 (2~24시간). 병원이 닫혀 있는 시각이면 다시 연 뒤 1시간까지."""
    base, limit = max(since or now, now), _limit(m["plan"])
    left = sum(c["state"] != "passed" for c in _contacts(path, m["id"])) or 1
    due = base + min(max((limit - base) / (2 * left), timedelta(hours=2)), timedelta(hours=24))
    hours = hospitals.get(path, hid)["hours"]
    at = next_open(hours, due, 60) if hours["known"] else None
    return min(at + timedelta(hours=1) if at and at > due else due, max(limit, now))


# ---------------------------------------------------------------------------- 진행
def _set(path: str, cid: int, **kw) -> None:
    kw = {k: iso(v) if isinstance(v, datetime) else json.dumps(v, ensure_ascii=False) if isinstance(v, dict) else v for k, v in kw.items()}
    db.run(path, f"UPDATE mission_contacts SET {', '.join(f'{k} = ?' for k in kw)} WHERE id = ?", *kw.values(), cid)


def _status(path: str, mid: int, status: str, result: dict | None = None) -> None:
    db.run(path, "UPDATE missions SET status = ?, result = ? WHERE id = ?", status, json.dumps(result, ensure_ascii=False) if result else None, mid)


def _tell(path: str, rid: int, summary: str, what: str, **more) -> None:
    """환자에게 알릴 일. 같은 문의의 밀린 소식은 이 소식에 담겼으므로 따로 말하지 않는다."""
    db.run(path, "UPDATE agent_events SET handled_at = UTC_TIMESTAMP() WHERE call_request_id = ? AND handled_at IS NULL", rid)
    db.add_event(path, f"C-{rid}", summary, {"kind": "booking_task", "what": what, **more})


def _payload(plan: dict, patient: dict, hid: int, slots: list, today) -> dict:
    p = patient if plan["share_phone"] else {**patient, "phone": "", "email": ""}  # 통화 AI 도 허락받은 것만 안다
    req = validate({"hospital_id": hid, "procedure": plan["procedure"], "purpose": "예약", "need_interpreter": bool(plan["language"]), "notes": plan.get("notes") or "", "patient": p, "slots": slots}, today)
    return {**req, "shots": plan.get("shots")}


def _send(path: str, m: dict, c: dict, text: str, now: datetime, **kw) -> bool:
    """지금 병원에 문자를 보내고 답을 기다린다. 보낼 수 없으면 False."""
    try:
        out = sms.deliver(path, f"C-{c['call_request_id']}", c["hospital_id"], text, now)
    except Exception as e:  # 수신거부, KAT 오류
        print(f"[맡긴 예약 문자 실패] #{m['id']}: {type(e).__name__}")
        return False
    if out["status"] == "blocked":
        return False
    since = _utc(out["send_at"]) if out.get("send_at") else now
    _set(path, c["id"], state="waiting", channel="sms", due_at=_due(path, m, c["hospital_id"], now, since), heard=_said(path, c["call_request_id"]), **kw)
    return True


def _can_call(path: str, m: dict, c: dict, now: datetime) -> datetime | None:
    """AI 전화를 걸 수 있으면 걸 시각."""
    h = hospitals.get(path, c["hospital_id"])
    if not m["plan"]["allow_call"] or h["opted_out"] or not h["phone"] or not h["hours"]["known"]:
        return None
    at = next_open(h["hours"], now, CALL_SEC)
    return at if at and at < _limit(m["plan"]) else None


def _call(path: str, m: dict, c: dict, now: datetime, at: datetime) -> None:
    slots = [s for s in m["plan"]["slots"] if _dt(s["date"], s["to"]) > now]
    if o := c["offered"]:
        slots = [{"date": o["date"], "from": o["time"], "to": f"{_dt(o['date'], o['time']) + timedelta(minutes=30):%H:%M}"}]
    db.run(path, "UPDATE call_requests SET payload = ?, status = 'queued', approved_at = UTC_TIMESTAMP(), next_at = ?, attempts = 0, note = NULL WHERE id = ?",
           json.dumps(_payload(m["plan"], _patient(path, m), c["hospital_id"], slots, now.astimezone(KST).date()), ensure_ascii=False), iso(at), c["call_request_id"])
    sms.cancel_queued(path, c["call_request_id"])
    _set(path, c["id"], state="waiting", channel="call", due_at=at + STUCK)


def _patient(path: str, m: dict) -> dict:
    return users.profile(users.get(path, m["user_id"]))


def _contact(path: str, m: dict, c: dict, now: datetime) -> bool:
    """이 병원에 처음 연락한다. 급하면(하루 안) 전화부터."""
    slots = [s for s in m["plan"]["slots"] if _dt(s["date"], s["to"]) > now]
    req, patient = None, _patient(path, m)
    req = _payload(m["plan"], patient, c["hospital_id"], slots, now.astimezone(KST).date())
    rid = db.run(path, "INSERT INTO call_requests (hospital_id, payload, status, user_id) VALUES (?, ?, 'sms', ?)", c["hospital_id"], json.dumps(req, ensure_ascii=False), m["user_id"]).lastrowid
    _set(path, c["id"], call_request_id=rid, state="waiting")
    c = {**c, "call_request_id": rid}
    at = _can_call(path, m, c, now)
    if at and _limit(m["plan"]) - now < timedelta(hours=24):
        _call(path, m, c, now, at)
        return True
    if _send(path, m, c, first_text({**m["plan"], "slots": slots}, patient), now):
        return True
    if at:
        _call(path, m, c, now, at)
        return True
    db.run(path, "UPDATE call_requests SET status = 'blocked', note = '문자와 전화로 연락할 수 없음' WHERE id = ?", rid)
    return False


def _pass(path: str, m: dict, c: dict, now: datetime, why: str, leave: bool) -> None:
    """이 병원은 그만두고 넘어간다. leave: 병원이 자리를 잡아 두지 않도록 알린다 (늦게 확정돼 예약이 겹치는 것도 막는다)."""
    rid = c["call_request_id"]
    if rid:
        sms.cancel_queued(path, rid)
        db.run(path, "UPDATE call_requests SET status = 'canceled', note = ? WHERE id = ? AND status = 'queued'", why[:300], rid)
        reached = any(x["direction"] == "out" and x["status"] in ("mock", "sent") for x in sms.thread(path, f"C-{rid}"))
        if leave and (reached or _said(path, rid)):
            try:
                sms.deliver(path, f"C-{rid}", c["hospital_id"], leaving_text(m["plan"], _patient(path, m)), now)
            except Exception as e:
                print(f"[맡긴 예약 안내 문자 실패] #{m['id']}: {type(e).__name__}")
    _set(path, c["id"], state="passed", due_at=None, note=why[:500])


def _advance(path: str, m: dict, now: datetime, why: str, tell: bool) -> dict:
    """다음 병원으로. 남은 병원이 없으면 끝내고 지금까지의 결과를 보고한다. tell: 환자에게 먼저 알릴지 (대화 중에 넘어갔으면 이미 말하는 중)."""
    last = None
    while True:
        cs = _contacts(path, m["id"])
        last = next((c["call_request_id"] for c in reversed(cs) if c["call_request_id"]), last)
        nxt = next((c for c in cs if c["state"] == "next"), None)
        if not nxt or now >= _limit(m["plan"]):
            _status(path, m["id"], "ended")
            if tell and last:
                _tell(path, last, f"맡긴 예약({m['plan']['procedure']})을 확정하지 못했습니다: {why}"[:300], "ended", tried=[{"hospital": c["hospital"], "result": c["note"] or STATE[c["state"]]} for c in cs])
            return view(path, _mission(path, m["id"]))
        db.run(path, "UPDATE missions SET status = 'active' WHERE id = ?", m["id"])
        if _contact(path, m, nxt, now):
            if tell:
                new = next(c for c in _contacts(path, m["id"]) if c["id"] == nxt["id"])
                _tell(path, new["call_request_id"], f"{why}. 다음 병원 {nxt['hospital']}에 문의했습니다"[:300], "next_clinic", hospital=nxt["hospital"])
            return view(path, _mission(path, m["id"]))
        _set(path, nxt["id"], state="passed", note="문자와 전화로 연락할 수 없었음")


def start(path: str, uid: int, plan: dict, hids: list[int], now: datetime) -> dict:
    """환자가 승인한 범위로 시작한다."""
    with _lock:
        if active(path, uid):
            raise ValueError("이미 진행 중인 맡긴 예약이 있습니다. 예약이 겹치지 않게 한 번에 하나만 진행합니다. 바꾸려면 continue_booking_task 로 멈춘 뒤 새로 시작하세요")
        mid = db.run(path, "INSERT INTO missions (user_id, plan) VALUES (?, ?)", uid, json.dumps(plan, ensure_ascii=False)).lastrowid
        for hid in hids:
            db.run(path, "INSERT INTO mission_contacts (mission_id, hospital_id) VALUES (?, ?)", mid, hid)
        return _advance(path, _mission(path, mid), now, "", False)


def active(path: str, uid: int) -> dict | None:
    r = db.one(path, "SELECT id FROM missions WHERE user_id = ? AND status IN ('active', 'asking') ORDER BY id DESC LIMIT 1", uid)
    return r and _mission(path, r["id"])


# ---------------------------------------------------------------------------- 병원 답 (대화 모델이 읽고 보고)
def _has_time(text: str, t: str) -> bool:
    """말에 그 시각이 있는가: 15:00, 15시, 3시, 세 시, 3시 반."""
    h, mi = int(t[:2]), int(t[3:])
    s, h12 = re.sub(r"\s+", "", text), h % 12 or 12
    hour = rf"(?<!\d)0?({h}|{h12})"
    tail = r"(?!\d|:[0-5]\d|시?반|시[0-5]?\d분?)" if not mi else ""
    words = rf"(?<![가-힣]){_HOUR[h12]}시|(?:오전|오후|에|일|요일|낮|저녁|,|\.){_HOUR[h12]}시"
    if not mi:
        return bool(re.search(rf"{hour}(:00|시){tail}", s) or re.search(rf"({words}){tail}", s))
    end = rf"(:{mi:02d}|시{mi}분?" + ("|시반" if mi == 30 else "") + ")"
    return bool(re.search(hour + end, s) or mi == 30 and re.search(rf"({words})(반|삼십분|30분)", s))


def _check_when(plan: dict, d: str, t: str, spoken: list[tuple[str, str]], offered: dict | None = None) -> None:
    own = re.compile(r"\d\s*시|\d:\d\d|[한두세네섯곱덟홉열]\s*시")  # 병원이 시각을 직접 말했으면 그 말만, '네 가능합니다' 면 우리가 물은 말과 함께 본다
    text = " ".join(said if own.search(said) else f"{said} {asked}" for said, asked in spoken)
    if not _has_time(text, t):
        raise ValueError(f"병원이 {t} 라고 말한 근거가 문구에 없습니다. 시각이 분명하지 않으면 result=question 으로 정확한 시각을 되물으세요")
    day = int(d[8:])
    days = {int(x) for x in re.findall(r"(?<!\d)(\d{1,2})\s*일(?!\s*(?:전|후|이내|간))", " ".join(said for said, _ in spoken))}
    sure = offered == {"date": d, "time": t}  # 우리가 그 일시를 적어 확정을 부탁한 데 대한 답
    if days and day not in days or not days and not sure and len({s["date"] for s in plan["slots"]}) > 1 and not re.search(rf"(?<!\d)0?{day}\s*일|/\s*0?{day}(?!\d)", text):
        raise ValueError(f"병원이 말한 날짜가 {d} 인지 분명하지 않습니다. result=question 으로 날짜와 시각을 되물으세요")


def _firm(spoken: list[tuple[str, str]]) -> bool:
    """분명한 확정인가. '네'만으로는 안 되고, 우리가 날짜와 시각을 적어 확정을 부탁한 말에 대한 '네'여야 한다."""
    for said, asked in spoken:
        if "확정" in asked and _YES.search(said) and not _HARD.search(said):
            return True
        if any(_FIRM.search(s) and not _NOT.search(s) for s in re.split(r"(?<=[.!?？。])\s+|\n", said)):
            return True
    return False


def safe_reply(text: str) -> str:
    text = (text or "").strip()
    if not text or len(text) > 300:
        raise ValueError("reply 는 1~300자의 한국어 답장이어야 합니다")
    if _PRIVATE.search(text):
        raise ValueError("연락처, 건강 정보, 결제·계좌에 관한 내용은 승인한 범위가 아닙니다. result=needs_patient 로 보고해 환자에게 물으세요 (연락처는 share_phone=true 로만 전합니다)")
    return text


def report(path: str, uid: int, rid: int, result: str, said: list[str], now: datetime, d: str | None = None, t: str | None = None, price: int | None = None,
           reply: str = "", share_phone: bool = False, note: str = "") -> dict:
    """병원의 답을 처리하고 다음 일을 한다. 돌려주는 say 는 환자에게 알릴 내용."""
    with _lock:
        got = of_request(path, rid)
        if not got or got[0]["user_id"] != uid:
            raise ValueError("맡긴 예약의 문의가 아닙니다. record_call_outcome 이나 record_hospital_fact 를 쓰세요")
        m, c = got
        if result not in RESULTS:
            raise ValueError(f"result 는 {', '.join(RESULTS)} 중 하나입니다")
        spoken = quotes._spoken(quotes.talk(path, rid), said)
        if m["status"] not in ("active", "asking") or c["state"] in ("passed", "confirmed"):
            return {"task": view(path, m), "say": "이미 끝났거나 다음 병원으로 넘어간 뒤에 온 답입니다. 내용을 알리고, 이 병원으로 하고 싶은지 환자에게 물으세요."}
        plan, patient, heard = m["plan"], _patient(path, m), _said(path, rid)
        if heard <= c["heard"]:
            raise ValueError("이미 보고한 답입니다. 병원의 새 답이 오면 다시 부르세요. 환자가 정한 것은 continue_booking_task 로 전합니다")
        words, note = " ".join(x for x, _ in spoken), (note or " / ".join(said))[:300]
        if result in ("confirmed", "offered"):
            if not d or not t:
                raise ValueError("confirmed 와 offered 에는 date 와 time 이 필요합니다. 정확한 시각이 없으면 question 으로 되물으세요")
            _check_when(plan, d, t, spoken, c["offered"])
            if not any(s["date"] == d and s["from"] <= t <= s["to"] for s in plan["slots"]):
                result, note = "other_times", f"{_day(d, t)} 제안. {note}"
            elif _MONEY.search(words) and not _FREE.search(words):
                result = "needs_patient"
            elif plan.get("max_price") and price and price > plan["max_price"]:
                result, note = "needs_patient", f"가격 {price:,}원이 정한 상한 {plan['max_price']:,}원을 넘음. {note}"

        def ask(why: str) -> dict:
            _set(path, c["id"], state="asking", heard=heard, note=why, due_at=_due(path, m, c["hospital_id"], now))
            db.run(path, "UPDATE missions SET status = 'asking' WHERE id = ?", m["id"])
            v = view(path, _mission(path, m["id"]))
            more = any(x["state"] == "next" for x in v["contacts"])
            return {"task": v, "say": "환자가 정해야 이어집니다. 병원의 말을 전하고 무엇을 정하면 되는지 하나만 물으세요. 답을 들으면 continue_booking_task 를 부릅니다."
                    + (f" {_kst(_due(path, m, c['hospital_id'], now))}까지 답이 없으면 다음 병원에 문의한다고 알리세요." if more else "")}

        if result == "confirmed" and _firm(spoken):
            out = {"result": "confirmed", "date": d, "time": t, "price": f"{price:,}원" if price else None, "interpreter": None, "notes": note[:200] or None}
            db.run(path, "UPDATE call_requests SET outcome = ? WHERE id = ?", json.dumps(out, ensure_ascii=False), rid)
            _set(path, c["id"], state="confirmed", heard=heard, due_at=None, offered={"date": d, "time": t}, note=note)
            _status(path, m["id"], "confirmed", {"hospital_id": c["hospital_id"], "hospital": c["hospital"], "request_id": f"C-{rid}", "date": d, "time": t, "price": price})
            return {"task": view(path, _mission(path, m["id"])), "say": "예약이 확정됐습니다. 병원, 날짜, 시각, 주소, 병원이 말한 가격과 조건을 알리세요. 전날과 당일에 다시 알려 준다고 하세요."}
        if result in ("confirmed", "offered"):
            if c["replies"] >= MAX_REPLIES:
                return ask(f"여러 번 부탁했지만 확정 답을 받지 못함. {note}")
            if not _send(path, m, c, closing_text(plan, patient, d, t), now, offered={"date": d, "time": t}, replies=c["replies"] + 1, note=f"{_day(d, t)} 가능하다고 해서 확정을 부탁함"):
                return ask(f"병원에 확정을 부탁하는 문자를 보내지 못함. {note}")
            return {"task": view(path, _mission(path, m["id"])), "say": f"병원이 {_day(d, t)}에 가능하다고 해서 확정을 부탁하는 문자를 보냈습니다. 아직 확정이 아니라고 알리세요. 환자가 할 일은 없습니다."}
        if result == "question":
            text = reply = safe_reply(reply)
            if share_phone:
                if not plan["share_phone"]:
                    return ask("병원이 연락처를 물음. 환자가 전달을 허락하지 않아 멈춤")
                if not patient.get("phone"):
                    return ask("병원이 연락처를 물었는데 프로필에 전화번호가 없음")
                text = f"{reply}\n연락처: {patient['phone']}"
            if c["replies"] >= MAX_REPLIES:
                return ask(f"문자가 여러 번 오갔지만 정해지지 않음. {note}")
            if not _send(path, m, c, text, now, replies=c["replies"] + 1, note=f"병원 질문에 답함: {reply[:150]}"):
                return ask(f"병원에 답장을 보내지 못함. {note}")
            return {"task": view(path, _mission(path, m["id"])), "say": "병원의 질문에 답했습니다. 무엇을 묻고 무엇이라 답했는지 한 문장으로 알리세요."}
        if result in ("other_times", "needs_patient"):
            return ask(note)
        if result == "waiting":
            _set(path, c["id"], state="waiting", channel="sms", heard=heard, note=note, due_at=_due(path, m, c["hospital_id"], now))
            return {"task": view(path, _mission(path, m["id"])), "say": "병원이 확인 중입니다. 짧게 알리세요."}
        _pass(path, m, {**c, "heard": heard}, now, f"예약할 수 없다고 함: {note}", False)
        _set(path, c["id"], heard=heard)
        v = _advance(path, m, now, f"{c['hospital']}은 예약할 수 없다고 했습니다", False)
        return {"task": v, "say": ("이 병원은 안 된다고 해서 다음 병원에 문의했습니다. 어느 병원인지 알리세요." if v["status"] == "active"
                                   else "맡은 병원이 모두 안 됐습니다. 병원마다의 결과를 알리고, 시간을 넓히거나 다른 병원을 찾아 다시 맡기겠는지 제안하세요.")}


# ---------------------------------------------------------------------------- 환자가 정한 것
def waiting_contact(m: dict, cs: list[dict]) -> dict | None:
    return next((c for c in cs if c["state"] in ("asking", "waiting", "heard")), None)


def text_for(path: str, uid: int, mid: int, action: str, d: str | None, t: str | None, reply: str) -> tuple[dict, dict, str]:
    """환자가 정한 대로 병원에 보낼 문안 (보내기 전 화면에서 확인받는다)."""
    m = _mission(path, mid, uid)
    c = m and m["status"] in ("active", "asking") and waiting_contact(m, _contacts(path, mid))
    if not c or not c["call_request_id"]:
        raise ValueError("진행 중인 맡긴 예약이 아닙니다")
    if action == "accept_time":
        if not d or not t:
            raise ValueError("date 와 time 이 필요합니다")
        return m, c, closing_text(m["plan"], _patient(path, m), d, t)
    if not reply.strip() or len(reply) > 300:
        raise ValueError("reply 는 1~300자의 한국어 답장이어야 합니다")
    return m, c, reply.strip()


def resume(path: str, uid: int, mid: int, action: str, now: datetime, d: str | None = None, t: str | None = None, reply: str = "", max_price: int | None = None) -> dict:
    with _lock:
        if action in ("accept_time", "answer"):
            m, c, text = text_for(path, uid, mid, action, d, t, reply)
            plan = m["plan"]
            if action == "accept_time" and not any(s["date"] == d and s["from"] <= t <= s["to"] for s in plan["slots"]):
                end = min(_dt(d, t) + timedelta(minutes=30), _dt(d, "23:59"))
                plan["slots"] = [{"date": d, "from": t, "to": f"{end:%H:%M}"}, *plan["slots"]][:3]
            if max_price:
                plan["max_price"] = max_price
            db.run(path, "UPDATE missions SET plan = ?, status = 'active' WHERE id = ?", json.dumps(plan, ensure_ascii=False), mid)
            extra = {"offered": {"date": d, "time": t}} if action == "accept_time" else {}
            if not _send(path, m, c, text, now, replies=0, note="환자가 정한 대로 병원에 답함", **extra):
                db.run(path, "UPDATE missions SET status = 'asking' WHERE id = ?", mid)
                raise ValueError("병원에 문자를 보내지 못했습니다. 다음 병원으로 넘어갈지 환자에게 물으세요 (action=next)")
            return view(path, _mission(path, mid))
        m = _mission(path, mid, uid)
        if not m or m["status"] not in ("active", "asking"):
            raise ValueError("진행 중인 맡긴 예약이 아닙니다")
        c = waiting_contact(m, _contacts(path, mid))
        if c:
            _pass(path, m, c, now, "환자가 진행하지 않기로 함" + (f" ({c['note']})" if c["note"] else ""), True)
        if action == "next":
            return _advance(path, m, now, "", False)
        _status(path, mid, "canceled")
        return view(path, _mission(path, mid))


# ---------------------------------------------------------------------------- 시간이 되면 스스로
def tick(path: str, now: datetime) -> int:
    """기다리던 것이 어떻게 됐는지 보고 다음 단계로 옮긴다. 옮긴 수를 돌려준다. 하나가 실패해도 나머지는 계속한다."""
    n = 0
    for r in db.rows(path, "SELECT id FROM missions WHERE status IN ('active', 'asking') ORDER BY id"):
        try:
            with _lock:
                n += _step(path, _mission(path, r["id"]), now)
        except Exception as e:
            print(f"[맡긴 예약 오류] #{r['id']}: {type(e).__name__}: {e}")
    return n


def _step(path: str, m: dict, now: datetime) -> int:
    if m["status"] not in ("active", "asking"):
        return 0
    c = waiting_contact(m, _contacts(path, m["id"]))
    if not c or not c["call_request_id"]:  # 옮기는 도중에 꺼졌다: 이어서 한다
        if c:
            _set(path, c["id"], state="next")
        _advance(path, m, now, "이어서 진행합니다", True)
        return 1
    if now >= _limit(m["plan"]):
        _pass(path, m, c, now, "희망 시간이 될 때까지 확정하지 못함" + (f" ({c['note']})" if c["note"] else ""), True)
        _advance(path, m, now, "희망 시간이 다 됐습니다", True)
        return 1
    rid, due = c["call_request_id"], _utc(c["due_at"]) if c["due_at"] else now
    if c["state"] != "heard" and _said(path, rid) > c["heard"]:
        _set(path, c["id"], state="heard", due_at=now + READ_AGAIN)
        return 1
    if c["state"] == "heard":
        if now < due:
            return 0
        if not db.run(path, "UPDATE agent_events SET attempts = 0 WHERE call_request_id = ? AND handled_at IS NULL", rid).rowcount \
                and not db.one(path, "SELECT 1 FROM agent_events WHERE call_request_id = ? AND handled_at IS NULL", rid):
            db.add_event(path, f"C-{rid}", f"{c['hospital']}의 답을 아직 처리하지 못했습니다", {"kind": "booking_task", "what": "read_reply", "request_id": f"C-{rid}"})
        _set(path, c["id"], due_at=now + READ_AGAIN)
        return 1
    if c["state"] == "asking":
        if now < due or not any(x["state"] == "next" for x in _contacts(path, m["id"])):  # 남은 병원이 없으면 희망 시간까지 환자를 기다린다
            return 0
        _pass(path, m, c, now, f"환자 답을 기다리다 넘어감: {c['note']}", True)
        _advance(path, m, now, f"{c['hospital']} 건은 답을 기다리다 시간이 지났습니다", True)
        return 1
    req = db.one(path, "SELECT status, note, next_at FROM call_requests WHERE id = ?", rid)
    why = None
    if c["channel"] == "call":
        if req["status"] == "queued" and req["next_at"] and now > _utc(req["next_at"]) + STUCK:
            why = "전화를 걸지 못함"
        elif req["status"] in ("failed", "blocked", "canceled"):
            why = "전화가 연결되지 않음"
        elif req["status"] == "done" or req["status"] == "calling" and now > due + STUCK:
            why = "통화했지만 답을 듣지 못함"
        if not why:
            return 0
        if req["status"] in ("queued", "calling"):
            db.run(path, "UPDATE call_requests SET status = 'canceled', note = ? WHERE id = ? AND status = 'queued'", why, rid)
    else:
        last = next((x for x in reversed(sms.thread(path, f"C-{rid}")) if x["direction"] == "out"), None)
        if last and last["status"] in ("failed", "blocked", "canceled"):
            why = "문자를 보내지 못함"
        elif now >= due and not (last and last["status"] in ("queued", "sending")):
            why = "문자에 답이 없음"
        if not why:
            return 0
        if at := _can_call(path, m, c, now):
            _call(path, m, c, now, at)
            _set(path, c["id"], note=f"{why}: 전화로 다시 문의")
            return 1
    _pass(path, m, c, now, why, True)
    _advance(path, m, now, f"{c['hospital']}과 연락이 되지 않았습니다 ({why})", True)
    return 1


def setup(path: str) -> None:
    for s in re.sub(r"--[^\n]*", "", MIGRATION.read_text(encoding="utf-8")).split(";\n"):
        if s.strip():
            db.run(path, s)


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(Path.cwd() / ".env")
    if sys.argv[1:] != ["--setup"]:
        sys.exit(__doc__)
    setup(os.getenv("MVP_DB") or "mysql:")
    print("만들었습니다.")
