"""1단계(비파트너) MVP 서버: 문의·예약 요청 API + KAT 웹훅 + 발신 작업자.

실행: python -m mvp.server   (.env 는 call.py 와 같은 값 + KAT_WEBHOOK_SECRET, MVP_API_TOKEN)

API (Authorization: Bearer <MVP_API_TOKEN>)
  POST /hospitals                    병원 등록 {name, phone, open_time?, close_time?, closed_days?, source?} (시간을 안 주면 '모름')
  POST /hospitals/{id}/opt-out       수신거부 등록 {channel?: call(기본)|sms|all} (이후 절대 발신 안 함)
  POST /requests                     문의·예약 요청 만들기 (draft). 본문은 prompt.validate 참고
  POST /requests/{id}/approve        사용자 승인 → 발신 대기열에 넣기
  GET  /requests/{id}                요청 상태와 통화·대화 기록
웹훅
  POST /webhooks/kat                 KAT AI_OUTBOUND 웹훅 (서명 검증)
"""

import hmac
import json
import os
import re
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from dotenv import load_dotenv
from katcloud import Client, WebhookSignatureError, construct_event

from . import db, sms
from .kat import digits
from .prompt import validate
from .worker import KST, Worker, iso

MAX_BODY = 64 * 1024


def make_handler(worker: Worker, token: str, secret: str):
    path_db = worker.cfg["db"]

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, obj) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _raw(self) -> bytes:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ValueError("본문이 너무 큽니다")
            return self.rfile.read(n)

        def _authed(self) -> bool:
            got = self.headers.get("Authorization", "")
            if hmac.compare_digest(got.encode(), f"Bearer {token}".encode()):
                return True
            self._send(401, {"error": "인증이 필요합니다"})
            return False

        def log_message(self, fmt, *args):  # 기본 로그에는 경로만 남김 (본문의 개인정보 제외)
            print(f"[http] {self.command} {self.path} {args[1] if len(args) > 1 else ''}")

        def do_GET(self):
            if not self._authed():
                return
            m = re.fullmatch(r"/requests/(\d+)", self.path)
            if not m:
                return self._send(404, {"error": "없는 경로"})
            req = db.one(path_db, "SELECT * FROM call_requests WHERE id = ?", int(m[1]))
            if not req:
                return self._send(404, {"error": "없는 요청"})
            calls = db.rows(path_db, "SELECT id, kat_request_id, status, analysis_status, transcript, found_by, started_at, ended_at "
                                     "FROM calls WHERE call_request_id = ? ORDER BY id", req["id"])
            for c in calls:
                c["transcript"] = json.loads(c["transcript"]) if c["transcript"] else None
            self._send(200, {**req, "payload": db.payload(req), "calls": calls})

        def do_POST(self):
            try:
                raw = self._raw()
            except ValueError as e:
                return self._send(413, {"error": str(e)})

            if self.path == "/webhooks/kat":
                try:
                    ev = construct_event(raw, self.headers, secret)
                except (WebhookSignatureError, ValueError):
                    return self._send(400, {"error": "서명이 올바르지 않습니다"})
                if ev.get("eventType") == "AI_OUTBOUND" and not ev.get("isTest") and isinstance(ev.get("data"), dict):
                    worker.on_status(ev["data"], datetime.now(timezone.utc))
                if ev.get("eventType") == "MESSAGE_RECEIVED" and not ev.get("isTest") and isinstance(ev.get("data"), dict):
                    got = sms.from_webhook(ev["data"])
                    ref = sms.receive(worker.cfg["db"], *got) if got else None
                    if not ref:  # 보낸 적 없는 번호이거나 재전송: 키만 남긴다 (내용·번호는 출력하지 않음)
                        print(f"MESSAGE_RECEIVED 연결 안 함(우리가 문자 보낸 병원이 아니거나 재전송): data 키 {sorted(ev['data'])}")
                return self._send(200, {"ok": True})

            if not self._authed():
                return
            try:
                data = json.loads(raw or b"{}")
            except ValueError:
                return self._send(400, {"error": "JSON 이 아닙니다"})

            try:
                if self.path == "/hospitals":
                    name, phone = str(data.get("name") or "").strip(), digits(str(data.get("phone") or ""))
                    if not name or not phone.isdigit() or not 9 <= len(phone) <= 11:
                        raise ValueError("name 과 국내 전화번호 phone 이 필요합니다")
                    for k in ("open_time", "close_time"):
                        if k in data and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(data[k])):
                            raise ValueError(f"{k} 는 HH:MM 형식이어야 합니다")
                    if "closed_days" in data and not re.fullmatch(r"[0-6](,[0-6])*|", str(data["closed_days"])):
                        raise ValueError("closed_days 는 0~6 을 쉼표로 구분합니다 (월=0)")
                    closed = {int(x) for x in str(data.get("closed_days", "6")).split(",") if x}
                    known = "open_time" in data or "close_time" in data  # 안 준 영업시간을 지어내지 않는다
                    rows = db.batch(path_db, [("INSERT INTO hospitals (name, phone, source) VALUES (?, ?, ?)", name, phone, str(data.get("source") or "API")),
                                              ("SET @h = LAST_INSERT_ID()",)]
                                    + [("INSERT INTO hospital_hours (hospital_id, weekday, open_time, close_time) VALUES (@h, ?, ?, ?)",
                                        wd, data.get("open_time", "09:00"), data.get("close_time", "18:00")) for wd in range(7) if known and wd not in closed]
                                    + [("SELECT @h AS id",)])
                    return self._send(201, {"id": rows[0]["id"]})

                if m := re.fullmatch(r"/hospitals/(\d+)/opt-out", self.path):
                    if not db.one(path_db, "SELECT id FROM hospitals WHERE id = ?", int(m[1])):
                        return self._send(404, {"ok": False})
                    channel = data.get("channel", "call")
                    if channel not in ("call", "sms", "all"):
                        raise ValueError("channel 은 call, sms, all 중 하나입니다")
                    stmts = [("INSERT INTO contact_optouts (hospital_id, channel, opted_out_at, recorded_by) "
                              "VALUES (?, ?, UTC_TIMESTAMP(), 'api')", int(m[1]), channel)]
                    if channel != "sms":
                        stmts.append(("UPDATE call_requests SET status = 'blocked', note = 'AI 전화 수신거부 병원' "
                                      "WHERE hospital_id = ? AND status IN ('draft', 'queued')", int(m[1])))
                    if channel != "call":
                        stmts.append(("UPDATE hospital_messages SET status = 'canceled' WHERE hospital_id = ? AND status = 'queued'", int(m[1])))
                    db.batch(path_db, stmts)
                    return self._send(200, {"ok": True})

                if self.path == "/requests":
                    req = validate(data, datetime.now(KST).date())
                    if not db.one(path_db, "SELECT id FROM hospitals WHERE id = ?", req["hospital_id"]):
                        raise ValueError("등록되지 않은 병원입니다")
                    cur = db.run(path_db, "INSERT INTO call_requests (hospital_id, payload) VALUES (?, ?)",
                                 req["hospital_id"], json.dumps(req, ensure_ascii=False))
                    return self._send(201, {"id": cur.lastrowid, "status": "draft"})

                if m := re.fullmatch(r"/requests/(\d+)/approve", self.path):
                    cur = db.run(path_db, "UPDATE call_requests SET status = 'queued', approved_at = ?, next_at = NULL, note = NULL "
                                          "WHERE id = ? AND status IN ('draft', 'failed')", iso(datetime.now(timezone.utc)), int(m[1]))
                    if not cur.rowcount:
                        return self._send(409, {"error": "승인할 수 없는 상태입니다 (draft 또는 failed 만 가능)"})
                    return self._send(200, {"id": int(m[1]), "status": "queued"})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            self._send(404, {"error": "없는 경로"})

    return Handler


def main() -> None:
    load_dotenv(Path.cwd() / ".env")
    need = ["KATCLOUD_API_KEY", "KAT_GROUP_ID", "KAT_AGENT_ID", "KAT_CALLER_CHANNEL_ID", "KAT_WEBHOOK_SECRET", "MVP_API_TOKEN"]
    missing = [k for k in need if not os.getenv(k, "").strip()]
    if missing:
        raise SystemExit(f".env 설정이 필요합니다: {', '.join(missing)}")
    live = os.getenv("LIVE_CALLS") == "1"
    cfg = {
        "db": os.getenv("MVP_DB") or "mysql:",  # mysql:<스키마>, 비우면 MYSQL_DATABASE
        "gid": int(os.environ["KAT_GROUP_ID"]),
        "agent_id": int(os.environ["KAT_AGENT_ID"]),
        "channel_id": int(os.environ["KAT_CALLER_CHANNEL_ID"]),
        "time_limit": int(os.getenv("KAT_MAX_CALL_SEC", "180")),
        "wait_sec": int(os.getenv("TRANSCRIPT_WAIT_SEC", "300")),
        # 실발신(LIVE_CALLS=1)이 아니면 ALLOWED_TEST_NUMBERS 로만 발신
        "allowed": None if live else {digits(x) for x in os.getenv("ALLOWED_TEST_NUMBERS", "").split(",") if x.strip()},
    }
    worker = Worker(Client(), cfg)
    stop = threading.Event()

    def loop():
        while not stop.wait(5):
            try:
                worker.tick()
            except Exception as e:
                print(f"[작업자 오류] {e}")

    threading.Thread(target=loop, daemon=True).start()
    host, port = os.getenv("MVP_HOST", "127.0.0.1"), int(os.getenv("MVP_PORT", "8080"))
    print(f"MVP 서버 http://{host}:{port}  ({'실발신' if live else '테스트 모드: 허용 번호만 발신'})")
    try:
        ThreadingHTTPServer((host, port), make_handler(worker, os.environ["MVP_API_TOKEN"], os.environ["KAT_WEBHOOK_SECRET"])).serve_forever()
    except KeyboardInterrupt:
        stop.set()


if __name__ == "__main__":
    main()
