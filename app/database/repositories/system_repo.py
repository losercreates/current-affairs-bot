"""Repositories for core system and pipeline tracking tables."""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import select

from app.database.models.ingestion import Source
from app.database.models.operations import JobStage, JobStatus, ProcessingJob
from app.database.repositories.base import BaseRepository


class SourceRepository(BaseRepository[Source]):
    """Persistence operations for configured content sources."""

    model = Source

    async def get_by_slug(self, slug: str) -> Source | None:
        """Return a source by its unique slug."""
        stmt = select(Source).where(Source.slug == slug)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_active(self) -> list[Source]:
        """Return all active sources ordered by id."""
        stmt = select(Source).where(Source.is_active.is_(True)).order_by(Source.id)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def upsert_from_config(
        self,
        *,
        slug: str,
        name: str,
        base_url: str,
        adapter_name: str,
        is_active: bool,
        config_json: dict[str, object],
    ) -> Source:
        """Insert or update a source record from `config/sources.yaml`."""
        existing = await self.get_by_slug(slug)
        if existing is None:
            source = Source(
                slug=slug,
                name=name,
                base_url=base_url,
                adapter_name=adapter_name,
                is_active=is_active,
                config_json=config_json,
            )
            self.add(source)
            await self.flush()
            return source

        existing.name = name
        existing.base_url = base_url
        existing.adapter_name = adapter_name
        existing.is_active = is_active
        existing.config_json = config_json
        await self.flush()
        return existing


class ProcessingJobRepository(BaseRepository[ProcessingJob]):
    """Persistence operations for stage-level pipeline execution records."""

    model = ProcessingJob

    async def get_stage(self, target_date: date, stage: JobStage) -> ProcessingJob | None:
        """Return the job record for a given IST date and stage."""
        stmt = select(ProcessingJob).where(
            ProcessingJob.target_date == target_date,
            ProcessingJob.stage == stage.value,
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_or_create_stage(
        self, target_date: date, stage: JobStage
    ) -> tuple[ProcessingJob, bool]:
        """Fetch an existing stage job or create a pending one."""
        existing = await self.get_stage(target_date, stage)
        if existing is not None:
            return existing, False

        job = ProcessingJob(
            target_date=target_date,
            stage=stage.value,
            status=JobStatus.PENDING.value,
        )
        self.add(job)
        await self.flush()
        return job, True

    async def mark_status(
        self,
        job: ProcessingJob,
        status: JobStatus,
        *,
        error_message: str | None = None,
    ) -> ProcessingJob:
        """Update job status and timestamps."""
        now = datetime.now(UTC)
        job.status = status.value
        if status == JobStatus.RUNNING and job.started_at is None:
            job.started_at = now
        if status in (JobStatus.COMPLETED, JobStatus.SKIPPED):
            job.completed_at = now
            job.error_message = None
        if status == JobStatus.FAILED:
            job.retry_count += 1
            job.error_message = error_message
        await self.flush()
        return job

    async def list_by_date(self, target_date: date) -> list[ProcessingJob]:
        """List all pipeline stage job records for an IST date."""
        stmt = (
            select(ProcessingJob)
            .where(ProcessingJob.target_date == target_date)
            .order_by(ProcessingJob.id.asc())
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def list_recent(self, *, limit: int = 30) -> list[ProcessingJob]:
        """List recent pipeline stage records newest first."""
        stmt = (
            select(ProcessingJob)
            .order_by(
                ProcessingJob.target_date.desc(),
                ProcessingJob.updated_at.desc(),
                ProcessingJob.id.desc(),
            )
            .limit(limit)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())
