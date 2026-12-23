"""보관 기간이 지난 민감 정보 파기. 하루 한 번 실행한다 (Windows 작업 스케줄러 등): python -m mvp.retention

기간은 법무 검토 전 제안값이며 .env 로 바꾼다.
  TRANSCRIPT_RETAIN_DAYS (기본 90): 통화 대화 기록과 통화 지시문(환자 연락처가 들어 있음). 통화를 걸 때 calls.retain_until 로 정해 둔다
  ANSWER_RETAIN_DAYS (기본 90): 예약 일시가 이만큼 지난 예약의 사전 질문 답변
  CHAT_RETAIN_DAYS (기본 90): 이만큼 쓰지 않은 대화. 비서의 기억은 회원이 지울 때까지 둔다
  health_profiles 는 행마다 정한 retain_until 이 지나면 지운다.
"""

import os
import sys
from datetime import date, timedelta
from pathlib import Path

from . import db


def days(name: str) -> int:
    return int(os.getenv(name) or 90)


def purge(path: str, today: date | None = None) -> dict:
    today = today or date.today()
    cutoff = (today - timedelta(days=days("ANSWER_RETAIN_DAYS"))).isoformat()
    out = {
        "calls": db.run(path, "UPDATE calls SET transcript = NULL, prompt = '[보관 기간 지나 파기]' "
                              "WHERE retain_until < ? AND prompt <> '[보관 기간 지나 파기]'", today.isoformat()).rowcount,
        "booking_answers": db.run(path, "DELETE a FROM booking_answers a JOIN bookings b ON b.id = a.booking_id "
                                        "WHERE b.starts_at < ?", cutoff).rowcount,
        "conversations": db.run(path, "DELETE FROM conversations WHERE updated_at < ?",
                                (today - timedelta(days=days("CHAT_RETAIN_DAYS"))).isoformat()).rowcount,
        "page_captures": db.run(path, "DELETE FROM page_captures WHERE expires_at <= UTC_TIMESTAMP()").rowcount,
        "health_profiles": db.run(path, "DELETE FROM health_profiles WHERE retain_until < ?", today.isoformat()).rowcount,
    }
    for table, n in out.items():
        if n:
            db.audit(path, "system", None, "purge", table, f"{n}건")
    return out


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(Path.cwd() / ".env")
    print(purge(sys.argv[1] if len(sys.argv) > 1 else os.getenv("MVP_DB") or "mysql:"))
