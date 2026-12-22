"""병원 마스터 조회: hospitals + 영업시간 + 시술 + 통역 + 수신거부.

돌려주는 dict 는 예전 agent_data.HOSPITALS 와 같은 모양이다 (id, name, partner, area, address, phone, departments,
lat, lng, hours{open_time, close_time, closed_days}, procedures, interpreter) + opted_out.
"""

import json

from . import db

# 행이 없는 요일 = 휴무. shortcut: 요일마다 시간이 달라도 가장 이른 시작·가장 늦은 종료로 합친다, 요일별 시간이 생기면 next_open 을 요일별로
_HOURS = ("SELECT hospital_id, MIN(open_time) AS open_time, MAX(close_time) AS close_time, "
          "GROUP_CONCAT(weekday ORDER BY weekday) AS open_days FROM hospital_hours GROUP BY hospital_id")


def load(path: str, hid: int | None = None) -> list[dict]:
    where, args = ("WHERE h.id = ?", (hid,)) if hid is not None else ("", ())
    rows = db.rows(path, f"SELECT h.*, hr.open_time, hr.close_time, hr.open_days, ps.interpreter_langs, "
                         "EXISTS (SELECT 1 FROM contact_optouts o WHERE o.hospital_id = h.id AND o.revoked_at IS NULL "
                         "AND o.channel IN ('call', 'all')) AS opted_out "
                         f"FROM hospitals h LEFT JOIN ({_HOURS}) hr ON hr.hospital_id = h.id "
                         f"LEFT JOIN partner_settings ps ON ps.hospital_id = h.id {where} ORDER BY h.id", *args)
    procs: dict[int, list[str]] = {}
    for p in db.rows(path, "SELECT hp.hospital_id, p.name_ko FROM hospital_procedures hp JOIN procedures p ON p.id = hp.procedure_id "
                           + ("WHERE hp.hospital_id = ? " if hid is not None else "") + "ORDER BY hp.hospital_id, p.id", *args):
        procs.setdefault(p["hospital_id"], []).append(p["name_ko"])
    out = []
    for r in rows:
        open_days = {int(x) for x in (r["open_days"] or "").split(",") if x}
        out.append({"id": r["id"], "name": r["name"], "partner": r["partner_status"] == "active",
                    "area": f"{r['gu']} {r['dong']}".strip(), "address": r["address"], "phone": r["phone"],
                    "departments": r["departments"], "lat": r["lat"], "lng": r["lng"],
                    "hours": {"open_time": r["open_time"] or "00:00", "close_time": r["close_time"] or "00:00",
                              "closed_days": ",".join(str(d) for d in range(7) if d not in open_days)},
                    "procedures": procs.get(r["id"], []),
                    "interpreter": json.loads(r["interpreter_langs"]) if r["interpreter_langs"] else [],
                    "opted_out": bool(r["opted_out"])})
    return out


def get(path: str, hid: int) -> dict | None:
    found = load(path, hid)
    return found[0] if found else None
