"""2단계: 예약 일정에 맞춰 리마인더·경과 확인 이벤트가 한 번씩, 유효 기간 안에서만 생긴다."""

import json
import os
import tempfile
import unittest
from datetime import date, datetime

from mvp import db, followup, partner
from mvp.agent_data import SAMPLE_PATIENT
from mvp.agent_tools import execute
from mvp.worker import KST


def at(day, hhmm):
    return datetime.fromisoformat(f"2026-12-{day:02d} {hhmm}").replace(tzinfo=KST)


class Followups(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        db.init(self.path)
        self.ctx = {"db": self.path, "today": date(2026, 12, 21), "patient": SAMPLE_PATIENT, "log": lambda r: None,
                    "approve": lambda h, r: True, "escalations": [], "clock": lambda: at(21, "14:00")}

    def tearDown(self):
        os.remove(self.path)

    def kinds(self):
        details = [json.loads(e["detail"]) for e in db.rows(self.path, "SELECT detail FROM agent_events ORDER BY id")]
        return [d["kind"] for d in details if "kind" in d]  # 병원 확정 이벤트는 빼고 리마인더·경과 확인만

    def test_partner_booking_timeline(self):
        out, err = execute("request_booking", {"hospital_id": 302, "procedure": "리쥬란", "date": "2026-12-23", "time": "15:00"}, self.ctx)
        self.assertFalse(err, out)
        self.assertEqual(followup.tick(self.path, at(22, "19:30")), 0, "병원 확정 전에는 없음")
        partner.hospital_act(self.path, 302, 1, "confirm")
        self.assertEqual(followup.tick(self.path, at(22, "18:59")), 0)
        self.assertEqual(followup.tick(self.path, at(22, "19:00")), 1)
        self.assertEqual(followup.tick(self.path, at(22, "21:00")), 0, "같은 알림은 한 번만")
        self.assertEqual(followup.tick(self.path, at(23, "13:00")), 1)
        partner.hospital_act(self.path, 302, 1, "visited")
        self.assertEqual(followup.tick(self.path, at(24, "10:00")), 1)
        self.assertEqual(followup.tick(self.path, at(26, "10:30")), 1)
        self.assertEqual(followup.tick(self.path, at(28, "10:00")), 0)
        self.assertEqual(self.kinds(), ["remind_eve", "remind_day", "after_d1", "after_d3"])
        last = json.loads(db.rows(self.path, "SELECT detail FROM agent_events ORDER BY id DESC LIMIT 1")[0]["detail"])
        self.assertEqual((last["ref"], last["visited"], last["partner"]), ("P-1", True, True))

    def test_missed_window_and_canceled(self):
        execute("request_booking", {"hospital_id": 302, "procedure": "리쥬란", "date": "2026-12-23", "time": "15:00"}, self.ctx)
        partner.hospital_act(self.path, 302, 1, "confirm")
        self.assertEqual(followup.tick(self.path, at(25, "11:00")), 0, "다음 날 확인 시각이 지나면 보내지 않음 (3일째 전)")
        execute("request_booking", {"hospital_id": 302, "procedure": "보톡스", "date": "2026-12-24", "time": "11:00"}, self.ctx)
        partner.hospital_act(self.path, 302, 2, "confirm")
        partner.user_cancel(self.path, 2)
        self.assertEqual(followup.tick(self.path, at(23, "19:30")), 0, "취소한 예약은 없음")

    def test_call_confirmed_booking(self):
        execute("place_inquiry_call", {"hospital_id": 305, "procedure": "리쥬란",
                                       "slots": [{"date": "2026-12-29", "from": "14:00", "to": "17:00"}]}, self.ctx)
        db.run(self.path, "UPDATE requests SET status = 'done'")
        execute("record_call_outcome", {"request_id": "C-1", "result": "confirmed", "date": "2026-12-29", "time": "15:00"}, self.ctx)
        self.assertEqual(followup.tick(self.path, at(28, "19:00")), 1)
        d = json.loads(db.one(self.path, "SELECT detail FROM agent_events")["detail"])
        self.assertEqual((d["ref"], d["hospital"], d["visited"], d["partner"]), ("C-1", "E피부과", None, False))


if __name__ == "__main__":
    unittest.main()
