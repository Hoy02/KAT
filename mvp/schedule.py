"""병원에 언제 연락할지 계산한다 (전화·문자 공용). 영업시간·점심시간·공휴일 규칙은 AI 판단이 아니라 여기서 코드로 지킨다.

영업시간 h 는 두 모양을 받는다.
  - hospitals.load 의 hours: {"days": {요일: (시작, 종료, 점심 시작|None, 점심 끝|None)}, "known": bool, "open_holidays": bool, …}
  - 요일 구분이 없는 예전 모양: {"open_time", "close_time", "closed_days"}
"""

from datetime import date, datetime, time, timedelta, timezone

import holidays

KST = timezone(timedelta(hours=9))  # 한국은 서머타임이 없어 고정 오프셋으로 충분
LOOKAHEAD = 15                      # 일. 명절 연휴를 넘길 만큼
SMS_SEC = 60                        # 마감 직전에는 문자를 보내지 않는다
AFTER_OPEN = timedelta(minutes=10)  # 예약 문자는 영업 시작(점심 끝) 직후를 피해 보낸다
# 영업시간을 끝내 모르는 병원에 문자를 보낼 시간: 평일 낮 (제안값)
DEFAULT_SMS_HOURS = {"days": {wd: ("10:00", "17:00", "12:00", "14:00") for wd in range(5)}}
_KR = holidays.country_holidays("KR")


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def is_holiday(d: date) -> bool:
    """공휴일·대체공휴일. 임시공휴일은 holidays 패키지를 갱신해야 반영된다."""
    return d in _KR


def _segments(h: dict, d: date) -> list[tuple[datetime, datetime]]:
    """그날 연락할 수 있는 구간. 점심시간이 있으면 둘로 나뉜다."""
    if is_holiday(d) and not h.get("open_holidays"):
        return []
    if h.get("days") is not None:
        row = h["days"].get(d.weekday())
        if is_holiday(d) and h["days"]:  # 공휴일은 평소보다 짧게 여는 곳이 많아 가장 짧은 시간만 쓴다
            rows = list(h["days"].values())
            breaks = [r for r in rows if r[2]]
            row = (max(r[0] for r in rows), min(r[1] for r in rows), *((min(r[2] for r in breaks), max(r[3] for r in breaks)) if breaks else (None, None)))
    else:
        closed = {int(x) for x in h["closed_days"].split(",") if x.strip()}
        row = None if d.weekday() in closed else (h["open_time"], h["close_time"], None, None)
    if not row:
        return []
    at = lambda t: datetime.combine(d, time.fromisoformat(t), KST)
    start, end, b1, b2 = row
    return [(at(start), at(b1)), (at(b2), at(end))] if b1 and b2 else [(at(start), at(end))]


def next_open(h: dict, now: datetime, call_sec: int) -> datetime | None:
    """통화가 영업시간 안에 끝날 수 있는 가장 이른 시각. 없으면(영업시간을 모를 때도) None."""
    local = now.astimezone(KST)
    for i in range(LOOKAHEAD):
        for start, end in _segments(h, (local + timedelta(days=i)).date()):
            latest = end - timedelta(seconds=call_sec)
            if local <= latest and start <= latest:
                return max(start, local)
    return None


def sms_time(hours: dict, now: datetime) -> datetime:
    """문자를 보낼 시각: 영업 중이면 지금, 아니면 다음 영업 시작 10분 뒤. 영업시간을 모르면 평일 낮."""
    local = now.astimezone(KST)
    at = next_open(hours, local, SMS_SEC) if hours.get("known", True) else None
    at = at or next_open(DEFAULT_SMS_HOURS, local, SMS_SEC)
    return local if at == local else at + AFTER_OPEN


def retry_time(hours: dict, now: datetime, first_slot: datetime | None, call_sec: int, soon: timedelta) -> datetime:
    """받지 않은 병원에 다시 걸 시각: 오전에 안 받았으면 오후 2시, 오후였으면 다음 영업일 오전.
    그러면 첫 희망 시간 1시간 전까지 못 걸게 되는 급한 건은 soon 뒤에 건다."""
    local = now.astimezone(KST)
    target = (datetime.combine(local.date(), time(14), KST) if local.hour < 12
              else datetime.combine(local.date() + timedelta(days=1), time(10, 30), KST))
    at = next_open(hours, target, call_sec)
    if at is None or (first_slot and at >= first_slot - timedelta(hours=1)):
        return local + soon
    return at
