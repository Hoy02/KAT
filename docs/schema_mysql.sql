-- 운영 DB 구성안 (docs/db-schema-plan.html) 기준 MySQL 8.0 스키마. 테이블 29개.
-- 시각은 모두 UTC DATETIME 으로 저장한다: 접속 직후 SET time_zone = '+00:00'.
-- 민감 컬럼(VARBINARY)은 앱에서 암호화한 값을 넣는다. 평문을 넣지 않는다.

SET NAMES utf8mb4;
SET time_zone = '+00:00';
SET FOREIGN_KEY_CHECKS = 0;
DROP TABLE IF EXISTS page_captures, hospital_photos, mission_contacts, missions, audit_log, followups, agent_events, hospital_messages, calls, price_quotes, price_checks, call_requests,
  notices, waitlist, slot_overrides, slot_rules, booking_answers, booking_events, bookings,
  hospital_staff, partner_settings, doctors, hospital_procedures, procedures, contact_optouts, hospital_registry, hospital_checks, verify_queue, resolve_steps, hospital_facts, hospital_hours_info, hospital_hours, hospitals,
  user_memories, chat_events, conversations, user_sessions, health_profiles, consents, user_logins, users;
SET FOREIGN_KEY_CHECKS = 1;

-- ───────── 회원·동의 ─────────
CREATE TABLE users (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  email         VARCHAR(255) NOT NULL DEFAULT '',
  name          VARCHAR(100) NOT NULL,
  name_en       VARCHAR(100) NOT NULL DEFAULT '',
  nationality   VARCHAR(50)  NOT NULL DEFAULT '',
  preferred_lang VARCHAR(20) NOT NULL DEFAULT '',
  korean        VARCHAR(30)  NOT NULL DEFAULT '',  -- 한국어 수준
  gender        VARCHAR(20)  NOT NULL DEFAULT '',
  age_group     VARCHAR(20)  NOT NULL DEFAULT '',
  phone         VARCHAR(40)  NOT NULL DEFAULT '',
  stay_area     VARCHAR(100) NOT NULL DEFAULT '',
  stay_from     DATE NULL,
  stay_to       DATE NULL,
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  deleted_at    DATETIME NULL,                      -- 탈퇴 표시. 보관 기간이 지나면 행을 파기
  KEY ix_users_email (email),                       -- 로그인 식별은 user_logins.subject
  CHECK (stay_to IS NULL OR stay_from IS NULL OR stay_to >= stay_from)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='회원(환자)';

CREATE TABLE user_logins (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  user_id       BIGINT UNSIGNED NOT NULL,
  provider      ENUM('email','google','apple') NOT NULL,
  subject       VARCHAR(255) NOT NULL,              -- email 로그인은 이메일, 소셜은 제공자 사용자 id
  password_hash VARCHAR(255) NULL,                  -- email 로그인만. 평문 저장 금지
  last_login_at DATETIME NULL,
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uq_login (provider, subject),
  CONSTRAINT fk_login_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='회원 로그인 수단';

CREATE TABLE consents (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  user_id       BIGINT UNSIGNED NOT NULL,
  kind          ENUM('terms','privacy','health','marketing') NOT NULL,
  version       VARCHAR(20) NOT NULL,               -- 동의한 약관 버전
  agreed_at     DATETIME NOT NULL,
  withdrawn_at  DATETIME NULL,
  channel       VARCHAR(30) NOT NULL DEFAULT 'web',
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY ix_consent_user (user_id, kind, agreed_at),
  CONSTRAINT fk_consent_user FOREIGN KEY (user_id) REFERENCES users(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='동의 이력. 종류별 최신 행이 현재 상태';

CREATE TABLE health_profiles (
  user_id         BIGINT UNSIGNED PRIMARY KEY,
  allergies       VARBINARY(4096) NULL,             -- 암호화
  medications     VARBINARY(4096) NULL,             -- 암호화
  prev_procedures VARBINARY(4096) NULL,             -- 암호화
  consent_id      BIGINT UNSIGNED NOT NULL,         -- 민감정보(health) 동의
  retain_until    DATE NOT NULL,
  created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  CONSTRAINT fk_health_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
  CONSTRAINT fk_health_consent FOREIGN KEY (consent_id) REFERENCES consents(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='민감: 건강 정보';

CREATE TABLE user_sessions (
  token_hash    CHAR(64) PRIMARY KEY,               -- 토큰 원문은 저장하지 않는다 (sha256)
  user_id       BIGINT UNSIGNED NOT NULL,
  expires_at    DATETIME NOT NULL,
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY ix_session_user (user_id),
  CONSTRAINT fk_session_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='회원 로그인 유지';

CREATE TABLE conversations (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  user_id       BIGINT UNSIGNED NOT NULL,
  title         VARBINARY(400) NULL,                -- 암호화. 첫 메시지 앞부분
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY ix_conv_user (user_id, updated_at),
  CONSTRAINT fk_conv_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='회원의 대화. CHAT_RETAIN_DAYS 동안 쓰지 않으면 파기';

CREATE TABLE chat_events (
  conversation_id BIGINT UNSIGNED NOT NULL,
  seq           INT UNSIGNED NOT NULL,
  body          MEDIUMBLOB NOT NULL,                -- 암호화. 화면에 그린 이벤트 하나 (말, 로그, 카드)
  PRIMARY KEY (conversation_id, seq),
  CONSTRAINT fk_event_conv FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='민감: 대화 내용';

CREATE TABLE user_memories (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  user_id       BIGINT UNSIGNED NOT NULL,
  kind          ENUM('preference','plan','interest','health') NOT NULL,  -- health: 따로 동의를 받은 것만
  content       VARBINARY(1500) NOT NULL,           -- 암호화
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY ix_memory_user (user_id),
  CONSTRAINT fk_memory_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='민감: 비서가 기억하는 것. 회원이 보고 지울 수 있다';

-- ───────── 병원 ─────────
CREATE TABLE hospitals (
  id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  ykiho           VARCHAR(120) NULL,                -- HIRA 요양기관기호. 직접 등록한 병원은 비어 있을 수 있음
  name            VARCHAR(150) NOT NULL,
  name_en         VARCHAR(150) NOT NULL DEFAULT '',
  address         VARCHAR(300) NOT NULL DEFAULT '',
  gu              VARCHAR(30)  NOT NULL DEFAULT '',
  dong            VARCHAR(30)  NOT NULL DEFAULT '',
  lat             DECIMAL(10,7) NULL,
  lng             DECIMAL(10,7) NULL,
  phone           VARCHAR(40)  NOT NULL,
  homepage        VARCHAR(300) NOT NULL DEFAULT '',
  departments     VARCHAR(300) NOT NULL DEFAULT '',
  partner_status  ENUM('none','pending','active','ended') NOT NULL DEFAULT 'none',
  source          VARCHAR(50)  NOT NULL DEFAULT '',
  source_synced_at DATETIME NULL,
  created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uq_hospital_ykiho (ykiho),
  KEY ix_hospital_gu (gu)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='병원 마스터';

CREATE TABLE hospital_hours (
  hospital_id   BIGINT UNSIGNED NOT NULL,
  weekday       TINYINT NOT NULL,                   -- 월=0 … 일=6. 쉬는 요일은 행이 없음
  open_time     TIME NOT NULL,
  close_time    TIME NOT NULL,
  break_start   TIME NULL,                          -- 점심시간 (모르면 비움)
  break_end     TIME NULL,
  PRIMARY KEY (hospital_id, weekday),
  CHECK (weekday BETWEEN 0 AND 6),
  CHECK (close_time > open_time),
  CONSTRAINT fk_hours_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='영업시간. 행이 하나도 없으면 휴무가 아니라 모름';

CREATE TABLE hospital_hours_info (
  hospital_id   BIGINT UNSIGNED PRIMARY KEY,
  status        ENUM('found','conflict','not_found') NOT NULL,  -- conflict: 출처끼리 달라 겹치는 시간만 저장
  source        ENUM('web','hospital') NULL,        -- hospital: 병원이 문자·통화로 직접 알려 줌
  source_url    VARCHAR(500) NOT NULL DEFAULT '',
  evidence      VARCHAR(500) NOT NULL DEFAULT '',   -- 근거 문구 원문
  open_holidays BOOLEAN NOT NULL DEFAULT FALSE,     -- 공휴일 진료가 확인된 경우만 TRUE
  checked_at    DATETIME NULL,                      -- 영업시간을 확인한 시각
  tried_at      DATETIME NOT NULL,                  -- 마지막 조사 시각 (못 찾은 경우 포함)
  CONSTRAINT fk_hinfo_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='영업시간의 출처·확인일. 행이 없으면 샘플·직접 등록';

CREATE TABLE hospital_facts (
  hospital_id   BIGINT UNSIGNED NOT NULL,
  field         VARCHAR(30) NOT NULL,               -- details.py 의 FIELDS·LINKS. _tried: 마지막 조사 시각
  value         VARCHAR(1000) NOT NULL,
  evidence      VARCHAR(1500) NOT NULL,             -- 근거 문구 원문
  source        ENUM('web','call','sms') NOT NULL,  -- call·sms: 병원이 직접 답함
  source_url    VARCHAR(500) NOT NULL DEFAULT '',
  checked_at    DATETIME NOT NULL,
  PRIMARY KEY (hospital_id, field),
  CONSTRAINT fk_fact_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='병원 상세 정보 (오시는 길, 의료진, 예약 링크 …)';

CREATE TABLE hospital_photos (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  hospital_id   BIGINT UNSIGNED NOT NULL,
  position      SMALLINT NOT NULL DEFAULT 0,        -- 가장 작은 것이 대표 사진
  caption       VARCHAR(60) NOT NULL DEFAULT '',
  width         SMALLINT UNSIGNED NOT NULL,
  height        SMALLINT UNSIGNED NOT NULL,
  jpeg          MEDIUMBLOB NOT NULL,                -- 다시 인코딩해 위치 정보 등 메타데이터를 뺀 것
  uploaded_by   BIGINT UNSIGNED NULL,               -- 사용 권한을 확인하고 올린 병원 관리자
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY ix_photo_hospital (hospital_id, position, id),
  CONSTRAINT fk_photo_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='파트너 병원이 올린 사진';

CREATE TABLE page_captures (
  token         CHAR(32) PRIMARY KEY,               -- 추측할 수 없는 주소
  hospital_id   BIGINT UNSIGNED NOT NULL,
  url           VARCHAR(500) NOT NULL,
  is_home       BOOLEAN NOT NULL,                   -- 홈페이지 첫 화면 (병원 카드의 대체 이미지로 씀)
  jpeg          MEDIUMBLOB NOT NULL,
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  expires_at    DATETIME NOT NULL,
  KEY ix_capture_expiry (expires_at),
  KEY ix_capture_hospital (hospital_id, is_home, expires_at),
  CONSTRAINT fk_capture_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='AI 가 연 병원 페이지의 화면 (CAPTURE_HOURS 뒤 삭제)';

CREATE TABLE hospital_checks (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  hospital_id   BIGINT UNSIGNED NOT NULL,
  field         VARCHAR(20) NOT NULL,                -- homepage, address, phone, specialists
  status        ENUM('confirmed','corrected','conflict','not_found') NOT NULL,  -- corrected: 근거가 분명해 고침, conflict: 달라서 병원에 물어야 함
  listed_value  VARCHAR(300) NOT NULL DEFAULT '',    -- 검증 전 값
  found_value   VARCHAR(300) NOT NULL DEFAULT '',
  evidence      VARCHAR(500) NOT NULL DEFAULT '',    -- 근거 문구
  source        ENUM('web','call','sms') NOT NULL,
  source_url    VARCHAR(500) NOT NULL DEFAULT '',
  checked_at    DATETIME NOT NULL,
  KEY ix_check_latest (hospital_id, field, id),
  CONSTRAINT fk_check_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='병원 정보 검증 기록. 지우지 않고 쌓으며, 항목마다 가장 최근 줄이 지금 상태';

CREATE TABLE verify_queue (
  hospital_id   BIGINT UNSIGNED PRIMARY KEY,
  seen          INT UNSIGNED NOT NULL DEFAULT 1,     -- 환자에게 보인 횟수. 많이 본 병원부터 검증한다
  asked_at      DATETIME NOT NULL,
  CONSTRAINT fk_queue_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='뒤에서 검증할 병원';

CREATE TABLE resolve_steps (
  id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  hospital_id     BIGINT UNSIGNED NOT NULL,
  step            VARCHAR(20) NOT NULL,                -- site, variants, places, search, ask (resolve.py 의 STEPS)
  result          ENUM('helped','no_help','error','draft','sent','answered','unclear','dropped') NOT NULL,
  note            VARCHAR(1000) NOT NULL DEFAULT '',   -- ask 의 draft: 보낼 문안
  call_request_id BIGINT UNSIGNED NULL,
  at              DATETIME NOT NULL,
  KEY ix_step_latest (hospital_id, step, id),
  KEY ix_step_day (step, at),
  CONSTRAINT fk_step_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='병원 정보 확인 과제가 어떤 방법을 써 봤는지';

CREATE TABLE hospital_registry (
  hospital_id        BIGINT UNSIGNED PRIMARY KEY,
  inbound_listed     BOOLEAN NOT NULL DEFAULT TRUE,     -- 외국인환자 유치기관 명단과 대조됨. 행이 없으면 '명단에서 못 찾음'이지 미등록이 아님
  as_of              DATE NOT NULL,                     -- 받은 파일의 날짜 (등록 확인일이 아님)
  opened_on          DATE NULL,
  doctors            SMALLINT UNSIGNED NULL,
  derm_specialists   SMALLINT UNSIGNED NULL,            -- 피부과 전문의 수. 진료과목에 피부과가 있어도 0명일 수 있음
  ps_specialists     SMALLINT UNSIGNED NULL,
  specialists        VARCHAR(300) NOT NULL DEFAULT '',  -- 전문의 과목별 인원 원문
  raw_phone          VARCHAR(40)  NOT NULL DEFAULT '',  -- 고치기 전 원문
  raw_homepage       VARCHAR(300) NOT NULL DEFAULT '',
  issues             VARCHAR(300) NOT NULL DEFAULT '',  -- 불러올 때 고치거나 버린 것
  CONSTRAINT fk_registry_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='공공데이터 원본 정보. 틀릴 수 있으므로 확인된 사실과 나눠 둔다';

CREATE TABLE contact_optouts (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  hospital_id   BIGINT UNSIGNED NOT NULL,
  channel       ENUM('call','sms','all') NOT NULL,
  opted_out_at  DATETIME NOT NULL,
  reason        VARCHAR(300) NOT NULL DEFAULT '',
  recorded_by   VARCHAR(100) NOT NULL,
  revoked_at    DATETIME NULL,                      -- 거부 해제
  KEY ix_optout_hospital (hospital_id, revoked_at),
  CONSTRAINT fk_optout_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='AI 전화·문자 수신거부 이력. 발신 전 필수 확인';

CREATE TABLE procedures (
  id                BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  code              VARCHAR(50)  NOT NULL,
  name_ko           VARCHAR(100) NOT NULL,
  name_en           VARCHAR(100) NOT NULL DEFAULT '',
  summary           TEXT NULL,
  downtime_days     SMALLINT NULL,
  min_interval_days SMALLINT NULL,
  caution           TEXT NULL,
  source            VARCHAR(200) NOT NULL DEFAULT '',
  reviewed_by       VARCHAR(100) NULL,              -- 의료 자문 검수자
  reviewed_at       DATETIME NULL,
  created_at        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uq_procedure_code (code),
  UNIQUE KEY uq_procedure_name (name_ko)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='시술 카드';

CREATE TABLE hospital_procedures (
  hospital_id   BIGINT UNSIGNED NOT NULL,
  procedure_id  BIGINT UNSIGNED NOT NULL,
  price_min     INT UNSIGNED NULL,                  -- 원
  price_max     INT UNSIGNED NULL,
  price_note    VARCHAR(200) NOT NULL DEFAULT '',
  source        ENUM('partner','call','web','sample') NOT NULL,  -- sample: 화면·흐름 확인용 가정 값
  verified_at   DATETIME NULL,
  PRIMARY KEY (hospital_id, procedure_id),
  CHECK (price_max IS NULL OR price_min IS NULL OR price_max >= price_min),
  CONSTRAINT fk_hp_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE,
  CONSTRAINT fk_hp_procedure FOREIGN KEY (procedure_id) REFERENCES procedures(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='병원별 시술·가격';

CREATE TABLE doctors (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  hospital_id   BIGINT UNSIGNED NOT NULL,
  display_name  VARCHAR(100) NOT NULL,
  specialty     VARCHAR(100) NOT NULL DEFAULT '',
  career        TEXT NULL,
  procedures    JSON NULL,                          -- 담당 시술 이름 목록
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CONSTRAINT fk_doctor_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='의료진';

CREATE TABLE partner_settings (
  hospital_id       BIGINT UNSIGNED PRIMARY KEY,
  interpreter_langs JSON NULL,
  prepare           TEXT NULL,
  cancel_policy     TEXT NULL,
  required_fields   JSON NULL,                      -- 병원 사전 질문 [{key,label,sensitive,optional}]
  notes             JSON NULL,                      -- 시술 이름 → 유의사항
  guides            JSON NULL,                      -- 예약 후 안내 [{when,procedure,topic,text}]
  updated_at        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  CONSTRAINT fk_ps_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='파트너 병원 정책';

CREATE TABLE hospital_staff (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  hospital_id   BIGINT UNSIGNED NOT NULL,
  email         VARCHAR(255) NOT NULL,
  password_hash VARCHAR(255) NOT NULL,
  role          ENUM('owner','staff') NOT NULL DEFAULT 'staff',
  last_login_at DATETIME NULL,
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uq_staff_email (email),
  CONSTRAINT fk_staff_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='병원 관리자 계정';

-- ───────── 파트너 예약 ─────────
CREATE TABLE bookings (
  id               BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  user_id          BIGINT UNSIGNED NOT NULL,
  hospital_id      BIGINT UNSIGNED NOT NULL,
  procedure_id     BIGINT UNSIGNED NOT NULL,
  starts_at        DATETIME NOT NULL,
  status           ENUM('requested','confirmed','alternative','visited','no_show','canceled') NOT NULL DEFAULT 'requested',
  offer            JSON NULL,                       -- 병원이 제안한 다른 시간 목록
  message          TEXT NULL,
  patient_snapshot JSON NOT NULL,                   -- 요청 시점 연락용 프로필 (이름·국적·연락처·체류일). 건강 정보 제외
  sensitive_consent BOOLEAN NOT NULL DEFAULT FALSE,  -- 민감정보(건강) 별도 동의
  created_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  -- 같은 시각에 진행 중인 예약은 하나만 (MySQL 에 부분 인덱스가 없어 생성 컬럼 + NULL 로 대신)
  active_slot      TINYINT GENERATED ALWAYS AS (IF(status IN ('requested','confirmed'), 1, NULL)) VIRTUAL,
  UNIQUE KEY uq_one_active_booking (hospital_id, starts_at, active_slot),
  KEY ix_booking_user (user_id),
  CONSTRAINT fk_booking_user FOREIGN KEY (user_id) REFERENCES users(id),
  CONSTRAINT fk_booking_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id),
  CONSTRAINT fk_booking_procedure FOREIGN KEY (procedure_id) REFERENCES procedures(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='파트너 예약';

CREATE TABLE booking_events (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  booking_id    BIGINT UNSIGNED NOT NULL,
  at            DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  actor         ENUM('patient','hospital','agent','system') NOT NULL,
  status        ENUM('requested','confirmed','alternative','visited','no_show','canceled') NOT NULL,
  note          TEXT NULL,
  KEY ix_be_booking (booking_id, at),
  CONSTRAINT fk_be_booking FOREIGN KEY (booking_id) REFERENCES bookings(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='예약 상태 이력';

CREATE TABLE booking_answers (
  booking_id    BIGINT UNSIGNED NOT NULL,
  field_key     VARCHAR(50) NOT NULL,
  value         VARBINARY(4096) NOT NULL,           -- 암호화
  is_sensitive  BOOLEAN NOT NULL DEFAULT FALSE,
  consent_id    BIGINT UNSIGNED NULL,               -- is_sensitive 면 필수
  PRIMARY KEY (booking_id, field_key),
  CHECK (is_sensitive = FALSE OR consent_id IS NOT NULL),
  CONSTRAINT fk_ba_booking FOREIGN KEY (booking_id) REFERENCES bookings(id) ON DELETE CASCADE,
  CONSTRAINT fk_ba_consent FOREIGN KEY (consent_id) REFERENCES consents(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='민감: 병원 사전 질문 답변';

CREATE TABLE slot_rules (
  hospital_id   BIGINT UNSIGNED NOT NULL,
  weekday       TINYINT NOT NULL,                   -- 월=0 … 일=6
  time          TIME NOT NULL,
  PRIMARY KEY (hospital_id, weekday, time),
  CHECK (weekday BETWEEN 0 AND 6),
  CONSTRAINT fk_sr_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='기본 예약 시간';

CREATE TABLE slot_overrides (
  hospital_id   BIGINT UNSIGNED NOT NULL,
  date          DATE NOT NULL,
  time          TIME NOT NULL,
  open          BOOLEAN NOT NULL,                   -- TRUE 추가, FALSE 닫음
  PRIMARY KEY (hospital_id, date, time),
  CONSTRAINT fk_so_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='날짜별 예약 시간 예외';

CREATE TABLE waitlist (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  hospital_id   BIGINT UNSIGNED NOT NULL,
  date          DATE NOT NULL,
  procedure_id  BIGINT UNSIGNED NOT NULL,
  user_id       BIGINT UNSIGNED NOT NULL,
  notified_at   DATETIME NULL,
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY ix_wait_slot (hospital_id, date, notified_at),
  CONSTRAINT fk_wait_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id),
  CONSTRAINT fk_wait_procedure FOREIGN KEY (procedure_id) REFERENCES procedures(id),
  CONSTRAINT fk_wait_user FOREIGN KEY (user_id) REFERENCES users(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='대기 명단';

CREATE TABLE notices (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  booking_id    BIGINT UNSIGNED NOT NULL,
  kind          VARCHAR(20) NOT NULL,               -- late | arrived
  minutes       SMALLINT NULL,
  message       TEXT NULL,
  read_at       DATETIME NULL,
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CONSTRAINT fk_notice_booking FOREIGN KEY (booking_id) REFERENCES bookings(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='환자 → 병원 지각·도착 알림';

-- ───────── AI 전화·문자 (비파트너) ─────────
CREATE TABLE call_requests (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  user_id       BIGINT UNSIGNED NULL,               -- API 로 들어온 요청은 비어 있을 수 있음
  hospital_id   BIGINT UNSIGNED NOT NULL,
  procedure_id  BIGINT UNSIGNED NULL,
  payload       JSON NOT NULL,                      -- 검증된 요청 (prompt.validate 결과)
  status        ENUM('draft','queued','calling','done','failed','blocked','sms','canceled') NOT NULL DEFAULT 'draft',  -- sms: 문자 문의(발신 안 함)
  attempts      SMALLINT NOT NULL DEFAULT 0,
  next_at       DATETIME NULL,
  approved_at   DATETIME NULL,                      -- 사용자가 통화(통화료·대리 문의)를 승인한 시각
  outcome       JSON NULL,
  quote_state   JSON NULL,                          -- 가격 확인 진행: {ids, heard, asked} (quotes.py)
  note          VARCHAR(500) NULL,
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY ix_cr_queue (status, next_at),
  KEY ix_cr_user (user_id),
  CONSTRAINT fk_cr_user FOREIGN KEY (user_id) REFERENCES users(id),
  CONSTRAINT fk_cr_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id),
  CONSTRAINT fk_cr_procedure FOREIGN KEY (procedure_id) REFERENCES procedures(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='비파트너 AI 전화 요청 (MVP requests)';

CREATE TABLE price_quotes (
  id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  hospital_id     BIGINT UNSIGNED NOT NULL,
  procedure_id    BIGINT UNSIGNED NOT NULL,
  shots           INT UNSIGNED NULL,                -- NULL: 확인 안 됨
  variant         VARCHAR(40) NOT NULL DEFAULT '',  -- 기종 (예: 울쎄라 프라임)
  amount_min      INT UNSIGNED NOT NULL,            -- 원. 병원이 말한 금액 그대로 (부가세를 더하지 않음)
  amount_max      INT UNSIGNED NULL,                -- 범위로 말했을 때만
  vat             ENUM('included','excluded') NULL, -- NULL: 확인 안 됨
  extra_cost      VARCHAR(200) NULL,                -- 추가 비용에 대한 병원 답. NULL: 확인 안 됨
  evidence        VARCHAR(1000) NOT NULL,           -- 병원이 한 말 (환자 이름·연락처는 지움)
  source          ENUM('call','sms','web') NOT NULL, -- web: 병원 홈페이지
  source_url      VARCHAR(500) NOT NULL DEFAULT '', -- web 일 때 읽은 페이지
  call_request_id BIGINT UNSIGNED NULL,             -- 처음 알게 된 문의
  valid_until     DATE NULL,                        -- 병원이 직접 말한 기한. NULL: 말하지 않음
  checked_at      DATETIME NOT NULL,                -- 금액을 들은 시각
  expires_at      DATETIME NOT NULL,                -- 우리가 정한 재확인 시각 (병원이 약속한 기한이 아님). 지나면 쓰지 않음
  created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY ix_quote_lookup (hospital_id, procedure_id, checked_at),
  CHECK (amount_max IS NULL OR amount_max > amount_min),
  CONSTRAINT fk_quote_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE,
  CONSTRAINT fk_quote_procedure FOREIGN KEY (procedure_id) REFERENCES procedures(id),
  CONSTRAINT fk_quote_request FOREIGN KEY (call_request_id) REFERENCES call_requests(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='병원이 통화·문자로 말했거나 홈페이지에 올린 가격. 다른 환자에게도 쓰인다';

CREATE TABLE price_checks (
  hospital_id   BIGINT UNSIGNED NOT NULL,
  procedure_id  BIGINT UNSIGNED NOT NULL,
  found         SMALLINT NOT NULL,                  -- 마지막 조사에서 찾은 가격 수
  tried_at      DATETIME NOT NULL,
  PRIMARY KEY (hospital_id, procedure_id),
  CONSTRAINT fk_pcheck_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE,
  CONSTRAINT fk_pcheck_procedure FOREIGN KEY (procedure_id) REFERENCES procedures(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='홈페이지 가격 조사 이력 (같은 병원을 자주 다시 찾지 않게)';

CREATE TABLE calls (
  id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  call_request_id BIGINT UNSIGNED NOT NULL,
  kat_request_id  VARCHAR(100) NOT NULL,
  status          VARCHAR(30) NOT NULL DEFAULT 'DIALING',  -- DIALING 또는 KAT 상태
  analysis_status VARCHAR(30) NULL,
  call_history_id VARCHAR(100) NULL,
  phone           VARCHAR(40) NOT NULL,
  prompt          MEDIUMTEXT NOT NULL,              -- 이 통화에 쓴 지시문 (감사용)
  transcript      JSON NULL,
  found_by        VARCHAR(30) NULL,
  started_at      DATETIME NOT NULL,
  ended_at        DATETIME NULL,
  fetch_deadline  DATETIME NULL,
  retain_until    DATE NULL,                        -- 대화 기록 파기 기준일
  UNIQUE KEY uq_kat_request (kat_request_id),
  KEY ix_call_status (status, started_at),
  CONSTRAINT fk_call_request FOREIGN KEY (call_request_id) REFERENCES call_requests(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='민감: 통화 기록';

CREATE TABLE hospital_messages (
  id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  call_request_id BIGINT UNSIGNED NOT NULL,
  hospital_id     BIGINT UNSIGNED NOT NULL,
  direction       ENUM('out','in') NOT NULL,
  phone           VARCHAR(40) NOT NULL,
  content         TEXT NOT NULL,
  status          ENUM('mock','sent','blocked','received','queued','sending','failed','canceled') NOT NULL,  -- queued: 영업시간까지 대기
  send_at         DATETIME NULL,                    -- 예약 발송 시각 (바로 보낸 문자는 비움)
  chat_room_id    VARCHAR(100) NULL,
  kat_chat_id     VARCHAR(100) NULL,                -- 웹훅 재전송 중복 방지
  ref             VARCHAR(24) AS (CONCAT('C-', call_request_id)) VIRTUAL,
  created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uq_kat_chat (kat_chat_id),
  KEY ix_msg_request (call_request_id, direction),
  KEY ix_msg_queue (status, send_at),
  CONSTRAINT fk_msg_request FOREIGN KEY (call_request_id) REFERENCES call_requests(id),
  CONSTRAINT fk_msg_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='병원과 주고받은 문자';

-- ───────── 에이전트·운영 ─────────
-- booking_id 와 call_request_id 중 정확히 하나. (CHECK 에 쓰는 FK 컬럼은 MySQL 제약상 ON DELETE 동작을 둘 수 없음)
CREATE TABLE agent_events (
  id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  booking_id      BIGINT UNSIGNED NULL,
  call_request_id BIGINT UNSIGNED NULL,
  summary         VARCHAR(300) NOT NULL,
  detail          JSON NOT NULL,
  attempts        SMALLINT NOT NULL DEFAULT 0,
  handled_at      DATETIME NULL,
  created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  ref             VARCHAR(24) AS (COALESCE(CONCAT('P-', booking_id), CONCAT('C-', call_request_id))) VIRTUAL,  -- 에이전트가 쓰는 P-n / C-n
  CHECK ((booking_id IS NULL) <> (call_request_id IS NULL)),
  KEY ix_ae_pending (handled_at, id),
  CONSTRAINT fk_ae_booking FOREIGN KEY (booking_id) REFERENCES bookings(id),
  CONSTRAINT fk_ae_request FOREIGN KEY (call_request_id) REFERENCES call_requests(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='대화 밖에서 생긴 일 (에이전트를 깨움)';

CREATE TABLE missions (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  user_id       BIGINT UNSIGNED NOT NULL,
  status        ENUM('active','asking','confirmed','ended','canceled') NOT NULL DEFAULT 'active',  -- asking: 환자가 정할 것이 있음
  plan          JSON NOT NULL,                      -- 환자가 승인한 범위 (시술, 희망 시간, 금액 상한, 전화·연락처 허용)
  result        JSON NULL,                          -- 확정된 병원과 일시
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  KEY ix_mission_user (user_id, status),
  KEY ix_mission_status (status),
  CONSTRAINT fk_mission_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='환자가 맡긴 예약';

CREATE TABLE mission_contacts (
  id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  mission_id      BIGINT UNSIGNED NOT NULL,
  hospital_id     BIGINT UNSIGNED NOT NULL,
  call_request_id BIGINT UNSIGNED NULL,
  state           ENUM('next','waiting','heard','asking','confirmed','passed') NOT NULL DEFAULT 'next',  -- heard: 답이 왔고 아직 읽지 않음
  channel         ENUM('sms','call') NULL,
  due_at          DATETIME NULL,                    -- 이때까지 진전이 없으면 다음 방법으로
  heard           INT UNSIGNED NOT NULL DEFAULT 0,  -- 읽고 처리한 병원 답의 수
  replies         INT UNSIGNED NOT NULL DEFAULT 0,  -- 병원에 다시 보낸 문자 수
  offered         JSON NULL,                        -- 확정을 부탁한 일시
  note            VARCHAR(500) NOT NULL DEFAULT '',
  KEY ix_mc_mission (mission_id, id),
  KEY ix_mc_request (call_request_id),
  CONSTRAINT fk_mc_mission FOREIGN KEY (mission_id) REFERENCES missions(id) ON DELETE CASCADE,
  CONSTRAINT fk_mc_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id),
  CONSTRAINT fk_mc_request FOREIGN KEY (call_request_id) REFERENCES call_requests(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='맡긴 예약에서 병원마다의 진행';

CREATE TABLE followups (
  id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  booking_id      BIGINT UNSIGNED NULL,
  call_request_id BIGINT UNSIGNED NULL,
  kind            VARCHAR(30) NOT NULL,
  at              DATETIME NOT NULL,                -- 예약 일시 (바뀌면 새로 보냄)
  created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  ref             VARCHAR(24) AS (COALESCE(CONCAT('P-', booking_id), CONCAT('C-', call_request_id))) STORED,
  CHECK ((booking_id IS NULL) <> (call_request_id IS NULL)),
  UNIQUE KEY uq_followup (ref, kind, at),            -- 한쪽 id 가 늘 NULL 이라 ref 로 묶어야 중복이 막힌다
  CONSTRAINT fk_fu_booking FOREIGN KEY (booking_id) REFERENCES bookings(id),
  CONSTRAINT fk_fu_request FOREIGN KEY (call_request_id) REFERENCES call_requests(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='보낸 리마인더·경과 확인';

CREATE TABLE audit_log (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  actor_type    ENUM('user','staff','admin','agent','system') NOT NULL,
  actor_id      VARCHAR(100) NULL,
  action        VARCHAR(50) NOT NULL,               -- view | update | delete | export …
  target_table  VARCHAR(64) NOT NULL,
  target_id     VARCHAR(100) NOT NULL,
  ip            VARCHAR(45) NULL,
  at            DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY ix_audit_target (target_table, target_id),
  KEY ix_audit_at (at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='민감 정보 열람·변경, 관리자 작업 기록';
