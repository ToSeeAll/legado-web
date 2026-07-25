# legado web service — Docker port
# Re-implements io.legado.app.service.WebService (HTTP :1122) +
# WebSocketServer (:1123) with a native web UI, API-compatible with legado.

FROM python:3.11-slim

# uv: fast, deterministic Python package manager. Pinned by version tag so a
# rebuild a year from now uses the same resolver as the one that produced
# uv.lock. The official image is just a static binary — copy it in, no apt-get.
COPY --from=ghcr.io/astral-sh/uv:0.11.6 /uv /bin/uv

# metadata
LABEL org.opencontainers.image.title="legado-web" \
      org.opencontainers.image.description="Legado book reader — Docker port (HTTP API + Web UI)" \
      org.opencontainers.image.source="https://github.com/warpdotsys/legado"

# UV_COMPILE_BYTECODE: pre-compile .pyc on install (faster cold start)
# UV_LINK_MODE=copy:   don't hardlink across filesystems (works in overlayfs)
# UV_PYTHON_DOWNLOADS=never: use the slim image's Python, don't fetch another
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LEGADO_WEB_PORT=1122 \
    LEGADO_DB=/data/legado.db

WORKDIR /app

# install python deps first (better layer caching). Copying only the manifest
# + lockfile means this layer is reused as long as dependencies don't change,
# even when application code does. --frozen refuses to re-resolve, so the
# image build is reproducible from uv.lock.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# put the uv-managed venv on PATH so `python3 backend/server.py` finds deps
ENV PATH="/app/.venv/bin:$PATH"

# copy backend + frontend
COPY backend/ ./backend/
COPY frontend/ ./frontend/

# persistent data volume (book database, cache)
RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 1122 1123

CMD ["python3", "backend/server.py"]
