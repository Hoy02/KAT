-- 병원 상세 정보. 이미 쓰고 있는 스키마에 한 번만 실행한다 (데이터는 지우지 않음).
-- 새로 만드는 DB 는 docs/schema_mysql.sql 에 이미 들어 있으므로 실행하지 않는다.
SET NAMES utf8mb4;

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
