# Current Affairs Brief

Personal daily current-affairs and background intelligence system built as a modular Python 3.12+ monolith with FastAPI, SQLAlchemy 2.x, Alembic, PostgreSQL 16, OpenRouter, WeasyPrint, `python-telegram-bot`, and APScheduler.

> **Status:** Complete (**Phases 0–8** — local app + production Docker Compose VPS deployment package ready).

## How the Daily Cycle Works (`Asia/Kolkata`)

```text
11:45 IST (configurable via MORNING_DELIVERY_TIME & MORNING_PIPELINE_LEAD_MINUTES)
  1. Ingest Insights IAS articles (discover -> fetch -> extract -> dedup)
  2. Classify & consolidate into general-interest topics (hash-cached)
  3. Generate 9-section briefing notes + 2-tier factual audit -> HTML & WeasyPrint PDF
  4. Pre-generate 15–20 MCQs + blind-solve answer verification
  5. Deliver PDF briefing, topic index & clickable source links via Telegram

19:00 IST (configurable via EVENING_DELIVERY_TIME)
  • Zero LLM calls — delivers the morning's verified quiz via inline keyboards (A–D)
  • Resumes unfinished attempts from PostgreSQL; persists scores & review history
```

## Local Setup (WSL2 + Docker Desktop)

1. **Prerequisites**: Python **3.12+**, [`uv`](https://docs.astral.sh/uv/), and **Docker Desktop** with WSL integration enabled.
2. **Configure environment**:
   ```bash
   cp .env.example .env
   ```
   Fill in `POSTGRES_ADMIN_PASSWORD`, `POSTGRES_APP_PASSWORD`, `DATABASE_URL`, `OPENROUTER_API_KEY`, and (for Telegram) `TELEGRAM_BOT_TOKEN`.
3. **Start PostgreSQL 16** (bound strictly to `127.0.0.1`):
   ```bash
   docker compose up -d postgres --wait
   ```

### Configuration (`config/*.yaml` vs `.env`)
- **`config/app.yaml`**: Version-controlled non-secret defaults (schedule times, quiz counts, verification flags, ingestion/LLM tuning).
- **`config/models.yaml`**, **`config/categories.yaml`**, **`config/sources.yaml`**: Model routing, topic categories, and source config.
- **`.env`**: Secrets and per-machine wiring only (`DATABASE_URL`, Postgres credentials, `OPENROUTER_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_CHAT_ID`, `APP_ENV`, `STORAGE_DIR`, `LOG_LEVEL`/`LOG_FORMAT`).
- Precedence: `Settings(...)` kwargs → environment variables → `.env` → `config/app.yaml` → code defaults. Override file path with `APP_CONFIG_PATH` if needed.
4. **Install dependencies & migrate**:
   ```bash
   uv sync
   uv run alembic upgrade head
   ```
5. **Verify environment**:
   ```bash
   uv run python -m app.cli doctor
   ```

### Telegram Bot Setup
1. Message **`@BotFather`** → `/newbot`, copy the token into `.env` as `TELEGRAM_BOT_TOKEN`.
2. Leave `TELEGRAM_ALLOWED_CHAT_ID=` empty initially, start `uv run python -m app.cli run-bot`, and send `/start` in a private chat.
3. Stop the bot, pin the printed `TELEGRAM_ALLOWED_CHAT_ID=<id>` in `.env`, then restart with `run-all` (or `run-bot`).

## CLI Reference

| Workflow | Command |
|---|---|
| **Unified daemon** (Bot + IST cron) | `uv run python -m app.cli run-all` |
| **Bot polling only** | `uv run python -m app.cli run-bot` |
| **Scheduler only** | `uv run python -m app.cli run-scheduler` |
| **Full morning cycle manually** | `uv run python -m app.cli run-morning [--date YYYY-MM-DD] [--no-deliver] [--force]` |
| **Evening quiz delivery manually** | `uv run python -m app.cli run-evening [--date YYYY-MM-DD] [--force]` |
| **Ingest articles** | `uv run python -m app.cli ingest --source insights_ias --days 2` |
| **Classify & consolidate** | `uv run python -m app.cli classify --date YYYY-MM-DD [--force]` |
| **Generate notes & PDF** | `uv run python -m app.cli generate-notes --date YYYY-MM-DD [--force] [--no-pdf]` |
| **Rebuild PDF (zero LLM)** | `uv run python -m app.cli render-pdf --date YYYY-MM-DD` |
| **Generate & verify quiz** | `uv run python -m app.cli generate-quiz --date YYYY-MM-DD [--count 18] [--force]` |
| **Take/resume quiz in terminal** | `uv run python -m app.cli take-quiz --date YYYY-MM-DD [--new]` |
| **Inspect articles / topics / digest / quiz** | `list-articles`, `list-topics`, `digest-info`, `quiz-info [--show-answers]` |
| **Quiz results & revision** | `quiz-score`, `quiz-review`, `quiz-history` |
| **Manual Telegram delivery** | `send-morning --date YYYY-MM-DD [--force]`, `send-evening --date YYYY-MM-DD [--force]` |
| **Diagnostics & telemetry** | `doctor`, `job-status [--date ...]`, `telegram-status`, `llm-usage [--date ... \| --days 30]` |
| **Storage cleanup** (dry-run default) | `uv run python -m app.cli cleanup-storage [--raw-retention-days 30] [--apply]` |

### Telegram Commands
`/start` · `/today [YYYY-MM-DD]` · `/quiz [YYYY-MM-DD]` · `/score [YYYY-MM-DD]` · `/review [YYYY-MM-DD]` · `/history [N]` · `/help`

## Backup & Restore

```bash
# Create PostgreSQL custom-format dump + storage/documents & storage/normalized archive
./scripts/backup.sh --keep-days 14

# Restore database (and optionally storage archive)
./scripts/restore.sh backups/db-<timestamp>.dump --storage-tar backups/storage-<timestamp>.tar.gz
```

## VPS Deployment (24×7 Docker Compose)

See **[docs/VPS_DEPLOYMENT.md](docs/VPS_DEPLOYMENT.md)** for the full production runbook using `Dockerfile`, `docker-compose.prod.yml` (non-root `uid 10001`, read-only rootfs, zero exposed inbound ports, log rotation), and `.env.production.example`.

## Linting & Tests

```bash
bash -n scripts/backup.sh && bash -n scripts/restore.sh
uv run ruff check . && uv run ruff format --check .
uv run pytest tests/ -m "not integration" -v
set -a && source .env && set +a && uv run pytest tests/ -m integration -v
```

## Troubleshooting
- **Port 5432 conflict**: Set `POSTGRES_HOST_PORT` (and update `DATABASE_URL`) in `.env`.
- **PDF failed after notes generated**: Re-run `render-pdf --date YYYY-MM-DD` (or `run-morning` resumes PDF-only from `html_ready` with zero LLM calls).
- **Evening quiz missing**: The evening job intentionally never calls LLMs; run `generate-quiz --date YYYY-MM-DD` or `run-morning`.
- **Website DOM changed**: Extraction regression tests in `tests/ingestion/` detect markup drift against saved HTML fixtures.
- **Bot token exposed**: Immediately run `/revoke` with `@BotFather` and update `.env`.
