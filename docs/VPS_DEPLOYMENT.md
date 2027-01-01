# VPS Deployment Runbook — Current Affairs Brief

This guide deploys **Current Affairs Brief** 24×7 on a Linux VPS with **two hardened containers** (`ca_postgres` and `ca_app`) on an internal Docker network (`ca_net`) with **zero exposed inbound ports**.

- Non-secret defaults (`12:00 IST` delivery / `11:45 IST` start, `19:00 IST` quiz, quiz targets, verification flags) live in `config/app.yaml` (version-controlled in Git).
- Model routing and pricing live in `config/models.yaml`.
- Secrets live solely in `.env` on the VPS (never committed to Git).
- Assumes a **clean fresh database** (`alembic upgrade head` runs automatically on container start).

---

## 1. Prerequisites & Host Hardening

- Ubuntu/Debian Linux VPS with **Docker Engine** and **Docker Compose v2** installed.
- At least **1 vCPU / 2 GB RAM** (1 GB limit on `ca_app` covers WeasyPrint PDF generation; 512 MB on `ca_postgres`).
- SSH key authentication enabled; firewall blocking inbound DB/app ports (`ufw` allowing SSH only, unless hosting other services).

## 2. Clone Repository & Configure `.env`

```bash
git clone <your-github-repo-url> /opt/current-affairs-bot
cd /opt/current-affairs-bot

cp .env.production.example .env
chmod 600 .env
nano .env
```

Fill in strong unique passwords (`POSTGRES_ADMIN_PASSWORD`, `POSTGRES_APP_PASSWORD`), matching `DATABASE_URL` (`@postgres:5432/`), `OPENROUTER_API_KEY`, and `TELEGRAM_BOT_TOKEN`. Leave `TELEGRAM_ALLOWED_CHAT_ID=` empty for the first `/start` if you don't know it yet (or paste your known numeric chat ID).

Prepare the bind-mounted storage directory for the non-root container user (`10001:10001`):

```bash
mkdir -p storage/{raw,normalized,documents,logs} backups
chown -R 10001:10001 storage
```

> **Important:** Stop any local `run-bot` or `run-all` process on your laptop before starting the VPS container — Telegram rejects two concurrent pollers sharing the same bot token.

## 3. Start the Stack

```bash
docker compose -f docker-compose.prod.yml up -d --build
```

Check container health and registration logs:

```bash
docker compose -f docker-compose.prod.yml ps
docker compose -f docker-compose.prod.yml logs -f --tail=100 app
```

Look for:
- `Running Alembic database migrations...`
- `telegram_bot_commands_registered`
- `scheduler_job_registered` for `morning_daily_pipeline` (`11:45 IST`) and `evening_quiz_delivery` (`19:00 IST`).

## 4. First-Time Verification & Telegram Lock

1. Run secret-safe diagnostics inside the container:
   ```bash
   docker compose -f docker-compose.prod.yml exec app python -m app.cli doctor
   ```
2. In Telegram, send `/start` to your bot in a private chat.
3. If `TELEGRAM_ALLOWED_CHAT_ID` wasn't set yet, add the printed chat ID into `.env`, then recreate `ca_app`:
   ```bash
   docker compose -f docker-compose.prod.yml up -d --force-recreate app
   ```
4. *(Optional)* Trigger one immediate manual digest cycle to confirm ingestion → LLM → PDF → Telegram end-to-end:
   ```bash
   docker compose -f docker-compose.prod.yml exec app python -m app.cli run-morning
   ```

## 5. Automated Backups & Maintenance (`crontab -e`)

Because `ca_app` runs isolated as non-root (`uid 10001`, `read_only` rootfs, zero Docker socket access), run backups from the **VPS host cron**:

```cron
# Daily PostgreSQL dump + storage/documents & storage/normalized archive at 02:30 IST (21:00 UTC)
0 21 * * * cd /opt/current-affairs-bot && COMPOSE_FILE=docker-compose.prod.yml ./scripts/backup.sh --keep-days 14 >> /var/log/ca-backup.log 2>&1

# Weekly cleanup of storage/raw/ HTML older than 30 days (Sunday 03:00 IST / Saturday 21:30 UTC)
30 21 * * 6 cd /opt/current-affairs-bot && docker compose -f docker-compose.prod.yml exec -T app python -m app.cli cleanup-storage --raw-retention-days 30 --apply >> /var/log/ca-cleanup.log 2>&1
```

*(Recommended)* Periodically sync `./backups/` off-host (e.g., via `rclone` or `rsync`) so backups survive a VPS disk failure.

## 6. Upgrades, Restore & Restart Recovery

### Upgrade (code or `config/app.yaml` / `config/models.yaml` changes)
```bash
cd /opt/current-affairs-bot
COMPOSE_FILE=docker-compose.prod.yml ./scripts/backup.sh
git pull
docker compose -f docker-compose.prod.yml up -d --build
```

### Restore from backup
```bash
COMPOSE_FILE=docker-compose.prod.yml ./scripts/restore.sh \
  backups/db-<timestamp>.dump \
  --storage-tar backups/storage-<timestamp>.tar.gz
docker compose -f docker-compose.prod.yml restart app
```

### Restart-recovery verification
- Mid-quiz: run `docker restart ca_app` → send `/quiz` in Telegram → confirm **Resume** continues at the exact next unanswered question.
- Database bounce: run `docker restart ca_postgres` → confirm `docker compose -f docker-compose.prod.yml exec app python -m app.cli check-db` returns cleanly.

## 7. Quick Ops Commands

```bash
# View recent job executions and LLM spend
docker compose -f docker-compose.prod.yml exec app python -m app.cli job-status
docker compose -f docker-compose.prod.yml exec app python -m app.cli llm-usage --days 30
docker compose -f docker-compose.prod.yml exec app python -m app.cli telegram-status

# Verify zero published ports
docker compose -f docker-compose.prod.yml ps
```
