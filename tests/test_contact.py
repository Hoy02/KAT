"""연락 시각·영업시간 조사·문자 예약 발송. 실제 전화·문자·Claude API·웹 조회는 하지 않는다."""

import json
import os
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS
from unittest import mock

from mvp import db, hospitals, hours, sms
from mvp.agent_data import SAMPLE_PATIENT
from mvp.agent_tools import execute
from mvp.schedule import KST, next_open, retry_time, sms_time
from mvp.worker import Worker
from tests.mysqldb import fresh, member, needs_mysql
from tests.test_mvp import FakeKat

K = lambda *a: datetime(*a, tzinfo=KST)
SAT = {"known": True, "days": {**{w: ("10:00", "19:00", "13:00", "14:00") for w in range(5)}, 5: ("10:00", "15:00", None, None)}}
PAGE = "https://clinic.example/info"
TEXT = "진료시간 안내 평일 10:00 ~ 19:00 토요일 10:00 ~ 15:00 점심시간 13:00 ~ 14:00 일요일 휴진"
WEEK = [{"weekday": w, "open": "10:00", "close": "19:00", "break_start": "13:00", "break_end": "14:00"} for w in range(5)]


def fetched(url=PAGE, text=TEXT):
    return {"type": "web_fetch_tool_result", "content": {"type": "web_fetch_result", "url": url,
            "content": {"type": "document", "source": {"type": "text", "data": text}}}}


def save_call(*sources):
    return NS(type="tool_use", id="t1", name="save_hours", input={"sources": list(sources)})


def src(url=PAGE, quote="평일 10:00 ~ 19:00", days=WEEK, **kw):
    return {"url": url, "quote": quote, "days": days, **kw}


class FakeClaude:
    """영업시간 조사용 가짜 Claude. (stop_reason, content) 를 차례로 돌려준다."""

    def __init__(self, *turns):
        self.turns, self.sent = list(turns), []
        self.messages = NS(create=self._create)

    def _create(self, **kw):
        self.sent.append({**kw, "messages": list(kw["messages"])})
        stop, content = self.turns.pop(0)
        return NS(stop_reason=stop, content=[NS(**b) if isinstance(b, dict) else b for b in content])


class Schedule(unittest.TestCase):
    def test_weekday_lunch_and_holiday(self):
        self.assertEqual(next_open(SAT, K(2026, 12, 23, 13, 10), 180), K(2026, 12, 23, 14, 0), "점심시간을 피함")
        self.assertEqual(next_open(SAT, K(2026, 12, 23, 12, 58), 180), K(2026, 12, 23, 14, 0), "점심 전에 통화가 못 끝남")
        self.assertEqual(next_open(SAT, K(2026, 12, 24, 20, 0), 180), K(2026, 12, 26, 10, 0), "성탄절(금)을 건너뜀")
        self.assertEqual(next_open({**SAT, "open_holidays": True}, K(2026, 12, 24, 20, 0), 180), K(2026, 12, 25, 10, 0))
        self.assertEqual(next_open(SAT, K(2026, 12, 26, 15, 0), 180), K(2026, 12, 28, 10, 0), "토요일은 3시에 닫음")
        self.assertEqual(next_open(SAT, K(2027, 2, 5, 20, 0), 180), K(2027, 2, 10, 10, 0), "설 연휴와 대체공휴일")
        self.assertIsNone(next_open({"known": False, "days": {}}, K(2026, 12, 23, 11), 180), "모르면 걸 시각이 없음")

    def test_sms_time(self):
        self.assertEqual(sms_time(SAT, K(2026, 12, 23, 11)), K(2026, 12, 23, 11))
        self.assertEqual(sms_time(SAT, K(2026, 12, 23, 22)), K(2026, 12, 24, 10, 10))
        self.assertEqual(sms_time({"known": False, "days": {}}, K(2026, 12, 24, 22)), K(2026, 12, 28, 10, 10), "모르면 평일 낮")

    def test_retry_other_time_of_day(self):
        soon = timedelta(minutes=10)
        self.assertEqual(retry_time(SAT, K(2026, 12, 23, 10, 30), None, 180, soon), K(2026, 12, 23, 14, 0))
        self.assertEqual(retry_time(SAT, K(2026, 12, 23, 15, 0), None, 180, soon), K(2026, 12, 24, 10, 30))
        self.assertEqual(retry_time(SAT, K(2026, 12, 23, 10, 30), K(2026, 12, 23, 14, 30), 180, soon), K(2026, 12, 23, 10, 40), "급하면 곧 다시")


class Research(unittest.TestCase):
    H = {"id": 1, "name": "가나의원", "address": "서울", "phone": "02-0000-0000", "homepage": "https://clinic.example"}

    def run_it(self, *turns):
        c = FakeClaude(*turns)
        return hours.research(c, "m", self.H, date(2026, 12, 23)), c

    def test_accepts_only_what_was_read(self):
        got, c = self.run_it(("pause_turn", [fetched()]), ("tool_use", [save_call(src(url="http://www.clinic.example/info/"))]))
        self.assertEqual(got[0]["days"][0], ("10:00", "19:00", "13:00", "14:00"))
        self.assertEqual(c.sent[1]["messages"][-1]["role"], "assistant", "pause_turn 은 그대로 이어서 보냄")

    def test_rejects_unread_page_and_made_up_quote(self):
        bad_url, bad_quote = save_call(src(url="https://other.example")), save_call(src(quote="평일 09:00 ~ 21:00"))
        got, c = self.run_it(("tool_use", [fetched(), bad_url]), ("tool_use", [bad_quote]), ("tool_use", [save_call(src())]))
        self.assertEqual(len(got), 1, "고쳐서 다시 내면 받음")
        last = [m["content"] for m in c.sent[2]["messages"] if m["role"] == "user"][1:]
        self.assertTrue(all(r[0]["is_error"] for r in last))
        self.assertEqual({b["type"] for r in last for b in r}, {"tool_result"}, "서버 툴과 섞이므로 tool_result 만 보냄")
        self.assertEqual(self.run_it(("end_turn", [{"type": "text", "text": "아마 10시부터일 거예요"}]))[0], [], "기록하지 않으면 못 찾은 것")

    def test_overlap_and_validation(self):
        a, b = {0: ("10:00", "19:00", None, None), 5: ("10:00", "15:00", None, None)}, {0: ("09:00", "18:00", "13:00", "14:00")}
        self.assertEqual(hours.overlap([a, b]), {0: ("10:00", "18:00", "13:00", "14:00")})
        self.assertEqual(hours.overlap([{0: ("09:00", "10:00", None, None)}, {0: ("11:00", "12:00", None, None)}]), {})
        for bad in ([], [{"weekday": 7, "open": "10:00", "close": "11:00"}], [{"weekday": 0, "open": "19:00", "close": "10:00"}],
                    [{"weekday": 0, "open": "10시", "close": "19:00"}], [{"weekday": 0, "open": "10:00", "close": "19:00", "break_start": "13:00"}]):
            with self.assertRaises(ValueError):
                hours.clean_days(bad)


@needs_mysql
class Agent(unittest.TestCase):
    def setUp(self):
        self.db, self.now, self.asked, self.logs = fresh(), K(2026, 12, 23, 20, 0), [], []
        self.ctx = {"db": self.db, "today": date(2026, 12, 23), "patient": SAMPLE_PATIENT, "log": self.logs.append, "escalations": [],
                    "approve": lambda h, r: self.asked.append(r) or True, "clock": lambda: self.now, "user_id": member(self.db), "model": "m"}

    def tool(self, name, /, **inp):
        out, err = execute(name, inp, self.ctx)
        return json.loads(out), err

    def forget(self, hid=305):
        db.run(self.db, "DELETE FROM hospital_hours WHERE hospital_id = ?", hid)

    def call(self, **kw):
        return self.tool("place_inquiry_call", **{"hospital_id": 305, "procedure": "리쥬란",
                                                  "slots": [{"date": "2026-12-30", "from": "14:00", "to": "17:00"}], **kw})

    def worker(self, kat=None):
        return Worker(kat or FakeKat(), {"db": self.db, "gid": 1, "agent_id": 2, "channel_id": 3, "time_limit": 180, "wait_sec": 300,
                                         "allowed": {"0200000000"}})

    def msg(self):
        return db.one(self.db, "SELECT status, send_at, content FROM hospital_messages ORDER BY id DESC LIMIT 1")

    def test_finds_hours_then_schedules_call(self):
        self.forget()
        r, _ = self.tool("search_hospitals", name="E피부과")
        self.assertEqual((r["hospitals"][0]["hours"], r["hospitals"][0]["call_window"]["known"]), ("확인되지 않음", False))
        self.ctx["client"] = c = FakeClaude(("tool_use", [fetched(), save_call(src())]))
        r, err = self.call()
        self.assertTrue(err and "2026-12-24 10:00" in r["error"], f"조사한 뒤 다음 영업시간을 알려 줌: {r}")
        r, err = self.call(call_at="2026-12-24 14:30")
        self.assertFalse(err, r)
        self.assertEqual(len(c.sent), 1, "저장했으므로 다시 조사하지 않음")
        self.assertTrue(self.call(call_at="2026-12-25 14:30")[1], "성탄절에는 걸지 않음")
        self.assertTrue(self.call(call_at="2026-12-24 13:30")[1], "점심시간에는 걸지 않음")
        seen = json.dumps([m["content"] for m in c.sent[0]["messages"] if isinstance(m["content"], str)], ensure_ascii=False) + c.sent[0]["system"]
        for private in (SAMPLE_PATIENT["name"], SAMPLE_PATIENT["phone"], SAMPLE_PATIENT["email"], "리쥬란"):
            self.assertNotIn(private, seen, "조사 AI 에 환자 정보를 넘기지 않음")
        r, _ = self.tool("check_hospital_hours", hospital_id=305)
        self.assertEqual((r["hours"], r["source_url"]), ("10:00~19:00 (점심 13:00~14:00), 토요일, 일요일 휴무 (웹에서 2026-12-23 확인)", PAGE))

    def test_unknown_hours_falls_to_daytime_sms(self):
        self.forget()
        self.ctx["client"] = c = FakeClaude(("tool_use", [save_call()]))
        r, err = self.call()
        self.assertTrue(err and "send_inquiry_sms" in r["error"], r)
        r, err = self.tool("send_inquiry_sms", hospital_id=305, procedure="리쥬란", content="가격과 진료시간을 알려 주세요.")
        self.assertEqual((err, r["status"], r["send_at"]), (False, "queued", "2026-12-24 10:10 (목)"), r)
        self.assertEqual(self.asked[-1]["send_at"], r["send_at"], "승인 화면에 보낼 시각을 보여 줌")
        self.assertEqual(len(c.sent), 1, "못 찾은 병원은 바로 다시 조사하지 않음")
        self.assertEqual(sms.flush(self.db, self.now), 0, "아직 보내지 않음")
        self.assertIsNone(sms.receive(self.db, "02-0000-0000", "네?"), "보내기 전 문자에는 답장이 붙지 않음")
        self.assertEqual((sms.flush(self.db, K(2026, 12, 24, 10, 11)), self.msg()["status"]), (1, "mock"))
        self.assertEqual(sms.flush(self.db, K(2026, 12, 24, 10, 12)), 0, "한 번만 보냄")
        # 병원 답으로 영업시간을 배운다
        sms.receive(self.db, "02-0000-0000", "30만원이고 평일 10시부터 19시까지 합니다")
        say = {"request_id": "C-1", "days": [{"weekday": w, "open": "10:00", "close": "19:00"} for w in range(5)]}
        self.assertTrue(self.tool("record_hospital_hours", **say, quote="매일 24시간")[1], "병원이 하지 않은 말은 저장 안 함")
        self.assertFalse(self.tool("record_hospital_hours", **say, quote="평일 10시부터 19시까지")[1])
        self.assertEqual(hospitals.get(self.db, 305)["hours"]["source"], "hospital")

    def test_queued_sms_can_be_canceled_and_late_flush_waits(self):
        self.tool("send_inquiry_sms", hospital_id=305, procedure="리쥬란", content="문의드립니다")
        self.assertEqual(sms.flush(self.db, K(2026, 12, 24, 23, 0)), 0, "서버가 늦게 켜져 밤이 됐으면 다시 미룸")
        self.assertEqual(self.msg()["send_at"], "2026-12-26T01:10:00+00:00")
        r, err = self.tool("change_or_cancel", booking_id="C-1", action="cancel")
        self.assertEqual((err, r["status"], self.msg()["status"]), (False, "canceled", "canceled"))
        self.assertEqual(db.one(self.db, "SELECT status FROM call_requests WHERE id = 1")["status"], "canceled")
        self.assertEqual(sms.flush(self.db, K(2026, 12, 28, 11, 0)), 0)

    def test_sms_optout(self):
        self.tool("send_inquiry_sms", hospital_id=305, procedure="리쥬란", content="문의드립니다")
        db.run(self.db, "INSERT INTO contact_optouts (hospital_id, channel, opted_out_at, recorded_by) VALUES (305, 'sms', UTC_TIMESTAMP(), 't')")
        n = len(self.asked)
        r, err = self.tool("send_inquiry_sms", hospital_id=305, procedure="리쥬란", content="또 문의")
        self.assertTrue(err and "거부" in r["error"], r)
        self.assertEqual(len(self.asked), n, "승인을 묻기 전에 막음")
        with self.assertRaises(ValueError):
            sms.send(self.db, "C-1", {"id": 305, "phone": "02-0000-0000"}, "직접 발송도 막음")
        self.assertEqual((sms.flush(self.db, K(2026, 12, 24, 11)), self.msg()["status"]), (0, "blocked"), "예약해 둔 문자도 막음")
        self.assertIn("sms_not_sent", db.one(self.db, "SELECT detail FROM agent_events ORDER BY id DESC LIMIT 1")["detail"])

    def test_no_answer_twice_then_approved_sms(self):
        self.now = K(2026, 12, 23, 10, 30)
        self.assertFalse(self.call(fallback_sms="전화가 닿지 않아 문자로 문의드립니다.")[1])
        self.assertEqual(self.asked[-1]["fallback_sms"], "전화가 닿지 않아 문자로 문의드립니다.")
        kat = FakeKat()
        w = self.worker(kat)
        w.tick(self.now)
        w.on_status({"requestId": "r1", "status": "NO_ANSWER"}, self.now)
        w.tick(K(2026, 12, 23, 11, 0))
        self.assertEqual(len(kat.calls), 1)
        w.tick(K(2026, 12, 23, 14, 0))
        self.assertEqual(len(kat.calls), 2, "오후에 다시 검")
        w.on_status({"requestId": "r2", "status": "NO_ANSWER"}, K(2026, 12, 23, 14, 1))
        self.assertEqual(self.msg()["status"], "mock")
        req = db.one(self.db, "SELECT status, note FROM call_requests WHERE id = 1")
        self.assertEqual(req["status"], "sms", req)
        self.assertIn("call_to_sms", db.one(self.db, "SELECT detail FROM agent_events ORDER BY id DESC LIMIT 1")["detail"])

    def test_rejected_call_never_becomes_sms(self):
        self.now = K(2026, 12, 23, 10, 30)
        self.call(fallback_sms="문자 문의")
        w = self.worker()
        w.tick(self.now)
        w.on_status({"requestId": "r1", "status": "REJECTED"}, self.now)
        self.assertIsNone(self.msg())
        self.assertEqual(db.one(self.db, "SELECT status FROM call_requests WHERE id = 1")["status"], "failed")

    def test_fallback_after_wished_time_is_not_sent(self):
        self.now = K(2026, 12, 23, 15, 0)
        self.call(slots=[{"date": "2026-12-23", "from": "16:30", "to": "17:00"}], fallback_sms="오늘 가능할까요?")
        w = self.worker()
        w.tick(self.now)
        w.on_status({"requestId": "r1", "status": "BUSY"}, self.now)
        w.tick(K(2026, 12, 23, 15, 11))
        w.on_status({"requestId": "r2", "status": "BUSY"}, K(2026, 12, 23, 18, 30))
        self.assertIsNone(self.msg(), "희망 시간이 지난 뒤에 나갈 문자는 보내지 않음")

    def test_real_sms_ignores_test_clock(self):
        """실제 발송 모드에서는 테스트 시계를 낮으로 돌려도 실제 시각으로 판단한다."""
        h = hospitals.get(self.db, 305)
        with mock.patch.dict(os.environ, {"SMS_MODE": "kat"}), mock.patch("mvp.sms.datetime") as dt:
            dt.now.return_value = K(2026, 12, 23, 23, 0)
            self.assertEqual(sms.planned(h, K(2026, 12, 24, 11, 0)), K(2026, 12, 24, 10, 10))


if __name__ == "__main__":
    unittest.main()
