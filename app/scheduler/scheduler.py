"""APScheduler AsyncIOScheduler builder and standalone daemon runner."""

from __future__ import annotations

import asyncio
import contextlib
import signal

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.config import Settings
from app.database.session import create_engine_from_settings, create_session_factory
from app.logging import get_logger
from app.scheduler.jobs import evening_job, maybe_run_startup_catch_up, morning_job
from app.services.daily_pipeline import DailyPipelineService

logger = get_logger(__name__)


def compute_morning_run_time(delivery_hhmm: str, lead_minutes: int) -> tuple[int, int]:
    """Subtract `lead_minutes` from `HH:MM`, wrapping cleanly across midnight."""
    hour_s, min_s = delivery_hhmm.split(":", 1)
    total_mins = (int(hour_s) * 60 + int(min_s) - lead_minutes) % (24 * 60)
    return total_mins // 60, total_mins % 60


def build_scheduler(settings: Settings, service: DailyPipelineService) -> AsyncIOScheduler:
    """Create configured IST CronTrigger jobs for daily briefing and evening quiz."""
    tz = settings.zoneinfo
    m_hour, m_min = compute_morning_run_time(
        settings.morning_delivery_time,
        settings.morning_pipeline_lead_minutes,
    )
    e_hour_s, e_min_s = settings.evening_delivery_time.split(":", 1)
    e_hour, e_min = int(e_hour_s), int(e_min_s)

    scheduler = AsyncIOScheduler(timezone=tz)
    scheduler.add_job(
        morning_job,
        trigger=CronTrigger(hour=m_hour, minute=m_min, timezone=tz),
        args=[service],
        id="morning_daily_pipeline",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=settings.scheduler_misfire_grace_seconds,
    )
    scheduler.add_job(
        evening_job,
        trigger=CronTrigger(hour=e_hour, minute=e_min, timezone=tz),
        args=[service],
        id="evening_quiz_delivery",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=settings.scheduler_misfire_grace_seconds,
    )
    return scheduler


def run_scheduler_only(settings: Settings) -> None:
    """Run APScheduler standalone (without Telegram polling) until SIGINT/SIGTERM."""

    async def _main() -> None:
        engine = create_engine_from_settings(settings)
        session_factory = create_session_factory(engine)
        service = DailyPipelineService(settings=settings, session_factory=session_factory)
        scheduler = build_scheduler(settings, service)
        stop_event = asyncio.Event()

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop_event.set)

        scheduler.start()
        for job in scheduler.get_jobs():
            logger.info(
                "scheduler_job_registered",
                job_id=job.id,
                next_run_time=str(job.next_run_time),
            )
        await maybe_run_startup_catch_up(
            settings=settings, service=service, session_factory=session_factory
        )
        try:
            await stop_event.wait()
        finally:
            scheduler.shutdown(wait=False)
            await engine.dispose()
            logger.info("scheduler_stopped")

    asyncio.run(_main())
