"""맡긴 예약: 한 번 승인하면 확정되거나 방법을 다 쓸 때까지 이어지는지. 실제 전화·문자·Claude API 는 쓰지 않는다."""

import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest import mock

from mvp import db, followup, mission, sms, web
from mvp.agent import run_turn
from mvp.agent_data import SAMPLE_PATIENT
from mvp.agent_tools import execute
from mvp.schedule import KST
from tests.mysqldb import fresh, member, needs_mysql
from tests.test_web import Base

K = lambda *a: datetime(*a, tzinfo=KST)
DAY = "2026-12-29"  # 화요일
SLOTS = [{"date": DAY, "from": "14:00", "to": "17:00"}]
A, B, C = 303, 305, 307


class Words(unittest.TestCase):
    def test_time(self):
        for text, t, ok in (("3시 가능합니다", "15:00", True), ("오후 세 시요", "15:00", True), ("15:00 괜찮습니다", "15:00", True), ("13:00 가능", "15:00", False), ("3시 반", "15:00", False),
                            ("3시 반에 오세요", "15:30", True), ("오후 세시 반", "15:30", True), ("3시 30분", "15:30", True), ("3시 30분", "15:00", False), ("열한 시", "13:00", False), ("13시", "15:00", False)):
            self.assertEqual(mission._has_time(text, t), ok, (text, t))

    def test_firm(self):
        close = "12월 29일(화) 15:00로 예약 확정을 부탁드립니다."
        for said, asked, ok in (("네", close, True), ("네 확정입니다", close, True), ("네", "희망 시간 14:00~17:00", False), ("3시 가능합니다", "", False), ("3시로 예약되었습니다. 변경 원하시면 연락 주세요", "", True),
                                ("네. 그런데 확정은 어렵습니다", close, False), ("확정해 드릴까요?", close, False), ("예약금 입금하시면 확정됩니다", close, False), ("확정 가능합니다", "", False)):
            self.assertEqual(mission._firm([(said, asked)]), ok, (said, asked))

    def test_private_things_never_leave(self):
        for bad in ("연락처는 010-1234-5678 입니다", "a@b.com", "복용 약은 없습니다", "계좌로 입금하겠습니다", ""):
            with self.assertRaises(ValueError):
                mission.safe_reply(bad)
        self.assertEqual(mission.safe_reply("네, 첫 방문이고 한 분입니다."), "네, 첫 방문이고 한 분입니다.")


@needs_mysql
class Flow(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.dict("os.environ", {"SMS_MODE": "mock"}),):
            p.start()
            self.addCleanup(p.stop)
        self.db, self.now, self.cards, self.options, self.yes = fresh(), K(2026, 12, 28, 10, 30), [], {"allow_call": False}, True
        self.uid = member(self.db)
        for h in (A, B, C):  # 병원마다 번호가 달라야 답장이 맞는 병원에 붙는다
            db.run(self.db, "UPDATE hospitals SET phone = ? WHERE id = ?", f"02-555-0{h}", h)
        self.ctx = {"db": self.db, "today": self.now.date(), "patient": SAMPLE_PATIENT, "approve": self.approve, "log": lambda r: None, "escalations": [], "clock": lambda: self.now, "user_id": self.uid}

    def approve(self, h, req):
        self.cards.append(req)
        if "task" in req:
            req["task"].update(self.options)
        return self.yes

    def tool(self, name, **inp):
        out, err = execute(name, inp, self.ctx)
        return json.loads(out), err

    def begin(self, *hids, **kw):
        r, err = self.tool("start_booking_task", procedure="리쥬란", hospital_ids=list(hids or (A, B, C)), slots=kw.pop("slots", SLOTS), language="영어", **kw)
        self.assertFalse(err, r)
        return r["task"]

    def task(self):
        return mission.listing(self.db, self.uid)[0]

    def states(self):
        return [c["state"] for c in self.task()["contacts"]]

    def sent(self, hid):
        return [m["content"] for m in db.rows(self.db, "SELECT content FROM hospital_messages WHERE hospital_id = ? AND direction = 'out' AND status = 'mock' ORDER BY id", hid)]

    def reply(self, hid, text):
        sms.receive(self.db, f"02-555-0{hid}", text)
        mission.tick(self.db, self.now)
        return f"C-{db.one(self.db, 'SELECT call_request_id AS r FROM mission_contacts WHERE hospital_id = ?', hid)['r']}"

    def later(self, **kw):
        self.now += timedelta(**kw)
        sms.flush(self.db, self.now)
        return mission.tick(self.db, self.now)

    def events(self):
        return [json.loads(e["detail"]) for e in db.rows(self.db, "SELECT detail FROM agent_events WHERE handled_at IS NULL ORDER BY id")]

    def test_one_approval_to_confirmed(self):
        self.begin()
        self.assertIn("Emily", self.sent(A)[0])
        self.assertNotIn(SAMPLE_PATIENT["phone"], self.sent(A)[0])
        ref = self.reply(A, "안녕하세요 29일 3시 가능합니다. 가격은 30만원이고 부가세 별도예요")
        self.assertEqual(self.states()[0], "heard")
        r, err = self.tool("report_clinic_reply", request_id=ref, result="confirmed", quotes=["29일 3시 가능합니다"], date=DAY, time="15:00", price=300000)
        self.assertFalse(err, r)
        self.assertEqual(self.task()["status"], "active", "가능하다는 말은 확정이 아니다: 확정을 부탁한다")
        self.assertIn("12월 29일(화) 15:00", self.sent(A)[1])
        self.reply(A, "네 확정입니다")
        r, err = self.tool("report_clinic_reply", request_id=ref, result="confirmed", quotes=["네 확정입니다"], date=DAY, time="15:00", price=300000)
        self.assertFalse(err, r)
        t = self.task()
        self.assertEqual((t["status"], t["result"]["date"], t["result"]["time"]), ("confirmed", DAY, "15:00"))
        self.assertEqual((len(self.cards), self.sent(B)), (1, []), "승인은 처음 한 번뿐이고 다른 병원에는 연락하지 않는다")
        self.assertEqual([(a["date"], a["time"]) for a in followup.appointments(self.db)], [(DAY, "15:00")], "리마인더로 이어진다")

    def test_silence_and_refusal_move_on_by_themselves(self):
        self.begin()
        n = 0
        while self.states()[0] == "waiting" and n < 30:
            self.later(hours=1)
            n += 1
        self.assertEqual(self.states()[:2], ["passed", "waiting"], "답이 없으면 환자가 묻지 않아도 다음 병원으로")
        self.assertIn("진행하지 않기로", self.sent(A)[-1])
        self.assertEqual([e["what"] for e in self.events()], ["next_clinic"])
        ref = self.reply(B, "죄송합니다 그날은 예약이 다 찼습니다")
        r, err = self.tool("report_clinic_reply", request_id=ref, result="declined", quotes=["예약이 다 찼습니다"])
        self.assertFalse(err, r)
        self.assertEqual(self.states(), ["passed", "passed", "waiting"])
        self.assertEqual(len(self.sent(B)), 1, "거절한 병원에 다시 보내지 않는다")

    def test_ends_with_a_report(self):
        self.begin(A)
        for _ in range(48):
            self.later(hours=1)
        self.assertEqual((self.task()["status"], self.states()), ("ended", ["passed"]))
        self.assertEqual(self.events()[-1]["what"], "ended")
        self.assertTrue(self.events()[-1]["tried"][0]["result"])
        self.assertEqual(mission.tick(self.db, self.now), 0, "끝난 뒤에는 아무것도 하지 않는다")

    def test_other_time_waits_for_patient_then_moves_on(self):
        self.begin(A, B)
        ref = self.reply(A, "29일은 어렵고 30일 11시 가능합니다")
        r, err = self.tool("report_clinic_reply", request_id=ref, result="offered", quotes=["30일 11시 가능합니다"], date="2026-12-30", time="11:00")
        self.assertFalse(err, r)
        self.assertEqual((self.task()["status"], len(self.sent(A))), ("asking", 1), "희망 시간 밖이면 마음대로 잡지 않는다")
        tid = self.task()["id"]
        r, err = self.tool("continue_booking_task", task_id=tid, action="accept_time", date="2026-12-30", time="11:00")
        self.assertFalse(err, r)
        self.assertIn("12월 30일(수) 11:00", self.cards[-1]["sms"])
        self.reply(A, "네")
        self.tool("report_clinic_reply", request_id=ref, result="confirmed", quotes=["네"], date="2026-12-30", time="11:00")
        self.assertEqual(self.task()["result"]["time"], "11:00")

    def test_patient_does_not_answer(self):
        self.begin(A, B)
        ref = self.reply(A, "예약금 10만원 입금하셔야 3시 확정됩니다")
        r, err = self.tool("report_clinic_reply", request_id=ref, result="confirmed", quotes=["예약금 10만원 입금하셔야 3시 확정됩니다"], date=DAY, time="15:00")
        self.assertFalse(err, r)
        self.assertEqual(self.task()["status"], "asking", "예약금은 환자가 정한다")
        for _ in range(26):
            if self.states()[1] == "next":
                self.later(hours=1)
        self.assertEqual((self.states(), self.task()["status"]), (["passed", "waiting"], "active"))

    def test_question_price_limit_and_phone(self):
        self.begin(A, max_price=200000)
        ref = self.reply(A, "처음 오시는 건가요? 연락처도 부탁드려요")
        r, err = self.tool("report_clinic_reply", request_id=ref, result="question", quotes=["처음 오시는 건가요?"], reply="네, 첫 방문입니다.")
        self.assertFalse(err, r)
        self.assertEqual(self.sent(A)[-1], "네, 첫 방문입니다.")
        _, err = self.tool("report_clinic_reply", request_id=ref, result="question", quotes=["처음 오시는 건가요?"], reply="네, 첫 방문입니다.")
        self.assertTrue(err, "같은 답을 두 번 보고해 문자가 두 번 나가지 않는다")
        self.reply(A, "연락처 없이는 접수가 안 돼요")
        self.tool("report_clinic_reply", request_id=ref, result="question", quotes=["연락처 없이는"], reply="전달드립니다.", share_phone=True)
        self.assertEqual(self.task()["status"], "asking", "허락하지 않은 연락처는 보내지 않는다")
        self.assertFalse(any(SAMPLE_PATIENT["phone"] in s for s in self.sent(A)))
        self.reply(A, "그럼 3시에 오세요 25만원입니다")
        self.tool("report_clinic_reply", request_id=ref, result="offered", quotes=["3시에 오세요"], date=DAY, time="15:00", price=250000)
        self.assertIn("상한", self.task()["contacts"][0]["note"])

    def test_phone_only_when_allowed(self):
        self.options = {"allow_call": True, "share_phone": True}
        self.begin(A)
        ref = self.reply(A, "연락처 부탁드려요")
        self.tool("report_clinic_reply", request_id=ref, result="question", quotes=["연락처 부탁드려요"], reply="연락처 전달드립니다.", share_phone=True)
        self.assertIn(SAMPLE_PATIENT["phone"], self.sent(A)[-1])

    def test_call_after_silence_then_next(self):
        self.options = {"allow_call": True, "share_phone": False}
        self.begin(A, B, slots=[{"date": "2026-12-30", "from": "14:00", "to": "17:00"}])
        n = 0
        while self.task()["contacts"][0]["by"] == "문자" and n < 40:
            self.later(hours=1)
            n += 1
        req = db.one(self.db, "SELECT * FROM call_requests WHERE hospital_id = ?", A)
        self.assertEqual(req["status"], "queued", "문자에 답이 없으면 같은 병원에 전화")
        self.assertEqual((db.payload(req)["patient"]["phone"], db.payload(req)["patient"]["email"]), ("", ""), "허락하지 않은 연락처는 통화 AI 도 모른다")
        while self.states()[0] == "waiting" and n < 60:
            self.later(hours=1)
            n += 1
        self.assertEqual(self.states(), ["passed", "waiting"])
        self.assertEqual(db.one(self.db, "SELECT status FROM call_requests WHERE hospital_id = ?", A)["status"], "canceled", "나중에 뒤늦게 걸리지 않는다")

    def test_call_transcript_confirms(self):
        self.options = {"allow_call": True, "share_phone": False}
        self.begin(A, slots=[{"date": "2026-12-28", "from": "15:00", "to": "18:00"}])  # 오늘: 전화부터
        rid = db.one(self.db, "SELECT id FROM call_requests WHERE status = 'queued'")["id"]
        db.run(self.db, "INSERT INTO calls (call_request_id, kat_request_id, phone, prompt, started_at, status, transcript) VALUES (?, 'k1', '02', '', UTC_TIMESTAMP(), 'COMPLETED', ?)", rid,
               json.dumps([{"role": "agent", "text": "십이월 이십팔일 오후 네 시로 이렇게 예약 확정해 주신 걸로 알고 있으면 될까요?"}, {"role": "user", "text": "네, 네 시로 확정됐어요"}], ensure_ascii=False))
        db.run(self.db, "UPDATE call_requests SET status = 'done' WHERE id = ?", rid)
        mission.tick(self.db, self.now)
        self.assertEqual(self.states(), ["heard"])
        r, err = self.tool("report_clinic_reply", request_id=f"C-{rid}", result="confirmed", quotes=["네 시로 확정됐어요"], date="2026-12-28", time="16:00")
        self.assertFalse(err, r)
        self.assertEqual(self.task()["status"], "confirmed")

    def test_wrong_reading_is_refused(self):
        self.begin(A, slots=[*SLOTS, {"date": "2026-12-30", "from": "14:00", "to": "17:00"}])
        ref = self.reply(A, "3시 가능합니다")
        for kw in ({"date": DAY, "time": "16:00", "quotes": ["3시 가능합니다"]}, {"date": DAY, "time": "15:00", "quotes": ["4시 확정"]}, {"date": DAY, "time": "15:00", "quotes": ["3시 가능합니다"]}):
            r, err = self.tool("report_clinic_reply", request_id=ref, result="offered", **kw)
            self.assertTrue(err, r)  # 틀린 시각, 하지 않은 말, 이틀 중 어느 날인지 모름
        self.assertEqual(len(self.sent(A)), 1)

    def test_not_approved_and_one_at_a_time(self):
        self.yes = False
        r, _ = self.tool("start_booking_task", procedure="리쥬란", hospital_ids=[A], slots=SLOTS)
        self.assertFalse(r["started"])
        self.assertEqual((self.sent(A), mission.listing(self.db, self.uid)), ([], []))
        self.yes = True
        self.begin(A)
        _, err = self.tool("start_booking_task", procedure="리쥬란", hospital_ids=[B], slots=SLOTS)
        self.assertTrue(err)
        rid = self.task()["contacts"][0]["request_id"]
        self.assertTrue(self.tool("record_call_outcome", request_id=rid, result="unclear")[1])
        self.assertTrue(self.tool("change_or_cancel", booking_id=rid, action="cancel")[1])
        self.tool("continue_booking_task", task_id=self.task()["id"], action="stop")
        self.assertEqual(self.task()["status"], "canceled")
        self.assertIn("진행하지 않기로", self.sent(A)[-1])
        other = member(self.db, "나")
        with self.assertRaises(ValueError):
            mission.resume(self.db, other, self.task()["id"], "stop", self.now)

    def test_agent_cannot_finish_without_acting(self):
        """병원 답을 전하기만 하고 끝내려 하면 돌려보낸다."""
        self.begin(A)
        ref = self.reply(A, "그날은 휴진입니다")
        turns = [NS(stop_reason="end_turn", content=[NS(type="text", text="병원이 답했어요.")]),
                 NS(stop_reason="tool_use", content=[NS(type="tool_use", id="1", name="report_clinic_reply", input={"request_id": ref, "result": "declined", "quotes": ["휴진입니다"]})]),
                 NS(stop_reason="end_turn", content=[NS(type="text", text="안 된다고 합니다.")])]
        sent = []
        client = NS(beta=NS(messages=NS(create=lambda **k: (sent.append(k), turns.pop(0))[1])))
        self.ctx["event"] = True
        run_turn(client, [{"role": "user", "content": "x"}], self.ctx, lambda *a: None)
        self.assertEqual((len(sent), self.task()["status"]), (3, "ended"))


class Away(Base):
    """화면을 닫아도 비서가 병원 답을 처리한다."""

    def test_closed_page(self):
        with mock.patch.dict("os.environ", {"SMS_MODE": "mock"}):
            uid = member(self.path, "가", "a@example.com")
            plan = {"procedure": "리쥬란", "slots": SLOTS, "shots": None, "max_price": None, "notes": "", "language": "", "allow_call": False, "share_phone": False}
            self.now = K(2026, 12, 28, 10, 30)
            mission.start(self.path, uid, plan, [A], self.now)
            sms.receive(self.path, db.one(self.path, "SELECT phone FROM hospitals WHERE id = ?", A)["phone"], "3시 가능합니다")
            self.assertEqual(mission.waiting_members(self.path, 2), [uid])
            seen = []
            with mock.patch.object(web, "run_turn", lambda c, m, ctx, show: seen.append((ctx["event"], ctx["briefing"], ctx["approve"]({"name": "x", "phone": "1"}, {"sms": "y"})))):
                self.assertTrue(self.hub.of(uid).pump())
            self.assertTrue(seen[0][0] and "맡긴 예약" in seen[0][1])
            self.assertFalse(seen[0][2], "보는 사람이 없으면 승인된 것으로 치지 않고, 10분씩 멈춰 있지도 않는다")


if __name__ == "__main__":
    unittest.main()
