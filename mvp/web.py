"""AI 에이전트 웹 테스트 콘솔: 브라우저에서 대화하며 툴 호출·결과·판단 요약을 확인한다.

실행: python -m mvp.web   →  http://localhost:5173 (환자 쪽 테스트 콘솔), /admin (파트너 병원 관리자)
  - 대화 루프는 CLI(mvp.agent)와 같은 run_turn 을 쓴다. 툴 호출 로그도 agent_logs/ 에 남는다
  - place_inquiry_call 은 화면의 승인 카드에서 승인해야 MVP 발신 대기열에 들어간다
"""

import json
import os
import threading
import time
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anthropic

from . import auth, db, followup, partner, resolve, sms, users
from .agent import make_ctx, run_turn, user_message
from .agent_data import SAMPLE_PATIENT
from .worker import KST

STATIC = Path(__file__).resolve().parent / "web"
FILES = {"/": ("index.html", "text/html"), "/app.css": ("app.css", "text/css"), "/app.js": ("app.js", "text/javascript"),
         "/admin": ("admin.html", "text/html"), "/admin.css": ("admin.css", "text/css"), "/admin.js": ("admin.js", "text/javascript"),
         "/tokens.css": ("tokens.css", "text/css"), "/base.css": ("base.css", "text/css")}
APPROVAL_TIMEOUT = 600  # 초. 승인 카드에 답이 없으면 거절로 처리
EVENT_POLL = 2          # 초. 병원 응답·통화 결과를 확인하는 주기
VERIFY_EVERY = 15       # 초. 뒤에서 병원 하나를 검증하고 쉬는 시간
EVENT_TRIES = 2         # 실패하면 한 번 더 시도하고 그만둔다


class Session:
    """shortcut: 브라우저 탭 하나를 위한 단일 세션, 여러 사람이 동시에 쓰려면 세션 id 별로 분리"""

    def __init__(self):
        self.lock = threading.Lock()
        self.events: list[dict] = []
        self.busy = False
        self.answer = threading.Event()
        self.approved = False
        self.ctx, self.log_file = make_ctx(self.approve)
        # 테스트 시계: 리마인더·경과 확인을 기다리지 않고 보려고 앞당길 수 있다 (MVP 서버의 발신 시각은 실제 시계)
        self.offset = timedelta(0)
        self.ctx.setdefault("clock", lambda: datetime.now(KST) + self.offset)
        self.client = self.ctx["client"] = anthropic.Anthropic()  # 툴이 영업시간 조사에도 쓴다
        self.messages: list = []
        self.user_id = None  # 로그인한 회원. 없으면 가입 화면을 보여 주고 대화를 받지 않는다

    def emit(self, kind: str, text: str = "", **extra) -> None:
        with self.lock:
            self.events.append({"seq": len(self.events), "at": round(time.time(), 1), "kind": kind, "text": text, **extra})

    def approve(self, h: dict, req: dict) -> bool:
        self.answer.clear()
        if "sms" in req:  # 병원 문자 발송 확인
            self.emit("approve", hospital=h["name"], phone=h["phone"], sms=req["sms"], send_at=req.get("send_at"))
        else:
            self.emit("approve", hospital=h["name"], phone=h["phone"], procedure=req["procedure"],
                      purpose=req["purpose"], slots=req["slots"], dial_at=req.get("dial_at"), fallback_sms=req.get("fallback_sms"))
        ok = self.answer.wait(APPROVAL_TIMEOUT) and self.approved
        self.emit("approved" if ok else "declined")
        return ok

    def turn(self, text: str, kind: str = "user") -> bool:
        self.ctx["today"] = self.ctx["clock"]().date()  # 시계를 앞당겼으면 오늘 날짜도 따라간다
        self.ctx["log"]({kind: text})
        before = len(self.messages)
        self.messages.append({"role": "user", "content": user_message(self.ctx, text)})
        try:
            run_turn(self.client, self.messages, self.ctx, self.emit)
            return True
        except anthropic.AuthenticationError:
            self.emit("fail", "Anthropic 인증에 실패했습니다. .env 의 ANTHROPIC_API_KEY 를 확인하고 서버를 다시 시작하세요.")
            del self.messages[before:]
            self.ctx.pop("_sent_patient", None)
        except anthropic.APIStatusError as e:
            self.emit("fail", f"API 오류 ({e.status_code}): {e.message}")
            del self.messages[before:]  # 이번 턴을 되돌려 같은 말을 다시 보낼 수 있게
            self.ctx.pop("_sent_patient", None)
        except anthropic.APIConnectionError:
            self.emit("fail", "네트워크 오류로 응답을 받지 못했습니다. 다시 보내 주세요.")
            del self.messages[before:]
            self.ctx.pop("_sent_patient", None)
        except Exception as e:  # 툴 안의 예상 못 한 오류도 화면에 보이게
            self.emit("fail", f"처리 중 오류: {e}")
            del self.messages[before:]
            self.ctx.pop("_sent_patient", None)
        finally:
            self.busy = False
            self.emit("done")
        return False

    def pump(self) -> bool:
        """로그인한 회원의 처리 안 된 이벤트 하나로 에이전트를 깨운다. 환자와 대화 중이면 다음 주기로 미룬다."""
        path = self.ctx["db"]
        ev = db.next_event(path, self.user_id, EVENT_TRIES)
        if not ev:
            return False
        with self.lock:
            if self.busy:
                return False
            self.busy = True
        db.run(path, "UPDATE agent_events SET attempts = attempts + 1 WHERE id = ?", ev["id"])
        self.emit("event", ev["summary"])
        if self.turn(f"[시스템 이벤트] {ev['summary']}\n{ev['detail']}", kind="event"):
            db.run(path, "UPDATE agent_events SET handled_at = UTC_TIMESTAMP() WHERE id = ?", ev["id"])
        return True

    def watch(self) -> None:
        while True:
            time.sleep(EVENT_POLL)
            try:
                followup.tick(self.ctx["db"], self.ctx["clock"]())
                if os.getenv("SMS_MODE") != "kat":  # 모의 문자는 여기서 테스트 시계로, 실제 문자는 mvp.server 작업자만 보낸다
                    sms.flush(self.ctx["db"], self.ctx["clock"]())
                self.pump()
            except Exception as e:  # DB 잠김 등: 다음 주기에 다시
                print(f"이벤트 처리 오류: {e}")

    def set_patient(self, d) -> str | None:
        """웹에서 바꾼 환자 프로필을 검증해 반영(로그인했으면 회원 정보도 수정). 오류 문구를 돌려주거나 None."""
        try:
            p = users.clean(d)
        except ValueError as e:
            return str(e)
        if self.user_id is not None:
            users.update(self.ctx["db"], self.user_id, p)
        self.ctx["patient"] = p  # 다음 메시지부터 [상황] 줄·전화 요청에 쓰인다
        self.ctx["log"]({"patient": p})
        return None

    def login(self, uid) -> str | None:
        """이 콘솔의 환자를 그 회원으로 바꾼다. 비밀번호 확인(auth.login_member)이나 가입 직후에만 부른다.
        shortcut: 콘솔 하나에 회원 한 명(단일 세션), 여러 사람이 동시에 쓰려면 회원 세션을 쿠키로 분리"""
        u = users.get(self.ctx["db"], uid) if isinstance(uid, int) else None
        if not u:
            return "없는 회원입니다"
        self.reset()  # 다른 회원의 대화가 섞이지 않게
        self.user_id = u["id"]
        self.ctx.update(user_id=u["id"], patient=users.profile(u))
        self.ctx["log"]({"login": u["id"]})
        return None

    def logout(self) -> None:
        self.reset()
        self.user_id = None
        self.ctx.update(user_id=None, patient=dict(SAMPLE_PATIENT))

    def reset(self) -> None:
        self.messages.clear()
        self.ctx.update(escalations=[])  # 예약은 DB 에 남는다
        self.ctx.pop("_sent_patient", None)
        with self.lock:
            self.events.clear()


def verify_loop(s: Session) -> None:
    """공공데이터 병원을 확인될 때까지 뒤에서 한 단계씩 진행한다. 환자가 본 병원이 먼저다. VERIFY_BACKGROUND=0 이면 끔.
    유료 AI 검색은 VERIFY_AI_DAILY 로 정한 만큼만 하고, 병원에 보내는 문자는 문안만 만든다."""
    while True:
        time.sleep(VERIFY_EVERY)
        try:
            if not s.busy and (got := resolve.background(s.ctx["db"], datetime.now(KST), s.client, os.getenv("HOURS_MODEL") or s.ctx["model"])):
                s.ctx["log"]({"resolve": got})
        except Exception as e:  # DB·브라우저 오류: 다음 차례에 다시
            print(f"검증 오류: {e}")


def make_handler(s: Session):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code: int, body, ctype="application/json", cookie: str | None = None):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            if cookie is not None:  # 관리자 세션: 스크립트가 읽지 못하고 다른 사이트 요청에는 실리지 않게
                self.send_header("Set-Cookie", f"admin={cookie}; HttpOnly; SameSite=Strict; Path=/api/admin; Max-Age={auth.SESSION_TTL if cookie else 0}")
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def body(self) -> dict:
            try:
                n = int(self.headers.get("Content-Length") or 0)
                d = json.loads(self.rfile.read(n) or b"{}") if 0 < n <= 20_000 else {}
                return d if isinstance(d, dict) else {}
            except (ValueError, json.JSONDecodeError):
                return {}

        def staff(self) -> dict | None:
            c = SimpleCookie(self.headers.get("Cookie", "")).get("admin")
            st = auth.staff_session(c.value if c else None)
            return {**st, "ip": self.client_address[0]} if st else None

        def admin(self, method: str, path: str, q: dict, d: dict):
            """/api/admin: 로그인·로그아웃은 누구나, 나머지는 병원 관리자 세션이 있어야 한다."""
            if path == "/api/admin/login" and method == "POST":
                try:
                    token = auth.login_staff(s.ctx["db"], d.get("email"), d.get("password"), self.client_address[0])
                except ValueError as e:
                    return self.send(401, {"error": str(e)})
                return self.send(200, {"hospital_id": auth.staff_session(token)["hospital_id"]}, cookie=token)
            if path == "/api/admin/partners" and method == "GET":  # 가입 화면의 병원 목록
                return self.send(200, {"hospitals": [{"id": h["id"], "name": h["name"]} for h in partner.partners(s.ctx["db"])]})
            if path == "/api/admin/signup" and method == "POST":
                if d.get("password") != d.get("password_confirm"):
                    return self.send(400, {"error": "비밀번호와 비밀번호 확인이 다릅니다"})
                try:
                    auth.create_staff(s.ctx["db"], d.get("hospital_id"), d.get("email"), d.get("password"), ip=self.client_address[0])
                    token = auth.login_staff(s.ctx["db"], d.get("email"), d.get("password"), self.client_address[0])
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
                return self.send(200, {"hospital_id": auth.staff_session(token)["hospital_id"]}, cookie=token)
            if path == "/api/admin/logout" and method == "POST":
                c = SimpleCookie(self.headers.get("Cookie", "")).get("admin")
                auth.logout_staff(c.value if c else None)
                return self.send(200, {"ok": True}, cookie="")
            staff = self.staff()
            if not staff:
                return self.send(401, {"error": "병원 관리자 로그인이 필요합니다", "login": True})
            r = partner.handle_admin(method, path, q, d, s.ctx["db"], staff)
            return self.send(*r) if r else self.send(404, {"error": "없는 경로"})

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path in FILES:
                name, ctype = FILES[path]
                return self.send(200, (STATIC / name).read_bytes(), ctype)
            if path == "/api/state":
                return self.send(200, {"now": s.ctx["clock"]().strftime("%Y-%m-%d %H:%M"), "shifted": s.offset > timedelta(0),
                                       "model": s.ctx["model"], "effort": os.getenv("AGENT_EFFORT", "medium"),
                                       "log_file": str(s.log_file), "patient": s.ctx["patient"],
                                       "user": {"id": s.user_id, "name": s.ctx["patient"]["name"]} if s.user_id is not None else None,
                                       # JavaScript 키는 브라우저에 노출되는 용도 (카카오 콘솔에 등록한 도메인에서만 동작)
                                       "kakao_js_key": os.getenv("KAKAO_JS_KEY", "").strip()})
            q = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
            if path.startswith("/api/admin/"):
                return self.admin("GET", path, q, {})
            if path == "/api/bookings":
                if s.user_id is None:
                    return self.send(200, {"bookings": [], "calls": [], "waitlist": []})
                return self.send(200, partner.my_bookings(s.ctx["db"], s.user_id))
            if path == "/api/events":
                try:
                    since = int(q.get("since", 0))
                except ValueError:
                    since = 0
                with s.lock:
                    events = s.events[since:]
                return self.send(200, {"events": events, "busy": s.busy})
            self.send(404, {"error": "없는 경로"})

        def do_POST(self):
            d = self.body()
            if self.path.startswith("/api/admin/"):
                return self.admin("POST", self.path, {}, d)
            if self.path == "/api/chat":
                text = str(d.get("text") or "").strip()[:2000]
                if not text:
                    return self.send(400, {"error": "메시지가 비어 있습니다"})
                if s.user_id is None:
                    return self.send(401, {"error": "먼저 가입하거나 회원을 고르세요"})
                with s.lock:
                    if s.busy:
                        return self.send(409, {"error": "에이전트가 아직 답하는 중입니다"})
                    s.busy = True
                s.emit("user", text)
                threading.Thread(target=s.turn, args=(text,), daemon=True).start()
                return self.send(200, {"ok": True})
            if self.path == "/api/approve":
                s.approved = d.get("yes") is True
                s.answer.set()
                return self.send(200, {"ok": True})
            if self.path == "/api/patient":
                if s.busy:
                    return self.send(409, {"error": "답하는 중에는 바꿀 수 없습니다"})
                err = s.set_patient(dict(SAMPLE_PATIENT) if d.get("default") is True else d.get("patient"))
                return self.send(400, {"error": err}) if err else self.send(200, {"patient": s.ctx["patient"]})
            if self.path in ("/api/signup", "/api/login", "/api/logout"):
                if s.busy:
                    return self.send(409, {"error": "답하는 중에는 바꿀 수 없습니다"})
                if self.path == "/api/logout":
                    s.logout()
                    return self.send(200, {"ok": True})
                try:
                    if self.path == "/api/signup":
                        uid = users.create(s.ctx["db"], d.get("patient"), d.get("consents"), d.get("password"))["id"]
                    else:
                        uid = auth.login_member(s.ctx["db"], d.get("email"), d.get("password"), self.client_address[0])["id"]
                except ValueError as e:
                    return self.send(400 if self.path == "/api/signup" else 401, {"error": str(e)})
                err = s.login(uid)
                return self.send(400, {"error": err}) if err else self.send(200, {"user": {"id": s.user_id, "name": s.ctx["patient"]["name"]}})
            if self.path == "/api/sim/hospital-sms":  # 테스트 콘솔 전용: 병원 답장이 온 것처럼
                ref, content = str(d.get("ref") or "").strip(), str(d.get("content") or "")
                last = db.one(s.ctx["db"], "SELECT m.phone FROM hospital_messages m JOIN call_requests r ON r.id = m.call_request_id "
                                           "WHERE m.ref = ? AND m.direction = 'out' AND r.user_id = ? ORDER BY m.id DESC LIMIT 1", ref, s.user_id)
                if s.user_id is None or not last:
                    return self.send(400, {"error": "이 회원이 병원에 문자를 보낸 C- 요청이 아닙니다"})
                if not content.strip():
                    return self.send(400, {"error": "문자 내용을 넣어 주세요"})
                return self.send(200, {"ref": sms.receive(s.ctx["db"], last["phone"], content)})
            if self.path == "/api/clock":
                if d.get("reset") is True:
                    s.offset = timedelta(0)
                else:
                    h = d.get("add_hours")
                    if not isinstance(h, int) or not 0 < h <= 24 * 14 or s.offset + timedelta(hours=h) > timedelta(days=60):
                        return self.send(400, {"error": "add_hours 는 1~336 사이 정수입니다 (최대 60일 앞)"})
                    s.offset += timedelta(hours=h)
                s.ctx["log"]({"clock_offset_hours": s.offset.total_seconds() / 3600})
                return self.send(200, {"now": s.ctx["clock"]().strftime("%Y-%m-%d %H:%M"), "shifted": s.offset > timedelta(0)})
            if self.path == "/api/reset":
                if s.busy:
                    return self.send(409, {"error": "답하는 중에는 초기화할 수 없습니다"})
                s.reset()
                return self.send(200, {"ok": True})
            self.send(404, {"error": "없는 경로"})

    return H


def main() -> None:
    s = Session()
    port = int(os.getenv("WEB_PORT", "5173"))
    # 인증이 없으므로 내 PC 에서만 열리게 127.0.0.1 에 묶는다
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(s))
    threading.Thread(target=s.watch, daemon=True).start()
    if os.getenv("VERIFY_BACKGROUND") != "0":
        threading.Thread(target=verify_loop, args=(s,), daemon=True).start()
    print(f"에이전트 테스트 콘솔: http://localhost:{port}  (모델 {s.ctx['model']}, 로그 {s.log_file})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
