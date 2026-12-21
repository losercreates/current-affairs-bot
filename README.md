# Current Affairs Brief

Personal daily current-affairs and background intelligence pipeline built as a modular Python 3.12+ monolith with FastAPI, SQLAlchemy 2.x, Alembic, and PostgreSQL 16.

> **Current Status:** Foundation (Phase 0), Insights IAS Ingestion (Phase 1), Classification & Topic Consolidation (Phase 2), and general-interest rebranding are complete. Next up: **Phase 3 (Daily Notes & PDF Generation)**.

## Prerequisites (WSL2 + Docker Desktop)

1. Python **3.12+** and [`uv`](https://docs.astral.sh/uv/).
2. **Docker Desktop for Windows** with **Settings → Resources → WSL Integration** enabled for your Ubuntu WSL2 distro.

## Local Setup

1. Copy `.env.example` to `.env` and fill in local database passwords and `OPENROUTER_API_KEY`:
   ```bash
   cp .env.example .env
   ```
2. Start PostgreSQL 16 (bound strictly to `127.0.0.1`):
   ```bash
   docker compose up -d postgres --wait
   ```
3. Install Python dependencies and apply migrations:
   ```bash
   uv sync
   uv run alembic upgrade head
   ```
4. Verify database connectivity:
   ```bash
   uv run python -m app.cli check-db
   ```

## CLI Commands

```bash
# Ingest daily articles (defaults to latest 2 IST days)
uv run python -m app.cli ingest --source insights_ias --days 2
uv run python -m app.cli list-articles --date 2026-12-18

# Classify & consolidate topics by current-affairs category
uv run python -m app.cli classify --date 2026-12-18
uv run python -m app.cli list-topics --date 2026-12-18

# Inspect OpenRouter token & USD cost telemetry
uv run python -m app.cli llm-usage --date 2026-12-18
```

## Running Linting & Tests

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest tests/ -m "not integration" -v
uv run pytest tests/ -v   # includes live PostgreSQL integration tests
```
