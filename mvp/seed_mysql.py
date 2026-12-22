"""agent_data 의 샘플 데이터(HIRA 병원 10곳·시술 카드·파트너 프로필·영업시간·예약 시간)를 MySQL 에 넣는다.

실행: python -m mvp.seed_mysql [스키마]   (기본: .env 의 MYSQL_DATABASE)
여러 번 실행해도 같은 결과(병원 id 301~310 유지). 스키마는 docs/schema_mysql.sql 로 먼저 만든다.
"""
import csv
import json
import re
import sys
from pathlib import Path

from dotenv import load_dotenv

from mvp import db
from mvp.agent_data import HOSPITAL_CSV, HOSPITALS, PARTNER_SLOTS, PROCEDURE_CARDS

# 시술 코드·영문명: agent_data 에 없어 여기서 정함
PROCEDURE_CODES = {"리쥬란": ("rejuran", "Rejuran"), "울쎄라": ("ulthera", "Ulthera"),
                   "보톡스": ("botox", "Botox"), "레이저 토닝": ("laser-toning", "Laser toning")}


def won(text: str) -> int | None:
    """'샘플 가격 30만 원 (1회)' → 300000. 못 읽으면 None."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*만\s*원", text)
    return round(float(m[1]) * 10000) if m else None


def seed(path: str) -> dict:
    with open(HOSPITAL_CSV, encoding="utf-8-sig", newline="") as f:
        raw = {r["HIRA_병원명"]: r for r in csv.DictReader(f)}
    for code, (cid, en) in PROCEDURE_CODES.items():
        c = PROCEDURE_CARDS[code]
        db.run(path, "INSERT INTO procedures (code, name_ko, name_en, summary, downtime_days, min_interval_days, caution, source) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?) AS n ON DUPLICATE KEY UPDATE name_ko = n.name_ko, name_en = n.name_en, "
                     "summary = n.summary, downtime_days = n.downtime_days, min_interval_days = n.min_interval_days, "
                     "caution = n.caution, source = n.source",
               cid, code, en, c["summary"], c["downtime_days"], c["min_interval_days"], c["caution"], c["source"])
    proc_id = {r["name_ko"]: r["id"] for r in db.rows(path, "SELECT id, name_ko FROM procedures")}

    for h in HOSPITALS:
        r, hid = raw[h["name"]], h["id"]
        db.run(path, "INSERT INTO hospitals (id, ykiho, name, address, gu, dong, lat, lng, phone, homepage, departments, "
                     "partner_status, source, source_synced_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'HIRA 샘플', UTC_TIMESTAMP()) "
                     "AS n ON DUPLICATE KEY UPDATE ykiho = n.ykiho, name = n.name, address = n.address, gu = n.gu, dong = n.dong, "
                     "lat = n.lat, lng = n.lng, phone = n.phone, homepage = n.homepage, departments = n.departments, "
                     "partner_status = n.partner_status, source_synced_at = n.source_synced_at",
               hid, r["ykiho"], h["name"], h["address"], r["구"], h["area"].removeprefix(r["구"]).strip(), h["lat"], h["lng"],
               h["phone"], r["홈페이지"], h["departments"], "active" if h["partner"] else "none")

        hr = h["hours"]
        closed = {int(x) for x in hr["closed_days"].split(",") if x}
        db.run(path, "DELETE FROM hospital_hours WHERE hospital_id = ?", hid)
        for wd in range(7):
            if wd not in closed:
                db.run(path, "INSERT INTO hospital_hours (hospital_id, weekday, open_time, close_time) VALUES (?, ?, ?, ?)",
                       hid, wd, hr["open_time"], hr["close_time"])

        prices = h.get("profile", {}).get("prices", {})
        db.run(path, "DELETE FROM hospital_procedures WHERE hospital_id = ?", hid)
        for p in h["procedures"]:
            note = prices.get(p, "")
            db.run(path, "INSERT INTO hospital_procedures (hospital_id, procedure_id, price_min, price_max, price_note, source) "
                         "VALUES (?, ?, ?, ?, ?, ?)", hid, proc_id[p], won(note), won(note), note,
                   "partner" if h["partner"] else "sample")

        if not h["partner"]:
            continue
        prof = h["profile"]
        db.run(path, "DELETE FROM doctors WHERE hospital_id = ?", hid)
        for d in prof["doctors"]:
            db.run(path, "INSERT INTO doctors (hospital_id, display_name, career, procedures) VALUES (?, ?, ?, ?)",
                   hid, d["name"], d["career"], json.dumps(d["procedures"], ensure_ascii=False))
        db.run(path, "INSERT INTO partner_settings (hospital_id, interpreter_langs, prepare, cancel_policy, required_fields, notes) "
                     "VALUES (?, ?, ?, ?, ?, ?) AS n ON DUPLICATE KEY UPDATE interpreter_langs = n.interpreter_langs, "
                     "prepare = n.prepare, cancel_policy = n.cancel_policy, required_fields = n.required_fields, notes = n.notes",
               hid, json.dumps(h["interpreter"], ensure_ascii=False), prof["prepare"], prof["cancel_policy"],
               json.dumps(prof["required_fields"], ensure_ascii=False), json.dumps(prof["notes"], ensure_ascii=False))
        db.run(path, "DELETE FROM slot_rules WHERE hospital_id = ?", hid)
        for wd in range(7):  # PARTNER_SLOTS 는 요일 무관 샘플: 지금 동작(쉬는 날도 예약 가능)을 그대로 옮긴다
            for t in PARTNER_SLOTS:
                db.run(path, "INSERT INTO slot_rules (hospital_id, weekday, time) VALUES (?, ?, ?)", hid, wd, t)

    return {t: db.one(path, f"SELECT COUNT(*) AS n FROM {t}")["n"]
            for t in ("hospitals", "hospital_hours", "procedures", "hospital_procedures", "doctors", "partner_settings", "slot_rules")}


if __name__ == "__main__":
    load_dotenv(Path.cwd() / ".env")
    print(seed("mysql:" + (sys.argv[1] if len(sys.argv) > 1 else "")))
