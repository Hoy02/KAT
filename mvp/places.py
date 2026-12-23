"""지도 서비스의 공식 장소 검색 API 로 병원을 한 번 더 대조한다. 키가 있을 때만 쓴다 (화면을 긁지 않는다).

  - 네이버 지역 검색 (NAVER_API_KEY_ID, NAVER_API_KEY): 업체가 등록한 홈페이지 주소를 단서로 준다. 그대로 믿지 않고 우리가 직접 열어 확인한다
  - 카카오 장소 검색 (KAKAO_REST_KEY): 도로명 주소와 전화번호가 공공데이터와 같은지 본다
검색 결과 자체는 저장하지 않고 '같다/다르다'는 판단만 남긴다. 저장·표시 조건은 각 서비스 약관 확인이 필요하다.
"""

import html
import json
import os
import re
import urllib.parse
import urllib.request

from .hours import _plain

NAVER = "https://naverapihub.apigw.ntruss.com/search/v1/local?"
KAKAO = "https://dapi.kakao.com/v2/local/search/keyword.json?"


class PlacesError(Exception):
    pass


def ready() -> dict[str, bool]:
    return {"naver": bool(os.getenv("NAVER_API_KEY_ID") and os.getenv("NAVER_API_KEY")), "kakao": bool(os.getenv("KAKAO_REST_KEY"))}


def _get(url: str, headers: dict) -> dict:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=10) as r:
            return json.loads(r.read())
    except (OSError, ValueError) as e:
        raise PlacesError(f"{type(e).__name__} {getattr(e, 'code', '')}".strip()) from None


def _same(h: dict, name: str, address: str) -> bool:
    """이름과 도로명 주소(건물 번호까지)가 모두 같은 곳만 같은 병원으로 본다."""
    core = lambda s: re.sub(r"(의원|병원)$", "", _plain(re.sub(r"<[^>]+>", "", html.unescape(s))))
    road = re.search(r"([가-힣A-Za-z0-9]+(?:로|길))\s*(\d+(?:-\d+)?)", h["address"])
    a, b = core(h["name"]), core(name)
    return bool(road and a and b and (a in b or b in a) and re.search(re.escape(road[1]) + r"\s*" + re.escape(road[2]) + r"(?![\d-])", address))


def _query(h: dict) -> str:
    return f"{h['name']} {h['area'].split()[-1]}"


def homepage(h: dict) -> str | None:
    """네이버에 등록된 홈페이지 주소 (단서)."""
    if not ready()["naver"]:
        return None
    d = _get(NAVER + urllib.parse.urlencode({"query": _query(h), "display": 5, "format": "json"}),
             {"X-NCP-APIGW-API-KEY-ID": os.environ["NAVER_API_KEY_ID"], "X-NCP-APIGW-API-KEY": os.environ["NAVER_API_KEY"]})
    return next((x["link"] for x in d.get("items") or [] if x.get("link") and _same(h, x.get("title", ""), x.get("roadAddress", ""))), None)


def listing(h: dict) -> dict | None:
    """카카오맵에서 같은 병원을 찾아 전화가 같은지 본다: {phone: 번호, url}. 이름과 주소가 같은 곳이 없으면 None."""
    if not ready()["kakao"]:
        return None
    d = _get(KAKAO + urllib.parse.urlencode({"query": _query(h), "size": 10}), {"Authorization": "KakaoAK " + os.environ["KAKAO_REST_KEY"]})
    return next(({"phone": x.get("phone", ""), "url": x.get("place_url", "")} for x in d.get("documents") or []
                 if _same(h, x.get("place_name", ""), x.get("road_address_name", ""))), None)
