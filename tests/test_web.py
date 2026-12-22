"""웹 콘솔: 실제 Claude 없이 채팅 → 승인 카드 → 승인 → 턴 종료 흐름을 HTTP 로 확인."""

import json
import threading
import time
import unittest
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from unittest import mock

from mvp import web
from mvp.worker import KST
from tests.mysqldb import fresh, member, needs_mysql


def fake_turn(client, messages, ctx, show):
    show("call", 'place_inquiry_call {"hospital_id": 303}')
    ok = ctx["approve"]({"name": "C피부과", "phone": "010-0000-0000"},
                        {"procedure": "리쥬란", "purpose": "상담 예약", "slots": [{"date": "2026-12-23", "from": "14:00", "to": "17:00"}]})
    show("result", json.dumps({"approved": ok}))
    show("text", "승인됨" if ok else "거절됨")


class WebFlow(unittest.TestCase):
    def setUp(self):
        ctx = {"model": "fake", "log": lambda r: None, "patient": {}, "bookings": [], "waitlist": [], "escalations": []}
        with mock.patch.object(web, "make_ctx", lambda approve: ({**ctx, "approve": approve}, "x.jsonl")), \
                mock.patch.object(web.anthropic, "Anthropic"):
            self.s = web.Session()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(self.s))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def post(self, path, body):
        req = urllib.request.Request(self.url + path, json.dumps(body).encode(), method="POST")
        return json.loads(urllib.request.urlopen(req).read())

    def events(self):
        return json.loads(urllib.request.urlopen(self.url + "/api/events?since=0").read())

    def wait_for(self, kind):
        for _ in range(50):
            d = self.events()
            if any(e["kind"] == kind for e in d["events"]):
                return d
            time.sleep(0.05)
        self.fail(f"{kind} 이벤트가 오지 않음")

    def test_chat_approve_done(self):
        self.s.user_id = 1  # 가입한 회원만 대화할 수 있다
        with mock.patch.object(web, "run_turn", fake_turn):
            self.assertTrue(self.post("/api/chat", {"text": "C피부과에 물어봐 줘"})["ok"])
            self.assertTrue(self.wait_for("approve")["busy"])
            with self.assertRaises(urllib.error.HTTPError) as e:  # 답하는 중에는 새 메시지를 받지 않음
                self.post("/api/chat", {"text": "또"})
            self.assertEqual(e.exception.code, 409)
            e.exception.close()
            self.post("/api/approve", {"yes": True})
            d = self.wait_for("done")
        kinds = [e["kind"] for e in d["events"]]
        self.assertEqual(kinds, ["user", "call", "approve", "approved", "result", "text", "done"])
        self.assertFalse(d["busy"])
        self.assertEqual(d["events"][5]["text"], "승인됨")

    def test_patient_update_and_default(self):
        p = {**web.SAMPLE_PATIENT, "name": "리나", "nationality": "일본", "stay_from": "2026-12-25", "stay_to": "2026-12-28"}
        self.assertEqual(self.post("/api/patient", {"patient": p})["patient"]["name"], "리나")
        self.assertEqual(self.s.ctx["patient"]["nationality"], "일본")
        for bad in ({**p, "name": " "}, {**p, "stay_to": "2026-12-01"}, {**p, "stay_from": "12/25"}, {**p, "email": 3}):
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.post("/api/patient", {"patient": bad})
            self.assertEqual(e.exception.code, 400)
            e.exception.close()
        self.assertEqual(self.s.ctx["patient"]["name"], "리나", "잘못된 값은 반영하지 않음")
        self.assertEqual(self.post("/api/patient", {"default": True})["patient"], web.SAMPLE_PATIENT)


@needs_mysql
class Proactive(unittest.TestCase):
    """병원이 예약을 확정하면 환자가 말하지 않아도 에이전트 턴이 돈다."""

    def setUp(self):
        from datetime import date
        self.path = fresh()
        self.ctx = {"model": "fake", "db": self.path, "log": lambda r: None, "today": date(2026, 12, 21), "clock": lambda: datetime(2026, 12, 21, 14, 0, tzinfo=KST),
                    "patient": web.SAMPLE_PATIENT, "escalations": [], "approve": lambda h, r: False}
        with mock.patch.object(web, "make_ctx", lambda approve: (self.ctx, "x.jsonl")), mock.patch.object(web.anthropic, "Anthropic"):
            self.s = web.Session()
        from mvp import users
        consent = {"terms": True, "privacy": True, "health": True}
        self.me, self.other = member(self.path, "가"), member(self.path, "나")
        self.s.user_id = self.ctx["user_id"] = self.me

    def test_only_logged_in_members_events(self):
        from mvp import db
        db.run(self.path, "INSERT INTO call_requests (id, hospital_id, payload, status, user_id) VALUES (1, 305, '{}', 'done', ?)", self.other)
        db.add_event(self.path, "C-1", "AI 전화 문의 C-1 가 끝났습니다", {"status": "done"})
        with self.assertRaises(Exception, msg="없는 예약의 이벤트는 FK 로 막힘"):
            db.add_event(self.path, "P-99", "없는 예약", {})
        with mock.patch.object(web, "run_turn", lambda c, m, ctx, show: show("text", "ok")):
            self.assertFalse(self.s.pump(), "다른 회원·주인 없는 이벤트는 띄우지 않음")
            self.s.user_id = None
            self.assertFalse(self.s.pump(), "로그아웃 상태에서는 아무것도 띄우지 않음")
            self.s.user_id = self.other
            self.assertTrue(self.s.pump(), "그 회원이 로그인하면 처리")

    def test_hospital_confirm_wakes_agent(self):
        from mvp import partner
        from mvp.agent_tools import execute
        out, err = execute("request_booking", {"hospital_id": 302, "procedure": "리쥬란", "date": "2026-12-23", "time": "14:00",
                                               "answers": {"skin_concern": "모공"}}, self.ctx)
        self.assertFalse(err, out)
        self.assertFalse(self.s.pump(), "병원이 처리하기 전에는 깨우지 않음")
        partner.hospital_act(self.path, 302, 1, "confirm")
        seen = []
        with mock.patch.object(web, "run_turn", lambda c, m, ctx, show: seen.append(m[-1]["content"]) or show("text", "확정됐어요")):
            self.s.busy = True
            self.assertFalse(self.s.pump(), "대화 중이면 미룸")
            self.s.busy = False
            self.assertTrue(self.s.pump())
            self.assertFalse(self.s.pump(), "한 번 처리한 이벤트는 다시 돌지 않음")
        self.assertTrue(seen[0].startswith("[상황]") and "\n[시스템 이벤트]" in seen[0] and "P-1" in seen[0] and "confirmed" in seen[0])
        self.assertEqual([e["kind"] for e in self.s.events], ["event", "text", "done"])

    def test_failed_turn_retries_once(self):
        from mvp import db
        db.run(self.path, "INSERT INTO call_requests (id, hospital_id, payload, status, user_id) VALUES (1, 305, '{}', 'done', ?)", self.me)
        db.add_event(self.path, "C-1", "AI 전화 문의 C-1 가 끝났습니다", {"status": "done"})
        calls = []
        def boom(c, m, ctx, show):
            calls.append(1)
            raise RuntimeError("x")
        with mock.patch.object(web, "run_turn", boom):
            self.assertTrue(self.s.pump())
            self.assertTrue(self.s.pump())
            self.assertFalse(self.s.pump(), "두 번 실패하면 그만둠")
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.s.messages, [], "실패한 턴은 대화에서 되돌림")


if __name__ == "__main__":
    unittest.main()


@needs_mysql
class Users(unittest.TestCase):
    """가입하면 회원이 DB 에 남고, 그 회원이 에이전트의 환자가 되며, 내 예약은 회원별로 나뉜다."""

    def setUp(self):
        self.path = fresh()
        ctx = {"model": "fake", "db": self.path, "log": lambda r: None, "patient": dict(web.SAMPLE_PATIENT), "escalations": [],
               "clock": lambda: datetime(2026, 12, 21, 14, 0, tzinfo=KST)}
        with mock.patch.object(web, "make_ctx", lambda approve: ({**ctx, "approve": approve}, "x.jsonl")), \
                mock.patch.object(web.anthropic, "Anthropic"):
            self.s = web.Session()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(self.s))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def post(self, path, body):
        req = urllib.request.Request(self.url + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req).read())

    def status(self, path, body):
        try:
            self.post(path, body)
        except urllib.error.HTTPError as e:
            e.close()
            return e.code
        return 200

    def test_signup_login_and_my_bookings(self):
        from mvp import partner, users
        ok = {"terms": True, "privacy": True, "health": True}
        rina = {**web.SAMPLE_PATIENT, "name": "리나", "nationality": "일본"}
        self.assertEqual(self.status("/api/chat", {"text": "안녕"}), 401, "가입 전에는 대화 불가")
        pw = "test-password-1"
        self.assertEqual(self.status("/api/signup", {"patient": rina, "consents": {**ok, "health": False}, "password": pw}), 400, "필수 동의 없으면 가입 불가")
        self.assertEqual(self.status("/api/signup", {"patient": rina, "consents": ok, "password": "short"}), 400, "짧은 비밀번호 불가")
        uid = self.post("/api/signup", {"patient": rina, "consents": ok, "password": pw})["user"]["id"]
        self.assertEqual(self.status("/api/signup", {"patient": rina, "consents": ok, "password": pw}), 400, "같은 이메일로 두 번 가입 불가")
        self.assertEqual(self.s.ctx["patient"]["name"], "리나")
        self.assertFalse(users.consents(self.path, uid)["marketing"])
        self.assertTrue(users.consents(self.path, uid)["health"])
        self.post("/api/patient", {"patient": {**rina, "stay_area": "명동"}})
        self.assertEqual(users.get(self.path, uid)["stay_area"], "명동", "프로필 수정이 회원 정보에 저장됨")
        h = {"id": 302, "name": "B피부과"}
        with mock.patch.object(partner, "available", lambda *a: ["15:00"]):
            partner.create_booking(self.path, h, "리쥬란", "2026-12-23", "15:00", {}, False, rina, uid)
            partner.create_booking(self.path, h, "보톡스", "2026-12-24", "15:00", {}, False, web.SAMPLE_PATIENT, member(self.path, "남"))
        mine = json.loads(urllib.request.urlopen(self.url + "/api/bookings").read())
        self.assertEqual([b["procedure"] for b in mine["bookings"]], ["리쥬란"], "다른 회원의 예약은 안 보임")
        other = self.post("/api/signup", {"patient": {**web.SAMPLE_PATIENT, "email": "other@example.com"}, "consents": ok, "password": pw})["user"]["id"]
        self.assertEqual(self.s.ctx["user_id"], other)
        self.post("/api/login", {"email": rina["email"].upper(), "password": pw})
        self.assertEqual(self.s.ctx["patient"]["stay_area"], "명동")
        self.assertEqual(self.status("/api/login", {"email": rina["email"], "password": "wrong-password"}), 401)
        self.assertEqual(self.status("/api/login", {"user_id": uid}), 401, "회원 번호만으로는 로그인 불가")
        self.post("/api/logout", {})
        self.assertIsNone(self.s.user_id)

    def test_simulated_hospital_sms(self):
        from mvp import db, sms
        ok = {"terms": True, "privacy": True, "health": True}
        uid = self.post("/api/signup", {"patient": web.SAMPLE_PATIENT, "consents": ok, "password": "test-password-1"})["user"]["id"]
        db.run(self.path, "INSERT INTO call_requests (id, hospital_id, payload, status, user_id) VALUES (1, 305, '{}', 'done', ?)", uid)
        sim = {"ref": "C-1", "content": "예약금 안내드립니다"}
        self.assertEqual(self.status("/api/sim/hospital-sms", sim), 400, "병원에 보낸 문자가 없으면 흉내 불가")
        sms.send(self.path, "C-1", {"id": 305, "phone": "02-0000-0000"}, "안내 부탁드립니다")
        self.assertEqual(self.post("/api/sim/hospital-sms", sim)["ref"], "C-1")
        self.assertEqual(db.next_event(self.path, uid, 2)["ref"], "C-1", "로그인한 회원의 알림으로 뜸")
