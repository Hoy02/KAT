-- 병원 이미지: 파트너 병원이 직접 올린 사진(저장)과 AI 가 연 화면의 캡처(임시, 만료되면 지움). 여러 번 실행해도 된다.
-- 비파트너 병원의 OG 이미지와 검색 썸네일은 주소만 쓰고 이미지를 저장하지 않는다. python -m mvp.images --setup 으로도 만들 수 있다.
SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS hospital_photos (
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

CREATE TABLE IF NOT EXISTS page_captures (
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
