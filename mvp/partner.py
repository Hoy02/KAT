"""2단계 파트너 예약 시스템: 병원 정보·예약 가능 시간·예약 요청을 DB 에 두고, 병원 관리자 화면 API 를 제공한다.

원칙: AI 는 요청만 하고 확정은 병원이 한다.
상태: requested(병원 확인 대기) → confirmed(확정) → visited(방문 완료) | no_show(노쇼)
      requested → alternative(대안 일정: 병원이 다른 시간을 제안하거나 거절) → 사용자가 다시 고르면 requested
      어느 단계에서든 사용자가 취소하면 canceled
"""

import json
import re
import zlib
from datetime import date, datetime, time

import pymysql

from . import crypto, db, hospitals, images
from .worker import KST, iso

STATUS_KO = {"requested": "병원 확인 대기", "confirmed": "확정", "alternative": "대안 일정 제안", "canceled": "취소",
             "visited": "방문 완료", "no_show": "노쇼"}
ACTIVE = ("requested", "confirmed")  # 이 상태의 예약이 시간을 차지한다
HOSPITAL_ACTIONS = {"confirm": (("requested",), "confirmed"), "propose": (("requested",), "alternative"),
                    "decline": (("requested",), "alternative"), "visited": (("confirmed",), "visited"),
                    "no_show": (("confirmed",), "no_show")}
TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
ACTOR = {"환자": "patient", "병원": "hospital"}
ACTOR_KO = {"patient": "환자", "hospital": "병원", "agent": "에이전트", "system": "시스템"}
# 병원 관리자 화면에 보이는 환자 정보 (예약 시점 사본). 건강 정보는 넣지 않는다
SNAPSHOT = ("name", "name_en", "nationality", "korean", "phone", "email", "stay_from", "stay_to")


def _local(col: str) -> str:
    """UTC 컬럼을 한국 시간 날짜·시각 문자열로 고르는 SQL 조각."""
    kst = f"CONVERT_TZ({col}, '+00:00', '+09:00')"
    return f"DATE_FORMAT({kst}, '%Y-%m-%d') AS date, DATE_FORMAT({kst}, '%H:%i') AS time"


B_COLS = f"b.*, p.name_ko AS `procedure`, {_local('b.starts_at')}"


def _utc(d: str, t: str = "00:00") -> str:
    """한국 날짜·시각 → DB 에 넣는 UTC ISO 문자열."""
    return iso(datetime.combine(date.fromisoformat(d), time.fromisoformat(t), KST))


def partners(path: str) -> list[dict]:
    return [h for h in hospitals.load(path) if h["partner"]]


def _partner(path: str, hid) -> dict:
    h = hospitals.get(path, hid) if isinstance(hid, int) else None
    if not h or not h["partner"]:
        raise ValueError(f"파트너 병원이 아닙니다: {hid}")
    return h


def won(text: str) -> int | None:
    """'샘플 가격 30만 원 (1회)' → 300000. 못 읽으면 None."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*만\s*원", text or "")
    return round(float(m[1]) * 10000) if m else None


def _procedure_ids(path: str, names: list[str]) -> dict[str, int]:
    """시술 이름 → id. 병원이 새로 등록한 시술은 카드 없이 목록에만 추가한다."""
    for n in names:
        db.run(path, "INSERT IGNORE INTO procedures (code, name_ko, source) VALUES (CONCAT('custom-', CRC32(?)), ?, '병원 등록')", n, n)
    if not names:
        return {}
    got = db.rows(path, f"SELECT id, name_ko FROM procedures WHERE name_ko IN ({', '.join('?' * len(names))})", *names)
    return {r["name_ko"]: r["id"] for r in got}


# ---------------------------------------------------------------------------- 병원 정보
# 예약 후 안내: 보내는 시점(followup 의 종류와 같은 이름)과 항목
GUIDE_WHEN = {"confirmed": "예약 확정 직후", "remind_eve": "방문 전날", "remind_day": "방문 당일",
              "after_d1": "시술 다음 날", "after_d3": "시술 3일째"}
GUIDE_TOPICS = ("준비물", "오시는 길·주차", "당일 유의사항", "시술 후 관리", "취소·변경", "기타")


def guides_for(p: dict, procedure: str, when: str | None = None) -> list[dict]:
    """그 시술(또는 전체 시술)에 해당하는 안내. when 을 주면 그 시점 것만."""
    return [{**g, "when_ko": GUIDE_WHEN[g["when"]]} for g in p.get("guides", [])
            if g["procedure"] in ("", procedure) and (when is None or g["when"] == when)]


def profile(path: str, h: dict) -> dict:
    """병원이 관리자 페이지에서 등록한 정보 (처음 값은 seed_mysql 의 샘플).
    shortcut: 시술 순서는 시술 id 순, 병원이 정한 순서가 필요하면 hospital_procedures 에 순번 컬럼 추가"""
    hid = h["id"]
    ps = db.one(path, "SELECT * FROM partner_settings WHERE hospital_id = ?", hid) or {}
    js = lambda k, empty: json.loads(ps[k]) if ps.get(k) else empty
    procs = db.rows(path, "SELECT p.name_ko, hp.price_note FROM hospital_procedures hp JOIN procedures p ON p.id = hp.procedure_id "
                          "WHERE hp.hospital_id = ? ORDER BY p.id", hid)
    doctors = db.rows(path, "SELECT display_name, procedures, career FROM doctors WHERE hospital_id = ? ORDER BY id", hid)
    times = [r["time"] for r in db.rows(path, "SELECT DISTINCT time FROM slot_rules WHERE hospital_id = ? ORDER BY time", hid)]
    return {"procedures": [r["name_ko"] for r in procs], "interpreter": js("interpreter_langs", []),
            "prices": {r["name_ko"]: r["price_note"] for r in procs if r["price_note"]}, "notes": js("notes", {}),
            "doctors": [{"name": d["display_name"], "procedures": json.loads(d["procedures"] or "[]"), "career": d["career"] or ""}
                        for d in doctors],
            "prepare": ps.get("prepare") or "", "cancel_policy": ps.get("cancel_policy") or "",
            "required_fields": js("required_fields", []), "times": times, "guides": js("guides", [])}


def write_profile(path: str, hid: int, p: dict) -> None:
    """profile() 모양의 dict 를 테이블들에 한 번에 저장 (관리자 저장·샘플 적재 공용)."""
    ids = _procedure_ids(path, p["procedures"])
    J = lambda v: json.dumps(v, ensure_ascii=False)
    stmts = [("DELETE FROM hospital_procedures WHERE hospital_id = ?", hid), ("DELETE FROM doctors WHERE hospital_id = ?", hid),
             ("DELETE FROM slot_rules WHERE hospital_id = ?", hid)]
    for n in p["procedures"]:
        price = p["prices"].get(n, "")
        stmts.append(("INSERT INTO hospital_procedures (hospital_id, procedure_id, price_min, price_max, price_note, source) "
                      "VALUES (?, ?, ?, ?, ?, 'partner')", hid, ids[n], won(price), won(price), price))
    for d in p["doctors"]:
        stmts.append(("INSERT INTO doctors (hospital_id, display_name, career, procedures) VALUES (?, ?, ?, ?)",
                      hid, d["name"], d["career"], J(d["procedures"])))
    for wd in range(7):  # 예약 시간은 요일 무관 (관리자 화면이 요일을 받지 않음)
        stmts += [("INSERT INTO slot_rules (hospital_id, weekday, time) VALUES (?, ?, ?)", hid, wd, t) for t in p["times"]]
    stmts.append(("INSERT INTO partner_settings (hospital_id, interpreter_langs, prepare, cancel_policy, required_fields, notes, guides) "
                  "VALUES (?, ?, ?, ?, ?, ?, ?) AS n ON DUPLICATE KEY UPDATE interpreter_langs = n.interpreter_langs, prepare = n.prepare, "
                  "cancel_policy = n.cancel_policy, required_fields = n.required_fields, notes = n.notes, guides = n.guides",
                  hid, J(p["interpreter"]), p["prepare"], p["cancel_policy"], J(p["required_fields"]), J(p["notes"]), J(p.get("guides", []))))
    db.batch(path, stmts)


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
    h = _partner(path, hid)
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
    write_profile(path, hid, p)
    return p


# ---------------------------------------------------------------------------- 예약 가능 시간
def day_grid(path: str, hid: int, d: str) -> list[dict]:
    """그날의 시간별 상태: open(예약 가능), closed(병원이 닫음), booked(예약 있음)."""
    _partner(path, hid)
    defaults = {r["time"] for r in db.rows(path, "SELECT time FROM slot_rules WHERE hospital_id = ? AND weekday = ?",
                                            hid, date.fromisoformat(d).weekday())}
    times = set(defaults)
    over = {r["time"]: r["open"] for r in db.rows(path, "SELECT time, open FROM slot_overrides WHERE hospital_id = ? AND date = ?", hid, d)}
    times |= {t for t, o in over.items() if o}
    nxt = date.fromordinal(date.fromisoformat(d).toordinal() + 1).isoformat()
    booked = {r["time"]: r for r in db.rows(
        path, f"SELECT b.id, {_local('b.starts_at')} FROM bookings b WHERE b.hospital_id = ? AND b.starts_at >= ? AND b.starts_at < ? "
              f"AND b.status IN {ACTIVE}", hid, _utc(d), _utc(nxt))}
    grid = []
    for t in sorted(times):
        state = "booked" if t in booked else ("closed" if over.get(t) == 0 else "open")
        grid.append({"time": t, "state": state, "booking_id": booked[t]["id"] if t in booked else None,
                     "default": t in defaults})
    return grid


def available(path: str, hid: int, d: str) -> list[str]:
    return [g["time"] for g in day_grid(path, hid, d) if g["state"] == "open"]


def set_slot(path: str, hid: int, d: str, t: str, is_open: bool) -> list[dict]:
    _partner(path, hid)
    date.fromisoformat(d)
    if not TIME.match(t or ""):
        raise ValueError("시간은 HH:MM 형식이어야 합니다")
    db.run(path, "REPLACE INTO slot_overrides (hospital_id, date, time, open) VALUES (?, ?, ?, ?)", hid, d, t, int(is_open))
    if is_open:
        _notify_waitlist(path, hid, d)
    return day_grid(path, hid, d)


def _notify_waitlist(path: str, hid: int, d: str) -> None:
    if available(path, hid, d):
        db.run(path, "UPDATE waitlist SET notified_at = UTC_TIMESTAMP() WHERE hospital_id = ? AND date = ? AND notified_at IS NULL", hid, d)


# ---------------------------------------------------------------------------- 예약
def _row(path: str, bid: int) -> dict | None:
    return db.one(path, f"SELECT {B_COLS} FROM bookings b JOIN procedures p ON p.id = b.procedure_id WHERE b.id = ?", bid)


def _event(by: str, status: str, note: str = "") -> tuple:
    """상태 이력 한 줄. 바로 앞 문장에서 바꾼 예약 id 는 @b."""
    return ("INSERT INTO booking_events (booking_id, actor, status, note) VALUES (@b, ?, ?, ?)", ACTOR[by], status, note or None)


def _update(path: str, bid: int, sql: str, args: tuple, by: str, status: str, note: str = "") -> None:
    """예약을 바꾸고 이력을 남긴다 (한 트랜잭션)."""
    db.batch(path, [("SET @b = ?", bid), (sql, *args, bid), _event(by, status, note)])


def view(path: str, bid: int) -> dict | None:
    """에이전트·환자 화면용 예약 정보."""
    b = _row(path, bid)
    if not b:
        return None
    h = _partner(path, b["hospital_id"])
    return {"id": f"P-{b['id']}", "hospital_id": h["id"], "hospital": h["name"], "procedure": b["procedure"],
            "date": b["date"], "time": b["time"], "status": b["status"], "status_ko": STATUS_KO[b["status"]],
            "offer": json.loads(b["offer"]) if b["offer"] else None, "hospital_message": b["message"],
            "updated_at": b["updated_at"]}


def create_booking(path: str, h: dict, proc: str, d: str, t: str, answers: dict, consent: bool, patient: dict, user_id) -> dict:
    if user_id is None:
        raise ValueError("로그인한 회원만 예약할 수 있습니다")
    if t not in available(path, h["id"], d):
        raise ValueError(f"{d} {t} 는 예약 가능한 시간이 아닙니다. get_slots 로 다시 확인하세요.")
    sensitive = {f["key"] for f in profile(path, h)["required_fields"] if f.get("sensitive")}
    stmts = [("INSERT INTO bookings (user_id, hospital_id, procedure_id, starts_at, patient_snapshot, sensitive_consent) "
              "VALUES (?, ?, (SELECT id FROM procedures WHERE name_ko = ?), ?, ?, ?)", user_id, h["id"], proc, _utc(d, t),
              json.dumps({k: patient.get(k, "") for k in SNAPSHOT}, ensure_ascii=False), int(consent)),
             ("SET @b = LAST_INSERT_ID()",), _event("환자", "requested")]
    if consent and sensitive & set(answers):  # 민감 답변은 그 동의 기록과 함께 남긴다
        stmts += [("INSERT INTO consents (user_id, kind, version, agreed_at, channel) VALUES (?, 'health', 'booking', UTC_TIMESTAMP(), 'agent')", user_id),
                  ("SET @c = LAST_INSERT_ID()",)]
    for k, v in answers.items():
        stmts.append(("INSERT INTO booking_answers (booking_id, field_key, value, is_sensitive, consent_id) VALUES (@b, ?, ?, ?, IF(?, @c, NULL))",
                      k, crypto.seal(v), k in sensitive, k in sensitive))  # 답변은 모두 암호화 (민감 여부는 병원이 정한 표시일 뿐)
    stmts.append(("SELECT @b AS id",))
    try:
        bid = db.batch(path, stmts)[0]["id"]
    except pymysql.err.IntegrityError:
        raise ValueError(f"{d} {t} 는 방금 다른 예약이 들어갔습니다. get_slots 로 다시 확인하세요.")
    return view(path, bid)


def user_cancel(path: str, bid: int) -> dict:
    b = _row(path, bid)
    if not b or b["status"] in ("canceled", "visited", "no_show"):
        raise ValueError(f"취소할 수 없는 예약입니다 (상태: {STATUS_KO.get(b['status']) if b else '없음'})")
    _update(path, bid, "UPDATE bookings SET status = 'canceled' WHERE id = ?", (), "환자", "canceled")
    _notify_waitlist(path, b["hospital_id"], b["date"])
    return view(path, bid)


def user_change(path: str, bid: int, d: str, t: str) -> dict:
    b = _row(path, bid)
    if not b or b["status"] not in ("requested", "confirmed", "alternative"):
        raise ValueError(f"변경할 수 없는 예약입니다 (상태: {STATUS_KO.get(b['status']) if b else '없음'})")
    if t not in available(path, b["hospital_id"], d):
        raise ValueError(f"{d} {t} 는 예약 가능한 시간이 아닙니다. get_slots 로 다시 확인하세요.")
    try:
        _update(path, bid, "UPDATE bookings SET starts_at = ?, status = 'requested', offer = NULL WHERE id = ?", (_utc(d, t),),
                "환자", "requested", f"{d} {t} 로 변경 요청")
    except pymysql.err.IntegrityError:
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
    _update(path, bid, "UPDATE bookings SET status = ?, offer = ?, message = ? WHERE id = ?", (to, offer, message or None), "병원", to, message)
    if to == "alternative":
        _notify_waitlist(path, hid, b["date"])
    v = view(path, bid)
    what = {"confirm": "예약을 확정했습니다", "propose": "예약에 다른 시간을 제안했습니다", "decline": "예약을 거절했습니다",
            "visited": "예약을 방문 완료로 처리했습니다", "no_show": "예약을 노쇼로 처리했습니다"}[action]
    db.add_event(path, v["id"], f"{v['hospital']}이(가) {v['id']} {v['procedure']} {what}", v)
    return admin_booking(path, _row(path, bid))


def admin_booking(path: str, b: dict) -> dict:
    """관리자 화면용: 환자 정보와 사전 질문 답변을 포함."""
    p = json.loads(b["patient_snapshot"])
    answers = {r["field_key"]: crypto.unseal(r["value"]) for r in
               db.rows(path, "SELECT field_key, value FROM booking_answers WHERE booking_id = ?", b["id"])}
    history = [{"at": r["at"], "by": ACTOR_KO[r["actor"]], "status": r["status"], "note": r["note"] or ""} for r in
               db.rows(path, "SELECT DATE_FORMAT(CONVERT_TZ(at, '+00:00', '+09:00'), '%Y-%m-%dT%H:%i+09:00') AS at, actor, status, note "
                             "FROM booking_events WHERE booking_id = ? ORDER BY id", b["id"])]
    return {**{k: b[k] for k in ("id", "procedure", "date", "time", "status", "message", "created_at", "updated_at")},
            "status_ko": STATUS_KO[b["status"]], "answers": answers, "sensitive_consent": bool(b["sensitive_consent"]),
            "offer": json.loads(b["offer"]) if b["offer"] else None, "history": history,
            "patient": {k: p.get(k, "") for k in SNAPSHOT}}


def add_waitlist(path: str, h: dict, d: str, proc: str, user_id) -> dict:
    if user_id is None:
        raise ValueError("로그인한 회원만 대기 등록할 수 있습니다")
    cur = db.run(path, "INSERT INTO waitlist (hospital_id, date, procedure_id, user_id) VALUES (?, ?, (SELECT id FROM procedures WHERE name_ko = ?), ?)",
                 h["id"], d, proc, user_id)
    return {"waitlist_id": cur.lastrowid, "hospital": h["name"], "date": d, "procedure": proc}


def add_notice(path: str, bid: int, kind: str, minutes, message: str) -> dict:
    b = _row(path, bid)
    if not b or b["status"] not in ACTIVE:
        raise ValueError("진행 중인 예약(병원 확인 대기·확정)에만 알릴 수 있습니다")
    db.run(path, "INSERT INTO notices (booking_id, kind, minutes, message) VALUES (?, ?, ?, ?)",
           bid, kind, minutes if isinstance(minutes, int) else None, (message or "")[:200])
    return {"booking_id": f"P-{bid}", "hospital": _partner(path, b["hospital_id"])["name"], "kind": kind, "minutes": minutes,
            "message": "병원 관리자 화면에 알림이 표시됩니다."}


def inbox(path: str, hid: int) -> dict:
    _partner(path, hid)
    bookings = [admin_booking(path, b) for b in db.rows(
        path, f"SELECT {B_COLS} FROM bookings b JOIN procedures p ON p.id = b.procedure_id WHERE b.hospital_id = ? ORDER BY b.starts_at", hid)]
    notices = db.rows(path, f"SELECT n.*, {_local('b.starts_at')}, b.patient_snapshot->>'$.name' AS patient "
                            "FROM notices n JOIN bookings b ON b.id = n.booking_id WHERE b.hospital_id = ? ORDER BY n.id DESC LIMIT 50", hid)
    waits = db.rows(path, "SELECT w.id, w.date, p.name_ko AS `procedure`, u.name AS patient, w.notified_at, w.created_at FROM waitlist w "
                          "JOIN procedures p ON p.id = w.procedure_id JOIN users u ON u.id = w.user_id WHERE w.hospital_id = ? ORDER BY w.date", hid)
    return {"bookings": bookings, "notices": notices, "waitlist": waits}


# ---------------------------------------------------------------------------- 관리자 HTTP API
def handle_admin(method: str, path_: str, query: dict, body: dict, dbpath: str, staff: dict):
    """/api/admin/... 요청 처리. (상태 코드, JSON) 또는 None(없는 경로).
    staff: 로그인한 병원 관리자 세션 (auth.staff_session). 자기 병원만 볼 수 있고, 환자 정보 열람·변경은 audit_log 에 남긴다."""
    parts = path_.strip("/").split("/")[2:]  # api/admin/ 뒤
    log = lambda action, table, target: db.audit(dbpath, "staff", staff["id"], action, table, target, staff.get("ip"))
    try:
        if parts == ["hospitals"] and method == "GET":
            return 200, {"hospitals": [{"id": h["id"], "name": h["name"], "area": h["area"]} for h in partners(dbpath)
                                       if h["id"] == staff["hospital_id"]]}
        if not parts or not parts[0].isdigit():
            return None
        hid, rest = int(parts[0]), parts[1:]
        if hid != staff["hospital_id"]:
            return 403, {"error": "이 병원의 관리자가 아닙니다"}
        _partner(dbpath, hid)
        if rest == ["inbox"] and method == "GET":
            out = inbox(dbpath, hid)
            log("view", "bookings", f"hospital:{hid}")  # 환자 연락처·사전 질문 답변 열람
            return 200, out
        if len(rest) == 2 and rest[0] == "bookings" and rest[1].isdigit() and method == "POST":
            out = hospital_act(dbpath, hid, int(rest[1]), str(body.get("action")), body.get("times"), body.get("message") or "")
            log(str(body.get("action")), "bookings", rest[1])
            return 200, out
        if rest == ["notices", "read"] and method == "POST":
            db.run(dbpath, "UPDATE notices n JOIN bookings b ON b.id = n.booking_id SET n.read_at = UTC_TIMESTAMP() "
                           "WHERE n.read_at IS NULL AND b.hospital_id = ?", hid)
            return 200, {"ok": True}
        if rest == ["slots"] and method == "GET":
            d = query.get("date") or datetime.now(KST).date().isoformat()
            date.fromisoformat(d)
            return 200, {"date": d, "grid": day_grid(dbpath, hid, d)}
        if rest == ["slots"] and method == "POST":
            d = str(body.get("date"))
            out = {"date": d, "grid": set_slot(dbpath, hid, d, str(body.get("time")), body.get("open") is True)}
            log("update", "slot_overrides", f"{hid}:{d}")
            return 200, out
        if rest == ["photos"] and method == "GET":
            return 200, {"photos": images.photos(dbpath, hid), "max": images.MAX_PHOTOS}
        if rest == ["photos"] and method == "POST":
            out = images.add_photo(dbpath, hid, body.get("data"), body.get("caption"), body.get("rights") is True, staff["id"])
            log("create", "hospital_photos", out["id"])
            return 200, {**out, "photos": images.photos(dbpath, hid)}
        if len(rest) == 2 and rest[0] == "photos" and rest[1].isdigit() and method == "POST":
            images.change_photo(dbpath, hid, int(rest[1]), str(body.get("action")))
            log(str(body.get("action")), "hospital_photos", rest[1])
            return 200, {"photos": images.photos(dbpath, hid)}
        if rest == ["profile"] and method == "GET":
            return 200, {"profile": profile(dbpath, _partner(dbpath, hid))}
        if rest == ["profile"] and method == "POST":
            out = {"profile": save_profile(dbpath, hid, body.get("profile"))}
            log("update", "partner_settings", hid)
            return 200, out
    except ValueError as e:
        return 400, {"error": str(e) if "Invalid isoformat" not in str(e) else "날짜는 YYYY-MM-DD 형식이어야 합니다"}
    except (TypeError, AttributeError, KeyError):
        return 400, {"error": "요청 형식이 잘못됐습니다"}
    return None


def my_bookings(path: str, user_id=None) -> dict:
    """테스트 콘솔의 '내 예약': 파트너 예약, AI 전화 요청, 대기 등록. user_id 가 있으면 그 회원 것만"""
    mine, args = ("WHERE user_id = ?", (user_id,)) if user_id is not None else ("", ())
    bookings = [view(path, b["id"]) for b in db.rows(path, f"SELECT id FROM bookings {mine} ORDER BY id DESC", *args)]
    calls = db.rows(path, "SELECT r.id, r.status, r.note, r.outcome, r.next_at, r.created_at, h.name AS hospital, r.payload, "
                          "(SELECT MIN(m.send_at) FROM hospital_messages m WHERE m.call_request_id = r.id AND m.status = 'queued') AS sms_at "
                          f"FROM call_requests r LEFT JOIN hospitals h ON h.id = r.hospital_id {mine.replace('user_id', 'r.user_id')} ORDER BY r.id DESC", *args)
    for c in calls:
        p = json.loads(c.pop("payload"))
        c.update(id=f"C-{c['id']}", procedure=p.get("procedure"), slots=p.get("slots"),
                 outcome=json.loads(c["outcome"]) if c["outcome"] else None)
    waits = db.rows(path, f"SELECT w.id, w.hospital_id, h.name AS hospital, w.date, p.name_ko AS `procedure`, w.notified_at FROM waitlist w "
                          f"JOIN procedures p ON p.id = w.procedure_id JOIN hospitals h ON h.id = w.hospital_id "
                          f"{mine.replace('user_id', 'w.user_id')} ORDER BY w.id DESC", *args)
    return {"bookings": bookings, "calls": calls, "waitlist": waits}
