-- 확인될 때까지 이어 가는 과제의 단계 기록. 데이터는 지우지 않으며 여러 번 실행해도 된다.
-- python -m mvp.resolve --setup 으로도 만들 수 있다.
SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS resolve_steps (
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
