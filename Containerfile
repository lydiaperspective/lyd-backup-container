FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl unzip procps podman podman-compose \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL https://rclone.org/install.sh | bash

WORKDIR /opt/lyd-backup
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY app ./app
RUN python -m compileall -q app

RUN mkdir -p /data/rclone /data/logs /mnt/sources /mnt/destinations \
    && useradd --uid 10001 --create-home appuser \
    && chown -R appuser:appuser /opt/lyd-backup /data

VOLUME ["/data"]
EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
