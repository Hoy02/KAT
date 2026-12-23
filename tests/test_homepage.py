"""홈페이지 찾기. 실제 웹·Claude API 는 쓰지 않는다."""

import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest import mock

from mvp import db, details, homepage, hospitals, hours, progress
from mvp.agent import _Progress
from mvp.agent_data import SAMPLE_PATIENT
from mvp.agent_tools import execute
from mvp.schedule import KST
from tests.mysqldb import fresh, needs_mysql

SITE = "https://gana.example"
H = {"id": 1, "name": "가나피부과의원", "address": "서울특별시 강남구 논현로 868, 구정빌딩 2층 (신사동)", "phone": "02-0000-0000", "homepage": "", "partner": False}
FOOT = "가나피부과 서울 강남구 논현로 868 구정빌딩 2층 대표 홍길동"


class FakeViewer:
    def __init__(self, pages):
        self.pages, self.all_links = pages, []

    def view(self, url, part=None):
        return {"url": url, "final_url": url, "text": self.pages.get(url, ""), "links": [], "parts": 1, "hints": [], "shots": {1: "SU1H"}}

    def close(self):
        pass


class FakeClaude:
    def __init__(self, *turns, own=True):
        self.turns, self.sent = list(turns), []
        self.kind = homepage.JUDGE["input_schema"]["properties"]["kind"]["enum"][0 if own else 1]
        self.messages = NS(create=self._create)

    def _create(self, **kw):
        if kw["tools"] == [homepage.JUDGE]:
            return NS(stop_reason="tool_use", content=[NS(type="tool_use", id="j", name="judge", input={"kind": self.kind})])
        self.sent.append(json.dumps(kw["messages"], ensure_ascii=False, default=str))
        name, inp = self.turns.pop(0) if self.turns else ("save_homepage", {"url": "", "proof_url": "", "name_on_site": ""})
        return NS(stop_reason="tool_use", content=[NS(type="tool_use", id="t", name=name, input=inp)])


def save(url=SITE, proof=None):
    return "save_homepage", {"url": url, "proof_url": proof or url, "name_on_site": "가나피부과"}


OPEN = ("view_page", {"url": SITE})


class Match(unittest.TestCase):
    def test_address_number_is_exact(self):
        for text, ok in ((FOOT, True), ("논현로868\n2층", True), ("논현로 868-1 2층", False), ("논현로 8680", False), ("강남대로 868", False)):
            self.assertEqual(homepage.matches(H, text)["address"], ok, text)
        g = {**H, "address": "서울특별시 강남구 도산대로 119, 16층 (신사동)"}
        self.assertTrue(homepage.matches(g, "도산대로 119\n16층")["unit"], "공백을 지우면 11916층으로 붙는다")
        self.assertFalse(homepage.matches(g, "도산대로 119 6층")["unit"])

    def test_same_hospital(self):
        self.assertTrue(homepage.same_hospital(H, FOOT))
        self.assertFalse(homepage.same_hospital(H, "가나피부과 부산 해운대로 1"), "이름만 같은 다른 병원")
        self.assertFalse(homepage.same_hospital(H, "다라치과 논현로 868 구정빌딩 5층"), "같은 건물의 다른 병원")
        self.assertFalse(homepage.same_hospital(H, "가나피부과 02-0000-0000"), "가짜 전화번호는 근거가 아니다")
        masked = {**H, "name": "E피부과"}
        self.assertTrue(homepage.same_hospital(masked, FOOT))
        self.assertFalse(homepage.same_hospital(masked, "논현로 868 구정빌딩 5층"), "가린 이름이면 층까지 같아야 한다")


class Research(unittest.TestCase):
    def look(self, *turns, own=True, pages=None):
        self.c = FakeClaude(*turns, own=own)
        return homepage.research(self.c, "m", H, FakeViewer(pages or {SITE: FOOT}))

    def test_found(self):
        self.assertEqual(self.look(OPEN, save())["url"], SITE)

    def test_rejects(self):
        self.assertIsNone(self.look(save()), "열어 보지 않은 페이지")
        self.assertIn("열지 않은 페이지", self.c.sent[1])
        self.assertIsNone(self.look(OPEN, save(), own=False), "병원 목록 사이트")
        self.assertIsNone(self.look(OPEN, save(), pages={SITE: "가나피부과 부산 해운대로 1"}), "주소가 다름")
        blog = "https://blog.naver.com/gana"
        self.assertIsNone(self.look(("view_page", {"url": blog}), save(blog), pages={blog: FOOT}))

    def test_does_not_give_up_at_once(self):
        self.assertEqual(self.look(("save_homepage", {"url": "", "proof_url": "", "name_on_site": ""}), OPEN, save())["url"], SITE)


@needs_mysql
class Flow(unittest.TestCase):
    def setUp(self):
        self.db = fresh()
        self.now = datetime(2026, 12, 23, 11, 0, tzinfo=KST)
        db.run(self.db, "UPDATE hospitals SET homepage = '' WHERE id = 305")
        self.ctx = {"db": self.db, "today": self.now.date(), "clock": lambda: self.now, "patient": SAMPLE_PATIENT, "client": object(), "model": "m",
                    "log": lambda r: None}

    def test_found_homepage_feeds_other_research(self):
        found = {"url": SITE, "proof": SITE, "name": "가나피부과", "matched": ["address", "unit"]}
        way = [{"field": "parking", "value": "건물 뒤 주차장", "quote": "건물 뒤 주차장", "url": SITE}]
        week = [{"url": SITE, "quote": "평일 9:30~20:30", "days": {i: ("09:30", "20:30", None, None) for i in range(5)}, "open_holidays": False}]
        hours._mark_not_found(self.db, 305, self.now)
        with mock.patch.object(homepage, "research", return_value=found) as f, mock.patch.object(details, "research", return_value=(way, {})) as d, \
                mock.patch.object(hours, "research", return_value=week) as w:
            r = json.loads(execute("get_hospital_details", {"hospital_id": 305}, self.ctx)[0])
            self.assertEqual((r["homepage"], r["facts"][0]["value"]), (SITE, "건물 뒤 주차장"))
            self.assertEqual((d.call_args[0][2]["homepage"], w.call_args[0][2]["homepage"]), (SITE, SITE), "찾은 홈페이지에서 이어서 조사")
            self.assertIn("09:30~20:30", r["hours"], "샘플 진료시간을 실제 값으로 바꾼다")
            self.assertNotIn(SAMPLE_PATIENT["name"], str(f.call_args) + str(d.call_args) + str(w.call_args))
            execute("get_hospital_details", {"hospital_id": 305}, self.ctx)
            self.assertEqual((f.call_count, d.call_count, w.call_count), (1, 1, 1), "다음에는 저장된 것을 쓴다")
        self.assertIn("가나피부과", details.rows(self.db, 305)["_home"]["evidence"], "상세 정보를 저장해도 홈페이지 근거는 남는다")

    def test_log_shows_saved_homepage(self):
        seen = []
        steps = _Progress(lambda k, s: seen.append((k, s)), "ko")
        with progress.listen(steps), mock.patch.object(homepage, "research", side_effect=lambda *a: progress.step("open", page="", url=SITE) or
                                                       {"url": SITE, "proof": SITE, "name": "가나", "matched": []}):
            homepage.ensure(self.db, hospitals.get(self.db, 305), object(), "m", self.now)
        self.assertEqual(seen[0][0], "lead")
        self.assertIn("병원 홈페이지 찾음", seen[-1][1], "연 페이지와 주소가 같아도 찾았다는 줄은 보인다")

    def test_not_found_waits_and_keeps_existing(self):
        h = hospitals.get(self.db, 305)
        with mock.patch.object(homepage, "research", return_value=None) as f, mock.patch.object(hours, "research", return_value=[]):
            r = json.loads(execute("get_hospital_details", {"hospital_id": 305}, self.ctx)[0])
            self.assertIn("공식 홈페이지를 찾지 못해", r["message"])
            self.assertIn("샘플 값", r["message"], "확인 못 한 진료시간을 사실처럼 말하지 않게")
            homepage.ensure(self.db, h, object(), "m", self.now)
            self.assertEqual(f.call_count, 1, "못 찾았으면 바로 다시 찾지 않는다")
            homepage.ensure(self.db, h, object(), "m", self.now + timedelta(days=8))
            self.assertEqual(f.call_count, 2)
            homepage.ensure(self.db, hospitals.get(self.db, 306), object(), "m", self.now, force=True)
            self.assertEqual(f.call_count, 2, "이미 있는 홈페이지는 바꾸지 않는다")


if __name__ == "__main__":
    unittest.main()
