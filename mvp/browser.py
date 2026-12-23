"""병원 홈페이지 조사용 화면 없는 브라우저. 자바스크립트가 그린 글자를 읽고, 이미지로 올린 시간표·가격표는 화면을 잘라 캡처한다.

PC 에 설치된 Edge/Chrome 을 새 프로필로 연다 (사용자의 로그인·쿠키는 쓰지 않음). 읽기만 한다: 클릭·입력·로그인·캡차 처리는 하지 않고,
robots.txt 가 막은 페이지는 열지 않는다. 내부망 주소로 가는 요청은 막는다.
"""

import base64
import ipaddress
import re
import socket
from contextvars import ContextVar
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

BOT = "KATHoursBot"
on_page: ContextVar = ContextVar("on_page", default=None)  # 페이지를 다 열었을 때 부를 것 (page, url). images.capturing 이 화면을 남긴다
WIDTH, TILE, STEP = 1280, 1200, 1000  # 화면 폭, 한 장 높이, 다음 장까지 간격(200px 겹쳐 표가 잘리지 않게)
MAX_PARTS, SHOTS = 40, 3              # 페이지를 나누는 최대 장수, 한 번에 돌려주는 장수
TEXT_LIMIT = 8000
KEY = r"진료\s*시간|영업\s*시간|운영\s*시간|진료\s*안내|평일|토요일|점심|휴진|opening|hours"
LINK = r"진료|시간|안내|오시는|위치|소개|병원|의원|about|location|contact|hour|info|clinic|map"

_LAYOUT = """(key) => {
  const re = new RegExp(key, 'i'), ys = [];
  const y = (e) => e.getBoundingClientRect().top + window.scrollY;
  for (const e of document.querySelectorAll('img')) {
    const r = e.getBoundingClientRect();
    if (r.width > 40 && r.height > 20 && re.test((e.alt || '') + ' ' + decodeURIComponent((e.currentSrc || e.src || '').replace(/%(?![0-9a-f]{2})/gi, '')).split('/').pop())) ys.push(y(e));
  }
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (w.nextNode()) { const p = w.currentNode.parentElement; if (p && p.offsetParent && re.test(w.currentNode.data)) ys.push(y(p)); }
  return { height: Math.max(document.body.scrollHeight, document.documentElement.scrollHeight), ys,
           links: [...document.querySelectorAll('a[href]')].map((a) => [(a.innerText.trim() || a.textContent.replace(/\\s+/g, ' ').trim() || a.getAttribute('aria-label') || a.title || a.querySelector('img')?.alt || '').slice(0, 40), a.href]) };
}"""


class BrowserError(Exception):
    """페이지를 열 수 없는 이유 (조사 AI 에게 그대로 알려 준다)."""


def is_public(host: str | None) -> bool:
    """공인 IP 로만 풀리는 호스트인가."""
    try:
        return bool(host) and all(ipaddress.ip_address(a[4][0].split("%")[0]).is_global for a in socket.getaddrinfo(host, None))
    except (OSError, ValueError):
        return False


def excerpt(text: str, key: str = KEY) -> str:
    """긴 페이지는 앞부분과 찾는 단어(기본: 시간)가 있는 줄 주변만."""
    if len(text) <= TEXT_LIMIT:
        return text
    lines, keep = text.splitlines(), set()
    for i, ln in enumerate(lines):
        if re.search(key, ln, re.I):
            keep.update(range(max(0, i - 3), i + 12))
    return (text[:2000] + "\n…\n" + "\n".join(lines[i] for i in sorted(keep) if i < len(lines)))[:TEXT_LIMIT]


class Viewer:
    """한 번의 조사 동안 쓰는 브라우저. 처음 쓸 때 열고 close() 로 닫는다. 연 스레드에서만 쓴다."""

    def __init__(self, allow_local: bool = False, key: str = KEY, links: tuple[str, ...] = (LINK,)):
        self.key, self.link_words = key, links  # 찾는 단어, 보여 줄 링크(앞의 것부터)
        self.allow_local = allow_local  # 테스트에서만: 127.0.0.1 허용
        self._pw = self._browser = self._ctx = self._page = None
        self._loaded, self._hosts, self._robots = None, {}, {}

    def _ok_host(self, host) -> bool:
        if host not in self._hosts:
            self._hosts[host] = self.allow_local or is_public(host)
        return self._hosts[host]

    def _guard(self, route) -> None:
        u = urlsplit(route.request.url)
        bad = u.scheme not in ("http", "https") or not self._ok_host(u.hostname) or route.request.resource_type == "media"
        route.abort() if bad else route.continue_()

    def _start(self) -> None:
        if self._page:
            return
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise BrowserError("playwright 가 설치되어 있지 않아 브라우저를 열 수 없습니다")
        self._pw = sync_playwright().start()
        for channel in ("msedge", "chrome", None):  # None: `playwright install chromium` 으로 받은 것
            try:
                self._browser = self._pw.chromium.launch(**({"channel": channel} if channel else {}))
                break
            except Exception:
                continue
        if not self._browser:
            self.close()
            raise BrowserError("Edge·Chrome 을 찾지 못해 브라우저를 열 수 없습니다")
        base = self._browser.new_context()
        ua = (p := base.new_page()).evaluate("navigator.userAgent").replace("Headless", "")
        p.close(), base.close()
        self._ctx = self._browser.new_context(viewport={"width": WIDTH, "height": 900}, locale="ko-KR", timezone_id="Asia/Seoul",
                                              user_agent=f"{ua} {BOT}", accept_downloads=False, service_workers="block")
        self._ctx.route("**/*", self._guard)
        self._page = self._ctx.new_page()

    def _allowed(self, url: str) -> bool:
        u = urlsplit(url)
        root = f"{u.scheme}://{u.netloc}"
        if root not in self._robots:
            rp = RobotFileParser()
            try:
                r = self._ctx.request.get(root + "/robots.txt", timeout=8000, max_redirects=0)
                body = r.text() if r.status == 200 else ""
                # 200 이지만 robots.txt 대신 HTML 을 주는 사이트가 많다: 규칙이 없는 것으로 본다
                rp.parse([] if "<html" in body.lower() else body.lstrip("\ufeff").splitlines())
                self._robots[root] = None if r.status in (401, 403) else rp
            except Exception:
                rp.parse([])
                self._robots[root] = rp
        rp = self._robots[root]
        return bool(rp) and rp.can_fetch(BOT, url)

    def _load(self, url: str) -> dict:
        u = urlsplit(url)
        if u.scheme not in ("http", "https") or not self._ok_host(u.hostname):
            raise BrowserError("열 수 없는 주소입니다")
        self._start()
        if not self._allowed(url):
            raise BrowserError("이 사이트가 자동 수집을 막아 두어(robots.txt) 열지 않습니다")
        page = self._page
        try:
            res = page.goto(url, wait_until="domcontentloaded", timeout=20000)
        except Exception as e:
            raise BrowserError(f"페이지를 열지 못했습니다 ({type(e).__name__})")
        if res and res.status >= 400:
            raise BrowserError(f"페이지를 열지 못했습니다 (HTTP {res.status})")
        self._settle()
        for y in range(0, 24000, 800):  # 스크롤해야 나오는 이미지까지 불러온다
            page.evaluate("(y) => window.scrollTo(0, y)", y)
            page.wait_for_timeout(120)
            if y > page.evaluate("document.documentElement.scrollHeight"):
                break
        page.evaluate("window.scrollTo(0, 0)")
        self._settle(3000)
        if not self._allowed(page.url):
            raise BrowserError("이동한 사이트가 자동 수집을 막아 두어(robots.txt) 읽지 않습니다")
        if hook := on_page.get():
            try:
                hook(page, url)
            except Exception as e:  # 화면을 못 남겨도 조사는 계속한다
                print(f"화면 캡처 실패: {type(e).__name__}")
        info = page.evaluate(_LAYOUT, self.key)
        texts = []
        for f in page.frames:
            try:
                texts.append(f.locator("body").inner_text(timeout=3000))
            except Exception:
                continue
        parts = min(MAX_PARTS, max(1, -(-(info["height"] - (TILE - STEP)) // STEP)))
        host = urlsplit(page.url).hostname
        # 마우스를 올려야 펼쳐지는 메뉴의 글자는 화면 글자에 없다. 병원의 시술 목록이 여기 있는 경우가 많아 따로 붙인다
        shown = re.sub(r"\s", "", "".join(texts))
        hidden = list(dict.fromkeys(re.sub(r"\s+", " ", t) for t, h in info["links"] if t and urlsplit(urljoin(page.url, h)).hostname == host and re.sub(r"\s", "", t) not in shown))
        if hidden:
            texts.append("메뉴: " + " | ".join(hidden[:80]))
        self.all_links = [(t, urljoin(page.url, h)) for t, h in info["links"]]  # 다른 사이트로 나가는 것 포함 (예약·상담 채널 찾기)
        links = {}
        for pat in self.link_words:
            for t, h in info["links"]:
                u = urljoin(page.url, h).split("#")[0]
                if urlsplit(u).hostname == host and u != page.url and re.search(pat, f"{t} {h}", re.I) and (u not in links or not links[u]):
                    links[u] = re.sub(r"\s+", " ", t)
        links = [(t, u) for u, t in links.items()][:50]
        return {"url": url, "final_url": page.url, "text": "\n".join(texts), "links": links, "parts": parts, "height": info["height"],
                "hints": sorted({min(parts, int(y // STEP) + 1) for y in info["ys"] if y >= 0})}

    def _settle(self, ms: int = 6000) -> None:
        try:
            self._page.wait_for_load_state("networkidle", timeout=ms)
        except Exception:
            pass  # 채팅 위젯 등으로 통신이 끊이지 않는 사이트

    def view(self, url: str, part: int | None = None) -> dict:
        """페이지 정보와 화면 조각 {part: JPEG base64}. part 를 안 주면 시간표가 있을 법한 곳부터."""
        if not self._loaded or self._loaded["url"] != url:
            self._loaded = None
            self._loaded = self._load(url)
        d = self._loaded
        wanted = [part + i for i in range(SHOTS)] if part else (d["hints"] + list(range(1, d["parts"] + 1)))
        wanted = [p for p in dict.fromkeys(wanted) if 1 <= p <= d["parts"]][:SHOTS]
        shots = {}
        for p in wanted:
            y = (p - 1) * STEP
            try:
                raw = self._page.screenshot(full_page=True, type="jpeg", quality=88, timeout=20000,
                                            clip={"x": 0, "y": y, "width": WIDTH, "height": max(1, min(TILE, d["height"] - y))})
            except Exception as e:
                raise BrowserError(f"화면을 캡처하지 못했습니다 ({type(e).__name__})")
            shots[p] = base64.b64encode(raw).decode()
        return {**d, "shots": shots}

    def close(self) -> None:
        for close in (getattr(self._browser, "close", None), getattr(self._pw, "stop", None)):
            try:
                close and close()
            except Exception:
                pass
        self._pw = self._browser = self._ctx = self._page = self._loaded = None
