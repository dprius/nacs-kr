"""NACS V2 전국 고속도로 전기차 충전소 정보 — backend.

- 고속도로 본선 휴게소 충전소만 다룬다 (도심·국도·자동차전용도로 제외).
  - 테슬라 슈퍼차저 19곳 (navi-dia.com 실시간 빈자리 API)
  - SK일렉링크 NACS 19곳 (환경부 공공데이터 정리 API: chungjeon.co.kr) — 2027-01-01 기준 추가 NACS 없음
  - SK일렉링크 DC콤보(CCS1) 전용 휴게소 68곳 (V2 추가 · NACS 미지원 · chungjeon.co.kr, 1곳 실시간 미지원)
  - SK시그넷 14곳 (chungjeon.co.kr)
  - 워터(브라이트에너지파트너스) 66곳 (chungjeon.co.kr, 2곳은 실시간 미지원)
  - 채비 22곳 (chungjeon.co.kr)
- /api/load, /api/status : 실시간 상태(충전 중/빈자리/점검) 포함 payload
- /api/vehicle : 내 테슬라 차량 상태(Tessie · /api/load 에는 넣지 않음, 토큰은 브라우저별 UI 연결 또는 TESSIE_TOKEN 환경변수)
- /api/vehicle/path : 오늘(KST) 내 차 주행 경로(구간별 좌표, 90초 캐시 · 토큰 없으면 빈 결과 — /api/load 에는 넣지 않음)
- /api/tile/<z>/<x>/<y>  : 구글 도로 타일 프록시(캐시) → 실패 시 OSM 폴백
- /api/traffic, /api/traffic_tile/<z>/<x>/<y>.png : 한국도로공사 실시간 고속도로 소통정보(원활/서행/정체) 오버레이
- /api/me-location : 단독(standalone) 실행에서는 {"ok": false, "reason": "standalone"} 만 돌려준다 (위치는 브라우저 GPS)

Standalone(Synology NAS Docker / Container Manager) 배포판:
- GET / : 같은 오리진에서 index.html 제공
- 브라우저 식별: X-User(호환) → X-Client-Id → X-Device-Id 헤더 → nacs_client_id 쿠키 순.
  브라우저마다 다른 키로 /data/tessie_users.db 에 Tessie 토큰을 분리 저장한다.
- TESSIE_TOKEN 환경변수는 이 사용자의 연결 토큰이 없는 경우에만 쓰인다.
"""
import concurrent.futures as cf
import json
import os
import secrets
import subprocess
import sys
import math
import time
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, Response, g, jsonify, request, send_from_directory

app = Flask(__name__)
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

try:
    from rest_info import REST_INFO  # rest_info.py (휴게소 편의시설·운영시간·충전 제한, 2027-01-01 공공데이터)
except Exception:
    REST_INFO_PATH = os.path.join(_HERE, "rest_info.json")
    try:
        with open(REST_INFO_PATH, "r", encoding="utf-8") as _rf:
            REST_INFO = json.load(_rf)
    except Exception:
        REST_INFO = {}

DATA_DIR = os.environ.get("DATA_DIR", "/data")
os.makedirs(DATA_DIR, exist_ok=True)
CACHE_PATH = os.path.join(DATA_DIR, "status_cache.json")
TESSIE_CACHE_PATH = os.path.join(DATA_DIR, "tessie_cache.json")
TESSIE_SNAPSHOT_PATH = os.path.join(DATA_DIR, "tessie_status.json")
TESSIE_URL = "https://api.tessie.com/vehicles?only_active=false"
VEHICLE_TTL = 45          # /api/vehicle 캐시(초)
EFF_TTL = 300             # 오늘 전비(/drives 합산) 캐시(초)
EFF_FAIL_TTL = 60         # 전비 조회 실패 시 재시도 간격(초)
ELEVATION_TTL = 1800      # 같은 위치(반경 150m) 고도 캐시 재사용(초)
ELEVATION_API = "https://api.open-meteo.com/v1/elevation"
TESSIE_DRIVES_URL = "https://api.tessie.com/{vin}/drives"
TESSIE_SINCE_CHARGE_URL = "https://api.tessie.com/{vin}/consumption_since_charge"
TESSIE_EFF_PATH = os.path.join(DATA_DIR, "tessie_eff.json")
TESSIE_ELEV_PATH = os.path.join(DATA_DIR, "tessie_elev.json")
TESSIE_PATH_URL = "https://api.tessie.com/{vin}/path"
TESSIE_CHARGES_URL = "https://api.tessie.com/{vin}/charges"
TESSIE_PATH_CACHE_PATH = os.path.join(DATA_DIR, "tessie_path.json")
TESSIE_CHARGES_CACHE_PATH = os.path.join(DATA_DIR, "tessie_charges.json")
PATH_TTL = 45             # 오늘 주행 경로 캐시(초) · 실시간 상태 기록(/states) 기반이라 짧게
CHARGES_TTL = 300         # 오늘 충전(/charges 합산) 캐시(초)
CHARGES_FAIL_TTL = 60     # 충전 조회 실패 시 재시도 간격(초)
PATH_MAX_POINTS = 1200    # 경로 응답 최대 점 수(초과하면 균등 다운샘플)
TILE_DIR = os.path.join(DATA_DIR, "tiles_g")
TILE_DIR_OSM = os.path.join(DATA_DIR, "tiles")

KST = timezone(timedelta(hours=9))
STATUS_TTL = 55          # 이 시간 동안 받아 둔 상태는 그대로 쓴다(초)
UPSTREAM = "https://chungjeon.co.kr/api/stations/{sid}"
TESLA_LIVE_URL = "https://navi-dia.com/api/tesla-superchargers/live"
TILE_URL = "https://mt1.google.com/vt/lyrs=m&hl=ko&x={x}&y={y}&z={z}"
TILE_URL_FALLBACK = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
UA = "PersonalEVChargerMap/1.0 (single user, low volume)"
UA_BROWSER = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
UA_TILE = "PersonalEVChargerMap/1.0 (single user, low volume)"
ALLOWED_STATUS = ("available", "charging", "fault", "unknown")
FETCH_WORKERS = 16
FETCH_DEADLINE = 8.5     # 초 — 전체 조회를 이 안에 끝내고 늦은 것은 이전 값/확인 불가로 둔다

# 고속도로 본선 휴게소 충전소 (2027-01-01 확인 · NACS V2)
# brand: sk=SK일렉링크, skg=SK시그넷, water=워터, chaevi=채비
# plug: nacs=NACS 겸용(기본), ccs=DC콤보(CCS1) 전용 — V2에서 추가한 SK일렉링크 휴게소
# nacs: 실시간 상태를 조회할 NACS 충전기 번호, total: NACS 충전기 수,
# allTotal: 그 충전소의 전체 충전기 수(타 커넥터 포함), live: 실시간 상태 지원 여부,
# tier: water/sk 요금 구분(new=신규 오픈 휴게소, old=기존 휴게소)
STATIONS = [
    {'id': 'ST601529', 'brand': 'sk', 'name': '안성휴게소 (부산)', 'route': '경부고속도로', 'addr': '경기도 안성시 원곡면 경부고속도로 365', 'lat': 37.014366, 'lng': 127.143915, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'new'},
    {'id': 'ST601540', 'brand': 'sk', 'name': '김제휴게소 (새만금)', 'route': '새만금포항고속도로', 'addr': '전북특별자치도 김제시 하정로 93', 'lat': 35.841742, 'lng': 126.903867, 'nacs': ['01', '02', '03', '04', '05', '06', '07'], 'total': 7, 'kw': 350, 'allTotal': 8, 'live': True, 'tier': 'new'},
    {'id': 'ST601541', 'brand': 'sk', 'name': '김제휴게소 (전주)', 'route': '새만금포항고속도로', 'addr': '전북특별자치도 김제시 백산면 하정2길 126', 'lat': 35.839402, 'lng': 126.89652, 'nacs': ['01', '02', '03', '04', '05', '06'], 'total': 6, 'kw': 350, 'allTotal': 7, 'live': True, 'tier': 'new'},
    {'id': 'ST601531', 'brand': 'sk', 'name': '고창고인돌휴게소 (목포)', 'route': '서해안고속도로', 'addr': '전북특별자치도 고창군 신림면 서해안고속도로 81', 'lat': 35.469803, 'lng': 126.674663, 'nacs': ['01', '02', '03', '04', '05', '06', '07', '08'], 'total': 8, 'kw': 350, 'allTotal': 9, 'live': True, 'tier': 'new'},
    {'id': 'ST601533', 'brand': 'sk', 'name': '대천휴게소 (목포)', 'route': '서해안고속도로', 'addr': '충청남도 보령시 주교면 서해안고속도로 199', 'lat': 36.373744, 'lng': 126.555978, 'nacs': ['01', '02', '03', '04', '05'], 'total': 5, 'kw': 350, 'allTotal': 5, 'live': True, 'tier': 'new'},
    {'id': 'ST601534', 'brand': 'sk', 'name': '대천휴게소 (서울)', 'route': '서해안고속도로', 'addr': '충청남도 보령시 주교면 서해안고속도로 200', 'lat': 36.374771, 'lng': 126.557751, 'nacs': ['01', '02', '03', '04', '05', '06', '07'], 'total': 7, 'kw': 350, 'allTotal': 7, 'live': True, 'tier': 'new'},
    {'id': 'ST601536', 'brand': 'sk', 'name': '서천휴게소 (서울)', 'route': '서해안고속도로', 'addr': '충청남도 서천군 비인면 서해안고속도로 168', 'lat': 36.131319, 'lng': 126.628196, 'nacs': ['01', '02', '03', '04', '05', '06'], 'total': 6, 'kw': 350, 'allTotal': 6, 'live': True, 'tier': 'new'},
    {'id': 'ST601843', 'brand': 'sk', 'name': '홍성휴게소 (목포)', 'route': '서해안고속도로', 'addr': '충청남도 홍성군 은하면 서해안고속도로 221', 'lat': 36.553217, 'lng': 126.579828, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'new'},
    {'id': 'ST601527', 'brand': 'sk', 'name': '화성휴게소 (서울)', 'route': '서해안고속도로', 'addr': '경기도 화성시 만세구 팔탄면 서해안고속도로 302', 'lat': 37.142339, 'lng': 126.880962, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'new'},
    {'id': 'ST601844', 'brand': 'sk', 'name': '진안마이산 휴게소 (익산)', 'route': '익산장수고속도로', 'addr': '전북특별자치도 진안군 진안읍 익산장수고속도로 41', 'lat': 35.777797, 'lng': 127.425288, 'nacs': ['01', '02', '03', '04', '05'], 'total': 5, 'kw': 350, 'allTotal': 6, 'live': True, 'tier': 'new'},
    {'id': 'ST601528', 'brand': 'sk', 'name': '서여주휴게소 (양평)', 'route': '중부내륙고속도로', 'addr': '경기도 여주시 세종대왕면 중부내륙고속도로 272', 'lat': 37.279324, 'lng': 127.580326, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'new'},
    {'id': 'ST601532', 'brand': 'sk', 'name': '금산인삼랜드휴게소 (대전)', 'route': '통영대전고속도로', 'addr': '충청남도 금산군 군북면 대암길 34-30', 'lat': 36.153857, 'lng': 127.497872, 'nacs': ['01', '02', '03', '04', '05'], 'total': 5, 'kw': 350, 'allTotal': 6, 'live': True, 'tier': 'new'},
    {'id': 'ST601542', 'brand': 'sk', 'name': '영덕휴게소 (영덕)', 'route': '포항영덕고속도로', 'addr': '경상북도 영덕군 남정면 포항영덕고속도로 22', 'lat': 36.280086, 'lng': 129.364212, 'nacs': ['01', '02', '03', '04', '05', '06', '07'], 'total': 7, 'kw': 350, 'allTotal': 8, 'live': True, 'tier': 'new'},
    {'id': 'ST601543', 'brand': 'sk', 'name': '포항휴게소 (포항)', 'route': '포항영덕고속도로', 'addr': '경상북도 포항시 북구 송라면 포항영덕고속도로 19', 'lat': 36.264057, 'lng': 129.371542, 'nacs': ['01', '02', '03', '04', '05', '06', '07', '08', '09'], 'total': 9, 'kw': 350, 'allTotal': 10, 'live': True, 'tier': 'new'},
    {'id': 'ST601538', 'brand': 'sk', 'name': '이서휴게소 (순천)', 'route': '호남고속도로', 'addr': '전북특별자치도 완주군 이서면 호남고속도로 161-1', 'lat': 35.803204, 'lng': 127.02411, 'nacs': ['01', '02', '03', '04', '05', '06'], 'total': 6, 'kw': 350, 'allTotal': 7, 'live': True, 'tier': 'new'},
    {'id': 'ST601539', 'brand': 'sk', 'name': '이서휴게소 (천안)', 'route': '호남고속도로', 'addr': '전북특별자치도 완주군 이서면 호남고속도로 162', 'lat': 35.801386, 'lng': 127.025429, 'nacs': ['01', '02', '03', '04', '05'], 'total': 5, 'kw': 350, 'allTotal': 6, 'live': True, 'tier': 'new'},
    {'id': 'ST451403', 'brand': 'sk', 'name': '익산미륵사지휴게소 (순천)', 'route': '호남고속도로', 'addr': '전북특별자치도 익산시 여산면 호남고속도로 191', 'lat': 36.048994, 'lng': 127.102582, 'nacs': ['05', '06', '07', '08', '09', '10'], 'total': 6, 'kw': 350, 'allTotal': 11, 'live': True, 'tier': 'new'},
    {'id': 'ST601836', 'brand': 'sk', 'name': '정읍녹두장군 휴게소 (천안)', 'route': '호남고속도로', 'addr': '전북특별자치도 정읍시 북면 하북1길 227-21', 'lat': 35.599934, 'lng': 126.863629, 'nacs': ['01', '02', '03', '04', '05'], 'total': 5, 'kw': 350, 'allTotal': 5, 'live': True, 'tier': 'new'},
    {'id': 'ST601535', 'brand': 'sk', 'name': '벌곡휴게소 (논산)', 'route': '호남고속도로지선', 'addr': '충청남도 논산시 벌곡면 호남지선고속도로 25', 'lat': 36.218365, 'lng': 127.274258, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'new'},
    {'id': 'ST116534', 'brand': 'sk', 'plug': 'ccs', 'name': '서울만남휴게소 (부산)', 'route': '경부고속도로', 'addr': '서울특별시 서초구 양재대로12길 73-71', 'lat': 37.459584, 'lng': 127.042331, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'ST302307', 'brand': 'sk', 'plug': 'ccs', 'name': '신탄진휴게소 (서울)', 'route': '경부고속도로', 'addr': '대전광역시 대덕구 산업단지로 27', 'lat': 36.428491, 'lng': 127.417851, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'ST317115', 'brand': 'sk', 'plug': 'ccs', 'name': '언양휴게소 (서울)', 'route': '경부고속도로', 'addr': '울산광역시 울주군 언양읍 경부고속도로 44', 'lat': 35.598373, 'lng': 129.140927, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST317116', 'brand': 'sk', 'plug': 'ccs', 'name': '울주휴게소 (함양)', 'route': '함양울산고속도로', 'addr': '울산광역시 울주군 삼동면 함양울산고속도로 133', 'lat': 35.511857, 'lng': 129.129729, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'ST317117', 'brand': 'sk', 'plug': 'ccs', 'name': '울주휴게소 (울산)', 'route': '함양울산고속도로', 'addr': '울산광역시 울주군 삼동면 함양울산고속도로 134', 'lat': 35.511551, 'lng': 129.132159, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST411501', 'brand': 'sk', 'plug': 'ccs', 'name': '의정부휴게소', 'route': '세종포천고속도로', 'addr': '경기도 의정부시 구리포천고속도로 19', 'lat': 37.73183, 'lng': 127.115003, 'nacs': ['01', '02', '03', '04', '05', '06', '07', '08', '09', '10', '11', '12'], 'total': 12, 'kw': 350, 'allTotal': 12, 'live': True, 'tier': 'private'},
    {'id': 'ST413601', 'brand': 'sk', 'plug': 'ccs', 'name': '별내휴게소', 'route': '세종포천고속도로', 'addr': '경기도 남양주시 별내면 광전리 267-11', 'lat': 37.691903, 'lng': 127.129855, 'nacs': ['01', '02', '03', '04', '05', '06', '07', '08', '09', '10', '11'], 'total': 11, 'kw': 350, 'allTotal': 11, 'live': True, 'tier': 'private'},
    {'id': 'ST414517', 'brand': 'sk', 'plug': 'ccs', 'name': '서하남 간이 휴게소 (판교)', 'route': '수도권제1순환고속도로', 'addr': '경기도 하남시 수도권제1순환고속도로 19', 'lat': 37.525841, 'lng': 127.193298, 'nacs': ['01', '02'], 'total': 2, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST414634', 'brand': 'sk', 'plug': 'ccs', 'name': '기흥휴게소 (부산)', 'route': '경부고속도로', 'addr': '경기도 용인시 기흥구 공세로 173', 'lat': 37.235732, 'lng': 127.103557, 'nacs': ['01', '02', '03', '04', '05', '06', '07', '08'], 'total': 8, 'kw': 350, 'allTotal': 8, 'live': True, 'tier': 'old'},
    {'id': 'ST415015', 'brand': 'sk', 'plug': 'ccs', 'name': '이천휴게소 (하남)', 'route': '영동고속도로', 'addr': '경기도 이천시 신둔면 서이천로853번길 346-129', 'lat': 37.293897, 'lng': 127.379536, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST416712', 'brand': 'sk', 'plug': 'ccs', 'name': '여주휴게소 (강릉)', 'route': '영동고속도로', 'addr': '경기도 여주시 가남읍 여주남로 722', 'lat': 37.238476, 'lng': 127.571798, 'nacs': ['01', '02', '03', '04', '05', '06'], 'total': 6, 'kw': 350, 'allTotal': 6, 'live': True, 'tier': 'old'},
    {'id': 'ST416713', 'brand': 'sk', 'plug': 'ccs', 'name': '여주휴게소 (인천)', 'route': '영동고속도로', 'addr': '경기도 여주시 가남읍 화평길 116', 'lat': 37.239864, 'lng': 127.570644, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST421317', 'brand': 'sk', 'plug': 'ccs', 'name': '문막휴게소 (인천)', 'route': '영동고속도로', 'addr': '강원특별자치도 원주시 문막읍 개나루길 13', 'lat': 37.297258, 'lng': 127.81697, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST421511', 'brand': 'sk', 'plug': 'ccs', 'name': '옥계휴게소 (속초)', 'route': '동해고속도로', 'addr': '강원특별자치도 강릉시 옥계면 동해고속도로 320', 'lat': 37.616167, 'lng': 129.060114, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST421512', 'brand': 'sk', 'plug': 'ccs', 'name': '대관령 강릉휴게소 (강릉)', 'route': '영동고속도로', 'addr': '강원특별자치도 강릉시 성산면 영동고속도로 232', 'lat': 37.757357, 'lng': 128.806624, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST421513', 'brand': 'sk', 'plug': 'ccs', 'name': '대관령 강릉휴게소 (인천)', 'route': '영동고속도로', 'addr': '강원특별자치도 강릉시 성산면 영동고속도로 231', 'lat': 37.758604, 'lng': 128.80451, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST427203', 'brand': 'sk', 'plug': 'ccs', 'name': '홍천휴게소 (서울)', 'route': '서울양양고속도로', 'addr': '강원특별자치도 홍천군 화촌면 서울양양고속도로 83', 'lat': 37.758989, 'lng': 128.006481, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'ST427204', 'brand': 'sk', 'plug': 'ccs', 'name': '홍천강휴게소 (춘천)', 'route': '중앙고속도로', 'addr': '강원특별자치도 홍천군 북방면 도사곡길 223', 'lat': 37.713293, 'lng': 127.825911, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST427303', 'brand': 'sk', 'plug': 'ccs', 'name': '횡성휴게소 (인천)', 'route': '영동고속도로', 'addr': '강원특별자치도 횡성군 안흥면 영동고속도로 153', 'lat': 37.464945, 'lng': 128.13546, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST428101', 'brand': 'sk', 'plug': 'ccs', 'name': '내린천휴게소 (양양)', 'route': '서울양양고속도로', 'addr': '강원특별자치도 인제군 상남면 서울양양고속도로 117-2', 'lat': 37.90963, 'lng': 128.281475, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST431145', 'brand': 'sk', 'plug': 'ccs', 'name': '청주휴게소 (서울)', 'route': '경부고속도로', 'addr': '충청북도 청주시 흥덕구 옥산면 경부고속도로 318', 'lat': 36.716733, 'lng': 127.347417, 'nacs': ['01', '02', '03', '04', '05'], 'total': 5, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'old'},
    {'id': 'ST431146', 'brand': 'sk', 'plug': 'ccs', 'name': '죽암휴게소 (부산)', 'route': '경부고속도로', 'addr': '충청북도 청주시 서원구 현도면 경부고속도로 289', 'lat': 36.486967, 'lng': 127.429192, 'nacs': ['01', '02', '03', '04', '05'], 'total': 5, 'kw': 350, 'allTotal': 5, 'live': True, 'tier': 'old'},
    {'id': 'ST431147', 'brand': 'sk', 'plug': 'ccs', 'name': '문의청남대휴게소 (청주)', 'route': '당진영덕고속도로', 'addr': '충청북도 청주시 상당구 문의면 당진영덕고속도로 123', 'lat': 36.5442, 'lng': 127.484548, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'ST431148', 'brand': 'sk', 'plug': 'ccs', 'name': '문의청남대휴게소 (영덕)', 'route': '당진영덕고속도로', 'addr': '충청북도 청주시 상당구 문의면 당진영덕고속도로 124', 'lat': 36.543525, 'lng': 127.483036, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'ST431149', 'brand': 'sk', 'plug': 'ccs', 'name': '오창휴게소 (하남)', 'route': '중부고속도로', 'addr': '충청북도 청주시 청원구 오창읍 중부고속도로 20', 'lat': 36.756597, 'lng': 127.4822, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST437604', 'brand': 'sk', 'plug': 'ccs', 'name': '괴산휴게소 (창원)', 'route': '중부내륙고속도로', 'addr': '충청북도 괴산군 장연면 중부내륙고속도로 205', 'lat': 36.831409, 'lng': 127.957866, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST441324', 'brand': 'sk', 'plug': 'ccs', 'name': '망향휴게소 (부산)', 'route': '경부고속도로', 'addr': '충청남도 천안시 서북구 성거읍 돌다리길 23-37', 'lat': 36.85418, 'lng': 127.180427, 'nacs': ['01', '02', '03', '04', '05'], 'total': 5, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'old'},
    {'id': 'ST441325', 'brand': 'sk', 'plug': 'ccs', 'name': '입장휴게소 (서울)', 'route': '경부고속도로', 'addr': '충청남도 천안시 서북구 입장면 연곡길 407', 'lat': 36.943188, 'lng': 127.190174, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'ST441504', 'brand': 'sk', 'plug': 'ccs', 'name': '공주휴게소 (대전)', 'route': '당진영덕고속도로', 'addr': '충청남도 공주시 당진영덕고속도로 72', 'lat': 36.496865, 'lng': 127.166906, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'ST442106', 'brand': 'sk', 'plug': 'ccs', 'name': '서산휴게소 (목포)', 'route': '서해안고속도로', 'addr': '충청남도 서산시 해미면 서해안고속도로 241', 'lat': 36.742905, 'lng': 126.565021, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST442107', 'brand': 'sk', 'plug': 'ccs', 'name': '서산휴게소 (시흥)', 'route': '서해안고속도로', 'addr': '충청남도 서산시 해미면 서해안고속도로 242', 'lat': 36.733949, 'lng': 126.564929, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST447102', 'brand': 'sk', 'plug': 'ccs', 'name': '금산인삼랜드휴게소 (통영)', 'route': '통영대전고속도로', 'addr': '충청남도 금산군 군북면 어필각로 300', 'lat': 36.154568, 'lng': 127.495207, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST447703', 'brand': 'sk', 'plug': 'ccs', 'name': '서천휴게소 (목포)', 'route': '서해안고속도로', 'addr': '충청남도 서천군 비인면 성산리 416-1', 'lat': 36.129554, 'lng': 126.626455, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST448004', 'brand': 'sk', 'plug': 'ccs', 'name': '홍성휴게소 (서울)', 'route': '서해안고속도로', 'addr': '충청남도 홍성군 은하면 서해안고속도로 220', 'lat': 36.551013, 'lng': 126.581285, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST457303', 'brand': 'sk', 'plug': 'ccs', 'name': '덕유산휴게소 (하남)', 'route': '통영대전고속도로', 'addr': '전북특별자치도 무주군 안성면 통영대전고속도로 148', 'lat': 35.81511, 'lng': 127.645005, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'ST457402', 'brand': 'sk', 'plug': 'ccs', 'name': '덕유산휴게소 (통영)', 'route': '통영대전고속도로', 'addr': '전북특별자치도 장수군 계북면 통영대전고속도로 147', 'lat': 35.811823, 'lng': 127.643635, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'ST457502', 'brand': 'sk', 'plug': 'ccs', 'name': '오수휴게소 (순천)', 'route': '순천완주고속도로', 'addr': '전북특별자치도 임실군 오수면 순천완주고속도로 73', 'lat': 35.541008, 'lng': 127.309392, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST457503', 'brand': 'sk', 'plug': 'ccs', 'name': '오수휴게소 (완주)', 'route': '순천완주고속도로', 'addr': '전북특별자치도 임실군 오수면 순천완주고속도로 74', 'lat': 35.540246, 'lng': 127.311615, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST457902', 'brand': 'sk', 'plug': 'ccs', 'name': '고창고인돌휴게소 (시흥)', 'route': '서해안고속도로', 'addr': '전북특별자치도 고창군 고창읍 서해안고속도로 80', 'lat': 35.461231, 'lng': 126.671767, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST461506', 'brand': 'sk', 'plug': 'ccs', 'name': '황전휴게소 (전주)', 'route': '순천완주고속도로', 'addr': '전남광주통합특별시 순천시 황전면 순천완주고속도로 28', 'lat': 35.153227, 'lng': 127.454421, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST461507', 'brand': 'sk', 'plug': 'ccs', 'name': '황전휴게소 (순천)', 'route': '순천완주고속도로', 'addr': '전남광주통합특별시 순천시 황전면 순천완주고속도로 25', 'lat': 35.148838, 'lng': 127.454168, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'ST468601', 'brand': 'sk', 'plug': 'ccs', 'name': '함평나비휴게소 (광주)', 'route': '무안광주고속도로', 'addr': '전남광주통합특별시 함평군 엄다면 무안광주고속도로 12', 'lat': 35.03713, 'lng': 126.509247, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST471319', 'brand': 'sk', 'plug': 'ccs', 'name': '경주휴게소 (부산)', 'route': '경부고속도로', 'addr': '경상북도 경주시 내남면 경부고속도로 59', 'lat': 35.726002, 'lng': 129.194492, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST471927', 'brand': 'sk', 'plug': 'ccs', 'name': '선산휴게소 (양평)', 'route': '중부내륙고속도로', 'addr': '경상북도 구미시 옥성면 중부내륙고속도로 128', 'lat': 36.276516, 'lng': 128.249779, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST472306', 'brand': 'sk', 'plug': 'ccs', 'name': '영천휴게소 (포항)', 'route': '대구포항고속도로', 'addr': '경상북도 영천시 임고면 운주로 777', 'lat': 36.051632, 'lng': 129.041893, 'nacs': ['01', '02'], 'total': 2, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST472307', 'brand': 'sk', 'plug': 'ccs', 'name': '영천휴게소 (대구)', 'route': '대구포항고속도로', 'addr': '경상북도 영천시 임고면 운주로 791', 'lat': 36.052681, 'lng': 129.044977, 'nacs': ['01', '02', '03', '04', '05', '06'], 'total': 6, 'kw': 350, 'allTotal': 6, 'live': True, 'tier': 'old'},
    {'id': 'ST472810', 'brand': 'sk', 'plug': 'ccs', 'name': '문경휴게소 (창원)', 'route': '중부내륙고속도로', 'addr': '경상북도 문경시 중부내륙고속도로 173', 'lat': 36.62051, 'lng': 128.149931, 'nacs': ['01', '02', '03', '04', '05'], 'total': 5, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'old'},
    {'id': 'ST477203', 'brand': 'sk', 'plug': 'ccs', 'name': '군위휴게소 (부산)', 'route': '중앙고속도로', 'addr': '대구광역시 군위군 군위읍 경북대로 4084', 'lat': 36.266554, 'lng': 128.575036, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': False, 'tier': 'old', 'note': 'DC콤보 350kW 1기·200kW 2기 · 실시간 상태 미지원'},
    {'id': 'ST477502', 'brand': 'sk', 'plug': 'ccs', 'name': '청송휴게소 (영덕)', 'route': '당진영덕고속도로', 'addr': '경상북도 청송군 파천면 중평병부길 203-115', 'lat': 36.455528, 'lng': 129.013035, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 350, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST477503', 'brand': 'sk', 'plug': 'ccs', 'name': '청송휴게소 (청주)', 'route': '당진영덕고속도로', 'addr': '경상북도 청송군 파천면 중평병부길 203-92', 'lat': 36.456957, 'lng': 129.012004, 'nacs': ['01', '02'], 'total': 2, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST478401', 'brand': 'sk', 'plug': 'ccs', 'name': '남성주휴게소 (양평)', 'route': '중부내륙고속도로', 'addr': '경상북도 성주군 용암면 중부내륙고속도로 76', 'lat': 35.857302, 'lng': 128.319906, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST478507', 'brand': 'sk', 'plug': 'ccs', 'name': '칠곡휴게소 (서울)', 'route': '경부고속도로', 'addr': '경상북도 칠곡군 왜관읍 경부고속도로 158', 'lat': 36.011328, 'lng': 128.429617, 'nacs': ['01', '02', '03', '04', '05'], 'total': 5, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'old'},
    {'id': 'ST478508', 'brand': 'sk', 'plug': 'ccs', 'name': '동명휴게소 (춘천)', 'route': '중앙고속도로', 'addr': '경상북도 칠곡군 동명면 중앙고속도로 122', 'lat': 36.004254, 'lng': 128.549345, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'ST481713', 'brand': 'sk', 'plug': 'ccs', 'name': '진주휴게소 (부산)', 'route': '남해고속도로', 'addr': '경상남도 진주시 남해고속도로 194', 'lat': 35.159693, 'lng': 128.121986, 'nacs': ['01', '02', '03', '04', '05'], 'total': 5, 'kw': 350, 'allTotal': 5, 'live': True, 'tier': 'old'},
    {'id': 'ST481716', 'brand': 'sk', 'plug': 'ccs', 'name': '진주휴게소(부산) 외부 반려견 공원 주차장', 'route': '남해고속도로', 'addr': '경상남도 진주시 남해고속도로 194', 'lat': 35.159103, 'lng': 128.120542, 'nacs': ['06', '07'], 'total': 2, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'old', 'note': '진주휴게소 부산방향 외부 반려견 공원 주차장'},
    {'id': 'ST482408', 'brand': 'sk', 'plug': 'ccs', 'name': '사천휴게소 (부산)', 'route': '남해고속도로', 'addr': '경상남도 사천시 곤양면 서삼로 619', 'lat': 35.073034, 'lng': 128.010796, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST482409', 'brand': 'sk', 'plug': 'ccs', 'name': '사천휴게소 (순천)', 'route': '남해고속도로', 'addr': '경상남도 사천시 곤양면 묵실길 31-11', 'lat': 35.074906, 'lng': 128.012924, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST482520', 'brand': 'sk', 'plug': 'ccs', 'name': '김해금관가야휴게소 (창원)', 'route': '남해고속도로', 'addr': '경상남도 김해시 대동면 동남로 400', 'lat': 35.270339, 'lng': 129.003914, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST487302', 'brand': 'sk', 'plug': 'ccs', 'name': '함안휴게소 (순천)', 'route': '남해고속도로', 'addr': '경상남도 함안군 군북면 현포로 205-1', 'lat': 35.293983, 'lng': 128.345238, 'nacs': ['01', '02', '03', '04', '05'], 'total': 5, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'old'},
    {'id': 'ST487404', 'brand': 'sk', 'plug': 'ccs', 'name': '영산 휴게소 (창원)', 'route': '남해고속도로', 'addr': '경상남도 창녕군 영산면 장척호수길 56-110', 'lat': 35.429178, 'lng': 128.495348, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'ST488204', 'brand': 'sk', 'plug': 'ccs', 'name': '고성공룡나라휴게소 (통영)', 'route': '통영대전고속도로', 'addr': '경상남도 고성군 대가면 통영대전고속도로 29', 'lat': 35.051974, 'lng': 128.263488, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 350, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'ST488205', 'brand': 'sk', 'plug': 'ccs', 'name': '고성공룡나라휴게소 (대전)', 'route': '통영대전고속도로', 'addr': '경상남도 고성군 대가면 통영대전고속도로 32', 'lat': 35.05601, 'lng': 128.25235, 'nacs': ['01', '02'], 'total': 2, 'kw': 350, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'ST600362', 'brand': 'sk', 'plug': 'ccs', 'name': '송산포도휴게소(평택방향)', 'route': '평택시흥고속도로', 'addr': '경기도 화성시 송산면 평택시흥고속도로 25', 'lat': 37.237254, 'lng': 126.757186, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 200, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST600363', 'brand': 'sk', 'plug': 'ccs', 'name': '송산포도휴게소(시흥방향)', 'route': '평택시흥고속도로', 'addr': '경기도 화성시 송산면 평택시흥고속도로 25', 'lat': 37.236344, 'lng': 126.757084, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 200, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'ST600397', 'brand': 'sk', 'plug': 'ccs', 'name': '낙동강구미휴게소 (상행)', 'route': '상주영천고속도로', 'addr': '경상북도 구미시 도개면 용산리 산29-10', 'lat': 36.34365, 'lng': 128.300945, 'nacs': ['01', '02', '03', '04', '05', '06'], 'total': 6, 'kw': 200, 'allTotal': 6, 'live': True, 'tier': 'old'},
    {'id': 'ST600398', 'brand': 'sk', 'plug': 'ccs', 'name': '낙동강의성휴게소 (하행)', 'route': '상주영천고속도로', 'addr': '경상북도 구미시 도개면 용산리 산21-8', 'lat': 36.344849, 'lng': 128.297078, 'nacs': ['01', '02', '03', '04', '05', '06'], 'total': 6, 'kw': 200, 'allTotal': 6, 'live': True, 'tier': 'old'},
    {'id': 'ST600399', 'brand': 'sk', 'plug': 'ccs', 'name': '삼국유사군위휴게소 (상주)', 'route': '상주영천고속도로', 'addr': '대구광역시 군위군 부계면 치산효령로 989-23', 'lat': 36.079331, 'lng': 128.697308, 'nacs': ['01', '02', '03', '04', '05', '06'], 'total': 6, 'kw': 200, 'allTotal': 6, 'live': True, 'tier': 'old'},
    {'id': 'ST600400', 'brand': 'sk', 'plug': 'ccs', 'name': '군위영천휴게소 (영천)', 'route': '상주영천고속도로', 'addr': '대구광역시 군위군 산성면 치산효령로 865-43', 'lat': 36.070819, 'lng': 128.707776, 'nacs': ['01', '02', '03', '04', '05', '06'], 'total': 6, 'kw': 200, 'allTotal': 6, 'live': True, 'tier': 'old'},
    {'id': 'SGMAC044', 'brand': 'skg', 'name': '망향휴게소(부산)', 'route': '경부고속도로', 'addr': '충청남도 천안시 서북구 성거읍 돌다리길 23-37', 'lat': 36.854312, 'lng': 127.180466, 'nacs': ['03', '04'], 'total': 2, 'kw': 200, 'allTotal': 2, 'live': True, 'note': '회원가 295원 비회원가 295원'},
    {'id': 'SGMAC025', 'brand': 'skg', 'name': '장흥정남진휴게소(목포)', 'route': '남해고속도로', 'addr': '전남광주통합특별시 장흥군 부산면 남해고속도로 41', 'lat': 34.720311, 'lng': 126.930931, 'nacs': ['04'], 'total': 1, 'kw': 200, 'allTotal': 3, 'live': True, 'note': '회원가 295원 비회원가 295원'},
    {'id': 'SGMAC033', 'brand': 'skg', 'name': '함평나비휴게소(광주)', 'route': '무안광주고속도로', 'addr': '전남광주통합특별시 함평군 엄다면 무안광주고속도로 12', 'lat': 35.037635, 'lng': 126.512286, 'nacs': ['07'], 'total': 1, 'kw': 200, 'allTotal': 6, 'live': True, 'note': '회원가 295원 비회원가 295원'},
    {'id': 'SGMAC024', 'brand': 'skg', 'name': '고창고인돌휴게소(서울)', 'route': '서해안고속도로', 'addr': '전북특별자치도 고창군 고창읍 서해안고속도로 80', 'lat': 35.461201, 'lng': 126.67271, 'nacs': ['09'], 'total': 1, 'kw': 200, 'allTotal': 8, 'live': True, 'note': '회원가 295원 비회원가 295원'},
    {'id': 'SGMAC047', 'brand': 'skg', 'name': '서산휴게소(서울)', 'route': '서해안고속도로', 'addr': '충청남도 서산시 해미면 서해안고속도로 242', 'lat': 36.733994, 'lng': 126.567041, 'nacs': ['04'], 'total': 1, 'kw': 200, 'allTotal': 3, 'live': True, 'note': '회원가 295원 비회원가 295원'},
    {'id': 'SGMAC048', 'brand': 'skg', 'name': '서천휴게소(목포)', 'route': '서해안고속도로', 'addr': '충청남도 서천군 비인면 서해안고속도로 169', 'lat': 36.130116, 'lng': 126.625933, 'nacs': ['07'], 'total': 1, 'kw': 200, 'allTotal': 6, 'live': True, 'note': '회원가 295원 비회원가 295원'},
    {'id': 'SGMAC052', 'brand': 'skg', 'name': '홍성휴게소(서울)', 'route': '서해안고속도로', 'addr': '충청남도 홍성군 은하면 서해안고속도로 220', 'lat': 36.55373, 'lng': 126.581783, 'nacs': ['09'], 'total': 1, 'kw': 200, 'allTotal': 8, 'live': True},
    {'id': 'SGMAC018', 'brand': 'skg', 'name': '오수휴게소(순천)', 'route': '순천완주고속도로', 'addr': '전북특별자치도 임실군 오수면 순천완주고속도로 73', 'lat': 35.540296, 'lng': 127.30934, 'nacs': ['09'], 'total': 1, 'kw': 200, 'allTotal': 8, 'live': True, 'note': '회원가 295원 비회원가 295원'},
    {'id': 'SGMAC050', 'brand': 'skg', 'name': '황전휴게소(완주)', 'route': '순천완주고속도로', 'addr': '전남광주통합특별시 순천시 황전면 순천완주고속도로 28', 'lat': 35.153316, 'lng': 127.454644, 'nacs': ['04'], 'total': 1, 'kw': 200, 'allTotal': 3, 'live': True},
    {'id': 'SGMAC035', 'brand': 'skg', 'name': '금산인삼랜드휴게소(통영)', 'route': '통영대전고속도로', 'addr': '충청남도 금산군 군북면 어필각로 300', 'lat': 36.153872, 'lng': 127.495242, 'nacs': ['09'], 'total': 1, 'kw': 200, 'allTotal': 8, 'live': True, 'note': '회원가 295원 비회원가 295원'},
    {'id': 'SGMAC053', 'brand': 'skg', 'name': '밀양영남루휴게소(울산)', 'route': '함양울산고속도로', 'addr': '경상남도 밀양시 무안면 함양울산고속도로 88', 'lat': 35.489813, 'lng': 128.663608, 'nacs': ['09'], 'total': 1, 'kw': 200, 'allTotal': 8, 'live': True},
    {'id': 'SGMAC054', 'brand': 'skg', 'name': '밀양영남루휴게소(함양)', 'route': '함양울산고속도로', 'addr': '경상남도 밀양시 무안면 함양울산고속도로 87-1', 'lat': 35.492041, 'lng': 128.664235, 'nacs': ['09'], 'total': 1, 'kw': 200, 'allTotal': 8, 'live': True},
    {'id': 'SGMAC042', 'brand': 'skg', 'name': '순천휴게소(순천)', 'route': '호남고속도로', 'addr': '전남광주통합특별시 순천시 서면 호남고속도로 3', 'lat': 35.008641, 'lng': 127.445401, 'nacs': ['04'], 'total': 1, 'kw': 200, 'allTotal': 3, 'live': True, 'note': '회원가 295원 비회원가 295원'},
    {'id': 'SGMAC032', 'brand': 'skg', 'name': '주암휴게소(천안)', 'route': '호남고속도로', 'addr': '전남광주통합특별시 순천시 주암면 호남고속도로 24', 'lat': 35.0762, 'lng': 127.265671, 'nacs': ['04'], 'total': 1, 'kw': 200, 'allTotal': 3, 'live': True, 'note': '회원가 295원 비회원가 295원'},
    {'id': 'BE241237', 'brand': 'water', 'name': '경주휴게소 부산방향', 'route': '경부고속도로', 'addr': '경상북도 경주시 내남면 경부고속도로 59', 'lat': 35.724529, 'lng': 129.192708, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'old'},
    {'id': 'BE250818', 'brand': 'water', 'name': '신탄진휴게소 서울방향', 'route': '경부고속도로', 'addr': '대전광역시 대덕구 상서동 373-21', 'lat': 36.425155, 'lng': 127.418394, 'nacs': ['01', '02', '03', '04', '05', '06', '07'], 'total': 7, 'kw': 400, 'allTotal': 7, 'live': True, 'tier': 'new'},
    {'id': 'BE250821', 'brand': 'water', 'name': '죽암휴게소 서울방향', 'route': '경부고속도로', 'addr': '충청북도 청주시 서원구 현도면 선동리 107-2', 'lat': 36.495861, 'lng': 127.430575, 'nacs': ['02', '03', '04', '05'], 'total': 4, 'kw': 400, 'allTotal': 5, 'live': True, 'tier': 'new'},
    {'id': 'BE250823', 'brand': 'water', 'name': '청주휴게소 서울방향', 'route': '경부고속도로', 'addr': '충청북도 청주시 흥덕구 옥산면 장남리 286', 'lat': 36.716173, 'lng': 127.348513, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 400, 'allTotal': 4, 'live': True, 'tier': 'new'},
    {'id': 'BE241236', 'brand': 'water', 'name': '칠곡휴게소 서울방향', 'route': '경부고속도로', 'addr': '경상북도 칠곡군 왜관읍 경부고속도로 158', 'lat': 36.012093, 'lng': 128.430568, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'BE241250', 'brand': 'water', 'name': '현풍휴게소 대구방향', 'route': '광주대구고속도로', 'addr': '대구광역시 달성군 현풍읍 비슬로 741', 'lat': 35.702207, 'lng': 128.437991, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'BE241251', 'brand': 'water', 'name': '현풍휴게소 창원방향', 'route': '광주대구고속도로', 'addr': '대구광역시 달성군 현풍읍 성하길 48', 'lat': 35.70169, 'lng': 128.435728, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'BE241240', 'brand': 'water', 'name': '김해금관가야휴게소 기장방향', 'route': '남해고속도로', 'addr': '경상남도 김해시 대동면 월촌리 773', 'lat': 35.268518, 'lng': 129.00314, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 200, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'BE241241', 'brand': 'water', 'name': '김해금관가야휴게소 창원방향', 'route': '남해고속도로', 'addr': '경상남도 김해시 대동면 동남로 400', 'lat': 35.270341, 'lng': 129.003713, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 200, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'BE241244', 'brand': 'water', 'name': '영산휴게소 창원방향', 'route': '남해고속도로', 'addr': '경상남도 창녕군 영산면 장척호수길 56-110', 'lat': 35.429259, 'lng': 128.495536, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'BE241245', 'brand': 'water', 'name': '장유휴게소 서부산방향', 'route': '남해고속도로', 'addr': '경상남도 김해시 장유로116번길 44-82', 'lat': 35.21138, 'lng': 128.793856, 'nacs': ['01', '02', '03', '04', '05'], 'total': 5, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'old'},
    {'id': 'BE241246', 'brand': 'water', 'name': '진영휴게소 순천방향', 'route': '남해고속도로', 'addr': '경상남도 김해시 진영읍 우동리 318-5', 'lat': 35.279889, 'lng': 128.718224, 'nacs': ['01', '02', '03', '04', '05', '06', '07', '08'], 'total': 8, 'kw': 200, 'allTotal': 8, 'live': True, 'tier': 'old'},
    {'id': 'BE241247', 'brand': 'water', 'name': '진주휴게소 반려견놀이터주차장', 'route': '남해고속도로', 'addr': '경상남도 진주시 남해고속도로 194', 'lat': 35.159084, 'lng': 128.120542, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 200, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'BE241248', 'brand': 'water', 'name': '함안휴게소 부산방향', 'route': '남해고속도로', 'addr': '경상남도 함안군 군북면 현포로 205', 'lat': 35.293782, 'lng': 128.347778, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'old'},
    {'id': 'BE241249', 'brand': 'water', 'name': '함안휴게소 순천방향', 'route': '남해고속도로', 'addr': '경상남도 함안군 군북면 현포로 205-1', 'lat': 35.294895, 'lng': 128.343693, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 7, 'live': True, 'tier': 'old'},
    {'id': 'BE250809', 'brand': 'water', 'name': '속리산휴게소 청주방향', 'route': '당진영덕고속도로', 'addr': '충청북도 보은군 마로면 적암리 182-7', 'lat': 36.446956, 'lng': 127.869147, 'nacs': ['02', '03', '04'], 'total': 3, 'kw': 400, 'allTotal': 4, 'live': True, 'tier': 'new'},
    {'id': 'BE241234', 'brand': 'water', 'name': '의성휴게소 청주방향', 'route': '당진영덕고속도로', 'addr': '경상북도 의성군 안계면 새못안길 45-49', 'lat': 36.410812, 'lng': 128.445044, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'BE250816', 'brand': 'water', 'name': '화서휴게소 영덕방향', 'route': '당진영덕고속도로', 'addr': '경북 상주시 화서면 상용리 396-12', 'lat': 36.444256, 'lng': 127.921805, 'nacs': [], 'total': 2, 'kw': 200, 'allTotal': 4, 'live': False, 'tier': 'new'},
    {'id': 'BE241233', 'brand': 'water', 'name': '영천휴게소 대구방향', 'route': '대구포항고속도로', 'addr': '경상북도 영천시 임고면 운주로 791', 'lat': 36.053159, 'lng': 129.045495, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 8, 'live': True, 'tier': 'old'},
    {'id': 'BE241235', 'brand': 'water', 'name': '청통휴게소 대구방향', 'route': '대구포항고속도로', 'addr': '경상북도 영천시 청통면 청통로 334-42', 'lat': 35.994467, 'lng': 128.86004, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'old'},
    {'id': 'BE250801', 'brand': 'water', 'name': '구정휴게소 삼척방향', 'route': '동해고속도로', 'addr': '강원특별자치도 강릉시 구정면 제비리 888', 'lat': 37.721732, 'lng': 128.851891, 'nacs': ['01', '02', '03', '04', '05', '06'], 'total': 6, 'kw': 400, 'allTotal': 6, 'live': True, 'tier': 'new'},
    {'id': 'BE250802', 'brand': 'water', 'name': '구정휴게소 속초방향', 'route': '동해고속도로', 'addr': '강원특별자치도 강릉시 구정면 제비리 608-1', 'lat': 37.723232, 'lng': 128.853679, 'nacs': ['01', '02', '03', '04', '05', '06', '07', '08', '09', '10'], 'total': 10, 'kw': 400, 'allTotal': 10, 'live': True, 'tier': 'new'},
    {'id': 'BE250803', 'brand': 'water', 'name': '동해휴게소 삼척방향', 'route': '동해고속도로', 'addr': '강원특별자치도 동해시 망상동 산5-1', 'lat': 37.601798, 'lng': 129.073357, 'nacs': ['02', '03', '04', '05'], 'total': 4, 'kw': 400, 'allTotal': 5, 'live': True, 'tier': 'new'},
    {'id': 'BE241214', 'brand': 'water', 'name': '옥계휴게소 속초방향', 'route': '동해고속도로', 'addr': '강원특별자치도 강릉시 옥계면 동해고속도로 320', 'lat': 37.6151, 'lng': 129.060824, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'BE241208', 'brand': 'water', 'name': '내린천휴게소 서울방향', 'route': '서울양양고속도로', 'addr': '강원특별자치도 인제군 상남면 서울양양고속도로 117', 'lat': 37.916499, 'lng': 128.286482, 'nacs': ['01', '02'], 'total': 2, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'old'},
    {'id': 'BE241209', 'brand': 'water', 'name': '내린천휴게소 양양방향', 'route': '서울양양고속도로', 'addr': '강원특별자치도 인제군 상남면 서울양양고속도로 117', 'lat': 37.915306, 'lng': 128.288074, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 8, 'live': True, 'tier': 'old'},
    {'id': 'BE250806', 'brand': 'water', 'name': '춘천휴게소 부산방향', 'route': '서울양양고속도로', 'addr': '강원특별자치도 춘천시 동산면 원창리 213-24', 'lat': 37.812683, 'lng': 127.767001, 'nacs': ['01', '02', '03'], 'total': 3, 'kw': 400, 'allTotal': 3, 'live': True, 'tier': 'new'},
    {'id': 'BE241219', 'brand': 'water', 'name': '홍천휴게소 서울방향', 'route': '서울양양고속도로', 'addr': '강원특별자치도 홍천군 화촌면 서울양양고속도로 83', 'lat': 37.75907, 'lng': 128.005874, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'BE241220', 'brand': 'water', 'name': '홍천휴게소 양양방향', 'route': '서울양양고속도로', 'addr': '강원특별자치도 홍천군 화촌면 서울양양고속도로 84', 'lat': 37.757317, 'lng': 128.004378, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'BE250817', 'brand': 'water', 'name': '서산휴게소 목포방향', 'route': '서해안고속도로', 'addr': '충청남도 서산시 해미면 삼송리 산21-5', 'lat': 36.743721, 'lng': 126.565526, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 400, 'allTotal': 4, 'live': True, 'tier': 'new'},
    {'id': 'BE250819', 'brand': 'water', 'name': '예산휴게소 당진방향', 'route': '서해안고속도로', 'addr': '충청남도 예산군 신양면 서계양리 737', 'lat': 36.618604, 'lng': 126.846996, 'nacs': ['01', '02', '03', '04'], 'total': 4, 'kw': 400, 'allTotal': 4, 'live': True, 'tier': 'new'},
    {'id': 'BE241206', 'brand': 'water', 'name': '강릉대관령휴게소 강릉방향', 'route': '영동고속도로', 'addr': '강원특별자치도 강릉시 성산면 영동고속도로 232', 'lat': 37.757903, 'lng': 128.807099, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 7, 'live': True, 'tier': 'old'},
    {'id': 'BE241207', 'brand': 'water', 'name': '강릉대관령휴게소 인천방향', 'route': '영동고속도로', 'addr': '강원특별자치도 강릉시 성산면 영동고속도로 231', 'lat': 37.759211, 'lng': 128.804689, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 7, 'live': True, 'tier': 'old'},
    {'id': 'BE241210', 'brand': 'water', 'name': '문막휴게소 인천방향', 'route': '영동고속도로', 'addr': '강원특별자치도 원주시 문막읍 개나루길 13', 'lat': 37.297427, 'lng': 127.817321, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 6, 'live': True, 'tier': 'old'},
    {'id': 'BE241212', 'brand': 'water', 'name': '여주휴게소 강릉방향', 'route': '영동고속도로', 'addr': '경기도 여주시 가남읍 여주남로 722', 'lat': 37.238091, 'lng': 127.570288, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'BE241213', 'brand': 'water', 'name': '여주휴게소 인천방향', 'route': '영동고속도로', 'addr': '경기도 여주시 가남읍 화평길 116', 'lat': 37.239391, 'lng': 127.570014, 'nacs': ['01', '02'], 'total': 2, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'BE241215', 'brand': 'water', 'name': '용인휴게소 강릉방향', 'route': '영동고속도로', 'addr': '경기도 용인시 처인구 주북로94번길 30-1', 'lat': 37.246149, 'lng': 127.241161, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 8, 'live': True, 'tier': 'old'},
    {'id': 'BE241216', 'brand': 'water', 'name': '용인휴게소 인천방향', 'route': '영동고속도로', 'addr': '경기도 용인시 처인구 주북로 66-14', 'lat': 37.247882, 'lng': 127.238887, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'BE250805', 'brand': 'water', 'name': '원주휴게소 부산방향', 'route': '영동고속도로', 'addr': '강원특별자치도 원주시 호저면 옥산리 258', 'lat': 37.434599, 'lng': 127.929276, 'nacs': ['02', '03', '04', '05'], 'total': 4, 'kw': 400, 'allTotal': 5, 'live': True, 'tier': 'new'},
    {'id': 'BE241217', 'brand': 'water', 'name': '원주휴게소 춘천방향', 'route': '영동고속도로', 'addr': '강원특별자치도 원주시 호저면 마근거리길 110', 'lat': 37.434588, 'lng': 127.931661, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'old'},
    {'id': 'BE241218', 'brand': 'water', 'name': '평창휴게소 강릉방향', 'route': '영동고속도로', 'addr': '강원특별자치도 평창군 용평면 경강로 2159-58', 'lat': 37.605652, 'lng': 128.452689, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 8, 'live': True, 'tier': 'old'},
    {'id': 'BE241222', 'brand': 'water', 'name': '횡성휴게소 강릉방향', 'route': '영동고속도로', 'addr': '강원특별자치도 횡성군 안흥면 영동고속도로 154-1', 'lat': 37.463333, 'lng': 128.134578, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 6, 'live': True, 'tier': 'old'},
    {'id': 'BE250812', 'brand': 'water', 'name': '음성휴게소 남이방향', 'route': '중부고속도로', 'addr': '충청북도 음성군 삼성면 용성리 산44-2', 'lat': 37.020458, 'lng': 127.481175, 'nacs': ['02', '03', '04', '05', '06', '07'], 'total': 6, 'kw': 400, 'allTotal': 7, 'live': True, 'tier': 'new'},
    {'id': 'BE250813', 'brand': 'water', 'name': '음성휴게소 하남방향', 'route': '중부고속도로', 'addr': '충청북도 음성군 삼성면 양덕리 산98-5', 'lat': 37.021122, 'lng': 127.484124, 'nacs': ['02', '03', '04', '05', '06'], 'total': 5, 'kw': 400, 'allTotal': 6, 'live': True, 'tier': 'new'},
    {'id': 'BE241223', 'brand': 'water', 'name': '괴산휴게소 창원방향', 'route': '중부내륙고속도로', 'addr': '충청북도 괴산군 장연면 중부내륙고속도로 205', 'lat': 36.830954, 'lng': 127.957833, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 8, 'live': True, 'tier': 'old'},
    {'id': 'BE241231', 'brand': 'water', 'name': '남성주참외휴게소 양평방향', 'route': '중부내륙고속도로', 'addr': '경상북도 성주군 용암면 중부내륙고속도로 76', 'lat': 35.85702, 'lng': 128.319978, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'BE241224', 'brand': 'water', 'name': '문경휴게소 양평방향', 'route': '중부내륙고속도로', 'addr': '경상북도 문경시 중부내륙고속도로 174', 'lat': 36.619788, 'lng': 128.152859, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 6, 'live': True, 'tier': 'old'},
    {'id': 'BE241225', 'brand': 'water', 'name': '문경휴게소 창원방향', 'route': '중부내륙고속도로', 'addr': '경상북도 문경시 중부내륙고속도로 173', 'lat': 36.620574, 'lng': 128.149942, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'BE241211', 'brand': 'water', 'name': '서여주휴게소 창원방향', 'route': '중부내륙고속도로', 'addr': '경기도 여주시 세종대왕면 중부내륙고속도로 271', 'lat': 37.278984, 'lng': 127.578354, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'BE241226', 'brand': 'water', 'name': '선산휴게소 양평방향', 'route': '중부내륙고속도로', 'addr': '경상북도 구미시 옥성면 중부내륙고속도로 128', 'lat': 36.277385, 'lng': 128.249247, 'nacs': ['01', '02'], 'total': 2, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'BE241229', 'brand': 'water', 'name': '충주휴게소 양평방향', 'route': '중부내륙고속도로', 'addr': '충청북도 충주시 중앙탑면 중부내륙고속도로 230', 'lat': 37.023456, 'lng': 127.839258, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 7, 'live': True, 'tier': 'old'},
    {'id': 'BE250814', 'brand': 'water', 'name': '충주휴게소 창원방향', 'route': '중부내륙고속도로', 'addr': '충청북도 충주시 중앙탑면 용전리 산48-86', 'lat': 37.023004, 'lng': 127.836538, 'nacs': ['02', '03', '04', '05', '06', '07', '08'], 'total': 7, 'kw': 400, 'allTotal': 8, 'live': True, 'tier': 'new'},
    {'id': 'BE241230', 'brand': 'water', 'name': '군위휴게소 부산방향', 'route': '중앙고속도로', 'addr': '대구 군위군 군위읍 오곡리 413', 'lat': 36.265561, 'lng': 128.575389, 'nacs': [], 'total': 1, 'kw': 200, 'allTotal': 2, 'live': False, 'tier': 'old'},
    {'id': 'BE241232', 'brand': 'water', 'name': '안동휴게소 부산방향', 'route': '중앙고속도로', 'addr': '경상북도 안동시 풍산읍 풍산태사로 1903-27', 'lat': 36.552976, 'lng': 128.642376, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'BE250815', 'brand': 'water', 'name': '치악휴게소 부산방향', 'route': '중앙고속도로', 'addr': '강원특별자치도 원주시 신림면 금창리 342-3', 'lat': 37.25334, 'lng': 128.049466, 'nacs': ['02', '03'], 'total': 2, 'kw': 400, 'allTotal': 3, 'live': True, 'tier': 'new'},
    {'id': 'BE241221', 'brand': 'water', 'name': '홍천강휴게소 춘천방향', 'route': '중앙고속도로', 'addr': '강원특별자치도 홍천군 북방면 도사곡길 223', 'lat': 37.712925, 'lng': 127.827868, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'BE241238', 'brand': 'water', 'name': '고성공룡나라휴게소 대전방향', 'route': '통영대전고속도로', 'addr': '경상남도 고성군 대가면 통영대전고속도로 32', 'lat': 35.055977, 'lng': 128.253486, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 6, 'live': True, 'tier': 'old'},
    {'id': 'BE241239', 'brand': 'water', 'name': '고성공룡나라휴게소 통영방향', 'route': '통영대전고속도로', 'addr': '경상남도 고성군 대가면 통영대전고속도로 29', 'lat': 35.051847, 'lng': 128.263186, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'old'},
    {'id': 'BE241242', 'brand': 'water', 'name': '산청휴게소 대전방향', 'route': '통영대전고속도로', 'addr': '경상남도 산청군 단성면 통영대전고속도로 76', 'lat': 35.334137, 'lng': 127.938722, 'nacs': ['01', '02'], 'total': 2, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'old'},
    {'id': 'BE241243', 'brand': 'water', 'name': '산청휴게소 통영방향', 'route': '통영대전고속도로', 'addr': '경상남도 산청군 단성면 통영대전고속도로 77', 'lat': 35.334439, 'lng': 127.937141, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 4, 'live': True, 'tier': 'old'},
    {'id': 'BE250807', 'brand': 'water', 'name': '금왕휴게소 제천방향', 'route': '평택제천고속도로', 'addr': '충청북도 음성군 금왕읍 용계리 185-20', 'lat': 36.968743, 'lng': 127.590136, 'nacs': ['02', '03', '04', '05', '06', '07'], 'total': 6, 'kw': 400, 'allTotal': 7, 'live': True, 'tier': 'new'},
    {'id': 'BE250808', 'brand': 'water', 'name': '금왕휴게소 평택방향', 'route': '평택제천고속도로', 'addr': '충청북도 음성군 금왕읍 용계리 192', 'lat': 36.970726, 'lng': 127.590096, 'nacs': ['02', '03'], 'total': 2, 'kw': 400, 'allTotal': 3, 'live': True, 'tier': 'new'},
    {'id': 'BE250810', 'brand': 'water', 'name': '안성맞춤휴게소 제천방향', 'route': '평택제천고속도로', 'addr': '경기도 안성시 서운면 신능리 113-3', 'lat': 36.968138, 'lng': 127.275336, 'nacs': ['02', '03', '04', '05', '06', '07', '08'], 'total': 7, 'kw': 400, 'allTotal': 8, 'live': True, 'tier': 'new'},
    {'id': 'BE250811', 'brand': 'water', 'name': '안성맞춤휴게소 평택방향', 'route': '평택제천고속도로', 'addr': '경기도 안성시 서운면 신능리 51-24', 'lat': 36.969781, 'lng': 127.275667, 'nacs': ['02', '03', '04', '05', '06'], 'total': 5, 'kw': 400, 'allTotal': 6, 'live': True, 'tier': 'new'},
    {'id': 'BE241227', 'brand': 'water', 'name': '천등산휴게소 제천방향', 'route': '평택제천고속도로', 'addr': '충청북도 충주시 산척면 평택제천고속도로 106', 'lat': 37.061723, 'lng': 127.939468, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'BE241228', 'brand': 'water', 'name': '천등산휴게소 평택방향', 'route': '평택제천고속도로', 'addr': '충청북도 충주시 산척면 평택제천고속도로 109', 'lat': 37.076468, 'lng': 127.988392, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 3, 'live': True, 'tier': 'old'},
    {'id': 'CV004586', 'brand': 'chaevi', 'name': '경산휴게소(서울방향)', 'route': '경부고속도로', 'addr': '경상북도 경산시 진량읍 대학로 1089', 'lat': 35.878786, 'lng': 128.809552, 'nacs': ['03', '04', '05'], 'total': 3, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004761', 'brand': 'chaevi', 'name': '김천휴게소(부산방향)', 'route': '경부고속도로', 'addr': '경상북도 김천시 농소면 경부고속도로 193', 'lat': 36.129307, 'lng': 128.165647, 'nacs': ['03', '04', '05', '06', '07', '08'], 'total': 6, 'kw': 200, 'allTotal': 8, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004735', 'brand': 'chaevi', 'name': '김천휴게소(서울방향)', 'route': '경부고속도로', 'addr': '경상북도 김천시 농소면 경부고속도로 194', 'lat': 36.130755, 'lng': 128.163209, 'nacs': ['03', '04', '05'], 'total': 3, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004583', 'brand': 'chaevi', 'name': '언양휴게소(서울방향)', 'route': '경부고속도로', 'addr': '울산광역시 울주군 언양읍 경부고속도로 44', 'lat': 35.597228, 'lng': 129.141484, 'nacs': ['03', '04', '05', '06', '07', '08', '09'], 'total': 7, 'kw': 200, 'allTotal': 9, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004577', 'brand': 'chaevi', 'name': '추풍령휴게소(부산방향)', 'route': '경부고속도로', 'addr': '경상북도 김천시 봉산면 경부고속도로 213-1', 'lat': 36.201512, 'lng': 128.000428, 'nacs': ['01', '02', '03', '06'], 'total': 4, 'kw': 200, 'allTotal': 7, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004584', 'brand': 'chaevi', 'name': '칠곡휴게소(부산방향)', 'route': '경부고속도로', 'addr': '경상북도 칠곡군 석적읍 경부고속도로 159', 'lat': 36.020542, 'lng': 128.428466, 'nacs': ['02', '03', '04', '05', '06', '07'], 'total': 6, 'kw': 200, 'allTotal': 9, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004566', 'brand': 'chaevi', 'name': '평사휴게소(부산방향)', 'route': '경부고속도로', 'addr': '경상북도 경산시 진량읍 경부고속도로 105', 'lat': 35.885174, 'lng': 128.865397, 'nacs': ['03', '04', '05'], 'total': 3, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004567', 'brand': 'chaevi', 'name': '거창휴게소(광주방향)', 'route': '광주대구고속도로', 'addr': '경상남도 거창군 가조면 가조가야로 1543-81', 'lat': 35.708378, 'lng': 128.058818, 'nacs': ['02', '03'], 'total': 2, 'kw': 200, 'allTotal': 4, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004561', 'brand': 'chaevi', 'name': '거창휴게소(대구방향)', 'route': '광주대구고속도로', 'addr': '경상남도 거창군 가조면 가조가야로 1523', 'lat': 35.706102, 'lng': 128.057549, 'nacs': ['02', '03'], 'total': 2, 'kw': 200, 'allTotal': 4, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004736', 'brand': 'chaevi', 'name': '논공휴게소(대구방향)', 'route': '광주대구고속도로', 'addr': '대구광역시 달성군 논공읍 삼리리 538-2', 'lat': 35.764367, 'lng': 128.402159, 'nacs': ['01', '02'], 'total': 2, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004572', 'brand': 'chaevi', 'name': '문산휴게소(순천방향)', 'route': '남해고속도로', 'addr': '경상남도 진주시 문산읍 남해고속도로 195', 'lat': 35.172058, 'lng': 128.152699, 'nacs': ['02', '03', '04'], 'total': 3, 'kw': 200, 'allTotal': 4, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004734', 'brand': 'chaevi', 'name': '영천휴게소(포항방향)', 'route': '대구포항고속도로', 'addr': '경상북도 영천시 임고면 운주로 777', 'lat': 36.051982, 'lng': 129.041147, 'nacs': ['03', '04', '05'], 'total': 3, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004581', 'brand': 'chaevi', 'name': '와촌휴게소(포항방향)', 'route': '대구포항고속도로', 'addr': '경상북도 경산시 와촌면 강학리 산71-1', 'lat': 35.951946, 'lng': 128.774463, 'nacs': ['03', '04', '05'], 'total': 3, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004573', 'brand': 'chaevi', 'name': '외동휴게소(부산방향)', 'route': '동해고속도로', 'addr': '경상북도 경주시 외동읍 상석길 58-74', 'lat': 35.672254, 'lng': 129.28538, 'nacs': ['02', '03', '04', '05'], 'total': 4, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004733', 'brand': 'chaevi', 'name': '외동휴게소(포항방향)', 'route': '동해고속도로', 'addr': '경상북도 경주시 외동읍 상석길 58-70', 'lat': 35.673452, 'lng': 129.288366, 'nacs': ['03', '04', '05'], 'total': 3, 'kw': 200, 'allTotal': 6, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004574', 'brand': 'chaevi', 'name': '함평천지휴게소(서울방향)', 'route': '서해안고속도로', 'addr': '전남광주통합특별시 함평군 손불면 서해안고속도로 38', 'lat': 35.131344, 'lng': 126.482048, 'nacs': ['03', '04', '05'], 'total': 3, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004575', 'brand': 'chaevi', 'name': '남성주참외휴게소(창원방향)', 'route': '중부내륙고속도로', 'addr': '경상북도 성주군 선남면 중부내륙고속도로 77', 'lat': 35.86825, 'lng': 128.316795, 'nacs': ['03', '04', '05'], 'total': 3, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004564', 'brand': 'chaevi', 'name': '성주휴게소(양평방향)', 'route': '중부내륙고속도로', 'addr': '경상북도 성주군 초전면 중부내륙고속도로 98', 'lat': 36.007617, 'lng': 128.260959, 'nacs': ['03', '04', '05'], 'total': 3, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004560', 'brand': 'chaevi', 'name': '칠서휴게소(양평방향)', 'route': '중부내륙고속도로', 'addr': '경상남도 함안군 칠서면 계내리 38,1356-4', 'lat': 35.370296, 'lng': 128.497235, 'nacs': ['02', '03', '04', '06'], 'total': 4, 'kw': 200, 'allTotal': 5, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004730', 'brand': 'chaevi', 'name': '함양휴게소(대전방향)', 'route': '통영대전고속도로', 'addr': '경상남도 함양군 지곡면 효산길 23-11', 'lat': 35.551929, 'lng': 127.760084, 'nacs': ['01'], 'total': 1, 'kw': 200, 'allTotal': 2, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004729', 'brand': 'chaevi', 'name': '함양휴게소(통영방향)', 'route': '통영대전고속도로', 'addr': '경상남도 함양군 지곡면 효산길 23-31', 'lat': 35.551988, 'lng': 127.75855, 'nacs': ['01', '02'], 'total': 2, 'kw': 200, 'allTotal': 3, 'live': True, 'tier': 'hwy'},
    {'id': 'CV004741', 'brand': 'chaevi', 'name': '울주휴게소(울산방향)', 'route': '함양울산고속도로', 'addr': '울산광역시 울주군 삼동면 함양울산고속도로 134', 'lat': 35.510191, 'lng': 129.131026, 'nacs': ['01', '02'], 'total': 2, 'kw': 200, 'allTotal': 3, 'live': True, 'tier': 'hwy'},
]

# 고속도로 휴게소 테슬라 슈퍼차저 19곳 127기 (2026-12-29 기준, navi-dia.com 목록·요금 2026-12-18 · 2027-01-02 4곳 20기 추가)
TESLA_STATIONS = [
    {'id': 'TS_9310', 'scId': '9310', 'brand': 'tesla', 'name': '김해 진영복합휴게소 슈퍼차저', 'route': '남해고속도로', 'dir': '부산 방향', 'addr': '경상남도 김해시 진영읍 하계로96번길 94-4', 'lat': 35.277635, 'lng': 128.714933, 'total': 8, 'kw': 250, 'access': '테슬라 전용', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}], 'rateDate': '2026-12-18', 'live': True},
    {'id': 'TS_10826', 'scId': '10826', 'brand': 'tesla', 'name': '공주 이인휴게소 슈퍼차저', 'route': '논산천안고속도로', 'dir': '천안 방향', 'addr': '충청남도 공주시 이인면 논산천안고속도로 32', 'lat': 36.3519, 'lng': 127.0687, 'total': 8, 'kw': 325, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 453.07}], 'rateDate': '2026-12-18', 'live': True},
    {'id': 'TS_10828', 'scId': '10828', 'brand': 'tesla', 'name': '공주 정안알밤휴게소(순천방향) 슈퍼차저', 'route': '논산천안고속도로', 'dir': '순천 방향', 'addr': '충청남도 공주시 정안면 논산천안고속도로 57', 'lat': 36.572, 'lng': 127.1132, 'total': 8, 'kw': 325, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 408}], 'rateDate': '2026-12-18', 'live': True},
    {'id': 'TS_10827', 'scId': '10827', 'brand': 'tesla', 'name': '공주 정안알밤휴게소(천안방향) 슈퍼차저', 'route': '논산천안고속도로', 'dir': '천안 방향', 'addr': '충청남도 공주시 정안면 논산천안고속도로 58', 'lat': 36.5686, 'lng': 127.1143, 'total': 8, 'kw': 325, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 408}], 'rateDate': '2026-12-18', 'live': True},
    {'id': 'TS_10825', 'scId': '10825', 'brand': 'tesla', 'name': '공주 탄천휴게소 슈퍼차저', 'route': '논산천안고속도로', 'dir': '논산 방향', 'addr': '충청남도 공주시 탄천면 논산천안고속도로 27', 'lat': 36.3202, 'lng': 127.071, 'total': 8, 'kw': 325, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 408}], 'rateDate': '2026-12-18', 'live': True},
    {'id': 'TS_10046', 'scId': '10046', 'brand': 'tesla', 'name': '경기 가평 가평휴게소(서울방향) 슈퍼차저', 'route': '서울양양고속도로', 'dir': '서울 방향', 'addr': '경기도 가평군 설악면 미사리로 544', 'lat': 37.700873, 'lng': 127.54346, 'total': 3, 'kw': 250, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 542.4}], 'rateDate': '2026-12-18', 'live': True},
    {'id': 'TS_10045', 'scId': '10045', 'brand': 'tesla', 'name': '경기 가평 가평휴게소(춘천방향) 슈퍼차저', 'route': '서울양양고속도로', 'dir': '춘천 방향', 'addr': '경기도 가평군 설악면 미사리로 540번길 51', 'lat': 37.70267, 'lng': 127.54674, 'total': 3, 'kw': 250, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 417}], 'rateDate': '2026-12-18', 'live': True},
    {'id': 'TS_6058', 'scId': '6058', 'brand': 'tesla', 'name': '당진 행담도 모다아울렛 슈퍼차저', 'route': '서해안고속도로', 'dir': '양방향', 'addr': '충청남도 당진시 서해안고속도로 276', 'lat': 36.940941, 'lng': 126.810914, 'total': 8, 'kw': 250, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 404}], 'rateDate': '2026-12-18', 'live': True},
    {'id': 'TS_10834', 'scId': '10834', 'brand': 'tesla', 'name': '시흥하늘휴게소(일산방향) 슈퍼차저', 'route': '수도권제1순환고속도로', 'dir': '일산 방향', 'addr': '경기도 시흥시 수도권제1순환고속도로 105-1', 'lat': 37.3842, 'lng': 126.8567, 'total': 4, 'kw': 250, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 404}], 'rateDate': '2026-12-18', 'live': True},
    {'id': 'TS_10835', 'scId': '10835', 'brand': 'tesla', 'name': '시흥하늘휴게소(판교방향) 슈퍼차저', 'route': '수도권제1순환고속도로', 'dir': '판교 방향', 'addr': '경기도 시흥시 수도권제1순환고속도로 106', 'lat': 37.3831, 'lng': 126.8541, 'total': 9, 'kw': 250, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 404}], 'rateDate': '2026-12-18', 'live': True},
    {'id': 'TS_12162', 'scId': '12162', 'brand': 'tesla', 'name': '고양시 수원문산고속도로(문산 방향) 슈퍼차저', 'route': '수원문산고속도로', 'dir': '문산 방향', 'addr': '경기도 고양시 덕양구 수원문산고속도로(문산 방향) 52', 'lat': 37.631205, 'lng': 126.851883, 'total': 8, 'kw': 325, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 408}], 'rateDate': '2026-12-18', 'live': True},
    {'id': 'TS_12161', 'scId': '12161', 'brand': 'tesla', 'name': '고양시 수원문산고속도로(서울 방향) 슈퍼차저', 'route': '수원문산고속도로', 'dir': '서울 방향', 'addr': '경기도 고양시 덕양구 수원문산고속도로(서울 방향) 51', 'lat': 37.631721, 'lng': 126.849749, 'total': 8, 'kw': 300, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 408}], 'rateDate': '2026-12-18', 'live': True},
    {'id': 'TS_11528', 'scId': '11528', 'brand': 'tesla', 'name': '이천 덕평자연휴게소(강릉방향) 슈퍼차저', 'route': '영동고속도로', 'dir': '강릉 방향', 'addr': '경기 이천시 덕이로154번길 287', 'lat': 37.242566, 'lng': 127.390255, 'total': 8, 'kw': 500, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 423.75}], 'rateDate': '2026-12-18', 'live': True},
    {'id': 'TS_tesla-450864', 'scId': 'tesla-450864', 'brand': 'tesla', 'name': '이천 덕평자연휴게소(인천방향) 슈퍼차저', 'route': '영동고속도로', 'dir': '인천 방향', 'addr': '경기 이천시 덕이로154번길 287', 'lat': 37.2415, 'lng': 127.391, 'total': 8, 'kw': 500, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 423.75}], 'rateDate': '2026-12-18', 'live': True},
    {'id': 'TS_10830', 'scId': '10830', 'brand': 'tesla', 'name': '평창 평창휴게소(인천방향) 슈퍼차저', 'route': '영동고속도로', 'dir': '인천 방향', 'addr': '강원도 평창군 용평면 탑거리길 63', 'lat': 37.6097, 'lng': 128.4638, 'total': 8, 'kw': 325, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 443.27}], 'rateDate': '2026-12-18', 'live': True},
    {'id': 'TS_tesla-504303', 'scId': 'tesla-504303', 'brand': 'tesla', 'name': '군산 군산휴게소(목포방향) 슈퍼차저', 'route': '서해안고속도로', 'dir': '목포 방향', 'addr': '전북특별자치도 군산시 성산면 서해안고속도로 141', 'lat': 35.98061, 'lng': 126.829394, 'total': 4, 'kw': 500, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 408}], 'rateDate': '2027-01-02', 'live': True},
    {'id': 'TS_tesla-495595', 'scId': 'tesla-495595', 'brand': 'tesla', 'name': '당진 행담도휴게소 슈퍼차저', 'route': '서해안고속도로', 'dir': '양방향', 'addr': '충청남도 당진시 신평면 서해안고속도로 275', 'lat': 36.94547087, 'lng': 126.80628125, 'total': 8, 'kw': 325, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 404}], 'rateDate': '2027-01-02', 'live': True},
    {'id': 'TS_tesla-504552', 'scId': 'tesla-504552', 'brand': 'tesla', 'name': '용인 용인휴게소(인천방향) 슈퍼차저', 'route': '영동고속도로', 'dir': '인천 방향', 'addr': '경기도 용인시 처인구 주북로 66-14', 'lat': 37.24799607, 'lng': 127.23928324, 'total': 4, 'kw': 500, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 427.11}], 'rateDate': '2027-01-02', 'live': True},
    {'id': 'TS_tesla-504206', 'scId': 'tesla-504206', 'brand': 'tesla', 'name': '원주 치악휴게소(부산방향) 슈퍼차저', 'route': '중앙고속도로', 'dir': '부산 방향', 'addr': '강원특별자치도 원주시 신림면 치악로 416', 'lat': 37.25334024, 'lng': 128.04946571, 'total': 4, 'kw': 500, 'access': '타사 개방', 'parking': '무료', 'rates': [{'label': '테슬라', 'won': 339}, {'label': '타사', 'won': 412}], 'rateDate': '2027-01-02', 'live': True},
]


def _norm(state):
    return state if state in ALLOWED_STATUS else "unknown"


def _pull(st):
    """한 충전소의 기기별 상태를 받아 {"items": [[번호, 상태, 갱신시각 HH:MM], ...], "upd": "HH:MM"} 로 돌려준다."""
    r = requests.get(UPSTREAM.format(sid=st["id"]), timeout=6, headers={"User-Agent": UA})
    r.raise_for_status()
    data = r.json()
    by_id = {str(c.get("charger_id")): c for c in (data.get("chargers") or [])}
    out = []
    latest = ""
    for cid in st["nacs"]:
        c = by_id.get(cid) or {}
        upd = str(c.get("status_updated_at") or "")
        if c and upd > latest:
            latest = upd
        out.append([cid, _norm(c.get("current_status")), upd[11:16] if len(upd) >= 16 else ""])
    return st["id"], {"items": out, "upd": latest[11:16] if len(latest) >= 16 else ""}


def _pull_tesla():
    """navi-dia.com 테슬라 슈퍼차저 실시간 빈자리 [free, total] 를 받아온다."""
    headers = {
        "User-Agent": UA_BROWSER,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://navi-dia.com/places/superchargers",
    }
    data = None
    # Cloudflare 가 Python requests TLS 지문을 403으로 막을 때가 있어 curl 우선 시도
    try:
        raw = subprocess.check_output(
            [
                "curl", "-sS", "-f", "-m", "6",
                "-A", headers["User-Agent"],
                "-H", "Accept: " + headers["Accept"],
                "-H", "Referer: " + headers["Referer"],
                TESLA_LIVE_URL,
            ],
            stderr=subprocess.DEVNULL,
            timeout=8,
        )
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        r = requests.get(TESLA_LIVE_URL, timeout=6, headers=headers)
        r.raise_for_status()
        data = r.json()
    sites = data.get("sites") or {}
    raw_upd = str(data.get("updated_at") or "")
    upd_hm = ""
    if raw_upd:
        try:
            dt = datetime.fromisoformat(raw_upd.replace("Z", "+00:00")).astimezone(KST)
            upd_hm = dt.strftime("%H:%M")
        except Exception:
            upd_hm = raw_upd[11:16] if len(raw_upd) >= 16 else ""
    out = {}
    for st in TESLA_STATIONS:
        arr = sites.get(st["scId"])
        if isinstance(arr, (list, tuple)) and len(arr) >= 2 and arr[0] is not None and arr[1]:
            out[st["scId"]] = [int(arr[0]), int(arr[1])]
    return out, upd_hm


def _read_cache():
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _write_cache(obj):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = CACHE_PATH + ".%d.tmp" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, CACHE_PATH)
    except Exception:
        pass


def _payload(ts, status, tesla_status=None, tesla_upd="", partial=0, down=False, tesla_down=False, lite=False):
    tesla_status = tesla_status or {}
    stations = []
    for st in STATIONS:
        raw = status.get(st["id"])
        if isinstance(raw, dict):
            raw_items = raw.get("items") or []
            upd = str(raw.get("upd") or "")
        else:
            raw_items = []
            upd = ""
        by_id = {}
        for it in raw_items:
            if isinstance(it, (list, tuple)) and len(it) >= 2:
                by_id[str(it[0])] = it
        items = []
        live = bool(st.get("live")) and bool(st.get("nacs"))
        if live:
            for cid in st["nacs"]:
                it = by_id.get(cid)
                state = _norm(it[1]) if it else "unknown"
                hm = str(it[2] or "") if it and len(it) >= 3 else ""
                items.append([cid, state, hm])
            ch = sum(1 for _, s, _ in items if s == "charging")
            fr = sum(1 for _, s, _ in items if s == "available")
            ft = sum(1 for _, s, _ in items if s == "fault")
            unk = len(items) - ch - fr - ft
        else:
            ch = fr = ft = 0
            unk = st.get("total", 0)
            upd = ""
        rec = {
            "id": st["id"], "brand": st["brand"], "name": st["name"], "route": st["route"],
            "addr": st["addr"], "lat": st["lat"], "lng": st["lng"],
            "total": st.get("total", len(st.get("nacs") or [])), "kw": st.get("kw", 200),
            "allTotal": st.get("allTotal", len(st.get("nacs") or [])),
            "plug": st.get("plug", "nacs"),
            "live": live,
            "charging": ch, "free": fr, "fault": ft, "unknown": unk,
            "upd": upd, "chargers": items,
        }
        if st.get("tier"):
            rec["tier"] = st["tier"]
        if st.get("note"):
            rec["note"] = st["note"]
        if lite:
            rec.pop("chargers", None)
        stations.append(rec)

    for st in TESLA_STATIONS:
        arr = tesla_status.get(st["scId"])
        if isinstance(arr, (list, tuple)) and len(arr) >= 2 and arr[1]:
            fr = max(0, int(arr[0]))
            tot = int(arr[1])
            ch = max(0, tot - fr)
            unk = 0
        else:
            fr = 0
            tot = st["total"]
            ch = 0
            unk = tot
        stations.append({
            "id": st["id"], "brand": "tesla", "name": st["name"], "route": st["route"], "dir": st["dir"],
            "addr": st["addr"], "lat": st["lat"], "lng": st["lng"], "total": tot, "kw": st["kw"],
            "live": True, "plug": "nacs",
            "charging": ch, "free": fr, "fault": 0, "unknown": unk,
            "upd": tesla_upd, "chargers": [],
            "access": st["access"], "parking": st["parking"], "rates": st["rates"], "rateDate": st["rateDate"],
        })
    out = {
        "ts": int(ts or 0),
        "updated": datetime.fromtimestamp(ts, KST).strftime("%H:%M") if ts else "",
        "tesla_updated": tesla_upd,
        "partial": partial,
        "down": bool(down),
        "tesla_down": bool(tesla_down),
        "stations": stations,
    }
    if lite:
        out["lite"] = True
    return out


LIVE_STATIONS = [st for st in STATIONS if st.get("live") and st.get("nacs")]


def get_payload(force=False, lite=False):
    cache = _read_cache() or {}
    now = time.time()
    ts = float(cache.get("ts") or 0)
    prev = cache.get("status") or {}
    prev_tesla = cache.get("tesla") or {}
    prev_tesla_upd = str(cache.get("tesla_upd") or "")
    have_cache = bool(ts and prev) and all(st["id"] in prev for st in LIVE_STATIONS)

    if not force and have_cache and now - ts < STATUS_TTL:
        return _payload(ts, prev, prev_tesla, prev_tesla_upd, lite=lite)

    fresh = {}
    tesla_fresh = None
    tesla_upd = prev_tesla_upd
    timed_out = False
    ex = cf.ThreadPoolExecutor(max_workers=FETCH_WORKERS)
    try:
        futs = {ex.submit(_pull, st): ("station", st) for st in LIVE_STATIONS}
        t_fut = ex.submit(_pull_tesla)
        all_futs = list(futs.keys()) + [t_fut]
        try:
            for fut in cf.as_completed(all_futs, timeout=FETCH_DEADLINE):
                if fut is t_fut:
                    try:
                        tesla_fresh, tesla_upd_new = fut.result()
                        if tesla_upd_new:
                            tesla_upd = tesla_upd_new
                    except Exception:
                        pass
                    continue
                kind, st = futs[fut]
                try:
                    sid, items = fut.result()
                    fresh[sid] = items
                except Exception:
                    pass
        except cf.TimeoutError:
            timed_out = True
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    missing = [st for st in LIVE_STATIONS if st["id"] not in fresh]
    sk_down = len(missing) == len(LIVE_STATIONS)
    tesla_down = tesla_fresh is None

    if sk_down and tesla_down and have_cache:
        # 모두 실패하면 받아 둔 값 그대로 보여 준다
        return _payload(ts, prev, prev_tesla, prev_tesla_upd, partial=len(LIVE_STATIONS), down=True, tesla_down=True, lite=lite)

    status = dict(prev)
    status.update(fresh)
    for st in missing:
        if st["id"] not in status:
            status[st["id"]] = {"items": [[cid, "unknown", ""] for cid in st["nacs"]], "upd": ""}

    tesla_status = dict(prev_tesla)
    if tesla_fresh is not None:
        tesla_status.update(tesla_fresh)

    if not timed_out or fresh or tesla_fresh is not None:
        _write_cache({"ts": now, "status": status, "tesla": tesla_status, "tesla_upd": tesla_upd})
    return _payload(now, status, tesla_status, tesla_upd, partial=len(missing), down=sk_down, tesla_down=tesla_down, lite=lite)


@app.get("/")
def index():
    """단독 실행: 같은 오리진에서 프런트엔드(index.html)를 제공한다."""
    return send_from_directory(_HERE, "index.html", mimetype="text/html", max_age=0)


@app.get("/favicon.ico")
def favicon():
    return Response(status=204)


# ---------- PWA (홈 화면에 추가 · 앱처럼 설치) ----------
# - /manifest.json : 앱 이름·아이콘·테마 (application/manifest+json, 캐시 금지)
# - /sw.js         : network-first 최소 서비스워커 (실시간 /api/* 는 캐시하지 않음, Cache-Control: no-cache)
# - /icons/<fn>    : PWA 아이콘 PNG (icons/ 폴더만 제공)
ICON_DIR = os.path.join(_HERE, "icons")


@app.get("/manifest.json")
def pwa_manifest():
    resp = send_from_directory(_HERE, "manifest.json", mimetype="application/manifest+json", max_age=0)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/sw.js")
def pwa_service_worker():
    resp = send_from_directory(_HERE, "sw.js", mimetype="application/javascript", max_age=0)
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@app.get("/icons/<filename>")
def pwa_icon(filename):
    """icons/ 폴더의 PNG 아이콘만 제공한다 (경로 이탈은 send_from_directory 가 막는다)."""
    if not filename.lower().endswith(".png"):
        return Response(status=404)
    return send_from_directory(ICON_DIR, filename, mimetype="image/png", max_age=604800)


# ---------- 방문 통계 (개인정보 최소 수집) ----------
# - 원문 IP · 클라이언트 ID 는 저장하지 않는다. 날짜(KST) + 접속 식별자를 SHA-256 해시한 앞 16자리만 남긴다.
# - 해시에 날짜가 들어가므로 날짜가 바뀌면 다른 값이 되어, 하루 안에서만 같은 방문자로 묶인다(날짜 간 추적 불가).
# - visits_daily : (날짜, 방문자해시) 1행 = 그 날의 순 방문자 1명 · hits = 그 방문자의 조회 횟수
# - visits_meta  : total_visitors = 전체(날짜별 순 방문자 합) · total_hits = 전체 조회 횟수
# - /api/visit 이 호출될 때만 센다. (/healthz·/favicon.ico·/api/tile/*·/api/traffic_tile/*·/maps/* 는 세지 않음)
VISITS_DB = os.path.join(DATA_DIR, "visits.db")


def _visits_db():
    con = sqlite3.connect(VISITS_DB, timeout=10, isolation_level=None)
    con.execute("PRAGMA busy_timeout=10000")
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        pass
    con.execute(
        "CREATE TABLE IF NOT EXISTS visits_daily ("
        " day TEXT NOT NULL,"
        " visitor_hash TEXT NOT NULL,"
        " hits INTEGER NOT NULL DEFAULT 1,"
        " first_ts REAL,"
        " last_ts REAL,"
        " PRIMARY KEY (day, visitor_hash)"
        ")"
    )
    con.execute("CREATE TABLE IF NOT EXISTS visits_meta (k TEXT PRIMARY KEY, v INTEGER NOT NULL)")
    # 메타 값이 비어 있으면 visits_daily 로부터 한 번 채운다.
    if con.execute("SELECT COUNT(*) FROM visits_meta WHERE k IN ('total_visitors','total_hits')").fetchone()[0] < 2:
        row = con.execute("SELECT COUNT(*), COALESCE(SUM(hits), 0) FROM visits_daily").fetchone()
        con.execute("INSERT OR IGNORE INTO visits_meta(k, v) VALUES('total_visitors', ?)", (int(row[0] or 0),))
        con.execute("INSERT OR IGNORE INTO visits_meta(k, v) VALUES('total_hits', ?)", (int(row[1] or 0),))
    return con


def _visit_client_ip():
    """Nginx Proxy Manager 같은 역방향 프록시 뒤에서도 실제 접속자 IP 를 얻도록 X-Forwarded-For 첫 값을 쓴다."""
    xff = request.headers.get("X-Forwarded-For") or ""
    if xff:
        first = xff.split(",")[0].strip().strip('"')
        if first:
            return first
    real = (request.headers.get("X-Real-IP") or "").strip()
    if real:
        return real
    return (request.remote_addr or "").strip()


def _visit_identity():
    """브라우저 고정 ID(X-Client-Id)가 있으면 그것을, 없으면 접속 IP 를 쓴다. 저장은 해시로만 한다."""
    cid = (request.headers.get("X-Client-Id") or "").strip()
    if cid:
        return "cid:" + cid[:128]
    ip = _visit_client_ip()
    if ip:
        return "ip:" + ip
    return ""


def _visit_counts(con, day):
    today_row = con.execute(
        "SELECT COUNT(*), COALESCE(SUM(hits), 0) FROM visits_daily WHERE day=?", (day,)
    ).fetchone()
    meta = dict(con.execute("SELECT k, v FROM visits_meta").fetchall())
    return {
        "ok": True,
        "today": int(today_row[0] or 0),
        "total": int(meta.get("total_visitors") or 0),
        "today_hits": int(today_row[1] or 0),
        "total_hits": int(meta.get("total_hits") or 0),
    }


@app.route("/api/visit", methods=["GET", "POST"])
def api_visit():
    """페이지가 열릴 때 한 번 호출하는 방문 통계. 오늘/전체 순 방문자와 조회 횟수를 돌려준다."""
    day = datetime.now(KST).strftime("%Y-%m-%d")
    identity = _visit_identity() if request.method in ("GET", "POST") else ""
    now = time.time()
    con = _visits_db()
    try:
        con.execute("BEGIN IMMEDIATE")
        if identity:
            vhash = hashlib.sha256((day + "|" + identity).encode("utf-8")).hexdigest()[:16]
            ins = con.execute(
                "INSERT OR IGNORE INTO visits_daily(day, visitor_hash, hits, first_ts, last_ts) VALUES(?,?,1,?,?)",
                (day, vhash, now, now),
            )
            if ins.rowcount == 1:
                con.execute("UPDATE visits_meta SET v = v + 1 WHERE k = 'total_visitors'")
            else:
                con.execute(
                    "UPDATE visits_daily SET hits = hits + 1, last_ts = ? WHERE day = ? AND visitor_hash = ?",
                    (now, day, vhash),
                )
            con.execute("UPDATE visits_meta SET v = v + 1 WHERE k = 'total_hits'")
        con.execute("COMMIT")
        out = _visit_counts(con, day)
    except Exception:
        try:
            con.execute("ROLLBACK")
        except Exception:
            pass
        out = {"ok": False, "today": 0, "total": 0, "today_hits": 0, "total_hits": 0}
    finally:
        con.close()
    resp = jsonify(out)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/api/restinfo")
def api_restinfo():
    """휴게소 상세 시트용 편의시설·운영시간·충전 제한 안내(rest_info.json). 역 id 로 조회."""
    sid = (request.args.get("id") or "").strip()
    if not sid:
        return jsonify({"ok": False, "reason": "no_id"}), 400
    return jsonify({"ok": True, "id": sid, "info": REST_INFO.get(sid)})


@app.get("/api/load")
def api_load():
    # 첫 화면용 초기 응답은 64KB 제한에 맞춰 기기별 chargers 배열을 뺀 lite로; 페이지가 곧 /api/status 로 전체를 받는다
    return jsonify(get_payload(force=False, lite=True))


@app.get("/api/status")
def api_status():
    force = request.args.get("force") == "1"
    return jsonify(get_payload(force=force))


def _kst_iso(ms=None):
    try:
        if ms:
            dt = datetime.fromtimestamp(float(ms) / 1000.0, KST)
        else:
            dt = datetime.now(KST)
        return dt.isoformat(timespec="seconds")
    except Exception:
        return ""


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _write_json(path, obj):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = path + ".%d.tmp" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


VEHICLE_FIELDS = ("name", "car_type", "vin_last4", "state", "battery_level", "charge_limit_soc",
                  "charging_state", "charger_power", "minutes_to_full_charge", "range_km", "lat", "lon", "updated_at",
                  "speed_kmh", "shift_state", "driving", "elevation_m",
                  "today_eff_km_per_kwh", "today_eff_distance_km", "today_eff_energy_kwh", "today_eff_battery_pct", "today_eff_source",
                  "today_charge_kwh", "today_charge_cost", "today_charge_count", "today_charge_cost_known")


def _dist_m(lat1, lon1, lat2, lon2):
    import math
    r = 6371000.0
    p1 = math.radians(lat1); p2 = math.radians(lat2)
    dp = p2 - p1; dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _elevation_for(lat, lon):
    """좌표의 해발 고도(m). Open-Meteo Elevation API(무료) — 실패 시 None.
    계산 결과만 DATA_DIR/tessie_elev.json 에 저장한다(미니앱은 요청마다 새로 시작하므로 파일 캐시)."""
    try:
        import math
        la = float(lat); lo = float(lon)
        if not (math.isfinite(la) and math.isfinite(lo)):
            return None
    except Exception:
        return None
    cache = _read_json(TESSIE_ELEV_PATH) or {}
    try:
        if cache.get("elevation_m") is not None and cache.get("lat") is not None and cache.get("lon") is not None:
            d = _dist_m(la, lo, float(cache.get("lat")), float(cache.get("lon")))
            if d < 150 and time.time() - float(cache.get("ts") or 0) < ELEVATION_TTL:
                return cache.get("elevation_m")
    except Exception:
        pass
    try:
        r = requests.get(ELEVATION_API, params={"latitude": "%.5f" % la, "longitude": "%.5f" % lo}, timeout=2.5)
        r.raise_for_status()
        j = r.json()
        arr = j.get("elevation") if isinstance(j, dict) else None
        el = arr[0] if isinstance(arr, list) and arr else None
        if el is None:
            return None
        el = int(round(float(el)))
        _write_json(TESSIE_ELEV_PATH, {"lat": la, "lon": lo, "elevation_m": el, "ts": time.time()})
        return el
    except Exception:
        return None


def _kst_day_bounds():
    now = datetime.now(KST)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp()), int(now.timestamp()), start.strftime("%Y-%m-%d")


def _today_efficiency(token, vin):
    """오늘(KST) 종료된 주행들의 odometer_distance 합 / energy_used 합 (km/kWh).
    오늘 기록이 없으면 최근 충전 이후(consumption_since_charge)로 보조 계산.
    계산한 숫자(km/kWh·거리·에너지·출처)만 DATA_DIR/tessie_eff.json 에 캐시한다(VIN 전체·토큰·원문 응답 저장 안 함)."""
    if not token or not vin:
        return None
    try:
        key = hashlib.sha256(vin.encode("utf-8")).hexdigest()[:16]
    except Exception:
        return None
    day_start, now_ts, day = _kst_day_bounds()
    nowt = time.time()
    cache = _read_json(TESSIE_EFF_PATH) or {}
    entries = cache.get("entries") if isinstance(cache.get("entries"), dict) else {}
    ent = entries.get(key)
    if isinstance(ent, dict) and ent.get("date") == day:
        try:
            if nowt - float(ent.get("ts") or 0) < float(ent.get("ttl") or EFF_TTL):
                _cr = ent.get("result")
                if isinstance(_cr, dict) and "today_eff_battery_pct" in _cr:
                    return _cr
        except Exception:
            pass
    res = {"today_eff_km_per_kwh": None, "today_eff_distance_km": None,
           "today_eff_energy_kwh": None, "today_eff_battery_pct": None, "today_eff_source": None}
    hdr = {"Authorization": "Bearer " + token, "Accept": "application/json"}
    dist = 0.0; energy = 0.0; bat_pct = 0; bat_got = False; got = False
    try:
        r = requests.get(TESSIE_DRIVES_URL.format(vin=vin), headers=hdr, timeout=3.5,
                         params={"from": day_start, "to": now_ts, "distance_format": "km",
                                 "timezone": "Asia/Seoul", "limit": 50})
        if r.ok:
            j = r.json()
            results = j.get("results") if isinstance(j, dict) else None
            if isinstance(results, list):
                for d in results:
                    if not isinstance(d, dict):
                        continue
                    try:
                        dd = float(d.get("odometer_distance")); ee = float(d.get("energy_used"))
                    except Exception:
                        continue
                    if dd > 0 and ee > 0:
                        dist += dd; energy += ee; got = True
                        try:
                            _sb = d.get("starting_battery"); _eb = d.get("ending_battery")
                            if _sb is not None and _eb is not None:
                                _bp = float(_sb) - float(_eb)
                                if _bp > 0:
                                    bat_pct += _bp; bat_got = True
                        except Exception:
                            pass
    except Exception:
        pass
    if got and energy > 0:
        res.update({"today_eff_km_per_kwh": round(dist / energy, 1),
                    "today_eff_distance_km": round(dist, 1),
                    "today_eff_energy_kwh": round(energy, 1),
                    "today_eff_battery_pct": int(round(bat_pct)) if bat_got else None,
                    "today_eff_source": "drives"})
    else:
        try:
            r = requests.get(TESSIE_SINCE_CHARGE_URL.format(vin=vin), headers=hdr, timeout=3)
            if r.ok:
                j = r.json()
                dd = float(j.get("distance_driven")); ee = float(j.get("energy_used"))
                if dd > 0 and ee > 0:
                    _bp = j.get("battery_percent_used")
                    try:
                        _bp_int = int(round(float(_bp))) if _bp is not None and float(_bp) > 0 else None
                    except Exception:
                        _bp_int = None
                    res.update({"today_eff_km_per_kwh": round(dd / ee, 1),
                                "today_eff_distance_km": round(dd, 1),
                                "today_eff_energy_kwh": round(ee, 1),
                                "today_eff_battery_pct": _bp_int,
                                "today_eff_source": "since_charge"})
        except Exception:
            pass
    ttl = EFF_TTL if res.get("today_eff_source") else EFF_FAIL_TTL
    try:
        new_entries = dict(entries)
        new_entries[key] = {"date": day, "ts": nowt, "ttl": ttl, "result": res}
        if len(new_entries) > 20:
            new_entries = dict(sorted(new_entries.items(), key=lambda kv: float((kv[1] or {}).get("ts") or 0))[-20:])
        _write_json(TESSIE_EFF_PATH, {"entries": new_entries})
    except Exception:
        pass
    return res


def _has_eff(out):
    p = out.get("primary") if isinstance(out, dict) else None
    return isinstance(p, dict) and ("today_eff_source" in p) and ("today_eff_battery_pct" in p)


def _tessie_primary_vin(token):
    """Tessie 차량 목록에서 기본 차량 VIN 을 찾는다(서버 내부 전용 · 응답·로그에 남기지 않음)."""
    try:
        r = requests.get(TESSIE_URL, timeout=6, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
        r.raise_for_status()
        j = r.json()
        results = j.get("results") if isinstance(j, dict) else None
        if not isinstance(results, list):
            return None
        fallback = None
        for v in results:
            if not isinstance(v, dict):
                continue
            ls = v.get("last_state") if isinstance(v.get("last_state"), dict) else {}
            cs = ls.get("charge_state") if isinstance(ls.get("charge_state"), dict) else {}
            ds = ls.get("drive_state") if isinstance(ls.get("drive_state"), dict) else {}
            vin = str(v.get("vin") or ls.get("vin") or "").strip()
            if not vin:
                continue
            has_state = (cs.get("battery_level") is not None) or (ds.get("latitude") is not None and ds.get("longitude") is not None)
            if has_state:
                return vin
            if fallback is None:
                fallback = vin
        return fallback
    except Exception:
        return None


def _parse_path_point(p):
    """Tessie /path 좌표 1점 → [lat, lng](소수 6자리). 'lat,lon' 문자열 · [lat,lon] · {latitude,longitude} 모두 처리."""
    try:
        if isinstance(p, str):
            parts = p.split(",")
            if len(parts) < 2:
                return None
            la = float(parts[0]); lo = float(parts[1])
        elif isinstance(p, (list, tuple)) and len(p) >= 2:
            la = float(p[0]); lo = float(p[1])
        elif isinstance(p, dict):
            la = p.get("latitude", p.get("lat"))
            lo = p.get("longitude", p.get("lng", p.get("lon")))
            if la is None or lo is None:
                return None
            la = float(la); lo = float(lo)
        else:
            return None
    except Exception:
        return None
    import math
    if not (math.isfinite(la) and math.isfinite(lo)):
        return None
    if la < -90 or la > 90 or lo < -180 or lo > 180:
        return None
    return [round(la, 6), round(lo, 6)]


def _path_km(a, b):
    """두 [lat,lng] 점 사이 대략 거리(km)."""
    _la = math.radians((a[0] + b[0]) / 2.0)
    _dx = math.radians(b[1] - a[1]) * math.cos(_la)
    _dy = math.radians(b[0] - a[0])
    return 6371.0 * math.sqrt(_dx * _dx + _dy * _dy)


def _pack_path_segs(segs):
    """구간 목록에서 노이즈(50m 미만) 제거 · 1200점 초과 시 균등 다운샘플."""
    segs = [s for s in segs if len(s) >= 2 and sum(_path_km(a, b) for a, b in zip(s, s[1:])) >= 0.05]
    total = sum(len(s) for s in segs)
    if total > PATH_MAX_POINTS:
        step = int(math.ceil(total / float(PATH_MAX_POINTS)))
        out = []
        for s in segs:
            if len(s) <= 2:
                out.append(s)
                continue
            keep = [s[0]]
            for i in range(step, len(s) - 1, step):
                keep.append(s[i])
            keep.append(s[-1])
            out.append(keep)
        segs = out
    return [{"points": s} for s in segs]


def _today_states_path(token, vin, day_start, now_ts):
    """Tessie /states(30초 간격 실시간 위치 기록)로 오늘 경로 구성. /path 는 진행 중 구간이 30분가량 늦어
    현재 위치까지 이어지지 않으므로 실시간 상태 기록을 우선 사용한다. 실패 시 None."""
    if not token or not vin:
        return None
    try:
        r = requests.get("https://api.tessie.com/{vin}/states".format(vin=vin),
                         headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
                         timeout=8,
                         params={"from": day_start, "to": now_ts, "interval": 30,
                                 "timezone": "Asia/Seoul", "condense": "true"})
        if not r.ok:
            return None
        j = r.json()
        res = j.get("results") if isinstance(j, dict) else None
        if not isinstance(res, dict):
            return None
        ts = res.get("timestamps") or []
        las = res.get("latitudes") or []
        lngs = res.get("longitudes") or []
        n = min(len(ts), len(las), len(lngs))
        if n < 2:
            return None
        segs = []
        cur = []
        last_t = None
        for i in range(n):
            la, ln = las[i], lngs[i]
            if la is None or ln is None:
                continue
            try:
                la = float(la); ln = float(ln); t = float(ts[i])
            except Exception:
                continue
            if not (-90 <= la <= 90 and -180 <= ln <= 180):
                continue
            pt = [round(la, 6), round(ln, 6)]
            if cur:
                d = _path_km(cur[-1], pt)
                # 주차 중 미세 흔들림(8m 미만)은 버린다
                if d < 0.008:
                    last_t = t
                    continue
                # 5분 넘게 멈춰 있었다면 다른 주행 구간으로 나눈다
                if last_t is not None and t - last_t > 300:
                    if len(cur) >= 2:
                        segs.append(cur)
                    cur = [pt]
                    last_t = t
                    continue
            cur.append(pt)
            last_t = t
        if len(cur) >= 2:
            segs.append(cur)
        return _pack_path_segs(segs)
    except Exception:
        return None


def _today_path_fetch(token, vin, day_start, now_ts):
    """Tessie /path 오늘(KST) 주행 경로 → 구간별 {"points": [[lat,lng],...]} 목록. 실패 시 None.
    먼저 실시간 상태 기록(/states)으로 현재 위치까지 잇는 경로를 만들고, 비면 /path 로 폴백한다."""
    if not token or not vin:
        return None
    _st = _today_states_path(token, vin, day_start, now_ts)
    if _st:
        return _st
    try:
        r = requests.get(TESSIE_PATH_URL.format(vin=vin),
                         headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
                         timeout=6,
                         params={"from": day_start, "to": now_ts, "separate": "true",
                                 "simplify": "true", "details": "false"})
        if not r.ok:
            return None
        j = r.json()
        results = j.get("results") if isinstance(j, dict) else None
        if not isinstance(results, list):
            return None
        segs = []
        for seg in results:
            raw_pts = seg if isinstance(seg, list) else [seg]
            pts = []
            for p in raw_pts:
                ll = _parse_path_point(p)
                if ll and (not pts or pts[-1] != ll):
                    pts.append(ll)
            if len(pts) >= 2:
                # 주차 중 미세 이동(수십 m)은 궤적 노이즈로 보고 제외한다
                _d = 0.0
                for _a, _b in zip(pts, pts[1:]):
                    _la = math.radians((_a[0] + _b[0]) / 2.0)
                    _dx = math.radians(_b[1] - _a[1]) * math.cos(_la)
                    _dy = math.radians(_b[0] - _a[0])
                    _d += 6371.0 * (math.sqrt(_dx * _dx + _dy * _dy))
                if _d >= 0.05:
                    segs.append(pts)
        total = sum(len(s) for s in segs)
        if total > PATH_MAX_POINTS:
            import math
            step = int(math.ceil(total / float(PATH_MAX_POINTS)))
            out = []
            for s in segs:
                if len(s) <= 2:
                    out.append(s)
                    continue
                keep = [s[0]]
                for i in range(step, len(s) - 1, step):
                    keep.append(s[i])
                keep.append(s[-1])
                out.append(keep)
            segs = out
        return [{"points": s} for s in segs]
    except Exception:
        return None


def _today_charges(token, vin):
    """오늘(KST) 충전 기록 합계(건수·kWh·요금). 숫자만 DATA_DIR/tessie_charges.json 에 5분 캐시(원문·VIN·토큰 저장 안 함)."""
    if not token or not vin:
        return None
    try:
        key = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    except Exception:
        return None
    day_start, now_ts, day = _kst_day_bounds()
    nowt = time.time()
    cache = _read_json(TESSIE_CHARGES_CACHE_PATH) or {}
    entries = cache.get("entries") if (cache.get("date") == day and isinstance(cache.get("entries"), dict)) else {}
    ent = entries.get(key)
    if isinstance(ent, dict) and ent.get("date") == day:
        try:
            if nowt - float(ent.get("ts") or 0) < float(ent.get("ttl") or CHARGES_TTL):
                return ent.get("result")
        except Exception:
            pass
    hdr = {"Authorization": "Bearer " + token, "Accept": "application/json"}
    res = None
    ttl = CHARGES_FAIL_TTL
    try:
        r = requests.get(TESSIE_CHARGES_URL.format(vin=vin), headers=hdr, timeout=4,
                         params={"from": day_start, "to": now_ts, "timezone": "Asia/Seoul", "limit": 50})
        if r.ok:
            j = r.json()
            results = j.get("results") if isinstance(j, dict) else None
            if isinstance(results, list):
                cnt = 0; kwh = 0.0; cost_sum = 0.0; cost_known = False
                for c in results:
                    if not isinstance(c, dict):
                        continue
                    cnt += 1
                    try:
                        ea = float(c.get("energy_added"))
                        if ea > 0:
                            kwh += ea
                    except Exception:
                        pass
                    co = c.get("cost")
                    if co is not None:
                        try:
                            co = float(co)
                            if co > 0:
                                cost_sum += co
                                cost_known = True
                        except Exception:
                            pass
                res = {
                    "today_charge_count": cnt,
                    "today_charge_kwh": round(kwh, 1) if cnt else 0.0,
                    "today_charge_cost": int(round(cost_sum)) if cost_known else None,
                    "today_charge_cost_known": bool(cost_known),
                }
                ttl = CHARGES_TTL
    except Exception:
        res = None
    if res is None:
        if isinstance(ent, dict) and ent.get("date") == day and ent.get("result"):
            return ent.get("result")
        return None
    try:
        new_entries = dict(entries)
        new_entries[key] = {"date": day, "ts": nowt, "ttl": ttl, "result": res}
        if len(new_entries) > 20:
            new_entries = dict(sorted(new_entries.items(), key=lambda kv: float((kv[1] or {}).get("ts") or 0))[-20:])
        _write_json(TESSIE_CHARGES_CACHE_PATH, {"date": day, "entries": new_entries})
    except Exception:
        pass
    return res


def _vehicle_record(v):
    ls = v.get("last_state") if isinstance(v.get("last_state"), dict) else {}
    vs = ls.get("vehicle_state") if isinstance(ls.get("vehicle_state"), dict) else {}
    vc = ls.get("vehicle_config") if isinstance(ls.get("vehicle_config"), dict) else {}
    cs = ls.get("charge_state") if isinstance(ls.get("charge_state"), dict) else {}
    ds = ls.get("drive_state") if isinstance(ls.get("drive_state"), dict) else {}
    name = ls.get("display_name") or vs.get("vehicle_name") or v.get("plate") or ("…" + str(v.get("vin") or "")[-4:])
    car_type = vc.get("model") or vc.get("car_type") or ""
    bat = cs.get("battery_level")
    brange = cs.get("battery_range")
    try:
        range_km = int(round(float(brange) * 1.60934)) if brange is not None else None
    except Exception:
        range_km = None
    lat = ds.get("latitude")
    lon = ds.get("longitude")
    ts_ms = ds.get("timestamp") or cs.get("timestamp") or vs.get("timestamp")
    has_state = (bat is not None) or (lat is not None and lon is not None)
    # 주행 정보 — Tessie(Tesla Fleet API) drive_state.speed 는 mph 단위(차량 표시 단위와 무관) → km/h 환산
    speed_kmh = None
    try:
        if ds.get("speed") is not None:
            speed_kmh = int(round(float(ds.get("speed")) * 1.60934))
    except Exception:
        speed_kmh = None
    shift_state = ds.get("shift_state")
    shift_state = str(shift_state).upper() if shift_state is not None else None
    driving = bool((shift_state in ("D", "R", "N")) or (speed_kmh is not None and speed_kmh > 0))
    elevation_m = _elevation_for(lat, lon) if (driving and lat is not None and lon is not None) else None
    return {
        "name": name,
        "car_type": car_type,
        "vin_last4": str(v.get("vin") or ls.get("vin") or "")[-4:],
        "state": ls.get("state"),
        "battery_level": bat,
        "charge_limit_soc": cs.get("charge_limit_soc"),
        "charging_state": cs.get("charging_state"),
        "charger_power": cs.get("charger_power"),
        "minutes_to_full_charge": cs.get("minutes_to_full_charge"),
        "range_km": range_km,
        "lat": lat,
        "lon": lon,
        "updated_at": _kst_iso(ts_ms),
        "has_state": bool(has_state),
        "speed_kmh": speed_kmh,
        "shift_state": shift_state,
        "driving": driving,
        "elevation_m": elevation_m,
    }


def _snap_record(v):
    """토큰 없는 상태 스냅샷(tessie_status.json)의 차량 1대를 같은 모양으로 정리한다."""
    if not isinstance(v, dict):
        return None
    rec = {k: v.get(k) for k in VEHICLE_FIELDS}
    bat = rec.get("battery_level")
    lat, lon = rec.get("lat"), rec.get("lon")
    rec["has_state"] = bool(v.get("has_state")) or (bat is not None) or (lat is not None and lon is not None)
    sh = str(rec.get("shift_state") or "").upper()
    try:
        sp = float(rec.get("speed_kmh")) if rec.get("speed_kmh") is not None else None
    except Exception:
        sp = None
    rec["driving"] = bool(sh in ("D", "R", "N") or (sp is not None and sp > 0)) if rec.get("driving") is None else bool(rec.get("driving"))
    if rec.get("elevation_m") is None and rec["driving"] and lat is not None and lon is not None:
        rec["elevation_m"] = _elevation_for(lat, lon)
    return rec


def _snapshot_payload():
    """TESSIE_TOKEN 이 없을 때만 읽는 순수 차량 상태 JSON. 없으면 None."""
    raw = _read_json(TESSIE_SNAPSHOT_PATH)
    if not raw:
        return None
    items = None
    if isinstance(raw.get("vehicles"), list):
        items = raw.get("vehicles")
    elif isinstance(raw.get("results"), list):
        items = raw.get("results")
    elif isinstance(raw.get("primary"), dict):
        items = [raw.get("primary")]
    elif any(k in raw for k in ("battery_level", "charging_state", "vin_last4", "name")):
        items = [raw]
    if not items:
        return None
    recs = [r for r in (_snap_record(x) for x in items) if r]
    if not recs:
        return None
    with_state = [x for x in recs if x.get("has_state")]
    others = [x for x in recs if not x.get("has_state")]
    ordered = with_state + others
    return {
        "ok": True, "primary": ordered[0] if ordered else None, "vehicles": ordered,
        "source": "snapshot", "fetched_at": str(raw.get("fetched_at") or (ordered[0].get("updated_at") or "")),
    }


def _fetch_vehicles(token, want_eff=False):
    r = requests.get(TESSIE_URL, timeout=7, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    r.raise_for_status()
    data = r.json()
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        results = []
    recs = []
    for v in results:
        if not isinstance(v, dict):
            continue
        rec = _vehicle_record(v)
        ls = v.get("last_state") if isinstance(v.get("last_state"), dict) else {}
        rec["_vin"] = v.get("vin") or ls.get("vin") or ""
        recs.append(rec)
    with_state = [x for x in recs if x.get("has_state")]
    others = [x for x in recs if not x.get("has_state")]
    ordered = with_state + others
    primary = ordered[0] if ordered else None
    if primary is not None:
        vin = str(primary.get("_vin") or "")
        # 오늘 전비: 주행·주차 중 항상 조회(5분 캐시, 충전 중 제외 — 단 want_eff=1이면 포함)
        if want_eff or primary.get("driving") or primary.get("charging_state") != "Charging":
            eff = _today_efficiency(token, vin)
            if eff:
                primary.update(eff)
        # 오늘 충전 요약(주차·충전 중 카드용, 5분 캐시). 주행 중 화면은 이 값을 쓰지 않는다
        try:
            ch = _today_charges(token, vin)
        except Exception:
            ch = None
        if ch:
            primary.update(ch)
    for x in ordered:
        x.pop("_vin", None)
    return {"ok": True, "primary": primary, "vehicles": ordered, "fetched_at": _kst_iso()}


import hashlib
import sqlite3

TESSIE_USERS_DB = os.path.join(DATA_DIR, "tessie_users.db")


def _tessie_db():
    con = sqlite3.connect(TESSIE_USERS_DB, timeout=5)
    con.execute(
        "CREATE TABLE IF NOT EXISTS users ("
        " user_key TEXT PRIMARY KEY,"
        " token TEXT NOT NULL,"
        " cache_json TEXT,"
        " cache_ts REAL DEFAULT 0"
        ")"
    )
    con.commit()
    return con


CLIENT_COOKIE = "nacs_client_id"


def _client_id():
    """브라우저(사용자)마다 다른 식별자. 헤더 우선, 없으면 쿠키, 그래도 없으면 새로 발급한다."""
    for h in ("X-User", "X-Client-Id", "X-Device-Id"):
        uid = (request.headers.get(h) or "").strip()
        if uid:
            return uid[:200]
    uid = (request.cookies.get(CLIENT_COOKIE) or "").strip()
    if uid:
        return uid[:200]
    uid = secrets.token_hex(16)
    g.nacs_set_client_cookie = uid
    return uid


@app.after_request
def _persist_client_cookie(resp):
    uid = getattr(g, "nacs_set_client_cookie", None)
    if uid:
        resp.set_cookie(CLIENT_COOKIE, uid, max_age=60 * 60 * 24 * 730,
                        httponly=True, samesite="Lax", path="/")
    return resp


def _user_key():
    uid = _client_id()
    if not uid:
        return None
    return hashlib.sha256(uid.encode("utf-8")).hexdigest()


def _get_user_row(ukey):
    con = _tessie_db()
    try:
        cur = con.execute("SELECT token, cache_json, cache_ts FROM users WHERE user_key=?", (ukey,))
        return cur.fetchone()
    finally:
        con.close()


def _save_user_token(ukey, token, data, ts):
    con = _tessie_db()
    try:
        con.execute(
            "INSERT INTO users(user_key, token, cache_json, cache_ts) VALUES(?,?,?,?) "
            "ON CONFLICT(user_key) DO UPDATE SET token=excluded.token, cache_json=excluded.cache_json, cache_ts=excluded.cache_ts",
            (ukey, token, json.dumps(data, ensure_ascii=False), float(ts)),
        )
        con.commit()
    finally:
        con.close()


def _update_user_cache(ukey, data, ts):
    con = _tessie_db()
    try:
        con.execute(
            "UPDATE users SET cache_json=?, cache_ts=? WHERE user_key=?",
            (json.dumps(data, ensure_ascii=False), float(ts), ukey),
        )
        con.commit()
    finally:
        con.close()


def _delete_user_token(ukey):
    con = _tessie_db()
    try:
        con.execute("DELETE FROM users WHERE user_key=?", (ukey,))
        con.commit()
    finally:
        con.close()


@app.get("/api/vehicle")
def api_vehicle():
    ukey = _user_key()
    # 단독 실행에는 X-User-Role 헤더가 없으므로 owner 로 간주한다(브라우저별 연결 토큰이 항상 먼저).
    role = (request.headers.get("X-User-Role") or "").strip() or "owner"
    if not ukey:
        return jsonify({"ok": False, "reason": "forbidden"}), 403

    now = time.time()
    want_eff = (request.args.get("eff") or "1") != "0"
    # 1) 이 사용자(X-User)가 직접 등록한 Tessie 토큰 우선 (본인/초대 사용자 모두 각자 분리)
    row = _get_user_row(ukey)
    if row and row[0]:
        tok, cjson, cts = row[0], row[1], float(row[2] or 0)
        if cjson and now - cts < VEHICLE_TTL:
            try:
                out = json.loads(cjson)
                out["source"] = "user_token"
                if not (want_eff and not _has_eff(out)):
                    return jsonify(out)
            except Exception:
                pass
        try:
            data = _fetch_vehicles(tok, want_eff)
            data["source"] = "user_token"
            _update_user_cache(ukey, data, now)
            return jsonify(data)
        except Exception:
            if cjson:
                try:
                    out = json.loads(cjson)
                    out["source"] = "user_token"
                    out["stale"] = True
                    return jsonify(out)
                except Exception:
                    pass
            return jsonify({"ok": False, "reason": "fetch_error", "can_connect": True})

    # 2) 초대받은 사용자(member)는 owner의 볼트/스냅샷을 절대 보지 못함
    if role != "owner":
        return jsonify({"ok": False, "reason": "no_token", "can_connect": True})

    # 3) owner 전용 볼트 환경변수 / 스냅샷 폴백
    cache = _read_json(TESSIE_CACHE_PATH)
    token = (os.environ.get("TESSIE_TOKEN") or "").strip()
    if cache and cache.get("ok") and now - float(cache.get("ts") or 0) < VEHICLE_TTL:
        out = dict(cache.get("data") or {})
        out["can_connect"] = True
        if not (want_eff and token and not _has_eff(out)):
            return jsonify(out)
    if not token:
        snap = _snapshot_payload()
        if snap:
            snap["can_connect"] = True
            return jsonify(snap)
        return jsonify({"ok": False, "reason": "no_token", "can_connect": True})
    try:
        data = _fetch_vehicles(token, want_eff)
        data["can_connect"] = True
    except Exception:
        snap = _snapshot_payload()
        if snap:
            snap["can_connect"] = True
            return jsonify(snap)
        return jsonify({"ok": False, "reason": "fetch_error", "can_connect": True})
    _write_json(TESSIE_CACHE_PATH, {"ts": now, "ok": True, "data": data})
    return jsonify(data)


@app.get("/api/vehicle/path")
def api_vehicle_path():
    """오늘(KST 00:00~현재) 내 차 주행 경로(구간별 좌표). 그 사용자의 토큰으로만 조회하고 토큰이 없으면 빈 결과.
    응답: {ok, date, segments:[{points:[[lat,lng],...]}], count, fetched_at} · 90초 서버 캐시 · 날짜 바뀌면 무효."""
    ukey = _user_key()
    # 단독 실행에는 X-User-Role 헤더가 없으므로 owner 로 간주한다(브라우저별 연결 토큰이 항상 먼저).
    role = (request.headers.get("X-User-Role") or "").strip() or "owner"
    if not ukey:
        return jsonify({"ok": False, "reason": "forbidden", "segments": [], "count": 0}), 403
    token = None
    # 1) 이 사용자(X-User)가 직접 등록한 Tessie 토큰 우선 (본인/초대 사용자 모두 각자 분리)
    row = _get_user_row(ukey)
    if row and row[0]:
        token = row[0]
    # 2) 초대받은 사용자(member)는 owner의 볼트 토큰을 절대 쓰지 못함
    elif role == "owner":
        token = (os.environ.get("TESSIE_TOKEN") or "").strip() or None
    if not token:
        return jsonify({"ok": False, "reason": "no_token", "segments": [], "count": 0})
    try:
        key = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    except Exception:
        return jsonify({"ok": False, "reason": "no_token", "segments": [], "count": 0})
    day_start, now_ts, day = _kst_day_bounds()
    nowt = time.time()
    cache = _read_json(TESSIE_PATH_CACHE_PATH) or {}
    entries = cache.get("entries") if (cache.get("date") == day and isinstance(cache.get("entries"), dict)) else {}
    ent = entries.get(key)
    if isinstance(ent, dict) and ent.get("date") == day:
        try:
            if nowt - float(ent.get("ts") or 0) < PATH_TTL:
                out = dict(ent.get("result") or {})
                out["ok"] = True
                out["cached"] = True
                return jsonify(out)
        except Exception:
            pass
    vin = _tessie_primary_vin(token)
    segs = _today_path_fetch(token, vin, day_start, now_ts) if vin else None
    if segs is None:
        # 실패: 같은 날 이전 캐시가 있으면 그대로 보여 주고, 없으면 조용히 빈 결과
        if isinstance(ent, dict) and ent.get("date") == day and isinstance(ent.get("result"), dict):
            out = dict(ent.get("result") or {})
            out["ok"] = True
            out["stale"] = True
            return jsonify(out)
        return jsonify({"ok": False, "reason": "fetch_error", "segments": [], "count": 0})
    result = {"date": day, "segments": segs, "count": sum(len(s.get("points") or []) for s in segs), "fetched_at": _kst_iso()}
    try:
        new_entries = dict(entries)
        new_entries[key] = {"date": day, "ts": nowt, "result": result}
        if len(new_entries) > 20:
            new_entries = dict(sorted(new_entries.items(), key=lambda kv: float((kv[1] or {}).get("ts") or 0))[-20:])
        _write_json(TESSIE_PATH_CACHE_PATH, {"date": day, "entries": new_entries})
    except Exception:
        pass
    out = dict(result)
    out["ok"] = True
    return jsonify(out)


@app.post("/api/vehicle/connect")
def api_vehicle_connect():
    ukey = _user_key()
    if not ukey:
        return jsonify({"ok": False, "reason": "forbidden"}), 403
    body = request.get_json(silent=True) or {}
    token = str(body.get("token") or "").strip()
    if len(token) < 16 or len(token) > 256:
        return jsonify({"ok": False, "reason": "invalid_token", "message": "올바른 Tessie 액세스 토큰을 입력해 주세요."}), 400
    try:
        data = _fetch_vehicles(token, True)
    except Exception:
        return jsonify({"ok": False, "reason": "auth_failed", "message": "토큰 인증에 실패했어요. Tessie에서 발급받은 토큰인지 확인해 주세요."}), 400
    data["source"] = "user_token"
    data["can_connect"] = True
    _save_user_token(ukey, token, data, time.time())
    return jsonify(data)


@app.post("/api/vehicle/disconnect")
def api_vehicle_disconnect():
    ukey = _user_key()
    if not ukey:
        return jsonify({"ok": False, "reason": "forbidden"}), 403
    _delete_user_token(ukey)
    return jsonify({"ok": True, "can_connect": True})


@app.get("/api/me-location")
def api_me_location():
    """단독(standalone) 실행: Pickle 앱의 device CLI 가 없으므로 항상 standalone 을 돌려준다.
    위치는 브라우저 GPS(navigator.geolocation, HTTPS 보안 컨텍스트 필요)로만 받는다."""
    return jsonify({"ok": False, "reason": "standalone"})


@app.get("/api/traffic")
def api_traffic():
    """한국도로공사 실시간 고속도로 소통정보 상태(필요하면 캐시 갱신)."""
    import highway_traffic as ht
    live = ht.get_live(DATA_DIR)
    if not live:
        return jsonify({"ok": False, "reason": "unavailable"}), 503
    age = max(0, int(time.time() - float(live.get("ts") or 0)))
    return jsonify({
        "ok": True,
        "source": "한국도로공사 실시간 소통 데이터 (data.ex.co.kr)",
        "updated": live.get("updated") or "",
        "ts": int(live.get("ts") or 0),
        "age": age,
        "counts": live.get("n") or [],
    })


@app.get("/api/traffic_tile/<int:z>/<int:x>/<int:y>.png")
def api_traffic_tile(z, x, y):
    """실시간 소통 등급을 그린 256px 투명 PNG 타일 (구글/OSM 타일과 같은 격자)."""
    if z < 4 or z > 17:
        return Response(status=404)
    n = 1 << z
    if x < 0 or y < 0 or x >= n or y >= n:
        return Response(status=404)
    import highway_traffic as ht
    live = ht.get_live(DATA_DIR)
    if not live:
        return Response(status=503)
    d_param = (request.args.get("d") or "").strip().upper()
    direction = d_param if d_param in ("E", "S") else None
    try:
        png = ht.render_tile(z, x, y, live, direction=direction)
    except Exception:
        return Response(status=500)
    return Response(png, mimetype="image/png", headers={"Cache-Control": "private, max-age=60"})


@app.get("/api/tile/<int:z>/<int:x>/<int:y>")
def api_tile(z, x, y):
    if z < 4 or z > 17:
        return Response(status=404)
    n = 1 << z
    if x < 0 or y < 0 or x >= n or y >= n:
        return Response(status=404)
    folder = os.path.join(TILE_DIR, str(z), str(x))
    path = os.path.join(folder, "%d.png" % y)
    if os.path.exists(path):
        try:
            with open(path, "rb") as f:
                data = f.read()
            if data[:4] == b"\x89PNG":
                return Response(data, mimetype="image/png", headers={"Cache-Control": "public, max-age=604800"})
        except Exception:
            pass
    try:
        r = requests.get(TILE_URL.format(z=z, x=x, y=y), timeout=7, headers={"User-Agent": UA_BROWSER})
        if r.status_code == 200 and r.content[:4] == b"\x89PNG":
            try:
                os.makedirs(folder, exist_ok=True)
                tmp = path + ".%d.tmp" % os.getpid()
                with open(tmp, "wb") as f:
                    f.write(r.content)
                os.replace(tmp, path)
            except Exception:
                pass
            return Response(r.content, mimetype="image/png", headers={"Cache-Control": "public, max-age=604800"})
    except Exception:
        pass
    # 구글 타일이 막히거나 실패하면 기존 OSM 타일로 자동 대체
    osm_folder = os.path.join(TILE_DIR_OSM, str(z), str(x))
    osm_path = os.path.join(osm_folder, "%d.png" % y)
    if os.path.exists(osm_path):
        try:
            with open(osm_path, "rb") as f:
                data = f.read()
            if data[:4] == b"\x89PNG":
                return Response(data, mimetype="image/png", headers={"Cache-Control": "public, max-age=86400"})
        except Exception:
            pass
    try:
        r = requests.get(TILE_URL_FALLBACK.format(z=z, x=x, y=y), timeout=7, headers={"User-Agent": UA_TILE})
        if r.status_code == 200 and r.content[:4] == b"\x89PNG":
            try:
                os.makedirs(osm_folder, exist_ok=True)
                tmp = osm_path + ".%d.tmp" % os.getpid()
                with open(tmp, "wb") as f:
                    f.write(r.content)
                os.replace(tmp, osm_path)
            except Exception:
                pass
            return Response(r.content, mimetype="image/png", headers={"Cache-Control": "public, max-age=86400"})
    except Exception:
        pass
    return Response(status=404)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
