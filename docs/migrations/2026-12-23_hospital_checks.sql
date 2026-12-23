-- 공공데이터를 에이전트가 검증한 기록과 검증 대기열. 데이터는 지우지 않으며 여러 번 실행해도 된다.
-- python -m mvp.verify --setup 으로도 만들 수 있다.
SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS hospital_checks (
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

CREATE TABLE IF NOT EXISTS verify_queue (
  hospital_id   BIGINT UNSIGNED PRIMARY KEY,
  seen          INT UNSIGNED NOT NULL DEFAULT 1,     -- 환자에게 보인 횟수. 많이 본 병원부터 검증한다
  asked_at      DATETIME NOT NULL,
  CONSTRAINT fk_queue_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='뒤에서 검증할 병원';
