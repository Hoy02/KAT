"""KAT Cloud 공용 함수 (call.py PoC 에서 옮겨 옴). 전화번호 정리·마스킹, 대화 기록 가져오기."""

import re
from datetime import datetime, timedelta, timezone

from katcloud import call_transcript

DONE = {"COMPLETED", "NO_ANSWER", "BUSY", "REJECTED", "CANCELED", "FAILED"}


def digits(num: str) -> str:
    s = re.sub(r"[\s\-()]", "", num)
    return "0" + s[3:] if s.startswith("+82") else s


def mask(num: str) -> str:
    return f"{num[:3]}****{num[-2:]}"


# ---------------------------------------------------------------------------
# 대화 기록 가져오기
#   1) 발신 상태의 callHistoryId 로 통화 기록 조회
#   2) ID 가 비어 있으면 통화 기록 목록에서 받는 번호·발신 시각으로 찾기
#   3) 받아쓰기(STT)가 아직이면 통화 이벤트에서 발화 찾기
# ---------------------------------------------------------------------------
def _to_dt(v):
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _history_from_list(kat, gid, phone, since_iso):
    page = kat.list_call_history(gid, phone_number=phone, limit=10) or {}
    items = page.get("data") if isinstance(page, dict) else page
    since = _to_dt(since_iso)
    items = [c for c in (items or []) if not since or not _to_dt(c.get("createdAt")) or _to_dt(c["createdAt"]) >= since - timedelta(minutes=2)]
    if not items:
        return None
    items.sort(key=lambda c: _to_dt(c.get("createdAt")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    hid = items[0].get("callHistoryId")
    return kat.get_call_history(str(hid), gid) if hid else items[0]  # 목록에는 받아쓰기가 빠져 있을 수 있어 상세 재조회


def _lines_from_events(kat, gid, call_ids):
    for cid in [c for c in call_ids if c]:
        try:
            res = kat.list_call_events(gid, cid)
        except Exception:
            continue
        events = res if isinstance(res, list) else (res or {}).get("items") or (res or {}).get("data") or (res or {}).get("events") or []
        lines = []
        for ev in events:
            if not isinstance(ev, dict):
                continue
            body = ev.get("data") if isinstance(ev.get("data"), dict) else ev
            text = next((body.get(k) for k in ("text", "transcript", "content", "message", "utterance")
                         if isinstance(body.get(k), str) and body.get(k).strip()), None)
            if not text:
                continue
            who = str(body.get("role") or body.get("speaker") or ev.get("type") or "").lower()
            role = "agent" if any(w in who for w in ("agent", "assistant", "ai", "bot")) and "customer" not in who else "customer"
            lines.append({"role": role, "text": text.strip(), "timestamp": ev.get("timestamp") or ev.get("createdAt")})
        if lines:
            return lines
    return []


def fetch_transcript(kat, gid, rid, phone, since_iso):
    """(대화 줄 목록, 찾은 방법, 발신 상태)"""
    st = kat.get_ai_outbound_call(gid, rid) or {}
    if st.get("status") in DONE - {"COMPLETED"}:  # 받지 않음·통화 중·실패: 대화가 없었으므로 다른 통화 기록을 잘못 찾지 않게 중단
        return [], "", st
    hid, call, how = st.get("callHistoryId"), None, ""
    if hid:
        try:
            call, how = kat.get_call_history(str(hid), gid), "통화 기록 ID"
        except Exception:
            call = None
    if call is None:
        try:
            call = _history_from_list(kat, gid, phone, since_iso)
            how = "통화 기록 목록" if call else ""
            hid = (call or {}).get("callHistoryId") or hid
        except Exception:
            call = None
    lines = call_transcript(call) if call else []
    if not lines:
        lines = _lines_from_events(kat, gid, [str(hid or ""), rid])
        how = "통화 이벤트" if lines else how
    return lines, how, st
