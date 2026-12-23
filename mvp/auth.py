"""로그인: 회원(user_logins)과 병원 관리자(hospital_staff).

- 같은 이메일로 10분 안에 5번 틀리면 10분 동안 막는다.
- 성공·실패를 audit_log 에 남긴다 (비밀번호는 남기지 않음).
- 관리자 세션은 서버 메모리에 둔다. shortcut: 서버를 다시 켜면 다시 로그인, 서버가 여러 대가 되면 세션을 DB 로
- 병원 관리자 계정은 /admin 의 회원가입 화면에서 만든다.
"""

import hashlib
import time

import pymysql

from . import crypto, db, users

MAX_FAILS, WINDOW = 5, 600
SESSION_TTL = 8 * 3600
MEMBER_DAYS = 30  # 회원 로그인 유지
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


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def open_member(path: str, uid: int) -> str:
    """회원 로그인 유지용 토큰. DB 에는 해시만 남긴다."""
    token = crypto.new_token()
    db.batch(path, [("DELETE FROM user_sessions WHERE expires_at < UTC_TIMESTAMP()",),
                    (f"INSERT INTO user_sessions (token_hash, user_id, expires_at) VALUES (?, ?, UTC_TIMESTAMP() + INTERVAL {MEMBER_DAYS} DAY)", _hash(token), uid)])
    return token


def member(path: str, token) -> int | None:
    if not isinstance(token, str) or not token:
        return None
    r = db.one(path, "SELECT s.user_id FROM user_sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = ? AND s.expires_at > UTC_TIMESTAMP() AND u.deleted_at IS NULL", _hash(token))
    return r and r["user_id"]


def close_member(path: str, token) -> None:
    if isinstance(token, str):
        db.run(path, "DELETE FROM user_sessions WHERE token_hash = ?", _hash(token))


def create_staff(path: str, hid, email, password, role: str = "staff", ip: str | None = None) -> int:
    # shortcut: 누구나 아무 파트너 병원의 관리자로 가입 가능, 외부 공개 전에 병원 확인(승인·초대) 절차 필요
    email = _email(email)
    if not users.EMAIL.fullmatch(email):
        raise ValueError("이메일 형식이 아닙니다")
    if role not in ("owner", "staff"):
        raise ValueError("role 은 owner 또는 staff 입니다")
    if not isinstance(hid, int) or isinstance(hid, bool) or not db.one(path, "SELECT id FROM hospitals WHERE id = ? AND partner_status = 'active'", hid):
        raise ValueError(f"파트너 병원이 아닙니다: {hid}")
    try:
        cur = db.run(path, "INSERT INTO hospital_staff (hospital_id, email, password_hash, role) VALUES (?, ?, ?, ?)",
                     hid, email, crypto.hash_password(password), role)
    except pymysql.err.IntegrityError:
        raise ValueError("이미 등록된 이메일입니다")
    db.audit(path, "staff", cur.lastrowid, "signup", "hospital_staff", f"hospital:{hid}", ip)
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

