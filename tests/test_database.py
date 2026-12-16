"""Database metadata unit tests and live PostgreSQL integration tests."""

from __future__ import annotations

import os
from datetime import date

import pytest
from app.config import Settings
from app.database.base import Base
from app.database.models import *  # noqa: F403
from app.database.models.ingestion import Source
from app.database.models.operations import JobStage, JobStatus
from app.database.repositories.system_repo import ProcessingJobRepository, SourceRepository
from app.database.session import (
    create_engine_from_settings,
    create_session_factory,
    verify_database_connection,
)
from pydantic import SecretStr

EXPECTED_TABLES = {
    "sources",
    "articles",
    "topics",
    "article_topics",
    "study_notes",
    "daily_digests",
    "quizzes",
    "questions",
    "telegram_users",
    "quiz_attempts",
    "quiz_responses",
    "deliveries",
    "processing_jobs",
    "llm_usage_logs",
}


def test_metadata_contains_all_14_core_tables() -> None:
    assert set(Base.metadata.tables.keys()) == EXPECTED_TABLES


def test_critical_unique_constraints_registered() -> None:
    articles_uniques = {c.name for c in Base.metadata.tables["articles"].constraints}
    assert "uq_articles_canonical_url" in articles_uniques

    jobs_uniques = {c.name for c in Base.metadata.tables["processing_jobs"].constraints}
    assert "uq_processing_jobs_date_stage" in jobs_uniques

    responses_uniques = {c.name for c in Base.metadata.tables["quiz_responses"].constraints}
    assert "uq_quiz_responses_attempt_question" in responses_uniques


@pytest.mark.integration
async def test_live_postgresql_connectivity_and_repositories() -> None:
    db_url = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not db_url:
        pytest.skip("DATABASE_URL / TEST_DATABASE_URL not set for integration test")

    settings = Settings(_env_file=None, database_url=SecretStr(db_url))
    engine = create_engine_from_settings(settings)
    try:
        connected = await verify_database_connection(engine)
        assert connected is True

        session_factory = create_session_factory(engine)
        async with session_factory() as session:
            source_repo = SourceRepository(session)
            job_repo = ProcessingJobRepository(session)

            existing = await source_repo.get_by_slug("integration_test_source")
            if existing is None:
                src = Source(
                    slug="integration_test_source",
                    name="Integration Test Source",
                    base_url="https://example.com",
                    adapter_name="test_adapter",
                )
                source_repo.add(src)
                await source_repo.flush()

            job, _ = await job_repo.get_or_create_stage(date(2026, 12, 16), JobStage.DISCOVER)
            await job_repo.mark_status(job, JobStatus.COMPLETED)
            assert job.status == JobStatus.COMPLETED.value

            await session.rollback()
    finally:
        await engine.dispose()
