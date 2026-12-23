"""가격 기억과 완료 판정. 실제 전화·문자·Claude API 는 쓰지 않는다."""

import json
import unittest
from datetime import date, datetime
from types import SimpleNamespace as NS

from mvp import db, quotes, sms
from mvp.agent import run_turn
from mvp.agent_data import SAMPLE_PATIENT
from mvp.agent_tools import execute
from mvp.prompt import build
from mvp.schedule import KST
from tests.mysqldb import fresh, member, needs_mysql

K = lambda *a: datetime(*a, tzinfo=KST)
ASK = "울쎄라 300샷 가격이 얼마인지, 부가세 포함인지, 마취 등 추가 비용이 있는지 알려 주세요."


class Words(unittest.TestCase):
    def test_amounts(self):
        for text, want in (("130만 원이에요", 1_300_000), ("1,320,000원입니다", 1_320_000), ("백삼십이만 원 정도요", 1_320_000),
                           ("1백30만원", 1_300_000), ("132만 5천원", 1_325_000), ("이백만 원", 2_000_000), ("마취는 삼만원", 30_000)):
            self.assertIn(want, quotes.amounts(text), text)
        self.assertLessEqual({1_300_000, 1_500_000}, quotes.amounts("130에서 150만 원 사이"))
        self.assertEqual(quotes.amounts("상담해 보셔야 알 수 있어요"), set())
        self.assertEqual(quotes.shot_counts("300샷 기준이고 육백 샷도 있어요"), {300, 600})

    def test_vat_needs_a_clear_answer(self):
        q = "부가세 포함된 금액인가요?"
        for said, asked, inc, exc in (("부가세 별도예요", "", False, True), ("부가세 포함입니다", "", True, False), ("VAT Excluded*", "", False, True), ("VAT included", "", True, False), ("네", q, True, False),
                                      ("아니요 별도예요", q, False, True), ("포함 안 돼요", q, False, True), ("네", "예약되나요?", False, False),
                                      ("네", "부가세는 포함인가요 별도인가요?", False, False),
                                      ("네 130만원입니다", ASK, False, False), ("아니요", q, False, False), ("부가세는 확인해 봐야 해요", "", False, False)):
            self.assertEqual((quotes._vat_ok("included", [(said, asked)]), quotes._vat_ok("excluded", [(said, asked)])), (inc, exc), (said, asked))

    def test_kind(self):
        self.assertEqual((quotes.kind("울쎄라 프라임 300샷"), quotes.kind("리쥬란")), ("울쎄라", None))


class FakeAgent:
    """정해 둔 응답을 차례로 돌려주는 대화용 가짜 Claude."""

    def __init__(self, *turns):
        self.turns, self.sent = list(turns), []
        self.beta = NS(messages=NS(create=self._create))

    def _create(self, **kw):
        self.sent.append(list(kw["messages"]))
        calls = self.turns.pop(0)
        if isinstance(calls, str):
            return NS(stop_reason="end_turn", content=[NS(type="text", text=calls)])
        return NS(stop_reason="tool_use", content=[NS(type="tool_use", id=f"t{i}", name=n, input=a) for i, (n, a) in enumerate(calls)])


@needs_mysql
class Quotes(unittest.TestCase):
    def setUp(self):
        self.db, self.now, self.asked, self.yes = fresh(), K(2026, 12, 23, 11, 0), [], True
        self.ctx = self.patient(SAMPLE_PATIENT)

    def patient(self, p):
        return {"db": self.db, "today": date(2026, 12, 23), "patient": p, "log": lambda r: None, "escalations": [], "model": "m",
                "approve": lambda h, r: self.asked.append(r) or self.yes, "clock": lambda: self.now, "user_id": member(self.db, p["name"])}

    def tool(self, tool_name, /, ctx=None, **inp):
        out, err = execute(tool_name, inp, ctx or self.ctx)
        return json.loads(out), err

    def ask(self, ctx=None, content=ASK, **kw):
        return self.tool("send_inquiry_sms", ctx, **{"hospital_id": 305, "procedure": "울쎄라", "shots": 300, "content": content, **kw})

    def reply(self, text):
        return sms.receive(self.db, "02-0000-0000", text)

    def save(self, *said, ctx=None, rid="C-1", **kw):
        return self.tool("record_price_quote", ctx, request_id=rid, quotes=list(said), **kw)

    def test_second_patient_gets_the_price_without_a_call(self):
        self.assertFalse(self.ask()[1])
        self.reply("에밀리님 300샷 130만원이고 부가세 별도, 마취비 3만원 추가예요")
        r, err = self.save("에밀리님 300샷 130만원이고 부가세 별도, 마취비 3만원 추가예요", amount_min=1300000, shots=300, vat="excluded", extra_cost="마취비 3만원")
        self.assertEqual((err, r.get("complete"), r.get("amount_with_vat")), (False, True, [1430000]), r)

        other = self.patient({**SAMPLE_PATIENT, "name": "소피"})
        r, _ = self.tool("get_hospital_profile", other, hospital_id=305)
        self.assertEqual([(q["amount_min"], q["vat"], q["checked_on"], q["hospital_said_valid_until"]) for q in r["known_prices"]],
                         [(1300000, "별도", "2026-12-23", "말하지 않음")], "우리가 정한 30일을 병원이 말한 기한처럼 주지 않음")
        self.assertNotIn("에밀리", json.dumps(r, ensure_ascii=False))
        self.assertNotIn("에밀리", db.one(self.db, "SELECT evidence FROM price_quotes")["evidence"], "다른 환자 이름은 저장하지 않음")
        n = len(self.asked)
        r, err = self.ask(other)
        self.assertTrue(err and "이미 확인된" in r["error"], r)
        self.assertEqual(len(self.asked), n, "승인도 묻지 않음")
        self.assertFalse(self.ask(other, shots=600)[1], "다른 샷 수는 물어봄")
        self.assertFalse(self.ask(other, content="울쎄라 300샷 12월 30일 예약 되나요?")[1], "예약 문의는 막지 않음")
        self.now = K(2027, 1, 25, 11, 0)
        self.assertNotIn("known_prices", self.tool("get_hospital_profile", other, hospital_id=305)[0], "만료되면 쓰지 않음")
        self.assertFalse(self.ask(other)[1])

    def test_only_what_the_hospital_said(self):
        self.ask()
        self.reply("300샷 130만원입니다. 예약금은 5만원이에요")
        q = "300샷 130만원입니다"
        for kw, why in (({"amount_min": 1430000}, "계산한 금액"), ({"amount_min": 1300000, "vat": "included"}, "부가세는 말하지 않음"),
                        ({"amount_min": 1300000, "shots": 500}, "대화에 없는 샷 수"), ({"amount_min": 1300000, "extra_cost": "없음"}, "추가 비용은 말하지 않음"),
                        ({"amount_min": 1300000, "valid_until": "2027-03-31"}, "기한은 말하지 않음"), ({"vat": "excluded"}, "금액 없이")):
            r, err = self.save(q, **kw)
            self.assertTrue(err, (why, r))
        self.assertTrue(self.save(ASK, amount_min=1300000)[1], "우리가 한 말은 근거가 아님")
        self.assertIsNone(db.one(self.db, "SELECT id FROM price_quotes"))
        self.assertTrue(self.save(q, ctx=self.patient({**SAMPLE_PATIENT, "name": "소피"}), amount_min=1300000)[1], "남의 문의에는 저장하지 못함")
        r, err = self.save(q, amount_min=1300000, shots=300)
        self.assertEqual((err, r["missing"]), (False, ["부가세", "추가 비용"]))

    def test_blank_is_asked_once_then_filled(self):
        self.ask()
        self.reply("300샷 130만원입니다")
        self.save("300샷 130만원입니다", amount_min=1300000, shots=300)
        r, err = self.tool("send_hospital_message", request_id="C-1", content="부가세 포함인가요?")
        self.assertTrue(err and "추가 비용" in r["error"], "빈칸은 한 번에 물음")
        self.assertFalse(self.tool("send_hospital_message", request_id="C-1", content="부가세 포함인가요? 추가 비용도 있나요?")[1])
        self.now = K(2026, 12, 28, 11, 0)
        self.reply("부가세 별도예요")
        r, err = self.save("300샷 130만원입니다", "부가세 별도예요", amount_min=1300000, shots=300, vat="excluded")  # 예전 문구를 다시 내도
        self.assertEqual((err, r["missing"], r["checked_on"]), (False, ["추가 비용"], "2026-12-23"), "금액 확인일은 그대로")
        self.assertIn("더 묻지 않습니다", r["message"])
        r, err = self.tool("send_hospital_message", request_id="C-1", content="마취 추가 비용이 있나요?")
        self.assertTrue(err and "이미 한 번" in r["error"], r)
        self.assertFalse(self.tool("send_hospital_message", request_id="C-1", content="주차가 되나요?")[1], "다른 문의는 막지 않음")
        self.assertEqual(db.one(self.db, "SELECT COUNT(*) AS n FROM price_quotes")["n"], 1)

        other = self.patient({**SAMPLE_PATIENT, "name": "소피"})  # 다음 환자는 남은 빈칸만 묻는다
        self.assertFalse(self.ask(other, content="울쎄라 300샷 가격에 마취 같은 추가 비용이 있나요?")[1])
        self.reply("추가 비용 없습니다")
        r, err = self.save("추가 비용 없습니다", ctx=other, rid="C-2", extra_cost="없음")
        self.assertEqual((err, r.get("complete"), r.get("amount_min")), (False, True, 1300000), r)

    def test_new_price_replaces_old(self):
        self.ask()
        self.reply("300샷 130만원, 부가세 포함, 추가 비용 없어요. 12월까지 이벤트예요")
        r, err = self.save("300샷 130만원, 부가세 포함, 추가 비용 없어요. 12월까지 이벤트예요", amount_min=1300000, shots=300, vat="included",
                           extra_cost="없음", valid_until="2026-12-31")
        self.assertEqual((err, r.get("hospital_said_valid_until")), (False, "2026-12-31"), r)
        self.now = K(2026, 12, 29, 11, 0)
        self.reply("300샷 150만원으로 올랐어요")
        r, _ = self.save("300샷 150만원으로 올랐어요", amount_min=1500000, shots=300)
        self.assertEqual((r["amount_min"], r["vat"]), (1500000, "확인 안 됨"), "값이 바뀌면 부가세도 다시 확인")
        self.assertEqual([q["amount_min"] for q in quotes.known(self.db, 305, self.now)], [1500000])
        self.assertEqual(quotes.known(self.db, 305, K(2027, 3, 1)), [], "새 값이 만료돼도 옛 값이 돌아오지 않음")

    def test_call_asks_for_blanks_only(self):
        slots = [{"date": "2026-12-30", "from": "14:00", "to": "17:00"}]
        call = lambda **kw: self.tool("place_inquiry_call", hospital_id=305, slots=slots, **{"procedure": "울쎄라", "shots": 300, **kw})
        self.assertTrue(call(fallback_sms="울쎄라 가격이 얼마인가요?")[1], "대신 보낼 문자에도 질문이 다 있어야 함")
        self.assertFalse(call(fallback_sms=ASK)[1])
        first = build(json.loads(db.one(self.db, "SELECT payload FROM call_requests WHERE id = 1")["payload"]), "E피부과")[0]
        self.assertTrue(all(w in first for w in ("울쎄라 300샷 총 가격", "부가세가 포함된", "추가 비용")), first)
        self.assertNotIn("몇 샷 기준", first, "환자가 말한 샷 수는 묻지 않음")
        talk = [("agent", "300샷 가격은 얼마인가요?"), ("user", "백삼십만 원이요"), ("agent", "부가세 포함인가요?"), ("user", "네")]
        db.run(self.db, "INSERT INTO calls (call_request_id, kat_request_id, status, phone, prompt, transcript, started_at) VALUES (1, 'k', 'COMPLETED', '0', '', ?, UTC_TIMESTAMP())",
               json.dumps([{"role": r, "text": t} for r, t in talk], ensure_ascii=False))
        r, err = self.save("백삼십만 원이요", "네", amount_min=1300000, shots=300, vat="included")
        self.assertEqual((err, r.get("missing"), r.get("source")), (False, ["추가 비용"], "병원 통화"), r)
        self.assertFalse(call()[1])
        again = build(json.loads(db.one(self.db, "SELECT payload FROM call_requests ORDER BY id DESC LIMIT 1")["payload"]), "E피부과")[0]
        self.assertIn("추가 비용", again)
        self.assertNotIn("총 가격", again)
        self.assertFalse(call(procedure="리쥬란", shots=None)[1])
        self.assertIn("리쥬란 가격 (대략", build(json.loads(db.one(self.db, "SELECT payload FROM call_requests ORDER BY id DESC LIMIT 1")["payload"]), "E피부과")[0])

    def turn(self, *turns):
        c, seen = FakeAgent(*turns), []
        run_turn(c, [{"role": "user", "content": "병원 문자 도착"}], self.ctx, lambda k, s: seen.append((k, s)))
        return c, seen, [m["content"] for m in c.sent[-1] if m["role"] == "user" and isinstance(m["content"], str) and m["content"].startswith("[완료 확인]")]

    def test_agent_cannot_stop_halfway(self):
        self.ask()
        self.reply("300샷 130만원입니다")
        look = [("get_hospital_messages", {"request_id": "C-1"})]
        rec = [("record_price_quote", {"request_id": "C-1", "quotes": ["300샷 130만원입니다"], "amount_min": 1300000, "shots": 300})]
        more = [("send_hospital_message", {"request_id": "C-1", "content": "부가세 포함인가요? 추가 비용도 있나요?"})]
        c, seen, checks = self.turn(look, "130만 원이래요!", rec, "저장했어요.", more, "부가세를 물어봤어요.")
        self.assertEqual(len(checks), 2)
        self.assertTrue("record_price_quote" in checks[0] and "부가세, 추가 비용" in checks[1], checks)
        self.assertEqual([s for k, s in seen if k == "quote"], ["E피부과 울쎄라 가격 확인: 총액 ✓ · 샷 수 ✓ · 부가세 확인 전 · 추가 비용 확인 전"])
        self.assertEqual(self.turn(look, "답을 기다리는 중이에요.")[2], [], "물어 둔 뒤에는 재촉하지 않음")
        self.reply("부가세 포함이고 추가 비용 없어요")
        fill = [("record_price_quote", {"request_id": "C-1", "quotes": ["부가세 포함이고 추가 비용 없어요"], "vat": "included", "extra_cost": "없음"})]
        c, seen, checks = self.turn(look, "답이 왔어요.", fill, "모두 확인됐어요.")
        self.assertEqual((len(checks), quotes.known(self.db, 305, self.now)[0]["complete"]), (1, True))

    def test_declined_question_is_not_pushed_again(self):
        self.ask()
        self.reply("300샷 130만원입니다")
        self.save("300샷 130만원입니다", amount_min=1300000, shots=300)
        self.yes = False
        self.tool("send_hospital_message", request_id="C-1", content="부가세 포함인가요? 추가 비용도 있나요?")
        self.assertIsNone(quotes.unfinished(self.db, 1, "울쎄라"))

    def test_other_procedures_are_untouched(self):
        self.assertFalse(self.ask(procedure="리쥬란", shots=None, content="리쥬란 가격이 얼마인가요?")[1])
        self.reply("30만원입니다")
        self.assertIsNone(quotes.unfinished(self.db, 1, "리쥬란"))
        self.assertTrue(self.save("30만원입니다", amount_min=300000)[1])


if __name__ == "__main__":
    unittest.main()
