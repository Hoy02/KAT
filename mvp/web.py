"""AI 에이전트 웹 테스트 콘솔: 브라우저에서 대화하며 툴 호출·결과·판단 요약을 확인한다.

실행: python -m mvp.web   →  http://localhost:5173 (환자 쪽 테스트 콘솔), /admin (파트너 병원 관리자)
  - 대화 루프는 CLI(mvp.agent)와 같은 run_turn 을 쓴다. 회원마다 대화가 따로 저장된다 (assistant.py). agent_logs/users/ 에는 툴 이름과 오류 여부만 남는다
  - place_inquiry_call 은 화면의 승인 카드에서 승인해야 MVP 발신 대기열에 들어간다
"""

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anthropic

from . import assistant, auth, db, followup, images, mission, partner, resolve, retention, sms, users
from .agent import make_ctx, run_turn, undo_sent, user_message
from .agent_data import SAMPLE_PATIENT
from .worker import KST

STATIC = Path(__file__).resolve().parent / "web"
FILES = {"/": ("index.html", "text/html"), "/app.css": ("app.css", "text/css"), "/app.js": ("app.js", "text/javascript"),
         "/admin": ("admin.html", "text/html"), "/admin.css": ("admin.css", "text/css"), "/admin.js": ("admin.js", "text/javascript"),
         "/tokens.css": ("tokens.css", "text/css"), "/base.css": ("base.css", "text/css")}
LOGS = Path("agent_logs") / "users"  # 회원별 개발 기록 (대화 내용은 없음)
APPROVAL_TIMEOUT = 600  # 초. 승인 카드에 답이 없으면 거절로 처리
EVENT_POLL = 2          # 초. 병원 응답·통화 결과를 확인하는 주기
VERIFY_EVERY = 15       # 초. 뒤에서 병원 하나를 검증하고 쉬는 시간
ONLINE = 60              # 초. 이 안에 화면이 확인한 회원에게만 먼저 말을 건다 (안 보는 동안 온 소식은 다시 들어오면 알린다)
EVENT_TRIES = 2         # 실패하면 한 번 더 시도하고 그만둔다


class Session:
    """회원 한 사람의 비서. 대화·승인·진행 상태가 회원마다 따로 있고, 말은 암호화해 DB 에 남는다 (assistant.py).
    같은 회원이 여러 기기로 들어오면 같은 대화를 본다."""

    def __init__(self, hub: "Hub", uid: int):
        self.hub, self.user_id = hub, uid
        self.lock = threading.Lock()
        self.events: list[dict] = []
        self.busy = False
        self.answer = threading.Event()
        self.approved, self.options = False, {}
        self.seen_at = 0.0       # 화면이 마지막으로 확인한 시각 (켜 둔 사람에게만 먼저 말을 건다)
        self.cid: int | None = None
        self.messages: list = []
        self.ctx = {**hub.ctx, "approve": self.approve, "user_id": uid, "escalations": [], "log": self.log,
                    "patient": users.profile(users.get(hub.ctx["db"], uid))}
        self.open(assistant.latest(hub.ctx["db"], uid))

    def log(self, rec: dict) -> None:
        """개발용 기록. 대화 내용과 툴 인자는 적지 않는다: 내용은 암호화된 대화 저장소에만 있다."""
        if "tool" in rec:
            rec = {"tool": rec["tool"], "is_error": rec.get("is_error")}
        elif not any(k.endswith("_research") or k == "verify" for k in rec):  # 병원 조사 기록은 공개 정보라 그대로
            rec = {"what": list(rec)}
        LOGS.mkdir(parents=True, exist_ok=True)
        with (LOGS / f"{self.user_id}.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "conversation": self.cid, **rec}, ensure_ascii=False) + "\n")

    def open(self, cid: int | None) -> None:
        """저장된 대화를 이어서 연다. None 이면 새 대화 (첫 말을 할 때 만들어진다)."""
        evs = assistant.events(self.ctx["db"], self.user_id, cid) if cid else []
        with self.lock:
            self.cid, self.events = cid if evs else None, evs
        self.messages = assistant.history(evs)
        self.ctx.update(escalations=[], conversation_id=self.cid)
        undo_sent(self.ctx)
        if evs and evs[-1]["kind"] != "done":  # 답하는 도중에 서버가 꺼진 대화: 눌러도 소용없는 승인 버튼을 닫는다
            last = next((e["kind"] for e in reversed(evs) if e["kind"] in ("approve", "approved", "declined")), None)
            if last == "approve":
                self.emit("declined")
            self.emit("done")

    def emit(self, kind: str, text: str = "", **extra) -> None:
        with self.lock:
            if self.cid is None:
                self.cid = self.ctx["conversation_id"] = assistant.start(self.ctx["db"], self.user_id)
            ev = {"seq": len(self.events), "at": round(time.time(), 1), "kind": kind, "text": text, **extra}
            self.events.append(ev)
            try:
                assistant.add(self.ctx["db"], self.cid, ev)
            except Exception as e:  # 저장에 실패해도 대화는 이어 간다
                print(f"대화 저장 실패: {type(e).__name__}")

    def approve(self, h: dict, req: dict) -> bool:
        if time.monotonic() - self.seen_at > ONLINE:  # 화면을 보고 있지 않다: 기다려도 답할 수 없으니 승인받지 않은 것으로
            return False
        self.answer.clear()
        self.options = {}
        if "task" in req:
            self.emit("approve", hospital=h["name"], phone=h["phone"], task=req["task"])
        elif "sms" in req:  # 병원 문자 발송 확인
            self.emit("approve", hospital=h["name"], phone=h["phone"], sms=req["sms"], send_at=req.get("send_at"))
        else:
            self.emit("approve", hospital=h["name"], phone=h["phone"], procedure=req["procedure"],
                      purpose=req["purpose"], slots=req["slots"], dial_at=req.get("dial_at"), fallback_sms=req.get("fallback_sms"))
        ok = self.answer.wait(APPROVAL_TIMEOUT) and self.approved
        if ok and "task" in req:  # 카드에서 고른 허용 범위. 고르지 않은 것은 허락하지 않은 것
            req["task"].update({k: self.options.get(k) is True for k in ("allow_call", "share_phone")})
        self.emit("approved" if ok else "declined")
        return ok

    def turn(self, text: str, kind: str = "user") -> bool:
        self.ctx["today"] = self.ctx["clock"]().date()  # 시계를 앞당겼으면 오늘 날짜도 따라간다
        self.ctx["log"]({kind: text})
        before = len(self.messages)
        try:
            self.ctx["event"] = kind == "event"
            self.ctx["briefing"] = " / ".join(filter(None, (mission.briefing(self.ctx["db"], self.user_id), assistant.briefing(self.ctx["db"], self.user_id, self.cid))))
            self.messages.append({"role": "user", "content": user_message(self.ctx, text)})
            run_turn(self.hub.client, self.messages, self.ctx, self.emit)
            return True
        except anthropic.AuthenticationError:
            self.emit("fail", "Anthropic 인증에 실패했습니다. .env 의 ANTHROPIC_API_KEY 를 확인하고 서버를 다시 시작하세요.")
        except anthropic.APIStatusError as e:
            self.emit("fail", f"API 오류 ({e.status_code}): {e.message}")
        except anthropic.APIConnectionError:
            self.emit("fail", "네트워크 오류로 응답을 받지 못했습니다. 다시 보내 주세요.")
        except Exception as e:  # 툴 안의 예상 못 한 오류도 화면에 보이게
            self.emit("fail", f"처리 중 오류: {e}")
        finally:
            self.emit("done")
            self.busy = False
        del self.messages[before:]  # 이번 턴을 되돌려 같은 말을 다시 보낼 수 있게
        undo_sent(self.ctx)
        return False

    def pump(self) -> bool:
        """이 회원의 처리 안 된 이벤트 하나로 비서를 깨운다. 대화 중이면 다음 주기로 미룬다."""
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

    def set_patient(self, d) -> str | None:
        """웹에서 바꾼 프로필을 검증해 회원 정보에 저장한다. 오류 문구를 돌려주거나 None."""
        try:
            p = users.clean(d)
        except ValueError as e:
            return str(e)
        users.update(self.ctx["db"], self.user_id, p)
        self.ctx["patient"] = p  # 다음 메시지부터 [상황] 줄·전화 요청에 쓰인다
        return None


class Hub:
    """로그인한 회원들의 비서를 모아 둔다. 요청마다 쿠키로 그 회원의 Session 만 꺼낸다."""

    def __init__(self):
        self.ctx, _ = make_ctx(None)
        self.offset = timedelta(0)  # 테스트 시계: 모든 회원에게 함께 적용된다 (MVP 서버의 발신 시각은 실제 시계)
        self.ctx.setdefault("clock", lambda: datetime.now(KST) + self.offset)
        self.client = self.ctx["client"] = anthropic.Anthropic()  # 툴이 영업시간 조사에도 쓴다
        self.lock, self.sessions = threading.Lock(), {}

    def of(self, uid: int) -> Session:
        with self.lock:
            if uid not in self.sessions:
                self.sessions[uid] = Session(self, uid)
            return self.sessions[uid]

    def by_token(self, token) -> Session | None:
        uid = auth.member(self.ctx["db"], token) if token else None
        return self.of(uid) if uid else None

    def online(self) -> list[Session]:
        with self.lock:
            return [s for s in self.sessions.values() if time.monotonic() - s.seen_at < ONLINE]

    def watch(self) -> None:
        swept = 0.0
        while True:
            time.sleep(EVENT_POLL)
            try:
                if time.monotonic() - swept > 600 or not swept:  # 기한이 지난 화면 캡처를 지운다
                    swept = time.monotonic()
                    images.purge(self.ctx["db"])
                followup.tick(self.ctx["db"], self.ctx["clock"]())
                if os.getenv("SMS_MODE") != "kat":  # 모의 문자는 여기서 테스트 시계로, 실제 문자는 mvp.server 작업자만 보낸다
                    sms.flush(self.ctx["db"], self.ctx["clock"]())
                mission.tick(self.ctx["db"], self.ctx["clock"]())
                away = [self.of(u) for u in mission.waiting_members(self.ctx["db"], EVENT_TRIES)]  # 맡긴 예약은 화면을 닫아도 이어 간다
                for s in {id(s): s for s in [*self.online(), *away]}.values():  # 회원마다 따로: 한 사람의 답이 오래 걸려도 다른 사람은 기다리지 않는다
                    if not s.busy and db.next_event(self.ctx["db"], s.user_id, EVENT_TRIES):
                        threading.Thread(target=s.pump, daemon=True).start()
            except Exception as e:  # DB 잠김 등: 다음 주기에 다시
                print(f"이벤트 처리 오류: {e}")


def verify_loop(hub: Hub) -> None:
    """공공데이터 병원을 확인될 때까지 뒤에서 한 단계씩 진행한다. 환자가 본 병원이 먼저다. VERIFY_BACKGROUND=0 이면 끔.
    유료 AI 검색은 VERIFY_AI_DAILY 로 정한 만큼만 하고, 병원에 보내는 문자는 문안만 만든다."""
    while True:
        time.sleep(VERIFY_EVERY)
        try:
            if not any(s.busy for s in list(hub.sessions.values())):
                resolve.background(hub.ctx["db"], datetime.now(KST), hub.client, os.getenv("HOURS_MODEL") or hub.ctx["model"])
        except Exception as e:  # DB·브라우저 오류: 다음 차례에 다시
            print(f"검증 오류: {e}")


def make_handler(hub: Hub):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code: int, body, ctype="application/json", cookie: str | None = None, member: str | None = None):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            if cookie is not None:  # 관리자 세션: 스크립트가 읽지 못하고 다른 사이트 요청에는 실리지 않게
                self.send_header("Set-Cookie", f"admin={cookie}; HttpOnly; SameSite=Strict; Path=/api/admin; Max-Age={auth.SESSION_TTL if cookie else 0}")
            if member is not None:  # 회원 로그인 유지. 빈 문자열이면 지운다
                self.send_header("Set-Cookie", f"member={member}; HttpOnly; SameSite=Strict; Path=/api; Max-Age={auth.MEMBER_DAYS * 86400 if member else 0}")
            self.send_header("Content-Type", ctype if ctype.startswith("image/") else f"{ctype}; charset=utf-8")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def body(self) -> dict:
            limit = 20_000
            if re.fullmatch(r"/api/admin/\d+/photos", self.path) and self.staff():  # 사진 올리기만, 로그인한 병원만 크게 받는다
                limit = images.MAX_UPLOAD * 4 // 3 + 2000
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > limit:  # 읽지 않은 본문을 다음 요청으로 착각하지 않게 연결을 끊는다
                    self.close_connection = True
                d = json.loads(self.rfile.read(n) or b"{}") if 0 < n <= limit else {}
                return d if isinstance(d, dict) else {}
            except (ValueError, json.JSONDecodeError):
                return {}

        def token(self) -> str | None:
            c = SimpleCookie(self.headers.get("Cookie", "")).get("member")
            return c.value if c else None

        def me(self) -> Session | None:
            """이 요청을 보낸 회원의 비서. 로그인하지 않았으면 None."""
            return hub.by_token(self.token())

        def staff(self) -> dict | None:
            c = SimpleCookie(self.headers.get("Cookie", "")).get("admin")
            st = auth.staff_session(c.value if c else None)
            return {**st, "ip": self.client_address[0]} if st else None

        def admin(self, method: str, path: str, q: dict, d: dict):
            """/api/admin: 로그인·로그아웃은 누구나, 나머지는 병원 관리자 세션이 있어야 한다."""
            if path == "/api/admin/login" and method == "POST":
                try:
                    token = auth.login_staff(hub.ctx["db"], d.get("email"), d.get("password"), self.client_address[0])
                except ValueError as e:
                    return self.send(401, {"error": str(e)})
                return self.send(200, {"hospital_id": auth.staff_session(token)["hospital_id"]}, cookie=token)
            if path == "/api/admin/partners" and method == "GET":  # 가입 화면의 병원 목록
                return self.send(200, {"hospitals": [{"id": h["id"], "name": h["name"]} for h in partner.partners(hub.ctx["db"])]})
            if path == "/api/admin/signup" and method == "POST":
                if d.get("password") != d.get("password_confirm"):
                    return self.send(400, {"error": "비밀번호와 비밀번호 확인이 다릅니다"})
                try:
                    auth.create_staff(hub.ctx["db"], d.get("hospital_id"), d.get("email"), d.get("password"), ip=self.client_address[0])
                    token = auth.login_staff(hub.ctx["db"], d.get("email"), d.get("password"), self.client_address[0])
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
            r = partner.handle_admin(method, path, q, d, hub.ctx["db"], staff)
            return self.send(*r) if r else self.send(404, {"error": "없는 경로"})

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path in FILES:
                name, ctype = FILES[path]
                return self.send(200, (STATIC / name).read_bytes(), ctype)
            if m := re.fullmatch(r"/photos/(\d{1,18})", path):  # 파트너 병원이 공개용으로 올린 사진
                jpeg = images.photo(hub.ctx["db"], int(m[1]))
                return self.send(200, jpeg, "image/jpeg") if jpeg else self.send(404, {"error": "없는 사진"})
            q = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
            if path.startswith("/api/admin/"):
                return self.admin("GET", path, q, {})
            s = self.me()
            if path.startswith("/api/captures/"):
                jpeg = images.capture(hub.ctx["db"], path.rsplit("/", 1)[1]) if s else None
                return self.send(200, jpeg, "image/jpeg") if jpeg else self.send(404, {"error": "만료됐거나 없는 화면"})
            if path == "/api/state":
                patient = s.ctx["patient"] if s else SAMPLE_PATIENT
                return self.send(200, {"now": hub.ctx["clock"]().strftime("%Y-%m-%d %H:%M"), "shifted": hub.offset > timedelta(0),
                                       "model": hub.ctx["model"], "effort": os.getenv("AGENT_EFFORT", "medium"), "patient": patient,
                                       "user": {"id": s.user_id, "name": patient["name"], "returning": bool(assistant.listing(hub.ctx["db"], s.user_id, 1))} if s else None,
                                       # JavaScript 키는 브라우저에 노출되는 용도 (카카오 콘솔에 등록한 도메인에서만 동작)
                                       "kakao_js_key": os.getenv("KAKAO_JS_KEY", "").strip()})
            if path == "/api/bookings":
                return self.send(200, {**partner.my_bookings(hub.ctx["db"], s.user_id), "tasks": mission.listing(hub.ctx["db"], s.user_id)} if s else {"bookings": [], "calls": [], "waitlist": [], "tasks": []})
            if path == "/api/events":
                if not s:
                    return self.send(200, {"events": [], "busy": False, "conversation": None})
                s.seen_at = time.monotonic()
                since = int(q["since"]) if q.get("since", "").isdigit() else 0
                with s.lock:
                    return self.send(200, {"events": s.events[since:], "busy": s.busy, "conversation": s.cid})
            if path == "/api/me":  # 내 비서: 지난 대화와 기억
                if not s:
                    return self.send(401, {"error": "로그인이 필요합니다"})
                return self.send(200, {"current": s.cid, "conversations": assistant.listing(hub.ctx["db"], s.user_id), "memories": assistant.memories(hub.ctx["db"], s.user_id),
                                       "retain_days": retention.days("CHAT_RETAIN_DAYS")})
            self.send(404, {"error": "없는 경로"})

        def do_POST(self):
            d = self.body()
            if self.path.startswith("/api/admin/"):
                return self.admin("POST", self.path, {}, d)
            path_db = hub.ctx["db"]
            if self.path in ("/api/signup", "/api/login"):
                try:
                    if self.path == "/api/signup":
                        uid = users.create(path_db, d.get("patient"), d.get("consents"), d.get("password"))["id"]
                    else:
                        uid = auth.login_member(path_db, d.get("email"), d.get("password"), self.client_address[0])["id"]
                except ValueError as e:
                    return self.send(400 if self.path == "/api/signup" else 401, {"error": str(e)})
                auth.close_member(path_db, self.token())
                return self.send(200, {"user": {"id": uid, "name": hub.of(uid).ctx["patient"]["name"]}}, member=auth.open_member(path_db, uid))
            if self.path == "/api/logout":
                auth.close_member(path_db, self.token())
                return self.send(200, {"ok": True}, member="")
            s = self.me()
            if not s:  # 아래는 모두 본인 것만 다루므로 로그인이 있어야 한다
                return self.send(401, {"error": "먼저 가입하거나 로그인하세요"})
            if self.path == "/api/chat":
                text = str(d.get("text") or "").strip()[:2000]
                if not text:
                    return self.send(400, {"error": "메시지가 비어 있습니다"})
                with s.lock:
                    if s.busy:
                        return self.send(409, {"error": "에이전트가 아직 답하는 중입니다"})
                    s.busy = True
                s.emit("user", text)
                threading.Thread(target=s.turn, args=(text,), daemon=True).start()
                return self.send(200, {"ok": True})
            if self.path == "/api/approve":
                s.options = d["options"] if isinstance(d.get("options"), dict) else {}
                s.approved = d.get("yes") is True
                s.answer.set()
                return self.send(200, {"ok": True})
            if self.path == "/api/patient":
                if s.busy:
                    return self.send(409, {"error": "답하는 중에는 바꿀 수 없습니다"})
                err = s.set_patient({**SAMPLE_PATIENT, "email": s.ctx["patient"]["email"]} if d.get("default") is True else d.get("patient"))
                return self.send(400, {"error": err}) if err else self.send(200, {"patient": s.ctx["patient"]})
            if self.path in ("/api/reset", "/api/conversations/open", "/api/conversations/delete"):  # 새 대화 / 지난 대화 열기 / 지우기
                if s.busy:
                    return self.send(409, {"error": "답하는 중에는 바꿀 수 없습니다"})
                cid = d.get("id")
                if self.path != "/api/reset" and not assistant.owns(path_db, s.user_id, cid):
                    return self.send(404, {"error": "없는 대화입니다"})
                if self.path.endswith("/delete"):
                    assistant.delete(path_db, s.user_id, cid)
                    if cid == s.cid:
                        s.open(None)
                else:
                    s.open(None if self.path == "/api/reset" else cid)
                return self.send(200, {"ok": True})
            if self.path == "/api/memories/delete":
                done = assistant.forget_all(path_db, s.user_id) if d.get("all") is True else assistant.forget(path_db, s.user_id, d.get("id"))
                return self.send(200, {"ok": True}) if done else self.send(404, {"error": "없는 기억입니다"})
            if self.path == "/api/sim/hospital-sms":  # 테스트 콘솔 전용: 병원 답장이 온 것처럼
                ref, content = str(d.get("ref") or "").strip(), str(d.get("content") or "")
                last = db.one(path_db, "SELECT m.phone FROM hospital_messages m JOIN call_requests r ON r.id = m.call_request_id "
                                       "WHERE m.ref = ? AND m.direction = 'out' AND r.user_id = ? ORDER BY m.id DESC LIMIT 1", ref, s.user_id)
                if not last:
                    return self.send(400, {"error": "이 회원이 병원에 문자를 보낸 C- 요청이 아닙니다"})
                if not content.strip():
                    return self.send(400, {"error": "문자 내용을 넣어 주세요"})
                return self.send(200, {"ref": sms.receive(path_db, last["phone"], content)})
            if self.path == "/api/clock":
                if d.get("reset") is True:
                    hub.offset = timedelta(0)
                else:
                    h = d.get("add_hours")
                    if not isinstance(h, int) or not 0 < h <= 24 * 14 or hub.offset + timedelta(hours=h) > timedelta(days=60):
                        return self.send(400, {"error": "add_hours 는 1~336 사이 정수입니다 (최대 60일 앞)"})
                    hub.offset += timedelta(hours=h)
                return self.send(200, {"now": hub.ctx["clock"]().strftime("%Y-%m-%d %H:%M"), "shifted": hub.offset > timedelta(0)})
            self.send(404, {"error": "없는 경로"})

    return H


def main() -> None:
    hub = Hub()
    port = int(os.getenv("WEB_PORT", "5173"))
    # HTTPS 가 아니고 테스트 기능(시계·문자 흉내)이 있으므로 내 PC 에서만 열리게 127.0.0.1 에 묶는다
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(hub))
    threading.Thread(target=hub.watch, daemon=True).start()
    if os.getenv("VERIFY_BACKGROUND") != "0":
        threading.Thread(target=verify_loop, args=(hub,), daemon=True).start()
    print(f"에이전트 테스트 콘솔: http://localhost:{port}  (모델 {hub.ctx['model']})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
