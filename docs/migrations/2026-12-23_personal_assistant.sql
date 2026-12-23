-- 회원별 로그인 유지, 대화 저장, 개인 비서의 기억. 데이터는 지우지 않으며 여러 번 실행해도 된다.
-- python -m mvp.assistant --setup 으로도 만들 수 있다. 대화와 기억은 MVP_DATA_KEY 로 암호화해 넣는다.
SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS user_sessions (
  token_hash    CHAR(64) PRIMARY KEY,               -- 토큰 원문은 저장하지 않는다 (sha256)
  user_id       BIGINT UNSIGNED NOT NULL,
  expires_at    DATETIME NOT NULL,
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY ix_session_user (user_id),
  CONSTRAINT fk_session_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='회원 로그인 유지';

CREATE TABLE IF NOT EXISTS conversations (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  user_id       BIGINT UNSIGNED NOT NULL,
  title         VARBINARY(400) NULL,                -- 암호화. 첫 메시지 앞부분
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY ix_conv_user (user_id, updated_at),
  CONSTRAINT fk_conv_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='회원의 대화. CHAT_RETAIN_DAYS 동안 쓰지 않으면 파기';

CREATE TABLE IF NOT EXISTS chat_events (
  conversation_id BIGINT UNSIGNED NOT NULL,
  seq           INT UNSIGNED NOT NULL,
  body          MEDIUMBLOB NOT NULL,                -- 암호화. 화면에 그린 이벤트 하나 (말, 로그, 카드)
  PRIMARY KEY (conversation_id, seq),
  CONSTRAINT fk_event_conv FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='민감: 대화 내용';

CREATE TABLE IF NOT EXISTS user_memories (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  user_id       BIGINT UNSIGNED NOT NULL,
  kind          ENUM('preference','plan','interest','health') NOT NULL,  -- health: 따로 동의를 받은 것만
  content       VARBINARY(1500) NOT NULL,           -- 암호화
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY ix_memory_user (user_id),
  CONSTRAINT fk_memory_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='민감: 비서가 기억하는 것. 회원이 보고 지울 수 있다';
