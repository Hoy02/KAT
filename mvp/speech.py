"""전화로 읽을 말 만들기: 날짜·시간·전화번호·이메일을 한국어 발음으로 풀어 쓴다.

예) 2026-12-22 14:00 → "십이월 이십이일 화요일 오후 두 시"
"""

from datetime import date

SINO = "영일이삼사오육칠팔구"
NATIVE_HOUR = ["열두", "한", "두", "세", "네", "다섯", "여섯", "일곱", "여덟", "아홉", "열", "열한"]
WEEK = "월화수목금토일"
LETTER = dict(zip("abcdefghijklmnopqrstuvwxyz", [
    "에이", "비", "씨", "디", "이", "에프", "지", "에이치", "아이", "제이", "케이", "엘", "엠",
    "엔", "오", "피", "큐", "알", "에스", "티", "유", "브이", "더블유", "엑스", "와이", "제트"]))
SYMBOL = {".": "점", "@": "골뱅이", "-": "하이픈", "_": "언더바", "+": "플러스"}


def sino(n: int) -> str:
    """1~99 를 한자어 수로. 예) 22 → 이십이"""
    tens, ones = divmod(n, 10)
    head = "" if tens == 0 else ("" if tens == 1 else SINO[tens]) + "십"
    return head + ("" if ones == 0 else SINO[ones]) or "영"


def month_words(m: int) -> str:
    return {6: "유월", 10: "시월"}.get(m, sino(m) + "월")


def date_words(d: date) -> str:
    return f"{month_words(d.month)} {sino(d.day)}일 {WEEK[d.weekday()]}요일"


def time_words(hhmm: str) -> str:
    h, m = map(int, hhmm.split(":"))
    s = f"{'오전' if h < 12 else '오후'} {NATIVE_HOUR[h % 12]} 시"
    return s + (f" {sino(m)} 분" if m else "")


def slot_words(slot: dict) -> str:
    return f"{date_words(date.fromisoformat(slot['date']))} {time_words(slot['from'])}부터 {time_words(slot['to'])} 사이"


def _digit(c: str) -> str:
    return "공" if c == "0" else SINO[int(c)]


def phone_words(num: str) -> str:
    """예) +1-555-0100 → 플러스 일, 오오오, 공일공공"""
    groups = [g for g in num.replace(" ", "-").split("-") if g]
    out = []
    for g in groups:
        plus = g.startswith("+")
        out.append(("플러스 " if plus else "") + "".join(_digit(c) for c in g.lstrip("+") if c.isdigit()))
    return ", ".join(out)


def email_words(email: str) -> str:
    """예) ab@x.com → 에이, 비, 골뱅이, 엑스, 점, 씨, 오, 엠"""
    return ", ".join(LETTER.get(c) or SYMBOL.get(c) or (_digit(c) if c.isdigit() else c) for c in email.lower())
