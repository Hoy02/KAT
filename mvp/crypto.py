"""민감정보 암호화와 비밀번호 해시.

- 암호화: AES-256-GCM. 키는 .env 의 MVP_DATA_KEY (32바이트 base64). 키를 잃으면 암호화된 값은 복구할 수 없다.
  저장 형식: b"v1" + nonce(12) + 암호문·태그. 앞의 버전으로 나중에 키를 바꿀 수 있다.
- 비밀번호: scrypt (표준 라이브러리). 'scrypt$n$r$p$salt$hash'.

새 키 만들기: python -m mvp.crypto newkey   (화면에 키가 나오므로 .env 에만 넣고 공유하지 않는다)
"""

import base64
import hashlib
import hmac
import os
import secrets
import sys

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

VERSION = b"v1"
SCRYPT = (2 ** 14, 8, 1)  # n, r, p: 로그인 한 번에 수십 ms
MIN_PASSWORD = 8


def _key() -> bytes:
    raw = os.getenv("MVP_DATA_KEY", "").strip()
    try:
        key = base64.b64decode(raw, validate=True)
    except ValueError:
        key = b""
    if len(key) != 32:
        raise RuntimeError(".env 의 MVP_DATA_KEY 가 없거나 잘못됐습니다 (32바이트 base64). python -m mvp.crypto newkey 로 만드세요.")
    return key


def seal(text: str) -> bytes:
    nonce = os.urandom(12)
    return VERSION + nonce + AESGCM(_key()).encrypt(nonce, text.encode(), VERSION)


def unseal(blob: bytes) -> str:
    blob = bytes(blob)
    if blob[:2] != VERSION:
        raise ValueError("알 수 없는 암호화 형식입니다")
    return AESGCM(_key()).decrypt(blob[2:14], blob[14:], VERSION).decode()


def hash_password(pw: str) -> str:
    if not isinstance(pw, str) or len(pw) < MIN_PASSWORD or len(pw) > 200:
        raise ValueError(f"비밀번호는 {MIN_PASSWORD}자 이상이어야 합니다")
    n, r, p = SCRYPT
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${base64.b64encode(salt).decode()}${base64.b64encode(h).decode()}"


_DUMMY = None


def verify_password(pw, stored: str | None) -> bool:
    """맞으면 True. 계정이 없어도(stored=None) 같은 시간을 써서 이메일이 있는지 드러내지 않는다."""
    global _DUMMY
    if stored is None:
        _DUMMY = _DUMMY or hash_password("x" * MIN_PASSWORD)
        stored, pw = _DUMMY, ""
    try:
        _, n, r, p, salt, h = stored.split("$")
        got = hashlib.scrypt(str(pw).encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, base64.b64decode(h)) and bool(pw)


def new_token() -> str:
    return secrets.token_urlsafe(32)


if __name__ == "__main__":
    if sys.argv[1:] == ["newkey"]:
        print(base64.b64encode(os.urandom(32)).decode())
    else:
        print("사용법: python -m mvp.crypto newkey")
