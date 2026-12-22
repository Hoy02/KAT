"""2단계 파트너 예약 시스템: 에이전트 툴 ↔ 병원 관리자 API 가 같은 DB 로 이어지는지."""

import json
import unittest
from datetime import date, datetime

from mvp import db, partner, users
from mvp.agent_data import SAMPLE_PATIENT
from mvp.agent_tools import execute
from mvp.worker import KST
from tests.mysqldb import fresh, member, needs_mysql, staff

B = 302  # 파트너 B피부과: 사전 질문 1개(피부 고민, 민감정보 아님)
D = "2026-12-23"


@needs_mysql
class Partner(unittest.TestCase):
    def setUp(self):
        self.db = fresh()
        self.ctx = {"db": self.db, "today": date(2026, 12, 21), "patient": SAMPLE_PATIENT, "clock": lambda: datetime(2026, 12, 21, 14, 0, tzinfo=KST), "approve": lambda h, r: False,
                    "log": lambda r: None, "escalations": [], "user_id": member(self.db)}
        self.staff = {B: staff(self.db, B)}

    def tool(self, name, inp):
        out, err = execute(name, inp, self.ctx)
        return json.loads(out), err

    def admin(self, method, path, body=None, query=None):
        hid = int(path.split("/")[0]) if path.split("/")[0].isdigit() else B
        return partner.handle_admin(method, f"/api/admin/{path}", query or {}, body or {}, self.db, self.staff.get(hid) or staff(self.db, hid))

    def book(self, time="14:00"):
        r, err = self.tool("request_booking", {"hospital_id": B, "procedure": "리쥬란", "date": D, "time": time,
                                               "answers": {"skin_concern": "모공"}})
        self.assertFalse(err, r)
        return int(r["id"][2:])

    def status(self, bid):
        return self.tool("get_request_status", {"request_id": f"P-{bid}"})[0]

    def test_optional_question_can_be_skipped(self):
        r, err = self.tool("request_booking", {"hospital_id": B, "procedure": "리쥬란", "date": D, "time": "11:00"})
        self.assertFalse(err, r)
        self.assertEqual(self.admin("GET", f"{B}/inbox")[1]["bookings"][0]["answers"], {}, "답하지 않은 추가 사항은 비워 둠")

    def test_hospital_confirms(self):
        bid = self.book()
        self.assertEqual(self.status(bid)["status"], "requested")
        self.assertNotIn("14:00", self.tool("get_slots", {"hospital_id": B, "date": D})[0]["available"])
        code, inbox = self.admin("GET", f"{B}/inbox")
        self.assertEqual((code, inbox["bookings"][0]["answers"]), (200, {"skin_concern": "모공"}))
        self.assertEqual(inbox["bookings"][0]["patient"]["name"], "에밀리")
        self.assertEqual(self.admin("POST", f"{B}/bookings/{bid}", {"action": "confirm"})[0], 200)
        self.assertEqual(self.status(bid)["status_ko"], "확정")
        code, err = self.admin("POST", f"{B}/bookings/{bid}", {"action": "confirm"})
        self.assertEqual(code, 400, "확정된 예약은 다시 확정 불가")
        self.assertEqual(self.admin("POST", f"301/bookings/{bid}", {"action": "visited"})[0], 400, "다른 병원 예약은 처리 불가")
        self.assertEqual(partner.handle_admin("GET", "/api/admin/301/inbox", {}, {}, self.db, self.staff[B])[0], 403, "다른 병원 관리자 화면은 못 봄")
        r, err = self.tool("notify_hospital", {"booking_id": f"P-{bid}", "kind": "late", "minutes": 10})
        self.assertFalse(err)
        self.assertEqual(self.admin("GET", f"{B}/inbox")[1]["notices"][0]["minutes"], 10)

    def test_propose_then_user_picks(self):
        bid = self.book()
        self.assertEqual(self.admin("POST", f"{B}/bookings/{bid}", {"action": "decline"})[0], 400, "거절엔 사유 필요")
        code, _ = self.admin("POST", f"{B}/bookings/{bid}", {"action": "propose", "times": [{"date": D, "time": "15:00"}],
                                                              "message": "14시는 어렵습니다"})
        self.assertEqual(code, 200)
        s = self.status(bid)
        self.assertEqual((s["status"], s["offer"], s["hospital_message"]), ("alternative", [{"date": D, "time": "15:00"}], "14시는 어렵습니다"))
        r, err = self.tool("change_or_cancel", {"booking_id": f"P-{bid}", "action": "change", "new_date": D, "new_time": "15:00"})
        self.assertFalse(err, r)
        self.assertEqual((r["status"], r["time"], r["offer"]), ("requested", "15:00", None))

    def test_slots_and_waitlist(self):
        self.admin("POST", f"{B}/slots", {"date": D, "time": "10:00", "open": False})
        self.admin("POST", f"{B}/slots", {"date": D, "time": "18:30", "open": True})
        avail = self.tool("get_slots", {"hospital_id": B, "date": D})[0]["available"]
        self.assertNotIn("10:00", avail)
        self.assertIn("18:30", avail)
        self.assertEqual(self.admin("POST", f"{B}/slots", {"date": D, "time": "25:00", "open": True})[0], 400)
        ids = [self.book(t) for t in avail]
        self.assertEqual(self.tool("get_slots", {"hospital_id": B, "date": D})[0]["available"], [])
        r, err = self.tool("request_booking", {"hospital_id": B, "procedure": "리쥬란", "date": D, "time": "14:00",
                                               "answers": {"skin_concern": "x"}})
        self.assertTrue(err, "꽉 찬 시간은 예약 불가")
        self.tool("join_waitlist", {"hospital_id": B, "date": D, "procedure": "리쥬란"})
        self.assertIsNone(self.admin("GET", f"{B}/inbox")[1]["waitlist"][0]["notified_at"])
        self.tool("change_or_cancel", {"booking_id": f"P-{ids[0]}", "action": "cancel"})
        self.assertIsNotNone(self.admin("GET", f"{B}/inbox")[1]["waitlist"][0]["notified_at"], "취소로 자리가 나면 대기자에게 알림")
        mine = partner.my_bookings(self.db)
        self.assertEqual((len(mine["bookings"]), mine["bookings"][-1]["status"], len(mine["waitlist"])), (len(ids), "canceled", 1))

    def test_profile_edit_reaches_agent(self):
        p = self.admin("GET", f"{B}/profile")[1]["profile"]
        rows = [{"name": "리쥬란", "price": "32만 원", "note": ""}, {"name": "물광 주사", "price": "15만 원", "note": "당일 세안 금지"}]
        body = {**p, "procedures": rows, "required_fields": [{"label": "가장 신경 쓰이는 피부 고민"}, {"label": "복용 중인 약", "sensitive": True}],
                "times": ["11:00", "13:00"], "interpreter": ["영어"]}
        code, saved = self.admin("POST", f"{B}/profile", {"profile": body})
        self.assertEqual(code, 200, saved)
        self.assertEqual(saved["profile"]["required_fields"][0]["key"], "skin_concern", "같은 문구의 질문은 key 유지")
        self.assertFalse(saved["profile"]["required_fields"][0]["optional"], "체크하지 않으면 필수")
        r = self.tool("get_hospital_profile", {"hospital_id": B})[0]
        self.assertEqual((r["procedures"], r["prices"]["리쥬란"], r["interpreter"]), (["리쥬란", "물광 주사"], "32만 원", ["영어"]))
        self.assertEqual(self.tool("get_slots", {"hospital_id": B, "date": D})[0]["available"], ["11:00", "13:00"])
        self.assertIn(B, [h["id"] for h in self.tool("search_hospitals", {"procedure": "물광 주사"})[0]["hospitals"]])
        for bad in ({**body, "procedures": []}, {**body, "times": ["9시"]}, {**body, "procedures": rows + rows[:1]}):
            self.assertEqual(self.admin("POST", f"{B}/profile", {"profile": bad})[0], 400)

    def test_members_see_only_their_bookings(self):
        consent = {"terms": True, "privacy": True, "health": True}
        a, b = member(self.db, "가"), member(self.db, "나")
        self.ctx["user_id"] = a
        bid = self.book()
        mine = self.tool("list_my_bookings", {})[0]
        self.assertEqual([x["id"] for x in mine["bookings"]], [f"P-{bid}"])
        self.ctx["user_id"] = b
        self.assertEqual(self.tool("list_my_bookings", {})[0]["bookings"], [])
        for name, inp in (("get_request_status", {"request_id": f"P-{bid}"}), ("change_or_cancel", {"booking_id": f"P-{bid}", "action": "cancel"}),
                          ("notify_hospital", {"booking_id": f"P-{bid}", "kind": "late"}), ("get_visit_guide", {"booking_id": f"P-{bid}"})):
            r, err = self.tool(name, inp)
            self.assertTrue(err and "없는 예약" in r["error"], (name, r))
        self.assertIsNone(self.tool("escalate_red_flag", {"symptom": "붓기", "booking_id": f"P-{bid}"})[0]["hospital_contact"])
        self.ctx["user_id"] = a
        self.assertFalse(self.tool("get_request_status", {"request_id": f"P-{bid}"})[1])

    def test_visit_guides_reach_agent(self):
        p = self.admin("GET", f"{B}/profile")[1]["profile"]
        guides = [{"when": "confirmed", "procedure": "", "topic": "준비물", "text": "여권을 가져오세요"},
                  {"when": "remind_eve", "procedure": "리쥬란", "topic": "당일 유의사항", "text": "전날 음주 금지"},
                  {"when": "remind_eve", "procedure": "보톡스", "topic": "기타", "text": "보톡스 전용 안내"}]
        p = {**p, "procedures": [{"name": n} for n in p["procedures"]]}  # 화면이 보내는 형식
        code, saved = self.admin("POST", f"{B}/profile", {"profile": {**p, "guides": guides}})
        self.assertEqual(code, 200, saved)
        bid = self.book()
        self.admin("POST", f"{B}/bookings/{bid}", {"action": "confirm"})
        r, err = self.tool("get_visit_guide", {"booking_id": f"P-{bid}", "when": "confirmed"})
        self.assertEqual([g["text"] for g in r["guides"]], ["여권을 가져오세요"])
        r = self.tool("get_visit_guide", {"booking_id": f"P-{bid}", "when": "remind_eve"})[0]
        self.assertEqual([g["text"] for g in r["guides"]], ["전날 음주 금지"], "다른 시술의 안내는 빼고")
        self.assertEqual(len(self.tool("get_visit_guide", {"booking_id": f"P-{bid}"})[0]["guides"]), 2, "when 없으면 이 시술 전체")
        self.assertEqual(self.tool("get_visit_guide", {"booking_id": f"P-{bid}", "when": "after_d3"})[0]["guides"], [])
        self.assertTrue(self.tool("get_visit_guide", {"booking_id": f"P-{bid}", "when": "someday"})[1])
        for bad in ({"when": "x", "procedure": "", "topic": "준비물", "text": "a"},
                    {"when": "confirmed", "procedure": "없는 시술", "topic": "준비물", "text": "a"},
                    {"when": "confirmed", "procedure": "", "topic": "준비물", "text": " "}):
            self.assertEqual(self.admin("POST", f"{B}/profile", {"profile": {**p, "guides": [bad]}})[0], 400, bad)


if __name__ == "__main__":
    unittest.main()
