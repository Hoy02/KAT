"""회원(환자) 가입·조회·수정. 프로필 항목은 SAMPLE_PATIENT 와 같은 키를 쓴다."""

from datetime import date

from . import db
from .agent_data import SAMPLE_PATIENT

FIELDS = list(SAMPLE_PATIENT)
# 가입 동의. True 면 필수 (shortcut: 샘플 문구, 실제 서비스 전 법무 검토로 항목·문구 확정)
CONSENTS = {"terms": True, "privacy": True, "health": True, "marketing": False}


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


def create(path: str, profile, consents) -> dict:
    p = clean(profile)
    c = consents if isinstance(consents, dict) else {}
    missing = [k for k, required in CONSENTS.items() if required and c.get(k) is not True]
    if missing:
        raise ValueError("필수 동의 항목에 동의해야 가입할 수 있습니다")
    cols = FIELDS + [f"consent_{k}" for k in CONSENTS]
    cur = db.run(path, f"INSERT INTO users ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                 *[p[k] for k in FIELDS], *[int(c.get(k) is True) for k in CONSENTS])
    return get(path, cur.lastrowid)


def get(path: str, uid) -> dict | None:
    return db.one(path, "SELECT * FROM users WHERE id = ?", uid)


def profile(user: dict) -> dict:
    return {k: user[k] for k in FIELDS}


def update(path: str, uid: int, p: dict) -> None:
    db.run(path, f"UPDATE users SET {', '.join(f'{k} = ?' for k in FIELDS)}, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
           *[p[k] for k in FIELDS], uid)


def listing(path: str) -> list[dict]:
    return db.rows(path, "SELECT id, name, nationality, created_at FROM users ORDER BY id DESC")
