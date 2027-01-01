# NACS V2 — 시놀로지 NAS Docker 패키지

전국 고속도로 전기차 충전소 지도(**NACS V2**)를 시놀로지 NAS의 **Container Manager**(DSM 7.2 이상)에서 바로 실행하는 단독 배포판입니다. Pickle 앱 없이 브라우저에서 `http://시놀로지IP:8080` 으로 접속해 씁니다.

## 들어 있는 파일

| 파일 | 설명 |
|---|---|
| `app.py` | Flask 백엔드 (충전 상태, 테슬라 빈자리, 교통 타일, 타일 프록시, Tessie 차량 상태, 방문 통계 `/api/visit`) |
| `highway_traffic.py`, `traffic_geo.py` | 한국도로공사 실시간 교통 오버레이 타일 + 내장 노선 형상 |
| `index.html` | 지도 화면 (프런트엔드) |
| `rest_info.py` | 휴게소 편의시설·운영시간(음식점·카페·편의점)·충전 제한 안내 (한국도로공사 고속도로 공공데이터 2027-01-01 조회, `/api/restinfo`) |
| `manifest.json`, `sw.js`, `icons/` | PWA 설정 · network-first 서비스워커 · 앱 아이콘(PNG 192/512, maskable, apple-touch-icon) |
| `android/`, `.github/workflows/build-apk.yml` | Android WebView 래퍼 소스 + GitHub Actions APK 자동 빌드(서명·Release `latest` 게시) |
| `requirements.txt`, `Dockerfile` | 파이썬 3.12 + gunicorn 이미지 |
| `docker-compose.yml` | Container Manager 프로젝트 정의 |
| `.env.example`, `.dockerignore` | 선택 설정 템플릿 / 이미지 제외 목록 |

패키지에는 **어떤 Tessie 토큰·개인 위치 데이터·기존 캐시도 들어 있지 않습니다.**

## 쓰는 기능

- 실시간 충전 상태(충전 중 / 빈자리 / 점검) — SK일렉링크 · SK시그넷 · 워터 · 채비 · 테슬라 슈퍼차저
- 지도: 구글 도로 타일 → 실패 시 OSM 자동 대체 (`/api/tile`)
- 실시간 고속도로 소통정보(원활·서행·정체) — `↑ 상행` / `↓ 하행` 필터가 **충전소와 교통 표시 모두**에 적용됩니다
- `NACS만` 토글 (DC콤보 전용 휴게소 숨기기 / 표시)
- `내 위치` — 브라우저 GPS (HTTPS 접속 시 동작, 아래 참고)
- `내 차` — Tessie 액세스 토큰으로 차량 배터리·위치 표시 (브라우저별 연결)
- 상세 시트 `🏪 편의시설`·`⚠️ 충전 제한·이용 안내` — 한국도로공사 고속도로 공공데이터로 매칭한 편의시설 아이콘, 음식점·카페·편의점 운영시간(확인된 곳만, 미표기는 "공식 미표기"), 충전기 운영시간·커넥터·혼잡 수수료·진입 방향 안내 (상세 시트를 열 때 `/api/restinfo?id=역ID` 로 불러옴 — `rest_info.py`)
- 접속 통계 배지 — 화면 오른쪽 위 `기준 시간` 바로 왼쪽에 **`오늘 N · 전체 M`** (탭·마우스 오버 시 `오늘 방문자 N명 (조회 H회) · 누적 M명 (총 T회)`). 페이지를 열 때 `/api/visit` 을 한 번만 호출해 세고, `/data/visits.db` 에 저장되므로 컨테이너를 다시 빌드해도 숫자가 유지됩니다. (아래 "접속 통계 배지" 참고)

## 휴대폰에서 쓰기 — PWA 설치 · Android APK

**PWA(홈 화면에 추가)** — HTTPS 주소(`https://nacs.nosori.duckdns.org/`)를 Chrome·삼성 인터넷에서 연 뒤 메뉴 → **홈 화면에 추가**. 앱 아이콘을 누르면 주소창 없는 전체 화면으로 열립니다.
- `manifest.json` · `sw.js` · `icons/` 가 함께 배포됩니다(`/manifest.json`, `/sw.js`, `/icons/<파일>`).
- 서비스워커는 **network-first** 입니다. 실시간 충전 상태·지도 타일(`/api/*`)은 절대 캐시하지 않고, 오프라인일 때만 마지막 화면을 보여줍니다.

**Android APK** — GitHub 저장소 `dprius/nacs-kr` 의 **Actions**(`.github/workflows/build-apk.yml`, 내용 사본 `ci/build-apk.yml`)가 `android/`(WebView 래퍼, 패키지 `kr.dprius.nacskr`, 앱 이름 `NACS 충전소`)를 빌드해 서명된 APK를 만듭니다.
- 다운로드: Releases 의 **latest** → `nacs-kr.apk` (https://github.com/dprius/nacs-kr/releases/download/latest/nacs-kr.apk)
- 수동 빌드: Actions → *Build Android APK* → Run workflow (로드 URL · 버전 이름 · 릴리스 게시 여부 입력)
- 앱 기능: 위치 권한(지도 "내 위치") · 외부 내비/전화/메일 링크는 기본 앱으로 넘김 · 뒤로가기는 상세 시트 닫기 → 이전 페이지 → 종료 · 오프라인 오류 화면과 "다시 시도"
- 서명: 저장소 시크릿 `KEYSTORE_BASE64`(+ `KEYSTORE_PASSWORD`, `KEY_ALIAS`, `KEY_PASSWORD`)가 있으면 그 키로 서명하고, 없으면 실행마다 임시 키를 만들어 서명합니다(설치 가능하지만 빌드끼리 서명이 달라 덮어쓰기 설치는 안 됩니다).
- 로드 주소는 `android/app/build.gradle` 의 기본값 `https://nacs.nosori.duckdns.org/` 또는 빌드 옵션 `-PappUrl=` 로 바꿀 수 있습니다.

## 준비물

- DSM **7.2 이상** + 패키지 센터의 **Container Manager** 설치
- NAS가 인터넷(HTTPS 아웃바운드)에 나갈 수 있어야 합니다. 외부 공개 API를 사용합니다.
  - `chungjeon.co.kr` (환경부 공공데이터 정리 — 충전기 실시간 상태)
  - `navi-dia.com` (테슬라 슈퍼차저 실시간 빈자리)
  - `data.ex.co.kr` (한국도로공사 실시간 소통 데이터)
  - `mt1.google.com` (지도 타일), `tile.openstreetmap.org` (대체 타일)
  - `api.tessie.com` (차량 상태 연결 시)
- 공유 폴더 하나 (예: `/docker`)

## 설치 — 시놀로지 DSM 7.2+ Container Manager

1. **파일 올리기**
   - File Station → 공유 폴더 `docker` 안에 `nacs-v2` 폴더를 만듭니다. (예: `/docker/nacs-v2`)
   - `nacs-v2-synology-docker.zip` 을 올린 뒤 마우스 오른쪽 → **압축 풀기** → 대상 폴더 `docker/nacs-v2` 선택 → `확인`을 누릅니다.
   - 압축을 풀면 `nacs-v2-synology-docker` 폴더가 생기므로, 그 **안의 파일들**(`docker-compose.yml`, `Dockerfile`, `app.py`, `index.html` …)을 `docker/nacs-v2` 바로 아래로 옮깁니다. (`docker-compose.yml` 이 있는 폴더가 프로젝트 경로입니다.)
2. **프로젝트 생성**
   - Container Manager 실행 → 왼쪽 **프로젝트** → **생성**
   - 프로젝트 이름: `nacs-v2`
   - 경로: 위 폴더 (예: `/docker/nacs-v2`) — `docker-compose.yml` 이 자동으로 인식됩니다.
   - `다음` → `다음` → 필요하면 `웹 스테이션에서 실행`(선택) → **완료**
   - 이미지 빌드 후 컨테이너가 자동으로 시작됩니다. 첫 빌드는 1~3분 정도 걸립니다(파이썬 이미지와 패키지 내려받기).
3. **접속**
   - 같은 네트워크의 PC·휴대폰 브라우저에서 `http://시놀로지IP:8080` (예: `http://192.168.0.10:8080`)
4. **데이터 / 업데이트**
   - 설정·캐시·타일·토큰 DB·방문 통계(`visits.db`)는 호스트의 `./data` (`/docker/nacs-v2/data`)에 저장됩니다.
   - 로그: Container Manager → 컨테이너 → `nacs-v2` → 세부 정보 → 로그
   - 업데이트: 새 파일로 교체한 뒤 프로젝트 → `nacs-v2` → 작업 → **지우기**(컨테이너만 제거) 후 다시 생성하거나, SSH에서 아래 CLI의 `docker compose up -d --build` 를 실행합니다. `data` 폴더는 지우지 않으면 그대로 남습니다.

### 포트 바꾸기

8080을 다른 서비스가 쓰고 있다면 `docker-compose.yml` 의 `ports:` 를 아래처럼 바꾸고 프로젝트를 다시 빌드하세요. 왼쪽(호스트) 포트만 바꾸고 오른쪽(컨테이너) 8080은 그대로 둡니다.

```yaml
    ports:
      - "8090:8080"
```

## 휴대폰 `내 위치`(GPS) — HTTPS 역방향 프록시

모바일 Safari/Chrome은 `localhost` 가 아닌 주소에서 GPS(위치 정보)를 **HTTPS(보안 컨텍스트)에서만** 허용합니다. `http://시놀로지IP:8080` 으로 접속하면 지도·충전소·교통·Tessie는 모두 정상이지만, `내 위치` 버튼은 "원격 접속(HTTP)에서는 브라우저 위치 기능이 막혀요…" 안내가 나옵니다. 아래처럼 **역방향 프록시**로 HTTPS를 붙이면 `https://` 주소에서 `내 위치`가 동작합니다.

**제어판 → 로그인 포털 → 고급 → 역방향 프록시 → 생성**

| 항목 | 값 |
|---|---|
| 소스 프로토콜 | `HTTPS` |
| 소스 호스트 이름 | `nacs.example.com` (보유 도메인 또는 DDNS) |
| 소스 포트 | `443` (또는 `8443` 등) |
| 대상 프로토콜 | `HTTP` |
| 대상 호스트 이름 | `localhost` |
| 대상 포트 | `8080` |

- `저장` 후 공유기/방화벽에서 해당 포트를 NAS로 포워딩하고, **제어판 → 보안 → 인증서** 에서 도메인 인증서를 지정합니다.
- 접속: `https://nacs.example.com` → `내 위치` → 브라우저 위치 권한 **허용**
- WebSocket 설정은 필요 없습니다.

## 접속 통계 배지 (`오늘 N · 전체 M`)

- **표시 위치**: 화면 오른쪽 위 **`HH:MM 기준 ↻` 버튼 바로 왼쪽**의 알약 배지. 배지를 누르거나 마우스를 올리면 `오늘 방문자 N명 (조회 H회) · 누적 M명 (총 T회)` 안내가 잠깐 뜹니다.
- **집계 방식**: 화면이 열릴 때 프런트엔드가 `GET /api/visit` 을 **딱 한 번** 호출할 때만 셉니다. 지도 타일(`/api/tile/*`)·교통 타일(`/api/traffic_tile/*`)·`/favicon.ico`·`/healthz`·`/api/load` 같은 요청은 세지 않습니다.
- **오늘**: 오늘(KST, Asia/Seoul 자정 기준) 방문한 순 방문자 수 · **전체**: 지금까지 날짜별 순 방문자를 모두 더한 누적 값 (`오늘`의 합). 괄호 안 조회 횟수는 페이지가 열린 횟수입니다.
- **개인정보**: **원문 IP 주소와 브라우저 ID 는 저장하지 않습니다.** 날짜(KST)와 접속 식별자(브라우저 고정 ID `X-Client-Id`, 없으면 `X-Forwarded-For` 첫 IP → `X-Real-IP` → 접속 IP)를 이어 붙인 값을 SHA-256 해시한 **앞 16자리**만 남깁니다. 날짜가 해시에 들어가므로 날짜가 바뀌면 다른 값이 되어 날짜 간 추적은 불가능합니다.
- **역방향 프록시**: Nginx Proxy Manager 등 뒤에 있어도 실제 접속자를 세도록 `X-Forwarded-For` 의 첫 번째 IP 를 사용합니다.
- **저장 위치**: `$DATA_DIR/visits.db` (기본 `/data/visits.db`, 호스트 `./data/visits.db`), SQLite WAL 모드. 테이블은 `visits_daily(day, visitor_hash, hits, first_ts, last_ts)` 와 `visits_meta(k, v)` 입니다.
- **초기화**: 숫자를 0으로 되돌리려면 컨테이너를 잠시 내리고 `data/visits.db`(및 `-wal`·`-shm`)만 지운 뒤 다시 시작하세요.

## Tessie(`내 차`) 토큰 보안 안내

- **기본값(권장): `docker-compose.yml` 의 `TESSIE_TOKEN` 주석을 그대로 두고 비워 둡니다.**
  - 차량 상태는 각자 자기 브라우저에서 `Tessie` 배지 → **내 차 연결하기** → Tessie 액세스 토큰 입력으로 연결합니다.
  - 브라우저마다 다른 고정 ID(`localStorage` 의 `nacs_client_id` → 요청 헤더 `X-Client-Id`)를 쓰므로, 토큰은 `/data/tessie_users.db` 에 **브라우저별로 분리 저장**됩니다. 다른 사람의 브라우저와 차량 상태가 섞이지 않습니다.
  - **연결 해제**를 누르면 그 브라우저의 토큰이 DB에서 삭제됩니다. (브라우저 저장 데이터를 지우면 새 ID가 발급되어 이전 토큰과 연결이 끊기며, DB의 옛 행은 남습니다.)
  - 이 ID는 같은 주소의 `api/...` 요청에만 붙고 외부 사이트로는 전송되지 않습니다.
- **`TESSIE_TOKEN` 환경변수를 쓸 때**
  - `docker-compose.yml` 의 `# - TESSIE_TOKEN=여기에_토큰_입력` 주석을 풀고 토큰을 넣으면, 자기 토큰을 연결하지 않은 **모든 접속자**에게 그 차량의 위치·배터리 상태가 보입니다.
  - 이 앱에는 로그인 기능이 없으므로, `TESSIE_TOKEN` 을 넣을 때는 **집/사내 네트워크에서만** 쓰거나 HTTPS 역방향 프록시 + 접근 제한과 함께 쓰세요. 인터넷에 그대로 열어 두지 마세요.
  - 각자 자기 토큰을 연결한 브라우저에서는 자기 토큰이 항상 우선합니다.
- `data/` 폴더(`tessie_users.db`, `tessie_cache.json`, 캐시·타일)에는 개인 데이터가 들어가니 백업·공유에 주의하세요.

## CLI 대안 (SSH 또는 Container Manager 터미널)

```bash
cd /volume1/docker/nacs-v2        # 실제 경로에 맞게
docker compose up -d --build      # 빌드 + 백그라운드 실행
docker compose logs -f nacs-v2    # 로그 보기
docker compose down               # 컨테이너 중지·제거 (data 폴더는 유지)
```

구형 DSM에서 `docker compose` 가 없고 `docker-compose` 만 있다면 `docker-compose` 로 바꿔 실행하세요.

## 문제 해결

- **충전 상태가 `확인 불가`로만 보임**: 컨테이너 로그 확인 → NAS의 인터넷 연결(chungjeon.co.kr, navi-dia.com) 확인 → 잠시 후 오른쪽 위 새로고침(↻).
- **지도가 안 보임**: `/api/tile/...` 이 Google 타일에 못 닿으면 OSM으로 자동 대체됩니다. 둘 다 안 되면 NAS 방화벽/DNS를 확인하세요.
- **교통 정보 `503`**: `data.ex.co.kr` 접근 불가 또는 일시 장애. 잠시 뒤 다시 눌러 보세요.
- **빌드 실패**: 일부 구형 32비트 ARM 모델은 `python:3.12-slim` 이미지를 지원하지 않습니다. Container Manager 로그의 오류 문구를 확인하세요.
- **포트 충돌**: 위 "포트 바꾸기" 참고.

## 데이터 출처

- 충전소 실시간 상태: 환경부 공공데이터 정리 API (`chungjeon.co.kr`)
- 테슬라 슈퍼차저 실시간 빈자리: `navi-dia.com`
- 고속도로 소통 정보: 한국도로공사 실시간 소통 데이터 (`data.ex.co.kr`, 공개 데모키) + 노선 형상 내장(`traffic_geo.py`)
- 차량 상태: Tessie API (`api.tessie.com`)
