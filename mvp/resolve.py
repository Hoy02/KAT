"""병원 정보를 확인될 때까지 끝까지 확인한다.

병원마다 목표는 하나다: 주소와 전화번호가 믿을 만한 근거로 확인되는 것. 한 방법이 안 되면 다음 방법으로 넘어가고, 목표가 채워져야 과제가 닫힌다.
  site      적힌 홈페이지를 열어 대조                          무료
  variants  http↔https, www, 첫 화면 등 주소를 바꿔 열기        무료
  places    네이버·카카오의 공식 장소 검색으로 대조             키 필요
  search    AI 가 웹에서 공식 홈페이지를 찾아 대조              유료. 하루 VERIFY_AI_DAILY 곳까지 (기본 0)
  ask       병원에 문자로 직접 확인하고 답을 반영               문안을 만들고, 운영자가 승인해야 보낸다
모두 써 봤는데 안 되면 정해 둔 날 뒤에 처음부터 다시 한다. 돈이 들거나 병원에 연락하는 단계는 스스로 넘지 않고, 무엇이 있으면 이어지는지 알린다.

실행: python -m mvp.resolve --setup           표 만들기 (처음 한 번)
      python -m mvp.resolve --next 20         할 수 있는 단계를 20번 진행
      python -m mvp.resolve --status          어디까지 됐고 무엇을 기다리는지
      python -m mvp.resolve --asks            병원에 보낼 문안 보기
      python -m mvp.resolve --send 12 15      그 문안을 승인해 보내기 (SMS_MODE=kat 이면 실제 발송)
      python -m mvp.resolve --review          자동으로 해석하지 못한 답장 보기
"""

import json
import os
import re
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from . import browser, db, homepage, hospitals, places, sms, verify
from .registry import SOURCE, phone
from .schedule import KST, iso

GOAL = ("address", "phone")
GOOD = ("confirmed", "corrected")
DAY = timedelta(days=1)
# 단계: 실패한 뒤 다시 해 볼 때까지의 기간
STEPS = {"site": 30 * DAY, "variants": 30 * DAY, "places": 30 * DAY, "search": 90 * DAY, "ask": 60 * DAY}
NAMES = {"scan": "홈페이지에서 시술 이름 모으기", "site": "홈페이지 대조", "variants": "홈페이지 주소를 바꿔 열기", "places": "지도 서비스 대조", "search": "AI 웹 검색", "ask": "병원에 문자로 확인"}
REPLY_WAIT = 3 * DAY       # 답장을 기다리는 기간
MIGRATION = Path(__file__).resolve().parent.parent / "docs" / "migrations" / "2026-12-23_resolve_steps.sql"
YES = re.compile(r"^\W*(네|넵|넹|예|맞|ㅇㅇ|ㅇㅋ|옙|그렇습니다|동일|둘\s*다\s*맞|모두\s*맞|다\s*맞)")
NO = re.compile(r"아니|아닙|다릅|다르|틀|변경|이전|바뀌|이사|폐업|않|안\s")


# ---------------------------------------------------------------------------- 상태
def left(checks: dict) -> list[str]:
    """아직 확인되지 않은 목표."""
    return [f for f in GOAL if checks.get(f, {}).get("status") not in GOOD]


def _log(path: str, hid: int, step: str, result: str, now: datetime, note: str = "", rid: int | None = None) -> None:
    db.run(path, "INSERT INTO resolve_steps (hospital_id, step, result, note, call_request_id, at) VALUES (?, ?, ?, ?, ?, ?)", hid, step, result, note[:1000], rid, iso(now))


def history(path: str, hid: int | None = None) -> dict[int, dict[str, dict]]:
    where, args = ("WHERE hospital_id = ?", (hid,)) if hid is not None else ("", ())
    out: dict[int, dict] = {}
    for r in db.rows(path, f"SELECT s.* FROM resolve_steps s JOIN (SELECT MAX(id) AS id FROM resolve_steps {where} GROUP BY hospital_id, step) x ON x.id = s.id", *args):
        out.setdefault(r["hospital_id"], {})[r["step"]] = r
    return out


def ai_left(path: str, now: datetime) -> int:
    """오늘 더 쓸 수 있는 AI 검색 횟수."""
    start = now.astimezone(KST).replace(hour=0, minute=0, second=0, microsecond=0)
    used = db.one(path, "SELECT COUNT(*) AS n FROM resolve_steps WHERE step = 'search' AND at >= ?", iso(start))["n"]
    cap = os.getenv("VERIFY_AI_DAILY", "0").strip()
    return max(0, (int(cap) if cap.isdigit() else 0) - used)


def _seen(path: str) -> dict[int, int]:
    return {r["hospital_id"]: r["seen"] for r in db.rows(path, "SELECT hospital_id, seen FROM verify_queue")}


def plan(h: dict, checks: dict, steps: dict, now: datetime, ai: int, seen: bool = False) -> tuple[str, str]:
    """(다음 단계, 상태). 상태: ready 지금 할 수 있음, done 끝남, key/budget/approval/reply/review/phone/later 기다리는 것."""
    need = left(checks)
    if not need:  # 다 확인했으면 홈페이지에서 시술 이름까지 모으고 닫는다
        return ("scan", "ready") if h["home_ok"] and h["mentioned"] is None and "scan" not in steps else ("", "done")
    ask = steps.get("ask")
    if ask and ask["result"] == "draft":
        return "ask", "approval"
    if ask and ask["result"] == "unclear":
        return "ask", "review"
    if ask and ask["result"] == "sent" and now - datetime.fromisoformat(ask["at"]) < REPLY_WAIT:
        return "ask", "reply"
    differs = any(checks.get(f, {}).get("status") == "conflict" for f in need)
    unpaid = False
    for step, again in STEPS.items():
        done = steps.get(step)
        if done and now - datetime.fromisoformat(done["at"]) < (DAY if done["result"] == "error" else again):
            continue
        if step in ("site", "variants") and not h["homepage"]:
            continue
        if step == "variants" and checks.get("homepage", {}).get("status") == "confirmed":
            continue
        if step == "places" and not any(places.ready().values()):
            continue  # 키가 없으면 건너뛰고, 상태 화면에서 알린다
        if step == "search":
            if h["home_ok"] or differs:  # 홈페이지를 이미 찾았거나 서로 달라서 막힌 것은 검색으로 풀리지 않는다
                continue
            if not ai and seen:  # 환자가 찾는 병원은 예산을 기다리지 않고 병원에 직접 묻는다
                unpaid = True
                continue
            if not ai:
                return "search", "budget"
        if step == "ask" and (not h["phone"] or h["sms_opted_out"]):
            return "ask", "phone"
        return step, "ready"
    return ("search", "budget") if unpaid else ("", "later")  # 물어도 답이 없으면 남은 방법은 AI 검색


# ---------------------------------------------------------------------------- 단계
def _variants(url: str) -> list[str]:
    u = urlsplit(url)
    host = u.netloc.removeprefix("www.")
    out = [f"{s}://{w}{host}{p}" for p in dict.fromkeys((u.path.rstrip("/"), "")) for s in ("https", "http") for w in ("www.", "")]
    return [x for x in dict.fromkeys(out) if x.rstrip("/") != url.rstrip("/")][:5]


def _try_url(path: str, h: dict, url: str, now: datetime, viewer) -> bool:
    """그 주소를 열어 이 병원 것이면 홈페이지로 저장하고 주소·전화를 대조한다."""
    c = {**h, "homepage": url}
    site = homepage.read_site(c, viewer)
    if not site["same"]:
        return False
    db.run(path, "UPDATE hospitals SET homepage = ? WHERE id = ? AND source = ?", url, h["id"], SOURCE)
    verify.from_site(path, c, site, now)
    return True


def do_site(path, h, now, viewer, client, model):
    verify.run(path, h, now, viewer)
    return ""


def do_variants(path, h, now, viewer, client, model):
    return next((f"{u} 로 열림" for u in _variants(h["homepage"]) if _try_url(path, h, u, now, viewer)), "")


def do_places(path, h, now, viewer, client, model):
    note = []
    if not h["home_ok"] and (url := places.homepage(h)) and _try_url(path, h, url, now, viewer):
        note.append("네이버에 등록된 홈페이지를 열어 확인")
        h = hospitals.get(path, h["id"])
    checks = verify.latest(path, h["id"]).get(h["id"], {})
    if (need := left(checks)) and (p := places.listing(h)):
        same = phone(p["phone"])[0] == h["phone"] if h["phone"] and p["phone"] else None
        rows = [{"field": "address", "status": "confirmed", "listed": h["address"], "found": "", "evidence": "카카오맵에 같은 이름과 주소로 등록됨"}] if "address" in need else []
        if "phone" in need and same is not None:  # 다를 때도 지도의 번호는 저장하지 않고 다르다는 것만 남긴다
            rows.append({"field": "phone", "status": "confirmed" if same else "conflict", "listed": h["phone"], "found": "", "evidence": "카카오맵의 번호와 " + ("같음" if same else "다름")})
        verify.save(path, h, rows, now, url=p["url"])
        note.append("카카오맵과 대조")
    return ", ".join(note)


def do_search(path, h, now, viewer, client, model):
    got = homepage.ensure(path, h, client, model, now, force=True)
    if got["home_ok"]:
        verify.run(path, got, now, viewer)
        return f"{got['homepage']} 를 찾음"
    return ""


def question(h: dict, need: list[str]) -> str:
    """병원이 '네' 한마디로 답할 수 있는 문안. 환자 정보는 없다."""
    items = [f"주소: {h['address']}" for f in need if f == "address"] + [f"대표전화: {h['phone']}" for f in need if f == "phone"]
    return (f"안녕하세요, 외국인 환자에게 병원 정보를 안내하는 My K Clinic입니다. {h['name']} 정보를 정확히 안내하려고 확인드립니다.\n"
            + "\n".join(f"{i}. {x}" for i, x in enumerate(items, 1))
            + "\n모두 맞으면 '네'라고, 다르면 맞는 내용을 답장해 주세요. 안내를 원하지 않으시면 '거부'라고 답해 주세요.")


def do_ask(path, h, now, viewer, client, model):
    need = left(verify.latest(path, h["id"]).get(h["id"], {}))
    _log(path, h["id"], "ask", "draft", now, question(h, need))
    return None  # 기록을 직접 남겼다


DO = {"scan": do_site, "site": do_site, "variants": do_variants, "places": do_places, "search": do_search, "ask": do_ask}


def advance(path: str, h: dict, now: datetime, viewer=None, client=None, model: str = "") -> tuple[str, str]:
    """한 단계 나아간다. (단계, 그 뒤의 상태)"""
    checks, seen = verify.latest(path, h["id"]).get(h["id"], {}), h["id"] in _seen(path)
    step, state = plan(h, checks, history(path, h["id"]).get(h["id"], {}), now, ai_left(path, now) if client else 0, seen)
    if state != "ready":
        return step, state
    try:
        note = DO[step](path, h, now, viewer, client, model)
    except (browser.BrowserError, places.PlacesError) as e:
        _log(path, h["id"], step, "error", now, str(e))
    else:
        if note is not None:
            after = verify.latest(path, h["id"]).get(h["id"], {})
            _log(path, h["id"], step, "helped" if note or len(left(after)) < len(left(checks)) else "no_help", now, note)
    h = hospitals.get(path, h["id"])
    return step, plan(h, verify.latest(path, h["id"]).get(h["id"], {}), history(path, h["id"]).get(h["id"], {}), now, ai_left(path, now) if client else 0, seen)[1]


def todo(path: str, now: datetime, limit: int, ai: int = 0) -> list[dict]:
    """지금 할 수 있는 단계가 있는 병원. 환자가 본 곳, 이미 손댄 곳(거의 끝난 과제) 순."""
    seen = _seen(path)
    checks, steps, out = verify.latest(path), history(path), []
    for h in hospitals.load(path):
        if h["source"] != SOURCE or h["partner"]:
            continue
        step, state = plan(h, checks.get(h["id"], {}), steps.get(h["id"], {}), now, ai, h["id"] in seen)
        if state == "ready":
            out.append((step in ("ask", "scan") and h["id"] not in seen, -seen.get(h["id"], 0), -len(checks.get(h["id"], {})), h["id"], h))
    return [x[-1] for x in sorted(out, key=lambda x: x[:4])[:limit]]


def background(path: str, now: datetime, client=None, model: str = "") -> tuple[int, str, str] | None:
    """뒤에서 한 병원의 한 단계를 진행한다. 이미 도는 중이거나 할 것이 없으면 None."""
    if not verify._busy.acquire(blocking=False):
        return None
    try:
        hs = todo(path, now, 1, ai_left(path, now) if client else 0)
        return (hs[0]["id"], *advance(path, hs[0], now, client=client, model=model)) if hs else None
    finally:
        verify._busy.release()


# ---------------------------------------------------------------------------- 병원에 묻기
def asks(path: str) -> list[dict]:
    steps = history(path)
    return [{"id": s["ask"]["id"], "hospital": hospitals.get(path, hid), "content": s["ask"]["note"]} for hid, s in steps.items() if s.get("ask", {}).get("result") == "draft"]


def send(path: str, ids: list[int], now: datetime, client=None) -> list[tuple[str, str]]:
    """운영자가 고른 문안만 보낸다."""
    out = []
    for a in asks(path):
        if a["id"] not in ids:
            continue
        h = a["hospital"]
        rid = db.run(path, "INSERT INTO call_requests (hospital_id, payload, status, approved_at) VALUES (?, ?, 'sms', UTC_TIMESTAMP())", h["id"],
                     json.dumps({"purpose": "정보 확인", "verify": True}, ensure_ascii=False)).lastrowid
        try:
            r = sms.deliver(path, f"C-{rid}", h["id"], a["content"], now, client)
        except ValueError as e:
            _log(path, h["id"], "ask", "error", now, str(e), rid)
            out.append((h["name"], str(e)))
            continue
        _log(path, h["id"], "ask", "error" if r["status"] == "blocked" else "sent", now, a["content"], rid)
        out.append((h["name"], {"mock": "모의 발송", "sent": "보냄", "queued": f"예약됨 {r.get('send_at', '')}", "blocked": "허용 번호가 아니라 막힘"}.get(r["status"], r["status"])))
    return out


def heard(path: str, rid: int, content: str, now: datetime) -> str | None:
    """정보 확인 문자에 온 답장을 반영한다. 다른 문의의 답장이면 None. 분명히 알 수 있는 것만 저장하고, 아니면 사람이 보게 남긴다."""
    r = db.one(path, "SELECT hospital_id, payload FROM call_requests WHERE id = ?", rid)
    if not r or not db.payload(r).get("verify"):
        return None
    h, said = hospitals.get(path, r["hospital_id"]), content.strip()
    need = left(verify.latest(path, h["id"]).get(h["id"], {}))
    if re.search(r"거부|보내지\s*마|연락하지\s*마|수신\s*거절", said):
        db.run(path, "INSERT INTO contact_optouts (hospital_id, channel, opted_out_at, recorded_by) VALUES (?, 'all', UTC_TIMESTAMP(), 'sms')", h["id"])
        _log(path, h["id"], "ask", "dropped", now, "병원이 연락을 거부함", rid)
        return "dropped"
    if YES.search(said) and not NO.search(said) and len(said) <= 40 and not verify.numbers(said):
        for f in need:
            verify.told(path, h["id"], f, h[f], said, "sms", now)
        _log(path, h["id"], "ask", "answered", now, said, rid)
        return "answered"
    tel, road = verify.numbers(said), re.search(r"(?:서울[가-힣]*\s*)?(?:[가-힣]{1,4}구\s*)?[가-힣A-Za-z0-9]+(?:로|길)\s*\d+(?:-\d+)?[^\n]*", said)
    if "phone" in need and len(tel) == 1:
        verify.told(path, h["id"], "phone", next(iter(tel)), said, "sms", now)
    if "address" in need and road:
        verify.told(path, h["id"], "address", re.sub(r"\s*(?:입니다|이에요|예요|이고요?|로\s*이전.*)\W*$", "", road[0]).strip(), said, "sms", now)
    done = not left(verify.latest(path, h["id"]).get(h["id"], {}))
    _log(path, h["id"], "ask", "answered" if done else "unclear", now, said, rid)
    return "answered" if done else "unclear"


# ---------------------------------------------------------------------------- 상태 보기
def report(path: str, now: datetime, ai: int) -> dict:
    checks, steps, seen = verify.latest(path), history(path), _seen(path)
    return Counter(plan(h, checks.get(h["id"], {}), steps.get(h["id"], {}), now, ai, h["id"] in seen)[1] for h in hospitals.load(path) if h["source"] == SOURCE and not h["partner"])


def status(path: str, now: datetime, ai: int) -> str:
    n = report(path, now, ai)
    text = {"done": "주소·전화 확인 끝", "ready": "스스로 이어서 진행할 수 있음", "approval": "병원에 보낼 문안이 승인을 기다림 (--asks 로 보고 --send 로 보내기)", "reply": "병원 답장을 기다림",
            "budget": "AI 검색 차례 (유료. .env 의 VERIFY_AI_DAILY 에 하루 몇 곳까지 할지 넣으면 이어짐)", "review": "답장을 사람이 봐야 함 (--review)",
            "phone": "연락할 번호가 없음", "later": "다 해 봤고 다음 확인 날을 기다림"}
    lines = [f"공공데이터 병원 {sum(n.values())}곳"] + [f"  {t}: {n[k]}곳" for k, t in text.items() if n[k]]
    miss = [k for k, ok in places.ready().items() if not ok]
    if miss:
        lines.append(f"  지도 서비스 키가 없어 건너뜀: {', '.join(miss)} (넣으면 유료 검색 전에 먼저 확인)")
    return "\n".join(lines)


def setup(path: str) -> None:
    for s in re.sub(r"--[^\n]*", "", MIGRATION.read_text(encoding="utf-8")).split(";\n"):
        if s.strip():
            db.run(path, s)


def main(argv: list[str]) -> None:
    from dotenv import load_dotenv
    load_dotenv(Path.cwd() / ".env")
    from .agent import DEFAULT_MODEL
    path, now = os.getenv("MVP_DB") or "mysql:", datetime.now(KST)
    if argv[:1] == ["--setup"]:
        setup(path)
        print("만들었습니다.")
    elif argv[:1] == ["--asks"]:
        for a in asks(path):
            print(f"[{a['id']}] {a['hospital']['name']} ({a['hospital']['phone']})\n{a['content']}\n")
    elif argv[:1] == ["--send"]:
        for name, r in send(path, [int(x) for x in argv[1:] if x.isdigit()], now):
            print(f"{name}: {r}")
    elif argv[:1] == ["--review"]:
        for hid, s in history(path).items():
            if s.get("ask", {}).get("result") == "unclear":
                print(f"{hospitals.get(path, hid)['name']} (id {hid}): {s['ask']['note']}")
    elif argv[:1] == ["--next"]:
        ai = ai_left(path, now)
        client = None
        if ai:
            import anthropic
            client = anthropic.Anthropic()
        model = os.getenv("HOURS_MODEL") or os.getenv("AGENT_MODEL", "").strip() or DEFAULT_MODEL
        viewer = browser.Viewer(key=homepage.KEY, links=homepage.LINK_WORDS)
        try:
            for _ in range(int(argv[1]) if len(argv) > 1 else 10):
                now = datetime.now(KST)
                hs = todo(path, now, 1, ai_left(path, now) if client else 0)
                if not hs:
                    print("지금 스스로 할 수 있는 일이 없습니다.")
                    break
                step, state = advance(path, hs[0], now, viewer, client, model)
                print(f"{hs[0]['id']} {hs[0]['name']}: {NAMES[step]} → {state}", flush=True)
        finally:
            viewer.close()
        print(status(path, datetime.now(KST), ai))
    else:
        print(status(path, now, ai_left(path, now)))


if __name__ == "__main__":
    main(sys.argv[1:])
