-- 맡긴 예약: 환자가 한 번 승인한 일을 예약 확정까지 이어 간다. 데이터는 지우지 않으며 여러 번 실행해도 된다.
-- python -m mvp.mission --setup 으로도 만들 수 있다.
SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS missions (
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

CREATE TABLE IF NOT EXISTS mission_contacts (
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
