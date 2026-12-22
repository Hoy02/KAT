"""로그인: 회원(user_logins)과 병원 관리자(hospital_staff).

- 같은 이메일로 10분 안에 5번 틀리면 10분 동안 막는다.
- 성공·실패를 audit_log 에 남긴다 (비밀번호는 남기지 않음).
- 관리자 세션은 서버 메모리에 둔다. shortcut: 서버를 다시 켜면 다시 로그인, 서버가 여러 대가 되면 세션을 DB 로

병원 관리자 계정 만들기: python -m mvp.auth add-staff <병원 id> <이메일> [owner]   (비밀번호는 입력 창에서)
"""

import sys
import time
from getpass import getpass

import pymysql

from . import crypto, db, users

MAX_FAILS, WINDOW = 5, 600
SESSION_TTL = 8 * 3600
_fails: dict[str, list[float]] = {}
_sessions: dict[str, dict] = {}


def _guard(key: str) -> None:
    now = time.monotonic()
    _fails[key] = [t for t in _fails.get(key, []) if now - t < WINDOW]
    if len(_fails[key]) >= MAX_FAILS:
        raise ValueError("로그인 시도가 너무 많습니다. 10분 뒤에 다시 시도하세요")


def _email(v) -> str:
    return str(v or "").strip().lower()


def login_member(path: str, email, password, ip: str | None = None) -> dict:
    """맞으면 회원 행. 틀리면 ValueError (이메일이 있는지는 알리지 않음)."""
    email = _email(email)
    _guard("user:" + email)
    row = db.one(path, "SELECT l.user_id, l.password_hash FROM user_logins l JOIN users u ON u.id = l.user_id "
                       "WHERE l.provider = 'email' AND l.subject = ? AND u.deleted_at IS NULL", email)
    if not crypto.verify_password(password, row and row["password_hash"]):
        _fails["user:" + email].append(time.monotonic())
        db.audit(path, "user", row and row["user_id"], "login_failed", "user_logins", email, ip)
        raise ValueError("이메일 또는 비밀번호가 맞지 않습니다")
    _fails.pop("user:" + email, None)
    db.run(path, "UPDATE user_logins SET last_login_at = UTC_TIMESTAMP() WHERE provider = 'email' AND subject = ?", email)
    db.audit(path, "user", row["user_id"], "login", "user_logins", email, ip)
    return users.get(path, row["user_id"])


def create_staff(path: str, hid: int, email, password, role: str = "staff") -> int:
    email = _email(email)
    if not users.EMAIL.fullmatch(email):
        raise ValueError("이메일 형식이 아닙니다")
    if role not in ("owner", "staff"):
        raise ValueError("role 은 owner 또는 staff 입니다")
    if not db.one(path, "SELECT id FROM hospitals WHERE id = ? AND partner_status = 'active'", hid):
        raise ValueError(f"파트너 병원이 아닙니다: {hid}")
    try:
        cur = db.run(path, "INSERT INTO hospital_staff (hospital_id, email, password_hash, role) VALUES (?, ?, ?, ?)",
                     hid, email, crypto.hash_password(password), role)
    except pymysql.err.IntegrityError:
        raise ValueError("이미 등록된 이메일입니다")
    db.audit(path, "system", None, "create", "hospital_staff", cur.lastrowid)
    return cur.lastrowid


def login_staff(path: str, email, password, ip: str | None = None) -> str:
    """맞으면 세션 토큰. 틀리면 ValueError."""
    email = _email(email)
    _guard("staff:" + email)
    row = db.one(path, "SELECT s.id, s.hospital_id, s.password_hash FROM hospital_staff s JOIN hospitals h ON h.id = s.hospital_id "
                       "WHERE s.email = ? AND h.partner_status = 'active'", email)  # 계약이 끝난 병원은 로그인 불가
    if not crypto.verify_password(password, row and row["password_hash"]):
        _fails["staff:" + email].append(time.monotonic())
        db.audit(path, "staff", row and row["id"], "login_failed", "hospital_staff", email, ip)
        raise ValueError("이메일 또는 비밀번호가 맞지 않습니다")
    _fails.pop("staff:" + email, None)
    db.run(path, "UPDATE hospital_staff SET last_login_at = UTC_TIMESTAMP() WHERE id = ?", row["id"])
    db.audit(path, "staff", row["id"], "login", "hospital_staff", row["id"], ip)
    token = crypto.new_token()
    _sessions[token] = {"id": row["id"], "hospital_id": row["hospital_id"], "email": email, "ip": ip,
                        "expires": time.monotonic() + SESSION_TTL}
    return token


def staff_session(token) -> dict | None:
    s = _sessions.get(token) if isinstance(token, str) else None
    if s and s["expires"] < time.monotonic():
        _sessions.pop(token, None)
        return None
    return s


def logout_staff(token) -> None:
    _sessions.pop(token, None)


if __name__ == "__main__":
    from pathlib import Path

    from dotenv import load_dotenv
    import os
    load_dotenv(Path.cwd() / ".env")
    if len(sys.argv) in (4, 5) and sys.argv[1] == "add-staff":
        pw = getpass("비밀번호 (8자 이상): ")
        if pw != getpass("비밀번호 확인: "):
            raise SystemExit("비밀번호가 서로 다릅니다")
        sid = create_staff(os.getenv("MVP_DB") or "mysql:", int(sys.argv[2]), sys.argv[3], pw, sys.argv[4] if len(sys.argv) == 5 else "staff")
        print(f"병원 관리자 계정을 만들었습니다 (id {sid})")
    else:
        print(__doc__)
