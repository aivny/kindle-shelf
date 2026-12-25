FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    INGEST_DIR=/ingest \
    TARGET_FORMAT=mobi \
    SCAN_INTERVAL=5 \
    KEEP_ORIGINAL=false \
    QT_QPA_PLATFORM=offscreen

RUN apt-get update && apt-get install -y --no-install-recommends \
    calibre \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv

COPY app/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/
COPY start.sh /srv/start.sh
RUN chmod +x /srv/start.sh

VOLUME ["/data", "/ingest"]
EXPOSE 8090

CMD ["/srv/start.sh"]
