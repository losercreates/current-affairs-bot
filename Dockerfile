FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    PATH="/app/.venv/bin:${PATH}" \
    HOME="/tmp" \
    XDG_CACHE_HOME="/tmp/.cache" \
    TZ="Asia/Kolkata" \
    STORAGE_DIR="/app/storage"

# Runtime system libraries and fonts for WeasyPrint PDF generation
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      fontconfig \
      fonts-dejavu \
      fonts-liberation2 \
      libffi8 \
      libgdk-pixbuf-2.0-0 \
      libharfbuzz0b \
      libharfbuzz-subset0 \
      libpango-1.0-0 \
      libpangocairo-1.0-0 \
      libpangoft2-1.0-0 \
      shared-mime-info \
      tzdata \
    && fc-cache -f \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.12.17 /uv /usr/local/bin/uv

WORKDIR /app

# Cached dependency layer (production dependencies only)
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Application code, non-secret YAML configs, migrations, and entrypoint
COPY README.md alembic.ini ./
COPY app/ ./app/
COPY config/ ./config/
COPY scripts/docker-entrypoint.sh ./scripts/docker-entrypoint.sh
RUN chmod 755 /app/scripts/docker-entrypoint.sh \
    && uv sync --frozen --no-dev --no-editable \
    && groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --home-dir /tmp --no-create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/storage/raw /app/storage/normalized /app/storage/documents /app/storage/logs \
    && chown -R 10001:10001 /app/storage

USER 10001:10001

HEALTHCHECK --interval=60s --timeout=15s --start-period=30s --retries=3 \
  CMD ["python", "-m", "app.cli", "check-db"]

ENTRYPOINT ["/app/scripts/docker-entrypoint.sh"]
CMD ["python", "-m", "app.cli", "run-all"]
