"""병원이 말한 가격(홈페이지 가격은 prices.py 가 넣음)을 기억하고(price_quotes), 답이 다 찼는지 판정한다.

에이전트가 낸 값을 그대로 믿지 않는다. 금액·샷 수·부가세는 병원과 나눈 통화·문자에 실제로 있는지 코드로 확인한다.
다음 환자에게도 보이는 정보라서 환자 이름·연락처는 저장하지 않고, 확인일과 만료일을 함께 둔다.
"완료"는 CHECKLIST 의 항목이 모두 찬 것이다. 빈칸이 남으면 병원에 한 번만 더 묻고, 그래도 비면 '확인 못 함'으로 둔다.
"""

import json
import re
from datetime import date, datetime, time, timedelta

from . import db
from .schedule import KST, iso

KEEP = timedelta(days=30)       # 병원이 기한을 말하지 않은 가격을 다시 쓰는 기간
KEEP_MAX = timedelta(days=90)   # 병원이 더 긴 기한을 말해도 이보다 오래 믿지 않는다

# 항목: (화면 이름, 병원에 물을 내용, 문자에 그 질문이 들어 있는지 보는 단어)
ITEMS = {
    "amount": ("총액", "총 가격이 얼마인지", r"가격|비용|얼마|금액|총액"),
    "shots": ("샷 수", "그 가격이 몇 샷 기준인지", r"샷"),
    "vat": ("부가세", "부가세가 포함된 가격인지", r"부가세|부가가치세|VAT"),
    "extra": ("추가 비용", "마취 크림이나 진료비 같은 추가 비용이 따로 있는지", r"추가|마취|진료비|상담비"),
}
CHECKLIST = {"울쎄라": ("amount", "shots", "vat", "extra")}  # 시술별로 꼭 확인할 항목. 시술을 늘릴 때 여기에 더한다
PRICE_ASK = re.compile(ITEMS["amount"][2])

_NUM = {c: i for i, c in enumerate("영일이삼사오육칠팔구")} | {"륙": 6}
_UNIT = {"십": 10, "백": 100, "천": 1000}
_N = r"[\d.영일이삼사오육륙칠팔구십백천]+"


def kind(procedure: str) -> str | None:
    """질문표가 있는 시술이면 그 이름 ('울쎄라 프라임 300샷' → '울쎄라')."""
    name = re.sub(r"\s", "", procedure or "")
    return next((k for k in CHECKLIST if k in name), None)


def variant(proc: str, name: str) -> str:
    """기종·부위 표기를 하나로 맞춘다: '울쎄라피프라임', 'Ultherapy PRIME' → '울쎄라 프라임'. 구별할 것이 없으면 ''."""
    name = re.sub(r"\s+", " ", name or "").strip()
    if proc != "울쎄라":
        return name[:40]
    part = next((p for p, pat in (("아이", r"아이|눈가|eye"), ("목", r"(^|[^가-힣])목|넥|neck"), ("이마", r"이마"), ("바디", r"바디|body")) if re.search(pat, name, re.I)), "")
    prime = bool(re.search(r"프라임|prime", name, re.I))
    return f"{part} 울쎄라{' 프라임' if prime else ''}".strip() if part or prime else ""


# ---------------------------------------------------------------------------- 한국어 숫자
def _small(s: str) -> float | None:
    """만 아래 숫자: '130', '1.5', '백삼십', '1백30', '5천'."""
    total, buf = 0.0, ""
    for c in s + "$":
        if c.isdigit() or c == ".":
            buf += c
        elif c in _NUM:
            buf += str(_NUM[c])
        else:
            try:
                n = float(buf) if buf else None
            except ValueError:
                return None
            buf = ""
            if c == "$":
                return total + (n or 0)
            total += (1 if n is None else n) * _UNIT[c]


def amounts(text: str) -> set[int]:
    """글에 나온 금액(원). '130만 원', '1,320,000원', '백삼십이만 오천원', '130에서 150만 원'."""
    t, out = re.sub(r"[\s,]", "", text), set()
    for man, rest in re.findall(rf"({_N})만({_N})?", t):
        a, b = _small(man), _small(rest) if rest else 0
        if a is not None and b is not None:
            out |= {round(a * 10000), round(a * 10000 + b)}
    for won in re.findall(rf"({_N})원", t):
        if (a := _small(won)) is not None:
            out.add(round(a))
    for low in re.findall(rf"({_N})(?:만원?)?(?:에서|부터|~|-|사이){_N}만", t):
        if (a := _small(low)) is not None:
            out.add(round(a * 10000))
    return out - {0}


def shot_counts(text: str) -> set[int]:
    return {round(n) for s in re.findall(rf"({_N})샷", re.sub(r"[\s,]", "", text)) if (n := _small(s))}


# ---------------------------------------------------------------------------- 병원과 나눈 말
def talk(path: str, req_id: int) -> list[tuple[str, str]]:
    """그 문의에서 오간 말 전부, 순서대로 [('병원' | '우리', 말)]."""
    out = []
    for c in db.rows(path, "SELECT transcript FROM calls WHERE call_request_id = ? AND transcript IS NOT NULL ORDER BY id", req_id):
        out += [("우리" if ln.get("role") == "agent" else "병원", str(ln.get("text") or "")) for ln in json.loads(c["transcript"])]
    for m in db.rows(path, "SELECT direction, content FROM hospital_messages WHERE call_request_id = ? AND status IN ('mock', 'sent', 'received') "
                           "ORDER BY id", req_id):
        out.append(("병원" if m["direction"] == "in" else "우리", m["content"]))
    return out


def _squash(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def _spoken(lines: list[tuple[str, str]], quotes: list[str]) -> list[tuple[str, str]]:
    """각 문구를 말한 병원의 말과 바로 앞 우리 말. 병원이 하지 않은 말이면 ValueError."""
    out = []
    for q in quotes:
        hits = [(t, lines[i - 1][1] if i and lines[i - 1][0] == "우리" else "") for i, (who, t) in enumerate(lines)
                if who == "병원" and _squash(q) and _squash(q) in _squash(t)]
        if not hits:
            raise ValueError(f"병원이 한 말이 아닙니다: {q[:60]}. 통화·문자 기록에서 병원이 말한 문구를 그대로 옮기세요")
        out += hits
    return out


def _vat_ok(vat: str, spoken: list[tuple[str, str]]) -> bool:
    """병원이 부가세를 그렇게 말했는지. '네'처럼 짧은 답은 바로 앞 우리 질문과 함께 본다."""
    word = re.compile(ITEMS["vat"][2], re.I)
    for said, asked in spoken:
        own = bool(word.search(said))
        if not own and not (word.search(asked) and not re.search(r"추가|마취|진료비|얼마|몇샷", _squash(asked))):  # 여러 가지를 물은 데 대한 '네'는 근거가 아님
            continue
        out = bool(re.search(r"별도|따로|불포함|미포함|제외|안포함|포함(이|은|되지|돼지)?(안|않|아니)|추가로|붙|exclu|notinclu", _squash(said), re.I))
        inc = bool(re.search(r"포함|inclu", re.sub(r"불포함|미포함|안포함|포함(이|은|되지|돼지)?(안|않|아니)|notinclu", "", _squash(said), flags=re.I), re.I))
        if not out and not inc:  # 말만으로는 모름: 우리 질문이 한 가지만 물었을 때의 '네'
            ask = _squash(asked)
            yes = re.match(r"(네|예|맞|그렇)", _squash(said)) and not re.search(r"아니", said)
            both = "포함" in ask and re.search(r"별도|따로", ask)
            if not yes or both:
                continue
            inc, out = "포함" in ask, bool(re.search(r"별도|따로", ask))
        if (vat == "included" and inc) or (vat == "excluded" and out):
            return True
    return False


_MONTH = {"일": 1, "이": 2, "삼": 3, "사": 4, "오": 5, "유": 6, "육": 6, "칠": 7, "팔": 8, "구": 9, "시": 10, "십": 10, "십일": 11, "십이": 12}


def _until_ok(d: date, text: str, today: date) -> bool:
    """병원이 그 달을 기한으로 말했는지."""
    t = _squash(text)
    said = {int(m) if m.isdigit() else _MONTH.get(m) for m in re.findall(r"(\d{1,2}|십[일이]?|[일이삼사오유육칠팔구시])월", t)}
    said |= {int(m) for m in re.findall(r"(?<!\d)(\d{1,2})[/.]\d{1,2}(?!\d)", t)}
    return d.month in said or (d.month == today.month and bool(re.search(r"이번달|이달|월말|오늘|이번주", t))) or (d.month == 12 and "연말" in t)


def _clean(s: str, patient: dict) -> str:
    """다음 환자에게도 쓰이는 정보라 환자 이름과 연락처를 지운다."""
    for k in ("name", "name_en", "email", "messenger", "phone"):
        if v := str(patient.get(k) or "").strip():
            s = re.sub(re.escape(v), "○○", s, flags=re.I)
    return re.sub(r"\+?\d[\d\- ]{7,}\d|\S+@\S+", "○○", s).strip()


# ---------------------------------------------------------------------------- 저장·조회
def _won(v, field: str) -> int | None:
    if v is None:
        return None
    if type(v) is not int or not 1000 <= v <= 100_000_000:
        raise ValueError(f"{field} 는 원 단위 숫자입니다 (예: 1300000)")
    return v


def _live(path: str, hid: int, proc: str, now: datetime) -> list[dict]:
    """아직 쓸 수 있는 가격. 같은 구성(샷 수·기종)은 최근에 들은 것만."""
    out = {}
    for r in db.rows(path, "SELECT q.* FROM price_quotes q JOIN procedures p ON p.id = q.procedure_id "
                           "WHERE q.hospital_id = ? AND p.name_ko = ? ORDER BY q.checked_at, q.id", hid, proc):
        out[r["shots"], r["variant"]] = r  # 만료된 것도 넣어야, 새로 들은 값이 만료된 뒤 옛 값이 되살아나지 않는다
    return [r for r in out.values() if datetime.fromisoformat(r["expires_at"]) > now]


def missing(row: dict | None, proc: str) -> list[str]:
    have = {"amount": "amount_min", "shots": "shots", "vat": "vat", "extra": "extra_cost"}
    return [i for i in CHECKLIST[proc] if not (row and row[have[i]])]


def record(path: str, req: dict, inp: dict, patient: dict, now: datetime) -> dict:
    """병원이 말한 가격을 확인해 저장한다. req 는 {id, hospital_id, procedure}. 근거가 없으면 ValueError."""
    proc = kind(req["procedure"])
    if not proc:
        raise ValueError(f"가격 질문표가 있는 시술({', '.join(CHECKLIST)})만 저장합니다. 다른 시술은 record_call_outcome 의 price 에 적으세요")
    lines = talk(path, req["id"])
    quotes = inp.get("quotes")
    if not isinstance(quotes, list) or not quotes or not all(isinstance(q, str) and q.strip() for q in quotes):
        raise ValueError("quotes 에 병원이 말한 문구를 그대로 넣으세요")
    spoken = _spoken(lines, quotes)
    said = "\n".join(t for t, _ in spoken)

    low, high = _won(inp.get("amount_min"), "amount_min"), _won(inp.get("amount_max"), "amount_max")
    if high and not low:
        low, high = high, None
    if bad := [v for v in (low, high) if v and v not in amounts(said)]:
        raise ValueError(f"quotes 의 병원 말에 없는 금액입니다: {', '.join(f'{v:,}원' for v in bad)}. 계산하거나 짐작하지 말고 병원이 말한 금액만 넣으세요")
    if low and not high and re.search(r"만?원?(부터|이상)", _squash(said)) and any(low in amounts(x) for x in re.findall(r"[^.,!?\n]*(?:부터|이상)", said)):
        raise ValueError("'~부터'는 정해진 가격이 아니라 저장하지 않습니다. 사용자에게는 병원이 말한 그대로 시작 가격이라고 알리세요")
    if low and high and high < low:
        raise ValueError("amount_max 가 amount_min 보다 작습니다")
    high = None if high == low else high
    shots = inp.get("shots")
    if shots is not None and (type(shots) is not int or shots not in shot_counts("\n".join(t for _, t in lines))):
        raise ValueError("통화·문자에 나오지 않은 샷 수입니다. 병원과 나눈 말에 없으면 비우세요")
    vat = inp.get("vat")
    if vat is not None and (vat not in ("included", "excluded") or not _vat_ok(vat, spoken)):
        raise ValueError("병원이 부가세 포함·별도를 그렇게 말하지 않았습니다. 분명하지 않으면 vat 를 비우세요")
    extra = str(inp.get("extra_cost") or "").strip()[:200] or None
    if extra:
        about = re.compile(ITEMS["extra"][2])
        only = lambda asked: about.search(asked) and not re.search(r"부가세|얼마인|몇샷|총가격", _squash(asked))  # 추가 비용만 물은 데 대한 답
        if not any(about.search(t) or only(asked) for t, asked in spoken) or amounts(extra) - amounts(said):
            raise ValueError("quotes 에 추가 비용에 대한 병원 답이 없거나 병원이 말하지 않은 금액이 있습니다. 분명하지 않으면 extra_cost 를 비우세요")
        extra = _clean(extra, patient)
    kind_name = str(inp.get("variant") or "").strip()
    if kind_name and _squash(kind_name) not in _squash("".join(t for _, t in lines)):
        raise ValueError("통화·문자에 나오지 않은 기종입니다. variant 를 비우세요")
    model = variant(proc, kind_name)
    until, valid = now + KEEP, None
    if inp.get("valid_until"):
        try:
            d = date.fromisoformat(str(inp["valid_until"]))
        except ValueError:
            raise ValueError("valid_until 은 YYYY-MM-DD 형식이어야 합니다")
        if d < now.astimezone(KST).date() or not _until_ok(d, said, now.astimezone(KST).date()):
            raise ValueError("quotes 의 병원 말에 그 기한이 없습니다. valid_until 을 비우세요")
        valid = d.isoformat()
        until = min(datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=KST), now + KEEP_MAX)

    st = state(path, req["id"])
    want = shots or req.get("shots")
    rows = [r for r in _live(path, req["hospital_id"], proc, now) if (not model or r["variant"] in ("", model))
            and (r["shots"] == want or (r["id"] in st["ids"] and (shots is None or r["shots"] is None)))]
    same = next((r for r in rows if (r["shots"], r["variant"]) == (want, model)), rows[0] if len(rows) == 1 else None)
    if low is None and not (same and same["amount_min"]):
        raise ValueError("어느 가격에 대한 답인지 알 수 없습니다: " + ", ".join(f"{r['shots']}샷 {r['variant']}" for r in rows) + ". shots 와 variant 를 넣으세요" if len(rows) > 1
                         else "아직 저장한 가격이 없습니다. 병원이 말한 금액(amount_min)과 함께 저장하세요")
    evidence = _clean(" / ".join(quotes), patient)
    by_sms = any(_squash(quotes[0]) in _squash(m["content"]) for m in db.rows(
        path, "SELECT content FROM hospital_messages WHERE call_request_id = ? AND direction = 'in'", req["id"]))
    source = "sms" if by_sms else "call"
    if same and (low is None or (low, high) == (same["amount_min"], same["amount_max"])):  # 같은 가격: 새로 들은 것만 채운다
        # 병원이 이번에 새로 금액을 말한 것이 아니면(예전 문구를 다시 낸 것이면) 확인일·만료일을 늘리지 않는다
        again = low in amounts("\n".join([t for who, t in lines if who == "병원"][st["heard"]:]))
        if not valid and same["valid_until"]:  # 금액이 같다고 확인해 줬을 뿐이면 이미 아는 이벤트 기한은 그대로다
            valid = same["valid_until"]
            until = min(until, datetime.combine(date.fromisoformat(valid), time(23, 59, 59), KST))
        checked = iso(now) if again else same["checked_at"]
        expires = iso(until) if again or inp.get("valid_until") else same["expires_at"]
        qid = same["id"]
        db.run(path, "UPDATE price_quotes SET shots = ?, variant = ?, vat = ?, extra_cost = ?, evidence = ?, valid_until = ?, checked_at = ?, expires_at = ?, source = ? WHERE id = ?",
               shots or same["shots"], model or same["variant"], vat or same["vat"], extra or same["extra_cost"],
               f"{evidence} / {same['evidence']}"[:1000], valid, checked, expires, source if again else same["source"], qid)
    else:
        for r in rows:  # 홈페이지 가격과 다르게 말했으면 병원의 말이 맞다
            if r["source"] == "web":
                db.run(path, "UPDATE price_quotes SET expires_at = ? WHERE id = ?", iso(now), r["id"])
        qid = db.run(path, "INSERT INTO price_quotes (hospital_id, procedure_id, shots, variant, amount_min, amount_max, vat, extra_cost, evidence, source, "
                           "call_request_id, valid_until, checked_at, expires_at) SELECT ?, id, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ? FROM procedures WHERE name_ko = ?",
                     req["hospital_id"], shots, model, low, high, vat, extra, evidence[:1000], source, req["id"],
                     valid, iso(now), iso(until), proc).lastrowid
    _set_state(path, req["id"], {**st, "ids": sorted({*st["ids"], qid}), "heard": sum(who == "병원" for who, _ in lines)})
    return db.one(path, "SELECT * FROM price_quotes WHERE id = ?", qid)


def state(path: str, req_id: int) -> dict:
    """이 문의에서 저장한 가격(ids), 저장할 때까지 들은 병원 말의 수(heard), 빈칸을 한 번 더 물었는지(asked)."""
    r = db.one(path, "SELECT quote_state FROM call_requests WHERE id = ?", req_id)
    return {"ids": [], "heard": 0, "asked": False, **(json.loads(r["quote_state"]) if r and r["quote_state"] else {})}


def _set_state(path: str, req_id: int, st: dict) -> None:
    db.run(path, "UPDATE call_requests SET quote_state = ? WHERE id = ?", json.dumps(st), req_id)


def view(row: dict, proc: str) -> dict:
    """에이전트에게 보여 줄 모양. 근거 문구, 어느 환자의 문의였는지, 우리가 정한 재확인 날짜(expires_at)는
    넣지 않는다: 재확인 날짜를 주면 병원이 약속한 유효 기간처럼 안내한다."""
    lack = missing(row, proc)
    day = lambda s: datetime.fromisoformat(s).astimezone(KST).date().isoformat()
    out = {"procedure": proc, "variant": row["variant"] or None, "shots": row["shots"], "amount_min": row["amount_min"], "amount_max": row["amount_max"],
           "vat": {"included": "포함", "excluded": "별도"}.get(row["vat"], "확인 안 됨"), "extra_cost": row["extra_cost"] or "확인 안 됨",
           "checked_on": day(row["checked_at"]), "hospital_said_valid_until": row["valid_until"] or "말하지 않음", "source": {"call": "병원 통화", "sms": "병원 문자", "web": "병원 홈페이지"}[row["source"]],
           "complete": not lack, "missing": [ITEMS[i][0] for i in lack]}
    if row["source"] == "web":
        out["source_url"] = row["source_url"]
    if row["vat"] == "excluded":
        out["amount_with_vat"] = [round(v * 1.1) for v in (row["amount_min"], row["amount_max"]) if v]
    return out


def progress(v: dict) -> str:
    """화면에 보여 줄 확인 상태: 'E피부과 울쎄라 가격 확인: 총액 ✓ · 부가세 확인 전'."""
    return f"{v['hospital']} {v['procedure']} 가격 확인: " + " · ".join(
        f"{ITEMS[i][0]} {'확인 전' if ITEMS[i][0] in v['missing'] else '✓'}" for i in CHECKLIST[v["procedure"]])


def known(path: str, hid: int, now: datetime) -> list[dict]:
    """그 병원에서 확인한, 아직 만료되지 않은 가격."""
    return [view(r, p) for p in CHECKLIST for r in _live(path, hid, p, now)]


def find(path: str, hid: int, proc: str, shots: int | None, now: datetime) -> dict | None:
    """환자가 원하는 구성의 가격. 샷 수를 말하지 않았으면 가장 많이 채워진 것. 눈가·목 같은 부위별 가격은 뒤로."""
    rows = [r for r in _live(path, hid, proc, now) if shots is None or r["shots"] == shots]
    return min(rows, key=lambda r: (r["variant"] not in ("", "울쎄라 프라임"), len(missing(r, proc))), default=None)


# ---------------------------------------------------------------------------- 완료 판정
def to_ask(path: str, hid: int, procedure: str, shots: int | None, now: datetime) -> list[str] | None:
    """병원에 물어야 할 빈칸. 질문표가 없는 시술이면 None."""
    proc = kind(procedure)
    if not proc:
        return None
    lack = missing(find(path, hid, proc, shots, now), proc)
    return [i for i in lack if not (i == "shots" and shots)]


def listed(path: str, hid: int, procedure: str, shots: int | None, now: datetime) -> str | None:
    """병원에 물을 때 기준이 되는 홈페이지 가격: '울쎄라 프라임 300샷 132만 원'. 병원이 직접 말한 가격이면 None."""
    proc = kind(procedure)
    row = proc and find(path, hid, proc, shots, now)
    if not row or row["source"] != "web":
        return None
    man, rest = divmod(row["amount_min"], 10000)
    return f"{row['variant'] or proc}{f' {row['shots']}샷' if row['shots'] else ''} {f'{man}만 ' if man else ''}{rest or ''}원"


def unasked(content: str, items: list[str]) -> list[str]:
    """가격을 묻는 문자에 빠진 질문."""
    return [i for i in items if not re.search(ITEMS[i][2], content, re.I)] if PRICE_ASK.search(content) else []


def questions(items: list[str]) -> str:
    return ", ".join(ITEMS[i][1] for i in items)


def lacking(path: str, req_id: int) -> list[str]:
    """이 문의에서 저장한 가격에 아직 비어 있는 항목."""
    ids = state(path, req_id)["ids"]
    rows = db.rows(path, f"SELECT q.*, p.name_ko AS proc FROM price_quotes q JOIN procedures p ON p.id = q.procedure_id "
                         f"WHERE q.id IN ({', '.join('?' * len(ids))})", *ids) if ids else []
    items = {i for r in rows for i in missing(r, r["proc"])}
    return [i for i in ITEMS if i in items]


def mark_asked(path: str, req_id: int) -> None:
    _set_state(path, req_id, {**state(path, req_id), "asked": True})


def unfinished(path: str, req_id: int, procedure: str) -> str | None:
    """에이전트가 이 문의를 끝내기 전에 할 일이 남았으면 그 내용. 없으면 None."""
    if not kind(procedure):
        return None
    ref, st, lack = f"C-{req_id}", state(path, req_id), lacking(path, req_id)
    fresh = [t for who, t in talk(path, req_id) if who == "병원"][st["heard"]:]
    words = "|".join(ITEMS[i][2] for i in (lack if st["ids"] else ("vat", "extra")) if i in ("vat", "extra"))
    if any(amounts(t) or (words and re.search(words, t, re.I)) for t in fresh):
        return (f"{ref} 에서 병원이 비용에 대해 한 말이 아직 저장되지 않았습니다. {kind(procedure)} 가격이면 record_price_quote 로 저장하세요. "
                "예약금처럼 시술 가격이 아니면 저장하지 않아도 됩니다.")
    if lack and not st["asked"]:
        return (f"{ref} 가격 확인이 아직 끝나지 않았습니다. 빈칸: {', '.join(ITEMS[i][0] for i in lack)}. "
                f"send_hospital_message 로 병원에 이것만 묻는 문안을 올리세요 ({questions(lack)}). 보낼지는 환자가 화면에서 정합니다.")
    return None
