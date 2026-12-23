-- 영업시간 조사·문자 예약 발송. 이미 쓰고 있는 스키마에 한 번만 실행한다 (데이터는 지우지 않음).
-- 새로 만드는 DB 는 docs/schema_mysql.sql 에 이미 들어 있으므로 실행하지 않는다.
SET NAMES utf8mb4;

ALTER TABLE hospital_hours
  ADD COLUMN break_start TIME NULL,
  ADD COLUMN break_end   TIME NULL;

CREATE TABLE hospital_hours_info (
  hospital_id   BIGINT UNSIGNED PRIMARY KEY,
  status        ENUM('found','conflict','not_found') NOT NULL,
  source        ENUM('web','hospital') NULL,
  source_url    VARCHAR(500) NOT NULL DEFAULT '',
  evidence      VARCHAR(500) NOT NULL DEFAULT '',
  open_holidays BOOLEAN NOT NULL DEFAULT FALSE,
  checked_at    DATETIME NULL,
  tried_at      DATETIME NOT NULL,
  CONSTRAINT fk_hinfo_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='영업시간의 출처·확인일. 행이 없으면 샘플·직접 등록';

ALTER TABLE hospital_messages
  MODIFY COLUMN status ENUM('mock','sent','blocked','received','queued','sending','failed','canceled') NOT NULL,
  ADD COLUMN send_at DATETIME NULL,
  ADD KEY ix_msg_queue (status, send_at);
