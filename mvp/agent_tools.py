"""AI 에이전트 툴: 정의(TOOLS)와 실행(execute).

병원 기본 정보는 agent_data 샘플, 파트너 병원의 등록 정보·예약·대기·병원 알림은 partner(2단계 예약 시스템, MVP DB),
비파트너 AI 전화 요청은 MVP DB 의 requests 테이블을 쓴다.
"""

import json
import re
from datetime import date, datetime, timedelta
from urllib.parse import quote

from . import db, partner, sms
from .agent_data import AREA_ALIASES, HOSPITALS, PROCEDURE_CARDS
from .prompt import validate
from .worker import KST, iso, next_open


class ToolError(Exception):
    """Claude 에게 is_error 로 돌려줄 오류 (잘못된 인자, 허용되지 않는 동작)."""


def _str(inp: dict, key: str, required: bool = True) -> str | None:
    v = inp.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            raise ToolError(f"{key} 가 필요합니다")
        return None
    if not isinstance(v, str):
        raise ToolError(f"{key} 는 문자열이어야 합니다")
    return v.strip()


def _date(inp: dict, key: str, today: date, required: bool = True) -> date | None:
    s = _str(inp, key, required)
    if s is None:
        return None
    try:
        d = date.fromisoformat(s)
    except ValueError:
        raise ToolError(f"{key} 는 YYYY-MM-DD 형식이어야 합니다")
    if d < today:
        raise ToolError(f"{key} 가 지난 날짜입니다 (오늘 {today})")
    return d


def _merged(h: dict, ctx: dict) -> dict:
    """파트너 병원은 관리자 페이지에서 등록한 정보(시술·통역·프로필)를 덮어쓴다."""
    if not h["partner"]:
        return h
    p = partner.profile(ctx["db"], h)
    return {**h, "procedures": p["procedures"], "interpreter": p["interpreter"],
            "profile": {k: v for k, v in p.items() if k not in ("procedures", "interpreter", "times")}}


def _hospital(inp: dict, ctx: dict) -> dict:
    try:
        hid = int(inp.get("hospital_id"))
    except (TypeError, ValueError):
        raise ToolError("hospital_id 가 필요합니다")
    h = next((h for h in HOSPITALS if h["id"] == hid), None)
    if not h:
        raise ToolError(f"없는 병원입니다: {hid}")
    return _merged(h, ctx)


DAYS = "월화수목금토일"
CALL_SEC = 180  # 통화 최대 길이. 영업 종료 전에 끝날 수 있어야 발신


def _now(ctx: dict) -> datetime:
    return ctx["clock"]() if "clock" in ctx else datetime.now(KST)


def _kst(dt: datetime) -> str:
    dt = dt.astimezone(KST)
    return f"{dt:%Y-%m-%d %H:%M} ({DAYS[dt.weekday()]})"


def _hours_text(h: dict) -> str:
    hr = h["hours"]
    off = ", ".join(DAYS[int(x)] + "요일" for x in hr["closed_days"].split(",") if x.strip())
    return f"{hr['open_time']}~{hr['close_time']}" + (f", {off} 휴무" if off else "")


def _summary(h: dict, ctx: dict) -> dict:
    now = _now(ctx)
    nxt = next_open(h["hours"], now, CALL_SEC)
    return {**{k: h[k] for k in ("id", "name", "partner", "area", "address", "phone", "departments", "procedures", "interpreter")},
            "hours": _hours_text(h) + " (샘플)",
            "call_window": {"now": _kst(now), "open_now": bool(nxt and nxt <= now), "next_open": _kst(nxt) if nxt else None}}


def _booking_id(bid: str) -> int:
    if not bid.startswith("P-") or not bid[2:].isdigit():
        raise ToolError(f"파트너 예약 id 는 P-숫자입니다: {bid}")
    return int(bid[2:])


def _mine(ctx: dict, table: str, rid: int) -> bool:
    """로그인한 회원의 것인지. 회원이 없으면(CLI·테스트) 한 사람만 쓰므로 모두 허용."""
    uid = ctx.get("user_id")
    return uid is None or bool(db.one(ctx["db"], f"SELECT 1 FROM {table} WHERE id = ? AND user_id = ?", rid, uid))


def _booking(ctx: dict, bid: str) -> dict:
    b = partner.view(ctx["db"], _booking_id(bid))
    if not b or not _mine(ctx, "bookings", _booking_id(bid)):  # 남의 예약은 있는지조차 알리지 않는다
        raise ToolError(f"없는 예약입니다: {bid}")
    return b


def _call_request(ctx: dict, rid: str) -> dict:
    """본인의 AI 전화 요청(C-)과 그 병원."""
    r = db.one(ctx["db"], "SELECT r.id, r.hospital_id, h.name, h.phone FROM requests r JOIN hospitals h ON h.id = r.hospital_id WHERE r.id = ?",
               int(rid[2:]) if rid.startswith("C-") and rid[2:].isdigit() else -1)
    if not r or not _mine(ctx, "requests", r["id"]):
        raise ToolError(f"없는 AI 전화 요청입니다: {rid} (병원 문자는 AI 전화로 예약한 비파트너 병원 건만 보낼 수 있습니다)")
    return r


def send_hospital_message(inp, ctx):
    rid = _str(inp, "request_id")
    r = _call_request(ctx, rid)
    content = _str(inp, "content")
    if not ctx["approve"]({"name": r["name"], "phone": r["phone"]}, {"sms": content, "ref": rid}):
        return {"sent": False, "message": "사용자가 문자 발송을 확인하지 않았습니다. 보내지 않았습니다."}
    try:
        out = sms.send(ctx["db"], rid, {"id": r["hospital_id"], "phone": r["phone"]}, content, ctx.get("user_id"))
    except ValueError as e:
        raise ToolError(str(e))
    return {"request_id": rid, "hospital": r["name"], "status": out["status"], "message": SMS_STATUS[out["status"]]}


def get_hospital_messages(inp, ctx):
    rid = _str(inp, "request_id")
    r = _call_request(ctx, rid)
    return {"request_id": rid, "hospital": r["name"],
            "messages": [{"from": "우리" if m["direction"] == "out" else "병원", **{k: m[k] for k in ("content", "status", "created_at")}}
                         for m in sms.thread(ctx["db"], rid)]}


def list_my_bookings(inp, ctx):
    out = partner.my_bookings(ctx["db"], ctx.get("user_id"))
    for c in out["calls"]:
        c.pop("note", None)  # 내부 처리 메모는 get_request_status 로
    return {**out, "message": "이 회원의 예약(P-), AI 전화 요청(C-), 대기 등록입니다. 자세한 상태·통화 내용은 get_request_status 로 봅니다."
            if any(out.values()) else "이 회원의 예약·전화 요청·대기 등록이 없습니다."}


# ---------------------------------------------------------------------------- 툴 구현
def search_hospitals(inp, ctx):
    area, proc, lang = _str(inp, "area", False), _str(inp, "procedure", False), _str(inp, "language", False)
    name = (_str(inp, "name", False) or "").replace(" ", "")
    found = [h for h in (_merged(h, ctx) for h in HOSPITALS)
             if (not name or name in h["name"].replace(" ", "")) and (not area or area in h["area"] or AREA_ALIASES.get(area, "\0") in h["area"]) and (not proc or proc in h["procedures"])
             and (not lang or lang in h["interpreter"])]
    # 파트너 우선 노출은 법무 검토 전이라 이름순으로만 정렬
    return {"hospitals": [_summary(h, ctx) for h in sorted(found, key=lambda h: h["name"])],
            "note": "partner=false 인 병원은 등록 정보가 없어 가격·의료진·예약 가능 시간은 AI 전화로 문의해야 함"}


def get_hospital_profile(inp, ctx):
    h = _hospital(inp, ctx)
    if not h["partner"]:
        return {**_summary(h, ctx), "message": "병원이 등록한 정보가 없습니다. 가격·의료진·시간은 place_inquiry_call 로 문의해야 합니다."}
    return {**_summary(h, ctx), **h["profile"]}


def show_hospital_map(inp, ctx):
    h = _hospital(inp, ctx)
    if h.get("lat") is None or h.get("lng") is None:
        raise ToolError(f"{h['name']} 은 좌표 정보가 없어 지도를 띄울 수 없습니다. 주소로 안내하세요: {h['address']}")
    q = quote(f"{h['name']},{h['lat']},{h['lng']}", safe=",")
    return {"hospital_id": h["id"], "name": h["name"], "address": h["address"], "lat": h["lat"], "lng": h["lng"],
            "map_url": f"https://map.kakao.com/link/map/{q}", "directions_url": f"https://map.kakao.com/link/to/{q}",
            "message": "사용자 화면에 지도 카드를 띄웠습니다. 주소와 함께 짧게 안내하세요."}


def get_procedure_card(inp, ctx):
    name = _str(inp, "procedure")
    card = PROCEDURE_CARDS.get(name)
    if not card:
        raise ToolError(f"시술 카드가 없습니다: {name}. 있는 카드: {', '.join(PROCEDURE_CARDS)}")
    return {"procedure": name, **card, "label": "샘플 일반 정보 (의료 자문 검수 전)"}


def plan_itinerary(inp, ctx):
    today = ctx["today"]
    procs = inp.get("procedures")
    if not isinstance(procs, list) or not procs or not all(isinstance(p, str) for p in procs):
        raise ToolError("procedures 는 시술 이름 목록이어야 합니다")
    start = _date(inp, "stay_from", date.min, required=True)
    end = _date(inp, "stay_to", today, required=True)
    if end < start:
        raise ToolError("stay_to 가 stay_from 보다 빠릅니다")
    first = max(start, today)
    plan = []
    for p in procs:
        card = PROCEDURE_CARDS.get(p)
        if not card:
            plan.append({"procedure": p, "error": "시술 카드 없음"})
            continue
        latest = end - timedelta(days=card["downtime_days"] + 1)  # 출국 전날까지 회복이 끝나도록
        plan.append({"procedure": p, "downtime_days": card["downtime_days"],
                     "earliest": first.isoformat(), "latest_recommended": latest.isoformat(),
                     "fits": latest >= first})
    return {"stay": f"{start}~{end}", "plan": plan,
            "note": "회복 기간이 출국 전에 끝나도록 계산한 샘플 기준. 실제 일정은 병원 상담으로 확정"}


def get_slots(inp, ctx):
    h = _hospital(inp, ctx)
    d = _date(inp, "date", ctx["today"])
    if not h["partner"]:
        raise ToolError("비파트너 병원은 예약 가능 시간을 조회할 수 없습니다. 사용자의 희망 시간을 받아 place_inquiry_call 을 쓰세요.")
    return {"hospital": h["name"], "date": d.isoformat(), "available": partner.available(ctx["db"], h["id"], d.isoformat())}


def request_booking(inp, ctx):
    h = _hospital(inp, ctx)
    if not h["partner"]:
        raise ToolError("비파트너 병원은 예약 시스템이 없습니다. place_inquiry_call 을 쓰세요.")
    proc, d, t = _str(inp, "procedure"), _date(inp, "date", ctx["today"]), _str(inp, "time")
    if proc not in h["procedures"]:
        raise ToolError(f"{h['name']} 에서 하지 않는 시술입니다: {proc}")
    answers = inp.get("answers") or {}
    if not isinstance(answers, dict):
        raise ToolError("answers 는 객체여야 합니다")
    fields = h["profile"]["required_fields"]
    answered = {f["key"]: str(answers.get(f["key"]) or "").strip()[:300] for f in fields}
    missing = [f["label"] for f in fields if not f.get("optional") and not answered[f["key"]]]
    if missing:
        raise ToolError(f"병원이 요구한 항목을 먼저 사용자에게 물어보세요: {', '.join(missing)}")
    if any(f["sensitive"] and answered[f["key"]] for f in fields) and inp.get("sensitive_consent") is not True:
        raise ToolError("민감정보(건강 정보) 항목이 있어 사용자의 별도 동의가 필요합니다. 동의를 받은 뒤 sensitive_consent=true 로 다시 요청하세요.")
    answers = {k: v for k, v in answered.items() if v}  # 병원이 물은 항목 중 답한 것만 전달
    try:
        b = partner.create_booking(ctx["db"], h, proc, d.isoformat(), t, answers, inp.get("sensitive_consent") is True, ctx["patient"],
                                   ctx.get("user_id"))
    except ValueError as e:
        raise ToolError(str(e))
    return {**b, "message": "예약 요청이 병원 관리자 페이지의 외국인 예약 목록으로 들어갔습니다. 확정은 병원이 하며, 결과는 get_request_status 로 확인합니다."}


def _save_hospital(path: str, h: dict) -> None:
    hr = h["hours"]
    db.run(path, "INSERT INTO hospitals (id, name, phone, open_time, close_time, closed_days, source) VALUES (?, ?, ?, ?, ?, ?, '에이전트 샘플') "
                 "ON CONFLICT(id) DO UPDATE SET name = excluded.name, phone = excluded.phone, open_time = excluded.open_time, "
                 "close_time = excluded.close_time, closed_days = excluded.closed_days",  # 수신거부(opted_out)는 그대로 둔다
           h["id"], h["name"], h["phone"], hr["open_time"], hr["close_time"], hr["closed_days"])


def send_inquiry_sms(inp, ctx):
    h = _hospital(inp, ctx)
    if h["partner"]:
        raise ToolError("파트너 병원은 get_hospital_profile·get_slots·request_booking 으로 처리하세요.")
    proc, content = _str(inp, "procedure"), _str(inp, "content")
    if not ctx["approve"]({"name": h["name"], "phone": h["phone"]}, {"sms": content, "ref": "새 문자 문의"}):
        return {"sent": False, "message": "사용자가 문자 발송을 확인하지 않았습니다. 보내지 않았습니다."}
    path = ctx["db"]
    _save_hospital(path, h)
    # status 'sms': 발신 워커는 queued 만 집으므로 전화가 걸리지 않는다
    rid = db.run(path, "INSERT INTO requests (hospital_id, payload, status, user_id) VALUES (?, ?, 'sms', ?)", h["id"],
                 json.dumps({"procedure": proc, "purpose": "문자 문의", "slots": []}, ensure_ascii=False), ctx.get("user_id")).lastrowid
    try:
        out = sms.send(path, f"C-{rid}", h, content, ctx.get("user_id"))
    except ValueError as e:
        db.run(path, "DELETE FROM requests WHERE id = ?", rid)
        raise ToolError(str(e))
    if out["status"] == "blocked":
        db.run(path, "UPDATE requests SET status = 'blocked', note = 'ALLOWED_TEST_NUMBERS 에 없는 번호' WHERE id = ?", rid)
    return {"request_id": f"C-{rid}", "hospital": h["name"], "status": out["status"], "message": SMS_STATUS[out["status"]]}


SMS_STATUS = {"mock": "모의 발송으로 기록했습니다(SMS_MODE=kat 이 아니라 실제로 보내지 않음).",
              "blocked": "테스트 허용 번호가 아니어서 보내지 않았습니다(ALLOWED_TEST_NUMBERS).",
              "sent": "병원에 문자를 보냈습니다. 답장이 오면 알려 드립니다."}


def place_inquiry_call(inp, ctx):
    h = _hospital(inp, ctx)
    if h["partner"]:
        raise ToolError("파트너 병원은 get_hospital_profile·get_slots·request_booking 으로 처리하세요. 시스템으로 처리할 수 없는 예외 건만 전화합니다.")
    slots = inp.get("slots")
    if re.search(r"\d[\d\- ]{6,}\d|@", str(inp.get("notes") or "")):  # 연락처는 병원이 물을 때만 말하도록 프로필로만 전달
        raise ToolError("notes 에 전화번호·이메일을 넣지 마세요. 연락처는 병원이 물어볼 때만 통화 AI 가 프로필에서 답합니다.")
    data = {"hospital_id": h["id"], "procedure": _str(inp, "procedure"), "purpose": inp.get("purpose") or "상담 예약",
            "need_interpreter": bool(inp.get("need_interpreter", True)), "notes": inp.get("notes") or "",
            "patient": ctx["patient"], "slots": slots}
    try:
        req = validate(data, ctx["today"])
    except ValueError as e:
        raise ToolError(str(e))
    dial = _dial_at(h, inp, ctx, req)
    if not ctx["approve"](h, {**req, "dial_at": _kst(dial)}):
        return {"approved": False, "message": "사용자가 AI 전화 발신을 승인하지 않았습니다. 전화를 걸지 않았습니다."}
    path = ctx["db"]
    _save_hospital(path, h)
    cur = db.run(path, "INSERT INTO requests (hospital_id, payload, status, approved_at, next_at, user_id) VALUES (?, ?, 'queued', datetime('now'), ?, ?)",
                 h["id"], json.dumps(req, ensure_ascii=False), iso(dial), ctx.get("user_id"))
    return {"request_id": f"C-{cur.lastrowid}", "status": "queued", "dial_at": _kst(dial),
            "message": f"AI 전화 요청이 발신 대기열에 들어갔습니다. {_kst(dial)}에 발신합니다. 결과는 get_request_status 로 확인합니다."}


def _dial_at(h: dict, inp: dict, ctx: dict, req: dict) -> datetime:
    """발신 시각: 에이전트가 정한 call_at, 없으면 지금. 영업시간 밖이면 에이전트가 시각을 정하도록 오류로 돌려준다."""
    now, hours = _now(ctx), _hours_text(h)
    raw = _str(inp, "call_at", False)
    if raw is None:
        if next_open(h["hours"], now, CALL_SEC) == now:
            return now
        nxt = next_open(h["hours"], now, CALL_SEC)
        raise ToolError(f"지금({_kst(now)})은 {h['name']} 영업시간({hours})이 아니라 전화를 받지 않습니다. "
                        f"다음 영업 시작은 {_kst(nxt) if nxt else '없음'} 입니다. 언제 걸지 정해 call_at 으로 다시 요청하고, 사용자에게 이유와 시각을 알리세요.")
    try:
        at = datetime.fromisoformat(raw).replace(tzinfo=KST)
    except ValueError:
        raise ToolError("call_at 은 'YYYY-MM-DD HH:MM' (한국 시간) 형식입니다")
    if at < now - timedelta(minutes=1):
        raise ToolError(f"call_at 이 지난 시각입니다 (지금 {_kst(now)})")
    if next_open(h["hours"], at, CALL_SEC) != at:
        raise ToolError(f"call_at {_kst(at)} 은 영업시간({hours}) 밖이거나 통화가 마감 전에 끝나지 않습니다")
    first = min(datetime.fromisoformat(f"{s['date']} {s['from']}").replace(tzinfo=KST) for s in req["slots"])
    if at >= first - timedelta(hours=1):
        raise ToolError(f"call_at 은 첫 희망 시간({_kst(first)})보다 1시간 이상 앞서야 합니다. 그 뒤에 문의하면 늦습니다")
    return max(at, now)


def get_request_status(inp, ctx):
    rid = _str(inp, "request_id")
    if rid.startswith("P-"):
        return _booking(ctx, rid)
    if not rid.startswith("C-") or not rid[2:].isdigit():
        raise ToolError("request_id 는 P-숫자(파트너 예약) 또는 C-숫자(AI 전화 요청)입니다")
    r = db.one(ctx["db"], "SELECT id, status, note, attempts, outcome, next_at FROM requests WHERE id = ?", int(rid[2:]))
    if not r or not _mine(ctx, "requests", r["id"]):
        raise ToolError(f"없는 요청입니다: {rid}")
    call = db.one(ctx["db"], "SELECT status, transcript FROM calls WHERE request_id = ? ORDER BY id DESC LIMIT 1", r["id"])
    lines = json.loads(call["transcript"]) if call and call["transcript"] else []
    return {"request_id": rid, "status": r["status"], "note": r["note"], "attempts": r["attempts"],
            "dial_at": _kst(datetime.fromisoformat(r["next_at"])) if r["status"] == "queued" and r["next_at"] else None,
            "last_call": call["status"] if call else None, "outcome": json.loads(r["outcome"]) if r["outcome"] else None,
            "transcript": [f"{'AI' if ln.get('role') == 'agent' else '병원'}: {ln.get('text')}" for ln in lines]}


OUTCOMES = {"confirmed": "병원이 날짜·시각을 분명히 확정함", "not_available": "희망 시간에 안 됨 (병원이 다른 시간을 알려 줬으면 notes 에)",
            "unclear": "확정 여부가 분명하지 않음"}


def record_call_outcome(inp, ctx):
    rid = _str(inp, "request_id")
    r = db.one(ctx["db"], "SELECT id, status FROM requests WHERE id = ?", int(rid[2:]) if rid.startswith("C-") and rid[2:].isdigit() else -1)
    if not r or not _mine(ctx, "requests", r["id"]):
        raise ToolError(f"없는 AI 전화 요청입니다: {rid}")
    if r["status"] not in ("done", "sms"):
        raise ToolError(f"통화가 끝났거나 문자로 문의한 요청만 기록할 수 있습니다 (상태: {r['status']})")
    result = _str(inp, "result")
    if result not in OUTCOMES:
        raise ToolError(f"result 는 {', '.join(OUTCOMES)} 중 하나입니다")
    d = _date(inp, "date", ctx["today"], result == "confirmed")
    t = _str(inp, "time", result == "confirmed")
    if t is not None and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
        raise ToolError("time 은 HH:MM 형식의 정확한 시각이어야 합니다 (범위가 아니라). 통화에서 시각이 정해지지 않았으면 result=unclear 로 기록하세요.")
    out = {"result": result, "date": d.isoformat() if d else None, "time": t,
           **{k: (_str(inp, k, False) or "")[:200] or None for k in ("price", "interpreter", "notes")}}
    db.run(ctx["db"], "UPDATE requests SET outcome = ? WHERE id = ?", json.dumps(out, ensure_ascii=False), r["id"])
    return {"request_id": rid, "outcome": out, "message": "통화 결과를 기록했습니다. '내 예약'에 반영됩니다."}


def change_or_cancel(inp, ctx):
    bid, action = _str(inp, "booking_id"), _str(inp, "action")
    if action not in ("change", "cancel"):
        raise ToolError("action 은 change 또는 cancel 입니다")
    if bid.startswith("C-"):
        r = db.one(ctx["db"], "SELECT id, status FROM requests WHERE id = ?", int(bid[2:]) if bid[2:].isdigit() else -1)
        if not r:
            raise ToolError(f"없는 요청입니다: {bid}")
        if action == "change":
            raise ToolError("비파트너 병원 예약 변경은 새 AI 전화가 필요합니다. 사용자에게 새 희망 시간을 받아 place_inquiry_call 을 다시 요청하세요.")
        cur = db.run(ctx["db"], "UPDATE requests SET status = 'canceled', note = '사용자 취소' WHERE id = ? AND status IN ('draft', 'queued')", r["id"])
        if not cur.rowcount:
            raise ToolError(f"이미 통화가 진행됐거나 끝난 요청입니다 (상태: {r['status']}). 병원에 잡힌 예약 취소는 새 AI 전화가 필요합니다.")
        return {"request_id": bid, "status": "canceled", "message": "발신 전이라 전화 없이 취소했습니다."}
    _booking(ctx, bid)
    try:
        if action == "cancel":
            b = partner.user_cancel(ctx["db"], _booking_id(bid))
            return {**b, "message": "취소했습니다. 병원 관리자 페이지에 바로 반영됩니다."}
        d, t = _date(inp, "new_date", ctx["today"]), _str(inp, "new_time")
        b = partner.user_change(ctx["db"], _booking_id(bid), d.isoformat(), t)
    except ValueError as e:
        raise ToolError(str(e))
    return {**b, "message": "변경 요청을 병원에 전달했습니다. 병원이 다시 확정해야 합니다."}


def join_waitlist(inp, ctx):
    h = _hospital(inp, ctx)
    if not h["partner"]:
        raise ToolError("대기 등록은 예약 시스템이 있는 파트너 병원만 가능합니다.")
    d, proc = _date(inp, "date", ctx["today"]), _str(inp, "procedure")
    if proc not in h["procedures"]:
        raise ToolError(f"{h['name']} 에서 하지 않는 시술입니다: {proc}")
    w = partner.add_waitlist(ctx["db"], h, d.isoformat(), proc, ctx["patient"], ctx.get("user_id"))
    return {**w, "message": "대기 등록했습니다. 그날 자리가 나면 알림이 갑니다."}


def notify_hospital(inp, ctx):
    bid = _str(inp, "booking_id")  # 파트너 예약만: 비파트너는 MVP 범위 밖
    _booking(ctx, bid)
    kind = _str(inp, "kind")
    if kind not in ("late", "arrived", "other"):
        raise ToolError("kind 는 late, arrived, other 중 하나입니다")
    try:
        return partner.add_notice(ctx["db"], _booking_id(bid), kind, inp.get("minutes"), _str(inp, "message", False) or "")
    except ValueError as e:
        raise ToolError(str(e))


def get_visit_guide(inp, ctx):
    b = _booking(ctx, _str(inp, "booking_id"))  # 파트너 예약만: 병원이 관리자 페이지에서 등록한 안내
    when = _str(inp, "when", False) or None
    if when and when not in partner.GUIDE_WHEN:
        raise ToolError(f"when 은 {', '.join(partner.GUIDE_WHEN)} 중 하나입니다")
    p = partner.profile(ctx["db"], partner._partner(b["hospital_id"]))
    items = partner.guides_for(p, b["procedure"], when)
    return {"booking_id": b["id"], "hospital": b["hospital"], "procedure": b["procedure"], "date": b["date"], "time": b["time"],
            "when": when, "guides": items,
            "message": "병원이 등록한 안내입니다. 내용을 바꾸거나 덧붙이지 말고 환자 언어로 옮겨 전하세요." if items
            else "이 시점에 병원이 등록한 안내가 없습니다. 없는 안내를 지어내지 마세요."}


def escalate_red_flag(inp, ctx):
    symptom = _str(inp, "symptom")
    bid = str(inp.get("booking_id") or "")
    b = partner.view(ctx["db"], int(bid[2:])) if bid.startswith("P-") and bid[2:].isdigit() and _mine(ctx, "bookings", int(bid[2:])) else None
    h = next((h for h in HOSPITALS if b and h["id"] == b["hospital_id"]), None)
    ctx["escalations"].append(symptom)
    return {"emergency_number": "119 (한국 응급 전화)",
            "hospital_contact": {"name": h["name"], "phone": h["phone"]} if h else None,
            "instruction": "증상이 심하거나 빠르게 나빠지면 즉시 119 에 전화하거나 가까운 응급실로 가도록 안내. 진단이나 약 복용 지시는 하지 않음.",
            "logged": True}


FUNCS = {f.__name__: f for f in (search_hospitals, get_hospital_profile, show_hospital_map, get_procedure_card, plan_itinerary, get_slots,
                                 request_booking, place_inquiry_call, send_inquiry_sms, list_my_bookings, get_request_status, record_call_outcome, change_or_cancel,
                                 join_waitlist, notify_hospital, get_visit_guide, send_hospital_message, get_hospital_messages, escalate_red_flag)}


def execute(name: str, inp: dict, ctx: dict) -> tuple[str, bool]:
    """(결과 JSON 문자열, 오류 여부)"""
    f = FUNCS.get(name)
    if not f:
        return json.dumps({"error": f"없는 툴: {name}"}, ensure_ascii=False), True
    try:
        return json.dumps(f(inp if isinstance(inp, dict) else {}, ctx), ensure_ascii=False), False
    except ToolError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False), True


# ---------------------------------------------------------------------------- 툴 정의 (Claude 에게 보내는 스키마)
def _obj(props: dict, required: list) -> dict:
    return {"type": "object", "properties": props, "required": required}


S = {"type": "string"}
HID = {"type": "integer", "description": "search_hospitals 결과의 병원 id"}
DATE = {"type": "string", "description": "YYYY-MM-DD"}

TOOLS = [
    {"name": "search_hospitals",
     "description": "이름·지역·시술·통역 언어로 병원을 찾는다. 사용자가 병원 이름을 말하면 name 만 넣어 찾는다(통역 필요 여부는 전화로 확인할 수 있으므로 language 로 거르지 않는다). 사용자가 어디서 받을 수 있는지, 어떤 병원이 있는지 물을 때, 또는 병원을 아직 정하지 않았을 때 먼저 호출한다. 결과의 partner 값으로 이후 경로(파트너: 예약 시스템, 비파트너: AI 전화)가 정해진다.",
     "input_schema": _obj({"name": {**S, "description": "병원 이름 (사용자가 병원을 이름으로 말했을 때. 다른 조건 없이 이름만으로 찾는다)"},
                           "area": {**S, "description": "지역 (예: 강남, 명동, 홍대, 서초구, 신사동)"},
                           "procedure": {**S, "description": "시술 이름 (예: 리쥬란)"},
                           "language": {**S, "description": "통역이 필요한 언어 (예: 영어)"}}, [])},
    {"name": "get_hospital_profile",
     "description": "병원이 직접 등록한 가격·패키지·담당 의료진·유의사항·준비물·취소 정책·예약 전 필요한 항목을 가져온다. 특정 병원의 가격, 누가 시술하는지, 준비물, 취소 규정을 물을 때, 그리고 파트너 병원에 예약하기 전에 반드시 호출한다. 여기 있는 정보로 답할 수 있으면 전화하지 않는다.",
     "input_schema": _obj({"hospital_id": HID}, ["hospital_id"])},
    {"name": "show_hospital_map",
     "description": "병원 위치를 지도로 보여 준다. 사용자가 병원이 어디인지, 위치·주소·가는 길을 물을 때 호출한다. 사용자 화면에 카카오맵 지도 카드(마커, 길찾기 링크)가 뜬다.",
     "input_schema": _obj({"hospital_id": HID}, ["hospital_id"])},
    {"name": "get_procedure_card",
     "description": "시술의 일반 설명·회복 기간·주의사항(검수된 일반 지식)을 가져온다. 특정 병원과 무관하게 시술이 무엇인지, 회복이 얼마나 걸리는지, 고민에 어떤 시술이 있는지 물을 때 호출한다. 병원별 정보가 있으면 그것이 우선이다.",
     "input_schema": _obj({"procedure": {**S, "description": "시술 이름"}}, ["procedure"])},
    {"name": "plan_itinerary",
     "description": "체류 기간 안에서 시술별 회복 기간을 고려해 언제까지 받아야 하는지 계산한다. 사용자가 며칠 머무는 동안 무엇을 받을 수 있는지, 일정 짜기를 요청할 때 호출한다.",
     "input_schema": _obj({"procedures": {"type": "array", "items": S, "description": "시술 이름 목록"},
                           "stay_from": {**DATE, "description": "입국일 YYYY-MM-DD"},
                           "stay_to": {**DATE, "description": "출국일 YYYY-MM-DD"}}, ["procedures", "stay_from", "stay_to"])},
    {"name": "get_slots",
     "description": "파트너 병원의 실제 예약 가능 시간을 날짜별로 조회한다. 파트너 병원 예약·변경 전에 호출한다. 비파트너 병원에는 쓰지 않는다.",
     "input_schema": _obj({"hospital_id": HID, "date": DATE}, ["hospital_id", "date"])},
    {"name": "request_booking",
     "description": "파트너 병원에 예약을 요청한다(병원이 확정). 사용자가 날짜·시간을 고르고 예약을 원한다고 확인한 뒤에만 호출한다. 병원이 지정한 required_fields 를 먼저 사용자에게 물어 answers 에 넣고(optional=true 인 추가 사항은 한 번 묻되 답하지 않아도 된다), 민감정보 항목이 있으면 별도 동의를 받아 sensitive_consent=true 로 보낸다.",
     "input_schema": _obj({"hospital_id": HID, "procedure": S, "date": DATE, "time": {**S, "description": "HH:MM (get_slots 결과 중 하나)"},
                           "answers": {"type": "object", "description": "required_fields 의 key: 사용자 답변"},
                           "sensitive_consent": {"type": "boolean", "description": "민감정보 수집에 사용자가 동의했으면 true"}},
                          ["hospital_id", "procedure", "date", "time"])},
    {"name": "place_inquiry_call",
     "description": "비파트너 병원에 AI 전화로 문의·예약을 요청한다(통화료 발생, 실행 전 앱에서 사용자 승인). 비파트너 병원의 가격·예약 가능 여부·통역 여부를 알아야 하거나 예약을 원할 때, 사용자에게 희망 시간 1~3개를 받은 뒤 호출한다. 파트너 병원에는 쓰지 않는다. 여러 병원 문의는 병원마다 한 번씩 호출한다.",
     "input_schema": _obj({"hospital_id": HID, "procedure": S,
                           "purpose": {**S, "description": "예: 상담 예약, 가격 문의"},
                           "slots": {"type": "array", "description": "희망 시간 1~3순위",
                                     "items": _obj({"date": DATE, "from": {**S, "description": "HH:MM"}, "to": {**S, "description": "HH:MM"}}, ["date", "from", "to"])},
                           "need_interpreter": {"type": "boolean"},
                           "notes": {**S, "description": "병원에 전할 참고 사항 (100자 이내, 건강 정보·연락처 제외. 희망 시간·통역은 다른 칸에 이미 있으니 반복하지 않는다)"},
                           "call_at": {**S, "description": "발신 시각 'YYYY-MM-DD HH:MM' (한국 시간). 병원의 hours·call_window 를 보고 에이전트가 정한다. 지금 영업 중이고 바로 걸 거면 비운다"}},
                          ["hospital_id", "procedure", "slots"])},
    {"name": "send_inquiry_sms",
     "description": "비파트너 병원에 서비스 번호로 문자 문의(가격, 예약 가능 시간, 통역, 예약 요청)를 보낸다. 급하지 않거나, 영업시간 밖이거나, 사용자가 문자를 원하거나, 질문이 간단할 때 전화 대신 쓴다. 보내기 전에 앱에서 사용자가 문안을 확인한다. 병원 답장은 '병원 문자 도착' 이벤트로 온다. 병원이 읽으므로 한국어 존댓말로 쓰고, 외국인 환자 대신 보내는 AI 컨시어지라고 밝힌다. 환자 전화번호·이메일·건강 정보는 넣지 않는다.",
     "input_schema": _obj({"hospital_id": HID, "procedure": S,
                           "content": {**S, "description": "병원에 보낼 문자 (500자 이내, 한국어). 희망 날짜·시간이 있으면 넣는다"}},
                          ["hospital_id", "procedure", "content"])},
    {"name": "list_my_bookings",
     "description": "지금 사용자(로그인한 회원)의 파트너 예약(P-), AI 전화 요청(C-), 빈자리 대기 등록 목록을 가져온다. 사용자가 자기 예약을 묻는데 예약번호를 모를 때(새 대화를 시작했을 때 등) 먼저 호출한다.",
     "input_schema": _obj({}, [])},
    {"name": "get_request_status",
     "description": "예약·문의 요청의 현재 상태를 확인한다. P-로 시작하면 파트너 예약, C-로 시작하면 AI 전화 요청이다. 사용자가 예약이 어떻게 됐는지, 전화 결과가 나왔는지 물을 때 호출한다.",
     "input_schema": _obj({"request_id": S}, ["request_id"])},
    {"name": "record_call_outcome",
     "description": "AI 전화가 끝난 뒤 get_request_status 의 대화 기록을 읽고, 통화로 알아낸 결과를 기록한다. 문자 문의(send_inquiry_sms)는 병원 답장(get_hospital_messages)을 읽고 같은 기준으로 기록한다. 통화 결과 이벤트를 받으면 사용자에게 알리기 전에 호출한다. 병원이 날짜와 정확한 시각을 분명히 확정한 경우에만 confirmed 로 기록한다. AI 쪽이 '확정되었다'고 말한 것이나 병원의 '네' 한마디만으로는 확정이 아니다(unclear). 대화 기록에 없는 값은 지어내지 말고 비워 둔다.",
     "input_schema": _obj({"request_id": {**S, "description": "C-숫자"},
                           "result": {"type": "string", "enum": list(OUTCOMES), "description": "; ".join(f"{k}: {v}" for k, v in OUTCOMES.items())},
                           "date": {**DATE, "description": "확정된 날짜 YYYY-MM-DD (confirmed 일 때 필수)"},
                           "time": {**S, "description": "확정된 정확한 시각 HH:MM (confirmed 일 때 필수)"},
                           "price": {**S, "description": "병원이 말한 가격 그대로. 안 나왔으면 비움"},
                           "interpreter": {**S, "description": "통역 가능 여부에 대한 병원 답. 안 나왔으면 비움"},
                           "notes": {**S, "description": "병원이 알려 준 다른 가능 시간, 준비물 등"}}, ["request_id", "result"])},
    {"name": "change_or_cancel",
     "description": "예약 시간을 바꾸거나 취소한다. 사용자가 변경·취소를 원한다고 확인한 뒤 호출한다. 파트너 예약 변경 전에는 get_slots 로 새 시간을 확인한다.",
     "input_schema": _obj({"booking_id": S, "action": {"type": "string", "enum": ["change", "cancel"]},
                           "new_date": DATE, "new_time": {**S, "description": "HH:MM"}}, ["booking_id", "action"])},
    {"name": "join_waitlist",
     "description": "파트너 병원에서 원하는 날짜에 자리가 나면 알림을 받도록 대기 등록한다. 원하는 시간이 꽉 찼고 사용자가 기다리겠다고 할 때 호출한다.",
     "input_schema": _obj({"hospital_id": HID, "date": DATE, "procedure": S}, ["hospital_id", "date", "procedure"])},
    {"name": "notify_hospital",
     "description": "방문 당일 병원에 지각·도착 등을 알린다. 사용자가 늦는다, 도착했다고 전해 달라고 할 때 호출한다. 파트너 예약(P-)만 가능하다.",
     "input_schema": _obj({"booking_id": S, "kind": {"type": "string", "enum": ["late", "arrived", "other"]},
                           "minutes": {"type": "integer", "description": "늦는 시간(분)"},
                           "message": S}, ["booking_id", "kind"])},
    {"name": "get_visit_guide",
     "description": "파트너 병원이 예약 후 환자에게 전하라고 등록한 안내(준비물, 오시는 길, 당일 유의사항, 시술 후 관리, 취소·변경)를 가져온다. 예약 확정·리마인더·경과 확인 이벤트를 받았을 때 그 시점(when)으로 호출하고, 환자가 예약한 병원의 안내를 다시 물을 때 when 없이 호출한다. 파트너 예약(P-)만 가능하다.",
     "input_schema": _obj({"booking_id": S, "when": {"type": "string", "enum": list(partner.GUIDE_WHEN),
                           "description": "confirmed=확정 직후, remind_eve=전날, remind_day=당일, after_d1=다음 날, after_d3=3일째. 비우면 전체"}},
                          ["booking_id"])},
    {"name": "send_hospital_message",
     "description": "AI 전화로 예약한 비파트너 병원(C-)에 서비스 번호로 문자를 보낸다. 예약이 확정된 뒤 시술 전 안내(준비물, 예약금, 주의사항, 취소 규정)를 요청하거나, 병원 문자에 답할 때 쓴다. 보내기 전에 앱에서 사용자가 문안을 확인한다. 병원이 읽으므로 한국어 존댓말로, 환자 이름·시술·예약 일시를 넣어 어느 건인지 알 수 있게 쓴다. 환자 전화번호·이메일·건강 정보는 넣지 않는다.",
     "input_schema": _obj({"request_id": S, "content": {**S, "description": "병원에 보낼 문자 (500자 이내, 한국어)"}}, ["request_id", "content"])},
    {"name": "get_hospital_messages",
     "description": "비파트너 병원(C-)과 주고받은 문자 기록을 가져온다. 병원 문자 도착 이벤트, 비파트너 예약의 리마인더, 사용자가 병원 안내를 다시 물을 때 호출한다.",
     "input_schema": _obj({"request_id": S}, ["request_id"])},
    {"name": "escalate_red_flag",
     "description": "심한 통증, 출혈, 고열, 호흡 곤란, 심한 붓기·발진 등 위험 신호가 있으면 다른 어떤 답변보다 먼저 호출해 응급 연락처와 시술 병원 연락처를 받는다. 진단하지 않는다.",
     "input_schema": _obj({"symptom": {**S, "description": "사용자가 말한 증상 그대로"},
                           "booking_id": {**S, "description": "관련 예약이 있으면 P-/C- id"}}, ["symptom"])},
]
assert {t["name"] for t in TOOLS} == set(FUNCS), "툴 정의와 구현이 어긋남"
