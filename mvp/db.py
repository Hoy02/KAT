"""MySQL 저장소 (스키마: docs/schema_mysql.sql, 접속: .env 의 MYSQL_*).

path 는 "mysql:<스키마>" 이다 ("mysql:" 만 주면 MYSQL_DATABASE). SQL 은 ? 자리 표시를 쓴다.
조회 결과의 시각·날짜는 이전 코드와 같은 문자열로 돌려준다: DATETIME → '2026-12-22T01:30:00+00:00'(UTC),
DATE → '2026-12-22', TIME → '10:00'. 시각을 넣을 때는 초와 오프셋까지 있는 ISO 문자열이나 UTC_TIMESTAMP() 를 쓴다
(MySQL 은 '10:30+09:00' 처럼 초가 없으면 잘못 읽는다).
"""

import json
import os
from contextlib import closing
from datetime import datetime

import pymysql
from pymysql.constants import FIELD_TYPE
from pymysql.converters import conversions

CONV = {**conversions, FIELD_TYPE.TIME: lambda s: s[:5], FIELD_TYPE.DATE: str,
        FIELD_TYPE.DATETIME: lambda s: s.replace(" ", "T")[:19] + "+00:00", FIELD_TYPE.NEWDECIMAL: float}


def connect(path: str) -> pymysql.connections.Connection:
    if not path.startswith("mysql:"):
        raise ValueError(f"DB 경로는 mysql:<스키마> 입니다: {path}")
    return pymysql.connect(host=os.getenv("MYSQL_HOST", "localhost"), port=int(os.getenv("MYSQL_PORT") or 3306),
                           user=os.environ["MYSQL_USER"], password=os.environ["MYSQL_PASSWORD"],
                           database=path.removeprefix("mysql:") or os.environ["MYSQL_DATABASE"], charset="utf8mb4",
                           autocommit=True, cursorclass=pymysql.cursors.DictCursor, conv=CONV,
                           init_command="SET time_zone = '+00:00'")  # 시각은 모두 UTC 로 저장


def _execute(cur, sql: str, args: tuple) -> None:
    if any(isinstance(a, datetime) and a.tzinfo for a in args):  # PyMySQL 은 시간대를 버린다: KST 가 UTC 칸에 들어가는 것을 막음
        raise TypeError("시간대가 있는 datetime 대신 ISO 문자열(초·오프셋 포함)을 넘기세요")
    # ? 자리를 PyMySQL 의 %s 로. 인자가 있을 때만 % 가 서식 문자라 LIKE 'P-%' 의 % 를 두 번 쓴다.
    # shortcut: SQL 문자열 안의 ? 글자도 바꿔 버림, 그런 SQL 이 생기면 파서로 교체
    cur.execute(sql.replace("%", "%%").replace("?", "%s") if args else sql, args or None)


def _exec(path: str, sql: str, args: tuple):
    """SQL 한 문장 실행. (커서, 결과 행). lastrowid·rowcount 는 연결을 닫아도 남는다."""
    with closing(connect(path)) as c:
        cur = c.cursor()
        _execute(cur, sql, args)
        return cur, cur.fetchall()


def rows(path: str, sql: str, *args) -> list[dict]:
    return [dict(r) for r in _exec(path, sql, args)[1]]


def one(path: str, sql: str, *args) -> dict | None:
    r = rows(path, sql, *args)
    return r[0] if r else None


def run(path: str, sql: str, *args):
    return _exec(path, sql, args)[0]


def batch(path: str, stmts: list[tuple]) -> list[dict]:
    """(sql, *args) 여러 문장을 한 트랜잭션·한 연결로 (@변수 공유). 하나라도 실패하면 모두 되돌린다. 마지막 문장의 결과 행을 돌려준다."""
    with closing(connect(path)) as c:
        c.begin()
        try:
            cur = c.cursor()
            for sql, *args in stmts:
                _execute(cur, sql, tuple(args))
            out = list(cur.fetchall())
            c.commit()
            return out
        except BaseException:
            c.rollback()
            raise


def ref_ids(ref: str) -> tuple[int | None, int | None]:
    """에이전트가 쓰는 'P-3'(파트너 예약) / 'C-5'(AI 전화 요청) → (booking_id, call_request_id)."""
    kind, _, n = ref.partition("-")
    if kind not in ("P", "C") or not n.isdigit():
        raise ValueError(f"P-숫자 또는 C-숫자가 아닙니다: {ref}")
    return (int(n), None) if kind == "P" else (None, int(n))


def add_event(path: str, ref: str, summary: str, detail: dict) -> None:
    run(path, "INSERT INTO agent_events (booking_id, call_request_id, summary, detail) VALUES (?, ?, ?, ?)",
        *ref_ids(ref), summary, json.dumps(detail, ensure_ascii=False))


def next_event(path: str, user_id, tries: int) -> dict | None:
    """그 회원의 예약(P-)·전화 요청(C-)에 대한, 처리 안 된 가장 오래된 이벤트. 다른 회원 것은 그 회원이 로그인할 때까지 남는다."""
    if user_id is None:
        return None
    return one(path, "SELECT e.* FROM agent_events e LEFT JOIN bookings b ON b.id = e.booking_id "
                     "LEFT JOIN call_requests r ON r.id = e.call_request_id "
                     "WHERE e.handled_at IS NULL AND e.attempts < ? AND (b.user_id = ? OR r.user_id = ?) ORDER BY e.id LIMIT 1",
               tries, user_id, user_id)


def payload(req: dict) -> dict:
    return json.loads(req["payload"])


def audit(path: str, actor_type: str, actor_id, action: str, table: str, target, ip: str | None = None) -> None:
    """누가 무엇을 열람·변경했는지 (민감 정보, 관리자 작업, 로그인). actor_type: user | staff | admin | agent | system"""
    run(path, "INSERT INTO audit_log (actor_type, actor_id, action, target_table, target_id, ip) VALUES (?, ?, ?, ?, ?, ?)",
        actor_type, None if actor_id is None else str(actor_id), action, table, str(target), ip)
