"""MySQL 테스트 공용. 테스트 전용 스키마 ai-call_test 를 실행마다 한 번 새로 만들고, 테스트마다 비운 뒤 샘플 데이터를 다시 넣는다.

.env 의 MYSQL_* 가 필요하다 (없으면 DB 테스트는 건너뜀). 운영 스키마(MYSQL_DATABASE)는 건드리지 않는다.
"""
import os
import unittest
from pathlib import Path

from dotenv import dotenv_values

from mvp import db

ROOT = Path(__file__).resolve().parent.parent
# MYSQL_* 만 넣는다: .env 전체를 넣으면 다른 테스트의 설정(SMS_MODE·ALLOWED_TEST_NUMBERS)이 바뀜
os.environ.update({k: v for k, v in dotenv_values(ROOT / ".env").items() if k.startswith("MYSQL_") and v and k not in os.environ})
SCHEMA = "ai-call_test"
PATH = "mysql:" + SCHEMA
# 테스트 전용 암호화 키 (실행마다 새로). .env 의 운영 키는 쓰지 않는다
os.environ["MVP_DATA_KEY"] = __import__("base64").b64encode(os.urandom(32)).decode()
os.environ.setdefault("SHOW_SAMPLES", "1")  # 테스트는 샘플 병원으로 한다
PASSWORD = "test-password-1"
needs_mysql = unittest.skipUnless(os.getenv("MYSQL_USER"), ".env 에 MYSQL_* 없음")
_created = False


def _statements() -> list[str]:
    sql = (ROOT / "docs" / "schema_mysql.sql").read_text(encoding="utf-8")
    return [s for s in sql.split(";\n") if any(l.strip() and not l.strip().startswith("--") for l in s.splitlines())]


def fresh() -> str:
    """빈 스키마 + 샘플 데이터. AUTO_INCREMENT 도 처음부터라 첫 예약은 P-1, 첫 요청은 C-1."""
    global _created
    from mvp.seed_mysql import seed
    c = db.connect("mysql:" + os.environ["MYSQL_DATABASE"])
    try:
        cur = c.cursor()
        if not _created:
            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{SCHEMA}` CHARACTER SET utf8mb4")
            cur.execute(f"USE `{SCHEMA}`")
            for s in _statements():
                cur.execute(s)
            _created = True
        else:
            cur.execute(f"USE `{SCHEMA}`")
            cur.execute("SET FOREIGN_KEY_CHECKS = 0")
            cur.execute("SELECT table_name AS t FROM information_schema.tables WHERE table_schema = DATABASE()")
            for r in cur.fetchall():
                cur.execute(f"TRUNCATE TABLE `{r['t']}`")
            cur.execute("SET FOREIGN_KEY_CHECKS = 1")
    finally:
        c.close()
    seed(PATH)
    return PATH


def member(path: str, name: str = "에밀리", email: str | None = None) -> int:
    """가입한 회원 하나 (예약·대기 등록은 로그인한 회원만). 이메일은 회원마다 달라야 한다."""
    from mvp import users
    from mvp.agent_data import SAMPLE_PATIENT
    email = email or f"m{os.urandom(4).hex()}@example.com"
    return users.create(path, {**SAMPLE_PATIENT, "name": name, "email": email}, {"terms": True, "privacy": True, "health": True}, PASSWORD)["id"]


def staff(path: str, hid: int) -> dict:
    """그 병원의 관리자 세션 (partner.handle_admin 에 넘기는 모양)."""
    from mvp import auth
    email = f"s{os.urandom(4).hex()}@example.com"
    auth.create_staff(path, hid, email, PASSWORD)
    return auth.staff_session(auth.login_staff(path, email, PASSWORD))
