"""에이전트 툴 테스트용 샘플 데이터. 실제 가격·의학 정보가 아니다.

- 병원: data/hira_sample10.csv (HIRA 공개 데이터 10곳, 병원명 가명·전화번호 테스트 번호로 교체).
  앞의 2곳은 파트너로 가정하고 샘플 프로필을 붙인다. 나머지는 비파트너. python -m mvp.seed_mysql 로 MySQL 에 넣고, 앱은 DB 에서 읽는다.
  시술 목록·통역 언어는 원본에 없어 샘플로 채운다.
- 시술 카드: 화면·흐름 확인용 문구. 실제 서비스 전 의료 자문 검수와 법무 검토가 필요하다.
"""
import csv
import re
from pathlib import Path

HOSPITAL_CSV = Path(__file__).resolve().parent.parent / "data" / "hira_sample10.csv"

PARTNER_PROFILES = [
    {"procedures": ["리쥬란", "울쎄라", "보톡스"], "interpreter": ["영어", "중국어"],
     "profile": {
         "prices": {"리쥬란": "샘플 가격 30만 원 (1회)", "울쎄라": "샘플 가격 150만 원 (300샷)", "보톡스": "샘플 가격 10만 원 (이마)"},
         "doctors": [{"name": "원장 1 (가명)", "procedures": ["리쥬란", "울쎄라"], "career": "피부과 전문의 (샘플)"},
                     {"name": "원장 2 (가명)", "procedures": ["보톡스"], "career": "피부과 전문의 (샘플)"}],
         "notes": {"리쥬란": "시술 당일 음주·사우나 자제 안내 (샘플)", "울쎄라": "상담 후 시술 여부 결정 (샘플)"},
         "prepare": "여권 지참, 시술 부위 화장 없이 방문 (샘플)",
         "cancel_policy": "방문 24시간 전까지 무료 변경·취소 (샘플)",
         "required_fields": [{"key": "prev_procedures", "label": "최근 6개월 내 받은 시술", "sensitive": False},
                             {"key": "medications", "label": "복용 중인 약", "sensitive": True}],
     }},
    {"procedures": ["리쥬란", "레이저 토닝", "보톡스"], "interpreter": ["영어", "일본어"],
     "profile": {
         "prices": {"리쥬란": "샘플 가격 28만 원 (1회)", "레이저 토닝": "샘플 가격 8만 원 (1회)", "보톡스": "샘플 가격 9만 원 (이마)"},
         "doctors": [{"name": "원장 3 (가명)", "procedures": ["리쥬란", "레이저 토닝", "보톡스"], "career": "피부과 전문의 (샘플)"}],
         "notes": {"레이저 토닝": "시술 후 자외선 차단 필수 (샘플)"},
         "prepare": "여권 지참 (샘플)",
         "cancel_policy": "방문 12시간 전까지 무료 변경·취소 (샘플)",
         "required_fields": [{"key": "skin_concern", "label": "가장 신경 쓰이는 피부 고민", "sensitive": False, "optional": True}],
     }},
]
# 영업시간 (샘플): HIRA 원본에 없어 가정한 값. closed_days 는 월=0 … 일=6
SAMPLE_HOURS = [("10:00", "19:00", "6"), ("10:00", "19:00", "6"), ("09:30", "18:30", "5,6"), ("10:00", "20:00", "6"),
                ("10:00", "18:00", "6"), ("09:00", "18:00", "5,6"), ("10:30", "19:30", "6"), ("09:00", "18:00", "6"),
                ("11:00", "20:00", "6"), ("10:00", "18:00", "5,6")]
NONPARTNER_PROCEDURES = [["보톡스", "울쎄라"], ["리쥬란", "보톡스"], ["리쥬란", "레이저 토닝"]]

# 사용자가 흔히 쓰는 지역 이름 → 행정구. shortcut: 수동 매핑 몇 개뿐, 병원이 늘면 좌표 기반 검색으로 교체
AREA_ALIASES = {"명동": "중구", "을지로": "중구", "홍대": "마포구", "신촌": "서대문구", "이태원": "용산구",
                "한남": "용산구", "잠실": "송파구", "압구정": "강남구", "청담": "강남구", "가로수길": "강남구",
                "강남역": "강남구", "반포": "서초구"}


# 사람들이 부르는 동네 이름 → 주소에 적히는 법정동. 없으면 구·동 이름 그대로 찾는다
AREA_DONGS = {"명동": ("명동", "충무로", "을지로", "남대문로", "소공동"), "홍대": ("서교동", "동교동", "상수동", "합정동", "연남동"),
              "압구정": ("압구정동", "신사동"), "가로수길": ("신사동",), "강남역": ("역삼동", "서초동"), "신촌": ("창천동", "신촌동", "노고산동", "대현동"),
              "이태원": ("이태원동",), "한남": ("한남동",), "잠실": ("잠실동", "신천동"), "반포": ("반포동", "잠원동"), "성수": ("성수동",), "여의도": ("여의도동",)}


def load_hospitals(path: Path = HOSPITAL_CSV) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    hospitals = []
    for i, r in enumerate(rows):
        parens = re.findall(r"\(([^()]*)\)", r["HIRA_주소"])  # 주소 마지막 괄호의 첫 항목 = 법정동
        dong = parens[-1].split(",")[0].strip() if parens else ""
        h = {"id": 301 + i, "name": r["HIRA_병원명"], "partner": i < len(PARTNER_PROFILES),
             "area": f"{r['구']} {dong}".strip(), "address": r["HIRA_주소"],
             "phone": r["HIRA_전화"], "departments": r["진료과목"],
             "lat": float(r["위도"]) if r["위도"] else None, "lng": float(r["경도"]) if r["경도"] else None,
             "hours": dict(zip(("open_time", "close_time", "closed_days"), SAMPLE_HOURS[i % len(SAMPLE_HOURS)]))}
        h.update(PARTNER_PROFILES[i] if h["partner"] else
                 {"procedures": NONPARTNER_PROCEDURES[i % 3], "interpreter": []})
        hospitals.append(h)
    return hospitals


HOSPITALS = load_hospitals()

# 시술 카드 (일반 지식): 설명·회복·주의·출처·검수일. 모두 샘플 문구.
PROCEDURE_CARDS = {
    "리쥬란": {"summary": "피부에 주사로 성분을 넣는 스킨부스터 계열 시술 (샘플 설명)",
              "downtime_days": 3, "min_interval_days": 28,
              "caution": "시술 후 며칠간 주사 자국이나 붓기가 있을 수 있음 (샘플)", "source": "샘플", "reviewed_at": None},
    "울쎄라": {"summary": "초음파 에너지를 이용한 리프팅 계열 시술 (샘플 설명)",
              "downtime_days": 1, "min_interval_days": 180,
              "caution": "시술 중 통증이 있을 수 있어 상담 필요 (샘플)", "source": "샘플", "reviewed_at": None},
    "보톡스": {"summary": "주사로 근육 움직임을 줄이는 시술 (샘플 설명)",
              "downtime_days": 1, "min_interval_days": 90,
              "caution": "시술 직후 해당 부위를 문지르지 않도록 안내 (샘플)", "source": "샘플", "reviewed_at": None},
    "레이저 토닝": {"summary": "레이저로 색소·톤을 관리하는 시술 (샘플 설명)",
                "downtime_days": 0, "min_interval_days": 7,
                "caution": "시술 후 자외선 차단 필요 (샘플)", "source": "샘플", "reviewed_at": None},
}

# 파트너 병원의 예약 가능 시간 (요일 무관 샘플). 실제로는 관리자 페이지에서 등록
PARTNER_SLOTS = ["10:00", "11:00", "14:00", "15:00", "16:00"]

# 테스트용 환자 프로필 (가명·샘플 연락처)
SAMPLE_PATIENT = {"name": "에밀리", "name_en": "Emily", "nationality": "미국", "korean": "거의 못함",
                  "gender": "여성", "age_group": "30대", "phone": "+1-555-0100", "email": "emily.sample@example.com",
                  "stay_area": "서울 강남", "stay_from": "2026-12-20", "stay_to": "2026-12-31"}
