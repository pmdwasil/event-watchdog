# Event Watchdog: generic container image (any Docker host or container platform).
#
#   docker build -t event-watchdog .
#   docker run -p 8000:8000 -e WATCHDOG_API_KEY=... -v watchdog-data:/app/data event-watchdog
#
# See docs/DEPLOYMENT.md. Runs one process on purpose: SQLite has a single writer, and the
# ML models are cached in memory per process.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8000 \
    WATCHDOG_DATABASE_URL=sqlite:////app/data/watchdog.db

WORKDIR /app

# Dependencies first, so code changes don't reinstall them. pytest is for development only.
COPY requirements.txt .
RUN grep -v '^pytest' requirements.txt > /tmp/requirements.txt \
 && pip install -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt

COPY app ./app
COPY scripts ./scripts

# Run as an unprivileged user; the database lives in /app/data (mount a volume there).
RUN useradd --create-home --uid 10001 watchdog \
 && mkdir -p /app/data \
 && chown -R watchdog:watchdog /app/data
USER watchdog
VOLUME ["/app/data"]

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8000\")}/health', timeout=4)"

# Shell form so $PORT (set by many platforms) is honoured; exec so uvicorn gets signals.
# --proxy-headers: behind a TLS proxy, links in alerts use the public https URL.
CMD exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT}" --proxy-headers --forwarded-allow-ips="*"
