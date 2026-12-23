"""병원 이미지: 출처 고르기, 파트너 사진, 화면 캡처 만료. 웹 조회와 카카오 API 는 쓰지 않는다."""

import base64
import io
import json
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest import mock

from PIL import Image

from mvp import browser, db, hospitals, images, partner, progress
from mvp.agent_data import SAMPLE_PATIENT
from mvp.agent_tools import cards, execute
from mvp.schedule import KST
from tests.mysqldb import fresh, needs_mysql, staff
from tests.test_web import Base

NOW = datetime(2026, 12, 23, 14, 0, tzinfo=KST)
HOME = "https://www.ganaclinic.com/"


def picture(size=(800, 500), fmt="JPEG", **kw):
    b = io.BytesIO()
    Image.new("RGB", size, "red").save(b, fmt, **kw)
    return b.getvalue()


b64 = lambda raw: base64.b64encode(raw).decode()


class Parse(unittest.TestCase):
    def test_og_tag(self):
        f = lambda s: images.og_url(s, HOME)
        self.assertEqual(f('<meta property="og:image" content="/a/og.jpg?x=1&amp;y=2">'), HOME + "a/og.jpg?x=1&y=2")
        self.assertEqual(f("<META content='//cdn.x.com/o.png' name='twitter:image'>"), "https://cdn.x.com/o.png")
        for bad in ("<p>없음</p>", '<meta property="og:image" content="">', '<meta property="og:image" content="javascript:alert(1)">'):
            self.assertIsNone(f(bad))

    def test_usable(self):
        self.assertTrue(images.usable(picture((1200, 630))[:3000]), "앞부분만으로 크기를 안다")
        for bad in (picture((64, 64)), picture((1200, 200)), b"<svg></svg>", b""):
            self.assertFalse(images.usable(bad))

    def test_only_the_clinics_own_pages(self):
        own = lambda page, home=HOME: images._own({"homepage": home}, page)
        for ok in (HOME + "x", "https://ko.ganaclinic.com/a", "http://blog.naver.com/ganaclinic/123", "https://ganaclinic.tistory.com/6"):
            self.assertTrue(own(ok), ok)
        for bad in ("http://blog.naver.com/visitor99/1", "https://fakeganaclinic.com/", "https://v.daum.net/v/1", "https://blog.naver.com.evil.com/ganaclinic"):
            self.assertFalse(own(bad), bad)
        self.assertFalse(own("https://blog.naver.com/other/1", "https://blog.naver.com/ganaclinic"), "여러 사람이 쓰는 사이트는 주소만으로 주인을 알 수 없다")

    def test_no_private_address(self):
        for bad in ("http://127.0.0.1/a.png", "file:///etc/passwd", "http://169.254.169.254/latest"):
            with self.assertRaises(ValueError):
                images._public(bad)


@needs_mysql
class Pick(unittest.TestCase):
    def setUp(self):
        self.db = fresh()
        images._searched.clear()
        db.run(self.db, "UPDATE hospitals SET homepage = ? WHERE id = 305", HOME)
        self.h = hospitals.get(self.db, 305)
        self.og, self.found = "https://cdn.x.com/og.jpg", {"kind": "search", "url": "https://t.x/1", "page": HOME, "source": "카카오 이미지 검색", "source_en": ""}
        for name, fake in (("fetch_og", mock.Mock(side_effect=lambda u: self.og)), ("_search", mock.Mock(side_effect=lambda h: self.found))):
            p = mock.patch.object(images, name, fake)
            setattr(self, "m" + name, p.start())
            self.addCleanup(p.stop)

    def kinds(self, where="detail", now=NOW):
        return [x["kind"] for x in images.pick(self.db, hospitals.get(self.db, 305), now, where)]

    def shot(self, url=HOME):
        page = NS(url=url, screenshot=lambda **k: picture())
        got = []
        with images.capturing(self.db, self.h), progress.listen(lambda code, a: got.append(progress.line(code, a, "ko"))):
            browser.on_page.get()(page, url)
        return got

    def test_order_depends_on_situation(self):
        self.assertEqual(self.kinds(), ["og"])
        self.m_search.assert_not_called()
        self.shot()
        self.assertEqual(self.kinds("detail"), ["og", "capture"], "화면에서 og 가 안 열리면 캡처로")
        self.og = None
        db.run(self.db, "DELETE FROM hospital_facts WHERE field = '_og'")
        self.assertEqual(self.kinds("detail"), ["capture"])
        self.assertEqual(self.kinds("list"), ["search", "capture"], "여러 곳을 보여 줄 때는 검색 썸네일이 먼저")
        self.found = None
        db.run(self.db, "DELETE FROM page_captures")
        self.assertEqual(self.kinds(), [])

    def test_og_is_remembered_as_address_only(self):
        self.kinds(), self.kinds()
        self.assertEqual(self.mfetch_og.call_count, 1)
        self.kinds(now=NOW + timedelta(days=15))
        self.assertEqual(self.mfetch_og.call_count, 2, "오래되면 다시 본다")
        self.assertEqual(db.one(self.db, "SELECT value FROM hospital_facts WHERE field = '_og'")["value"], self.og)
        self.assertEqual(db.one(self.db, "SELECT COUNT(*) AS n FROM hospital_photos")["n"], 0)

    def test_capture_expires(self):
        got = self.shot()
        self.assertTrue(got[0]["img"].startswith("/api/captures/"))
        token = got[0]["img"].rsplit("/", 1)[1]
        self.assertTrue(images.capture(self.db, token))
        db.run(self.db, "UPDATE page_captures SET expires_at = UTC_TIMESTAMP() - INTERVAL 1 SECOND")
        self.assertIsNone(images.capture(self.db, token))
        self.assertEqual(images.purge(self.db), 1)
        self.shot(HOME + "doctor")
        self.og = None
        self.assertNotIn("capture", self.kinds(), "하위 페이지 화면은 병원 대표 이미지로 쓰지 않는다")

    def test_clinic_can_ask_to_hide(self):
        self.shot()
        db.run(self.db, "INSERT INTO hospital_facts (hospital_id, field, value, evidence, source, checked_at) VALUES (305, '_og', '-', '', 'web', '2020-01-01')")
        self.assertEqual((self.kinds("detail"), self.kinds("list")), ([], []))
        self.assertEqual(self.shot(HOME + "b"), [], "숨긴 병원은 화면도 남기지 않는다")

    def test_cards(self):
        ctx = {"db": self.db, "today": NOW.date(), "patient": SAMPLE_PATIENT, "clock": lambda: NOW, "log": lambda r: None}
        out, _ = execute("search_hospitals", {"area": "강남"}, ctx)
        self.assertNotIn("cdn.x.com", out, "모델에게는 이미지 주소를 보내지 않는다")
        (kind, c), = cards("search_hospitals", out, ctx)
        self.assertEqual((kind, next(h for h in c["hospitals"] if h["id"] == 305)["images"][0]["url"]), ("hospitals", self.og))
        out, _ = execute("get_hospital_details", {"hospital_id": 305}, ctx)
        self.assertEqual(cards("get_hospital_details", out, ctx)[0][1]["images"][0]["kind"], "og")
        with mock.patch.object(images, "pick", side_effect=OSError):
            self.assertEqual(cards("get_hospital_details", out, ctx)[0][1]["name"], self.h["name"], "이미지가 실패해도 카드는 나온다")


@needs_mysql
class Upload(unittest.TestCase):
    def setUp(self):
        self.db = fresh()
        self.staff = staff(self.db, 301)

    def post(self, path, body, hid=301):
        return partner.handle_admin("POST", f"/api/admin/{hid}/{path}", {}, body, self.db, self.staff)

    def test_upload_order_delete(self):
        exif = Image.Exif()
        exif[0x010E] = "비밀 메모"
        ids = [self.post("photos", {"data": b64(raw), "caption": c, "rights": True})[1]["id"] for raw, c in ((picture((3000, 2000), exif=exif), "대기실"), (picture(fmt="PNG"), "상담실"))]
        saved = Image.open(io.BytesIO(images.photo(self.db, ids[0])))
        self.assertEqual((saved.format, max(saved.size), dict(saved.getexif())), ("JPEG", 1600, {}))
        self.post(f"photos/{ids[1]}", {"action": "cover"})
        pics = images.pick(self.db, hospitals.get(self.db, 301), NOW, "detail")
        self.assertEqual([p["source"] for p in pics], ["상담실", "대기실"])
        self.post(f"photos/{ids[1]}", {"action": "delete"})
        self.assertIsNone(images.photo(self.db, ids[1]))

    def test_rejects(self):
        for body in ({"data": b64(picture())}, {"data": b64(b"<svg onload=alert(1)>"), "rights": True}, {"data": b64(picture((100, 100))), "rights": True}, {"data": "%%%", "rights": True}, {"rights": True},
                     {"data": b64(picture()[:200]), "rights": True}):
            self.assertEqual(self.post("photos", body)[0], 400, str(body)[:60])
        self.assertEqual(self.post("photos", {"data": b64(picture()), "rights": True}, hid=302)[0], 403, "다른 병원에는 올릴 수 없다")
        self.assertEqual(self.post("photos/999", {"action": "delete"})[0], 400)
        for _ in range(images.MAX_PHOTOS):
            self.assertEqual(self.post("photos", {"data": b64(picture()), "rights": True})[0], 200)
        self.assertEqual(self.post("photos", {"data": b64(picture()), "rights": True})[0], 400)


class Serve(Base):
    def test_who_can_see_what(self):
        import urllib.error
        import urllib.request
        pid = images.add_photo(self.path, 301, b64(picture()), "", True)["id"]
        with urllib.request.urlopen(f"{self.url}/photos/{pid}") as r:
            self.assertEqual(r.headers["Content-Type"], "image/jpeg")
        with images.capturing(self.path, hospitals.get(self.path, 305)):
            browser.on_page.get()(NS(url=HOME, screenshot=lambda **k: picture()), HOME)
        token = db.one(self.path, "SELECT token FROM page_captures")["token"]
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(f"{self.url}/api/captures/{token}")
        self.assertEqual(e.exception.code, 404, "로그인해야 볼 수 있다")
        e.exception.close()


if __name__ == "__main__":
    unittest.main()
