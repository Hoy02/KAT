"""비파트너 병원과 문자 주고받기 (KAT 번호 사용).

보내기: 에이전트가 문안을 쓰고 사용자가 채팅에서 확인하면 KAT 채팅방(chat-room)으로 병원에 보낸다.
  병원 영업시간이 아니면 예약해 두고(queued) 작업자가 영업시간에 보낸다(flush).
받기: 병원 답장은 KAT 웹훅 MESSAGE_RECEIVED 로 들어오고(mvp.server), 테스트 콘솔에서는 흉내 낼 수 있다(mvp.web).
받은 문자는 agent_events 로 넣어 에이전트가 정리해 사용자에게 먼저 알린다.

SMS_MODE=kat 이면 실제 발송, 그 외(기본)는 모의 발송(DB 에만 기록).
실제 발송도 LIVE_CALLS=1 이 아니면 ALLOWED_TEST_NUMBERS 에 있는 번호로만 보낸다(전화와 같은 규칙).
"""

import json
import os
import re
from datetime import datetime

from . import db, hospitals
from .kat import digits
from .schedule import KST, iso, sms_time

LIMIT = 500  # 우리가 보내는 문자 최대 글자 (KAT content 한도는 2000자)


def _allowed(phone: str) -> bool:
    if os.getenv("LIVE_CALLS") == "1":
        return True
    return digits(phone) in {digits(x) for x in os.getenv("ALLOWED_TEST_NUMBERS", "").split(",") if x.strip()}


def _real() -> bool:
    return os.getenv("SMS_MODE", "mock") == "kat"


def _transmit(hospital: dict, content: str, client=None) -> tuple[str, str | None]:
    """실제(또는 모의) 발송. (상태, 채팅방 id)"""
    if not _real():
        return "mock", None
    if not _allowed(hospital["phone"]):
        return "blocked", None
    from katcloud import Client
    c = client or Client()
    # 같은 번호면 기존 채팅방 id 를 돌려준다 (KAT 문서)
    room = str(c.create_chat_room({"channelId": int(os.environ["KAT_SMS_CHANNEL_ID"]), "phoneNumber": digits(hospital["phone"])}))
    c.send_chat({"chatRoomId": room, "content": content})
    return "sent", room


def check(path: str, hid: int, content: str) -> str:
    """보내도 되는 문자인지 (길이, 수신거부). 다듬은 내용을 돌려준다."""
    content = content.strip()
    if not content or len(content) > LIMIT:
        raise ValueError(f"문자 내용은 1~{LIMIT}자여야 합니다")
    h = hospitals.get(path, hid)
    if h and h["sms_opted_out"]:
        raise ValueError("문자 수신을 거부한 병원이라 보낼 수 없습니다")
    return content


def _insert(path: str, ref: str, hospital: dict, content: str, status: str, room=None, send_at: str | None = None) -> int:
    return db.run(path, "INSERT INTO hospital_messages (call_request_id, hospital_id, direction, phone, content, status, chat_room_id, send_at) "
                        "VALUES (?, ?, 'out', ?, ?, ?, ?, ?)", db.ref_ids(ref)[1], hospital["id"], digits(hospital["phone"]), content, status,
                  room, send_at).lastrowid


def send(path: str, ref: str, hospital: dict, content: str, client=None) -> dict:
    """병원에 지금 문자를 보내고 기록한다. client 는 katcloud.Client (테스트에서 바꿔 끼움)."""
    content = check(path, hospital["id"], content)
    status, room = _transmit(hospital, content, client)
    return {"id": _insert(path, ref, hospital, content, status, room), "status": status}


def _clock(now: datetime) -> datetime:
    """실제 발송이면 항상 실제 시각: 테스트 시계를 앞당겨도 밤에 병원으로 문자가 나가지 않게."""
    return datetime.now(KST) if _real() else now


def planned(h: dict, now: datetime) -> datetime | None:
    """지금 보낼 수 없으면 보낼 시각, 바로 보내도 되면 None."""
    now = _clock(now)
    at = sms_time(h["hours"], now)
    return at if at > now else None


def deliver(path: str, ref: str, hid: int, content: str, now: datetime, client=None) -> dict:
    """영업시간이면 바로 보내고, 아니면 다음 영업시간에 나가도록 예약한다."""
    h = hospitals.get(path, hid)
    at = planned(h, now)
    if at is None:
        return send(path, ref, h, content, client)
    return {"id": _insert(path, ref, h, check(path, hid, content), "queued", send_at=iso(at)), "status": "queued", "send_at": iso(at)}


def flush(path: str, now: datetime, client=None) -> int:
    """때가 된 예약 문자를 보낸다. 여러 프로세스가 불러도 한 번만 나가도록 먼저 'sending' 으로 잡는다."""
    now, n = _clock(now), 0
    for m in db.rows(path, "SELECT id, ref, hospital_id, content FROM hospital_messages WHERE status = 'queued' AND send_at <= ? ORDER BY id", iso(now)):
        h = hospitals.get(path, m["hospital_id"])
        if at := planned(h, now):  # 서버가 꺼져 있던 사이 영업시간이 지났으면 다시 미룬다
            db.run(path, "UPDATE hospital_messages SET send_at = ? WHERE id = ? AND status = 'queued'", iso(at), m["id"])
            continue
        if db.run(path, "UPDATE hospital_messages SET status = 'sending' WHERE id = ? AND status = 'queued'", m["id"]).rowcount != 1:
            continue
        room = None
        if h["sms_opted_out"]:
            status = "blocked"
        else:
            try:
                status, room = _transmit(h, m["content"], client)
            except Exception as e:  # 실제로 나갔는지 알 수 없어 자동으로 다시 보내지 않는다
                print(f"[문자 발송 실패] {m['ref']}: {type(e).__name__}")
                status = "failed"
        db.run(path, "UPDATE hospital_messages SET status = ?, chat_room_id = ? WHERE id = ?", status, room, m["id"])
        if status in ("blocked", "failed"):
            db.add_event(path, m["ref"], f"{h['name']}에 예약한 문자({m['ref']})를 보내지 못했습니다",
                         {"kind": "sms_not_sent", "ref": m["ref"], "status": status})
        else:
            n += 1
    return n


def cancel_queued(path: str, rid: int) -> int:
    return db.run(path, "UPDATE hospital_messages SET status = 'canceled' WHERE call_request_id = ? AND status = 'queued'", rid).rowcount


def receive(path: str, phone: str, content: str, chat_room_id=None, kat_chat_id=None) -> str | None:
    """병원에서 온 문자를 가장 최근에 그 병원에 보낸 건(ref)에 붙이고 에이전트 이벤트를 만든다. 못 찾으면 None.
    kat_chat_id(KAT chatId)가 이미 있으면 웹훅 재전송이므로 다시 넣지 않는다."""
    if kat_chat_id and db.one(path, "SELECT 1 FROM hospital_messages WHERE kat_chat_id = ?", kat_chat_id):
        return None
    # shortcut: 한 병원에 여러 환자 건이 열려 있으면 가장 최근 건으로 붙는다. 병원에 환자 이름을 적어 달라고 요청하고, 늘면 내용으로 매칭
    out = db.one(path, "SELECT ref, call_request_id, hospital_id, chat_room_id FROM hospital_messages WHERE direction = 'out' AND status IN ('mock', 'sent') "
                       "AND (phone = ? OR (? IS NOT NULL AND chat_room_id = ?)) ORDER BY id DESC LIMIT 1",
                 digits(phone), chat_room_id, chat_room_id)
    if not out or not content.strip():
        return None
    db.run(path, "INSERT INTO hospital_messages (call_request_id, hospital_id, direction, phone, content, status, chat_room_id, kat_chat_id) "
                 "VALUES (?, ?, 'in', ?, ?, 'received', ?, ?)", out["call_request_id"], out["hospital_id"], digits(phone),
           content.strip()[:2000], out["chat_room_id"], kat_chat_id)
    h = db.one(path, "SELECT name FROM hospitals WHERE id = ?", out["hospital_id"])
    db.add_event(path, out["ref"], f"{h['name'] if h else '병원'}에서 {out['ref']} 건으로 문자가 왔습니다",
                 {"kind": "hospital_sms", "ref": out["ref"], "content": content.strip()[:2000]})
    from . import resolve  # 정보 확인 문자의 답장이면 바로 병원 정보에 반영한다
    resolve.heard(path, out["call_request_id"], content, datetime.now(KST))
    return out["ref"]


def thread(path: str, ref: str) -> list[dict]:
    return db.rows(path, "SELECT direction, content, status, created_at, send_at FROM hospital_messages WHERE call_request_id = ? ORDER BY id", db.ref_ids(ref)[1])


def from_webhook(data: dict) -> tuple[str, str, str | None, str | None] | None:
    """MESSAGE_RECEIVED 의 data 에서 (보낸 번호, 내용, 채팅방 id, chatId).

    KAT 문서(/docs/webhooks) 예시 기준: phoneNumber 는 우리 KAT 번호, senderPhoneNumber 가 보낸 사람(병원) 번호.
    """
    phone, content = data.get("senderPhoneNumber"), data.get("content")
    if not isinstance(phone, str) or not isinstance(content, str) or not content.strip():
        return None
    room, chat = data.get("chatRoomId"), data.get("chatId")
    return phone, content, str(room) if room is not None else None, str(chat) if chat is not None else None
