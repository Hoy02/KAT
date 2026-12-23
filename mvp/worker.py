"""발신 작업자: 승인된 요청을 안전장치 확인 후 KAT 로 발신하고, 통화 결과·대화 기록을 저장한다.

작업자는 하나만 돈다. update_agent(공용 상담원 지시문 덮어쓰기) → 발신이 순서대로 일어나야
동시에 두 통화의 지시문이 섞이지 않기 때문이다.
"""

import json
from datetime import datetime, timedelta, timezone

from . import db, hospitals, retention, sms
from .kat import DONE, digits, fetch_transcript, mask
from .prompt import build
from .schedule import KST, iso, next_open, retry_time

MAX_ATTEMPTS = 2                    # 받지 않음·통화 중일 때 최대 발신 횟수 (재발신 제한)
RETRY_AFTER = timedelta(minutes=10)  # 통화 중이거나 급한 건. 받지 않았으면 다른 시간대에 다시 건다


class Worker:
    def __init__(self, kat, cfg: dict):
        """cfg: db, gid, agent_id, channel_id, time_limit, wait_sec, allowed (테스트 허용 번호 set, 실발신이면 None)"""
        self.kat, self.cfg = kat, cfg

    # ------------------------------------------------------------------ 발신
    def _set_req(self, rid: int, **kw) -> None:
        cols = ", ".join(f"{k} = ?" for k in kw)
        db.run(self.cfg["db"], f"UPDATE call_requests SET {cols} WHERE id = ?", *kw.values(), rid)
        if kw.get("status") in ("done", "failed", "blocked"):  # 에이전트가 결과를 먼저 알리도록
            ko = {"done": "끝났습니다", "failed": "실패했습니다", "blocked": "차단됐습니다"}[kw["status"]]
            db.add_event(self.cfg["db"], f"C-{rid}", f"AI 전화 문의 C-{rid} 가 {ko}",
                         {"request_id": f"C-{rid}", "status": kw["status"], "note": kw.get("note")})

    def _sms_instead(self, req: dict, h: dict, why: str, now: datetime) -> bool:
        """전화로 연락하지 못했을 때, 사용자가 전화와 함께 승인해 둔 문자가 있으면 그 문자로 문의한다."""
        text, path, ref = db.payload(req).get("fallback_sms"), self.cfg["db"], f"C-{req['id']}"
        if not text:
            return False
        ends = [datetime.fromisoformat(f"{s['date']} {s['to']}").replace(tzinfo=KST) for s in db.payload(req).get("slots") or []]
        if ends and (sms.planned(h, now) or now) >= max(ends):  # 희망 시간이 다 지난 뒤에 나갈 문자는 보내지 않는다
            return False
        try:
            out = sms.deliver(path, ref, h["id"], text, now)
        except Exception as e:  # 수신거부, KAT 오류: 문자로 바꾸지 못했으니 원래대로 실패 처리
            print(f"[문자 전환 실패] {ref}: {type(e).__name__}")
            return False
        if out["status"] == "blocked":
            return False
        self._set_req(req["id"], status="sms", note=f"{why}: 승인한 문자로 문의")
        db.add_event(path, ref, f"AI 전화 문의 {ref} 를 문자 문의로 바꿨습니다",
                     {"request_id": ref, "kind": "call_to_sms", "reason": why, "sms_status": out["status"], "send_at": out.get("send_at")})
        return True

    def dial(self, req: dict, now: datetime) -> None:
        c = self.cfg
        h = hospitals.get(c["db"], req["hospital_id"])
        phone = digits(h["phone"])
        if h["opted_out"]:
            return self._set_req(req["id"], status="blocked", note="AI 전화 수신거부 병원")
        if c["allowed"] is not None and phone not in c["allowed"]:
            return self._set_req(req["id"], status="blocked", note=f"테스트 모드: 허용 번호가 아님 ({mask(phone)})")
        when = next_open(h["hours"], now, c["time_limit"])
        if when is None:
            why = "발신 가능한 영업시간이 없음" if h["hours"]["known"] else "영업시간을 확인하지 못함"
            return self._sms_instead(req, h, why, now) or self._set_req(req["id"], status="blocked", note=why)
        if when > now:
            return self._set_req(req["id"], next_at=iso(when), note="영업시간까지 대기")

        prompt, greeting = build(db.payload(req), h["name"])
        attempt = req["attempts"] + 1
        self.kat.update_agent(c["gid"], c["agent_id"], {"prompt": prompt, "greeting": greeting})
        res = self.kat.create_ai_outbound_call(
            c["gid"],
            {"agentId": c["agent_id"], "callerChannelId": c["channel_id"], "destination": phone,
             "inputs": {}, "timeLimit": c["time_limit"]},
            idempotency_key=f"mvp-req{req['id']}-try{attempt}",  # 재시작 후 같은 시도를 다시 보내도 중복 발신되지 않게 고정
        )
        keep = (now.astimezone(KST).date() + timedelta(days=retention.days("TRANSCRIPT_RETAIN_DAYS"))).isoformat()
        db.run(c["db"], "INSERT IGNORE INTO calls (call_request_id, kat_request_id, phone, prompt, started_at, retain_until) VALUES (?, ?, ?, ?, ?, ?)",
               req["id"], res["requestId"], phone, prompt, iso(now), keep)
        self._set_req(req["id"], status="calling", attempts=attempt, note=None)
        print(f"[발신] 요청 {req['id']} → {mask(phone)} ({attempt}회차)")

    # ------------------------------------------------------------------ 통화 결과 (웹훅·조회 공용)
    def on_status(self, data: dict, now: datetime) -> bool:
        """KAT 통화 상태를 반영. 처음 종료를 받았을 때만 True (웹훅 중복 수신에 안전)."""
        c, rid, st = self.cfg, data.get("requestId"), data.get("status")
        if not rid or st not in DONE:
            return False
        done = ",".join(f"'{s}'" for s in DONE)
        cur = db.run(c["db"], f"""UPDATE calls SET status = ?, analysis_status = ?, call_history_id = COALESCE(?, call_history_id),
                     ended_at = ?, fetch_deadline = ? WHERE kat_request_id = ? AND status NOT IN ({done})""",
                     st, data.get("analysisStatus"), data.get("callHistoryId"), iso(now),
                     iso(now + timedelta(seconds=c["wait_sec"])) if st == "COMPLETED" else None, str(rid))
        if cur.rowcount != 1:
            return False
        call = db.one(c["db"], "SELECT * FROM calls WHERE kat_request_id = ?", str(rid))
        req = db.one(c["db"], "SELECT * FROM call_requests WHERE id = ?", call["call_request_id"])
        if st == "COMPLETED":
            pass  # 요청은 calling 으로 두고 tick 에서 대화 기록을 가져온 뒤 done
        elif st in ("NO_ANSWER", "BUSY") and req["attempts"] < MAX_ATTEMPTS:
            when = now + RETRY_AFTER
            if st == "NO_ANSWER":
                slots = db.payload(req).get("slots") or []
                first = min((datetime.fromisoformat(f"{s['date']} {s['from']}").replace(tzinfo=KST) for s in slots), default=None)
                when = retry_time(hospitals.get(c["db"], req["hospital_id"])["hours"], now, first, c["time_limit"], RETRY_AFTER)
            self._set_req(req["id"], status="queued", next_at=iso(when), note=f"{st}: 다시 걸 예정")
        elif st in ("NO_ANSWER", "BUSY") and self._sms_instead(req, hospitals.get(c["db"], req["hospital_id"]), f"{st} {req['attempts']}회", now):
            pass
        else:
            self._set_req(req["id"], status="failed", note=f"통화 결과: {st}")
        return True

    # ------------------------------------------------------------------ 주기 작업
    def tick(self, now: datetime | None = None) -> None:
        c, now = self.cfg, now or datetime.now(timezone.utc)
        for req in db.rows(c["db"], "SELECT * FROM call_requests WHERE status = 'queued' AND (next_at IS NULL OR next_at <= ?) ORDER BY id", iso(now)):
            try:
                self.dial(req, now)
            except Exception as e:  # KAT 오류 등: 자동 재시도하지 않고 운영자가 확인 후 다시 승인
                self._set_req(req["id"], status="failed", note=f"발신 오류: {e}")

        try:
            sms.flush(c["db"], now)  # 영업시간까지 기다리던 문자
        except Exception as e:
            print(f"[예약 문자 오류] {type(e).__name__}")

        # 웹훅이 오지 않은 통화만 드물게 직접 조회
        stale = iso(now - timedelta(seconds=c["time_limit"] + 120))
        for call in db.rows(c["db"], "SELECT * FROM calls WHERE status = 'DIALING' AND started_at <= ?", stale):
            try:
                st = self.kat.get_ai_outbound_call(c["gid"], call["kat_request_id"]) or {}
                self.on_status({**st, "requestId": call["kat_request_id"]}, now)
            except Exception as e:
                print(f"[조회 실패] 통화 {call['id']}: {e}")

        for call in db.rows(c["db"], "SELECT * FROM calls WHERE status = 'COMPLETED' AND transcript IS NULL AND fetch_deadline IS NOT NULL"):
            try:
                lines, how, _ = fetch_transcript(self.kat, c["gid"], call["kat_request_id"], call["phone"], call["started_at"])
            except Exception as e:
                lines, how = [], ""
                print(f"[대화 기록 실패] 통화 {call['id']}: {e}")
            if lines:
                db.run(c["db"], "UPDATE calls SET transcript = ?, found_by = ?, fetch_deadline = NULL WHERE id = ?",
                       json.dumps(lines, ensure_ascii=False), how, call["id"])
                self._set_req(call["call_request_id"], status="done", note="대화 기록 확보")
            elif iso(now) > call["fetch_deadline"]:
                db.run(c["db"], "UPDATE calls SET fetch_deadline = NULL WHERE id = ?", call["id"])
                self._set_req(call["call_request_id"], status="done", note="통화는 끝났지만 대화 기록을 아직 받지 못함")
