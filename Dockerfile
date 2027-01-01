FROM python:3.12-slim

ENV DATA_DIR=/data \
    TZ=Asia/Seoul \
    PYTHONUNBUFFERED=1

# curl: 테슬라 슈퍼차저 실시간 API(Cloudflare) 호출용 (app.py 가 curl 우선 시도)
# tzdata: TZ=Asia/Seoul 적용
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py highway_traffic.py traffic_geo.py index.html rest_info.py manifest.json sw.js ./
COPY icons ./icons

RUN mkdir -p /data

EXPOSE 8080

HEALTHCHECK --interval=60s --timeout=10s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8080/ -o /dev/null || exit 1

CMD ["gunicorn", "-w", "2", "--threads", "4", "--timeout", "60", "-b", "0.0.0.0:8080", "app:app"]
