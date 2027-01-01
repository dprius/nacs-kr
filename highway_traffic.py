"""한국도로공사 실시간 고속도로 소통정보 → 지도 오버레이 타일.

- 실시간 등급: 공공데이터포털 '한국도로공사_실시간 소통 데이터'
  https://data.ex.co.kr/openapi/odtraffic/trafficAmountByRealtime?key=test&type=json
  (공개 데모키 'test' 로 가입 없이 호출, VDS별 speed/grade 1 원활 · 2 서행 · 3 정체 · 0 정보없음)
- 도로 형상(정적): 도로공사 ROAD PLUS 실시간 소통 상세의 구간 좌표 → traffic_geo.py 내장
- 렌더: 256x256 투명 PNG 타일(웹 메르카토르, 구글/OSM 타일과 동일 격자)을 2배수로 그려 축소
"""
import io
import json
import math
import os
import time

import requests

EX_TRAFFIC_URL = "https://data.ex.co.kr/openapi/odtraffic/trafficAmountByRealtime"
EX_TRAFFIC_KEY = "test"      # 공공데이터포털 공개 데모키 (2027-01-01 동작 확인)
UA = "PersonalEVChargerMap/1.0 (single user, low volume)"
TTL = 120                    # 캐시 신선도(초)
MAX_STALE = 1800             # 새로 받지 못해도 이 안의 캐시는 사용(초)
UPSTREAM_TIMEOUT = 8
GAP_KM = 6.0                 # 이보다 먼 좌표 사이는 도로가 끊긴 것으로 보고 선을 잇지 않는다
COLORS = {
    1: (34, 197, 94, 235),   # 원활  초록
    2: (245, 158, 11, 235),  # 서행  주황
    3: (239, 68, 68, 235),   # 정체  빨강
}

_GEO = None


def _dist_km(a, b, c, d):
    r = 6371.0
    p1 = math.radians(a)
    p2 = math.radians(c)
    dp = p2 - p1
    dl = math.radians(d - b)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(h)))


def _geo():
    global _GEO
    if _GEO is not None:
        return _GEO
    import traffic_geo
    raw = traffic_geo.load()
    V = raw["v"]
    C = raw["c"]
    polys = []
    for p in raw["p"]:
        pts = []
        prev_ll = None
        for v in p["q"]:
            lat = v[0] / 1e5
            lng = v[1] / 1e5
            brk = False
            if prev_ll is not None:
                if _dist_km(prev_ll[0], prev_ll[1], lat, lng) > GAP_KM:
                    brk = True
            prev_ll = (lat, lng)
            wx = (lng + 180.0) / 360.0
            s = math.sin(math.radians(lat))
            s = max(-0.999999, min(0.999999, s))
            wy = 0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)
            pts.append((wx, wy, V[v[2]], C[v[3]], brk))
        if len(pts) >= 2:
            polys.append((str(p.get("d") or ""), pts))
    _GEO = {"polys": polys, "rn": raw.get("rn") or {}}
    return _GEO


# ---------- 실시간 소통 캐시 (DATA_DIR/traffic_live.json) ----------
def _read_live(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            j = json.load(f)
        if isinstance(j, dict) and isinstance(j.get("v"), dict) and j.get("ts"):
            return j
    except Exception:
        pass
    return None


def _parse_ex(payload):
    rows = payload.get("list") or []
    v = {}
    cz = {}
    counts = [0, 0, 0, 0]
    updated = ""
    for r in rows:
        g = str(r.get("grade") or "").strip()
        if g not in ("1", "2", "3"):
            continue
        gi = int(g)
        vds = str(r.get("vdsId") or "").strip()
        if vds:
            v[vds] = gi
        cid = str(r.get("conzoneId") or "").strip()
        if cid and gi > cz.get(cid, 0):
            cz[cid] = gi
        counts[gi] += 1
        if not updated:
            d = str(r.get("stdDate") or "").strip()
            h = str(r.get("stdHour") or "").strip()
            if len(d) == 8 and len(h) == 4:
                updated = "%s-%s-%s %s:%s" % (d[0:4], d[4:6], d[6:8], h[0:2], h[2:4])
    if not v:
        raise ValueError("no traffic rows")
    return {"ts": time.time(), "updated": updated, "v": v, "c": cz, "n": counts, "rows": len(rows)}


def _refresh(path, lock):
    fd = None
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            if time.time() - os.path.getmtime(lock) > 30:
                os.remove(lock)
        except Exception:
            pass
        return None
    except Exception:
        return None
    try:
        r = requests.get(EX_TRAFFIC_URL, params={"key": EX_TRAFFIC_KEY, "type": "json"},
                         headers={"User-Agent": UA}, timeout=UPSTREAM_TIMEOUT)
        r.raise_for_status()
        data = _parse_ex(r.json())
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
        return data
    except Exception:
        return None
    finally:
        try:
            os.close(fd)
        except Exception:
            pass
        try:
            os.remove(lock)
        except Exception:
            pass


def get_live(data_dir, force=False):
    path = os.path.join(data_dir, "traffic_live.json")
    lock = os.path.join(data_dir, "traffic_live.lock")
    cur = _read_live(path)
    age = time.time() - float(cur["ts"]) if cur else 1e9
    if cur and not force and age < TTL:
        return cur
    new = _refresh(path, lock)
    if new:
        return new
    if cur and age < MAX_STALE:
        return cur
    # 다른 요청이 갱신 중이면 잠깐 기다려 새 캐시를 읽는다
    for _ in range(12):
        time.sleep(0.25)
        cur = _read_live(path)
        if cur and time.time() - float(cur["ts"]) < 30:
            return cur
    if cur and (time.time() - float(cur["ts"])) < MAX_STALE:
        return cur
    return None


# ---------- 타일 렌더 ----------
def render_tile(z, x, y, live, direction=None):
    from PIL import Image, ImageDraw

    g = _geo()
    S = 512  # 256px 타일을 2배수로 그린 뒤 축소(안티앨리어싱)
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    dr = ImageDraw.Draw(img)
    n = 1 << z
    if z <= 7:
        w = 2.2
    elif z <= 9:
        w = 3.0
    elif z <= 11:
        w = 4.0
    elif z <= 13:
        w = 4.4
    else:
        w = 3.2
    lw = max(2, int(round(w * S / 256.0)))
    pad = (lw + 6.0) / (S * float(n))
    bx0 = x / float(n) - pad
    bx1 = (x + 1) / float(n) + pad
    by0 = y / float(n) - pad
    by1 = (y + 1) / float(n) + pad
    lv = live.get("v") or {}
    lc = live.get("c") or {}
    scale = S * float(n)
    ox = x * S
    oy = y * S
    dot = lw >= 4
    r = lw / 2.0

    want_d = direction if direction in ("E", "S") else None
    for pdir, pts in g["polys"]:
        if want_d and pdir != want_d:
            continue
        prev = None
        prev_grade = 0
        for wx, wy, vds, cz, brk in pts:
            if brk:
                prev = None
            grade = lv.get(vds) or lc.get(cz) or 0
            if prev is not None:
                px0, py0 = prev
                if not ((px0 < bx0 and wx < bx0) or (px0 > bx1 and wx > bx1) or
                        (py0 < by0 and wy < by0) or (py0 > by1 and wy > by1)):
                    gr = prev_grade or grade
                    col = COLORS.get(gr)
                    if col:
                        ax = px0 * scale - ox
                        ay = py0 * scale - oy
                        bx = wx * scale - ox
                        by = wy * scale - oy
                        dr.line((ax, ay, bx, by), fill=col, width=lw)
                        if dot:
                            dr.ellipse((ax - r, ay - r, ax + r, ay + r), fill=col)
            prev = (wx, wy)
            prev_grade = grade
    img = img.resize((256, 256), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
