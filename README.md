# UPSC Daily Current Affairs Intelligence & Study System

Personal UPSC current-affairs automation pipeline built as a modular Python 3.12+ monolith with FastAPI, SQLAlchemy 2.x, Alembic, and PostgreSQL 16.

> **Current Milestone:** Phase 0 — Project Foundation (configuration, structured logging, FastAPI skeleton, 14-table PostgreSQL schema, Alembic migrations, and test baseline).

## Prerequisites (WSL2 + Docker Desktop)

1. Python **3.12+** and [`uv`](https://docs.astral.sh/uv/).
2. **Docker Desktop for Windows** with **Settings → Resources → WSL Integration** enabled for your Ubuntu WSL2 distro.
3. Verify Docker is accessible inside WSL:
   ```bash
   docker --version && docker compose version
   ```

## Local Setup

1. Copy `.env.example` to `.env` and set strong local passwords for `POSTGRES_ADMIN_PASSWORD`, `POSTGRES_APP_PASSWORD`, and `DATABASE_URL`:
   ```bash
   cp .env.example .env
   ```
2. Start PostgreSQL 16 (bound strictly to `127.0.0.1:5432`):
   ```bash
   docker compose up -d postgres
   ```
3. Install Python dependencies:
   ```bash
   uv sync
   ```
4. Apply database migrations:
   ```bash
   uv run alembic upgrade head
   ```
5. Verify database connectivity and initialize local storage directories:
   ```bash
   uv run python -m app.cli check-db
   uv run python -m app.cli init-storage
   ```

## Running the API Server Locally

```bash
uv run uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
```

- Liveness: `curl -i http://127.0.0.1:8000/health`
- Database readiness: `curl -i http://127.0.0.1:8000/health/ready`

## Running Linting & Tests

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest tests/ -m "not integration" -v
```

To run the full test suite including live PostgreSQL integration checks (with `DATABASE_URL` configured and PostgreSQL running):

```bash
uv run pytest tests/ -v
```
