"""환자에게 보이는 진행 로그: 툴과 홈페이지 조사가 지금 무엇을 하는지 한 줄씩 알린다.

조사 코드는 step() 만 부른다. 듣는 쪽(agent.run_turn)이 listen() 으로 받아 화면에 보내고, 듣는 곳이 없으면(명령줄 조사, 테스트) 아무 일도 없다.
환자가 보는 글이므로 툴 이름·병원 id 같은 내부 값은 넣지 않는다.
"""

import re
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import unquote, urlsplit

_sink: ContextVar = ContextVar("progress", default=None)

# 툴: (한국어, 영어)
TOOLS = {
    "search_hospitals": ("조건에 맞는 병원 찾기", "Looking for matching clinics"),
    "get_hospital_profile": ("병원 정보 확인", "Checking the clinic's information"),
    "get_hospital_details": ("병원 상세 정보 확인", "Checking clinic details"),
    "record_hospital_fact": ("병원이 알려 준 내용 저장", "Saving what the clinic said"),
    "show_hospital_map": ("지도 준비", "Preparing the map"),
    "get_procedure_card": ("시술 정보 확인", "Checking treatment information"),
    "plan_itinerary": ("체류 일정에 맞춰 보기", "Fitting it into your stay"),
    "get_slots": ("예약 가능 시간 확인", "Checking available times"),
    "request_booking": ("예약 요청", "Requesting the booking"),
    "place_inquiry_call": ("병원에 전화 문의 준비", "Preparing a call to the clinic"),
    "send_inquiry_sms": ("병원에 보낼 문자 준비", "Preparing a text to the clinic"),
    "send_hospital_message": ("병원에 보낼 문자 준비", "Preparing a text to the clinic"),
    "get_hospital_messages": ("병원 문자 확인", "Reading the clinic's messages"),
    "check_hospital_hours": ("진료시간 확인", "Checking opening hours"),
    "record_hospital_hours": ("진료시간 저장", "Saving opening hours"),
    "check_hospital_prices": ("가격 확인", "Checking prices"),
    "record_price_quote": ("병원이 말한 가격 정리", "Noting the price the clinic gave"),
    "list_my_bookings": ("내 예약 확인", "Checking your bookings"),
    "get_request_status": ("문의 진행 상황 확인", "Checking the status of your inquiry"),
    "record_call_outcome": ("통화 결과 정리", "Noting the result of the call"),
    "change_or_cancel": ("예약 변경 처리", "Updating your booking"),
    "join_waitlist": ("빈자리 대기 등록", "Joining the waitlist"),
    "notify_hospital": ("병원에 알리기", "Letting the clinic know"),
    "get_visit_guide": ("방문 안내 확인", "Checking the visit guide"),
    "start_booking_task": ("예약 진행 계획 준비", "Preparing your booking plan"),
    "report_clinic_reply": ("병원 답에 맞춰 다음 단계 진행", "Acting on the clinic's reply"),
    "continue_booking_task": ("정하신 대로 예약 이어 가기", "Continuing your booking"),
    "remember": ("기억해 두기", "Saving this for next time"),
    "forget": ("기억에서 지우기", "Removing it from memory"),
    "recall_past_chat": ("지난 대화 찾아보기", "Looking through past chats"),
    "escalate_red_flag": ("응급 안내 확인", "Checking urgent-care guidance"),
}
TOPICS = {"details": ("방문 정보", "visit information"), "hours": ("진료시간", "opening hours"), "prices": ("가격", "prices"), "homepage": ("홈페이지", "the website"),
          "address": ("주소", "the address"), "phone": ("전화번호", "the phone number"), "specialists": ("피부과 전문의", "dermatologists")}
STEPS = {
    "research": ("병원 홈페이지에서 {topic} 찾기", "Looking for {topic} on the clinic's website"),
    "find_home": ("홈페이지 주소를 몰라 웹에서 찾기", "Searching for the clinic's website"),
    "check_home": ("공공데이터에 적힌 홈페이지가 이 병원 것이 맞는지 확인", "Checking the listed website belongs to this clinic"),
    "check_confirmed": ("공공데이터 검증: {topic} 맞음", "Verified {topic}"),
    "check_corrected": ("공공데이터 검증: {topic}이 달라 홈페이지 내용으로 고침: {page}", "Corrected {topic} from the clinic's website: {page}"),
    "check_conflict": ("공공데이터 검증: {topic}이 홈페이지와 달라 병원에 확인 필요", "{topic} differs from the clinic's website and needs confirming"),
    "check_not_found": ("공공데이터 검증: {topic} 확인하지 못함", "Could not verify {topic}"),
    "same": ("같은 병원이 맞는지 주소로 확인: {page}", "Checking it is the same clinic: {page}"),
    "home": ("병원 홈페이지 찾음, 다음부터 쓰도록 저장: {page}", "Found and saved the clinic's website: {page}"),
    "no_home": ("공식 홈페이지를 찾지 못함", "Could not find an official website"),
    "open": ("페이지 열기: {page}", "Opening page: {page}"),
    "shot": ("화면 확인", "Viewed the page"),
    "read": ("페이지 읽기: {page}", "Reading page: {page}"),
    "web": ("웹 검색: {query}", "Searching the web: {query}"),
    "write": ("{topic}: 읽은 내용 정리", "Putting {topic} together"),
    "verify": ("{topic}: 찾은 내용이 페이지에 정말 있는지 다시 확인", "Double-checking {topic} against the page"),
    "found": ("{topic} 확인함{names}", "Found {topic}"),
    "none": ("{topic}: 홈페이지에서 찾지 못함", "Could not find {topic}"),
    "count": ("병원 {n}곳 찾음", "Found {n} clinic(s)"),
    "retry": ("확인이 더 필요해 다른 방법으로 이어 갑니다", "Trying another way"),
}
HOME = ("홈페이지 첫 화면", "home page")
WAIT = ("병원 정보를 웹에서 직접 찾아보고 있어요. 1~2분 걸릴 수 있으니 잠시만 기다려 주세요.",
        "I'm looking up the clinic on the web now. This can take a minute or two, so please hold on.")


@contextmanager
def listen(fn):
    """이 안에서 부른 step() 을 fn(code, args) 로 받는다."""
    token = _sink.set(fn)
    try:
        yield
    finally:
        _sink.reset(token)


def step(code: str, **args) -> None:
    if fn := _sink.get():
        fn(code, args)


def line(code: str, args: dict, lang: str) -> dict:
    """화면에 보낼 한 줄 {text, url?}."""
    i = 0 if lang == "ko" else 1
    if code == "tool":
        return {"text": TOOLS.get(args["name"], ("확인", "Checking"))[i]}
    a = dict(args)
    if "topic" in a:
        a["topic"] = TOPICS[a["topic"]][i]
    if "page" in a:
        a["page"] = a["page"] or HOME[i]
    a["names"] = f" ({', '.join(a['names'])})" if a.get("names") else ""
    text = STEPS[code][i].format(**{k: str(v)[:160] for k, v in a.items()})
    return {"text": text[:1].upper() + text[1:], **({k: a[k] for k in ("url", "img") if a.get(k)})}


def page(url: str, opened: list[dict] = ()) -> str:
    """페이지를 부르는 이름: 그 페이지로 가는 메뉴 글자, 없으면 주소의 경로. 첫 화면이면 빈 문자열."""
    same = lambda u: re.sub(r"^https?://(www\.)?", "", u).split("#")[0].rstrip("/").lower()
    u = urlsplit(url)
    if not u.path.strip("/") and not u.query:
        return ""
    for d in opened:
        for text, link in d["links"]:
            if text.strip() and same(link) == same(url):
                return re.sub(r"\s+", " ", text.strip())
    return unquote(u.path.strip("/") + (f"?{u.query}" if u.query else ""))[:60]


def create(client, opened: list[dict] = (), **kw):
    """조사용 messages.create. 듣는 곳이 있으면 스트리밍으로 받아, 페이지를 여는 순간마다 바로 알린다."""
    stream = getattr(client.messages, "stream", None)
    if not (_sink.get() and stream):
        return client.messages.create(**kw)
    with stream(**kw) as s:
        for ev in s:
            if ev.type == "content_block_start" and ev.content_block.type == "tool_use" and ev.content_block.name.startswith("save_"):
                step("write", topic=ev.content_block.name.removeprefix("save_"))
            elif ev.type == "content_block_stop":
                server_tools([ev.content_block], opened)
        return s.get_final_message()


def server_tools(content, opened: list[dict] = ()) -> None:
    """조사 AI 응답 조각에서 웹 검색·페이지 읽기를 찾아 알린다."""
    for b in content:
        get = b.get if isinstance(b, dict) else lambda k, b=b: getattr(b, k, None)
        inp = get("input") if get("type") == "server_tool_use" else None
        if not isinstance(inp, dict):
            continue
        if get("name") == "web_search" and inp.get("query"):
            step("web", query=inp["query"])
        elif get("name") == "web_fetch" and inp.get("url"):
            step("read", page=page(str(inp["url"]), opened), url=str(inp["url"]))
