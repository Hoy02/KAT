-- 홈페이지 가격 조사. 이미 쓰고 있는 스키마에 한 번만 실행한다 (데이터는 지우지 않음).
-- 2026-12-23_price_quotes.sql 을 먼저 실행한다. 새로 만드는 DB 는 docs/schema_mysql.sql 에 이미 들어 있으므로 실행하지 않는다.
SET NAMES utf8mb4;

ALTER TABLE price_quotes
  MODIFY COLUMN source ENUM('call','sms','web') NOT NULL,
  ADD COLUMN source_url VARCHAR(500) NOT NULL DEFAULT '' AFTER source,
  COMMENT = '병원이 통화·문자로 말했거나 홈페이지에 올린 가격. 다른 환자에게도 쓰인다';

CREATE TABLE price_checks (
  hospital_id   BIGINT UNSIGNED NOT NULL,
  procedure_id  BIGINT UNSIGNED NOT NULL,
  found         SMALLINT NOT NULL,                  -- 마지막 조사에서 찾은 가격 수
  tried_at      DATETIME NOT NULL,
  PRIMARY KEY (hospital_id, procedure_id),
  CONSTRAINT fk_pcheck_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE,
  CONSTRAINT fk_pcheck_procedure FOREIGN KEY (procedure_id) REFERENCES procedures(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='홈페이지 가격 조사 이력 (같은 병원을 자주 다시 찾지 않게)';
