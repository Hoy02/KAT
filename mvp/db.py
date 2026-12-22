"""저장소. 병원(수신거부 포함), 문의·예약 요청, 통화 기록.

path 가 "mysql:<스키마>" 이면 MySQL(.env 의 MYSQL_*), 아니면 SQLite 파일.
shortcut: MySQL 이관(feature/mysql-migration) 동안 두 저장소를 함께 둔다, 모든 모듈이 MySQL 스키마로 옮겨지면 SQLite 부분 삭제.
"""

import json
import os
import sqlite3
from contextlib import closing

import pymysql

SCHEMA = """
-- 대화 밖에서 생긴 일 (병원 응답, 통화 결과). 웹 콘솔이 읽어 에이전트를 깨운다
CREATE TABLE IF NOT EXISTS agent_events (
  id INTEGER PRIMARY KEY,
  ref TEXT NOT NULL,                          -- P-n (파트너 예약) 또는 C-n (AI 전화 요청)
  summary TEXT NOT NULL,                      -- 화면에 보일 한 줄
  detail TEXT NOT NULL,                       -- 에이전트에게 줄 사실 (JSON)
  attempts INTEGER NOT NULL DEFAULT 0,
  handled_at TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
-- 보낸 리마인더·경과 확인 (같은 예약·종류·일시는 한 번만)
CREATE TABLE IF NOT EXISTS hospital_messages (
  id INTEGER PRIMARY KEY,
  ref TEXT NOT NULL,                          -- C-n (AI 전화 요청)
  hospital_id INTEGER NOT NULL,
  user_id INTEGER,
  direction TEXT NOT NULL,                    -- out(병원에 보냄) | in(병원이 보냄)
  phone TEXT NOT NULL,                        -- 병원 번호 (숫자만)
  content TEXT NOT NULL,
  status TEXT NOT NULL,                       -- mock | sent | blocked | received
  chat_room_id TEXT,
  kat_chat_id TEXT,                           -- 받은 문자의 KAT chatId (웹훅 재전송 중복 방지)
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS followups (
  ref TEXT NOT NULL,
  kind TEXT NOT NULL,
  at TEXT NOT NULL,                           -- 예약 일시 (바뀌면 새로 보냄)
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (ref, kind, at)
);
-- 회원(환자). 프로필 항목은 agent_data.SAMPLE_PATIENT 와 같은 키
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  name_en TEXT NOT NULL DEFAULT '',
  nationality TEXT NOT NULL DEFAULT '',
  korean TEXT NOT NULL DEFAULT '',
  gender TEXT NOT NULL DEFAULT '',
  age_group TEXT NOT NULL DEFAULT '',
  phone TEXT NOT NULL DEFAULT '',
  email TEXT NOT NULL DEFAULT '',
  stay_area TEXT NOT NULL DEFAULT '',
  stay_from TEXT NOT NULL,
  stay_to TEXT NOT NULL,
  consent_terms INTEGER NOT NULL,             -- 이용약관 (필수)
  consent_privacy INTEGER NOT NULL,           -- 개인정보 수집·이용 (필수)
  consent_health INTEGER NOT NULL,            -- 건강 정보(민감정보) 처리 (필수)
  consent_marketing INTEGER NOT NULL DEFAULT 0,  -- 혜택·소식 알림 (선택)
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS hospitals (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  phone TEXT NOT NULL,
  open_time TEXT NOT NULL DEFAULT '09:00',
  close_time TEXT NOT NULL DEFAULT '18:00',
  closed_days TEXT NOT NULL DEFAULT '6',      -- 쉬는 요일 (월=0 … 일=6, 쉼표 구분)
  opted_out INTEGER NOT NULL DEFAULT 0,       -- 1 이면 AI 전화 수신거부: 절대 발신하지 않음
  source TEXT,                                -- 정보 출처 (공공데이터, 지도 API 등)
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS requests (
  id INTEGER PRIMARY KEY,
  hospital_id INTEGER NOT NULL REFERENCES hospitals(id),
  payload TEXT NOT NULL,                      -- 검증된 요청 JSON (prompt.validate 결과)
  status TEXT NOT NULL DEFAULT 'draft',       -- draft → queued → calling → done | failed | blocked
  attempts INTEGER NOT NULL DEFAULT 0,
  next_at TEXT,                               -- 이 시각 이후에 발신 (UTC ISO)
  note TEXT,
  approved_at TEXT,                           -- 사용자가 통화(통화료·대리 문의)를 승인한 시각
  outcome TEXT,                               -- 통화로 알아낸 결과 JSON (확정 여부·일시·가격·통역), 에이전트가 기록
  user_id INTEGER REFERENCES users(id),       -- 요청한 회원 (MVP 서버 API 로 들어온 요청은 비어 있음)
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS calls (
  id INTEGER PRIMARY KEY,
  request_id INTEGER NOT NULL REFERENCES requests(id),
  kat_request_id TEXT UNIQUE NOT NULL,
  status TEXT NOT NULL DEFAULT 'DIALING',     -- DIALING 또는 KAT 상태 (COMPLETED, NO_ANSWER …)
  analysis_status TEXT,
  call_history_id TEXT,
  phone TEXT NOT NULL,
  prompt TEXT NOT NULL,                       -- 이 통화에 쓴 지시문 (감사용)
  transcript TEXT,                            -- 대화 줄 JSON
  found_by TEXT,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  fetch_deadline TEXT                         -- 이 시각까지 대화 기록을 다시 시도
);
-- 2단계 파트너 예약 시스템 (병원 id 는 agent_data 의 병원 id, hospitals 테이블과 별개)
CREATE TABLE IF NOT EXISTS partner_profiles (
  hospital_id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  profile TEXT NOT NULL,                      -- JSON: 시술·가격·의료진·유의사항·준비물·취소 정책·사전 질문·기본 예약 시간
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS slot_overrides (     -- 기본 예약 시간에 대한 날짜별 예외 (open=1 추가, 0 닫음)
  hospital_id INTEGER NOT NULL,
  date TEXT NOT NULL,
  time TEXT NOT NULL,
  open INTEGER NOT NULL,
  PRIMARY KEY (hospital_id, date, time)
);
CREATE TABLE IF NOT EXISTS bookings (
  id INTEGER PRIMARY KEY,
  hospital_id INTEGER NOT NULL,
  procedure TEXT NOT NULL,
  date TEXT NOT NULL,
  time TEXT NOT NULL,
  answers TEXT NOT NULL DEFAULT '{}',         -- 병원 사전 질문 답변 JSON
  sensitive_consent INTEGER NOT NULL DEFAULT 0,
  patient TEXT NOT NULL,                      -- 요청 시점의 환자 프로필 JSON
  user_id INTEGER REFERENCES users(id),
  status TEXT NOT NULL DEFAULT 'requested',   -- requested → confirmed → visited | no_show, requested → alternative, → canceled
  offer TEXT,                                 -- 병원이 제안한 다른 시간 JSON 목록
  message TEXT,                               -- 병원이 남긴 말
  history TEXT NOT NULL DEFAULT '[]',         -- 상태 이력 JSON
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
-- 같은 시간에 진행 중인 예약은 하나만 (동시 요청 경쟁 방지)
CREATE UNIQUE INDEX IF NOT EXISTS one_active_booking ON bookings (hospital_id, date, time) WHERE status IN ('requested', 'confirmed');
CREATE TABLE IF NOT EXISTS waitlist (
  id INTEGER PRIMARY KEY,
  hospital_id INTEGER NOT NULL,
  date TEXT NOT NULL,
  procedure TEXT NOT NULL,
  patient TEXT NOT NULL,
  user_id INTEGER REFERENCES users(id),
  notified_at TEXT,                           -- 자리가 나서 알린 시각
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS notices (            -- 환자가 병원에 보낸 지각·도착 알림
  id INTEGER PRIMARY KEY,
  booking_id INTEGER NOT NULL REFERENCES bookings(id),
  kind TEXT NOT NULL,
  minutes INTEGER,
  message TEXT,
  read_at TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def connect(path: str) -> sqlite3.Connection:
    c = sqlite3.connect(path, timeout=10, isolation_level=None)  # autocommit: 문장마다 바로 반영
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    return c


def is_mysql(path: str) -> bool:
    return path.startswith("mysql:")


def connect_mysql(path: str) -> pymysql.connections.Connection:
    return pymysql.connect(host=os.getenv("MYSQL_HOST", "localhost"), port=int(os.getenv("MYSQL_PORT") or 3306),
                           user=os.environ["MYSQL_USER"], password=os.environ["MYSQL_PASSWORD"],
                           database=path.removeprefix("mysql:") or os.environ["MYSQL_DATABASE"], charset="utf8mb4",
                           autocommit=True, cursorclass=pymysql.cursors.DictCursor,
                           init_command="SET time_zone = '+00:00'")  # 시각은 모두 UTC 로 저장


def _exec(path: str, sql: str, args: tuple):
    """SQL 한 문장 실행. (커서, 결과 행) — 행은 연결을 닫기 전에 읽어 둔다. lastrowid·rowcount 는 닫아도 남는다."""
    if not is_mysql(path):
        with closing(connect(path)) as c:
            cur = c.execute(sql, args)
            return cur, cur.fetchall()
    with closing(connect_mysql(path)) as c:
        cur = c.cursor()
        # SQLite 식 ? 자리를 PyMySQL 의 %s 로. 인자가 있을 때만 % 가 서식 문자라 LIKE 'P-%' 의 % 를 두 번 쓴다.
        # shortcut: SQL 문자열 안의 ? 글자도 바꿔 버림, 그런 SQL 이 생기면 파서로 교체
        cur.execute(sql.replace("%", "%%").replace("?", "%s") if args else sql, args or None)
        return cur, cur.fetchall()


def init(path: str) -> None:
    if is_mysql(path):  # MySQL 스키마는 docs/schema_mysql.sql 로 만든다 (여기서 지우거나 바꾸지 않음)
        return
    with closing(connect(path)) as c:
        c.executescript(SCHEMA)
        for table, col in [("requests", "outcome TEXT"), ("requests", "user_id INTEGER"),  # 이전 DB 이어 쓰기
                           ("bookings", "user_id INTEGER"), ("waitlist", "user_id INTEGER"),
                           ("hospital_messages", "kat_chat_id TEXT")]:
            if col.split()[0] not in {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col}")


def rows(path: str, sql: str, *args) -> list[dict]:
    return [dict(r) for r in _exec(path, sql, args)[1]]


def one(path: str, sql: str, *args) -> dict | None:
    r = rows(path, sql, *args)
    return r[0] if r else None


def run(path: str, sql: str, *args):
    return _exec(path, sql, args)[0]


def add_event(path: str, ref: str, summary: str, detail: dict) -> None:
    run(path, "INSERT INTO agent_events (ref, summary, detail) VALUES (?, ?, ?)",
        ref, summary, json.dumps(detail, ensure_ascii=False))


def next_event(path: str, user_id, tries: int) -> dict | None:
    """그 회원의 예약(P-)·전화 요청(C-)에 대한, 처리 안 된 가장 오래된 이벤트. 다른 회원 것은 그 회원이 로그인할 때까지 남는다."""
    if user_id is None:
        return None
    return one(path, "SELECT e.* FROM agent_events e WHERE e.handled_at IS NULL AND e.attempts < ? AND ("
                     "(e.ref LIKE 'P-%' AND EXISTS (SELECT 1 FROM bookings b WHERE b.id = CAST(substr(e.ref, 3) AS INTEGER) AND b.user_id = ?)) OR "
                     "(e.ref LIKE 'C-%' AND EXISTS (SELECT 1 FROM requests r WHERE r.id = CAST(substr(e.ref, 3) AS INTEGER) AND r.user_id = ?))"
                     ") ORDER BY e.id LIMIT 1", tries, user_id, user_id)


def payload(req: dict) -> dict:
    return json.loads(req["payload"])
