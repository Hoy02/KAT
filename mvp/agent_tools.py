"""AI 에이전트 툴: 정의(TOOLS)와 실행(execute).

병원 기본 정보·시술 카드는 MySQL 의 hospitals·procedures, 파트너 병원의 등록 정보·예약·대기·병원 알림은 partner(2단계 예약 시스템),
비파트너 AI 전화 요청은 call_requests 테이블을 쓴다.
"""

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import date, datetime, timedelta
from urllib.parse import quote

from . import assistant, db, details, homepage, hospitals, hours, images, mission, partner, prices, quotes, sms, verify
from .agent_data import AREA_ALIASES, AREA_DONGS
from .prompt import validate
from .schedule import KST, iso, next_open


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
    h = hospitals.get(ctx["db"], hid)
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
    if not hr["known"]:
        return "확인되지 않음"
    groups: dict[tuple, list[int]] = {}
    for wd, row in hr["days"].items():
        groups.setdefault(tuple(row), []).append(wd)
    parts = [("" if len(groups) == 1 else "·".join(DAYS[w] for w in wds) + " ") + f"{a}~{b}" + (f" (점심 {c}~{d})" if c else "")
             for (a, b, c, d), wds in groups.items()]
    off = ", ".join(DAYS[w] + "요일" for w in range(7) if w not in hr["days"])
    return ", ".join(parts) + (f", {off} 휴무" if off else "")


def _hours_source(h: dict) -> str:
    hr = h["hours"]
    if not hr["known"]:
        return ""
    if not hr["checked_at"]:
        return " (샘플)"
    day = datetime.fromisoformat(hr["checked_at"]).astimezone(KST).date()
    return f" ({'병원에 직접' if hr['source'] == 'hospital' else '웹에서'} {day} 확인{', 출처끼리 달라 겹치는 시간만' if hr['status'] == 'conflict' else ''})"


def _with_home(h: dict, ctx: dict) -> dict:
    """홈페이지를 모르면 웹에서 찾아 저장한다. 그래야 이어지는 조사가 그 홈페이지에서 시작한다 (환자 정보는 넘기지 않음)."""
    if h["home_ok"] or h["partner"]:
        return h
    return homepage.ensure(ctx["db"], h, ctx.get("client"), ctx.get("model"), _now(ctx), ctx.get("log"))


def _with_hours(h: dict, ctx: dict) -> dict:
    """연락 전에 영업시간을 모르거나 오래됐으면 웹에서 찾아 온다 (환자 정보는 넘기지 않음)."""
    if hours.due(h, _now(ctx)):
        h = _with_home(h, ctx)
    return hours.ensure(ctx["db"], h, ctx.get("client"), ctx.get("model"), _now(ctx), ctx.get("log"))


MAX_FOUND, MAX_UNSURE = 8, 5  # 검색 결과로 보내는 병원 수 (천 곳이 넘어 전부 보내면 느리고 비싸다)


def _summary(h: dict, ctx: dict) -> dict:
    now = _now(ctx)
    nxt = next_open(h["hours"], now, CALL_SEC)
    return {**{k: h[k] for k in ("id", "name", "partner", "area", "address", "phone", "departments", "procedures", "interpreter")},
            **({"derm_specialists": h["registry"]["derm_specialists"], "inbound_listed": h["registry"]["inbound_listed"], "public_data_as_of": h["registry"]["as_of"]} if h["registry"] else {}),
            "hours": _hours_text(h) + _hours_source(h),
            "call_window": {"known": h["hours"]["known"], "now": _kst(now), "open_now": bool(nxt and nxt <= now), "next_open": _kst(nxt) if nxt else None}}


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
    r = db.one(ctx["db"], "SELECT r.id, r.hospital_id, r.payload, h.name, h.phone FROM call_requests r JOIN hospitals h ON h.id = r.hospital_id WHERE r.id = ?",
               int(rid[2:]) if rid.startswith("C-") and rid[2:].isdigit() else -1)
    if not r or not _mine(ctx, "call_requests", r["id"]):
        raise ToolError(f"없는 AI 전화 요청입니다: {rid} (병원 문자는 AI 전화로 예약한 비파트너 병원 건만 보낼 수 있습니다)")
    return r


def _touch(ctx: dict, rid: str) -> None:
    """이번 턴에 결과를 확인한 비파트너 문의. 턴을 끝내기 전에 가격 확인이 끝났는지 본다 (unfinished)."""
    if rid.startswith("C-"):
        ctx.setdefault("touched", set()).add(rid)


def unfinished(ctx: dict) -> str | None:
    """이번 턴에 확인한 문의에 남은 일. 같은 내용은 한 번만 알린다."""
    for rid in sorted(ctx.get("touched") or ()):
        r = db.one(ctx["db"], "SELECT payload FROM call_requests WHERE id = ?", int(rid[2:]))
        more = r and quotes.unfinished(ctx["db"], int(rid[2:]), db.payload(r).get("procedure", ""))
        key = more and (more, len(quotes.talk(ctx["db"], int(rid[2:]))))  # 병원이 새로 답하면 다시 본다
        if key and key not in ctx.setdefault("nudged", set()):
            ctx["nudged"].add(key)
            return more
    # 맡긴 예약: 병원 소식으로 깨어난 턴은 그 답을 처리해야 끝난다
    return mission.unread(ctx["db"], ctx.get("user_id")) if ctx.get("event") else None


def _shots(inp: dict) -> int | None:
    n = inp.get("shots")
    if n is not None and (type(n) is not int or not 1 <= n <= 5000):
        raise ToolError("shots 는 샷 수(숫자)입니다")
    return n


def _find_prices(h: dict, proc: str, ctx: dict) -> int:
    """그 병원 홈페이지에서 가격을 찾아 저장 (최근에 찾아봤으면 하지 않음, 환자 정보는 넘기지 않음)."""
    return prices.ensure(ctx["db"], _with_home(h, ctx), proc, ctx.get("client"), ctx.get("model"), _now(ctx), ctx.get("log"))


def _price_known(h: dict, proc: str, shots: int | None, purpose: str, ctx: dict) -> None:
    """병원에 묻기 전에: 모르는 가격이면 홈페이지부터 보고, 가격만 묻는 연락인데 이미 다 아는 가격이면 막는다."""
    k = quotes.kind(proc)
    if not k:
        return
    only_price = quotes.PRICE_ASK.search(purpose) and "예약" not in purpose
    row = quotes.find(ctx["db"], h["id"], k, shots, _now(ctx))
    if not row and _find_prices(h, k, ctx) and (row := quotes.find(ctx["db"], h["id"], k, shots, _now(ctx))) and only_price:
        raise ToolError("병원에 묻기 전에 홈페이지에서 가격을 찾았습니다. 사용자에게 먼저 알리고, 확인 안 된 항목만 병원에 물을지 정하게 하세요: "
                        + json.dumps(quotes.view(row, k), ensure_ascii=False))
    if not only_price:
        return
    if row and not quotes.missing(row, k):
        raise ToolError("이미 확인된 가격이라 병원에 묻지 않습니다. 확인일과 함께 안내하세요: " + json.dumps(quotes.view(row, k), ensure_ascii=False))


def _asks_all(content: str, items: list[str] | None) -> None:
    if left := quotes.unasked(content, items or []):
        raise ToolError(f"가격을 묻는 문자에 빠진 질문이 있습니다. 한 번에 물을 수 있게 넣으세요: {quotes.questions(left)}")


def send_hospital_message(inp, ctx):
    rid = _str(inp, "request_id")
    r = _call_request(ctx, rid)
    _in_task(ctx, r["id"], "병원 질문에는 report_clinic_reply(result=question), 환자가 정한 답은 continue_booking_task 로 보내세요.")
    content = _sms_text(ctx, r["hospital_id"], _str(inp, "content"))
    lack = quotes.lacking(ctx["db"], r["id"])
    again = bool(lack) and any(re.search(quotes.ITEMS[i][2], content, re.I) for i in lack)  # 가격의 빈칸을 묻는 문자
    if again:
        if quotes.state(ctx["db"], r["id"])["asked"]:
            raise ToolError("가격의 빈칸은 병원에 이미 한 번 더 물었습니다. 다시 묻지 말고 '확인 못 함'으로 안내하세요. 방문 상담 때 확인하도록 권할 수 있습니다.")
        _asks_all("가격 " + content, lack)
    h = _with_hours(hospitals.get(ctx["db"], r["hospital_id"]), ctx)
    if not ctx["approve"]({"name": r["name"], "phone": r["phone"]}, {"sms": content, "ref": rid, "send_at": _sms_at(h, ctx)}):
        if again:  # 환자가 원하지 않으면 다시 권하지 않는다
            quotes.mark_asked(ctx["db"], r["id"])
        return {"sent": False, "message": "사용자가 문자 발송을 확인하지 않았습니다. 보내지 않았습니다."}
    try:
        out = sms.deliver(ctx["db"], rid, h["id"], content, _now(ctx))
    except ValueError as e:
        raise ToolError(str(e))
    if again:
        quotes.mark_asked(ctx["db"], r["id"])
    return {"request_id": rid, "hospital": r["name"], **_sms_result(out)}


def get_hospital_messages(inp, ctx):
    rid = _str(inp, "request_id")
    r = _call_request(ctx, rid)
    _touch(ctx, rid)
    return {"request_id": rid, "hospital": r["name"],
            "messages": [{"from": "우리" if m["direction"] == "out" else "병원", **{k: m[k] for k in ("content", "status", "created_at")},
                          **({"send_at": _kst(datetime.fromisoformat(m["send_at"]))} if m["status"] == "queued" else {})}
                         for m in sms.thread(ctx["db"], rid)]}


def _in_task(ctx: dict, rid: int, use: str) -> None:
    if mission.is_open(ctx["db"], rid):
        raise ToolError(f"맡긴 예약으로 진행 중인 문의입니다. {use}")


def start_booking_task(inp, ctx):
    uid, ids, path, now = _me(ctx), inp.get("hospital_ids"), ctx["db"], _now(ctx)
    if not isinstance(ids, list) or not 1 <= len(ids) <= mission.MAX_CLINICS:
        raise ToolError(f"hospital_ids 는 연락할 순서대로 1~{mission.MAX_CLINICS}곳입니다")
    if mission.active(path, uid):
        raise ToolError("이미 진행 중인 맡긴 예약이 있습니다. 예약이 겹치지 않게 한 번에 하나만 합니다. 바꾸려면 환자에게 확인하고 continue_booking_task(action=stop) 뒤 새로 시작하세요")
    hs = [_hospital({"hospital_id": i}, ctx) for i in dict.fromkeys(ids)]
    if bad := [h["name"] for h in hs if h["partner"]]:
        raise ToolError(f"파트너 병원은 get_slots 와 request_booking 으로 예약하세요: {', '.join(bad)}")
    if bad := [h["name"] for h in hs if not h["phone"] or h["opted_out"] and h["sms_opted_out"]]:
        raise ToolError(f"연락할 수 없는 병원입니다. 빼거나 다른 곳으로 바꾸세요: {', '.join(bad)}")
    if re.search(r"\d[\d\- ]{6,}\d|@", str(inp.get("notes") or "")):
        raise ToolError("notes 에 연락처를 넣지 마세요")
    price = inp.get("max_price")
    if price is not None and (type(price) is not int or price < 1000):
        raise ToolError("max_price 는 원 단위 숫자입니다")
    try:
        req = validate({"hospital_id": hs[0]["id"], "procedure": _str(inp, "procedure"), "notes": inp.get("notes"), "patient": ctx["patient"], "slots": inp.get("slots")}, ctx["today"])
    except ValueError as e:
        raise ToolError(str(e))
    plan = {"procedure": req["procedure"], "slots": req["slots"], "shots": _shots(inp), "max_price": price, "notes": req["notes"],
            "language": (_str(inp, "language", False) or "")[:20], "allow_call": True, "share_phone": False}
    if now >= mission._limit(plan):
        raise ToolError("희망 시간이 너무 가깝거나 지났습니다. 한 시간 넘게 남은 시간으로 다시 정하세요")
    text = mission.first_text(plan, ctx["patient"])
    if len(text) > sms.LIMIT:
        raise ToolError("병원에 보낼 문자가 너무 깁니다. notes 를 줄이세요")
    hs[0] = _with_hours(hs[0], ctx)
    task = {**plan, "clinics": [{"id": h["id"], "name": h["name"], "phone": h["phone"], "area": h["area"]} for h in hs], "first_text": text, "send_at": _sms_at(hs[0], ctx),
            "has_phone": bool(ctx["patient"].get("phone")), "limit": _kst(mission._limit(plan))}
    if not ctx["approve"]({"name": hs[0]["name"], "phone": hs[0]["phone"]}, {"task": task}):
        return {"started": False, "message": "사용자가 승인하지 않았습니다. 아무 병원에도 연락하지 않았습니다. 무엇을 바꾸면 좋을지 하나만 물으세요."}
    plan.update(allow_call=task["allow_call"] is True, share_phone=task["share_phone"] is True)  # 화면에서 고른 대로
    try:
        t = mission.start(path, uid, plan, [h["id"] for h in hs], _now(ctx))
    except ValueError as e:
        raise ToolError(str(e))
    return {"started": True, "task": t, "message": "맡았습니다. 첫 병원에 연락했거나 영업시간에 맞춰 예약했습니다(until 은 답을 기다리는 기한). 답이 없으면 전화하고, 안 되면 다음 병원으로 이어 갑니다. "
            "화면을 닫아도 진행되고, 정할 것이 생기거나 확정되면 이 대화로 알린다고 짧게 말하세요. 아직 예약된 것이 아닙니다." if t["status"] == "active"
            else "맡긴 병원 어디에도 연락하지 못했습니다. contacts 의 이유를 알리고 다른 병원을 찾으세요."}


def report_clinic_reply(inp, ctx):
    rid = _str(inp, "request_id")
    r, said = _call_request(ctx, rid), inp.get("quotes")
    if not isinstance(said, list) or not said or not all(isinstance(q, str) and q.strip() for q in said):
        raise ToolError("quotes 에 병원이 말한 문구를 그대로 넣으세요")
    d, t, price = _date(inp, "date", ctx["today"], False), _str(inp, "time", False), inp.get("price")
    if t is not None and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
        raise ToolError("time 은 HH:MM 형식입니다")
    if price is not None and (type(price) is not int or price <= 0):
        raise ToolError("price 는 원 단위 숫자입니다")
    try:
        return mission.report(ctx["db"], _me(ctx), r["id"], _str(inp, "result"), said, _now(ctx), d.isoformat() if d else None, t, price,
                              _str(inp, "reply", False) or "", inp.get("share_phone") is True, _str(inp, "note", False) or "")
    except ValueError as e:
        raise ToolError(str(e))


def continue_booking_task(inp, ctx):
    uid, path, action, mid = _me(ctx), ctx["db"], _str(inp, "action"), inp.get("task_id")
    if type(mid) is not int or action not in ("accept_time", "answer", "next", "stop"):
        raise ToolError("task_id 와 action(accept_time, answer, next, stop)이 필요합니다")
    d, t, reply, price = _date(inp, "date", ctx["today"], False), _str(inp, "time", False), _str(inp, "reply", False) or "", inp.get("max_price")
    if t is not None and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
        raise ToolError("time 은 HH:MM 형식입니다")
    if price is not None and (type(price) is not int or price < 1000):
        raise ToolError("max_price 는 원 단위 숫자입니다")
    d = d.isoformat() if d else None
    try:
        if action in ("accept_time", "answer"):
            _, c, text = mission.text_for(path, uid, mid, action, d, t, reply)
            h = hospitals.get(path, c["hospital_id"])
            if not ctx["approve"]({"name": h["name"], "phone": h["phone"]}, {"sms": text, "ref": f"C-{c['call_request_id']}", "send_at": _sms_at(h, ctx)}):
                return {"sent": False, "message": "사용자가 문자를 승인하지 않았습니다. 보내지 않았고, 예약은 환자의 답을 기다립니다."}
        out = mission.resume(path, uid, mid, action, _now(ctx), d, t, reply, price)
    except ValueError as e:
        raise ToolError(str(e))
    return {"task": out, "message": {"canceled": "멈췄습니다. 이미 연락한 병원에는 진행하지 않는다고 알렸습니다.", "ended": "더 연락할 병원이 없어 끝났습니다. 다른 시간이나 병원으로 다시 맡길지 제안하세요."}
            .get(out["status"], "이어서 진행합니다. 병원이 확정하기 전에는 확정됐다고 말하지 마세요.")}


def list_my_bookings(inp, ctx):
    out = partner.my_bookings(ctx["db"], ctx.get("user_id"))
    for c in out["calls"]:
        c.pop("note", None)  # 내부 처리 메모는 get_request_status 로
    out["tasks"] = mission.listing(ctx["db"], ctx.get("user_id"))
    return {**out, "message": "이 회원의 맡긴 예약(tasks), 파트너 예약(P-), 병원 문의(C-), 대기 등록입니다. 자세한 상태·통화 내용은 get_request_status 로 봅니다."
            if any(out.values()) else "이 회원의 예약·전화 요청·대기 등록이 없습니다."}


# ---------------------------------------------------------------------------- 툴 구현
def search_hospitals(inp, ctx):
    area, proc, lang = _str(inp, "area", False), _str(inp, "procedure", False), _str(inp, "language", False)
    name, spec = (_str(inp, "name", False) or "").replace(" ", ""), inp.get("dermatologist") is True
    show = os.getenv("SHOW_SAMPLES") == "1"
    pool = [h for h in (_merged(h, ctx) for h in hospitals.load(ctx["db"]))
             if (show or not h["demo"] or name and name == h["name"].replace(" ", "")) and (not name or name in h["name"].replace(" ", "")) and (not lang or lang in h["interpreter"])
             and (not spec or (h["registry"] or {}).get("derm_specialists") or not h["registry"] and "피부과 전문의" in str(h.get("profile")))]
    spots = AREA_DONGS.get(re.sub(r"(역|동|거리)$", "", area) if area and area not in AREA_DONGS else area, (area,)) if area else ("",)
    near = [h for h in pool if any(s in h["area"] for s in spots)] or [h for h in pool if area in h["address"]]
    if area and not near:  # 동네 이름이 주소에 없으면 구 전체로 넓힌다
        near = [h for h in pool if AREA_ALIASES.get(area, "\0") in h["area"]]
    said = {r["hospital_id"] for r in db.rows(ctx["db"], "SELECT hospital_id FROM hospital_facts WHERE field = 'treatments' AND INSTR(value, ?)", proc)} if proc else set()
    key = next((k for k, pat in verify.TREATS.items() if proc and re.search(pat, proc, re.I)), proc)
    has = lambda h: proc in h["procedures"] or h["id"] in said or key in (h["mentioned"] or [])
    found = [h for h in near if not proc or has(h)]
    # 파트너 우선 노출은 법무 검토 전이라 이름순으로만 정렬
    # 정보가 확인된 병원을 먼저 보낸다. 좋은 병원이라는 뜻이 아니라 안내할 내용이 맞는 병원이라는 뜻
    checks = verify.latest(ctx["db"])
    ok = lambda h: sum(r["status"] in ("confirmed", "corrected") for r in checks.get(h["id"], {}).values())
    order = lambda hs: sorted(hs, key=lambda h: (-ok(h) if h["registry"] else 0, h["name"]))
    more = order(h for h in near if h not in found)[:MAX_UNSURE] if proc and len(found) < MAX_FOUND else []
    top = order(found)[:MAX_FOUND]
    verify.want(ctx["db"], [h["id"] for h in top + more if h["registry"]], _now(ctx))  # 환자가 본 병원부터 뒤에서 검증
    out = {"total": len(found), "hospitals": [{**_summary(h, ctx), **({"verified": [v["item"] for v in verify.view(checks.get(h["id"], {})) if v["status"] in ("확인됨", "공공데이터가 틀려서 고침")]}
                                                                    if h["registry"] else {}),
                                                  **({"procedures": h["mentioned"], "procedures_note": "홈페이지에 이름이 나오는 시술. 지금 받을 수 있는지와 가격은 확인 전"} if h["mentioned"] and not h["procedures"] else {})} for h in top]}
    if len(found) > MAX_FOUND:
        out["too_many"] = f"{len(found)}곳 중 정보를 확인한 곳부터 {MAX_FOUND}곳만 보냈습니다. 추천이나 순위가 아닙니다. 동네(동 이름)나 피부과 전문의 여부로 좁힐지 사용자에게 물으세요."
    if more:
        out["not_confirmed"] = {"total": len(near) - len(found), "examples": [{k: h[k] for k in ("id", "name", "area")} for h in more],
                                "note": f"근처 병원이지만 {proc} 을(를) 하는지 확인되지 않은 곳입니다. 한다고 말하지 말고, 원하면 get_hospital_details 로 확인하겠다고 하세요."}
    return {**out,
            "note": "partner=false 인 병원은 등록 정보가 없어 가격·의료진·예약 가능 시간은 AI 전화로 문의해야 함"}


def get_hospital_profile(inp, ctx):
    h = _hospital(inp, ctx)
    if not h["partner"]:
        known = quotes.known(ctx["db"], h["id"], _now(ctx))
        if not known:
            return {**_summary(h, ctx), "message": "병원이 등록한 정보가 없습니다. 가격·의료진·시간은 place_inquiry_call 로 문의해야 합니다."
                    " 울쎄라 가격을 물었으면 그 전에 check_hospital_prices 로 홈페이지부터 확인하세요."}
        return {**_summary(h, ctx), "known_prices": known,
                "message": "known_prices 는 병원이 이전 문의에서 말했거나(source 통화·문자) 홈페이지에 올린(source 홈페이지) 가격입니다. 출처를 구분해 말하세요. "
                           "이 구성을 물으면 전화하지 말고 확인일(checked_on)과 함께 답하고, "
                           "방문 전에 바뀔 수 있다고 알리세요. missing 이 있으면 그 항목은 '아직 확인 안 됨'이라고 말하고, 원하면 그것만 문의합니다. "
                           "의료진·예약 시간은 place_inquiry_call 로 문의해야 합니다."}
    return {**_summary(h, ctx), **h["profile"]}


def get_hospital_details(inp, ctx):
    h = _hospital(inp, ctx)
    if h["partner"]:
        raise ToolError("파트너 병원의 상세 정보는 get_hospital_profile 로 확인하세요.")
    h = _with_home(h, ctx)
    with images.capturing(ctx["db"], h):  # 이 동안 여는 페이지의 화면을 임시로 남긴다
        return _details(h, inp, ctx)


def _details(h, inp, ctx):
    now, args = _now(ctx), (ctx.get("client"), ctx.get("model"), _now(ctx), ctx.get("log"))
    if ctx.get("client"):  # 이미 확인한 홈페이지라도 오래됐으면 공공데이터와 다시 대조 (무료)
        verify.ensure(ctx["db"], h, now, ctx.get("log"))
    with ThreadPoolExecutor(2) as pool:  # 영업시간과 상세 정보를 함께 조사 (둘 다 필요할 때만, 환자 정보는 넘기지 않음)
        # copy_context: 다른 스레드에서도 진행 로그가 이 대화로 간다
        jobs = [pool.submit(copy_context().run, f, ctx["db"], h, *args) for f in (hours.ensure, details.ensure)]
        for j in jobs:
            j.result()
    h = _hospital(inp, ctx)
    d = details.view(ctx["db"], h)
    prices = quotes.known(ctx["db"], h["id"], now)
    return {**{k: v for k, v in _summary(h, ctx).items() if k not in ("procedures", "interpreter")}, "homepage": h["homepage"] if h["home_ok"] else None, **d,
            **({"known_prices": prices} if prices else {}),
            "message": "facts 와 known_prices 에 있는 것만 말하고 확인일을 밝히세요. missing 과 not_checked_here 는 '아직 확인하지 못했다'고 솔직하게 알리고, "
                       "missing 은 병원에 한 번에 물어볼 수 있다고 제안하세요. 시술을 물으면 facts 의 treatments 를 종류별로 빠짐없이 전하고, treatments_on_site 에만 있는 것은 '홈페이지에 이름이 나온다'고 말합니다. 둘 중 어디에든 있는 시술을 '하는지 모른다'고 하지 않습니다. 지금 받을 수 있는지와 가격은 병원 확인이 필요하다고 덧붙입니다. 링크와 버튼은 화면 카드에 나오므로 주소를 다시 적지 않습니다."
                       + ("" if h["homepage"] else " 웹에서도 이 병원의 공식 홈페이지를 찾지 못해 조사하지 못했습니다.")
                       + (" hours 는 확인한 적 없는 샘플 값이니 진료시간은 '아직 확인하지 못했다'고 말하세요." if h["hours"]["sample"] else "")}


def record_hospital_fact(inp, ctx):
    rid = _str(inp, "request_id")
    r = _call_request(ctx, rid)
    field, value, said = _str(inp, "field"), _str(inp, "value")[:600], inp.get("quotes")
    if field not in details.FIELDS and field not in details.CHECKS:
        raise ToolError(f"field 는 {', '.join([*details.FIELDS, *details.CHECKS])} 중 하나입니다")
    if not isinstance(said, list) or not said or not all(isinstance(q, str) and q.strip() for q in said):
        raise ToolError("quotes 에 병원이 말한 문구를 그대로 넣으세요")
    try:
        spoken = quotes._spoken(quotes.talk(ctx["db"], r["id"]), said)
    except ValueError as e:
        raise ToolError(str(e))
    if details._extra_numbers(value, " ".join(t + " " + asked for t, asked in spoken)):
        raise ToolError("value 의 숫자가 병원의 말에 없습니다. 병원이 말한 대로만 적으세요")
    by_sms = any(hours.squash(said[0]) in hours.squash(m["content"]) for m in sms.thread(ctx["db"], rid) if m["direction"] == "in")
    tel = re.sub(r"\D", "", value) if field == "check_phone" else ""
    if tel and tel[-8:] == re.sub(r"\D", "", str(ctx["patient"].get("phone") or ""))[-8:]:
        raise ToolError("환자의 전화번호는 병원 번호로 저장할 수 없습니다")
    # 병원 대표번호는 저장할 내용 자체라 가리지 않는다
    value, why, src = value if tel else quotes._clean(value, ctx["patient"]), quotes._clean(" / ".join(said), ctx["patient"]), "sms" if by_sms else "call"
    if field in details.CHECKS:
        verify.told(ctx["db"], r["hospital_id"], details.CHECKS[field], value, why, src, _now(ctx))
    else:
        details.put(ctx["db"], r["hospital_id"], field, value, why, src, _now(ctx))
    left = details.view(ctx["db"], hospitals.get(ctx["db"], r["hospital_id"]))["missing"]
    return {"request_id": rid, "hospital": r["name"], "saved": details.FIELDS[field][0] if field in details.FIELDS else verify.FIELDS[details.CHECKS[field]], "still_missing": [m["name"] for m in left],
            "message": "저장했습니다. 다음 환자에게도 확인일과 함께 안내됩니다."}


def show_hospital_map(inp, ctx):
    h = _hospital(inp, ctx)
    if h.get("lat") is None or h.get("lng") is None:
        raise ToolError(f"{h['name']} 은 좌표 정보가 없어 지도를 띄울 수 없습니다. 주소로 안내하세요: {h['address']}")
    q = quote(f"{h['name']},{h['lat']},{h['lng']}", safe=",")
    return {"hospital_id": h["id"], "name": h["name"], "address": h["address"], "lat": h["lat"], "lng": h["lng"],
            "map_url": f"https://map.kakao.com/link/map/{q}", "directions_url": f"https://map.kakao.com/link/to/{q}",
            "message": "사용자 화면에 지도 카드를 띄웠습니다. 주소와 함께 짧게 안내하세요."}


def _card(ctx: dict, name: str) -> dict | None:
    """시술 카드 (procedures). 병원이 등록만 한 시술은 설명이 없어 카드가 없다."""
    return db.one(ctx["db"], "SELECT summary, downtime_days, min_interval_days, caution, source, reviewed_at FROM procedures "
                             "WHERE name_ko = ? AND summary IS NOT NULL", name)


def get_procedure_card(inp, ctx):
    name = _str(inp, "procedure")
    card = _card(ctx, name)
    if not card:
        have = [r["name_ko"] for r in db.rows(ctx["db"], "SELECT name_ko FROM procedures WHERE summary IS NOT NULL ORDER BY id")]
        raise ToolError(f"시술 카드가 없습니다: {name}. 있는 카드: {', '.join(have)}")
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
        card = _card(ctx, p)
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


def send_inquiry_sms(inp, ctx):
    h = _hospital(inp, ctx)
    if not h["phone"]:
        raise ToolError(NO_PHONE)
    if h["partner"]:
        raise ToolError("파트너 병원은 get_hospital_profile·get_slots·request_booking 으로 처리하세요.")
    proc, content, shots = _str(inp, "procedure"), _sms_text(ctx, h["id"], _str(inp, "content")), _shots(inp)
    _price_known(h, proc, shots, content, ctx)
    _asks_all(content, quotes.to_ask(ctx["db"], h["id"], proc, shots, _now(ctx)))
    h = _with_hours(h, ctx)
    if not ctx["approve"]({"name": h["name"], "phone": h["phone"]}, {"sms": content, "ref": "새 문자 문의", "send_at": _sms_at(h, ctx)}):
        return {"sent": False, "message": "사용자가 문자 발송을 확인하지 않았습니다. 보내지 않았습니다."}
    path = ctx["db"]
    # status 'sms': 발신 워커는 queued 만 집으므로 전화가 걸리지 않는다
    rid = db.run(path, "INSERT INTO call_requests (hospital_id, payload, status, user_id) VALUES (?, ?, 'sms', ?)", h["id"],
                 json.dumps({"procedure": proc, "purpose": "문자 문의", "slots": [], "shots": shots}, ensure_ascii=False), ctx.get("user_id")).lastrowid
    try:
        out = sms.deliver(path, f"C-{rid}", h["id"], content, _now(ctx))
    except ValueError as e:
        db.run(path, "DELETE FROM call_requests WHERE id = ?", rid)
        raise ToolError(str(e))
    if out["status"] == "blocked":
        db.run(path, "UPDATE call_requests SET status = 'blocked', note = 'ALLOWED_TEST_NUMBERS 에 없는 번호' WHERE id = ?", rid)
    return {"request_id": f"C-{rid}", "hospital": h["name"], **_sms_result(out)}


def _sms_text(ctx: dict, hid: int, content: str) -> str:
    """승인을 묻기 전에 길이·수신거부부터 확인."""
    try:
        return sms.check(ctx["db"], hid, content)
    except ValueError as e:
        raise ToolError(str(e))


def _sms_at(h: dict, ctx: dict) -> str | None:
    at = sms.planned(h, _now(ctx))
    return _kst(at) if at else None


def _sms_result(out: dict) -> dict:
    if out["status"] == "queued":
        at = _kst(datetime.fromisoformat(out["send_at"]))
        return {"status": "queued", "send_at": at, "message": f"지금은 병원 영업시간이 아니어서 {at}에 보내도록 예약했습니다. 보내기 전에는 change_or_cancel 로 취소할 수 있습니다."}
    return {"status": out["status"], "message": SMS_STATUS[out["status"]]}


SMS_STATUS = {"mock": "모의 발송으로 기록했습니다(SMS_MODE=kat 이 아니라 실제로 보내지 않음).",
              "blocked": "테스트 허용 번호가 아니어서 보내지 않았습니다(ALLOWED_TEST_NUMBERS).",
              "sent": "병원에 문자를 보냈습니다. 답장이 오면 알려 드립니다."}


NO_PHONE = "이 병원은 전화번호가 확인되지 않아 전화나 문자로 문의할 수 없습니다. 홈페이지나 다른 연락 방법을 안내하세요."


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
    req["shots"] = _shots(inp)
    _price_known(h, req["procedure"], req["shots"], req["purpose"], ctx)
    req["listed"] = quotes.listed(ctx["db"], h["id"], req["procedure"], req["shots"], _now(ctx))
    req["ask"] = quotes.to_ask(ctx["db"], h["id"], req["procedure"], req["shots"], _now(ctx))  # 통화에서 물을 가격의 빈칸
    if not h["phone"]:
        raise ToolError(NO_PHONE)
    if h["opted_out"]:
        raise ToolError(f"{h['name']} 은 AI 전화 수신을 거부한 병원입니다. 전화할 수 없습니다.")
    fallback = _str(inp, "fallback_sms", False)
    if fallback:
        req["fallback_sms"] = _sms_text(ctx, h["id"], fallback)
        _asks_all(fallback, req["ask"])
    h = _with_hours(h, ctx)
    dial = _dial_at(h, inp, ctx, req)
    if not ctx["approve"](h, {**req, "dial_at": _kst(dial)}):
        return {"approved": False, "message": "사용자가 AI 전화 발신을 승인하지 않았습니다. 전화를 걸지 않았습니다."}
    path = ctx["db"]
    cur = db.run(path, "INSERT INTO call_requests (hospital_id, payload, status, approved_at, next_at, user_id) VALUES (?, ?, 'queued', UTC_TIMESTAMP(), ?, ?)",
                 h["id"], json.dumps(req, ensure_ascii=False), iso(dial), ctx.get("user_id"))
    return {"request_id": f"C-{cur.lastrowid}", "status": "queued", "dial_at": _kst(dial),
            "message": f"AI 전화 요청이 발신 대기열에 들어갔습니다. {_kst(dial)}에 발신합니다. 결과는 get_request_status 로 확인합니다."}


def _dial_at(h: dict, inp: dict, ctx: dict, req: dict) -> datetime:
    """발신 시각: 에이전트가 정한 call_at, 없으면 지금. 영업시간 밖이면 에이전트가 시각을 정하도록 오류로 돌려준다."""
    now, open_hours = _now(ctx), _hours_text(h)
    if not h["hours"]["known"]:
        raise ToolError(f"{h['name']} 의 영업시간을 웹에서도 확인하지 못해 전화할 수 없습니다. send_inquiry_sms 로 용건과 함께 영업시간을 문의하세요. "
                        "문자는 평일 낮에 보내집니다.")
    raw = _str(inp, "call_at", False)
    if raw is None:
        if next_open(h["hours"], now, CALL_SEC) == now:
            return now
        nxt = next_open(h["hours"], now, CALL_SEC)
        raise ToolError(f"지금({_kst(now)})은 {h['name']} 영업시간({open_hours})이 아니라 전화를 받지 않습니다. "
                        f"다음 영업 시작은 {_kst(nxt) if nxt else '없음'} 입니다. 언제 걸지 정해 call_at 으로 다시 요청하고, 사용자에게 이유와 시각을 알리세요.")
    try:
        at = datetime.fromisoformat(raw).replace(tzinfo=KST)
    except ValueError:
        raise ToolError("call_at 은 'YYYY-MM-DD HH:MM' (한국 시간) 형식입니다")
    if at < now - timedelta(minutes=1):
        raise ToolError(f"call_at 이 지난 시각입니다 (지금 {_kst(now)})")
    if next_open(h["hours"], at, CALL_SEC) != at:
        raise ToolError(f"call_at {_kst(at)} 은 영업시간({open_hours}) 밖이거나 통화가 마감 전에 끝나지 않습니다")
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
    r = db.one(ctx["db"], "SELECT id, status, note, attempts, outcome, next_at FROM call_requests WHERE id = ?", int(rid[2:]))
    if not r or not _mine(ctx, "call_requests", r["id"]):
        raise ToolError(f"없는 요청입니다: {rid}")
    call = db.one(ctx["db"], "SELECT status, transcript FROM calls WHERE call_request_id = ? ORDER BY id DESC LIMIT 1", r["id"])
    lines = json.loads(call["transcript"]) if call and call["transcript"] else []
    _touch(ctx, rid)
    return {"request_id": rid, "status": r["status"], "note": r["note"], "attempts": r["attempts"],
            "dial_at": _kst(datetime.fromisoformat(r["next_at"])) if r["status"] == "queued" and r["next_at"] else None,
            "last_call": call["status"] if call else None, "outcome": json.loads(r["outcome"]) if r["outcome"] else None,
            "transcript": [f"{'AI' if ln.get('role') == 'agent' else '병원'}: {ln.get('text')}" for ln in lines]}


OUTCOMES = {"confirmed": "병원이 날짜·시각을 분명히 확정함", "not_available": "희망 시간에 안 됨 (병원이 다른 시간을 알려 줬으면 notes 에)",
            "unclear": "확정 여부가 분명하지 않음"}


def record_call_outcome(inp, ctx):
    rid = _str(inp, "request_id")
    r = db.one(ctx["db"], "SELECT id, status FROM call_requests WHERE id = ?", int(rid[2:]) if rid.startswith("C-") and rid[2:].isdigit() else -1)
    if not r or not _mine(ctx, "call_requests", r["id"]):
        raise ToolError(f"없는 AI 전화 요청입니다: {rid}")
    _in_task(ctx, r["id"], "report_clinic_reply 로 보고하세요. 그래야 다음 단계로 이어집니다.")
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
    db.run(ctx["db"], "UPDATE call_requests SET outcome = ? WHERE id = ?", json.dumps(out, ensure_ascii=False), r["id"])
    return {"request_id": rid, "outcome": out, "message": "통화 결과를 기록했습니다. '내 예약'에 반영됩니다."}


def record_price_quote(inp, ctx):
    rid = _str(inp, "request_id")
    r = _call_request(ctx, rid)
    p, now = db.payload(r), _now(ctx)
    _touch(ctx, rid)
    try:
        row = quotes.record(ctx["db"], {"id": r["id"], "hospital_id": r["hospital_id"], "procedure": p["procedure"], "shots": p.get("shots")},
                            inp, ctx["patient"], now)
    except ValueError as e:
        raise ToolError(str(e))
    out = quotes.view(row, quotes.kind(p["procedure"]))
    lack = quotes.missing(row, out["procedure"])
    if not lack:
        msg = "필요한 항목이 모두 확인됐습니다. 사용자에게 총액과 조건을 알리세요."
    elif quotes.state(ctx["db"], r["id"])["asked"]:
        msg = "이미 한 번 더 물었으므로 더 묻지 않습니다. missing 항목은 '확인하지 못했다'고 알리고 방문 상담 때 확인하도록 권하세요."
    else:
        msg = f"아직 끝나지 않았습니다. send_hospital_message 로 이것만 묻는 문안을 올리세요: {quotes.questions(lack)}. 보낼지는 사용자가 화면에서 정합니다."
    return {"request_id": rid, "hospital": r["name"], **out, "message": msg}


def check_hospital_prices(inp, ctx):
    h = _hospital(inp, ctx)
    if h["partner"]:
        raise ToolError("파트너 병원의 가격은 get_hospital_profile 로 확인하세요.")
    k = quotes.kind(_str(inp, "procedure"))
    if not k:
        raise ToolError(f"홈페이지 가격 조사는 아직 {', '.join(quotes.CHECKLIST)}만 됩니다. place_inquiry_call 이나 send_inquiry_sms 로 문의하세요.")
    known = lambda: [quotes.view(r, k) for r in quotes._live(ctx["db"], h["id"], k, _now(ctx))]
    if not known():
        _find_prices(h, k, ctx)
    got = known()
    return {"hospital": h["name"], "known_prices": got,
            "message": "출처(source)와 확인일을 함께 말하고, missing 항목은 '아직 확인 안 됨'이라고 알리세요. 원하면 그것만 병원에 묻습니다. "
                       "문자로 물을 때는 홈페이지 가격(샷 수·금액)을 적어 지금도 맞는지 함께 물으세요." if got
            else "홈페이지에서도 가격을 찾지 못했습니다. 지어내지 말고, 원하면 병원에 문의하겠다고 하세요."}


def check_hospital_hours(inp, ctx):
    h = _with_hours(_hospital(inp, ctx), ctx)
    return {**_summary(h, ctx), "source_url": h["hours"]["source_url"] or None, "open_on_holidays": h["hours"]["open_holidays"],
            "message": "공휴일에는 진료가 확인된 병원만 연락합니다." if h["hours"]["known"]
            else "웹에서도 영업시간을 찾지 못했습니다. 지어내지 말고, 문의가 필요하면 send_inquiry_sms 로 영업시간을 함께 물으세요."}


def record_hospital_hours(inp, ctx):
    rid = _str(inp, "request_id")
    r = _call_request(ctx, rid)
    quote = hours.squash(_str(inp, "quote"))
    said = [m["content"] for m in sms.thread(ctx["db"], rid) if m["direction"] == "in"]
    call = db.one(ctx["db"], "SELECT transcript FROM calls WHERE call_request_id = ? AND transcript IS NOT NULL ORDER BY id DESC LIMIT 1", r["id"])
    said += [ln.get("text") for ln in json.loads(call["transcript"]) if ln.get("role") != "agent"] if call else []
    if len(quote) < 3 or not any(quote in hours.squash(s) for s in said):
        raise ToolError("quote 가 병원이 보낸 문자나 통화 내용에 없습니다. 병원이 말한 문구를 그대로 옮기세요")
    try:
        days = hours.clean_days(inp.get("days"))
    except ValueError as e:
        raise ToolError(str(e))
    hours.save(ctx["db"], r["hospital_id"], days, _now(ctx), status="found", source="hospital", evidence=_str(inp, "quote"),
               open_holidays=inp.get("open_on_holidays") is True)
    return {"hospital": r["name"], "hours": _hours_text(hospitals.get(ctx["db"], r["hospital_id"])), "message": "병원이 알려 준 영업시간을 저장했습니다."}


def change_or_cancel(inp, ctx):
    bid, action = _str(inp, "booking_id"), _str(inp, "action")
    if action not in ("change", "cancel"):
        raise ToolError("action 은 change 또는 cancel 입니다")
    if bid.startswith("C-"):
        r = db.one(ctx["db"], "SELECT id, status FROM call_requests WHERE id = ?", int(bid[2:]) if bid[2:].isdigit() else -1)
        if not r or not _mine(ctx, "call_requests", r["id"]):
            raise ToolError(f"없는 요청입니다: {bid}")
        _in_task(ctx, r["id"], "continue_booking_task 로 멈추거나 바꾸세요.")
        if action == "change":
            raise ToolError("비파트너 병원 예약 변경은 새 AI 전화가 필요합니다. 사용자에게 새 희망 시간을 받아 place_inquiry_call 을 다시 요청하세요.")
        if sms.cancel_queued(ctx["db"], r["id"]):
            if not any(m["status"] in ("mock", "sent", "received") for m in sms.thread(ctx["db"], bid)):
                db.run(ctx["db"], "UPDATE call_requests SET status = 'canceled', note = '사용자 취소' WHERE id = ? AND status = 'sms'", r["id"])
            return {"request_id": bid, "status": "canceled", "message": "보내기 전이라 예약한 문자를 취소했습니다."}
        cur = db.run(ctx["db"], "UPDATE call_requests SET status = 'canceled', note = '사용자 취소' WHERE id = ? AND status IN ('draft', 'queued')", r["id"])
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
    try:
        w = partner.add_waitlist(ctx["db"], h, d.isoformat(), proc, ctx.get("user_id"))
    except ValueError as e:
        raise ToolError(str(e))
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
    p = partner.profile(ctx["db"], partner._partner(ctx["db"], b["hospital_id"]))
    items = partner.guides_for(p, b["procedure"], when)
    return {"booking_id": b["id"], "hospital": b["hospital"], "procedure": b["procedure"], "date": b["date"], "time": b["time"],
            "when": when, "guides": items,
            "message": "병원이 등록한 안내입니다. 내용을 바꾸거나 덧붙이지 말고 환자 언어로 옮겨 전하세요." if items
            else "이 시점에 병원이 등록한 안내가 없습니다. 없는 안내를 지어내지 마세요."}


def _me(ctx: dict) -> int:
    if ctx.get("user_id") is None:
        raise ToolError("로그인한 회원만 쓸 수 있습니다")
    return ctx["user_id"]


def remember(inp, ctx):
    try:
        m = assistant.remember(ctx["db"], _me(ctx), _str(inp, "kind"), _str(inp, "content"), inp.get("user_agreed") is True)
    except ValueError as e:
        raise ToolError(str(e))
    return {"id": m["id"], "saved": m["content"], "message": "다음 대화에서도 기억합니다. 회원이 '내 비서' 화면에서 보고 지울 수 있습니다."}


def forget(inp, ctx):
    if not assistant.forget(ctx["db"], _me(ctx), inp.get("memory_id")):
        raise ToolError("없는 기억입니다. [상황]의 기억 번호(#숫자)를 확인하세요")
    return {"forgotten": True}


def recall_past_chat(inp, ctx):
    hits = assistant.search(ctx["db"], _me(ctx), _str(inp, "query"), ctx.get("conversation_id"))
    return {"found": hits, "message": "지난 대화의 내용이라 가격·시간·예약 상태는 바뀌었을 수 있습니다. 지금 사실은 툴로 다시 확인하세요." if hits else "지난 대화에서 찾지 못했습니다. 기억하는 척하지 마세요."}


def escalate_red_flag(inp, ctx):
    symptom = _str(inp, "symptom")
    bid = str(inp.get("booking_id") or "")
    b = partner.view(ctx["db"], int(bid[2:])) if bid.startswith("P-") and bid[2:].isdigit() and _mine(ctx, "bookings", int(bid[2:])) else None
    h = hospitals.get(ctx["db"], b["hospital_id"]) if b else None
    ctx["escalations"].append(symptom)
    return {"emergency_number": "119 (한국 응급 전화)",
            "hospital_contact": {"name": h["name"], "phone": h["phone"]} if h else None,
            "instruction": "증상이 심하거나 빠르게 나빠지면 즉시 119 에 전화하거나 가까운 응급실로 가도록 안내. 진단이나 약 복용 지시는 하지 않음.",
            "logged": True}


FUNCS = {f.__name__: f for f in (start_booking_task, report_clinic_reply, continue_booking_task, remember, forget, recall_past_chat, search_hospitals, get_hospital_profile, show_hospital_map, get_procedure_card, plan_itinerary, get_slots,
                                 request_booking, place_inquiry_call, send_inquiry_sms, list_my_bookings, get_request_status, record_call_outcome, change_or_cancel,
                                 join_waitlist, notify_hospital, get_visit_guide, send_hospital_message, get_hospital_messages, check_hospital_hours,
                                 record_hospital_hours, record_price_quote, check_hospital_prices, get_hospital_details,
                                 record_hospital_fact, escalate_red_flag)}


def cards(name: str, out: str, ctx: dict) -> list[tuple[str, dict]]:
    """툴 결과에 붙일 화면 카드 (종류, 내용). 병원 하나면 상세 카드, 여러 곳이면 목록 카드. 이미지를 못 찾아도 답은 그대로 나간다."""
    if name not in ("get_hospital_details", "get_hospital_profile", "search_hospitals"):
        return []
    d, now = json.loads(out), None
    try:
        now = _now(ctx)
        if name == "search_hospitals":
            hs = [h for x in d["hospitals"] if (h := hospitals.get(ctx["db"], x["id"]))]
            if len(hs) < 2:  # 한 곳이면 이어서 상세 카드가 뜬다
                return []
            pics = images.many(ctx["db"], hs, now)
            return [("hospitals", {"hospitals": [{"id": h["id"], "name": h["name"], "area": h["area"], "partner": h["partner"], "images": pics.get(h["id"], [])} for h in hs]})]
        h = hospitals.get(ctx["db"], d["id"])
        if name == "get_hospital_profile":
            pics = images.pick(ctx["db"], h, now, "detail") if h["partner"] else []
            return [("details", {"name": h["name"], "links": [], "missing": [], "public_record": None, "images": pics})] if pics else []
        return [("details", {**d, "images": images.pick(ctx["db"], h, now, "detail")})]
    except Exception as e:
        print(f"이미지 카드 오류: {type(e).__name__}: {e}")
        return [("details", d)] if name == "get_hospital_details" else []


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
SHOTS = {"type": "integer", "description": "환자가 원하는 샷 수 (울쎄라 등, 환자가 말했을 때만)"}

TOOLS = [
    {"name": "search_hospitals",
     "description": "이름·지역·시술·통역 언어로 병원을 찾는다. 사용자가 병원 이름을 말하면 name 만 넣어 찾는다(통역 필요 여부는 전화로 확인할 수 있으므로 language 로 거르지 않는다). 사용자가 어디서 받을 수 있는지, 어떤 병원이 있는지 물을 때, 또는 병원을 아직 정하지 않았을 때 먼저 호출한다. 결과의 partner 값으로 이후 경로(파트너: 예약 시스템, 비파트너: AI 전화)가 정해진다.",
     "input_schema": _obj({"name": {**S, "description": "병원 이름 (사용자가 병원을 이름으로 말했을 때. 다른 조건 없이 이름만으로 찾는다)"},
                           "area": {**S, "description": "지역 (예: 강남, 명동, 홍대, 서초구, 신사동)"},
                           "procedure": {**S, "description": "시술 이름 (예: 리쥬란)"},
                           "language": {**S, "description": "통역이 필요한 언어 (예: 영어)"},
                           "dermatologist": {"type": "boolean", "description": "사용자가 피부과 전문의가 있는 곳을 원할 때만 true"}}, [])},
    {"name": "get_hospital_profile",
     "description": "병원이 직접 등록한 가격·패키지·담당 의료진·유의사항·준비물·취소 정책·예약 전 필요한 항목을 가져온다. 비파트너 병원이면 이미 확인해 둔 가격(known_prices)을 준다. 특정 병원의 가격, 누가 시술하는지, 준비물, 취소 규정을 물을 때, 그리고 파트너 병원에 예약하거나 비파트너 병원에 가격을 문의하기 전에 반드시 호출한다. 여기 있는 정보로 답할 수 있으면 전화하지 않는다.",
     "input_schema": _obj({"hospital_id": HID}, ["hospital_id"])},
    {"name": "get_hospital_details",
     "description": "비파트너 병원의 상세 정보(오시는 길·출입구, 주차, 의료진과 경력, 주요 시술, 진료시간, 임시 휴진, 예약·상담 링크, 통역·마취·결제·예약금)를 가져온다. 저장된 것이 없으면 그 병원 홈페이지에서 조사한다(1~2분 걸릴 수 있음). 사용자가 어떤 병원인지, 병원에 대해 알려 달라고 하거나 의료진·주차·통역·예약 방법을 물을 때 호출한다. 화면에 링크와 '병원에 물어보기' 버튼이 있는 카드가 뜬다.",
     "input_schema": _obj({"hospital_id": HID}, ["hospital_id"])},
    {"name": "record_hospital_fact",
     "description": "비파트너 병원이 통화나 문자로 답한 병원 정보(주차, 통역, 마취, 결제, 예약금 등)를 저장한다. 다음 환자에게도 쓰이므로 병원이 실제로 한 말만 넣는다. 통화 기록이나 병원 문자에 이런 답이 있으면 사용자에게 알리기 전에 항목마다 한 번씩 호출한다. 가격은 record_price_quote, 진료시간은 record_hospital_hours 를 쓴다.",
     "input_schema": _obj({"request_id": {**S, "description": "C-숫자"},
                           "field": {"type": "string", "enum": [*details.FIELDS, *details.CHECKS], "description": ", ".join([f"{k}={v[0]}" for k, v in details.FIELDS.items()] + [f"{k}={verify.FIELDS[v]} 확인 답" for k, v in details.CHECKS.items()])},
                           "value": {**S, "description": "병원 답을 사실만 짧게 정리한 한국어. 안 된다고 했으면 그것도 적는다 (예: '통역 없음')"},
                           "quotes": {"type": "array", "items": S, "description": "근거가 되는 병원의 말을 그대로 옮긴 문구들"}}, ["request_id", "field", "value", "quotes"])},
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
                           "shots": SHOTS,
                           "need_interpreter": {"type": "boolean"},
                           "notes": {**S, "description": "병원에 전할 참고 사항 (100자 이내, 건강 정보·연락처 제외. 희망 시간·통역은 다른 칸에 이미 있으니 반복하지 않는다)"},
                           "call_at": {**S, "description": "발신 시각 'YYYY-MM-DD HH:MM' (한국 시간). 병원의 hours·call_window 를 보고 에이전트가 정한다. 지금 영업 중이고 바로 걸 거면 비운다"},
                           "fallback_sms": {**S, "description": "병원이 끝내 전화를 받지 않을 때 대신 보낼 문자 (500자 이내, 한국어, send_inquiry_sms 와 같은 규칙). 전화 승인 때 사용자가 함께 확인한다"}},
                          ["hospital_id", "procedure", "slots"])},
    {"name": "start_booking_task",
     "description": "비파트너 병원 예약을 끝까지 맡는다. 화면 카드로 한 번 승인받으면 병원에 문자로 문의하고, 답이 없으면 AI 전화로, 안 되면 다음 병원으로 이어 가며 희망 시간 안에서 확정을 받는다. 환자가 화면을 닫아도 진행된다. "
                    "환자가 예약해 달라고 하면 place_inquiry_call·send_inquiry_sms 대신 이것을 쓴다. 가격이나 정보만 물을 때는 쓰지 않는다. 한 번에 하나만 진행할 수 있다.",
     "input_schema": _obj({"procedure": S, "hospital_ids": {"type": "array", "items": {"type": "integer"}, "description": "연락할 순서대로 1~5곳 (search_hospitals 결과의 id). 환자가 고른 병원을 앞에"},
                           "slots": {"type": "array", "description": "희망 시간 1~3개. 넓을수록 잡기 쉽다",
                                     "items": _obj({"date": DATE, "from": {**S, "description": "HH:MM"}, "to": {**S, "description": "HH:MM"}}, ["date", "from", "to"])},
                           "language": {**S, "description": "상담에 필요한 언어 (예: 영어). 필요 없으면 비운다"}, "shots": SHOTS,
                           "max_price": {"type": "integer", "description": "환자가 말한 금액 상한(원). 말했을 때만"},
                           "notes": {**S, "description": "병원에 전할 참고 사항 (100자 이내, 건강 정보·연락처 제외). 환자가 말했을 때만"}}, ["procedure", "hospital_ids", "slots"])},
    {"name": "report_clinic_reply",
     "description": "맡긴 예약의 병원 답(문자나 통화 기록)을 읽고 뜻을 보고한다. 시스템이 그에 따라 확정 기록, 확정 부탁 문자, 답장, 다음 병원 문의를 바로 한다. 병원 답이 올 때마다 환자에게 알리기 전에 한 번 호출한다.",
     "input_schema": _obj({"request_id": {**S, "description": "C-숫자"},
                           "result": {"type": "string", "enum": list(mission.RESULTS), "description": "; ".join(f"{k}: {v}" for k, v in mission.RESULTS.items())},
                           "quotes": {"type": "array", "items": S, "description": "근거가 되는 병원의 말을 그대로 옮긴 문구들"},
                           "date": {**DATE, "description": "병원이 말한 날짜 (confirmed, offered, other_times)"}, "time": {**S, "description": "병원이 말한 시각 HH:MM. 범위로 말했으면 환자 희망에 맞는 시각 하나"},
                           "price": {"type": "integer", "description": "병원이 말한 총액(원). 말했을 때만"},
                           "reply": {**S, "description": "result=question 일 때 병원에 보낼 답장 (한국어 존댓말, 300자 이내, 연락처·건강 정보 제외)"},
                           "share_phone": {"type": "boolean", "description": "병원이 연락처를 물었으면 true. 환자가 허락했을 때만 시스템이 번호를 붙인다"},
                           "note": {**S, "description": "병원이 한 말의 요점을 한국어로 짧게 (다른 가능 시간, 조건)"}}, ["request_id", "result", "quotes"])},
    {"name": "continue_booking_task",
     "description": "맡긴 예약에서 환자가 정한 것을 전한다. accept_time: 병원이 제안한 다른 시간을 받아들임(date, time), answer: 병원이 물은 것에 환자가 답함(reply), next: 이 병원은 그만두고 다음 병원으로, stop: 예약 진행을 그만둠. 환자가 말한 뒤에만 호출한다. 병원에 보낼 문자는 화면에서 확인받는다.",
     "input_schema": _obj({"task_id": {"type": "integer", "description": "맡긴 예약 번호 (#숫자)"}, "action": {"type": "string", "enum": ["accept_time", "answer", "next", "stop"]},
                           "date": DATE, "time": {**S, "description": "HH:MM"}, "reply": {**S, "description": "병원에 보낼 답장 (한국어, 300자 이내). 복용 약 같은 건강 정보는 환자가 병원에 전해 달라고 한 것만"},
                           "max_price": {"type": "integer", "description": "환자가 금액 상한을 올렸을 때만 (원)"}}, ["task_id", "action"])},
    {"name": "send_inquiry_sms",
     "description": "비파트너 병원에 서비스 번호로 문자 문의(가격, 예약 가능 시간, 통역, 예약 요청)를 보낸다. 급하지 않거나, 영업시간 밖이거나, 사용자가 문자를 원하거나, 질문이 간단할 때 전화 대신 쓴다. 보내기 전에 앱에서 사용자가 문안을 확인한다. 병원 답장은 '병원 문자 도착' 이벤트로 온다. 병원이 읽으므로 한국어 존댓말로 쓰고, 외국인 환자 대신 보내는 AI 컨시어지라고 밝힌다. 병원 정보의 빈칸(통역, 결제 등)만 물을 때는 procedure 에 '상담'을 넣고 질문에 번호를 붙여 한 번에 묻는다. 환자 전화번호·이메일·건강 정보는 넣지 않는다.",
     "input_schema": _obj({"hospital_id": HID, "procedure": S, "shots": SHOTS,
                           "content": {**S, "description": "병원에 보낼 문자 (500자 이내, 한국어). 울쎄라 가격을 물으면 총액, 몇 샷 기준인지, 부가세 포함 여부, 추가 비용을 한 번에 묻는다. 희망 날짜·시간이 있으면 넣는다"}},
                          ["hospital_id", "procedure", "content"])},
    {"name": "check_hospital_hours",
     "description": "병원 영업시간을 확인한다. 저장된 정보가 없거나 오래됐으면 병원 홈페이지 등 웹에서 찾아 저장한다(수십 초 걸릴 수 있음). 사용자가 영업시간을 묻는데 '확인되지 않음'이거나 연락할 시각을 정하기 전에 모를 때 호출한다. 전화·문자 툴은 스스로 같은 확인을 하므로 그 앞에 꼭 부를 필요는 없다.",
     "input_schema": _obj({"hospital_id": HID}, ["hospital_id"])},
    {"name": "record_hospital_hours",
     "description": "병원이 문자나 통화로 알려 준 영업시간을 저장한다. 병원 답에 요일별 진료시간이 분명히 있을 때만 호출한다.",
     "input_schema": _obj({"request_id": {**S, "description": "C-숫자"},
                           "quote": {**S, "description": "영업시간을 말한 병원 문구 그대로"},
                           "days": {"type": "array", "items": hours.DAY_SCHEMA},
                           "open_on_holidays": {"type": "boolean", "description": "공휴일에도 진료한다고 병원이 말했으면 true"}}, ["request_id", "quote", "days"])},
    {"name": "check_hospital_prices",
     "description": "비파트너 병원의 울쎄라 가격을 확인한다. 저장된 가격이 없으면 그 병원 홈페이지(이벤트, 수가표 이미지 포함)에서 찾아 저장한다(1분쯤 걸릴 수 있음). 울쎄라 가격을 묻는데 get_hospital_profile 에 known_prices 가 없으면 병원에 문의하기 전에 호출한다.",
     "input_schema": _obj({"hospital_id": HID, "procedure": S}, ["hospital_id", "procedure"])},
    {"name": "record_price_quote",
     "description": "비파트너 병원이 통화나 문자로 말한 울쎄라 가격을 저장한다. 다음 환자에게도 쓰이므로 병원이 실제로 한 말만 넣는다. 통화 기록(get_request_status)이나 병원 문자(get_hospital_messages)에 시술 가격, 부가세, 추가 비용이 나오면 사용자에게 알리기 전에 호출한다. 샷 수나 기종마다 가격이 다르면 하나씩 따로 부른다. 나중에 빈칸(부가세 등)의 답이 오면 금액 없이 그 항목만 넣어 다시 부른다. 예약금은 넣지 않는다. 결과의 message 를 따른다.",
     "input_schema": _obj({"request_id": {**S, "description": "C-숫자"},
                           "quotes": {"type": "array", "items": S, "description": "근거가 되는 병원의 말을 기록에서 그대로 옮긴 문구들 (우리 쪽 말은 넣지 않는다)"},
                           "amount_min": {"type": "integer", "description": "병원이 말한 금액(원). 부가세를 더하거나 계산하지 않는다. 범위면 낮은 쪽"},
                           "amount_max": {"type": "integer", "description": "범위로 말했을 때 높은 쪽(원)"},
                           "shots": {"type": "integer", "description": "그 가격의 샷 수. 대화에 나왔을 때만"},
                           "variant": {**S, "description": "기종 (예: 울쎄라 프라임). 대화에 나왔을 때만"},
                           "vat": {"type": "string", "enum": ["included", "excluded"], "description": "부가세 포함/별도. 병원이 분명히 답했을 때만"},
                           "extra_cost": {**S, "description": "마취·진료비 등 추가 비용에 대한 병원 답을 한국어로 짧게 (없다고 했으면 '없음'). 답이 없었으면 비운다"},
                           "valid_until": {**DATE, "description": "병원이 이벤트 기한을 말했을 때만 YYYY-MM-DD"}}, ["request_id", "quotes"])},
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
    {"name": "remember",
     "description": "이 회원에 대해 다음 대화에서도 쓸 내용을 하나씩 짧게 기억한다. 계속 쓰일 것만 저장한다: 원하는 방식(문자 선호, 여의사 선호), 여행·시술 계획, 관심 시술·병원. 이번 대화에서만 쓰는 것, 이미 프로필에 있는 것, 예약·가격처럼 툴로 조회되는 것, 다른 사람의 정보는 저장하지 않는다.",
     "input_schema": _obj({"kind": {"type": "string", "enum": list(assistant.KINDS), "description": ", ".join(f"{k}={v}" for k, v in assistant.KINDS.items())},
                           "content": {**S, "description": "한 문장 (200자 이내). 예: '전화보다 문자 문의를 선호함'"},
                           "user_agreed": {"type": "boolean", "description": "health 일 때만. 기억해도 되는지 물어 회원이 그렇다고 답했으면 true"}}, ["kind", "content"])},
    {"name": "forget",
     "description": "기억 하나를 지운다. 회원이 잊어 달라고 하거나, 새로 들은 내용과 달라 낡은 기억일 때 (바뀐 내용은 지운 뒤 remember 로 새로 저장).",
     "input_schema": _obj({"memory_id": {"type": "integer", "description": "[상황]의 기억 번호 (#숫자)"}}, ["memory_id"])},
    {"name": "recall_past_chat",
     "description": "이 회원의 지난 대화에서 찾는다. '지난번에 말한 병원', '저번에 알려 준 가격'처럼 이번 대화에 없는 것을 가리킬 때 쓴다.",
     "input_schema": _obj({"query": {**S, "description": "찾을 단어 (병원 이름, 시술 등)"}}, ["query"])},
    {"name": "escalate_red_flag",
     "description": "심한 통증, 출혈, 고열, 호흡 곤란, 심한 붓기·발진 등 위험 신호가 있으면 다른 어떤 답변보다 먼저 호출해 응급 연락처와 시술 병원 연락처를 받는다. 진단하지 않는다.",
     "input_schema": _obj({"symptom": {**S, "description": "사용자가 말한 증상 그대로"},
                           "booking_id": {**S, "description": "관련 예약이 있으면 P-/C- id"}}, ["symptom"])},
]
assert {t["name"] for t in TOOLS} == set(FUNCS), "툴 정의와 구현이 어긋남"
