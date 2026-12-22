"""회원(환자) 가입·조회·수정. 프로필 항목은 SAMPLE_PATIENT 와 같은 키를 쓴다."""

import re
from datetime import date

import pymysql

from . import crypto, db
from .agent_data import SAMPLE_PATIENT

FIELDS = list(SAMPLE_PATIENT)
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
# 가입 동의. True 면 필수 (shortcut: 샘플 문구, 실제 서비스 전 법무 검토로 항목·문구 확정)
CONSENTS = {"terms": True, "privacy": True, "health": True, "marketing": False}
CONSENT_VERSION = "sample-v1"  # 동의한 약관 버전. 문구가 바뀌면 올린다


def clean(d) -> dict:
    """프로필 검증. 잘못되면 ValueError."""
    if not isinstance(d, dict):
        raise ValueError("patient 가 필요합니다")
    p = {}
    for k in FIELDS:
        v = d.get(k, "")
        if not isinstance(v, str) or len(v.strip()) > 80:
            raise ValueError(f"{k} 는 80자 이하 문자열이어야 합니다")
        p[k] = v.strip()
    if not p["name"]:
        raise ValueError("이름은 비울 수 없습니다")
    try:
        a, b = date.fromisoformat(p["stay_from"]), date.fromisoformat(p["stay_to"])
    except ValueError:
        raise ValueError("입국일·출국일은 YYYY-MM-DD 형식이어야 합니다")
    if a > b:
        raise ValueError("출국일이 입국일보다 빠릅니다")
    return p


def create(path: str, profile, consents, password) -> dict:
    """가입: 회원 + 동의 이력 + 이메일 로그인. 로그인 이메일은 프로필 이메일(소문자)이다."""
    p = clean(profile)
    email = p["email"].lower()
    if not EMAIL.fullmatch(email):
        raise ValueError("로그인에 쓸 이메일을 입력하세요")
    pw_hash = crypto.hash_password(password)
    c = consents if isinstance(consents, dict) else {}
    missing = [k for k, required in CONSENTS.items() if required and c.get(k) is not True]
    if missing:
        raise ValueError("필수 동의 항목에 동의해야 가입할 수 있습니다")
    try:
        rows = _insert(path, p, c, email, pw_hash)
    except pymysql.err.IntegrityError:
        raise ValueError("이미 가입한 이메일입니다")
    return get(path, rows[0]["id"])


def _insert(path: str, p: dict, c: dict, email: str, pw_hash: str) -> list[dict]:
    return db.batch(path, [(f"INSERT INTO users ({', '.join(FIELDS)}) VALUES ({', '.join('?' * len(FIELDS))})", *[p[k] for k in FIELDS]),
                           ("SET @u = LAST_INSERT_ID()",)]
                    + [("INSERT INTO consents (user_id, kind, version, agreed_at, channel) VALUES (@u, ?, ?, UTC_TIMESTAMP(), 'web')", k, CONSENT_VERSION)
                       for k in CONSENTS if c.get(k) is True]  # 동의한 항목만 행으로 남긴다
                    + [("INSERT INTO user_logins (user_id, provider, subject, password_hash) VALUES (@u, 'email', ?, ?)", email, pw_hash),
                       ("SELECT @u AS id",)])


def consents(path: str, uid: int) -> dict[str, bool]:
    """종류별 현재 동의 여부 (철회하지 않은 동의 행이 있으면 True)."""
    have = {r["kind"] for r in db.rows(path, "SELECT kind FROM consents WHERE user_id = ? AND withdrawn_at IS NULL", uid)}
    return {k: k in have for k in CONSENTS}


def get(path: str, uid) -> dict | None:
    return db.one(path, "SELECT * FROM users WHERE id = ?", uid)


def profile(user: dict) -> dict:
    return {k: user[k] for k in FIELDS}


def update(path: str, uid: int, p: dict) -> None:
    db.run(path, f"UPDATE users SET {', '.join(f'{k} = ?' for k in FIELDS)} WHERE id = ?",
           *[p[k] for k in FIELDS], uid)

