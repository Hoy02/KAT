"""회원별 개인 비서의 저장소: 대화와 기억.

모든 함수가 user_id 를 받고, SQL 조건에도 넣는다. 번호를 바꿔 넣어도 다른 회원의 대화나 기억은 나오지 않는다.
내용은 MVP_DATA_KEY 로 암호화해 저장한다. 대화는 CHAT_RETAIN_DAYS(기본 90일) 동안 쓰지 않으면 파기하고(retention.py),
기억은 회원이 지우거나 탈퇴할 때까지 둔다.

실행: python -m mvp.assistant --setup    표 만들기 (처음 한 번)
"""

import json
import os
import re
import sys
from pathlib import Path

from . import crypto, db, users

KINDS = {"preference": "취향·원하는 방식", "plan": "일정·계획", "interest": "관심 시술·병원", "health": "건강 정보"}
MAX_MEMORIES = 40
MAX_HISTORY = 30        # 저장된 대화를 이어 갈 때 모델에게 다시 보여 주는 말의 수
SAID = ("lead", "text", "ask")
MIGRATION = Path(__file__).resolve().parent.parent / "docs" / "migrations" / "2026-12-23_personal_assistant.sql"
SECRET = re.compile(r"\d{4}[- ]?\d{4}[- ]?\d{4}[- ]?\d{3,4}|\d{6}-?[1-8]\d{6}|비밀번호|password|cvc|cvv", re.I)  # 카드번호, 주민·외국인등록번호, 비밀번호


# ---------------------------------------------------------------------------- 대화
def start(path: str, uid: int) -> int:
    return db.run(path, "INSERT INTO conversations (user_id) VALUES (?)", uid).lastrowid


def latest(path: str, uid: int) -> int | None:
    r = db.one(path, "SELECT id FROM conversations WHERE user_id = ? ORDER BY updated_at DESC, id DESC LIMIT 1", uid)
    return r and r["id"]


def owns(path: str, uid: int, cid) -> bool:
    return isinstance(cid, int) and bool(db.one(path, "SELECT 1 FROM conversations WHERE id = ? AND user_id = ?", cid, uid))


def add(path: str, cid: int, event: dict) -> None:
    stmts = [("INSERT INTO chat_events (conversation_id, seq, body) VALUES (?, ?, ?)", cid, event["seq"], crypto.seal(json.dumps(event, ensure_ascii=False))),
             ("UPDATE conversations SET updated_at = UTC_TIMESTAMP() WHERE id = ?", cid)]
    if event["kind"] == "user":
        stmts.append(("UPDATE conversations SET title = ? WHERE id = ? AND title IS NULL", crypto.seal(event["text"][:60]), cid))
    db.batch(path, stmts)


def events(path: str, uid: int, cid: int) -> list[dict]:
    return [json.loads(crypto.unseal(r["body"])) for r in db.rows(
        path, "SELECT e.body FROM chat_events e JOIN conversations c ON c.id = e.conversation_id WHERE c.id = ? AND c.user_id = ? ORDER BY e.seq", cid, uid)]


def listing(path: str, uid: int, limit: int = 30) -> list[dict]:
    return [{"id": r["id"], "title": crypto.unseal(r["title"]), "updated_at": r["updated_at"]} for r in db.rows(
        path, "SELECT id, title, updated_at FROM conversations WHERE user_id = ? AND title IS NOT NULL ORDER BY updated_at DESC, id DESC LIMIT ?", uid, limit)]


def delete(path: str, uid: int, cid) -> bool:
    return isinstance(cid, int) and db.run(path, "DELETE FROM conversations WHERE id = ? AND user_id = ?", cid, uid).rowcount == 1


def history(evs: list[dict]) -> list[dict]:
    """저장된 대화를 모델에게 줄 메시지로. 말만 남기고 툴 기록은 뺀다 (필요한 사실은 다시 조회하게 하고, 토큰도 아낀다)."""
    out: list[dict] = []
    for e in evs:
        role = "user" if e["kind"] in ("user", "event") else "assistant" if e["kind"] in SAID else None
        if not role:
            continue
        text = f"[시스템 이벤트] {e['text']}" if e["kind"] == "event" else e["text"]
        if out and out[-1]["role"] == role:
            out[-1]["content"] += "\n\n" + text
        else:
            out.append({"role": role, "content": text})
    out = out[-MAX_HISTORY:]
    while out and out[0]["role"] != "user":
        out.pop(0)
    if out and out[-1]["role"] == "user":  # 답을 못 받고 끊긴 말
        out.append({"role": "assistant", "content": "(연결이 끊겨 답하지 못했습니다)"})
    return out


def search(path: str, uid: int, query: str, skip: int | None = None) -> list[dict]:
    """그 회원의 지난 대화에서 찾는다. 암호화돼 있어 풀어서 비교한다."""
    words = [w for w in re.split(r"\s+", query.lower()) if len(w) > 1]
    hits = []
    for c in listing(path, uid):
        if c["id"] == skip or not words:
            continue
        for e in events(path, uid, c["id"]):
            if e["kind"] in ("user", *SAID) and (n := sum(w in e["text"].lower() for w in words)):
                hits.append((n, c["updated_at"], {"date": c["updated_at"][:10], "who": "회원" if e["kind"] == "user" else "비서", "text": e["text"][:300]}))
    return [h[2] for h in sorted(hits, key=lambda h: (h[0], h[1]), reverse=True)[:8]]


# ---------------------------------------------------------------------------- 기억
def memories(path: str, uid: int) -> list[dict]:
    return [{"id": r["id"], "kind": r["kind"], "kind_ko": KINDS[r["kind"]], "content": crypto.unseal(r["content"]), "saved_on": r["created_at"][:10]}
            for r in db.rows(path, "SELECT * FROM user_memories WHERE user_id = ? ORDER BY id", uid)]


def remember(path: str, uid: int, kind: str, content: str, agreed: bool = False) -> dict:
    """기억 하나를 저장한다. 건강 정보는 가입 때의 동의와 별도로, 기억해도 된다고 답했을 때만."""
    content = re.sub(r"\s+", " ", content).strip()
    if kind not in KINDS:
        raise ValueError(f"kind 는 {', '.join(KINDS)} 중 하나입니다")
    if not 2 <= len(content) <= 200:
        raise ValueError("기억할 내용은 200자 이내로 짧게 적으세요")
    if SECRET.search(content):
        raise ValueError("카드번호, 신분증 번호, 비밀번호는 기억하지 않습니다")
    if kind == "health" and not (agreed and users.consents(path, uid)["health"]):
        raise ValueError("건강 정보는 사용자가 '기억해도 된다'고 답한 뒤 user_agreed=true 로 저장하세요")
    have = memories(path, uid)
    if any(m["content"] == content for m in have):
        return next(m for m in have if m["content"] == content)
    if len(have) >= MAX_MEMORIES:
        raise ValueError("기억이 가득 찼습니다. 낡은 것을 forget 으로 지우고 다시 저장하세요")
    mid = db.run(path, "INSERT INTO user_memories (user_id, kind, content) VALUES (?, ?, ?)", uid, kind, crypto.seal(content)).lastrowid
    return {"id": mid, "kind": kind, "content": content}


def forget(path: str, uid: int, mid) -> bool:
    return isinstance(mid, int) and db.run(path, "DELETE FROM user_memories WHERE id = ? AND user_id = ?", mid, uid).rowcount == 1


def forget_all(path: str, uid: int) -> int:
    return db.run(path, "DELETE FROM user_memories WHERE user_id = ?", uid).rowcount


def briefing(path: str, uid: int, current: int | None) -> str:
    """대화를 시작할 때 비서가 알아야 할 것: 기억, 최근 대화 제목."""
    out = [f"#{m['id']} ({m['kind_ko']}, {m['saved_on']}) {m['content']}" for m in memories(path, uid)]
    past = [f"{c['updated_at'][:10]} \"{c['title']}\"" for c in listing(path, uid, 4) if c["id"] != current][:3]
    return " / ".join(([f"기억하는 것: {'; '.join(out)}"] if out else []) + ([f"최근 지난 대화: {', '.join(past)}"] if past else []))


def setup(path: str) -> None:
    for s in re.sub(r"--[^\n]*", "", MIGRATION.read_text(encoding="utf-8")).split(";\n"):
        if s.strip():
            db.run(path, s)


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(Path.cwd() / ".env")
    if sys.argv[1:] != ["--setup"]:
        sys.exit(__doc__)
    setup(os.getenv("MVP_DB") or "mysql:")
    print("만들었습니다.")
