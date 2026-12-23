"""에이전트 툴·루프 자체 점검. Claude API 는 호출하지 않는다 (가짜 클라이언트)."""

import json
import os
import unittest
from datetime import date, datetime
from types import SimpleNamespace as NS

from mvp import db, hospitals
from mvp.agent import run_turn, split_ask, user_message
from mvp.agent_data import SAMPLE_PATIENT
from mvp.agent_tools import execute
from mvp.worker import KST
from tests.mysqldb import fresh, member, needs_mysql

TODAY = date(2026, 12, 21)


@needs_mysql
class Tools(unittest.TestCase):
    def setUp(self):
        self.db = fresh()
        self.approved = True
        self.ctx = {"db": self.db, "today": TODAY, "patient": SAMPLE_PATIENT, "approve": lambda h, r: self.approved,
                    "log": lambda r: None, "bookings": [], "waitlist": [], "escalations": [],
                    "clock": lambda: self.now, "user_id": member(self.db)}
        self.now = datetime(2026, 12, 21, 14, 0, tzinfo=KST)  # 월요일 오후: 대부분 영업 중

    def run_tool(self, name, inp):
        out, err = execute(name, inp, self.ctx)
        return json.loads(out), err

    def test_search_and_profile(self):
        self.assertEqual(len(hospitals.load(self.db)), 10)
        r, _ = self.run_tool("search_hospitals", {"area": "강남", "procedure": "리쥬란"})
        self.assertEqual([h["id"] for h in r["hospitals"]][:2], [302, 305])  # 파트너 B, 비파트너 E (이름순)
        self.assertTrue(all("강남" in h["area"] and "리쥬란" in h["procedures"] for h in r["hospitals"]))
        r, _ = self.run_tool("search_hospitals", {"name": "E 피부과"})
        self.assertEqual([h["id"] for h in r["hospitals"]], [305])
        r, _ = self.run_tool("search_hospitals", {"area": "명동"})
        self.assertTrue(r["hospitals"] and all(h["area"].startswith("중구") for h in r["hospitals"]))
        r, _ = self.run_tool("get_hospital_profile", {"hospital_id": 303})
        self.assertIn("place_inquiry_call", r["message"])
        self.assertEqual(r["phone"], hospitals.get(self.db, 303)["phone"], "병원 전화번호를 물으면 답할 수 있어야 함")

    def test_partner_booking_rules(self):
        base = {"hospital_id": 301, "procedure": "리쥬란", "date": "2026-12-22", "time": "14:00"}
        r, err = self.run_tool("request_booking", base)
        self.assertTrue(err)
        self.assertIn("최근 6개월 내 받은 시술", r["error"])
        answers = {"prev_procedures": "없음", "medications": "없음"}
        r, err = self.run_tool("request_booking", {**base, "answers": answers})
        self.assertIn("별도 동의", r["error"])
        r, err = self.run_tool("request_booking", {**base, "answers": answers, "sensitive_consent": True})
        self.assertFalse(err)
        self.assertEqual(r["id"], "P-1")
        r, _ = self.run_tool("get_slots", {"hospital_id": 301, "date": "2026-12-22"})
        self.assertNotIn("14:00", r["available"])
        r, err = self.run_tool("get_slots", {"hospital_id": 303, "date": "2026-12-22"})
        self.assertTrue(err, "비파트너는 시간 조회 불가")

    def test_inquiry_call_goes_to_queue_only_when_approved(self):
        call = {"hospital_id": 303, "procedure": "리쥬란", "slots": [{"date": "2026-12-23", "from": "14:00", "to": "17:00"}]}
        self.approved = False
        r, err = self.run_tool("place_inquiry_call", call)
        self.assertEqual((r["approved"], err), (False, False))
        self.assertEqual(db.rows(self.db, "SELECT * FROM call_requests"), [])
        self.approved = True
        r, _ = self.run_tool("place_inquiry_call", call)
        self.assertEqual(r["request_id"], "C-1")
        self.assertEqual(self.run_tool("get_request_status", {"request_id": "C-1"})[0]["status"], "queued")
        r, err = self.run_tool("place_inquiry_call", {**call, "hospital_id": 301})
        self.assertTrue(err, "파트너는 전화 대신 예약 시스템")
        r, _ = self.run_tool("change_or_cancel", {"booking_id": "C-1", "action": "cancel"})
        self.assertEqual(r["status"], "canceled")

    def test_hospital_messages(self):
        from unittest import mock
        from mvp import sms
        call = {"hospital_id": 305, "procedure": "리쥬란", "slots": [{"date": "2026-12-29", "from": "14:00", "to": "15:00"}]}
        self.run_tool("place_inquiry_call", call)
        ask = {"request_id": "C-1", "content": "에밀리 님 리쥬란 12/29 15시 예약 건으로 시술 전 안내 부탁드립니다."}
        self.approved = False
        self.assertFalse(self.run_tool("send_hospital_message", ask)[0]["sent"])
        self.assertEqual(sms.thread(self.db, "C-1"), [], "확인하지 않으면 보내지 않음")
        self.approved = True
        r, err = self.run_tool("send_hospital_message", ask)
        self.assertEqual((err, r["status"]), (False, "mock"), r)
        self.assertTrue(self.run_tool("send_hospital_message", {**ask, "request_id": "C-9"})[1], "없는 요청")
        phone = sms.thread(self.db, "C-1") and db.one(self.db, "SELECT phone FROM hospital_messages")["phone"]
        self.assertIsNone(sms.receive(self.db, "0299999999", "모르는 번호"), "보낸 적 없는 번호는 붙이지 않음")
        self.assertEqual(sms.receive(self.db, phone, "예약금 5만 원은 당일 차감됩니다."), "C-1")
        msgs = self.run_tool("get_hospital_messages", {"request_id": "C-1"})[0]["messages"]
        self.assertEqual([m["from"] for m in msgs], ["우리", "병원"])
        ev = db.one(self.db, "SELECT ref, detail FROM agent_events ORDER BY id DESC LIMIT 1")
        self.assertEqual(ev["ref"], "C-1")
        self.assertIn("예약금", ev["detail"])
        # 실제 발송: 허용 번호가 아니면 막고, 허용되면 채팅방을 열어 보낸다
        kat = mock.Mock()
        kat.create_chat_room.return_value = "room1"
        with mock.patch.dict(os.environ, {"SMS_MODE": "kat", "KAT_SMS_CHANNEL_ID": "7", "ALLOWED_TEST_NUMBERS": "010-0000-0000", "LIVE_CALLS": ""}):
            h = {"id": 305, "phone": "02-0000-0000"}
            self.assertEqual(sms.send(self.db, "C-1", h, "안녕하세요", client=kat)["status"], "blocked")
            kat.send_chat.assert_not_called()
            os.environ["ALLOWED_TEST_NUMBERS"] = "02-0000-0000"
            self.assertEqual(sms.send(self.db, "C-1", h, "안녕하세요", client=kat)["status"], "sent")
            kat.create_chat_room.assert_called_once_with({"channelId": 7, "phoneNumber": "0200000000"})
            kat.send_chat.assert_called_once_with({"chatRoomId": "room1", "content": "안녕하세요"})
        # KAT 문서 예시 형식: phoneNumber 는 우리 KAT 번호, senderPhoneNumber 가 병원
        data = {"chatId": "c9", "chatRoomId": "room1", "phoneNumber": "07012345678", "senderPhoneNumber": phone, "content": "당일 차감입니다"}
        got = sms.from_webhook(data)
        self.assertEqual(got, (phone, "당일 차감입니다", "room1", "c9"))
        self.assertEqual(sms.receive(self.db, *got), "C-1")
        self.assertIsNone(sms.receive(self.db, *got), "같은 chatId 재전송은 한 번만")
        self.assertIsNone(sms.from_webhook({"phoneNumber": "07012345678", "content": "x"}), "보낸 번호가 없으면 처리 안 함")

    def test_inquiry_by_sms(self):
        from mvp import sms
        ask = {"hospital_id": 305, "procedure": "리쥬란", "content": "외국인 환자 대신 문의드립니다. 리쥬란 12/29 오후 가능할까요?"}
        self.approved = False
        self.assertFalse(self.run_tool("send_inquiry_sms", ask)[0]["sent"])
        self.assertIsNone(db.one(self.db, "SELECT id FROM call_requests"), "확인하지 않으면 요청도 만들지 않음")
        self.approved = True
        self.assertTrue(self.run_tool("send_inquiry_sms", {**ask, "hospital_id": 302})[1], "파트너 병원은 문자 문의 불가")
        r, err = self.run_tool("send_inquiry_sms", ask)
        self.assertEqual((err, r["request_id"], r["status"]), (False, "C-1", "mock"), r)
        self.assertEqual(db.one(self.db, "SELECT status FROM call_requests WHERE id = 1")["status"], "sms", "발신 대기열(queued)에 들어가지 않음")
        phone = db.one(self.db, "SELECT phone FROM hospital_messages")["phone"]
        self.assertEqual(sms.receive(self.db, phone, "네 12/29 15시 가능합니다. 예약해 드릴게요."), "C-1")
        ok = {"request_id": "C-1", "result": "confirmed", "date": "2026-12-29", "time": "15:00"}
        self.assertFalse(self.run_tool("record_call_outcome", ok)[1], "문자로 확정된 결과도 기록")

    def test_record_call_outcome(self):
        from mvp import partner
        call = {"hospital_id": 305, "procedure": "리쥬란", "slots": [{"date": "2026-12-29", "from": "14:00", "to": "15:00"}]}
        self.run_tool("place_inquiry_call", call)
        ok = {"request_id": "C-1", "result": "confirmed", "date": "2026-12-29", "time": "15:00", "price": "25만 원"}
        r, err = self.run_tool("record_call_outcome", ok)
        self.assertTrue(err, "통화가 끝나기 전에는 기록 불가")
        db.run(self.db, "UPDATE call_requests SET status = 'done' WHERE id = 1")
        for bad in ({**ok, "time": None}, {**ok, "time": "15~16시"}, {**ok, "result": "maybe"}):
            self.assertTrue(self.run_tool("record_call_outcome", bad)[1], bad)
        self.assertFalse(self.run_tool("record_call_outcome", {"request_id": "C-1", "result": "unclear"})[1], "unclear 는 시각 없이 기록")
        r, err = self.run_tool("record_call_outcome", ok)
        self.assertFalse(err, r)
        self.assertEqual(self.run_tool("get_request_status", {"request_id": "C-1"})[0]["outcome"]["time"], "15:00")
        c = partner.my_bookings(self.db)["calls"][0]
        self.assertEqual((c["outcome"]["result"], c["outcome"]["date"], c["outcome"]["interpreter"]), ("confirmed", "2026-12-29", None))

    def test_agent_picks_call_time(self):
        """E피부과(10:00~18:00): 밤에는 바로 걸 수 없고, 에이전트가 정한 call_at 으로 예약한다."""
        call = {"hospital_id": 305, "procedure": "리쥬란", "slots": [{"date": "2026-12-23", "from": "14:00", "to": "17:00"}]}
        self.now = datetime(2026, 12, 21, 21, 0, tzinfo=KST)
        r, _ = self.run_tool("get_hospital_profile", {"hospital_id": 305})
        self.assertEqual((r["hours"], r["call_window"]["open_now"], r["call_window"]["next_open"]),
                         ("10:00~18:00, 일요일 휴무 (샘플)", False, "2026-12-22 10:00 (화)"))
        r, err = self.run_tool("place_inquiry_call", call)
        self.assertTrue(err and "call_at" in r["error"] and "2026-12-22 10:00" in r["error"], r)
        self.assertTrue(self.run_tool("place_inquiry_call", {**call, "call_at": "2026-12-22 10:30", "notes": "연락처 +1-555-0100"})[1])
        for bad in ("2026-12-22 09:00", "2026-12-22 17:59", "2026-12-23 13:30", "내일 10시"):
            self.assertTrue(self.run_tool("place_inquiry_call", {**call, "call_at": bad})[1], bad)
        r, err = self.run_tool("place_inquiry_call", {**call, "call_at": "2026-12-22 10:30"})
        self.assertFalse(err, r)
        self.assertEqual(r["dial_at"], "2026-12-22 10:30 (화)")
        self.assertEqual(db.one(self.db, "SELECT next_at FROM call_requests")["next_at"], "2026-12-22T01:30:00+00:00")
        self.assertEqual(db.one(self.db, "SELECT open_time, close_time FROM hospital_hours WHERE hospital_id = 305 AND weekday = 0"),
                         {"open_time": "10:00", "close_time": "18:00"})
        self.now = datetime(2026, 12, 22, 11, 0, tzinfo=KST)
        r, err = self.run_tool("place_inquiry_call", call)
        self.assertFalse(err, "영업 중이면 call_at 없이 바로")

    def test_show_hospital_map(self):
        r, err = self.run_tool("show_hospital_map", {"hospital_id": 305})
        self.assertFalse(err, r)
        self.assertEqual((r["name"], r["lat"], r["lng"]), ("E피부과", 37.5260958, 127.028912))
        self.assertTrue(r["map_url"].startswith("https://map.kakao.com/link/map/") and r["map_url"].endswith(",37.5260958,127.028912"))
        self.assertTrue(self.run_tool("show_hospital_map", {"hospital_id": 999})[1])

    def test_context_line_keeps_system_fixed(self):
        from mvp.agent import SYSTEM, user_message
        self.assertNotIn("{", SYSTEM, "시스템 지시문은 고정 (바뀌면 이전 thinking 블록이 무효)")
        first = user_message(self.ctx, "안녕")
        self.assertIn("지금(한국 시간) 2026-12-21 14:00 (월)", first)
        self.assertIn("사용자 프로필", first)
        self.assertNotIn("사용자 프로필", user_message(self.ctx, "또"), "프로필은 바뀌었을 때만 다시")
        self.ctx["patient"] = {**SAMPLE_PATIENT, "name": "리나"}
        self.assertIn('"리나"', user_message(self.ctx, "바꿈"))

    def test_bad_input_is_error_not_crash(self):
        for name, inp in [("get_slots", {"hospital_id": "x"}), ("get_slots", {"hospital_id": 301, "date": "2020-01-01"}),
                          ("plan_itinerary", {"procedures": "리쥬란"}), ("nope", {})]:
            self.assertTrue(execute(name, inp, self.ctx)[1], name)


class FakeClient:
    """미리 정한 응답을 차례로 돌려주는 가짜 Claude."""

    def __init__(self, responses):
        self.responses, self.sent = list(responses), []
        self.beta = NS(messages=NS(create=self._create))

    def _create(self, **kw):
        self.sent.append(kw)
        return self.responses.pop(0)


class Loop(unittest.TestCase):
    @needs_mysql  # 시술 카드는 DB(procedures)에 있다
    def test_tool_loop(self):
        tool = NS(type="tool_use", id="t1", name="get_procedure_card", input={"procedure": "리쥬란"})
        client = FakeClient([NS(content=[tool], stop_reason="tool_use"),
                             NS(content=[NS(type="text", text="리쥬란은 …")], stop_reason="end_turn")])
        seen, logged = [], []
        ctx = {"db": fresh(), "today": TODAY, "patient": SAMPLE_PATIENT, "log": logged.append, "bookings": []}
        messages = [{"role": "user", "content": "리쥬란이 뭐야?"}]
        run_turn(client, messages, ctx, lambda k, s: seen.append(k))
        self.assertEqual(seen, ["call", "step", "result", "text"])
        self.assertEqual(messages[2]["content"][0]["tool_use_id"], "t1")
        self.assertEqual(logged[0]["tool"], "get_procedure_card")
        self.assertEqual(client.sent[0]["model"], "claude-opus-5-5")
        self.assertEqual(len(messages), 4)  # user, assistant(tool_use), user(tool_result), assistant(text)

    def test_split_ask(self):
        self.assertEqual(split_ask("10시부터 진료합니다.\n\n- 주차 가능\n\n문자로 물어볼까요?"), ("10시부터 진료합니다.\n\n- 주차 가능", "문자로 물어볼까요?"))
        self.assertEqual(split_ask("답입니다.\n\n---\n\nShall I text them?"), ("답입니다.", "Shall I text them?"))
        for whole in ("문자를 보낼까요?", "정보입니다.\n\n확인했습니다.", "고르세요.\n\n- 오늘 갈까요?\n- 내일 갈까요?"):
            self.assertEqual(split_ask(whole), (whole, ""))

    def test_bubbles(self):
        tool = NS(type="tool_use", id="t1", name="없는툴", input={})
        client = FakeClient([NS(content=[NS(type="text", text="찾아볼게요.\n\n괜찮죠?"), tool], stop_reason="tool_use"),
                             NS(content=[NS(type="text", text="답입니다.\n\n예약할까요?")], stop_reason="end_turn")])
        seen, ctx = [], {"today": TODAY, "patient": SAMPLE_PATIENT, "log": lambda r: None}
        run_turn(client, [{"role": "user", "content": user_message(ctx, "Tell me about E피부과")}], ctx, lambda k, s: seen.append((k, s)))
        self.assertEqual([k for k, _ in seen], ["lead", "call", "step", "error", "step", "text", "ask"])
        self.assertEqual((seen[0][1], seen[-1][1]), ("찾아볼게요.\n\n괜찮죠?", "예약할까요?"), "안내 멘트는 나누지 않는다")
        self.assertEqual(json.loads(seen[2][1])["text"], "Checking", "영어로 물으면 로그도 영어, 내부 이름은 보이지 않는다")

    def test_model_choice_and_fallback(self):
        done = NS(content=[NS(type="text", text="ok")], stop_reason="end_turn")
        ctx = {"today": TODAY, "patient": SAMPLE_PATIENT, "log": None, "bookings": []}
        opus, haiku = FakeClient([done]), FakeClient([done])
        run_turn(opus, [{"role": "user", "content": "hi"}], ctx, lambda k, s: None)
        run_turn(haiku, [{"role": "user", "content": "hi"}], {**ctx, "model": "claude-haiku-5-5"}, lambda k, s: None)
        self.assertEqual(opus.sent[0]["fallbacks"], "default")
        self.assertEqual(haiku.sent[0]["model"], "claude-haiku-5-5")
        self.assertNotIn("fallbacks", haiku.sent[0], "Haiku 는 서버 측 fallback 미지원")
        self.assertNotIn("betas", haiku.sent[0])

    def test_refusal_stops_without_running_tools(self):
        tool = NS(type="tool_use", id="t1", name="search_hospitals", input={})
        client = FakeClient([NS(content=[tool], stop_reason="refusal", stop_details=NS(category=None))])
        seen = []
        run_turn(client, [{"role": "user", "content": "…"}], {"today": TODAY, "patient": SAMPLE_PATIENT,
                                                             "log": None, "bookings": []}, lambda k, s: seen.append(k))
        self.assertEqual(seen, ["info"])


if __name__ == "__main__":
    unittest.main()
