"""에이전트가 공공데이터를 직접 검증하며 확인된 정보를 쌓는다.

관찰(홈페이지를 열어 읽기) → 대조(주소·전화·전문의를 항목마다 비교) → 행동(맞으면 확인, 근거가 분명하면 수정, 애매하면 병원에 물을 것으로 등록)
→ 기억(hospital_checks 에 근거·날짜와 함께 쌓기) → 다음 대상(환자가 본 병원, 확인이 오래된 병원 순).
  - 브라우저와 코드만 쓴다. AI 를 부르지 않으므로 요금이 없다
  - 공공데이터로 들어온 병원만 고친다. 샘플·직접 등록·파트너 병원은 건드리지 않는다
  - 병원이 통화·문자로 직접 알려 준 것은 홈페이지 내용으로 뒤집지 않는다

실행: python -m mvp.verify --setup        표 만들기 (처음 한 번)
      python -m mvp.verify --next 20      우선순위가 높은 병원 20곳 검증 (무료)
      python -m mvp.verify 1500 [1501 …]  그 병원들 다시 검증
      python -m mvp.verify --status       지금까지 얼마나 확인했는지
"""

import os
import re
import sys
import threading
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from . import browser, db, homepage, hospitals, progress
from .registry import SOURCE, phone
from .schedule import KST, iso

AGAIN = timedelta(days=30)   # 확인한 것을 다시 확인하기까지
SOON = timedelta(days=7)     # 확인하지 못한 곳을 다시 볼 때까지
FIELDS = {"homepage": "홈페이지", "address": "주소", "phone": "전화번호", "specialists": "피부과 전문의 수"}
ASK = {"address": "지금 주소와 층이 어떻게 되는지", "phone": "대표 전화번호가 무엇인지", "specialists": "피부과 전문의가 진료하는지"}
MIGRATION = Path(__file__).resolve().parent.parent / "docs" / "migrations" / "2026-12-23_hospital_checks.sql"
TREATS = {"리쥬란": r"리쥬란|rejuran", "울쎄라": r"울쎄라|ulthera", "써마지": r"써마지|thermage", "보톡스": r"보톡스|botox|보[툴튤]리[눔늄]", "필러": r"필러|filler", "레이저 토닝": r"토닝|toning",
          "쥬베룩": r"쥬베룩|juvelook", "스킨부스터": r"스킨\s*부스터", "물광 주사": r"물광", "슈링크": r"슈링크|shurink", "인모드": r"인모드|inmode", "온다": r"온다\s*(리프팅|다이어트)|onda\b",
          "소프웨이브": r"소프웨이브|sofwave", "덴서티": r"덴서티|density", "올리지오": r"올리지오|oligio", "티타늄 리프팅": r"티타늄", "실리프팅": r"실\s*리프팅", "스컬트라": r"스컬트라|sculptra",
          "포텐자": r"포텐자|potenza", "피코 레이저": r"피코|pico", "엑소좀": r"엑소좀", "제모": r"제모(?!\s*효과)",
          "리투오": r"리투오", "셀르디엠": r"셀르디엠", "레디어스": r"레디어스|radiesse", "엘란쎄": r"엘란쎄|ellanse", "프로파운드": r"프로파운드|profound", "세르프": r"세르프",
          "볼뉴머": r"볼뉴머|volnewmer", "텐써마": r"텐써마|10therma", "브이빔": r"브이빔|v-?beam", "LDM": r"\bLDM\b", "실펌": r"실펌", "레티젠": r"레티젠", "스킨바이브": r"스킨바이브|skinvive"}
NUMBER = re.compile(r"(?<![\d-])(?:(0\d{1,2})[)\s.\-]{0,3}(\d{3,4})[\s.\-]{1,3}(\d{4})|(1[568]\d{2})[\s.\-]{1,3}(\d{4}))(?![\d-])")
_busy = threading.Lock()     # 브라우저를 한 번에 하나만 (뒤에서 도는 검증이 PC 를 느리게 하지 않게)


# ---------------------------------------------------------------------------- 대조
def numbers(text: str) -> Counter:
    """페이지에 적힌 대표 전화 후보. 팩스, 휴대폰, 안심번호(050)는 뺀다."""
    out = Counter()
    for ln in text.splitlines():
        for m in NUMBER.finditer(ln):
            before = ln[max(0, m.start() - 12):m.start()]
            if re.search(r"fax|팩스|\bF\s*[.:)]?\s*$", before, re.I):
                continue
            n = phone(m[0])[0]
            if n and not n.startswith(("010", "050")):
                out[n] += 1
    return out


def compare(h: dict, text: str) -> list[dict]:
    """홈페이지 글자와 우리 정보를 항목마다 비교한다. 같은 병원의 사이트라는 것이 확인된 뒤에만 부른다."""
    m, out = homepage.matches(h, text), []
    page = re.sub(r"[ \t]+", " ", text)
    flat = re.sub(r"\s+", " ", page)
    road = re.search(r"([가-힣A-Za-z0-9]+(?:로|길))\s*(\d+(?:-\d+)?)", h["address"])
    if m["address"]:
        near = re.search(re.escape(road[1]) + r"\s*" + re.escape(road[2]) + r"(?!-?\d).{0,60}", flat)
        near = near[0] if near else road[0]
        ours, theirs = set(re.findall(r"(\d+)\s*층", h["address"])), set(re.findall(r"(\d+)\s*층", near))
        moved = ours and theirs and not ours & theirs and not m["unit"]
        out.append({"field": "address", "status": "conflict" if moved else "confirmed", "listed": h["address"], "found": near[:300] if moved else "", "evidence": near})
    else:
        other = [x[0].strip() for x in re.finditer(r"서울(?:특별시|시)?\s?[가-힣]{1,4}구\s[^\n]{0,20}?(?:로|길)\s?\d+[^\n]{0,30}", page)]
        out.append({"field": "address", "status": "conflict" if other else "not_found", "listed": h["address"], "found": " / ".join(dict.fromkeys(other))[:300], "evidence": other[0] if other else ""})
    seen, tel = numbers(text), h["phone"]
    if tel and (tel in seen or m["phone"]):
        out.append({"field": "phone", "status": "confirmed", "listed": tel, "found": "", "evidence": tel})
    elif len(seen) == 1 and m["address"]:  # 주소가 맞고 번호가 하나뿐일 때만 고친다
        n = next(iter(seen))
        ln = next(x for x in text.splitlines() if n in numbers(x))
        out.append({"field": "phone", "status": "corrected", "listed": tel, "found": n, "evidence": ln.strip()[:300]})
    else:
        out.append({"field": "phone", "status": "conflict" if seen else "not_found", "listed": tel, "found": ", ".join(list(seen)[:5]), "evidence": ""})
    return out


def treatments(text: str) -> list[str]:
    """홈페이지에 이름이 나오는 시술. 메뉴에 있다는 뜻이지, 지금 받을 수 있다는 확인은 아니다."""
    return [k for k, pat in TREATS.items() if re.search(pat, text, re.I)]


# ---------------------------------------------------------------------------- 기억
def latest(path: str, hid: int | None = None) -> dict[int, dict[str, dict]]:
    """병원마다 항목별 지금 상태(가장 최근 기록)."""
    where, args = ("WHERE hospital_id = ?", (hid,)) if hid is not None else ("", ())
    out: dict[int, dict] = {}
    for r in db.rows(path, f"SELECT c.* FROM hospital_checks c JOIN (SELECT MAX(id) AS id FROM hospital_checks {where} GROUP BY hospital_id, field) x ON x.id = c.id", *args):
        out.setdefault(r["hospital_id"], {})[r["field"]] = r
    return out


def save(path: str, h: dict, found: list[dict], now: datetime, source: str = "web", url: str = "") -> list[dict]:
    """기록을 쌓고, 고칠 것은 병원 정보도 고친다. 병원이 직접 알려 준 항목은 홈페이지 내용으로 바꾸지 않는다."""
    told = {f for f, r in latest(path, h["id"]).get(h["id"], {}).items() if r["source"] != "web" and now - datetime.fromisoformat(r["checked_at"]) < timedelta(days=180)}
    found, stmts = [f for f in found if source != "web" or f["field"] not in told], []
    for f in found:
        stmts.append(("INSERT INTO hospital_checks (hospital_id, field, status, listed_value, found_value, evidence, source, source_url, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      h["id"], f["field"], f["status"], str(f["listed"])[:300], str(f["found"])[:300], str(f["evidence"])[:500], source, url[:500], iso(now)))
        if f["status"] == "corrected" and f["field"] == "phone":
            stmts.append(("UPDATE hospitals SET phone = ? WHERE id = ? AND source = ? AND phone = ?", f["found"], h["id"], SOURCE, f["listed"]))
        if f["status"] == "corrected" and f["field"] == "address":  # 병원이 직접 알려 준 주소만 여기 온다. 좌표는 옛 주소 것이라 비운다
            stmts.append(("UPDATE hospitals SET address = ?, lat = NULL, lng = NULL WHERE id = ? AND source = ?", f["found"][:300], h["id"], SOURCE))
    if stmts:
        db.batch(path, stmts)
    for f in found:
        if source == "web":
            progress.step("check_" + f["status"], topic=f["field"], page=f["found"] or " ")
    return found


def from_site(path: str, h: dict, site: dict, now: datetime) -> list[dict]:
    """homepage.read_site 결과로 기록한다."""
    if h.get("source") != SOURCE:
        return []
    if not site["same"]:  # 못 열었거나 다른 병원 것: 주소·전화는 판단하지 않는다
        why = "열리지 않음" if site["error"] else "이 병원의 주소·이름·전화를 찾지 못함"
        return save(path, h, [{"field": "homepage", "status": "not_found", "listed": h["homepage"], "found": "", "evidence": why}], now, url=h["homepage"])
    db.run(path, "INSERT INTO hospital_facts (hospital_id, field, value, evidence, source, source_url, checked_at) VALUES (?, '_home', ?, ?, 'web', ?, ?) AS n "
                 "ON DUPLICATE KEY UPDATE value = n.value, evidence = n.evidence, source_url = n.source_url, checked_at = n.checked_at",
           h["id"], h["homepage"], f"{h['name']} / 일치: {', '.join(site['matched'])}", site["proof"][:500], iso(now))
    db.run(path, "INSERT INTO hospital_facts (hospital_id, field, value, evidence, source, source_url, checked_at) VALUES (?, '_treats', ?, '홈페이지에 시술 이름이 나옴', 'web', ?, ?) AS n "
                 "ON DUPLICATE KEY UPDATE value = n.value, source_url = n.source_url, checked_at = n.checked_at", h["id"], ", ".join(treatments(site["text"] + "\n" + site.get("lists", ""))), h["homepage"], iso(now))
    return save(path, h, [{"field": "homepage", "status": "confirmed", "listed": h["homepage"], "found": "", "evidence": "일치: " + ", ".join(site["matched"])},
                          *compare(h, site["text"])], now, url=site["proof"])


def specialists(path: str, h: dict, doctors: str, url: str, now: datetime) -> None:
    """상세 조사에서 찾은 의료진 소개와 공공데이터의 피부과 전문의 수를 비교한다."""
    g = h.get("registry") or {}
    listed = g.get("derm_specialists")
    if h.get("source") != SOURCE or listed is None or not doctors:
        return
    n = sum(bool(re.search(r"피부과\s*전문의", ln)) for ln in doctors.splitlines())
    status = "not_found" if not n else "confirmed" if n == listed else "conflict"
    save(path, h, [{"field": "specialists", "status": status, "listed": f"{listed}명", "found": f"홈페이지에 {n}명" if n else "", "evidence": doctors[:300]}], now, url=url)


def told(path: str, hid: int, field: str, value: str, evidence: str, source: str, now: datetime) -> None:
    """병원이 통화·문자로 직접 답한 것. 가장 믿을 만한 근거다."""
    h = hospitals.get(path, hid)
    listed = {"phone": h["phone"], "address": h["address"], "homepage": h["homepage"]}.get(field, "")
    tel = phone(value)[0] if field == "phone" else ""
    moved = field == "address" and re.search(r"(?:로|길)\s*\d", value) and re.sub(r"\s", "", value) != re.sub(r"\s", "", h["address"])
    status = "corrected" if moved or (tel and tel != h["phone"]) else "confirmed"
    save(path, h, [{"field": field, "status": status, "listed": listed, "found": tel or value, "evidence": evidence}], now, source=source)


# ---------------------------------------------------------------------------- 대상 고르기와 실행
def due(h: dict, checks: dict, now: datetime) -> bool:
    if h.get("source") != SOURCE or h["partner"] or not h["homepage"]:
        return False
    r = checks.get("homepage")
    return not r or now - datetime.fromisoformat(r["checked_at"]) > (AGAIN if r["status"] == "confirmed" else SOON)


def run(path: str, h: dict, now: datetime, viewer=None) -> list[dict]:
    return from_site(path, h, homepage.read_site(h, viewer), now)


def ensure(path: str, h: dict, now: datetime, log=None) -> None:
    if due(h, latest(path, h["id"]).get(h["id"], {}), now):
        with _busy:
            got = run(path, h, now)
        if log:
            log({"verify": h["id"], "checks": [{k: f[k] for k in ("field", "status", "listed", "found")} for f in got]})


def want(path: str, hids: list[int], now: datetime) -> None:
    """환자에게 보인 병원을 먼저 검증하도록 줄 세운다."""
    if hids:
        db.batch(path, [("INSERT INTO verify_queue (hospital_id, asked_at) VALUES (?, ?) ON DUPLICATE KEY UPDATE seen = seen + 1, asked_at = VALUES(asked_at)", i, iso(now)) for i in hids])


def todo(path: str, now: datetime, limit: int) -> list[dict]:
    """검증할 병원: 환자가 많이 본 곳 → 한 번도 안 본 곳 → 오래된 곳."""
    seen = {r["hospital_id"]: r["seen"] for r in db.rows(path, "SELECT hospital_id, seen FROM verify_queue")}
    checks = latest(path)
    hs = [h for h in hospitals.load(path) if due(h, checks.get(h["id"], {}), now)]
    return sorted(hs, key=lambda h: (-seen.get(h["id"], 0), checks.get(h["id"], {}).get("homepage", {}).get("checked_at") or "", h["id"]))[:limit]


def background(path: str, now: datetime) -> int | None:
    """뒤에서 병원 하나를 검증한다. 환자가 본 병원을 먼저 하고, 없으면 나머지를 이어 간다. 할 것이 없거나 이미 도는 중이면 아무 일도 안 한다."""
    if not _busy.acquire(blocking=False):
        return None
    try:
        hs = todo(path, now, 1)
        if not hs:
            return None
        run(path, hs[0], now)
        return hs[0]["id"]
    finally:
        _busy.release()


def view(checks: dict) -> list[dict]:
    """에이전트에게 주는 모양."""
    ko = {"confirmed": "확인됨", "corrected": "공공데이터가 틀려서 고침", "conflict": "공공데이터와 다름. 병원에 물어야 함", "not_found": "확인하지 못함"}
    src = {"web": "병원 홈페이지", "call": "병원 통화", "sms": "병원 문자"}
    where = lambda r: "카카오맵" if "kakao.com" in r["source_url"] else src[r["source"]]
    return [{"item": FIELDS[f], "status": ko[r["status"]], **({"found": r["found_value"]} if r["found_value"] else {}), "source": where(r),
             "checked_on": datetime.fromisoformat(r["checked_at"]).astimezone(KST).date().isoformat()} for f, r in checks.items() if f in FIELDS]


def setup(path: str) -> None:
    sql = re.sub(r"--[^\n]*", "", MIGRATION.read_text(encoding="utf-8"))
    for s in sql.split(";\n"):
        if s.strip():
            db.run(path, s)


def status(path: str) -> str:
    hs = [h for h in hospitals.load(path) if h["source"] == SOURCE]
    n = Counter((f, r["status"]) for c in latest(path).values() for f, r in c.items())
    done = {f for f, _ in n}
    lines = [f"공공데이터 병원 {len(hs)}곳, 홈페이지 주소가 있는 곳 {sum(bool(h['homepage']) for h in hs)}곳"]
    lines += [f"  {name}: 확인됨 {n[f, 'confirmed']}, 고침 {n[f, 'corrected']}, 다름(병원에 물을 것) {n[f, 'conflict']}, 확인 못 함 {n[f, 'not_found']}" for f, name in FIELDS.items() if f in done]
    return "\n".join(lines)


def main(argv: list[str]) -> None:
    from dotenv import load_dotenv
    load_dotenv(Path.cwd() / ".env")
    path, now = os.getenv("MVP_DB") or "mysql:", datetime.now(KST)
    if argv[:1] == ["--setup"]:
        setup(path)
        print("만들었습니다.")
        return
    if argv[:1] == ["--status"]:
        print(status(path))
        return
    if argv[:1] == ["--next"]:
        hs = todo(path, now, int(argv[1]) if len(argv) > 1 else 10)
    else:
        hs = [h for a in argv if (h := hospitals.get(path, int(a))) and h["source"] == SOURCE and h["homepage"]]
    if not hs:
        sys.exit("검증할 병원이 없습니다. " + (__doc__ if not argv else ""))
    viewer = browser.Viewer(key=homepage.KEY, links=homepage.LINK_WORDS)
    try:
        for i, h in enumerate(hs, 1):
            got = run(path, h, datetime.now(KST), viewer)
            print(f"[{i}/{len(hs)}] {h['id']} {h['name']}: " + "; ".join(f"{FIELDS[f['field']]} {f['status']}" + (f" ({f['listed'] or '없음'} → {f['found']})" if f["found"] else "") for f in got), flush=True)
    finally:
        viewer.close()
    print(status(path))


if __name__ == "__main__":
    main(sys.argv[1:])
