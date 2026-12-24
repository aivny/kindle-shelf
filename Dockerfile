FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    INGEST_DIR=/ingest \
    SCAN_INTERVAL=5 \
    KEEP_ORIGINAL=false

WORKDIR /srv

COPY app/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# 将自行准备的 Linux x86_64 kindlegen 二进制放到项目根目录的 bin/kindlegen
COPY bin/kindlegen /usr/local/bin/kindlegen
RUN chmod +x /usr/local/bin/kindlegen

COPY app/ ./app/

VOLUME ["/data", "/ingest"]
EXPOSE 8090

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8090"]
