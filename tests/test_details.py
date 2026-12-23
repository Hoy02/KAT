"""병원 상세 정보. 실제 웹·Claude API 는 쓰지 않는다."""

import json
import unittest
from datetime import date, datetime
from types import SimpleNamespace as NS
from unittest import mock

from mvp import db, details, sms
from mvp import homepage, progress
from mvp.agent import language, run_turn
from mvp.agent_data import SAMPLE_PATIENT
from mvp.agent_tools import execute
from mvp.schedule import KST
from tests.mysqldb import fresh, member, needs_mysql

K = lambda *a: datetime(*a, tzinfo=KST)
HOME, DOC = "https://clinic.example/", "https://clinic.example/doctor"
PAGES = {HOME: "가나의원\n압구정역 3번 출구 도보 1분\n건물 후면 전용주차장(발렛파킹)\n국내 최고 리프팅",
         DOC: "이 동 훈 대표원장 피부과전문의 서울대학교 졸업\n이동헌 대표원장 피부과전문의 연세대학교 졸업 전) 나무피부과 원장"}
LINKS = [("오시는 길", HOME + "loc"), ("", "http://pf.kakao.com/_abc/chat"), ("네이버 예약", "https://buly.kr/x"), ("English", HOME + "en/"), ("日本語", HOME + "jp"),
         ("인스타", "https://instagram.com/x"), ("악성", "javascript:alert(1)")]


class FakeViewer:
    key = details.KEY

    def __init__(self):
        self.all_links = LINKS

    def view(self, url, part=None):
        return {"url": url, "final_url": url, "text": PAGES.get(url, ""), "links": [], "parts": 1, "hints": [], "shots": {1: "SU1H"}}

    def close(self):
        pass


class FakeClaude:
    def __init__(self, *saves, unsupported=()):
        self.turns = [("view_page", {"url": DOC}), *(("save_details", {"items": list(s)}) for s in saves)]
        self.sent, self.unsupported = [], unsupported
        self.messages = NS(create=self._create)

    def _create(self, **kw):
        if kw["tools"] == [details.JUDGE]:
            n = sum(c["type"] == "text" and c["text"].startswith("[") for c in kw["messages"][0]["content"])
            texts = [c["text"] for c in kw["messages"][0]["content"] if c["type"] == "text"]
            rows = [{"no": i, "not_in_source": "", "supported": not any(u in texts[i] for u in self.unsupported)} for i in range(n)]
            return NS(stop_reason="tool_use", content=[NS(type="tool_use", id="j", name="judge", input={"results": rows})])
        self.sent.append({**kw, "messages": list(kw["messages"])})
        name, inp = self.turns.pop(0) if self.turns else ("save_details", {"items": []})
        return NS(stop_reason="tool_use", content=[NS(type="tool_use", id="t", name=name, input=inp)])


def item(field, value, quote, url=HOME, **kw):
    return {"field": field, "value": value, "quote": quote, "url": url, **kw}


WAY = item("directions", "압구정역 3번 출구에서 도보 1분", "압구정역 3번 출구 도보 1분")
PARK = item("parking", "건물 뒤 전용주차장, 발렛파킹. 요금은 확인되지 않음.", "건물 후면 전용주차장(발렛파킹)")
LEE1 = item("doctors", "이동훈 대표원장: 피부과전문의, 서울대학교 졸업", "이 동 훈 대표원장 피부과전문의 서울대학교 졸업", DOC)
LEE2 = item("doctors", "이동헌 대표원장: 피부과전문의, 연세대학교 졸업", "이동헌 대표원장 피부과전문의 연세대학교 졸업", DOC)


class Language(unittest.TestCase):
    def test_hospital_name_does_not_decide(self):
        for text, want in (("Tell me about E피부과", "사용자 메시지의 외국어(한국어 아님)"), ("E피부과 상세정보 알려줘", "한국어"), ("E피부과について教えて", None), ("123", None)):
            self.assertEqual(language(text), want, text)


class Progress(unittest.TestCase):
    def test_stream_reports_pages_live(self):
        block = NS(type="server_tool_use", name="web_fetch", input={"url": DOC})
        save = NS(type="tool_use", name="save_details")
        evs = [NS(type="content_block_stop", content_block=block), NS(type="content_block_start", content_block=save)]

        class Stream(list):
            __enter__ = lambda s: s
            __exit__ = lambda s, *a: None
            get_final_message = lambda s: "끝"
        client = NS(messages=NS(stream=lambda **kw: Stream(evs), create=lambda **kw: "그냥"))
        self.assertEqual(progress.create(client), "그냥", "듣는 곳이 없으면 스트리밍하지 않는다")
        got = []
        with progress.listen(lambda code, a: got.append(progress.line(code, a, "ko"))):
            self.assertEqual(progress.create(client, [{"links": [("의료진 소개", DOC + "/")]}]), "끝")
        self.assertEqual(got, [{"text": "페이지 읽기: 의료진 소개", "url": DOC}, {"text": "방문 정보: 읽은 내용 정리"}])

    def test_every_tool_has_a_line(self):
        from mvp.agent_tools import TOOLS
        self.assertEqual({t["name"] for t in TOOLS}, set(progress.TOOLS))

    def test_hype(self):
        for s in ("2024 전국 리프팅 TOP 10", "국내 유수 병원 근무"):
            self.assertTrue(details.HYPE.search(s), s)


class Research(unittest.TestCase):
    H = {"id": 1, "name": "가나의원", "address": "서울", "phone": "02-0000-0000", "homepage": HOME}

    def run_it(self, *saves, **kw):
        c = FakeClaude(*saves, **kw)
        found, chans = details.research(c, "m", self.H, date(2026, 12, 23), FakeViewer())
        return {f["field"]: f["value"] for f in found}, chans, c

    def test_collects_and_keeps_every_doctor(self):
        got, chans, _ = self.run_it([WAY, PARK, LEE1, LEE2])
        self.assertEqual(got["parking"], "건물 뒤 전용주차장, 발렛파킹.", "'확인되지 않음' 은 적지 않음")
        self.assertEqual([x.split()[0] for x in got["doctors"].split("\n")], ["이동훈", "이동헌"])
        self.assertEqual({k: v[0] for k, v in chans.items()}, {"link_kakao": "http://pf.kakao.com/_abc/chat", "link_naver": "https://buly.kr/x", "site_languages": "영어, 일본어"})

    def test_rejects_what_is_not_there(self):
        for bad, why in ((item("directions", "압구정역 5번 출구", "압구정역 3번 출구 도보 1분"), "없는 숫자"), (item("languages", "영어 통역", "영어 통역 상주"), "없는 문구"),
                         (item("treatments", "국내 최고 리프팅", "국내 최고 리프팅"), "광고 표현"), (item("payment", "확인되지 않음", "가나의원"), "빈 내용"),
                         (item("parking", "주차", "건물 후면 전용주차장(발렛파킹)", "https://blog.example/"), "다른 사이트")):
            self.assertEqual(self.run_it([bad])[0], {}, why)
        self.assertNotIn("parking", self.run_it([WAY, PARK], unsupported=["발렛파킹."])[0], "따로 확인했을 때 근거가 없으면 버림")

    def test_mixed_up_career_keeps_only_the_name(self):
        mixed = item("doctors", "이동헌 대표원장: 서울대학교 졸업", "피부과전문의 서울대학교 졸업", DOC)
        got, _, c = self.run_it([LEE1, mixed])
        self.assertEqual(got["doctors"].split("\n")[1], "이동헌: 세부 경력은 확인하지 못함")
        told = [r["content"] for m in c.sent[-1]["messages"] if isinstance(m["content"], list) for r in m["content"] if isinstance(r, dict) and r.get("is_error")]
        self.assertTrue(any("받지 않은 항목" in t and "이름" in t for t in told), told)

    def test_menu_pages_are_chosen_by_code(self):
        S = "https://sinsa.clinic.co.kr"
        links = [("의료진 소개", S + "/staff"), ("시술 후기", S + "/procedure/review"), ("세르프 리프팅", S + "/procedure/view/537"), ("리프팅", S + "/procedure/view/524"),
                 ("부스팅", S + "/procedure/view/533"), ("레이저 라인업", S + "/device/all"), ("부스터 라인업", S + "/product/all"), ("공지", S + "/notice"), ("리프팅", "https://other.example/x")]
        got = [u.removeprefix(S) for _, _, u in details.must_read(links, details._Site("sinsa.clinic.co.kr"))]
        self.assertEqual(got, ["/staff", "/device/all", "/product/all", "/procedure/view/524", "/procedure/view/533"])

    def test_language_sites_on_subdomains(self):
        links = [("", f"https://{x}.clinic.co.kr/") for x in ("eng", "jpn", "chn", "gangnam")] + [("", "https://en.other.co.kr/")]
        self.assertEqual(details.channels(links, "https://sinsa.clinic.co.kr/")["site_languages"][0], "영어, 일본어, 중국어")
        self.assertNotIn("site_languages", details.channels([("", "https://en.co.kr/")], "https://clinic.co.kr/"))

    def test_treatment_lists_add_up(self):
        a, b = {"value": "리프팅: 써마지, 울쎄라", "quote": "써마지"}, {"value": "스킨부스터: 리쥬란, 쥬베룩", "quote": "리쥬란"}
        self.assertEqual(details._join(a, b)["value"], "리프팅: 써마지, 울쎄라 / 스킨부스터: 리쥬란, 쥬베룩")
        self.assertEqual(details._join(a, {"value": "리프팅: 써마지, 울쎄라, 온다", "quote": "x"})["value"], "리프팅: 써마지, 울쎄라, 온다")

    def test_cut_off_answer_is_asked_again(self):
        c = FakeClaude([PARK])
        real, n = c.messages.create, []

        def create(**k):
            n.append(1)
            return NS(stop_reason="max_tokens", content=[]) if len(n) == 1 else real(**k)
        c.messages = NS(create=create)
        found, _ = details.research(c, "m", self.H, date(2026, 12, 23), FakeViewer())
        self.assertIn("parking", [f["field"] for f in found])


@needs_mysql
class Flow(unittest.TestCase):
    def setUp(self):
        self.db, self.now, self.real = fresh(), K(2026, 12, 23, 11, 0), details.browser.Viewer
        db.run(self.db, "UPDATE hospitals SET homepage = ? WHERE id = 305", HOME)
        db.run(self.db, "INSERT INTO hospital_hours_info (hospital_id, status, tried_at, checked_at) VALUES (305, 'found', UTC_TIMESTAMP(), '2026-12-20')")
        details.browser.Viewer = lambda **kw: FakeViewer()
        self.c = FakeClaude([WAY, PARK, LEE1, LEE2])
        self.ctx = {"db": self.db, "today": date(2026, 12, 23), "patient": SAMPLE_PATIENT, "log": lambda r: None, "escalations": [], "model": "m", "client": self.c,
                    "approve": lambda h, r: True, "clock": lambda: self.now, "user_id": member(self.db)}

    def tearDown(self):
        details.browser.Viewer = self.real

    def tool(self, tool_name, /, **inp):
        out, err = execute(tool_name, inp, self.ctx)
        return json.loads(out), err

    def look(self):
        r, err = self.tool("get_hospital_details", hospital_id=305)
        self.assertFalse(err, r)
        return r

    def test_details_then_ask_the_blanks(self):
        r = self.look()
        self.assertEqual({f["field"] for f in r["facts"]}, {"directions", "parking", "doctors"})
        self.assertEqual([x["name"] for x in r["links"]], ["홈페이지", "네이버 예약", "카카오톡 상담"])
        self.assertEqual([m["field"] for m in r["missing"]], ["languages", "anesthesia", "payment", "deposit"])
        self.assertNotIn(SAMPLE_PATIENT["name"], str(self.c.sent[0]["messages"]))
        n = len(self.c.sent)
        self.look()
        self.assertEqual(len(self.c.sent), n, "저장했으므로 다시 조사하지 않음")

        self.assertFalse(self.tool("send_inquiry_sms", hospital_id=305, procedure="상담", content="1) 영어 통역이 되나요? 2) 예약금이 있나요?")[1])
        sms.receive(self.db, "02-0000-0000", "영어 통역 가능하고 예약금은 5만원입니다")
        say = {"request_id": "C-1", "quotes": ["영어 통역 가능하고 예약금은 5만원입니다"]}
        self.assertTrue(self.tool("record_hospital_fact", **say, field="deposit", value="예약금 10만원")[1], "병원이 말하지 않은 숫자")
        self.assertTrue(self.tool("record_hospital_fact", request_id="C-1", quotes=["중국어도 됩니다"], field="languages", value="중국어")[1], "병원이 하지 않은 말")
        r, err = self.tool("record_hospital_fact", **say, field="languages", value="영어 통역 가능")
        self.assertEqual((err, r["still_missing"]), (False, ["마취", "결제 수단", "예약금·취소 규정"]))
        self.assertFalse(self.tool("record_hospital_fact", **say, field="deposit", value="예약금 5만원")[1])

        self.now = K(2027, 2, 1, 11, 0)  # 다시 조사해도 병원이 직접 답한 것은 남는다
        self.ctx["client"] = FakeClaude([WAY, item("deposit", "예약금 없음", "가나의원")])
        facts = {f["field"]: (f["value"], f["source"]) for f in self.look()["facts"]}
        self.assertEqual(facts["deposit"], ("예약금 5만원", "병원 문자"))
        self.assertNotIn("parking", facts, "홈페이지에서 사라진 내용은 지움")

    def test_failed_reading_keeps_old(self):
        self.look()
        self.now = K(2027, 2, 1, 11, 0)
        details.save(self.db, {"id": 305, "homepage": HOME}, [], {}, self.now)
        self.assertEqual(len(details.view(self.db, {"id": 305, "homepage": HOME})["facts"]), 3)

    def test_no_homepage_and_partner(self):
        db.run(self.db, "UPDATE hospitals SET homepage = '' WHERE id = 305")
        with mock.patch.object(homepage, "research", return_value=None):
            self.assertIn("공식 홈페이지를 찾지 못해", self.look()["message"])
        self.assertTrue(self.tool("get_hospital_details", hospital_id=301)[1])

    def test_card_event(self):
        seen = []
        turns = [NS(stop_reason="tool_use", content=[NS(type="tool_use", id="1", name="get_hospital_details", input={"hospital_id": 305})]),
                 NS(stop_reason="end_turn", content=[NS(type="text", text="ok")])]
        chat = NS(beta=NS(messages=NS(create=lambda **kw: turns.pop(0))))
        run_turn(chat, [{"role": "user", "content": "알려줘"}], self.ctx, lambda k, s: seen.append((k, s)))
        card = json.loads(next(s for k, s in seen if k == "details"))
        self.assertEqual(card["name"], "E피부과")
        kinds = [k for k, _ in seen]
        self.assertLess(kinds.index("lead"), kinds.index("result"), "모델이 말없이 조사를 시작하면 기다려 달라고 먼저 말한다")
        lines = [json.loads(s) for k, s in seen if k == "step"]
        self.assertIn({"text": "페이지 열기: doctor", "url": DOC}, lines)
        self.assertTrue(any(x["text"].startswith("방문 정보 확인함 (") for x in lines), lines)
        self.assertEqual(len(lines), len({x["text"] for x in lines}), "같은 줄은 한 번만")
        seen.clear()
        turns += [NS(stop_reason="tool_use", content=[NS(type="tool_use", id="2", name="get_hospital_details", input={"hospital_id": 305})]),
                  NS(stop_reason="end_turn", content=[NS(type="text", text="ok")])]
        run_turn(chat, [{"role": "user", "content": "다시"}], self.ctx, lambda k, s: seen.append((k, s)))
        self.assertNotIn("lead", [k for k, _ in seen], "저장된 것으로 바로 답하면 기다리라고 하지 않는다")


if __name__ == "__main__":
    unittest.main()
