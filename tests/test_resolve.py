"""확인될 때까지 이어 가는 과제. 실제 웹·지도 API·Claude API·문자는 쓰지 않는다."""

import os
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from mvp import db, homepage, hospitals, places, registry, resolve, sms, verify
from mvp.schedule import KST
from tests.mysqldb import fresh, needs_mysql
from tests.test_registry import read, row

ADDR = "서울특별시 강남구 논현로 900, 2층 (신사동)"
MISS = {"same": False, "text": "", "proof": "", "matched": [], "error": "열리지 않음"}
ENV = {"SMS_MODE": "mock", "VERIFY_AI_DAILY": "0", "KAKAO_REST_KEY": "", "NAVER_API_KEY_ID": "", "NAVER_API_KEY": ""}


def site(text):
    return {"same": True, "text": text, "proof": "u", "matched": ["address", "name"], "error": ""}


class Pure(unittest.TestCase):
    H = {"name": "가나피부과의원", "address": ADDR, "area": "강남구 신사동", "phone": "02-111-2222"}

    def test_variants(self):
        self.assertIn("https://www.a.kr/x", resolve._variants("http://a.kr/x"))
        self.assertNotIn("http://a.kr/x", resolve._variants("http://a.kr/x"))
        self.assertIn("https://a.kr", resolve._variants("http://a.kr/x"), "안쪽 주소가 없어졌으면 첫 화면도 본다")

    def test_places_need_name_and_address(self):
        docs = {"documents": [{"place_name": "가나피부과", "road_address_name": "서울 강남구 논현로 90", "phone": "02-9"},
                              {"place_name": "다라의원", "road_address_name": "서울 강남구 논현로 900", "phone": "02-8"},
                              {"place_name": "가나피부과의원", "road_address_name": "서울 강남구 논현로 900", "phone": "02-111-2222", "place_url": "https://place.map.kakao.com/1"}]}
        with mock.patch.dict(os.environ, {"KAKAO_REST_KEY": "k"}), mock.patch.object(places, "_get", return_value=docs):
            self.assertEqual(places.listing(self.H)["phone"], "02-111-2222")


@needs_mysql
class Flow(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, ENV)
        p.start()
        self.addCleanup(p.stop)
        self.db, self.now = fresh(), datetime(2026, 12, 23, 11, 0, tzinfo=KST)

    def put(self, home="", tel="02-111-2222"):
        registry.apply(self.db, read(row("k1", "가나피부과의원", ADDR, tel, home)), date(2026, 12, 14))
        self.hid = db.one(self.db, "SELECT id FROM hospitals WHERE ykiho = 'k1'")["id"]

    def h(self):
        return hospitals.get(self.db, self.hid)

    def go(self, **kw):
        return resolve.advance(self.db, self.h(), self.now, **kw)

    def checks(self):
        return {f: r["status"] for f, r in verify.latest(self.db, self.hid).get(self.hid, {}).items()}

    def test_end_to_end_until_the_clinic_answers(self):
        """홈페이지 안 열림 → 주소를 바꿔도 안 됨 → 병원에 물음 → 승인 → 답장 → 저장 → 과제 끝"""
        self.put(home="http://gana.example")
        verify.want(self.db, [self.hid], self.now)
        with mock.patch.object(homepage, "read_site", return_value=MISS):
            self.assertEqual(self.go(), ("site", "ready"))
            self.assertEqual(self.go(), ("variants", "ready"), "실패해도 멈추지 않고 다음 방법으로")
            self.assertEqual(self.go(), ("ask", "approval"))
        self.assertEqual(sms.thread(self.db, "C-1"), [], "승인 전에는 아무것도 보내지 않는다")
        ask = resolve.asks(self.db)[0]
        self.assertTrue(ADDR in ask["content"] and "02-111-2222" in ask["content"])
        with mock.patch.object(sms, "_clock", return_value=self.now):
            self.assertEqual(resolve.send(self.db, [ask["id"]], self.now), [("가나피부과의원", "모의 발송")])
        self.assertEqual(self.go()[1], "reply")
        self.assertTrue(sms.receive(self.db, "02-111-2222", "네 맞습니다"))
        self.assertEqual((self.checks(), self.go()[1]), ({"homepage": "not_found", "address": "confirmed", "phone": "confirmed"}, "done"))

    def sent(self):
        self.put()
        verify.want(self.db, [self.hid], self.now)
        self.go()
        with mock.patch.object(sms, "_clock", return_value=self.now):
            resolve.send(self.db, [resolve.asks(self.db)[0]["id"]], self.now)

    def test_answer_with_correction(self):
        self.sent()
        sms.receive(self.db, "02-111-2222", "번호는 02-777-8888 이고 주소는 강남구 압구정로 50 3층입니다")
        h = self.h()
        self.assertEqual((h["phone"], h["address"], h["lat"]), ("02-777-8888", "강남구 압구정로 50 3층", None))
        registry.apply(self.db, read(row("k1", "가나피부과의원", ADDR)), date(2027, 1, 14))
        self.assertEqual((self.h()["phone"], self.h()["address"]), ("02-777-8888", "강남구 압구정로 50 3층"), "새 공공데이터가 병원의 답을 되돌리지 않는다")

    def test_unclear_and_refusal(self):
        self.sent()
        sms.receive(self.db, "02-111-2222", "네 근데 다음 달에 이전해요")
        self.assertEqual((self.go()[1], self.checks()), ("review", {}), "애매한 답은 짐작하지 않고 사람에게 넘긴다")
        sms.receive(self.db, "02-111-2222", "거부")
        self.assertTrue(self.h()["sms_opted_out"] and self.h()["opted_out"])
        self.assertNotIn(self.go()[1], ("ready", "approval"), "거부한 병원에는 다시 묻지 않는다")

    def test_paid_search_waits_for_budget(self):
        self.put()
        self.assertEqual(self.go(client=object()), ("search", "budget"))
        with mock.patch.dict(os.environ, {"VERIFY_AI_DAILY": "1"}), mock.patch.object(homepage, "research", return_value=None) as paid:
            self.assertEqual(self.go(client=object()), ("search", "ready"))
            self.assertEqual((paid.call_count, resolve.ai_left(self.db, self.now)), (1, 0), "하루 상한을 센다")
            self.assertEqual(self.go(client=object()), ("ask", "approval"), "검색으로도 안 되면 병원에 묻는다")

    def test_map_service_comes_before_paid_search(self):
        self.put()
        with mock.patch.dict(os.environ, {"NAVER_API_KEY_ID": "a", "NAVER_API_KEY": "b"}), mock.patch.object(places, "homepage", return_value="http://new.example"), \
                mock.patch.object(homepage, "read_site", return_value=site("가나피부과 논현로 900 2층\n대표전화 02-111-2222")):
            self.assertEqual(self.go(), ("places", "done"))
        self.assertEqual((self.h()["homepage"], self.h()["home_ok"]), ("http://new.example", True))

    def test_map_phone_differs(self):
        self.put()
        with mock.patch.dict(os.environ, {"KAKAO_REST_KEY": "a"}), mock.patch.object(places, "listing", return_value={"phone": "02-999-9999", "url": "https://place.map.kakao.com/1"}):
            self.assertEqual(self.go(), ("places", "ready"))
            self.assertEqual(self.checks(), {"address": "confirmed", "phone": "conflict"})
            self.assertEqual(verify.latest(self.db, self.hid)[self.hid]["phone"]["found_value"], "", "지도의 번호 자체는 저장하지 않는다")
            self.assertEqual(self.go(), ("ask", "approval"), "서로 다르면 병원에 묻는다")

    def test_no_reply_and_retry_later(self):
        self.sent()
        self.now += timedelta(days=4)
        self.assertEqual(self.go()[1], "budget", "답이 없으면 다른 방법으로")
        self.now += timedelta(days=60)
        self.assertEqual(resolve.plan(self.h(), {}, resolve.history(self.db, self.hid)[self.hid], self.now, 0, True), ("ask", "ready"), "때가 되면 다시 묻는다")


if __name__ == "__main__":
    unittest.main()
