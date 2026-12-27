"""Unit and PostgreSQL integration tests for DailyPipelineService."""

from __future__ import annotations

import os
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.config import Settings
from app.database.models.operations import JobStage, JobStatus, ProcessingJob
from app.database.repositories.system_repo import ProcessingJobRepository
from app.database.session import create_engine_from_settings, create_session_factory
from app.ingestion.fetchers.http_fetcher import BlockedSourceError, FetchError
from app.services.daily_pipeline import (
    ADVISORY_LOCK_KEY,
    DailyPipelineService,
    release_pg_advisory_lock,
    run_with_transient_retry,
    try_acquire_pg_advisory_lock,
)
from app.telegram.delivery import DeliveryOutcome
from pydantic import SecretStr
from sqlalchemy import delete


def _make_service(settings: Settings | None = None) -> DailyPipelineService:
    cfg = settings or Settings(
        _env_file=None,
        scheduler_stage_max_attempts=2,
        scheduler_retry_backoff_seconds=0.0,
    )
    return DailyPipelineService(
        settings=cfg,
        session_factory=AsyncMock(),
        use_pg_advisory_lock=False,
    )


async def test_run_with_transient_retry_behavior() -> None:
    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise FetchError("503 temporary")
        return "ok"

    val, attempts = await run_with_transient_retry(
        flaky, stage_name="ingest", max_attempts=2, backoff_seconds=0.0
    )
    assert val == "ok" and attempts == 2

    blocked_calls = 0

    async def blocked() -> str:
        nonlocal blocked_calls
        blocked_calls += 1
        raise BlockedSourceError("403 forbidden")

    with pytest.raises(BlockedSourceError):
        await run_with_transient_retry(
            blocked, stage_name="ingest", max_attempts=3, backoff_seconds=0.0
        )
    assert blocked_calls == 1


async def test_morning_cycle_full_happy_path_and_no_content() -> None:
    order: list[str] = []
    svc = _make_service()

    async def fake_ingest(**_kw: object) -> int:
        order.append("ingest")
        return 5

    async def fake_resolve(_explicit: object) -> date | None:
        return date(2026, 12, 21)

    async def fake_classify(**_kw: object) -> object:
        order.append("classify")
        return SimpleNamespace(articles_found=5, topics_created=4, skipped_unchanged=False)

    async def fake_notes(**_kw: object) -> object:
        order.append("notes_pdf")
        return SimpleNamespace(digest_status="pdf_ready", notes_reused_cache=0, error_message=None)

    async def fake_quiz(**_kw: object) -> object:
        order.append("quiz")
        return SimpleNamespace(
            quiz_status="ready", verified_count=15, reused_cache=False, error_message=None
        )

    async def fake_deliver(**_kw: object) -> DeliveryOutcome:
        order.append("deliver_morning")
        return DeliveryOutcome(
            delivery_type="morning_digest",
            target_date=date(2026, 12, 21),
            status="sent",
        )

    svc._run_ingest = fake_ingest  # type: ignore[method-assign]
    svc._resolve_morning_target_date = fake_resolve  # type: ignore[method-assign]
    svc._run_classify = fake_classify  # type: ignore[method-assign]
    svc._run_notes_and_pdf = fake_notes  # type: ignore[method-assign]
    svc._run_quiz = fake_quiz  # type: ignore[method-assign]
    svc._deliver_morning = fake_deliver  # type: ignore[method-assign]
    svc._send_alert_safely = AsyncMock()  # type: ignore[method-assign]

    res = await svc.run_morning_cycle()
    assert res.status == "completed"
    assert res.delivery_status == "sent"
    assert order == ["ingest", "classify", "notes_pdf", "quiz", "deliver_morning"]
    svc._send_alert_safely.assert_not_awaited()

    # When no unsent extracted articles exist, stops cleanly with zero LLM calls
    order.clear()
    svc._resolve_morning_target_date = AsyncMock(return_value=None)  # type: ignore[method-assign]
    res_empty = await svc.run_morning_cycle()
    assert res_empty.status == "no_content"
    assert order == ["ingest"]
    svc._send_alert_safely.assert_not_awaited()


async def test_morning_cycle_partial_degradation_on_pdf_and_quiz_failure() -> None:
    svc = _make_service()
    svc._run_ingest = AsyncMock(return_value=4)  # type: ignore[method-assign]
    svc._resolve_morning_target_date = AsyncMock(return_value=date(2026, 12, 21))  # type: ignore[method-assign]
    svc._run_classify = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(articles_found=4, topics_created=3, skipped_unchanged=True)
    )
    svc._run_notes_and_pdf = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(
            digest_status="html_ready", notes_reused_cache=3, error_message="WeasyPrint crash"
        )
    )
    svc._run_quiz = AsyncMock(side_effect=RuntimeError("quiz boom"))  # type: ignore[method-assign]
    svc._deliver_morning = AsyncMock(  # type: ignore[method-assign]
        return_value=DeliveryOutcome(
            delivery_type="morning_digest", target_date=date(2026, 12, 21), status="sent"
        )
    )
    alert_mock = AsyncMock()
    svc._send_alert_safely = alert_mock  # type: ignore[method-assign]

    res = await svc.run_morning_cycle()
    assert res.status == "partial"
    assert res.delivery_status == "sent"
    alerted_stages = [call.args[1] for call in alert_mock.await_args_list]
    assert alerted_stages == ["generate_pdf", "generate_quiz"]


async def test_evening_cycle_sends_alert_when_missing_and_respects_lock() -> None:
    svc = _make_service()
    svc._resolve_evening_target_date = AsyncMock(return_value=date(2026, 12, 21))  # type: ignore[method-assign]
    svc._deliver_evening = AsyncMock(  # type: ignore[method-assign]
        return_value=DeliveryOutcome(
            delivery_type="evening_quiz",
            target_date=date(2026, 12, 21),
            status="skipped_missing_artifact",
            error_message="No verified quiz",
        )
    )
    alert_mock = AsyncMock()
    svc._send_alert_safely = alert_mock  # type: ignore[method-assign]

    res = await svc.run_evening_cycle()
    assert res.status == "failed"
    alert_mock.assert_awaited_once()

    # In-process lock contention returns locked cleanly
    await svc._in_process_lock.acquire()
    try:
        locked_res = await svc.run_evening_cycle()
        assert locked_res.status == "locked"
    finally:
        svc._in_process_lock.release()


@pytest.mark.integration
async def test_live_postgresql_advisory_lock_and_job_listing() -> None:
    db_url = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not db_url:
        pytest.skip("DATABASE_URL / TEST_DATABASE_URL not set for integration test")

    settings = Settings(_env_file=None, database_url=SecretStr(db_url))
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    test_lock_key = ADVISORY_LOCK_KEY + 99
    test_date = date(2099, 1, 6)
    try:
        async with session_factory() as s1, session_factory() as s2:
            assert await try_acquire_pg_advisory_lock(s1, test_lock_key) is True
            assert await try_acquire_pg_advisory_lock(s2, test_lock_key) is False
            await release_pg_advisory_lock(s1, test_lock_key)
            assert await try_acquire_pg_advisory_lock(s2, test_lock_key) is True
            await release_pg_advisory_lock(s2, test_lock_key)

        async with session_factory() as session:
            await session.execute(
                delete(ProcessingJob).where(ProcessingJob.target_date == test_date)
            )
            await session.commit()

            repo = ProcessingJobRepository(session)
            job, _ = await repo.get_or_create_stage(test_date, JobStage.GENERATE_NOTES)
            await repo.mark_status(job, JobStatus.COMPLETED)
            await session.commit()

            listed = await repo.list_by_date(test_date)
            assert len(listed) == 1 and listed[0].stage == "generate_notes"
            recent = await repo.list_recent(limit=5)
            assert any(j.target_date == test_date for j in recent)

            await session.execute(
                delete(ProcessingJob).where(ProcessingJob.target_date == test_date)
            )
            await session.commit()
    finally:
        await engine.dispose()
