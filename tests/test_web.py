"""웹 콘솔: 실제 Claude 없이 채팅 → 승인 카드 → 승인 → 턴 종료 흐름을 HTTP 로 확인."""

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from mvp import assistant, db, partner, sms, users, web
from mvp.agent_tools import execute
from mvp.worker import KST
from tests.mysqldb import PASSWORD, fresh, member, needs_mysql


def fake_turn(client, messages, ctx, show):
    show("call", 'place_inquiry_call {"hospital_id": 303}')
    ok = ctx["approve"]({"name": "C피부과", "phone": "010-0000-0000"},
                        {"procedure": "리쥬란", "purpose": "상담 예약", "slots": [{"date": "2026-12-23", "from": "14:00", "to": "17:00"}]})
    show("result", json.dumps({"approved": ok}))
    show("text", "승인됨" if ok else "거절됨")


class Client:
    """쿠키를 가진 브라우저 하나."""

    def __init__(self, url):
        self.url, self.cookie = url, ""

    def call(self, path, body=None):
        req = urllib.request.Request(self.url + path, None if body is None else json.dumps(body).encode(), {"Cookie": self.cookie}, method="GET" if body is None else "POST")
        try:
            with urllib.request.urlopen(req) as r:
                if c := r.headers.get("Set-Cookie"):
                    self.cookie = c.split(";")[0]
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def ok(self, path, body=None):
        code, d = self.call(path, body)
        assert code == 200, (path, code, d)
        return d

    def wait_for(self, kind, n=1):
        for _ in range(100):
            d = self.ok("/api/events?since=0")
            if sum(e["kind"] == kind for e in d["events"]) >= n and (kind != "done" or not d["busy"]):
                return d
            time.sleep(0.05)
        raise AssertionError(f"{kind} 이벤트가 오지 않음")

    def texts(self):
        return [e["text"] for e in self.ok("/api/events?since=0")["events"] if e["kind"] in ("user", "text")]


@needs_mysql
class Base(unittest.TestCase):
    def setUp(self):
        self.path = fresh()
        logs = tempfile.TemporaryDirectory()
        self.addCleanup(logs.cleanup)
        p = mock.patch.object(web, "LOGS", Path(logs.name))
        p.start()
        self.addCleanup(p.stop)
        self.now = datetime(2026, 12, 21, 14, 0, tzinfo=KST)
        self.boot()

    def boot(self):
        """서버를 (다시) 켠다."""
        ctx = {"model": "fake", "db": self.path, "log": lambda r: None, "today": self.now.date(), "clock": lambda: self.now, "patient": dict(web.SAMPLE_PATIENT), "escalations": []}
        with mock.patch.object(web, "make_ctx", lambda approve: (ctx, "x.jsonl")), mock.patch.object(web.anthropic, "Anthropic"):
            self.hub = web.Hub()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(self.hub))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def login(self, name, email):
        uid = member(self.path, name, email)
        c = Client(self.url)
        c.ok("/api/login", {"email": email, "password": PASSWORD})
        return c, uid


def echo(client, messages, ctx, show):
    messages.append({"role": "assistant", "content": "ok"})
    show("text", f"{ctx['patient']['name']}님께 답")


class WebFlow(Base):
    def test_chat_approve_done(self):
        c, _ = self.login("가", "a@example.com")
        with mock.patch.object(web, "run_turn", fake_turn):
            c.ok("/api/chat", {"text": "C피부과에 물어봐 줘"})
            self.assertTrue(c.wait_for("approve")["busy"])
            self.assertEqual(c.call("/api/chat", {"text": "또"})[0], 409, "답하는 중에는 새 메시지를 받지 않음")
            c.ok("/api/approve", {"yes": True})
            d = c.wait_for("done")
        self.assertEqual([e["kind"] for e in d["events"]], ["user", "call", "approve", "approved", "result", "text", "done"])
        self.assertEqual(d["events"][5]["text"], "승인됨")

    def test_patient_update(self):
        c, uid = self.login("가", "a@example.com")
        p = {**web.SAMPLE_PATIENT, "name": "리나", "nationality": "일본", "stay_from": "2026-12-25", "stay_to": "2026-12-28"}
        self.assertEqual(c.ok("/api/patient", {"patient": p})["patient"]["name"], "리나")
        for bad in ({**p, "name": " "}, {**p, "stay_to": "2026-12-01"}, {**p, "stay_from": "12/25"}, {**p, "email": 3}):
            self.assertEqual(c.call("/api/patient", {"patient": bad})[0], 400)
        self.assertEqual(self.hub.of(uid).ctx["patient"]["name"], "리나", "잘못된 값은 반영하지 않음")


class Personal(Base):
    """회원마다 대화·승인·기억이 따로 있고, 서버를 껐다 켜도 남는다."""

    def test_two_members_never_mix(self):
        a, ua = self.login("가", "a@example.com")
        b, ub = self.login("나", "b@example.com")
        with mock.patch.object(web, "run_turn", echo):
            a.ok("/api/chat", {"text": "가의 비밀 이야기"})
            b.ok("/api/chat", {"text": "나의 다른 이야기"})
            a.wait_for("done"), b.wait_for("done")
        self.assertEqual((a.texts(), b.texts()), (["가의 비밀 이야기", "가님께 답"], ["나의 다른 이야기", "나님께 답"]))
        cid = a.ok("/api/me")["conversations"][0]["id"]
        self.assertEqual([b.call(p, {"id": cid})[0] for p in ("/api/conversations/open", "/api/conversations/delete")], [404, 404], "번호를 알아도 남의 대화는 열거나 지울 수 없다")
        m = assistant.remember(self.path, ua, "preference", "문자 문의를 선호함")
        self.assertEqual((b.ok("/api/me")["memories"], b.call("/api/memories/delete", {"id": m["id"]})[0]), ([], 404))
        self.assertEqual(assistant.search(self.path, ub, "비밀"), [], "남의 대화는 검색되지 않는다")
        self.assertEqual(assistant.events(self.path, ub, cid), [])

    def test_approval_goes_to_its_owner(self):
        a, _ = self.login("가", "a@example.com")
        b, _ = self.login("나", "b@example.com")
        with mock.patch.object(web, "run_turn", fake_turn):
            a.ok("/api/chat", {"text": "전화해 줘"})
            a.wait_for("approve")
            b.ok("/api/approve", {"yes": True})
            time.sleep(0.2)
            self.assertTrue(a.ok("/api/events?since=0")["busy"], "다른 회원이 눌러도 승인되지 않는다")
            a.ok("/api/approve", {"yes": False})
            self.assertEqual(a.wait_for("done")["events"][-2]["text"], "거절됨")

    def test_survives_restart(self):
        a, uid = self.login("가", "a@example.com")
        with mock.patch.object(web, "run_turn", echo):
            a.ok("/api/chat", {"text": "리쥬란 알아보는 중이야"})
            a.wait_for("done")
        self.boot()
        a.url = self.url
        self.assertEqual(a.texts(), ["리쥬란 알아보는 중이야", "가님께 답"], "다시 로그인하지 않아도 이어진다")
        seen = []
        with mock.patch.object(web, "run_turn", lambda c, m, ctx, show: seen.extend(m) or echo(c, m, ctx, show)):
            a.ok("/api/chat", {"text": "그거 얼마야?"})
            a.wait_for("done", 2)
        self.assertEqual([m["role"] for m in seen], ["user", "assistant", "user"], "비서도 지난 말을 이어받는다")
        self.assertIn("리쥬란", seen[0]["content"])

    def test_interrupted_approval_is_closed(self):
        a, uid = self.login("가", "a@example.com")
        s = self.hub.of(uid)
        s.emit("user", "문자 보내 줘"), s.emit("approve", hospital="가", phone="1", sms="안녕하세요")
        self.boot()
        self.assertEqual([e["kind"] for e in self.hub.of(uid).events], ["user", "approve", "declined", "done"])

    def test_stored_encrypted_and_plain_log_has_no_words(self):
        a, uid = self.login("가", "a@example.com")
        with mock.patch.object(web, "run_turn", echo):
            a.ok("/api/chat", {"text": "알레르기가 있어요"})
            a.wait_for("done")
        raw = b"".join(bytes(r["body"]) for r in db.rows(self.path, "SELECT body FROM chat_events"))
        self.assertNotIn("알레르기".encode(), raw)
        self.hub.of(uid).log({"tool": "remember", "input": {"content": "땅콩"}, "output": {}, "is_error": False})
        wrote = (web.LOGS / f"{uid}.jsonl").read_text(encoding="utf-8")
        self.assertTrue("알레르기" not in wrote and "땅콩" not in wrote and "remember" in wrote)

    def test_new_open_delete_conversations(self):
        a, uid = self.login("가", "a@example.com")
        with mock.patch.object(web, "run_turn", echo):
            a.ok("/api/chat", {"text": "첫 대화"}), a.wait_for("done")
            a.ok("/api/reset", {})
            self.assertEqual(a.texts(), [])
            a.ok("/api/chat", {"text": "둘째 대화"}), a.wait_for("done")
        first = next(c for c in a.ok("/api/me")["conversations"] if c["title"] == "첫 대화")
        a.ok("/api/conversations/open", {"id": first["id"]})
        self.assertEqual(a.texts()[0], "첫 대화")
        self.assertEqual(assistant.search(self.path, uid, "둘째", first["id"])[0]["text"], "둘째 대화")
        a.ok("/api/conversations/delete", {"id": first["id"]})
        self.assertEqual((a.texts(), [c["title"] for c in a.ok("/api/me")["conversations"]]), ([], ["둘째 대화"]))

    def test_memory_tools_and_briefing(self):
        a, uid = self.login("가", "a@example.com")
        ctx = self.hub.of(uid).ctx
        self.assertFalse(execute("remember", {"kind": "preference", "content": "전화보다 문자를 선호함"}, ctx)[1])
        self.assertTrue(execute("remember", {"kind": "health", "content": "땅콩 알레르기"}, ctx)[1], "건강 정보는 물어보고 나서")
        self.assertFalse(execute("remember", {"kind": "health", "content": "땅콩 알레르기", "user_agreed": True}, ctx)[1])
        self.assertTrue(execute("remember", {"kind": "plan", "content": "카드번호 1234-5678-1234-5678"}, ctx)[1])
        self.assertTrue(execute("remember", {"kind": "plan", "content": "x y"}, {**ctx, "user_id": None})[1], "로그인하지 않으면 기억하지 않는다")
        seen = []
        with mock.patch.object(web, "run_turn", lambda c, m, x, show: seen.append(m[-1]["content"]) or echo(c, m, x, show)):
            a.ok("/api/chat", {"text": "안녕"}), a.wait_for("done")
            a.ok("/api/chat", {"text": "또 안녕"}), a.wait_for("done", 2)
        self.assertTrue("문자를 선호함" in seen[0] and "기억하는 것" not in seen[1], "바뀌지 않았으면 다시 보내지 않는다")
        a.ok("/api/memories/delete", {"all": True})
        self.assertEqual(a.ok("/api/me")["memories"], [])

    def test_old_chats_are_purged(self):
        from datetime import date
        from mvp import retention
        a, uid = self.login("가", "a@example.com")
        self.hub.of(uid).emit("user", "오래된 말")
        assistant.remember(self.path, uid, "preference", "문자를 선호함")
        db.run(self.path, "UPDATE conversations SET updated_at = '2026-01-01'")
        self.assertEqual(retention.purge(self.path, date(2026, 12, 23))["conversations"], 1)
        self.assertEqual((db.one(self.path, "SELECT COUNT(*) AS n FROM chat_events")["n"], len(assistant.memories(self.path, uid))), (0, 1))


class Proactive(Base):
    """병원이 예약을 확정하면 환자가 말하지 않아도 에이전트 턴이 돈다."""

    def setUp(self):
        super().setUp()
        self.me, self.other = member(self.path, "가"), member(self.path, "나")
        self.s = self.hub.of(self.me)

    def test_only_own_events(self):
        db.run(self.path, "INSERT INTO call_requests (id, hospital_id, payload, status, user_id) VALUES (1, 305, '{}', 'done', ?)", self.other)
        db.add_event(self.path, "C-1", "AI 전화 문의 C-1 가 끝났습니다", {"status": "done"})
        with self.assertRaises(Exception, msg="없는 예약의 이벤트는 FK 로 막힘"):
            db.add_event(self.path, "P-99", "없는 예약", {})
        with mock.patch.object(web, "run_turn", echo):
            self.assertFalse(self.s.pump(), "다른 회원의 이벤트는 띄우지 않음")
            self.assertEqual(self.hub.online(), [], "화면을 켜 두지 않은 회원에게는 먼저 말을 걸지 않는다")
            self.assertTrue(self.hub.of(self.other).pump())

    def test_hospital_confirm_wakes_agent(self):
        out, err = execute("request_booking", {"hospital_id": 302, "procedure": "리쥬란", "date": "2026-12-23", "time": "14:00",
                                               "answers": {"skin_concern": "모공"}}, {**self.s.ctx, "today": self.now.date()})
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
        db.run(self.path, "INSERT INTO call_requests (id, hospital_id, payload, status, user_id) VALUES (1, 305, '{}', 'done', ?)", self.me)
        db.add_event(self.path, "C-1", "AI 전화 문의 C-1 가 끝났습니다", {"status": "done"})
        with mock.patch.object(web, "run_turn", side_effect=RuntimeError("x")) as turn:
            self.assertTrue(self.s.pump())
            self.assertTrue(self.s.pump())
            self.assertFalse(self.s.pump(), "두 번 실패하면 그만둠")
        self.assertEqual(turn.call_count, 2)
        self.assertEqual(self.s.messages, [], "실패한 턴은 대화에서 되돌림")


class Users(Base):
    """가입하면 회원이 DB 에 남고, 내 예약은 회원별로 나뉜다."""

    def test_signup_login_and_my_bookings(self):
        ok = {"terms": True, "privacy": True, "health": True}
        rina, pw = {**web.SAMPLE_PATIENT, "name": "리나", "nationality": "일본"}, "test-password-1"
        c = Client(self.url)
        self.assertEqual(c.call("/api/chat", {"text": "안녕"})[0], 401, "가입 전에는 대화 불가")
        self.assertEqual(c.call("/api/signup", {"patient": rina, "consents": {**ok, "health": False}, "password": pw})[0], 400, "필수 동의 없으면 가입 불가")
        self.assertEqual(c.call("/api/signup", {"patient": rina, "consents": ok, "password": "short"})[0], 400, "짧은 비밀번호 불가")
        uid = c.ok("/api/signup", {"patient": rina, "consents": ok, "password": pw})["user"]["id"]
        self.assertEqual(Client(self.url).call("/api/signup", {"patient": rina, "consents": ok, "password": pw})[0], 400, "같은 이메일로 두 번 가입 불가")
        self.assertEqual(c.ok("/api/state")["user"], {"id": uid, "name": "리나", "returning": False})
        self.assertEqual((users.consents(self.path, uid)["marketing"], users.consents(self.path, uid)["health"]), (False, True))
        c.ok("/api/patient", {"patient": {**rina, "stay_area": "명동"}})
        self.assertEqual(users.get(self.path, uid)["stay_area"], "명동", "프로필 수정이 회원 정보에 저장됨")
        h = {"id": 302, "name": "B피부과"}
        with mock.patch.object(partner, "available", lambda *a: ["15:00"]):
            partner.create_booking(self.path, h, "리쥬란", "2026-12-23", "15:00", {}, False, rina, uid)
            partner.create_booking(self.path, h, "보톡스", "2026-12-24", "15:00", {}, False, web.SAMPLE_PATIENT, member(self.path, "남"))
        self.assertEqual([b["procedure"] for b in c.ok("/api/bookings")["bookings"]], ["리쥬란"], "다른 회원의 예약은 안 보임")
        two = Client(self.url)
        two.ok("/api/login", {"email": rina["email"].upper(), "password": pw})
        self.assertEqual(two.ok("/api/state")["patient"]["stay_area"], "명동")
        self.assertEqual(two.call("/api/login", {"email": rina["email"], "password": "wrong-password"})[0], 401)
        self.assertEqual(two.call("/api/login", {"user_id": uid})[0], 401, "회원 번호만으로는 로그인 불가")
        old = c.cookie
        c.ok("/api/logout", {})
        c.cookie = old
        self.assertEqual((c.ok("/api/state")["user"], c.call("/api/me")[0]), (None, 401), "로그아웃한 쿠키는 다시 쓸 수 없다")
        self.assertEqual(two.call("/api/me")[0], 200, "다른 기기의 로그인은 그대로")

    def test_simulated_hospital_sms(self):
        c, uid = self.login("가", "a@example.com")
        db.run(self.path, "INSERT INTO call_requests (id, hospital_id, payload, status, user_id) VALUES (1, 305, '{}', 'done', ?)", uid)
        sim = {"ref": "C-1", "content": "예약금 안내드립니다"}
        self.assertEqual(c.call("/api/sim/hospital-sms", sim)[0], 400, "병원에 보낸 문자가 없으면 흉내 불가")
        sms.send(self.path, "C-1", {"id": 305, "phone": "02-0000-0000"}, "안내 부탁드립니다")
        self.assertEqual(c.ok("/api/sim/hospital-sms", sim)["ref"], "C-1")
        self.assertEqual(db.next_event(self.path, uid, 2)["ref"], "C-1", "그 회원의 알림으로 뜸")


if __name__ == "__main__":
    unittest.main()
