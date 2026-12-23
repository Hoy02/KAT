"""홈페이지 가격 조사. 실제 웹·Claude API 는 쓰지 않는다."""

import json
import unittest
from datetime import date, datetime
from types import SimpleNamespace as NS

from mvp import db, prices, quotes, sms
from mvp.agent_data import SAMPLE_PATIENT
from mvp.agent_tools import execute
from mvp.prompt import build
from mvp.schedule import KST
from tests.mysqldb import fresh, member, needs_mysql

K = lambda *a: datetime(*a, tzinfo=KST)
HOME, EVENT = "https://clinic.example/", "https://clinic.example/event/1"
TEXT = ("시그니처 울쎄라\n이벤트 기한 : ~ 2026.12.31\n울쎄라 프라임 300샷\n[GIFT] 항산화 수액 + 통증 완화 수액\n2,600,000원\n1,320,000원\n시술선택\n"
        "울쎄라 프라임 200샷 + 온다 30KJ\n2,640,000원\n1,390,000원\n울쎄라 100샷 50만원~\n지난 이벤트 2025.07.31 까지\n울쎄라 600샷 200만원\n울쎄라 800샷 체험가 90만원")
Q300 = "울쎄라 프라임 300샷\n[GIFT] 항산화 수액 + 통증 완화 수액\n2,600,000원\n1,320,000원"


class FakeViewer:
    key = prices.KEY

    def __init__(self, text=TEXT):
        self.text, self.opened = text, []

    def view(self, url, part=None):
        self.opened.append(url)
        home = url.rstrip("/") == HOME.rstrip("/")
        return {"url": url, "final_url": url, "text": "가나의원" if home else self.text, "links": [("이벤트", EVENT)] if home else [],
                "parts": 2, "hints": [], "shots": {part or 1: "SU1H"}}


class FakeClaude:
    def __init__(self, *turns, again=None):
        self.turns, self.sent, self.again, self.rereads, self.notice = list(turns), [], again, 0, "none"
        self.messages = NS(create=self._create)

    def _create(self, **kw):
        if kw["tools"] == [prices.READ]:
            self.rereads += 1
            rows = self.again if self.again is not None else [{**{k: i[k] for k in ("name", "shots", "price", "until", "vat") if k in i}, "bundle": False, "starting_price": False, "conditional": False}
                                                              for i in self.last]
            return NS(stop_reason="tool_use", content=[NS(type="tool_use", id="r", name="read_prices", input={"items": rows, "vat_notice": self.notice})])
        self.sent.append({**kw, "messages": list(kw["messages"])})
        name, inp = self.turns.pop(0) if self.turns else ("save_prices", {"items": []})
        self.last = inp.get("items", [])
        return NS(stop_reason="tool_use", content=[NS(type="tool_use", id="t", name=name, input=inp)])


def item(quote=Q300, price=1320000, shots=300, name="울쎄라 프라임", url=EVENT, **kw):
    return {"url": url, "quote": quote, "name": name, "shots": shots, "price": price, **kw}


LOOK = [("view_page", {"url": HOME}), ("view_page", {"url": EVENT})]
SAVE = lambda *i: ("save_prices", {"items": list(i)})


class Research(unittest.TestCase):
    H = {"id": 1, "name": "가나의원", "address": "서울", "phone": "02-0000-0000", "homepage": HOME}

    def run_it(self, *turns, again=None, viewer=None):
        c = FakeClaude(*turns, again=again)
        return prices.research(c, "m", self.H, "울쎄라", date(2026, 12, 23), viewer or FakeViewer()), c

    def test_event_price(self):
        got, _ = self.run_it(*LOOK, SAVE(item(until="2026-12-31")))
        self.assertEqual([(g["variant"], g["shots"], g["price"], g["until"], g["vat"]) for g in got], [("울쎄라 프라임", 300, 1320000, "2026-12-31", None)])

    def test_rejects(self):
        for bad, why in ((item("울쎄라 프라임 200샷 + 온다 30KJ\n2,640,000원\n1,390,000원", 1390000, 200), "묶음 상품"),
                         (item("울쎄라 100샷 50만원~", 500000, 100, "울쎄라"), "시작 가격"),
                         (item("울쎄라 프라임 300샷 1,320,000원"), "중간을 뺀 문구"), (item(price=1200000), "없는 금액"), (item(shots=500), "없는 샷 수"),
                         (item(until="2025-07-31"), "끝난 이벤트"), (item(until="2027-01-31"), "페이지에 없는 기한"), (item(url="https://blog.example/1"), "다른 사이트"),
                         (item("울쎄라 800샷 체험가 90만원", 900000, 800, "울쎄라"), "조건부 가격")):
            self.assertEqual(self.run_it(*LOOK, SAVE(bad))[0], [], why)
        got, c = self.run_it(*LOOK, SAVE(item(price=1200000), item("울쎄라 600샷 200만원", 2000000, 600, "울쎄라")))
        self.assertEqual([g["shots"] for g in got], [600], "틀린 것은 버리고 맞는 것은 지킴")
        self.assertIn("1번", c.sent[-1]["messages"][-1]["content"][0]["content"])

    def test_image_needs_two_equal_reads(self):
        pic = item("울쎄라 300샷 99만원", 990000, name="울쎄라", image_part=1)
        got, c = self.run_it(*LOOK, SAVE(pic))
        self.assertEqual((got[0]["price"], got[0]["quote"][:5], c.rereads), (990000, "[이미지]", 1))
        for again in ([], [{"name": "울쎄라", "shots": 300, "price": 890000, "bundle": False, "starting_price": False}],
                      [{"name": "울쎄라", "shots": 300, "price": 990000, "bundle": True, "starting_price": False}]):
            self.assertEqual(self.run_it(*LOOK, SAVE(pic), again=again)[0], [])
        self.assertEqual(self.run_it(*LOOK, SAVE({**pic, "image_part": 7}))[0], [], "보지 않은 화면")

    def test_vat_notice_in_image(self):
        for notice, want in (("excluded", "excluded"), ("none", None), ("included", None)):
            c = FakeClaude(*LOOK, SAVE(item(vat="excluded", vat_quote="* VAT 별도", vat_image_part=1)))
            c.notice = notice
            got = prices.research(c, "m", self.H, "울쎄라", date(2026, 12, 23), FakeViewer())
            self.assertEqual([(g["price"], g["vat"]) for g in got], [(1320000, want)], notice)

    def test_branch_subdomain_only(self):
        site = prices._Site("clinic.example")
        self.assertEqual([h in site for h in ("clinic.example", "seoul.clinic.example", "evilclinic.example", "blog.example")], [True, True, False, False])

    def test_looks_at_event_page_before_giving_up(self):
        v = FakeViewer()
        _, c = self.run_it(SAVE(), ("view_page", {"url": HOME}), SAVE(), viewer=v)
        said = [m["content"][0]["content"] for s in c.sent for m in s["messages"][-1:] if isinstance(m["content"], list) and m["content"][0].get("is_error")]
        self.assertTrue(HOME in said[0] and EVENT in said[1], said)

    def test_variant(self):
        for name, want in (("울쎄라피 프라임", "울쎄라 프라임"), ("Ultherapy PRIME", "울쎄라 프라임"), ("울쎄라", ""), ("아이 울쎄라 프라임", "아이 울쎄라 프라임")):
            self.assertEqual(quotes.variant("울쎄라", name), want)


@needs_mysql
class Flow(unittest.TestCase):
    def setUp(self):
        self.db, self.now, self.asked, self.logs = fresh(), K(2026, 12, 23, 11, 0), [], []
        db.run(self.db, "UPDATE hospitals SET homepage = ? WHERE id = 305", HOME)
        self.ctx = {"db": self.db, "today": date(2026, 12, 23), "patient": SAMPLE_PATIENT, "log": self.logs.append, "escalations": [], "model": "m",
                    "approve": lambda h, r: self.asked.append(r) or True, "clock": lambda: self.now, "user_id": member(self.db)}
        self.viewer, self.real = FakeViewer(), prices.browser.Viewer
        prices.browser.Viewer = lambda **kw: NS(view=self.viewer.view, key=prices.KEY, close=lambda: None)

    def tearDown(self):
        prices.browser.Viewer = self.real

    def tool(self, tool_name, /, **inp):
        out, err = execute(tool_name, inp, self.ctx)
        return json.loads(out), err

    def web(self, *items):
        self.ctx["client"] = c = FakeClaude(*LOOK, SAVE(*items))
        return c

    def check(self):
        return self.tool("check_hospital_prices", hospital_id=305, procedure="울쎄라")[0]["known_prices"]

    def test_price_question_looks_at_homepage_first(self):
        c = self.web(item(until="2026-12-31"))
        ask = {"hospital_id": 305, "procedure": "울쎄라", "shots": 300}
        r, err = self.tool("send_inquiry_sms", **ask, content="울쎄라 300샷 가격이 얼마인지, 부가세 포함인지, 추가 비용이 있는지 알려 주세요")
        self.assertTrue(err and "홈페이지에서 가격을 찾았습니다" in r["error"] and "1320000" in r["error"], r)
        self.assertEqual(self.asked, [], "병원에 묻기 전에 환자에게 먼저 알림")
        seen = json.dumps([m["content"] for m in c.sent[0]["messages"]], ensure_ascii=False)
        self.assertNotIn(SAMPLE_PATIENT["name"], seen)
        q = self.check()[0]
        self.assertEqual((q["source"], q["source_url"], q["hospital_said_valid_until"], q["missing"]), ("병원 홈페이지", EVENT, "2026-12-31", ["부가세", "추가 비용"]))
        self.assertEqual(len(c.sent), 3, "저장했으므로 다시 조사하지 않음")
        self.assertFalse(self.tool("place_inquiry_call", **ask, slots=[{"date": "2026-12-30", "from": "14:00", "to": "17:00"}])[1])
        prompt = build(json.loads(db.one(self.db, "SELECT payload FROM call_requests")["payload"]), "E피부과")[0]
        self.assertIn("홈페이지에 나온 가격(울쎄라 프라임 300샷 132만 원)이 지금도 맞는지", prompt)
        self.assertNotIn("총 가격", prompt)
        self.now = K(2027, 1, 1, 11, 0)
        self.ctx["client"] = None
        self.assertEqual(self.check(), [], "이벤트가 끝나면 쓰지 않음")

    def ask_and_reply(self, text):
        self.tool("send_inquiry_sms", hospital_id=305, procedure="울쎄라", shots=300,
                  content="홈페이지의 울쎄라 프라임 300샷 132만원 가격이 맞는지, 부가세 포함인지, 추가 비용이 있는지 알려 주세요")
        sms.receive(self.db, "02-0000-0000", text)

    def test_hospital_fills_blanks_of_web_price(self):
        self.web(item())
        self.check()
        self.ask_and_reply("네 맞습니다. 부가세 별도이고 추가 비용 없어요")
        r, err = self.tool("record_price_quote", request_id="C-1", quotes=["네 맞습니다. 부가세 별도이고 추가 비용 없어요"], vat="excluded", extra_cost="없음")
        self.assertEqual((err, r.get("complete"), r.get("amount_with_vat")), (False, True, [1452000]), r)

    def test_event_deadline_survives_confirmation(self):
        self.web(item(until="2026-12-31"))
        self.check()
        self.ask_and_reply("네 132만원 맞아요")
        r, err = self.tool("record_price_quote", request_id="C-1", quotes=["네 132만원 맞아요"], amount_min=1320000, shots=300)
        self.assertEqual((err, r.get("source"), r.get("hospital_said_valid_until")), (False, "병원 문자", "2026-12-31"), r)
        self.now, self.ctx["client"] = K(2027, 1, 2, 11, 0), None
        self.assertEqual(self.check(), [], "확인받았어도 이벤트가 끝나면 쓰지 않음")

    def test_hospital_word_beats_homepage(self):
        self.web(item())
        self.check()
        self.ask_and_reply("지금은 300샷 150만원이에요")
        self.assertFalse(self.tool("record_price_quote", request_id="C-1", quotes=["지금은 300샷 150만원이에요"], amount_min=1500000, shots=300)[1])
        self.assertEqual([(q["amount_min"], q["source"]) for q in self.check()], [(1500000, "병원 문자")])
        self.assertEqual(prices.save(self.db, 305, "울쎄라", [{"shots": 300, "variant": "울쎄라 프라임", "price": 1320000, "until": None, "vat": None, "quote": "q", "url": EVENT}],
                                     self.now), 0, "다시 조사해도 되돌리지 않음")

    def test_starting_price_from_hospital(self):
        self.ctx["client"] = None
        self.ask_and_reply("130만원부터예요")
        r, err = self.tool("record_price_quote", request_id="C-1", quotes=["130만원부터예요"], amount_min=1300000)
        self.assertTrue(err and "부터" in r["error"], r)

    def test_not_found_is_not_repeated(self):
        c = self.web()
        self.assertEqual(self.check(), [])
        n = len(c.sent)
        self.check()
        self.assertEqual(len(c.sent), n)
        self.now = K(2026, 12, 31, 11, 0)
        self.check()
        self.assertGreater(len(c.sent), n, "7일 뒤 다시 찾음")


if __name__ == "__main__":
    unittest.main()
