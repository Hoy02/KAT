"""병원 이미지: 상황에 맞는 출처를 골라 카드에 붙인다.

  파트너 병원     병원이 관리자 화면에서 올린 사진 (저장)
  비파트너 병원   아래 셋을 상황에 따라 순서를 바꿔 쓴다. 앞의 것이 없거나 화면에서 열리지 않으면 다음 것을 쓴다
    og      홈페이지가 링크 미리보기용으로 공개한 og:image. 주소만 기억하고 이미지는 저장하지 않는다
    search  카카오 이미지 검색의 썸네일. 병원이 운영하는 사이트에서 나온 것만 (개인 블로그의 후기·전후 사진은 쓰지 않는다). 저장하지 않는다
    capture AI 가 직접 연 화면. CAPTURE_HOURS(기본 24) 뒤에 지운다
  상황: 병원 하나를 소개할 때 og → capture → search, 여러 곳을 검색해 보여 줄 때 og → search → capture, 페이지를 여는 중에는 capture

표 만들기: python -m mvp.images --setup
병원이 이미지를 빼 달라고 하면: python -m mvp.images --hide <병원 id>   (되돌리기: --show <병원 id>)
"""

import base64
import binascii
import io
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from PIL import Image, ImageOps

from . import browser, db, progress
from .schedule import KST, iso

MIGRATION = Path(__file__).resolve().parent.parent / "docs" / "migrations" / "2026-12-23_images.sql"
ORDER = {"detail": ("og", "capture", "search"), "list": ("og", "search", "capture")}
OG, HIDDEN, KEEP = "_og", "-", timedelta(days=14)  # hospital_facts 에 주소만. 빈 값은 '없었음'
MAX_PHOTOS, MAX_UPLOAD, SIDE = 8, 8 * 1024 * 1024, 1600
KAKAO = "https://dapi.kakao.com/v2/search/image?"
SHARED = re.compile(r"(^|\.)(naver|daum|kakao|tistory|instagram|facebook|youtube|modoo|cafe24|imweb|wixsite)\.")
Image.MAX_IMAGE_PIXELS = 40_000_000  # 작은 파일로 메모리를 채우는 이미지를 막는다
_searched: dict[int, tuple[float, dict | None]] = {}  # 검색 결과는 잠깐만 기억한다 (디스크·DB 에 남기지 않음)


# ---------------------------------------------------------------------------- OG 태그
class _NoPrivate(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _public(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_open = urllib.request.build_opener(_NoPrivate).open


def _public(url: str) -> None:
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not browser.is_public(u.hostname):
        raise ValueError("열 수 없는 주소")


def _read(url: str, limit: int) -> tuple[bytes, str, str]:
    """(앞부분, 마지막 주소, 문자 집합)"""
    _public(url)
    with _open(urllib.request.Request(url, headers={"User-Agent": f"Mozilla/5.0 (compatible; {browser.BOT})", "Accept-Language": "ko"}), timeout=5) as r:
        return r.read(limit), r.geturl(), r.headers.get_content_charset() or ""


def _allowed(url: str) -> bool:
    u, rp = urlsplit(url), RobotFileParser()
    try:
        body = _read(f"{u.scheme}://{u.netloc}/robots.txt", 100_000)[0].decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code not in (401, 403)
    except (OSError, ValueError):
        return True
    rp.parse([] if "<html" in body.lower() else body.lstrip("\ufeff").splitlines())
    return rp.can_fetch(browser.BOT, url)


class _Meta(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found = {}

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        name = (a.get("property") or a.get("name") or "").lower()
        if tag == "meta" and name in ("og:image", "og:image:secure_url", "twitter:image") and a.get("content", "").strip():
            self.found.setdefault(name, a["content"].strip())


def og_url(page: str, base: str) -> str | None:
    p = _Meta()
    p.feed(page)
    got = next((p.found[k] for k in ("og:image:secure_url", "og:image", "twitter:image") if k in p.found), None)
    url = got and urljoin(base, got)
    return url if url and urlsplit(url).scheme in ("http", "https") and len(url) <= 1000 else None


def usable(head: bytes) -> bool:
    """카드에 쓸 만한 크기와 비율인지, 이미지의 앞부분만 보고 판단한다."""
    try:
        w, h = Image.open(io.BytesIO(head)).size
    except Exception:  # 이미지가 아님, SVG, 깨진 파일
        return False
    return w >= 300 and h >= 150 and 0.6 <= w / h <= 3


def fetch_og(homepage: str) -> str | None:
    """홈페이지의 og:image 주소. 이미지는 크기를 볼 만큼만 읽고 버린다."""
    if not _allowed(homepage):
        return None
    raw, base, charset = _read(homepage, 400_000)
    try:
        page = raw.decode(charset or "utf-8", "replace")
    except LookupError:
        page = raw.decode("utf-8", "replace")
    url = og_url(page, base)
    try:
        return url if url and usable(_read(url, 200_000)[0]) else None
    except (OSError, ValueError):
        return None


def _og(path: str, h: dict, now: datetime) -> dict | None:
    if not h["home_ok"]:  # 이 병원 것인지 확인하지 않은 홈페이지의 이미지는 쓰지 않는다
        return None
    r = db.one(path, "SELECT value, source_url, checked_at FROM hospital_facts WHERE hospital_id = ? AND field = ?", h["id"], OG)
    if not r or r["value"] != HIDDEN and (r["source_url"] != h["homepage"] or now - datetime.fromisoformat(r["checked_at"]) > KEEP):
        try:
            url = fetch_og(h["homepage"]) or ""
        except (OSError, ValueError):  # 일시 오류일 수 있으니 '없음'으로 적지 않는다
            url = None
        if url is not None:
            db.run(path, "INSERT INTO hospital_facts (hospital_id, field, value, evidence, source, source_url, checked_at) VALUES (?, ?, ?, 'og:image', 'web', ?, ?) AS n "
                         "ON DUPLICATE KEY UPDATE value = n.value, source_url = n.source_url, checked_at = n.checked_at", h["id"], OG, url, h["homepage"][:500], iso(now))
        r = {"value": url or ""}
    return {"kind": "og", "url": r["value"], "page": h["homepage"], "source": "병원 홈페이지", "source_en": "Clinic website"} if r["value"] and r["value"] != HIDDEN else None


# ---------------------------------------------------------------------------- 검색 API 썸네일
def _own(h: dict, page: str) -> bool:
    """그 병원이 운영하는 페이지인가: 홈페이지와 같은 사이트이거나, 주소가 홈페이지 이름과 같은 블로그."""
    home, u = (urlsplit(h["homepage"]).hostname or "").removeprefix("www."), urlsplit(page)
    host = (u.hostname or "").removeprefix("www.").removeprefix("m.")
    if not home or SHARED.search(home):
        return False
    if host == home or host.endswith("." + home):
        return True
    core = re.sub(r"\.(co|or|ne|go|pe|re)\.kr$|\.[a-z]+$", "", home).split(".")[-1]
    blog = u.path.strip("/").split("/")[0] if host == "blog.naver.com" else host.split(".")[0] if host.endswith(".tistory.com") else ""
    return len(core) >= 5 and blog.lower().replace("_", "").replace("-", "") == core.replace("-", "")


def _search(h: dict) -> dict | None:
    if not h["home_ok"] or not os.getenv("KAKAO_REST_KEY"):
        return None
    at, got = _searched.get(h["id"], (0.0, None))
    if at and time.monotonic() - at < 3600:
        return got
    q = urlencode({"query": f"{h['name']} {h['area'].split()[-1] if h['area'] else ''}".strip(), "size": 30})
    try:
        with urllib.request.urlopen(urllib.request.Request(KAKAO + q, headers={"Authorization": "KakaoAK " + os.environ["KAKAO_REST_KEY"]}), timeout=5) as r:
            docs = json.loads(r.read()).get("documents") or []
    except (OSError, ValueError):
        return None
    d = next((d for d in docs if _own(h, d.get("doc_url", "")) and d.get("width", 0) >= 300 and d.get("height", 0) >= 150 and str(d.get("thumbnail_url", "")).startswith("https://")), None)
    got = d and {"kind": "search", "url": d["thumbnail_url"], "page": d["doc_url"], "source": "카카오 이미지 검색", "source_en": "Kakao image search"}
    _searched[h["id"]] = (time.monotonic(), got)
    return got


# ---------------------------------------------------------------------------- 브라우저 캡처
def _hours() -> int:
    return int(os.getenv("CAPTURE_HOURS") or 24)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)  # 만료는 테스트 시계가 아니라 실제 시각으로


@contextmanager
def capturing(path: str, h: dict):
    """이 안에서 브라우저가 병원 페이지를 열 때마다 첫 화면을 임시로 남기고 진행 로그에 보여 준다."""
    shown: set[str] = set()
    norm = lambda u: re.sub(r"^https?://(www\.)?", "", u).split("#")[0].rstrip("/")

    def seen(page, url: str) -> None:
        host = (urlsplit(page.url).hostname or "").removeprefix("www.")
        if norm(url) in shown or hidden(path, h["id"]):
            return
        shown.add(norm(url))
        raw = page.screenshot(type="jpeg", quality=60, timeout=8000)
        token, home = secrets.token_hex(16), norm(h["homepage"] or "")
        is_home = bool(home) and h["home_ok"] and norm(url) == home and host == home.split("/")[0]
        db.run(path, "INSERT INTO page_captures (token, hospital_id, url, is_home, jpeg, expires_at) VALUES (?, ?, ?, ?, ?, ?)", token, h["id"], page.url[:500], is_home, raw, iso(_utcnow() + timedelta(hours=_hours())))
        progress.step("shot", url=url, img=f"/api/captures/{token}")

    token = browser.on_page.set(seen)
    try:
        yield
    finally:
        browser.on_page.reset(token)


def _capture(path: str, h: dict) -> dict | None:
    r = db.one(path, "SELECT token, url, created_at FROM page_captures WHERE hospital_id = ? AND is_home AND expires_at > ? ORDER BY created_at DESC LIMIT 1", h["id"], iso(_utcnow()))
    if not r:
        return None
    at = datetime.fromisoformat(r["created_at"]).astimezone(KST)
    return {"kind": "capture", "url": f"/api/captures/{r['token']}", "page": r["url"], "source": f"AI가 연 홈페이지 화면, {at:%m/%d %H:%M}", "source_en": f"Website as seen by AI, {at:%m/%d %H:%M} KST"}


def capture(path: str, token: str) -> bytes | None:
    r = db.one(path, "SELECT jpeg FROM page_captures WHERE token = ? AND expires_at > ?", token, iso(_utcnow())) if re.fullmatch(r"[0-9a-f]{32}", token) else None
    return r and r["jpeg"]


def purge(path: str) -> int:
    return db.run(path, "DELETE FROM page_captures WHERE expires_at <= ?", iso(_utcnow())).rowcount


# ---------------------------------------------------------------------------- 파트너 병원이 올린 사진
def photos(path: str, hid: int) -> list[dict]:
    return db.rows(path, "SELECT id, caption, width, height FROM hospital_photos WHERE hospital_id = ? ORDER BY position, id", hid)


def photo(path: str, pid: int) -> bytes | None:
    r = db.one(path, "SELECT p.jpeg FROM hospital_photos p JOIN hospitals h ON h.id = p.hospital_id WHERE p.id = ? AND h.partner_status = 'active'", pid)
    return r and r["jpeg"]


def add_photo(path: str, hid: int, data: str, caption: str, rights: bool, staff_id=None) -> dict:
    if rights is not True:
        raise ValueError("사진 사용 권한을 확인하고 체크해 주세요")
    if len(photos(path, hid)) >= MAX_PHOTOS:
        raise ValueError(f"사진은 {MAX_PHOTOS}장까지 올릴 수 있습니다")
    if not isinstance(data, str) or len(data) > MAX_UPLOAD * 4 // 3 + 8:
        raise ValueError(f"사진 한 장은 {MAX_UPLOAD // 1024 // 1024}MB 이하여야 합니다")
    try:
        im = Image.open(io.BytesIO(base64.b64decode(data, validate=True)), formats=("JPEG", "PNG", "WEBP"))
        im = ImageOps.exif_transpose(im)
        if min(im.size) < 300:
            raise ValueError("사진이 너무 작습니다. 가로와 세로가 300픽셀 이상인 사진을 올려 주세요")
        im.thumbnail((SIDE, SIDE))
        flat = Image.new("RGB", im.size, "white")
        flat.paste(im, mask=im.convert("RGBA").getchannel("A"))
        out = io.BytesIO()
        flat.save(out, "JPEG", quality=85)  # 새로 그려 저장: 촬영 위치 같은 메타데이터와 숨은 내용이 남지 않는다
    except (binascii.Error, OSError, SyntaxError, Image.DecompressionBombError):
        raise ValueError("JPG, PNG, WEBP 사진만 올릴 수 있습니다")
    pos = (db.one(path, "SELECT COALESCE(MAX(position), 0) + 1 AS n FROM hospital_photos WHERE hospital_id = ?", hid))["n"]
    pid = db.run(path, "INSERT INTO hospital_photos (hospital_id, position, caption, width, height, jpeg, uploaded_by) VALUES (?, ?, ?, ?, ?, ?, ?)",
                 hid, pos, re.sub(r"\s+", " ", str(caption or "")).strip()[:60], *flat.size, out.getvalue(), staff_id).lastrowid
    return {"id": pid}


def change_photo(path: str, hid: int, pid: int, action: str) -> None:
    if not db.one(path, "SELECT 1 FROM hospital_photos WHERE id = ? AND hospital_id = ?", pid, hid):
        raise ValueError("없는 사진입니다")
    if action == "delete":
        db.run(path, "DELETE FROM hospital_photos WHERE id = ?", pid)
    elif action == "cover":
        low = db.one(path, "SELECT MIN(position) - 1 AS n FROM hospital_photos WHERE hospital_id = ?", hid)["n"]
        db.run(path, "UPDATE hospital_photos SET position = ? WHERE id = ?", low, pid)
    else:
        raise ValueError("action 은 cover 또는 delete 입니다")


# ---------------------------------------------------------------------------- 고르기
def hidden(path: str, hid: int) -> bool:
    return bool(db.one(path, "SELECT 1 FROM hospital_facts WHERE hospital_id = ? AND field = ? AND value = ?", hid, OG, HIDDEN))


def pick(path: str, h: dict, now: datetime, where: str) -> list[dict]:
    """보여 줄 이미지 후보, 쓸 순서대로. 화면은 첫째가 열리지 않으면 다음 것을 쓴다 (파트너 사진은 모두 보여 준다)."""
    if h["partner"]:
        return [{"kind": "photo", "url": f"/photos/{p['id']}", "page": None, "source": p["caption"] or "병원 제공", "source_en": p["caption"] or "Provided by the clinic"} for p in photos(path, h["id"])]
    if hidden(path, h["id"]):
        return []
    get = {"og": lambda: _og(path, h, now), "capture": lambda: _capture(path, h), "search": lambda: _search(h)}
    out = []
    for kind in ORDER[where]:
        if kind == "search" and out:  # 앞에서 찾았으면 검색 API 를 부르지 않는다
            continue
        if got := get[kind]():
            out.append(got)
    return out


def many(path: str, hs: list[dict], now: datetime) -> dict[int, list[dict]]:
    """검색 결과의 병원들. 함께 찾고, 오래 걸리는 곳은 이미지 없이 보여 준다."""
    pool, out, end = ThreadPoolExecutor(8), {}, time.monotonic() + 5
    jobs = {h["id"]: pool.submit(pick, path, h, now, "list") for h in hs}
    for hid, j in jobs.items():
        try:
            out[hid] = j.result(max(0.0, end - time.monotonic()))
        except Exception:  # 시간 초과, 사이트 오류
            out[hid] = []
    pool.shutdown(wait=False, cancel_futures=True)
    return out


def setup(path: str) -> None:
    for s in re.sub(r"--[^\n]*", "", MIGRATION.read_text(encoding="utf-8")).split(";\n"):
        if s.strip():
            db.run(path, s)


def main(argv: list[str]) -> None:
    from dotenv import load_dotenv
    load_dotenv(Path.cwd() / ".env")
    path = os.getenv("MVP_DB") or "mysql:"
    if argv == ["--setup"]:
        setup(path)
        print("만들었습니다.")
    elif len(argv) == 2 and argv[0] in ("--hide", "--show") and argv[1].isdigit():
        db.run(path, "DELETE FROM hospital_facts WHERE hospital_id = ? AND field = ?", int(argv[1]), OG)
        if argv[0] == "--hide":
            db.run(path, "INSERT INTO hospital_facts (hospital_id, field, value, evidence, source, checked_at) VALUES (?, ?, ?, '병원 요청으로 이미지 숨김', 'web', ?)", int(argv[1]), OG, HIDDEN, iso(_utcnow()))
            db.run(path, "DELETE FROM page_captures WHERE hospital_id = ?", int(argv[1]))
        print("반영했습니다.")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
