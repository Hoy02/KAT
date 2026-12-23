"""공공데이터 병원 명단(HIRA + 외국인환자 유치기관 명단 대조)을 hospitals 와 hospital_registry 에 넣는다.

공공데이터는 늦거나 틀릴 수 있다. 그래서
  - 이상한 전화번호·홈페이지는 고치거나 버리고, 원문과 이유를 남긴다
  - 홈페이지는 그 병원 것이 맞는지 주소로 확인하기 전에는 조사에 쓰지 않는다 (homepage.ensure)
  - 병원이 말했거나 홈페이지에서 확인한 정보를 덮어쓰지 않는다
  - 시험용 샘플 병원(A피부과 …)과 실제 병원은 따로 둔다. 샘플의 가짜 정보가 실제 병원에 붙지 않게

실행: python -m mvp.registry data/파일.csv            무엇이 바뀌는지만 보기
      python -m mvp.registry data/파일.csv --apply    넣기 (다시 실행하면 새 파일 내용으로 갱신)
      python -m mvp.registry --undo                   이 명령으로 넣은 병원 중 문의·예약 기록이 없는 곳을 지우기
"""

import csv
import os
import re
import sys
from collections import Counter
from datetime import date, datetime
from pathlib import Path

from . import db, hospitals

SOURCE = "공공데이터"
MIGRATION = Path(__file__).resolve().parent.parent / "docs" / "migrations" / "2026-12-23_hospital_registry.sql"
NEED = ("ykiho", "HIRA_병원명", "HIRA_주소", "HIRA_전화", "구", "개설일자", "의사총수", "홈페이지", "경도", "위도", "진료과목", "피부과_전문의수", "성형외과_전문의수", "전문의_과목별")


def phone(raw: str) -> tuple[str, str]:
    """(쓸 번호, 고친 이유). 쓸 수 없으면 빈 문자열."""
    d = re.sub(r"\D", "", raw)
    if not d:
        return "", "전화 없음"
    if re.search(r"0{6,}$", d):
        return "", "가짜 전화번호"
    if re.fullmatch(r"1[568]\d{6}", d):
        return f"{d[:4]}-{d[4:]}", ""
    note = ""
    if re.fullmatch(r"[2-9]\d{6,7}", d):  # 서울 병원만 있는 명단이라 지역번호가 빠진 것은 02 로 본다
        d, note = "02" + d, "지역번호 02 를 붙임"
    m = re.fullmatch(r"(02|0[3-6]\d|070|010|050\d)(\d{3,4})(\d{4})", d)
    return ("-".join(m.groups()), note) if m else ("", "전화 형식 오류")


def homepage(raw: str) -> tuple[str, str]:
    if not raw:
        return "", ""
    url = raw if re.match(r"https?://", raw, re.I) else "http://" + raw
    if not re.fullmatch(r"https?://[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+(:\d+)?(/\S*)?", url, re.I) or len(url) > 255:
        return "", "홈페이지 형식 오류"
    return url, "" if url == raw else "http:// 를 붙임"


def _int(s: str) -> int | None:
    return int(s) if s.strip().isdigit() else None


def _day(s: str, today: date) -> date | None:
    try:
        d = datetime.strptime(s.strip(), "%Y%m%d").date()
    except ValueError:
        return None
    return d if d <= today else None


def read(path, today: date) -> list[dict]:
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp949")
    rows = list(csv.DictReader(text.splitlines()))
    if not rows or (lost := [c for c in NEED if c not in rows[0]]):
        raise ValueError(f"필요한 열이 없습니다: {', '.join(lost) if rows else '빈 파일'}")
    out, seen = [], set()
    for r in rows:
        r = {k: (v or "").strip() for k, v in r.items() if k}
        if not r["ykiho"] or not r["HIRA_병원명"] or r["ykiho"] in seen:
            continue
        seen.add(r["ykiho"])
        (tel, n1), (url, n2) = phone(r["HIRA_전화"]), homepage(r["홈페이지"])
        inner = re.findall(r"\(([^()]*)\)", r["HIRA_주소"])
        lat, lng = (float(r[k]) if re.fullmatch(r"\d+\.\d+", r[k]) else None for k in ("위도", "경도"))
        issues = [n1, n2]
        if lat is None or lng is None or not (33 < lat < 39 and 124 < lng < 132):
            lat = lng = None
            issues.append("좌표 없음")
        out.append({"ykiho": r["ykiho"], "name": r["HIRA_병원명"], "address": r["HIRA_주소"], "gu": r["구"], "dong": inner[-1].split(",")[0].strip() if inner else "",
                    "lat": lat, "lng": lng, "phone": tel, "homepage": url, "departments": r["진료과목"][:300], "opened_on": _day(r["개설일자"], today),
                    "doctors": _int(r["의사총수"]), "derm": _int(r["피부과_전문의수"]), "ps": _int(r["성형외과_전문의수"]), "specialists": r["전문의_과목별"][:300],
                    "raw_phone": r["HIRA_전화"][:40], "raw_homepage": r["홈페이지"][:300], "issues": ", ".join(x for x in issues if x)})
    return out


_HOSPITAL = ("INSERT INTO hospitals (ykiho, name, address, gu, dong, lat, lng, phone, homepage, departments, source, source_synced_at) "
             "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '" + SOURCE + "', UTC_TIMESTAMP()) AS n ON DUPLICATE KEY UPDATE "
             # 샘플·직접 등록 병원은 그대로 두고, 이 명령으로 넣은 병원만 새 값으로 바꾼다. 확인된 홈페이지는 지킨다
             + ", ".join(f"{c} = IF(hospitals.source = '{SOURCE}', n.{c}, hospitals.{c})" for c in ("name", "gu", "dong", "departments", "source_synced_at"))
             # 검증하며 고친 전화번호는 지킨다
             + f", phone = IF(hospitals.source = '{SOURCE}' AND NOT EXISTS (SELECT 1 FROM hospital_checks c WHERE c.hospital_id = hospitals.id AND c.field = 'phone' AND c.status = 'corrected'), n.phone, hospitals.phone)"
             + "".join(f", {c} = IF(hospitals.source = '{SOURCE}' AND NOT EXISTS (SELECT 1 FROM hospital_checks c WHERE c.hospital_id = hospitals.id AND c.field = 'address' AND c.status = 'corrected'), n.{c}, hospitals.{c})" for c in ("address", "lat", "lng"))
             + f", homepage = IF(hospitals.source = '{SOURCE}' AND NOT EXISTS (SELECT 1 FROM hospital_facts f WHERE f.hospital_id = hospitals.id AND f.field = '_home'), n.homepage, hospitals.homepage)")
_REGISTRY = ("INSERT INTO hospital_registry (hospital_id, as_of, opened_on, doctors, derm_specialists, ps_specialists, specialists, raw_phone, raw_homepage, issues) "
             "SELECT id, ?, ?, ?, ?, ?, ?, ?, ?, ? FROM hospitals WHERE ykiho = ? AND partner_status <> 'active' ON DUPLICATE KEY UPDATE "
             + ", ".join(f"{c} = VALUES({c})" for c in ("as_of", "opened_on", "doctors", "derm_specialists", "ps_specialists", "specialists", "raw_phone", "raw_homepage", "issues")))


def create_table(path: str) -> None:
    sql = re.sub(r"--[^\n]*", "", MIGRATION.read_text(encoding="utf-8"))
    for s in sql.split(";\n"):
        if s.strip():
            db.run(path, s)


def release_samples(path: str) -> None:
    """시험용 샘플이 실제 병원의 고유번호를 잡고 있으면 놓게 한다. 그래야 진짜 병원이 자기 이름으로 들어간다. 샘플과 그 기록은 지우지 않는다."""
    marks = ", ".join("?" * len(hospitals.DEMO))
    db.batch(path, [(f"DELETE g FROM hospital_registry g JOIN hospitals h ON h.id = g.hospital_id WHERE h.source IN ({marks})", *hospitals.DEMO),
                    (f"UPDATE hospitals SET ykiho = NULL WHERE source IN ({marks})", *hospitals.DEMO)])


def apply(path: str, rows: list[dict], as_of: date) -> None:
    create_table(path)
    from . import verify
    verify.setup(path)
    from . import resolve
    resolve.setup(path)
    release_samples(path)
    stmts = []
    for r in rows:
        stmts.append((_HOSPITAL, *(r[k] for k in ("ykiho", "name", "address", "gu", "dong", "lat", "lng", "phone", "homepage", "departments"))))
        stmts.append((_REGISTRY, as_of, *(r[k] for k in ("opened_on", "doctors", "derm", "ps", "specialists", "raw_phone", "raw_homepage", "issues")), r["ykiho"]))
    db.batch(path, stmts)  # 하나라도 실패하면 아무것도 바뀌지 않는다


def undo(path: str) -> int:
    n = db.one(path, "SELECT COUNT(*) AS n FROM hospitals")["n"]
    db.run(path, "DELETE h FROM hospitals h WHERE h.source = ? AND h.partner_status = 'none' AND NOT EXISTS (SELECT 1 FROM call_requests c WHERE c.hospital_id = h.id) "
                 "AND NOT EXISTS (SELECT 1 FROM bookings b WHERE b.hospital_id = h.id)", SOURCE)
    return n - db.one(path, "SELECT COUNT(*) AS n FROM hospitals")["n"]


def main(argv: list[str]) -> None:
    from dotenv import load_dotenv
    load_dotenv(Path.cwd() / ".env")
    path = os.getenv("MVP_DB") or "mysql:"
    if argv[:1] == ["--undo"]:
        print(f"{undo(path)}곳을 지웠습니다.")
        return
    if not argv:
        sys.exit(__doc__)
    as_of = date.fromtimestamp(Path(argv[0]).stat().st_mtime)
    rows = read(argv[0], date.today())
    have = {r["ykiho"]: r for r in db.rows(path, "SELECT ykiho, name, source FROM hospitals WHERE ykiho IS NOT NULL") if r["source"] not in hospitals.DEMO}
    kept = [r for r in rows if r["ykiho"] in have and have[r["ykiho"]]["source"] != SOURCE]
    print(f"명단 {len(rows)}곳 (파일 날짜 {as_of}): 새로 넣음 {sum(r['ykiho'] not in have for r in rows)}, 갱신 {sum(r['ykiho'] in have for r in rows) - len(kept)}, "
          f"직접 등록한 병원이라 그대로 둠 {len(kept)} ({', '.join(have[r['ykiho']]['name'] for r in kept)})")
    for k, n in Counter(x for r in rows for x in r["issues"].split(", ") if x).most_common():
        print(f"  {k}: {n}곳")
    print(f"  전화 있음 {sum(bool(r['phone']) for r in rows)}, 홈페이지 있음 {sum(bool(r['homepage']) for r in rows)}, 피부과 전문의 있음 {sum(bool(r['derm']) for r in rows)}")
    if "--apply" in argv:
        apply(path, rows, as_of)
        print("넣었습니다. 병원", db.one(path, "SELECT COUNT(*) AS n FROM hospitals")["n"], "곳, 명단 정보", db.one(path, "SELECT COUNT(*) AS n FROM hospital_registry")["n"], "곳")
    else:
        print("아직 넣지 않았습니다. 넣으려면 --apply 를 붙이세요.")


if __name__ == "__main__":
    main(sys.argv[1:])
