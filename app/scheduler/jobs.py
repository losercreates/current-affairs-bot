"""Thin async job wrappers executed by APScheduler."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.database.repositories.delivery_repo import DeliveryRepository
from app.database.repositories.quiz_repo import TelegramUserRepository
from app.logging import get_logger
from app.services.daily_pipeline import (
    DailyPipelineService,
    EveningCycleResult,
    MorningCycleResult,
)

logger = get_logger(__name__)


async def morning_job(service: DailyPipelineService) -> MorningCycleResult:
    """Execute the scheduled morning/noon briefing and quiz pre-generation cycle."""
    logger.info("scheduled_morning_job_triggered")
    return await service.run_morning_cycle(target_date=None, deliver=True, force=False)


async def evening_job(service: DailyPipelineService) -> EveningCycleResult:
    """Execute the scheduled evening zero-LLM quiz delivery job."""
    logger.info("scheduled_evening_job_triggered")
    return await service.run_evening_cycle(target_date=None, force=False)


def _hhmm_to_minutes(hhmm: str) -> int:
    hour_s, min_s = hhmm.split(":", 1)
    return int(hour_s) * 60 + int(min_s)


async def maybe_run_startup_catch_up(
    *,
    settings: Settings,
    service: DailyPipelineService,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Optionally run missed today's morning/evening jobs when catch-up is enabled."""
    if not settings.scheduler_catch_up_on_start:
        return

    now_ist = datetime.now(settings.zoneinfo)
    today_ist = now_ist.date()
    now_mins = now_ist.hour * 60 + now_ist.minute
    morning_mins = _hhmm_to_minutes(settings.morning_delivery_time)
    evening_mins = _hhmm_to_minutes(settings.evening_delivery_time)

    async with session_factory() as session:
        user = await TelegramUserRepository(session).get_active_user()
        if user is None:
            return
        d_repo = DeliveryRepository(session)
        morning_sent = (
            d_row := await d_repo.get_scheduled("morning_digest", today_ist, user.telegram_chat_id)
        ) is not None and d_row.status == "sent"
        evening_sent = (
            e_row := await d_repo.get_scheduled("evening_quiz", today_ist, user.telegram_chat_id)
        ) is not None and e_row.status == "sent"

    if now_mins >= morning_mins and not morning_sent:
        logger.info("startup_catch_up_morning_triggered", today_ist=today_ist.isoformat())
        await service.run_morning_cycle(target_date=None, deliver=True, force=False)
    if now_mins >= evening_mins and not evening_sent:
        logger.info("startup_catch_up_evening_triggered", today_ist=today_ist.isoformat())
        await service.run_evening_cycle(target_date=None, force=False)
