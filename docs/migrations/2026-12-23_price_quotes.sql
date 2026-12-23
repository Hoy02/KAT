-- 가격 기억·완료 판정. 이미 쓰고 있는 스키마에 한 번만 실행한다 (데이터는 지우지 않음).
-- 2026-12-23_contact_hours.sql 을 먼저 실행한다. 새로 만드는 DB 는 docs/schema_mysql.sql 에 이미 들어 있으므로 실행하지 않는다.
SET NAMES utf8mb4;

ALTER TABLE call_requests
  ADD COLUMN quote_state JSON NULL AFTER outcome;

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
  source          ENUM('call','sms') NOT NULL,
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
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='병원이 통화·문자로 말한 가격. 다른 환자에게도 쓰인다';
