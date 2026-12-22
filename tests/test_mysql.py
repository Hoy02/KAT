"""MySQL 접속 계층과 기초 데이터 적재 (tests.mysqldb 의 테스트 전용 스키마)."""
import unittest

from mvp import db
from tests.mysqldb import PATH, fresh, needs_mysql


@needs_mysql
class MySQLTest(unittest.TestCase):
    def setUp(self):
        fresh()

    def test_seed_loads_sample_data_and_is_repeatable(self):
        from mvp.seed_mysql import seed
        first = seed(PATH)
        self.assertEqual(first, seed(PATH))  # 다시 넣어도 그대로
        self.assertEqual(first["hospitals"], 10)
        self.assertEqual(first["procedures"], 4)
        self.assertEqual(first["partner_settings"], 2)
        self.assertEqual(first["doctors"], 3)
        h = db.one(PATH, "SELECT * FROM hospitals WHERE id = ?", 301)
        self.assertEqual((h["name"], h["partner_status"], h["dong"]), ("A피부과", "active", "반포동"))
        p = db.one(PATH, "SELECT hp.price_min, hp.source FROM hospital_procedures hp JOIN procedures p ON p.id = hp.procedure_id "
                         "WHERE hp.hospital_id = ? AND p.name_ko = ?", 301, "리쥬란")
        self.assertEqual((p["price_min"], p["source"]), (300000, "partner"))
        # 일요일(6) 휴무인 병원은 영업시간 행이 6개
        self.assertEqual(db.one(PATH, "SELECT COUNT(*) AS n FROM hospital_hours WHERE hospital_id = ?", 301)["n"], 6)

    def test_placeholders_like_percent_and_lastrowid(self):
        cur = db.run(PATH, "INSERT INTO users (name, phone) VALUES (?, ?)", "테스트", "555-0100")
        self.assertGreater(cur.lastrowid, 0)
        self.assertEqual(db.one(PATH, "SELECT name FROM users WHERE id = ? AND phone LIKE '555-%'", cur.lastrowid)["name"], "테스트")
        self.assertEqual(db.run(PATH, "DELETE FROM users WHERE id = ?", cur.lastrowid).rowcount, 1)
        self.assertIsNotNone(db.one(PATH, "SELECT 1 AS x FROM DUAL WHERE '50%' LIKE '%\\%'"))  # 인자 없는 SQL 의 % 는 그대로

    def test_won(self):
        from mvp.partner import won
        self.assertEqual(won("샘플 가격 150만 원 (300샷)"), 1500000)
        self.assertEqual(won("샘플 가격 8만 원 (1회)"), 80000)
        self.assertIsNone(won("상담 후 결정"))


if __name__ == "__main__":
    unittest.main()
