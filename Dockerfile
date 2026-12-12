# Sherlock server (API, auth, live updates, uploads and the three job queues in one process).
# Build from the repo root: docker build -t sherlock-server .
FROM python:3.11-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.4 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_NO_CACHE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH" \
    MEDIA_DIR=/data/media

WORKDIR /app

# Dependencies first (cached until a pyproject or the lock changes). uv needs every
# workspace member's pyproject to read the lock, but only the gateway gets installed.
COPY pyproject.toml uv.lock ./
COPY packages/core/pyproject.toml packages/core/pyproject.toml
COPY services/gateway/pyproject.toml services/gateway/pyproject.toml
RUN uv sync --frozen --no-dev --no-install-workspace --package sherlock-gateway

COPY packages/core packages/core
COPY services/gateway services/gateway
RUN uv sync --frozen --no-dev --package sherlock-gateway \
    && useradd --system --uid 10001 --no-create-home sherlock \
    && mkdir -p /data/media && chown -R sherlock /data

# Uploaded photos live here; mount a volume to keep them across container rebuilds.
VOLUME /data

USER sherlock
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"

# Database migrations run at startup. The short graceful timeout keeps open SSE streams
# from holding up a restart; running jobs are handed back to the queue and retried.
CMD ["uvicorn", "gateway.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=*", "--timeout-graceful-shutdown", "8"]
