"""Unit tests for APScheduler IST cron setup and startup catch-up gating."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, patch

from app.config import Settings
from app.database.models.operations import Delivery, TelegramUser
from app.scheduler.jobs import maybe_run_startup_catch_up
from app.scheduler.scheduler import build_scheduler, compute_morning_run_time


def test_compute_morning_run_time_normal_and_midnight_wrap() -> None:
    assert compute_morning_run_time("12:00", 15) == (11, 45)
    assert compute_morning_run_time("07:00", 0) == (7, 0)
    assert compute_morning_run_time("00:10", 15) == (23, 55)


def test_build_scheduler_registers_ist_cron_jobs() -> None:
    settings = Settings(
        _env_file=None,
        timezone="Asia/Kolkata",
        morning_delivery_time="12:00",
        morning_pipeline_lead_minutes=15,
        evening_delivery_time="19:00",
        scheduler_misfire_grace_seconds=1800,
    )
    fake_service = AsyncMock()
    scheduler = build_scheduler(settings, fake_service)
    jobs = {job.id: job for job in scheduler.get_jobs()}

    assert set(jobs.keys()) == {"morning_daily_pipeline", "evening_quiz_delivery"}

    morning = jobs["morning_daily_pipeline"]
    evening = jobs["evening_quiz_delivery"]
    assert morning.max_instances == 1 and morning.coalesce is True
    assert evening.max_instances == 1 and evening.coalesce is True
    assert morning.misfire_grace_time == 1800

    m_fields = {f.name: str(f) for f in morning.trigger.fields}
    e_fields = {f.name: str(f) for f in evening.trigger.fields}
    assert (m_fields["hour"], m_fields["minute"]) == ("11", "45")
    assert (e_fields["hour"], e_fields["minute"]) == ("19", "0")
    assert str(morning.trigger.timezone) == "Asia/Kolkata"
    assert str(evening.trigger.timezone) == "Asia/Kolkata"


async def test_startup_catch_up_respects_flag_and_sent_deliveries() -> None:
    service = AsyncMock()
    session_factory = AsyncMock()

    # Disabled by default -> no-op
    cfg_off = Settings(_env_file=None, scheduler_catch_up_on_start=False)
    await maybe_run_startup_catch_up(
        settings=cfg_off, service=service, session_factory=session_factory
    )
    service.run_morning_cycle.assert_not_awaited()
    service.run_evening_cycle.assert_not_awaited()

    # Enabled -> triggers morning only if not yet sent, skips evening if already sent
    cfg_on = Settings(
        _env_file=None,
        scheduler_catch_up_on_start=True,
        morning_delivery_time="00:00",
        evening_delivery_time="00:00",
    )

    class _Ctx:
        async def __aenter__(self) -> AsyncMock:
            return AsyncMock()

        async def __aexit__(self, *_args: object) -> None:
            return None

    user = TelegramUser(id=1, telegram_user_id=123, telegram_chat_id=123, is_active=True)
    sent_evening = Delivery(
        delivery_type="evening_quiz",
        target_date=datetime.now(cfg_on.zoneinfo).date(),
        telegram_chat_id=123,
        status="sent",
    )

    async def fake_get_scheduled(dtype: str, _dt: object, _cid: int) -> Delivery | None:
        return sent_evening if dtype == "evening_quiz" else None

    with (
        patch("app.scheduler.jobs.TelegramUserRepository") as mock_urepo,
        patch("app.scheduler.jobs.DeliveryRepository") as mock_drepo,
    ):
        mock_urepo.return_value.get_active_user = AsyncMock(return_value=user)
        mock_drepo.return_value.get_scheduled = AsyncMock(side_effect=fake_get_scheduled)
        await maybe_run_startup_catch_up(
            settings=cfg_on,
            service=service,
            session_factory=lambda: _Ctx(),  # type: ignore[arg-type]
        )

    service.run_morning_cycle.assert_awaited_once()
    service.run_evening_cycle.assert_not_awaited()
