"""병원 마스터 조회: hospitals + 영업시간 + 시술 + 통역 + 수신거부.

돌려주는 dict 는 예전 agent_data.HOSPITALS 와 같은 모양이다 (id, name, partner, area, address, phone, departments,
lat, lng, hours, procedures, interpreter) + homepage, home_ok(확인한 홈페이지인가), registry(공공데이터, 없으면 None), opted_out(전화), sms_opted_out(문자).
hours 는 {days: {요일: (시작, 종료, 점심 시작, 점심 끝)}, known, open_holidays, status, source, source_url, checked_at, tried_at, sample}. sample 은 확인한 적 없는 샘플 값.
영업시간 행이 하나도 없으면 known=False (휴무가 아니라 모름).
"""

import json

from . import db

DEMO = ("HIRA 샘플", "테스트 추가")  # 시험용 가짜 병원의 source. 환자 검색에는 나오지 않는다 (SHOW_SAMPLES=1 이거나 이름을 정확히 말할 때만)

_OPTOUT = ("EXISTS (SELECT 1 FROM contact_optouts o WHERE o.hospital_id = h.id AND o.revoked_at IS NULL "
           "AND o.channel IN ('{}', 'all'))")


def load(path: str, hid: int | None = None) -> list[dict]:
    where, args = ("WHERE h.id = ?", (hid,)) if hid is not None else ("", ())
    rows = db.rows(path, f"SELECT h.*, i.status AS hours_status, i.source AS hours_source, i.source_url, i.open_holidays, i.checked_at, i.tried_at, "
                         f"ps.interpreter_langs, g.as_of, g.opened_on, g.doctors AS doctor_count, g.derm_specialists, g.specialists, g.inbound_listed, "
                         "(SELECT f.value FROM hospital_facts f WHERE f.hospital_id = h.id AND f.field = '_home') AS home_seen, "
                         "(SELECT f.value FROM hospital_facts f WHERE f.hospital_id = h.id AND f.field = '_treats') AS treats, "
                         f"{_OPTOUT.format('call')} AS opted_out, {_OPTOUT.format('sms')} AS sms_opted_out "
                         "FROM hospitals h LEFT JOIN hospital_hours_info i ON i.hospital_id = h.id "
                         "LEFT JOIN hospital_registry g ON g.hospital_id = h.id "
                         f"LEFT JOIN partner_settings ps ON ps.hospital_id = h.id {where} ORDER BY h.id", *args)
    days: dict[int, dict] = {}
    for d in db.rows(path, "SELECT hospital_id, weekday, open_time, close_time, break_start, break_end FROM hospital_hours "
                           + ("WHERE hospital_id = ? " if hid is not None else "") + "ORDER BY hospital_id, weekday", *args):
        days.setdefault(d["hospital_id"], {})[d["weekday"]] = (d["open_time"], d["close_time"], d["break_start"], d["break_end"])
    procs: dict[int, list[str]] = {}
    for p in db.rows(path, "SELECT hp.hospital_id, p.name_ko FROM hospital_procedures hp JOIN procedures p ON p.id = hp.procedure_id "
                           + ("WHERE hp.hospital_id = ? " if hid is not None else "") + "ORDER BY hp.hospital_id, p.id", *args):
        procs.setdefault(p["hospital_id"], []).append(p["name_ko"])
    out = []
    for r in rows:
        out.append({"id": r["id"], "name": r["name"], "partner": r["partner_status"] == "active",
                    "area": f"{r['gu']} {r['dong']}".strip(), "address": r["address"], "phone": r["phone"],
                    "departments": r["departments"], "lat": r["lat"], "lng": r["lng"],
                    "homepage": r["homepage"], "source": r["source"], "demo": r["source"] in DEMO,
                    # 공공데이터에서 온 홈페이지는 그 병원 것이 맞는지 확인하기 전까지 False
                    "home_ok": bool(r["homepage"]) and (r["source"] != "공공데이터" or r["home_seen"] == r["homepage"]),
                    "registry": {"as_of": str(r["as_of"]), "opened_on": str(r["opened_on"]) if r["opened_on"] else None, "doctors": r["doctor_count"],
                                 "derm_specialists": r["derm_specialists"], "specialists": r["specialists"], "inbound_listed": bool(r["inbound_listed"])} if r["as_of"] else None,
                    "hours": {"days": days.get(r["id"], {}), "known": r["id"] in days, "open_holidays": bool(r["open_holidays"]),
                              "sample": "샘플" in r["source"] and r["id"] in days and not r["checked_at"] and r["partner_status"] != "active",
                              "status": r["hours_status"], "source": r["hours_source"], "source_url": r["source_url"] or "",
                              "checked_at": r["checked_at"], "tried_at": r["tried_at"]},
                    "mentioned": None if r["treats"] is None else [x for x in r["treats"].split(", ") if x],  # 홈페이지에 이름이 나오는 시술. None 이면 아직 안 봄
                    "procedures": procs.get(r["id"], []),
                    "interpreter": json.loads(r["interpreter_langs"]) if r["interpreter_langs"] else [],
                    "opted_out": bool(r["opted_out"]), "sms_opted_out": bool(r["sms_opted_out"])})
    return out


def get(path: str, hid: int) -> dict | None:
    found = load(path, hid)
    return found[0] if found else None
