"""공공데이터 병원 명단. 실제 웹·Claude API 는 쓰지 않는다."""

import json
import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

from mvp import browser, db, homepage, hospitals, registry
from mvp.agent_data import SAMPLE_PATIENT
from mvp.agent_tools import execute
from mvp.schedule import KST
from tests.mysqldb import fresh, needs_mysql

HEAD = "ykiho,HIRA_병원명,HIRA_주소,HIRA_전화,구,개설일자,의사총수,전문의합계,홈페이지,경도,위도,진료과목,진료과목수,피부과만,피부과_전문의수,성형외과_전문의수,전문의_과목별"
TODAY = date(2026, 12, 23)


def row(key, name, addr="서울특별시 강남구 논현로 1, 2층 (신사동)", tel="02-111-2222", home="", derm=1, gu="강남구"):
    return f'{key},{name},"{addr}",{tel},{gu},20200101,2,1,{home},127.02,37.52,피부과,1,,{derm},0,피부과 {derm}'


def read(*rows):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "a.csv"
        p.write_text("\n".join([HEAD, *rows]), encoding="utf-8-sig")
        return registry.read(p, TODAY)


class Clean(unittest.TestCase):
    def test_phone(self):
        for raw, want in (("02-6229-9090", "02-6229-9090"), ("538-3110", "02-538-3110"), ("2635-8668", "02-2635-8668"), ("1544-0377", "1544-0377"),
                          ("02-000-0000", ""), ("02", ""), ("-", ""), ("", ""), ("0507-1234-5678", "0507-1234-5678")):
            self.assertEqual(registry.phone(raw)[0], want, raw)

    def test_homepage(self):
        self.assertEqual(registry.homepage("www.a.co.kr/")[0], "http://www.a.co.kr/")
        self.assertEqual(registry.homepage("ㅇ"), ("", "홈페이지 형식 오류"))

    def test_missing_column(self):
        with tempfile.TemporaryDirectory() as d, self.assertRaisesRegex(ValueError, "필요한 열"):
            (p := Path(d) / "a.csv").write_text("이름\n가", encoding="utf-8")
            registry.read(p, TODAY)


@needs_mysql
class Flow(unittest.TestCase):
    def setUp(self):
        self.db, self.now = fresh(), datetime(2026, 12, 23, 11, 0, tzinfo=KST)
        self.ctx = {"db": self.db, "today": self.now.date(), "clock": lambda: self.now, "patient": SAMPLE_PATIENT, "client": None, "model": "m", "log": lambda r: None}

    def put(self, *rows):
        registry.apply(self.db, read(*rows), date(2026, 12, 14))

    def tool(self, tool_name, /, **inp):
        out, err = execute(tool_name, inp, self.ctx)
        return json.loads(out), err

    def id(self, key):
        return db.one(self.db, "SELECT id FROM hospitals WHERE ykiho = ?", key)["id"]

    def test_apply_twice_and_keep_samples(self):
        db.run(self.db, "UPDATE hospitals SET ykiho = 's4' WHERE id = 304")  # 예전에 넣은 샘플은 실제 병원의 고유번호를 갖고 있다
        sample = db.one(self.db, "SELECT name, phone, address FROM hospitals WHERE id = 304")
        self.put(row("k1", "가나의원"), row("s4", "진짜이름피부과의원", tel="02-999-8888"))
        self.put(row("k1", "가나다의원"))
        self.assertEqual(hospitals.get(self.db, self.id("k1"))["name"], "가나다의원", "새 파일로 갱신")
        self.assertEqual(db.one(self.db, "SELECT name, phone, address FROM hospitals WHERE id = 304"), sample, "샘플은 그대로")
        self.assertIsNone(hospitals.get(self.db, 304)["registry"], "가짜 병원에 실제 명단을 붙이지 않는다")
        self.assertEqual(hospitals.get(self.db, self.id("s4"))["name"], "진짜이름피부과의원", "진짜 병원은 자기 이름으로 들어간다")
        self.assertEqual(registry.undo(self.db), 2)

    def test_samples_are_hidden_from_patients(self):
        self.put(row("k1", "가나의원"))
        with mock.patch.dict(os.environ, {"SHOW_SAMPLES": ""}):
            self.assertEqual([h["name"] for h in self.tool("search_hospitals", area="신사동")[0]["hospitals"]], ["가나의원"])
            self.assertEqual(self.tool("search_hospitals", name="E피부과")[0]["total"], 1, "시험할 때는 이름을 정확히 말하면 된다")
            self.assertEqual(self.tool("search_hospitals", name="피부과")[0]["total"], 0)

    def test_treatments_seen_on_homepage(self):
        self.put(row("k1", "가나의원"), row("k2", "다라의원"))
        db.run(self.db, "INSERT INTO hospital_facts (hospital_id, field, value, evidence, source, checked_at) VALUES (?, '_treats', '울쎄라, 레이저 토닝', '', 'web', UTC_TIMESTAMP())", self.id("k1"))
        with mock.patch.dict(os.environ, {"SHOW_SAMPLES": ""}):
            r = self.tool("search_hospitals", area="신사동", procedure="울쎄라 프라임")[0]
            self.assertEqual([h["name"] for h in r["hospitals"]], ["가나의원"])
            self.assertIn("확인 전", r["hospitals"][0]["procedures_note"])
            self.assertEqual([h["name"] for h in r["not_confirmed"]["examples"]], ["다라의원"])

    def test_area_nicknames(self):
        self.put(row("k1", "가의원", "서울특별시 마포구 양화로 1, 2층 (서교동)", gu="마포구"), row("k2", "나의원홍대점", "서울특별시 마포구 월드컵로 1, 홍대빌딩 2층 (망원동)", gu="마포구"),
                 row("k3", "다의원", "서울특별시 서초구 강남대로 5, 2층 (서초동)", gu="서초구"))
        names = lambda area: {h["name"] for h in self.tool("search_hospitals", area=area)[0]["hospitals"]}
        self.assertTrue("가의원" in names("홍대") and "나의원홍대점" not in names("홍대"))
        self.assertNotIn("다의원", names("강남"), "강남대로라는 길 이름 때문에 서초구 병원이 섞이지 않게")
        self.assertIn("다의원", names("강남역"))

    def test_search_is_bounded(self):
        self.put(*[row(f"k{i}", f"가{i:02d}의원", derm=i % 2) for i in range(30)])
        r, _ = self.tool("search_hospitals", area="신사동")
        self.assertEqual((len(r["hospitals"]), r["total"] >= 30), (8, True))
        self.assertIn("순위가 아닙니다", r["too_many"])
        r, _ = self.tool("search_hospitals", area="신사동", procedure="리쥬란")
        self.assertLess(r["total"], 8)
        self.assertEqual(len(r["not_confirmed"]["examples"]), 5, "시술을 확인 못 한 병원은 따로, 조금만")
        r, _ = self.tool("search_hospitals", name="가01", dermatologist=True)
        self.assertEqual((r["total"], r["hospitals"][0]["derm_specialists"]), (1, 1))
        self.assertEqual(self.tool("search_hospitals", name="가02", dermatologist=True)[0]["total"], 0)

    def test_card_shows_list_with_date(self):
        self.put(row("k1", "가나의원", derm=0))
        r, _ = self.tool("get_hospital_details", hospital_id=self.id("k1"))
        self.assertEqual((r["public_record"]["inbound_listed"], r["public_record"]["as_of"], r["public_record"]["derm_specialists"]), (True, "2026-12-14", 0))
        self.assertNotIn("외국인환자 유치기관 등록 여부", r["not_checked_here"])
        r, _ = self.tool("get_hospital_details", hospital_id=305)
        self.assertIsNone(r["public_record"])
        self.assertIn("외국인환자 유치기관 등록 여부", r["not_checked_here"], "명단에 없으면 미등록이 아니라 모름")

    def test_no_phone_is_not_contacted(self):
        self.put(row("k1", "가나의원", tel="02-000-0000"))
        self.ctx.update(approve=lambda h, r: self.fail("승인을 물으면 안 됨"), user_id=None)
        r, err = self.tool("send_inquiry_sms", hospital_id=self.id("k1"), procedure="리쥬란", content="문의드립니다")
        self.assertTrue(err and "전화번호가 확인되지" in r["error"], r)

    def test_listed_homepage_is_checked_before_use(self):
        self.put(row("k1", "가나피부과의원", home="http://gana.example"))
        hid, urls = self.id("k1"), []
        h = hospitals.get(self.db, hid)
        self.assertEqual((h["home_ok"], homepage.due(self.db, h, self.now)), (False, True))

        class Viewer:
            text = "가나피부과 논현로 1 2층"
            def __init__(self, **kw): pass
            def close(self): pass
            def view(self, url, part=None):
                urls.append(url)
                if not self.text:
                    raise browser.BrowserError("x")
                return {"text": self.text, "links": []}
        with mock.patch.object(browser, "Viewer", Viewer), mock.patch.object(homepage, "research", return_value=None) as paid:
            ok = homepage.ensure(self.db, h, object(), "m", self.now)
            self.assertEqual((ok["home_ok"], ok["homepage"], paid.call_count), (True, "http://gana.example", 0), "맞으면 AI 를 쓰지 않는다")
            homepage.ensure(self.db, ok, object(), "m", self.now)
            self.assertEqual(len(urls), 1, "한 번 확인하면 다시 열지 않는다")
            self.put(row("k1", "가나피부과의원", home="http://old.example"))
            self.assertEqual(hospitals.get(self.db, hid)["homepage"], "http://gana.example", "확인한 주소는 새 파일이 덮어쓰지 않는다")
            Viewer.text = "다른 병원 부산 해운대로 9"
            self.put(row("k2", "라마의원", home="http://wrong.example"))
            bad = homepage.ensure(self.db, hospitals.get(self.db, self.id("k2")), object(), "m", self.now)
            self.assertEqual((bad["homepage"], paid.call_count), ("", 1))
            self.assertEqual(hospitals.get(self.db, self.id("k2"))["homepage"], "", "맞지 않는 주소는 쓰지 않는다")


if __name__ == "__main__":
    unittest.main()
