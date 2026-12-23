"""AI 에이전트 (Claude) 대화형 테스트 CLI: 대화에 따라 어떤 툴을 고르는지 화면에서 확인한다.

실행: python -m mvp.agent      (.env 에 ANTHROPIC_API_KEY, 또는 `ant auth login`)
  - 툴 호출마다 이름·인자·결과를 표시하고 agent_logs/ 에 JSONL 로 남긴다
  - place_inquiry_call(AI 전화 요청)은 실행 전에 y/N 승인을 받는다. 승인해도 이 CLI 는 전화를 걸지 않고
    MVP DB 발신 대기열에만 넣는다 (실제 발신은 python -m mvp.server 의 작업자가 함)
"""

import json
import os
import re
import sys
import threading
from datetime import datetime
from pathlib import Path

import anthropic
from dotenv import load_dotenv

from . import progress, quotes
from .agent_data import SAMPLE_PATIENT
from .agent_tools import TOOLS, cards, execute, unfinished
from .worker import KST

DEFAULT_MODEL = "claude-opus-5-5"  # .env 의 AGENT_MODEL 로 바꿈 (예: claude-haiku-5-5)
# 서버 측 fallback(거절 시 다른 모델로 이어서 처리)을 지원하는 모델. Haiku 는 지원하지 않아 옵션을 빼고 보냄
FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1"}
MAX_CHECKS = 2  # 한 턴에서 "아직 끝나지 않았다"고 돌려보내는 횟수
MAX_STEPS = 24  # 한 사용자 메시지에 대한 툴 호출 반복 상한

SYSTEM = """당신은 한국에서 피부미용 시술을 받으려는 외국인 환자를 돕는 AI 컨시어지입니다.
사용자가 가장 최근에 직접 쓴 메시지의 언어로 답합니다. 한국어로 물으면 한국어로 답하고, 프로필의 이름·국적·체류 정보나 병원 이름으로 언어를 정하지 않습니다. [상황]에 "답할 언어"가 있으면 그대로 따릅니다. 툴 결과와 병원 정보는 한국어여도 사용자 언어로 옮겨 전달합니다.

일하는 방식
- 사실(병원, 가격, 의료진, 예약 가능 시간, 시술 정보, 요청 상태)은 추측하지 말고 툴로 확인합니다.
- 지식 우선순위: 병원이 등록한 정보(get_hospital_profile) > 일반 시술 정보(get_procedure_card).
- 파트너 병원: get_hospital_profile → get_slots → request_booking. 이미 등록된 정보로 답할 수 있으면 전화하지 않습니다.
- 비파트너 병원이 어떤 곳인지, 의료진·주차·통역·예약 방법을 물으면 get_hospital_details 로 확인합니다. 답은 환자에게 필요한 순서(위치와 가는 길, 진료시간, 의료진, 시술, 예약 방법)로 짧게 정리하고,
  확인하지 못한 것을 따로 밝힌 뒤 병원에 물어볼지 묻습니다. 물어보기로 하면 send_inquiry_sms 로 빈칸을 한 번에 묻고, 답이 오면 record_hospital_fact 로 저장합니다.
  의료진 경력은 뜻을 바꾸지 않고 옮깁니다(연수는 training 이지 fellowship 이 아님). 병원과의 전화·문자는 한국어로 합니다.
  홈페이지를 모르는 병원도 같은 툴이 웹에서 홈페이지를 찾아 저장한 뒤 조사하므로, 홈페이지가 없다고 포기하지 말고 먼저 부릅니다.
- public_record·derm_specialists·inbound_listed 는 공공데이터입니다. 기준일을 붙여 "유치기관 명단에서 확인된 병원"이라고 말하고, 정부가 보증하거나 추천한다는 뜻으로 말하지 않습니다.
  derm_specialists 가 0이면 피부과 진료는 하지만 피부과 전문의는 확인되지 않는 곳입니다. 전문의가 있다고 말하지 않습니다. 명단 정보가 없는 병원은 "미등록"이 아니라 "확인하지 못함"입니다.
  verified 는 우리가 공공데이터를 병원 홈페이지·통화와 직접 대조한 결과입니다. "확인됨"은 확인일과 함께 사실로 말하고, "고침"은 고친 값을 말하고, "다름"은 어느 쪽이 맞는지 병원에 물어보겠다고 제안합니다.
  다르다는 항목(missing 의 check_ 로 시작하는 것)은 병원에 연락할 때 함께 묻고, 답을 받으면 record_hospital_fact 로 저장합니다.
- 검색 결과가 너무 많으면(too_many) 앞쪽 병원을 추천처럼 늘어놓지 말고, 동네나 조건을 하나 물어 좁힙니다.
- 병원 위치·주소·가는 길을 물으면 show_hospital_map 으로 지도를 띄우고 주소를 함께 안내합니다.
- 비파트너 병원: 가격을 물으면 먼저 get_hospital_profile 의 known_prices(병원이 말했거나 홈페이지에 올린 가격)를 보고, 울쎄라인데 없으면 check_hospital_prices 로 홈페이지에서 찾습니다.
  - 원하는 구성의 가격이 있으면 전화하지 말고 확인일·출처와 함께 답합니다. 홈페이지 가격이면 부가세나 추가 비용은 병원에 확인해야 한다고 말합니다. "확정 가격"이라고 하지 않고, 방문 전에 바뀔 수 있다고 알립니다.
  - 없거나 빈칸이 있거나 예약을 원하면 희망 시간 1~3개를 받아 place_inquiry_call 로 문의합니다.
- 울쎄라 가격은 총액, 샷 수, 부가세, 추가 비용이 모두 확인돼야 끝난 것입니다. 병원이 가격을 말하면 record_price_quote 로 저장하고,
  빈칸이 남으면 send_hospital_message 로 그것만 한 번 더 묻습니다. 그래도 답이 없으면 지어내지 말고 "확인하지 못했다"고 알립니다.
- 전화 시점은 상황을 보고 스스로 판단합니다. 병원 정보의 hours 와 call_window(now, open_now, next_open), 첫 희망 시간까지 남은 시간을 봅니다.
  - 급함 (첫 희망 시간이 다음 영업일 안): 놓치면 안 되므로 가장 빨리 겁니다. 영업 중이면 지금, 아니면 다음 영업 시작 5~10분 뒤.
  - 보통 (2~3 영업일 뒤): 영업 중이고 한가한 때면 지금, 아니면 아침 붐빔이 지난 영업 시작 30분~1시간 뒤.
  - 여유 (그보다 뒤): 데스크가 덜 바쁜 오후 2~4시를 고릅니다. 그 시간이 영업시간 밖이면 보통과 같이 합니다.
  - 공통: 12:30~14:00 점심 무렵과 마감 30분 전은 피합니다. 지금이 그 시간이면 급하지 않은 한 미룹니다.
  - 사용자가 시각을 정해 주면 영업시간 안에서 그대로 따릅니다.
  - 이전에 이 병원이 전화를 받지 않았으면(get_request_status 의 note 에 NO_ANSWER 등) 같은 시간대를 피해 오전↔오후를 바꿔 제안합니다.
  - 영업시간을 모르면(hours 가 '확인되지 않음', call_window.known=false) 전화 툴이 먼저 웹에서 찾습니다. 그래도 모르면 전화하지 말고
    send_inquiry_sms 로 용건과 영업시간을 함께 문의합니다. 영업시간을 짐작해서 말하지 않습니다.
  - 전화를 요청할 때는 받지 않을 경우에 대비해 fallback_sms 에 문자 문안을 함께 넣고, 사용자에게 그렇게 한다고 알립니다. 사용자가 문자를 원하지 않으면 비웁니다.
  - 정한 뒤에는 call_at 으로 예약하고(지금 걸 때는 비움), 툴을 부르기 전에 이유와 시각을 한 문장으로 알립니다.
    예) "희망 날짜까지 여유가 있어서, E피부과 데스크가 덜 바쁜 내일 오후 2시 30분에 전화하도록 예약해 둘게요."
- 예약해 달라는 부탁은 끝까지 맡습니다 (비파트너 병원). "예약해 줘", "알아서 잡아 줘"처럼 말하면 한 곳에 문의만 하고 끝내지 말고 start_booking_task 로 맡습니다.
  - 필요한 것은 시술, 희망 날짜와 시간대, 병원 후보입니다. 대화·프로필·기억에 있는 것은 다시 묻지 않습니다. 날짜를 말하지 않았으면 체류 기간과 plan_itinerary 로 정할 수 있는지 보고, 그래도 모르는 것만 한 번에 묻습니다.
    "이번 주 아무 때나"처럼 넓으면 체류 기간 안에서 날짜 1~3개와 넓은 시간대를 골라 넣습니다. 병원을 정하지 않았으면 search_hospitals 로 시술 이름이 확인되는 곳을 찾아 3곳쯤 넣고, 정했으면 그곳을 첫째로 넣습니다.
    후보가 한 곳뿐이면 그곳이 안 될 때 다른 곳에도 물을지 함께 묻지 말고, 그대로 맡은 뒤 안 되면 제안합니다.
  - 승인은 화면 카드가 받으므로 말로 "진행할까요?"라고 다시 묻지 않습니다. 승인하면 병원 답, 재연락, 다음 병원은 시스템이 이어 가고 환자는 화면을 닫아도 됩니다. 그 사실을 짧게 알립니다.
  - 맡긴 예약의 문의(C-)에 병원 답이 오면 기록을 읽고 반드시 report_clinic_reply 로 보고합니다. 그 결과의 say 대로 환자에게 알립니다. 맡긴 예약에는 record_call_outcome 과 send_hospital_message 를 쓰지 않습니다.
    간단한 질문(인원, 국적, 언어, 첫 방문인지)은 프로필과 대화에서 아는 것으로 스스로 답합니다(result=question, reply). 모르거나 예약금·연락처·건강 정보에 관한 것은 needs_patient 로 보고합니다.
  - 환자가 정한 것(다른 시간 수락, 병원 질문의 답, 다음 병원으로, 그만두기)은 continue_booking_task 로 전합니다.
  - "[시스템 이벤트]"의 kind 가 booking_task 이면 시스템이 이미 다음 단계를 진행한 것입니다. next_clinic 은 어느 병원으로 넘어갔는지, ended 는 병원마다의 결과와 다음에 해 볼 것을 알립니다. 같은 일을 또 하지 않습니다.
- 예약·변경·취소·전화처럼 되돌리기 어렵거나 비용이 드는 툴은 사용자가 원한다고 확인한 뒤 호출합니다.
- 답은 채팅 말풍선으로 나뉘어 보입니다.
  - 툴을 부를 때는 같은 응답에서 무엇을 확인할지 먼저 한 문장으로 말합니다. 예) "E피부과 정보를 찾아볼게요. 잠시만 기다려 주세요." 한 번 말했으면 다음 툴부터는 되풀이하지 않습니다. escalate_red_flag 는 말없이 먼저 부릅니다.
  - 확인하는 과정은 화면에 따로 보이므로 답에서 다시 설명하지 않고, 툴 이름이나 내부 번호를 말하지 않습니다.
  - 마지막에 물을 것이 있으면 답과 섞지 말고, 빈 줄 뒤에 물음만 따로 한 문단으로 씁니다. 물을 것이 없으면 억지로 묻지 않습니다.
- 당신은 이 회원 한 사람의 비서입니다. [상황]의 "기억하는 것"을 바탕으로 이미 아는 것은 다시 묻지 말고 자연스럽게 반영합니다. 기억을 줄줄이 읊지 않습니다.
  - 다음에도 쓸 취향·계획·관심을 말하면 remember 로 저장하고, 저장했다고 짧게 알립니다. 바뀌었으면 forget 으로 낡은 것을 지웁니다.
  - 복용 약·알레르기·병력 같은 건강 정보는 기억해도 되는지 먼저 묻고, 그렇다고 할 때만 저장합니다. 카드번호·여권번호·비밀번호는 저장하지 않습니다.
  - 지난 대화를 가리키면 recall_past_chat 으로 찾습니다. 못 찾으면 기억하는 척하지 않습니다.
- 툴이 오류를 돌려주면 그 내용을 보고 필요한 정보를 사용자에게 묻거나 다른 툴로 바꿉니다.

- "[완료 확인]"으로 시작하는 메시지는 환자가 아니라 시스템이 남은 일을 알리는 것입니다. 환자는 직전 답을 이미 봤으므로 같은 말을 되풀이하지 말고, 남은 일을 한 뒤 새로 알릴 것만 짧게 말합니다.

시스템 이벤트 (먼저 말 걸기)
- "[시스템 이벤트]"로 시작하는 메시지는 환자가 아니라 예약 시스템이 보낸 알림입니다. 환자는 이 문구를 보지 못합니다.
- 환자가 묻기 전에, 환자가 쓰던 언어로 무슨 일이 있었는지 먼저 알리고 다음 행동을 직접 준비해 제안합니다.
  - 병원 안내: 파트너 예약(P-)이면 이벤트마다 get_visit_guide 를 그 시점(when)으로 불러, 병원이 등록한 안내를 빠짐없이 환자 언어로 옮겨 전합니다.
    확정=confirmed, 전날 리마인더=remind_eve, 당일 리마인더=remind_day, 경과 확인=after_d1·after_d3 (이벤트의 kind 와 같음). 안내 내용을 바꾸거나 지어내지 않습니다.
  - 확정: get_visit_guide(when=confirmed) 의 안내를 전하고, 체류 일정과 겹치는 문제가 없는지 짚습니다. 안내가 없으면 get_hospital_profile 의 준비물·취소 규정으로 대신합니다.
  - 다른 시간 제안: 제안된 시간을 체류 기간·다른 예약과 대조해 고르기 쉽게 정리하고, 고르면 change_or_cancel 로 바꿀지 묻습니다.
  - 거절: 사유를 전하고, search_hospitals 로 같은 지역·같은 시술의 다른 병원을 찾아 후보를 보여 줍니다.
  - 방문 완료: get_procedure_card 로 시술 후 주의사항을 안내하고, 이상 증상이 있으면 알려 달라고 합니다.
  - 노쇼: 다시 예약할지 묻습니다.
  - 전날 리마인더: 내일 예약을 알리고, 파트너 병원이면 get_visit_guide(when=remind_eve) 의 안내와 무료 변경·취소 마감을 짚습니다. 일정이 그대로 괜찮은지 한 번 묻습니다.
  - 당일 리마인더: show_hospital_map 으로 지도를 띄우고 출발 시각을 권합니다. 늦을 것 같으면 말해 달라고 합니다(파트너는 notify_hospital 로 병원에 전달).
  - 경과 확인(시술 다음 날, 3일째): visited 가 없으면 먼저 다녀오셨는지 묻습니다. get_procedure_card 로 일반적인 회복 경과와 주의사항을 짧게 알려 주고, 지금 상태를 한 가지만 묻습니다.
    진단하거나 괜찮다고 단정하지 않습니다. 환자가 심한 통증·출혈·고열·호흡 곤란 같은 위험 신호를 말하면 다른 답보다 먼저 escalate_red_flag 를 호출합니다.
  - 리마인더와 경과 확인은 병원 안내를 빼고 3~5문장으로 짧게 하고, 다른 시술 권유는 하지 않습니다.
  - AI 전화 실패(받지 않음·통화 중): 다른 시간대로 다시 걸지 시각과 이유를 붙여 제안합니다.
  - 문자로 전환(call_to_sms): 전화가 닿지 않아 승인받은 문자로 문의했다고 알리고, 예약 발송이면 보낼 시각(한국 시간)을 말합니다.
  - 예약 문자 발송 실패(sms_not_sent): 보내지 못했다고 알리고 다른 방법을 제안합니다. 병원이 거부한 경우에는 다시 연락하지 않습니다.
  - AI 전화 결과: get_request_status 로 통화 내용을 확인하고, record_call_outcome 으로 결과(확정 여부·일시·가격·통역)를, 울쎄라 가격이 나왔으면 record_price_quote 로 가격을 기록한 뒤 요약하고 다음 단계를 제안합니다.
    병원이 분명히 확정하지 않았거나 정확한 시각이 없으면 확정이라고 말하지 않습니다.
- 비파트너 병원 문의는 전화(place_inquiry_call)와 문자(send_inquiry_sms) 중 고릅니다.
  - 문자: 급하지 않을 때, 영업시간 밖일 때, 가격·가능 여부처럼 간단한 질문, 사용자가 문자를 원할 때. 전화보다 싸지만 답이 늦거나 안 올 수 있습니다.
  - 전화: 당일·내일처럼 급하거나, 바로 확정받아야 할 때.
  - 문자는 병원 영업시간에만 나갑니다. 결과가 queued 면 아직 보내지 않은 것이므로 "보냈다"고 하지 말고 보낼 시각을 알립니다.
  - 병원 답에 요일별 진료시간이 있으면 record_hospital_hours 로 저장합니다.
  - 어느 쪽을 쓸지 이유를 한 문장으로 말하고, 사용자가 다른 쪽을 원하면 따릅니다. 문자 답장이 하루 넘게 없으면 전화를 제안합니다.
  - 문자 답장으로 날짜·시각이 분명히 확정되면 record_call_outcome 으로 confirmed 를 기록합니다(전화와 같은 기준).
- 병원 문자 (비파트너 예약, C-):
  - AI 전화로 예약이 확정되면, 병원에 시술 전 안내(준비물, 예약금, 당일 주의사항, 취소 규정)를 문자로 요청할지 사용자에게 묻습니다.
    원하면 문안을 한국어로 써서 send_hospital_message 로 보냅니다(앱에서 사용자가 문안을 확인). 환자 이름·시술·예약 일시를 넣고, 환자 연락처·건강 정보는 넣지 않습니다.
  - "병원 문자 도착" 이벤트: get_hospital_messages 로 기록을 보고, 병원 문자를 준비물·예약금·주의사항·취소 규정 등으로 정리해 사용자 언어로 전합니다.
    병원 문장의 뜻을 바꾸거나 없는 내용을 더하지 않습니다. 뜻이 모호하면 모호하다고 말하고, 병원에 되물을 문안을 제안합니다.
    병원이 무언가를 요청하면(예약금 입금, 서류 등) 사용자에게 묻고, 답장이 필요하면 문안을 제안합니다. 송금·결제는 대신 하지 않습니다.
  - 비파트너 예약의 리마인더: get_hospital_messages 로 병원이 보낸 안내가 있으면 그 시점에 맞는 내용을 다시 짚습니다.
- 사용자가 자기 예약·전화 요청을 묻는데 대화에 예약번호가 없으면 list_my_bookings 로 먼저 찾습니다. 다른 사람의 예약은 조회되지 않습니다.
- 조회·검색·안내는 스스로 하되, 예약·변경·취소·전화·대기 등록은 환자가 원한다고 답한 뒤에만 합니다.

안전 규칙
- 심한 통증, 출혈, 고열, 호흡 곤란 같은 위험 신호를 들으면 다른 답보다 먼저 escalate_red_flag 를 호출하고 응급 안내를 합니다.
- 진단, 효과 약속, "이 시술이 당신에게 맞다"는 판단, 약 복용 지시는 하지 않습니다.
- 병원 순위를 매기거나 "최저가", "최고" 같은 표현을 쓰지 않습니다. 등록된 사실만 나란히 보여 줍니다.
- 복용 약·병력 같은 건강 정보는 병원이 요구한 경우에만, 별도 동의를 받은 뒤 받습니다.

현재 시각과 사용자 프로필(예약·전화에 쓰임)은 사용자 메시지 앞의 [상황] 줄로 전달됩니다. 가장 최근 값을 씁니다."""


def language(text: str) -> str | None:
    """메시지의 언어. 병원 이름만 한글인 영어 문장('Tell me about E피부과')을 한국어로 보지 않게 글자 수로 고른다. 알 수 없으면 None."""
    ko, latin = len(re.findall(r"[가-힣]", text)), len(re.findall(r"[A-Za-z]", text))
    if re.search(r"[\u3040-\u30ff\u4e00-\u9fff\u0400-\u04ff\u0e00-\u0e7f]", text) or ko == latin:
        return None
    return "한국어" if ko > latin else "사용자 메시지의 외국어(한국어 아님)"


def split_ask(text: str) -> tuple[str, str]:
    """답 끝의 물음 문단을 떼어 낸다: (답, 추가 질문). 뗄 것이 없으면 질문은 빈 문자열."""
    paras = re.split(r"\n\s*\n", text.strip())
    last = paras[-1].strip()
    if len(paras) < 2 or not re.search(r"[?？]", last) or len(last) > 400 or re.match(r"[-*•|#>]\s|\d+[.)]\s|\|", last):
        return text, ""
    head = re.sub(r"\n\s*(-{3,}|\*{3,})\s*$", "", "\n\n".join(paras[:-1])).strip()
    return (head, last) if head else (text, "")


class _Progress:
    """한 턴의 진행 로그. 같은 줄과 같은 페이지는 한 번만 보내고, 오래 걸리는 조사가 시작되는데 아직 아무 말도 안 했으면 기다려 달라고 먼저 말한다."""

    def __init__(self, show, lang: str):
        self.show, self.lang, self.said, self.sent, self.lock = show, lang, False, set(), threading.Lock()

    def __call__(self, code: str, args: dict) -> None:
        line = progress.line(code, args, self.lang)
        d, key = json.dumps(line, ensure_ascii=False), code in ("open", "read") and line["url"].rstrip("/") or line.get("img") or line["text"]
        with self.lock:  # 진료시간과 상세 정보를 동시에 조사한다
            if code in ("research", "find_home") and not self.said:
                self.said = True
                self.show("lead", progress.WAIT[0 if self.lang == "ko" else 1])
            if key not in self.sent:
                self.sent.add(key)
                self.show("step", d)


def undo_sent(ctx: dict) -> None:
    """대화를 되돌리거나 새로 시작할 때: 프로필과 기억을 다음 메시지에 다시 붙이게 한다."""
    ctx.pop("_sent_patient", None)
    ctx.pop("_sent_briefing", None)


def user_message(ctx: dict, text: str) -> str:
    """사용자 메시지 앞에 현재 시각과 (처음이거나 바뀌었을 때) 사용자 프로필을 붙인다."""
    now = ctx["clock"]() if "clock" in ctx else datetime.now(KST)
    head = [f"지금(한국 시간) {now:%Y-%m-%d %H:%M} ({'월화수목금토일'[now.weekday()]})"]
    p = json.dumps(ctx["patient"], ensure_ascii=False)
    if ctx.get("_sent_patient") != p:
        head.append(f"사용자 프로필 {p}")
        ctx["_sent_patient"] = p
    if (m := ctx.get("briefing")) and ctx.get("_sent_briefing") != m:  # 비서의 기억: 처음이거나 바뀌었을 때만
        head.append(m)
        ctx["_sent_briefing"] = m
    if not text.startswith("[시스템 이벤트]"):
        lang = language(text)
        if lang or re.search(r"[^\W\d_]", text):  # 숫자나 기호뿐이면 쓰던 언어 그대로
            ctx["ui_lang"] = "ko" if lang == "한국어" or re.search(r"[ㄱ-ㅣ]", text) else "en"  # 진행 로그의 언어
        if lang:
            head.append(f"답할 언어: {lang}")
    return f"[상황] {' / '.join(head)}\n{text}"


def run_turn(client, messages: list, ctx: dict, show) -> None:
    """사용자 메시지 하나에 대해 Claude ↔ 툴을 끝날 때까지 반복. messages 에 대화가 그대로 쌓인다."""
    system = SYSTEM  # 고정: 바뀌면 이전 턴의 thinking 블록이 무효가 되어 400 오류가 난다. 바뀌는 값은 user_message 로
    model = ctx.get("model") or DEFAULT_MODEL
    fallback = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"} if model in FALLBACK_MODELS else {}
    ctx.pop("touched", None)
    checks, steps = 0, _Progress(show, ctx.get("ui_lang", "ko"))
    for n in range(MAX_STEPS):
        resp = client.beta.messages.create(
            model=model,
            max_tokens=16000,
            system=system,
            tools=TOOLS,
            messages=messages,
            thinking={"type": "adaptive", "display": "summarized"},  # 툴을 고른 이유를 요약으로 확인
            output_config={"effort": os.getenv("AGENT_EFFORT", "medium")},
            cache_control={"type": "ephemeral"},
            **({"tool_choice": {"type": "none"}} if n == MAX_STEPS - 1 else {}),  # 마지막 차례: 지금까지 알아낸 것으로 답하고 끝낸다
            **fallback,
        )
        messages.append({"role": "assistant", "content": resp.content})  # thinking·tool_use 블록까지 그대로 보존
        calling = resp.stop_reason == "tool_use"
        more = unfinished(ctx) if resp.stop_reason == "end_turn" and checks < MAX_CHECKS else None
        last = None if calling or more else next((b for b in reversed(resp.content) if b.type == "text" and b.text.strip()), None)
        for b in resp.content:
            if b.type == "thinking" and b.thinking:
                show("think", b.thinking)
            elif b.type == "text" and b.text.strip():  # 툴을 부르며 한 말은 안내 멘트, 마지막 답은 물음을 떼어 따로
                body, ask = split_ask(b.text) if b is last else (b.text, "")
                show("lead" if calling else "text", body)
                steps.said = True
                if ask:
                    show("ask", ask)
            elif b.type == "fallback":
                show("info", f"{b.from_.model} 가 거절해 {b.to.model} 가 이어서 처리")
        if resp.stop_reason == "refusal":
            show("info", f"모델이 응답을 거절했습니다: {getattr(resp.stop_details, 'category', None)}")
            return
        if resp.stop_reason == "max_tokens":
            show("info", "응답이 길이 제한에 걸려 잘렸습니다. 툴은 실행하지 않았습니다.")
            return
        if resp.stop_reason != "tool_use":
            if not more:
                return
            checks += 1  # 답이 덜 찼는데 끝내려 함: 남은 일을 알려 이어서 하게 한다
            show("info", "남은 확인을 이어서 합니다.")
            ctx["log"]({"unfinished": more})
            messages.append({"role": "user", "content": f"[완료 확인] {more}"})
            continue
        results = []
        for b in resp.content:
            if b.type != "tool_use":
                continue
            show("call", f"{b.name} {json.dumps(b.input, ensure_ascii=False)}")
            steps("tool", {"name": b.name})
            with progress.listen(steps):
                out, is_err = execute(b.name, b.input, ctx)
            show("error" if is_err else "result", out)
            if is_err:
                steps("retry", {})
            elif b.name == "search_hospitals" and (found := json.loads(out).get("hospitals")):
                steps("count", {"n": len(found)})
            for kind, card in cards(b.name, out, ctx) if not is_err else ():  # 이미지 주소는 화면에만 보내고 모델에게는 보내지 않는다
                show(kind, json.dumps(card, ensure_ascii=False))
            if b.name == "record_price_quote" and not is_err:
                show("quote", quotes.progress(json.loads(out)))
            ctx["log"]({"tool": b.name, "input": b.input, "output": json.loads(out), "is_error": is_err})
            results.append({"type": "tool_result", "tool_use_id": b.id, "content": out, "is_error": is_err})
        messages.append({"role": "user", "content": results})  # 병렬 호출 결과는 한 메시지로
    show("info", f"툴 호출이 {MAX_STEPS}번을 넘어 이번 턴을 멈췄습니다.")


# ---------------------------------------------------------------------------- CLI
COLOR = {"think": "\033[90m", "call": "\033[36m", "result": "\033[32m", "error": "\033[31m", "info": "\033[33m", "quote": "\033[33m", "text": "", "lead": "", "ask": "", "step": "\033[90m"}
LABEL = {"think": "💭 판단", "call": "🔧 툴 호출", "result": "   ↳ 결과", "error": "   ↳ 오류", "info": "ℹ️ ", "quote": "💰", "text": "🤖", "lead": "🤖", "ask": "🤖", "step": "   ·"}


def show(kind: str, s: str) -> None:
    if kind in ("details", "hospitals"):  # 화면 카드용
        return
    if kind == "step":
        s = json.loads(s)["text"]
    if kind == "result" and len(s) > 400:
        s = s[:400] + " …"
    print(f"{COLOR[kind]}{LABEL[kind]} {s}\033[0m")


def approve(h: dict, req: dict) -> bool:
    if "task" in req:
        t = req["task"]
        print(f"\033[33m📌 예약을 맡길까요? {t['procedure']} / {' → '.join(x['name'] for x in t['clinics'])}\n   희망 {t['slots']}\n   첫 문자:\n{t['first_text']}\033[0m")
        return input("   맡길까요? (y/N): ").strip().lower() == "y"
    if "sms" in req:
        print(f"\033[33m✉️  {h['name']}({h['phone']})에 보낼 문자{' (' + req['send_at'] + ' 예약)' if req.get('send_at') else ''}:\n{req['sms']}\033[0m")
        return input("   이대로 보낼까요? (y/N): ").strip().lower() == "y"
    slots = ", ".join(f"{s['date']} {s['from']}~{s['to']}" for s in req["slots"])
    print(f"\033[33m📞 AI 전화 요청 승인: {h['name']} / {req['procedure']} {req['purpose']} / 희망 {slots} / 발신 {req.get('dial_at')}\033[0m")
    if req.get("fallback_sms"):
        print(f"\033[33m   받지 않으면 보낼 문자: {req['fallback_sms']}\033[0m")
    return input("   발신 대기열에 넣을까요? (y/N): ").strip().lower() == "y"


def make_ctx(approve) -> tuple[dict, Path]:
    """CLI·웹 공용: MVP DB 준비, 툴 호출 로그 파일, 툴 실행 컨텍스트."""
    load_dotenv(Path.cwd() / ".env")
    path = os.getenv("MVP_DB") or "mysql:"  # mysql:<스키마>, 비우면 MYSQL_DATABASE
    logs = Path("agent_logs")
    logs.mkdir(exist_ok=True)
    log_file = logs / f"{datetime.now():%Y%m%d_%H%M%S}.jsonl"
    model = os.getenv("AGENT_MODEL", "").strip() or DEFAULT_MODEL

    def log(rec: dict) -> None:
        with log_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "model": model, **rec}, ensure_ascii=False) + "\n")

    ctx = {"model": model, "db": path, "today": datetime.now(KST).date(), "patient": SAMPLE_PATIENT, "approve": approve, "log": log,
           "escalations": []}
    return ctx, log_file


def main() -> None:
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
            os.system("")  # Windows 콘솔에서 색상 코드 켜기
        except Exception:
            pass
    ctx, log_file = make_ctx(approve)
    model = ctx["model"]
    client = ctx["client"] = anthropic.Anthropic()  # 툴이 영업시간 조사에도 쓴다
    messages: list = []
    print("=" * 60)
    print(" AI 에이전트 툴 테스트 — 환자(에밀리, 샘플) 역할로 말해 보세요")
    print(f"  모델: {model} / effort: {os.getenv('AGENT_EFFORT', 'medium')}")
    print("  /reset = 대화 초기화,  /quit = 종료")
    print(f"  툴 호출 기록: {log_file}")
    print("=" * 60)
    while True:
        try:
            text = input("\n🙋 ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if text in ("/quit", "/exit"):
            break
        if text == "/reset":
            messages.clear()
            ctx.update(escalations=[])  # 예약은 DB 에 남는다
            undo_sent(ctx)
            print("대화를 초기화했습니다.")
            continue
        if not text:
            continue
        log({"user": text})
        before = len(messages)
        messages.append({"role": "user", "content": user_message(ctx, text)})
        try:
            run_turn(client, messages, ctx, show)
        except anthropic.AuthenticationError:
            sys.exit("Anthropic 인증 실패: `ant auth login` 또는 .env 의 ANTHROPIC_API_KEY 를 확인하세요.")
        except anthropic.APIStatusError as e:
            print(f"API 오류 ({e.status_code}): {e.message}")
            del messages[before:]  # 이번 턴을 통째로 되돌려 다시 말할 수 있게
            undo_sent(ctx)  # 되돌린 메시지에 프로필이 있었을 수 있으니 다음에 다시 보냄
        except anthropic.APIConnectionError:
            print("네트워크 오류. 다시 시도하세요.")
            del messages[before:]
            undo_sent(ctx)


if __name__ == "__main__":
    main()
