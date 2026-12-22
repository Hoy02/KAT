"""2단계: 방문 전 리마인더와 시술 후 경과 확인.

확정된 예약(파트너 예약의 확정·방문 완료, AI 전화로 확정된 예약)마다 정해진 시각이 되면
agent_events 에 이벤트를 넣는다. 웹 콘솔이 그 이벤트로 에이전트를 깨워 먼저 말을 건다(1단계와 같은 흐름).

시점은 서비스 정책·의료 자문 전의 제안값이다. 늦게 확인해 유효 기간이 지난 알림은 보내지 않는다.
"""

import json
from datetime import datetime, time, timedelta

from . import db, partner
from .worker import KST

DAY = timedelta(days=1)


def _at(d, hhmm: str) -> datetime:
    return datetime.combine(d, time.fromisoformat(hhmm), KST)


# (종류, 화면 문구, 보낼 시각, 이 시각이 지나면 보내지 않음) — a = 예약 일시(KST)
RULES = [
    ("remind_eve", "전날 리마인더", lambda a: _at(a.date() - DAY, "19:00"), lambda a: a - timedelta(hours=3)),
    ("remind_day", "당일 리마인더", lambda a: a - timedelta(hours=2), lambda a: a),
    ("after_d1", "시술 다음 날 경과 확인", lambda a: _at(a.date() + DAY, "10:00"), lambda a: _at(a.date() + 2 * DAY, "10:00")),
    ("after_d3", "시술 3일째 경과 확인", lambda a: _at(a.date() + 3 * DAY, "10:00"), lambda a: _at(a.date() + 4 * DAY, "10:00")),
]


def appointments(path: str) -> list[dict]:
    """일정이 잡힌 예약: 파트너 확정·방문 완료, AI 전화로 확정된 비파트너 예약."""
    out = []
    for b in db.rows(path, "SELECT id FROM bookings WHERE status IN ('confirmed', 'visited')"):
        v = partner.view(path, b["id"])
        out.append({**{k: v[k] for k in ("hospital_id", "hospital", "procedure", "date", "time")},
                    "ref": v["id"], "partner": True, "visited": v["status"] == "visited" or None})
    for r in db.rows(path, "SELECT r.id, r.hospital_id, r.payload, r.outcome, h.name FROM call_requests r "
                           "LEFT JOIN hospitals h ON h.id = r.hospital_id WHERE r.outcome IS NOT NULL"):
        o = json.loads(r["outcome"])
        if o.get("result") == "confirmed" and o.get("date") and o.get("time"):
            out.append({"ref": f"C-{r['id']}", "hospital_id": r["hospital_id"], "hospital": r["name"],
                        "procedure": json.loads(r["payload"]).get("procedure"), "date": o["date"], "time": o["time"],
                        "partner": False, "visited": None})  # 비파트너는 방문 여부를 모른다
    return out


def tick(path: str, now: datetime) -> int:
    """때가 된 알림을 이벤트로 만든다. 같은 예약·종류·일시는 한 번만. 만든 개수를 돌려준다."""
    made = 0
    for a in appointments(path):
        when = datetime.fromisoformat(f"{a['date']} {a['time']}").replace(tzinfo=KST)
        for kind, label, due, until in RULES:
            if not due(when) <= now < until(when):
                continue
            cur = db.run(path, "INSERT IGNORE INTO followups (booking_id, call_request_id, kind, at) VALUES (?, ?, ?, ?)",
                         *db.ref_ids(a["ref"]), kind, when.isoformat())
            if cur.rowcount:
                db.add_event(path, a["ref"], f"{a['hospital']} {a['procedure']} {a['date']} {a['time']} ({label})",
                             {**a, "kind": kind, "kind_ko": label})
                made += 1
    return made
