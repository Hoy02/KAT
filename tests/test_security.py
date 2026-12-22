"""6단계 보안: 암호화, 비밀번호, 로그인 잠금, 관리자 세션, 감사 기록, 보관 기간 파기."""
import json
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date
from http.server import ThreadingHTTPServer
from unittest import mock

from mvp import auth, crypto, db, partner, retention, web
from tests.mysqldb import PASSWORD, fresh, member, needs_mysql


class Crypto(unittest.TestCase):
    def test_seal_roundtrip_and_tamper(self):
        box = crypto.seal("임신 중")
        self.assertTrue(box.startswith(b"v1") and "임신".encode() not in box)
        self.assertEqual(crypto.unseal(box), "임신 중")
        with self.assertRaises(Exception):
            crypto.unseal(box[:-1] + bytes([box[-1] ^ 1]))

    def test_password(self):
        h = crypto.hash_password("correct horse")
        self.assertTrue(crypto.verify_password("correct horse", h))
        self.assertFalse(crypto.verify_password("wrong horse!", h))
        self.assertFalse(crypto.verify_password("correct horse", None))
        with self.assertRaises(ValueError):
            crypto.hash_password("short")


@needs_mysql
class Security(unittest.TestCase):
    def setUp(self):
        self.db = fresh()
        auth._fails.clear()
        auth._sessions.clear()

    def test_member_login_locks_after_failures(self):
        uid = member(self.db, email="lock@example.com")
        self.assertEqual(auth.login_member(self.db, "LOCK@example.com", PASSWORD)["id"], uid)
        for _ in range(auth.MAX_FAILS):
            with self.assertRaises(ValueError):
                auth.login_member(self.db, "lock@example.com", "wrong-password")
        with self.assertRaises(ValueError):  # 맞는 비밀번호도 잠금 동안은 거부
            auth.login_member(self.db, "lock@example.com", PASSWORD)
        acts = [r["action"] for r in db.rows(self.db, "SELECT action FROM audit_log WHERE actor_type = 'user'")]
        self.assertIn("login", acts)
        self.assertIn("login_failed", acts)

    def test_answers_stored_encrypted(self):
        h = __import__("mvp.hospitals", fromlist=["get"]).get(self.db, 301)
        b = partner.create_booking(self.db, h, "리쥬란", "2026-12-28", "14:00", {"임신 여부": "임신 중"}, True,
                                   {"name": "에밀리", "phone": "010-0000-0000"}, member(self.db))
        raw = db.one(self.db, "SELECT value FROM booking_answers")["value"]
        self.assertTrue(bytes(raw).startswith(b"v1"))
        self.assertNotIn("임신".encode(), bytes(raw))
        self.assertIn("임신 중", json.dumps(partner.admin_booking(self.db, partner._row(self.db, int(b["id"][2:]))), ensure_ascii=False))

    def test_retention_purge(self):
        db.run(self.db, "INSERT INTO call_requests (hospital_id, payload, status) VALUES (301, '{}', 'done')")
        rid = db.one(self.db, "SELECT MAX(id) AS id FROM call_requests")["id"]
        db.run(self.db, "INSERT INTO calls (call_request_id, kat_request_id, phone, prompt, transcript, started_at, retain_until) "
                        "VALUES (?, 'k1', '02-0000-0000', '지시문', '[]', '2026-01-01 00:00:00', '2026-03-01')", rid)
        self.assertEqual(retention.purge(self.db, date(2026, 2, 28))["calls"], 0)
        self.assertEqual(retention.purge(self.db, date(2026, 3, 2))["calls"], 1)
        c = db.one(self.db, "SELECT transcript, prompt FROM calls")
        self.assertIsNone(c["transcript"])
        self.assertEqual(retention.purge(self.db, date(2026, 3, 2))["calls"], 0, "두 번 파기하지 않음")


@needs_mysql
class AdminHttp(unittest.TestCase):
    def setUp(self):
        self.db = fresh()
        auth._fails.clear()
        auth._sessions.clear()
        auth.create_staff(self.db, 302, "staff@example.com", PASSWORD)
        ctx = {"model": "fake", "db": self.db, "log": lambda r: None, "patient": dict(web.SAMPLE_PATIENT), "escalations": []}
        with mock.patch.object(web, "make_ctx", lambda approve: ({**ctx, "approve": approve}, "x.jsonl")), \
                mock.patch.object(web.anthropic, "Anthropic"):
            self.s = web.Session()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(self.s))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def call(self, path, body=None, cookie=None):
        req = urllib.request.Request(self.url + path, json.dumps(body).encode() if body is not None else None,
                                     {"Content-Type": "application/json", **({"Cookie": cookie} if cookie else {})})
        try:
            r = urllib.request.urlopen(req)
            return r.status, json.loads(r.read()), r.headers.get("Set-Cookie")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read()), None

    def test_admin_requires_login_and_only_sees_own_hospital(self):
        self.assertEqual(self.call("/api/admin/hospitals")[0], 401)
        self.assertEqual(self.call("/api/admin/hospitals", cookie="admin=forged")[0], 401)
        self.assertEqual(self.call("/api/admin/login", {"email": "staff@example.com", "password": "nope-nope"})[0], 401)
        code, body, cookie = self.call("/api/admin/login", {"email": "staff@example.com", "password": PASSWORD})
        self.assertEqual((code, body["hospital_id"]), (200, 302))
        self.assertIn("HttpOnly", cookie)
        jar = cookie.split(";")[0]
        code, body, _ = self.call("/api/admin/hospitals", cookie=jar)
        self.assertEqual([h["id"] for h in body["hospitals"]], [302])
        self.assertEqual(self.call("/api/admin/301/inbox", cookie=jar)[0], 403)
        self.assertEqual(self.call("/api/admin/302/inbox", cookie=jar)[0], 200)
        self.assertTrue(db.one(self.db, "SELECT 1 AS x FROM audit_log WHERE actor_type = 'staff' AND action = 'view'"))
        self.call("/api/admin/logout", {}, cookie=jar)
        self.assertEqual(self.call("/api/admin/hospitals", cookie=jar)[0], 401)

    def test_signup_from_admin_page(self):
        code, body, _ = self.call("/api/admin/partners")
        self.assertEqual((code, [h["id"] for h in body["hospitals"]]), (200, [301, 302]), "가입 화면에는 파트너 병원만")
        new = {"hospital_id": 301, "email": "new@example.com", "password": PASSWORD, "password_confirm": PASSWORD}
        self.assertEqual(self.call("/api/admin/signup", {**new, "password_confirm": "different-1"})[0], 400)
        self.assertEqual(self.call("/api/admin/signup", {**new, "hospital_id": 303})[0], 400, "비파트너 병원은 불가")
        self.assertEqual(self.call("/api/admin/signup", {**new, "hospital_id": "301"})[0], 400)
        code, body, cookie = self.call("/api/admin/signup", new)
        self.assertEqual((code, body["hospital_id"]), (200, 301))
        jar = cookie.split(";")[0]
        self.assertEqual([h["id"] for h in self.call("/api/admin/hospitals", cookie=jar)[1]["hospitals"]], [301], "가입하면 바로 로그인")
        self.assertEqual(self.call("/api/admin/signup", new)[0], 400, "같은 이메일 두 번 불가")
        self.assertTrue(db.one(self.db, "SELECT 1 AS x FROM audit_log WHERE action = 'signup'"))


if __name__ == "__main__":
    unittest.main()
