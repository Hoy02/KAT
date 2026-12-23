"""공공데이터 검증. 실제 웹·Claude API 는 쓰지 않는다."""

import json
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from mvp import browser, db, details, homepage, hospitals, verify
from mvp.agent_data import SAMPLE_PATIENT
from mvp.agent_tools import execute
from mvp.schedule import KST
from tests.mysqldb import fresh, member, needs_mysql
from tests.test_registry import read, row

ADDR = "서울특별시 강남구 논현로 868, 구정빌딩 2층 (신사동)"
H = {"id": 1, "name": "가나피부과의원", "address": ADDR, "phone": "02-111-2222", "homepage": "http://gana.example"}


def by(found):
    return {f["field"]: (f["status"], f["found"]) for f in found}


class Compare(unittest.TestCase):
    def test_numbers(self):
        got = verify.numbers("TEL 02) 111-2222 FAX 02-111-3333\n상담 010-1234-5678\n사업자 653-11-03132\n1544-0377 / 0507-1234-5678")
        self.assertEqual(set(got), {"02-111-2222", "1544-0377"}, "팩스·휴대폰·사업자번호·안심번호는 대표 전화가 아니다")

    def test_confirmed_and_corrected(self):
        page = "가나피부과 서울 강남구 논현로 868 구정빌딩 2층\n대표전화 02-111-2222"
        self.assertEqual(by(verify.compare(H, page)), {"address": ("confirmed", ""), "phone": ("confirmed", "")})
        self.assertEqual(by(verify.compare(H, page.replace("2222", "9999")))["phone"], ("corrected", "02-111-9999"))
        self.assertEqual(by(verify.compare({**H, "phone": ""}, page))["phone"], ("corrected", "02-111-2222"), "비어 있던 번호를 채운다")

    def test_unsure_is_not_changed(self):
        two = "가나피부과 논현로 868 2층\n강남점 02-111-7777\n명동점 02-111-8888"
        self.assertEqual(by(verify.compare(H, two))["phone"][0], "conflict", "번호가 여럿이면 고르지 않는다")
        moved = by(verify.compare(H, "가나피부과 서울 강남구 압구정로 50 3층\nTEL 02-111-2222"))["address"]
        self.assertEqual(moved[0], "conflict")
        self.assertIn("압구정로 50", moved[1])
        self.assertEqual(by(verify.compare(H, "가나피부과 논현로 868 구정빌딩 5층\n02-111-2222"))["address"][0], "conflict", "같은 건물 다른 층")


@needs_mysql
class Flow(unittest.TestCase):
    def setUp(self):
        from mvp import registry
        self.db, self.now = fresh(), datetime(2026, 12, 23, 11, 0, tzinfo=KST)
        registry.apply(self.db, read(row("k1", "가나피부과의원", ADDR.replace("868", "900"), home="http://gana.example"), row("k2", "다라의원", home="http://dara.example")), date(2026, 12, 14))
        self.hid = db.one(self.db, "SELECT id FROM hospitals WHERE ykiho = 'k1'")["id"]
        self.ctx = {"db": self.db, "today": self.now.date(), "clock": lambda: self.now, "patient": SAMPLE_PATIENT, "client": None, "model": "m", "log": lambda r: None}
        self.site = {"same": True, "text": "가나피부과 논현로 900 2층\n대표전화 02-555-6666", "proof": "http://gana.example", "matched": ["address", "name"], "error": ""}

    def tool(self, tool_name, /, **inp):
        out, err = execute(tool_name, inp, self.ctx)
        self.assertFalse(err, out)
        return json.loads(out)

    def go(self, **site):
        with mock.patch.object(homepage, "read_site", return_value={**self.site, **site}):
            verify.run(self.db, hospitals.get(self.db, self.hid), self.now)
        return hospitals.get(self.db, self.hid)

    def test_corrects_and_remembers(self):
        h = self.go()
        self.assertEqual((h["phone"], h["home_ok"]), ("02-555-6666", True))
        r = verify.latest(self.db, self.hid)[self.hid]["phone"]
        self.assertEqual((r["status"], r["listed_value"], r["evidence"]), ("corrected", "02-111-2222", "대표전화 02-555-6666"), "고치기 전 값과 근거를 남긴다")
        self.go()
        self.assertEqual(verify.latest(self.db, self.hid)[self.hid]["phone"]["status"], "confirmed")
        self.assertEqual(db.one(self.db, "SELECT COUNT(*) AS n FROM hospital_checks WHERE field = 'phone'")["n"], 2, "기록은 쌓인다")
        self.assertEqual(verify.treatments("울쎄라 · Thermage FLX · 피코토닝"), ["울쎄라", "써마지", "레이저 토닝", "피코 레이저"])
        self.assertIn("전화번호", self.tool("search_hospitals", name="가나피부과의원")["hospitals"][0]["verified"])

    def test_new_file_does_not_undo_correction(self):
        from mvp import registry
        self.go()
        registry.apply(self.db, read(row("k1", "가나피부과의원", ADDR.replace("868", "900"), home="http://gana.example")), date(2027, 1, 14))
        self.assertEqual(hospitals.get(self.db, self.hid)["phone"], "02-555-6666")

    def test_unreachable_judges_nothing(self):
        h = self.go(same=False, error="HTTP 500")
        self.assertEqual((h["phone"], h["home_ok"], set(verify.latest(self.db, self.hid)[self.hid])), ("02-111-2222", False, {"homepage"}))

    def test_samples_are_untouched(self):
        with mock.patch.object(homepage, "read_site", return_value=self.site):
            self.assertEqual(verify.run(self.db, hospitals.get(self.db, 304), self.now), [])
        self.assertEqual(hospitals.get(self.db, 304)["phone"], "02-0000-0000")

    def test_seen_clinics_are_verified_in_background(self):
        self.tool("search_hospitals", name="다라의원")
        with mock.patch.object(homepage, "read_site", return_value=self.site) as read_site:
            self.assertEqual(hospitals.get(self.db, verify.background(self.db, self.now))["name"], "다라의원")
            self.assertEqual(hospitals.get(self.db, verify.background(self.db, self.now))["name"], "가나피부과의원", "그다음은 나머지 병원")
            self.assertIsNone(verify.background(self.db, self.now), "한 번 확인하면 다시 하지 않는다")
            self.assertIsNotNone(verify.background(self.db, self.now + timedelta(days=31)), "오래되면 다시 확인")
            self.assertEqual(read_site.call_count, 3)

    def test_conflict_is_asked_and_answer_wins(self):
        self.go(text="가나피부과 논현로 900 2층\n강남 02-555-6666\n명동 02-555-7777")
        ask = next(m for m in details.view(self.db, hospitals.get(self.db, self.hid))["missing"] if m["field"] == "check_phone")
        self.assertIn("대표 전화번호", ask["ask"])
        self.ctx["user_id"] = uid = member(self.db)
        rid = db.run(self.db, "INSERT INTO call_requests (hospital_id, payload, status, user_id) VALUES (?, ?, 'sms', ?)", self.hid, '{"procedure": "리쥬란"}', uid).lastrowid
        db.run(self.db, "INSERT INTO hospital_messages (call_request_id, hospital_id, direction, phone, content, status) VALUES (?, ?, 'in', '021112222', '대표번호는 02-555-7777 입니다', 'received')", rid, self.hid)
        self.tool("record_hospital_fact", request_id=f"C-{rid}", field="check_phone", value="02-555-7777", quotes=["대표번호는 02-555-7777 입니다"])
        self.assertEqual(hospitals.get(self.db, self.hid)["phone"], "02-555-7777")
        self.assertNotIn("check_phone", [m["field"] for m in details.view(self.db, hospitals.get(self.db, self.hid))["missing"]])
        self.assertEqual(self.go(text="가나피부과 논현로 900 2층\n02-555-6666")["phone"], "02-555-7777", "병원이 직접 말한 번호를 홈페이지로 뒤집지 않는다")

    def test_specialists(self):
        h = hospitals.get(self.db, self.hid)
        verify.specialists(self.db, h, "김가 원장: 피부과 전문의\n이나 원장: 피부과전문의", "u", self.now)
        r = verify.latest(self.db, self.hid)[self.hid]["specialists"]
        self.assertEqual((r["status"], r["listed_value"], r["found_value"]), ("conflict", "1명", "홈페이지에 2명"))


if __name__ == "__main__":
    unittest.main()
