# syntax=docker/dockerfile:1

FROM node:20-bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=120 \
    KUAIYING_HOME=/data \
    KUAIYING_DATA_DIR=/data \
    KUAIYING_CONFIG_FILE=/data/config.json

ARG PIP_INDEX_URL=https://pypi.org/simple

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 python3-venv ca-certificates curl tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY nas/requirements.txt /app/nas/requirements.txt
RUN python3 -m venv /app/.venv \
    && /app/.venv/bin/pip install --no-cache-dir --retries 5 --timeout 60 \
        -i "${PIP_INDEX_URL}" -r /app/nas/requirements.txt

COPY nas /app/nas
RUN mkdir -p /data /downloads \
    && chmod -R a+rX /app \
    && chown -R node:node /data /downloads

WORKDIR /app/nas
USER node
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/health', timeout=3)"]

CMD ["/app/.venv/bin/python", "kuaiying.py", "ui", "--host", "0.0.0.0", "--port", "8765"]
