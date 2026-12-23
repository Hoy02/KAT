-- 공공데이터(HIRA·유치기관 명단)에서 온 병원 정보. 데이터는 지우지 않으며 여러 번 실행해도 된다.
-- python -m mvp.registry 가 알아서 실행하므로 따로 실행하지 않아도 된다.
SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS hospital_registry (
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
