"""2단계 파트너 예약 시스템: 병원 정보·예약 가능 시간·예약 요청을 DB 에 두고, 병원 관리자 화면 API 를 제공한다.

원칙: AI 는 요청만 하고 확정은 병원이 한다.
상태: requested(병원 확인 대기) → confirmed(확정) → visited(방문 완료) | no_show(노쇼)
      requested → alternative(대안 일정: 병원이 다른 시간을 제안하거나 거절) → 사용자가 다시 고르면 requested
      어느 단계에서든 사용자가 취소하면 canceled
"""

import json
import re
import sqlite3
import zlib
from datetime import date, datetime

from . import db
from .agent_data import HOSPITALS, PARTNER_SLOTS
from .worker import KST

STATUS_KO = {"requested": "병원 확인 대기", "confirmed": "확정", "alternative": "대안 일정 제안", "canceled": "취소",
             "visited": "방문 완료", "no_show": "노쇼"}
ACTIVE = ("requested", "confirmed")  # 이 상태의 예약이 시간을 차지한다
HOSPITAL_ACTIONS = {"confirm": (("requested",), "confirmed"), "propose": (("requested",), "alternative"),
                    "decline": (("requested",), "alternative"), "visited": (("confirmed",), "visited"),
                    "no_show": (("confirmed",), "no_show")}
TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def now() -> str:
    return datetime.now(KST).isoformat(timespec="minutes")


def partners() -> list[dict]:
    return [h for h in HOSPITALS if h["partner"]]


def _partner(hid) -> dict:
    h = next((h for h in partners() if h["id"] == hid), None)
    if not h:
        raise ValueError(f"파트너 병원이 아닙니다: {hid}")
    return h


# ---------------------------------------------------------------------------- 병원 정보
def _seed(h: dict) -> dict:
    return {"procedures": h["procedures"], "interpreter": h["interpreter"], **h["profile"], "times": PARTNER_SLOTS}


# 예약 후 안내: 보내는 시점(followup 의 종류와 같은 이름)과 항목
GUIDE_WHEN = {"confirmed": "예약 확정 직후", "remind_eve": "방문 전날", "remind_day": "방문 당일",
              "after_d1": "시술 다음 날", "after_d3": "시술 3일째"}
GUIDE_TOPICS = ("준비물", "오시는 길·주차", "당일 유의사항", "시술 후 관리", "취소·변경", "기타")


def guides_for(p: dict, procedure: str, when: str | None = None) -> list[dict]:
    """그 시술(또는 전체 시술)에 해당하는 안내. when 을 주면 그 시점 것만."""
    return [{**g, "when_ko": GUIDE_WHEN[g["when"]]} for g in p.get("guides", [])
            if g["procedure"] in ("", procedure) and (when is None or g["when"] == when)]


def profile(path: str, h: dict) -> dict:
    """병원이 관리자 페이지에서 등록한 정보. 처음엔 샘플 프로필로 채운다."""
    db.run(path, "INSERT OR IGNORE INTO partner_profiles (hospital_id, name, profile) VALUES (?, ?, ?)",
           h["id"], h["name"], json.dumps(_seed(h), ensure_ascii=False))
    return json.loads(db.one(path, "SELECT profile FROM partner_profiles WHERE hospital_id = ?", h["id"])["profile"])


def _text(v, field: str, limit: int, required: bool = False) -> str:
    if not isinstance(v, str) or len(v.strip()) > limit or (required and not v.strip()):
        raise ValueError(f"{field}: {limit}자 이하로 입력하세요" + (" (필수)" if required else ""))
    return v.strip()


def _times(v) -> list[str]:
    if not isinstance(v, list) or not all(isinstance(t, str) and TIME.match(t) for t in v):
        raise ValueError("예약 시간은 HH:MM 목록이어야 합니다")
    return sorted(set(v))


def save_profile(path: str, hid: int, d: dict) -> dict:
    """관리자 입력을 검증해 저장. 사전 질문 key 는 같은 문구면 유지해 기존 답변과 이어지게 한다."""
    h = _partner(hid)
    old = profile(path, h)
    if not isinstance(d, dict):
        raise ValueError("profile 이 필요합니다")
    rows = d.get("procedures")
    if not isinstance(rows, list) or not rows or len(rows) > 30:
        raise ValueError("시술을 1개 이상 30개 이하로 등록하세요")
    procs, prices, notes = [], {}, {}
    for r in rows:
        if not isinstance(r, dict):
            raise ValueError("시술 형식이 잘못됐습니다")
        name = _text(r.get("name", ""), "시술 이름", 40, True)
        if name in procs:
            raise ValueError(f"같은 시술이 두 번 있습니다: {name}")
        procs.append(name)
        if price := _text(r.get("price", ""), "가격", 100):
            prices[name] = price
        if note := _text(r.get("note", ""), "유의사항", 200):
            notes[name] = note
    doctors = []
    for r in d.get("doctors") or []:
        if not isinstance(r, dict):
            raise ValueError("의료진 형식이 잘못됐습니다")
        if isinstance(r.get("procedures"), list):  # 저장된 형식(목록)과 화면 입력(쉼표 구분) 모두 받음
            r = {**r, "procedures": ", ".join(map(str, r["procedures"]))}
        doc = {"name": _text(r.get("name", ""), "의료진 이름", 40, True),
               "procedures": [p.strip() for p in _text(r.get("procedures", ""), "담당 시술", 200).split(",") if p.strip()],
               "career": _text(r.get("career", ""), "경력", 200)}
        doctors.append(doc)
    old_keys = {f["label"]: f["key"] for f in old.get("required_fields", [])}
    fields = []
    for r in d.get("required_fields") or []:
        if not isinstance(r, dict):
            raise ValueError("사전 질문 형식이 잘못됐습니다")
        label = _text(r.get("label", ""), "사전 질문", 80, True)
        fields.append({"key": old_keys.get(label) or f"q{zlib.crc32(label.encode())}", "label": label,
                       "sensitive": r.get("sensitive") is True, "optional": r.get("optional") is True})
    guides = []
    rows = d.get("guides") or []
    if not isinstance(rows, list) or len(rows) > 30:
        raise ValueError("예약 후 안내는 30개 이하로 등록하세요")
    for r in rows:
        if not isinstance(r, dict) or r.get("when") not in GUIDE_WHEN or r.get("topic") not in GUIDE_TOPICS:
            raise ValueError("예약 후 안내의 보낼 시점·항목을 목록에서 고르세요")
        proc = _text(r.get("procedure", ""), "안내 대상 시술", 40)
        if proc and proc not in procs:
            raise ValueError(f"예약 후 안내의 시술이 등록된 시술에 없습니다: {proc}")
        guides.append({"when": r["when"], "procedure": proc, "topic": r["topic"],
                       "text": _text(r.get("text", ""), "안내 내용", 500, True)})
    interp = d.get("interpreter") or []
    if not isinstance(interp, list) or not all(isinstance(x, str) and 0 < len(x.strip()) <= 20 for x in interp):
        raise ValueError("통역 언어는 20자 이하 목록이어야 합니다")
    p = {"procedures": procs, "interpreter": [x.strip() for x in interp], "prices": prices, "notes": notes,
         "doctors": doctors, "prepare": _text(d.get("prepare", ""), "준비물", 300),
         "cancel_policy": _text(d.get("cancel_policy", ""), "취소 정책", 300), "required_fields": fields,
         "times": _times(d.get("times", [])), "guides": guides}
    db.run(path, "UPDATE partner_profiles SET profile = ?, updated_at = CURRENT_TIMESTAMP WHERE hospital_id = ?",
           json.dumps(p, ensure_ascii=False), hid)
    return p


# ---------------------------------------------------------------------------- 예약 가능 시간
def day_grid(path: str, hid: int, d: str) -> list[dict]:
    """그날의 시간별 상태: open(예약 가능), closed(병원이 닫음), booked(예약 있음)."""
    defaults = set(profile(path, _partner(hid))["times"])
    times = set(defaults)
    over = {r["time"]: r["open"] for r in db.rows(path, "SELECT time, open FROM slot_overrides WHERE hospital_id = ? AND date = ?", hid, d)}
    times |= {t for t, o in over.items() if o}
    booked = {r["time"]: r for r in db.rows(
        path, f"SELECT id, time, status FROM bookings WHERE hospital_id = ? AND date = ? AND status IN {ACTIVE}", hid, d)}
    grid = []
    for t in sorted(times):
        state = "booked" if t in booked else ("closed" if over.get(t) == 0 else "open")
        grid.append({"time": t, "state": state, "booking_id": booked[t]["id"] if t in booked else None,
                     "default": t in defaults})
    return grid


def available(path: str, hid: int, d: str) -> list[str]:
    return [g["time"] for g in day_grid(path, hid, d) if g["state"] == "open"]


def set_slot(path: str, hid: int, d: str, t: str, is_open: bool) -> list[dict]:
    _partner(hid)
    date.fromisoformat(d)
    if not TIME.match(t or ""):
        raise ValueError("시간은 HH:MM 형식이어야 합니다")
    db.run(path, "INSERT OR REPLACE INTO slot_overrides (hospital_id, date, time, open) VALUES (?, ?, ?, ?)", hid, d, t, int(is_open))
    if is_open:
        _notify_waitlist(path, hid, d)
    return day_grid(path, hid, d)


def _notify_waitlist(path: str, hid: int, d: str) -> None:
    if available(path, hid, d):
        db.run(path, "UPDATE waitlist SET notified_at = ? WHERE hospital_id = ? AND date = ? AND notified_at IS NULL", now(), hid, d)


# ---------------------------------------------------------------------------- 예약
def _row(path: str, bid: int) -> dict | None:
    return db.one(path, "SELECT * FROM bookings WHERE id = ?", bid)


def _history(b: dict, by: str, status: str, note: str = "") -> str:
    return json.dumps(json.loads(b["history"]) + [{"at": now(), "by": by, "status": status, "note": note}], ensure_ascii=False)


def view(path: str, bid: int) -> dict | None:
    """에이전트·환자 화면용 예약 정보."""
    b = _row(path, bid)
    if not b:
        return None
    h = _partner(b["hospital_id"])
    return {"id": f"P-{b['id']}", "hospital_id": h["id"], "hospital": h["name"], "procedure": b["procedure"],
            "date": b["date"], "time": b["time"], "status": b["status"], "status_ko": STATUS_KO[b["status"]],
            "offer": json.loads(b["offer"]) if b["offer"] else None, "hospital_message": b["message"],
            "updated_at": b["updated_at"]}


def create_booking(path: str, h: dict, proc: str, d: str, t: str, answers: dict, consent: bool, patient: dict, user_id=None) -> dict:
    if t not in available(path, h["id"], d):
        raise ValueError(f"{d} {t} 는 예약 가능한 시간이 아닙니다. get_slots 로 다시 확인하세요.")
    try:
        cur = db.run(path, "INSERT INTO bookings (hospital_id, procedure, date, time, answers, sensitive_consent, patient, user_id, history) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", h["id"], proc, d, t, json.dumps(answers, ensure_ascii=False),
                     int(consent), json.dumps(patient, ensure_ascii=False), user_id,
                     json.dumps([{"at": now(), "by": "환자", "status": "requested", "note": ""}], ensure_ascii=False))
    except sqlite3.IntegrityError:
        raise ValueError(f"{d} {t} 는 방금 다른 예약이 들어갔습니다. get_slots 로 다시 확인하세요.")
    return view(path, cur.lastrowid)


def user_cancel(path: str, bid: int) -> dict:
    b = _row(path, bid)
    if not b or b["status"] in ("canceled", "visited", "no_show"):
        raise ValueError(f"취소할 수 없는 예약입니다 (상태: {STATUS_KO.get(b['status']) if b else '없음'})")
    db.run(path, "UPDATE bookings SET status = 'canceled', history = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
           _history(b, "환자", "canceled"), bid)
    _notify_waitlist(path, b["hospital_id"], b["date"])
    return view(path, bid)


def user_change(path: str, bid: int, d: str, t: str) -> dict:
    b = _row(path, bid)
    if not b or b["status"] not in ("requested", "confirmed", "alternative"):
        raise ValueError(f"변경할 수 없는 예약입니다 (상태: {STATUS_KO.get(b['status']) if b else '없음'})")
    if t not in available(path, b["hospital_id"], d):
        raise ValueError(f"{d} {t} 는 예약 가능한 시간이 아닙니다. get_slots 로 다시 확인하세요.")
    try:
        db.run(path, "UPDATE bookings SET date = ?, time = ?, status = 'requested', offer = NULL, history = ?, "
                     "updated_at = CURRENT_TIMESTAMP WHERE id = ?", d, t, _history(b, "환자", "requested", f"{d} {t} 로 변경 요청"), bid)
    except sqlite3.IntegrityError:
        raise ValueError(f"{d} {t} 는 방금 다른 예약이 들어갔습니다.")
    _notify_waitlist(path, b["hospital_id"], b["date"])
    return view(path, bid)


def hospital_act(path: str, hid: int, bid: int, action: str, times=None, message: str = "") -> dict:
    """병원 관리자의 확정·제안·거절·방문 처리."""
    b = _row(path, bid)
    if not b or b["hospital_id"] != hid:
        raise ValueError("이 병원의 예약이 아닙니다")
    if action not in HOSPITAL_ACTIONS:
        raise ValueError(f"없는 작업입니다: {action}")
    allowed, to = HOSPITAL_ACTIONS[action]
    if b["status"] not in allowed:
        raise ValueError(f"'{STATUS_KO[b['status']]}' 상태에서는 할 수 없는 작업입니다")
    message = _text(message or "", "병원 메시지", 200)
    offer = None
    if action == "propose":
        if not isinstance(times, list) or not 1 <= len(times) <= 3:
            raise ValueError("제안할 시간을 1~3개 고르세요")
        for x in times:
            date.fromisoformat(str(x.get("date")) if isinstance(x, dict) else "")
            if not TIME.match(str(x.get("time"))):
                raise ValueError("시간은 HH:MM 형식이어야 합니다")
        offer = json.dumps([{"date": x["date"], "time": x["time"]} for x in times], ensure_ascii=False)
    if action == "decline" and not message:
        raise ValueError("거절할 때는 환자에게 전할 사유를 적어 주세요")
    db.run(path, "UPDATE bookings SET status = ?, offer = ?, message = ?, history = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
           to, offer, message or None, _history(b, "병원", to, message), bid)
    if to == "alternative":
        _notify_waitlist(path, hid, b["date"])
    v = view(path, bid)
    what = {"confirm": "예약을 확정했습니다", "propose": "예약에 다른 시간을 제안했습니다", "decline": "예약을 거절했습니다",
            "visited": "예약을 방문 완료로 처리했습니다", "no_show": "예약을 노쇼로 처리했습니다"}[action]
    db.add_event(path, v["id"], f"{v['hospital']}이(가) {v['id']} {v['procedure']} {what}", v)
    return admin_booking(_row(path, bid))


def admin_booking(b: dict) -> dict:
    """관리자 화면용: 환자 정보와 사전 질문 답변을 포함."""
    p = json.loads(b["patient"])
    return {**{k: b[k] for k in ("id", "procedure", "date", "time", "status", "message", "created_at", "updated_at")},
            "status_ko": STATUS_KO[b["status"]], "answers": json.loads(b["answers"]), "sensitive_consent": bool(b["sensitive_consent"]),
            "offer": json.loads(b["offer"]) if b["offer"] else None, "history": json.loads(b["history"]),
            "patient": {k: p.get(k, "") for k in ("name", "name_en", "nationality", "korean", "phone", "email", "stay_from", "stay_to")}}


def add_waitlist(path: str, h: dict, d: str, proc: str, patient: dict, user_id=None) -> dict:
    cur = db.run(path, "INSERT INTO waitlist (hospital_id, date, procedure, patient, user_id) VALUES (?, ?, ?, ?, ?)",
                 h["id"], d, proc, json.dumps(patient, ensure_ascii=False), user_id)
    return {"waitlist_id": cur.lastrowid, "hospital": h["name"], "date": d, "procedure": proc}


def add_notice(path: str, bid: int, kind: str, minutes, message: str) -> dict:
    b = _row(path, bid)
    if not b or b["status"] not in ACTIVE:
        raise ValueError("진행 중인 예약(병원 확인 대기·확정)에만 알릴 수 있습니다")
    db.run(path, "INSERT INTO notices (booking_id, kind, minutes, message) VALUES (?, ?, ?, ?)",
           bid, kind, minutes if isinstance(minutes, int) else None, (message or "")[:200])
    return {"booking_id": f"P-{bid}", "hospital": _partner(b["hospital_id"])["name"], "kind": kind, "minutes": minutes,
            "message": "병원 관리자 화면에 알림이 표시됩니다."}


def inbox(path: str, hid: int) -> dict:
    _partner(hid)
    bookings = [admin_booking(b) for b in db.rows(path, "SELECT * FROM bookings WHERE hospital_id = ? ORDER BY date, time", hid)]
    notices = db.rows(path, "SELECT n.*, b.date, b.time, b.patient FROM notices n JOIN bookings b ON b.id = n.booking_id "
                            "WHERE b.hospital_id = ? ORDER BY n.id DESC LIMIT 50", hid)
    for n in notices:
        n["patient"] = json.loads(n["patient"]).get("name", "")
    waits = db.rows(path, "SELECT id, date, procedure, patient, notified_at, created_at FROM waitlist WHERE hospital_id = ? ORDER BY date", hid)
    for w in waits:
        w["patient"] = json.loads(w["patient"]).get("name", "")
    return {"bookings": bookings, "notices": notices, "waitlist": waits}


# ---------------------------------------------------------------------------- 관리자 HTTP API
def handle_admin(method: str, path_: str, query: dict, body: dict, dbpath: str):
    """/api/admin/... 요청 처리. (상태 코드, JSON) 또는 None(없는 경로)."""
    parts = path_.strip("/").split("/")[2:]  # api/admin/ 뒤
    try:
        if parts == ["hospitals"] and method == "GET":
            return 200, {"hospitals": [{"id": h["id"], "name": h["name"], "area": h["area"]} for h in partners()]}
        if not parts or not parts[0].isdigit():
            return None
        hid, rest = int(parts[0]), parts[1:]
        _partner(hid)
        if rest == ["inbox"] and method == "GET":
            return 200, inbox(dbpath, hid)
        if len(rest) == 2 and rest[0] == "bookings" and rest[1].isdigit() and method == "POST":
            return 200, hospital_act(dbpath, hid, int(rest[1]), str(body.get("action")), body.get("times"), body.get("message") or "")
        if rest == ["notices", "read"] and method == "POST":
            db.run(dbpath, "UPDATE notices SET read_at = ? WHERE read_at IS NULL AND booking_id IN "
                           "(SELECT id FROM bookings WHERE hospital_id = ?)", now(), hid)
            return 200, {"ok": True}
        if rest == ["slots"] and method == "GET":
            d = query.get("date") or datetime.now(KST).date().isoformat()
            date.fromisoformat(d)
            return 200, {"date": d, "grid": day_grid(dbpath, hid, d)}
        if rest == ["slots"] and method == "POST":
            d = str(body.get("date"))
            return 200, {"date": d, "grid": set_slot(dbpath, hid, d, str(body.get("time")), body.get("open") is True)}
        if rest == ["profile"] and method == "GET":
            return 200, {"profile": profile(dbpath, _partner(hid))}
        if rest == ["profile"] and method == "POST":
            return 200, {"profile": save_profile(dbpath, hid, body.get("profile"))}
    except ValueError as e:
        return 400, {"error": str(e) if "Invalid isoformat" not in str(e) else "날짜는 YYYY-MM-DD 형식이어야 합니다"}
    except (TypeError, AttributeError, KeyError):
        return 400, {"error": "요청 형식이 잘못됐습니다"}
    return None


def my_bookings(path: str, user_id=None) -> dict:
    """테스트 콘솔의 '내 예약': 파트너 예약, AI 전화 요청, 대기 등록. user_id 가 있으면 그 회원 것만"""
    mine, args = ("WHERE user_id = ?", (user_id,)) if user_id is not None else ("", ())
    bookings = [view(path, b["id"]) for b in db.rows(path, f"SELECT id FROM bookings {mine} ORDER BY id DESC", *args)]
    calls = db.rows(path, "SELECT r.id, r.status, r.note, r.outcome, r.next_at, r.created_at, h.name AS hospital, r.payload "
                          f"FROM requests r LEFT JOIN hospitals h ON h.id = r.hospital_id {mine.replace('user_id', 'r.user_id')} ORDER BY r.id DESC", *args)
    for c in calls:
        p = json.loads(c.pop("payload"))
        c.update(id=f"C-{c['id']}", procedure=p.get("procedure"), slots=p.get("slots"),
                 outcome=json.loads(c["outcome"]) if c["outcome"] else None)
    waits = db.rows(path, f"SELECT id, hospital_id, date, procedure, notified_at FROM waitlist {mine} ORDER BY id DESC", *args)
    for w in waits:
        w["hospital"] = _partner(w["hospital_id"])["name"]
    return {"bookings": bookings, "calls": calls, "waitlist": waits}
