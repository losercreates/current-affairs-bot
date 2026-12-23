"""Repositories for versioned briefing notes and daily digest metadata."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import func, select, update

from app.database.models.content import DailyDigest, StudyNote, Topic
from app.database.repositories.base import BaseRepository


class StudyNoteRepository(BaseRepository[StudyNote]):
    """Persistence operations for versioned `study_notes` rows."""

    model = StudyNote

    async def get_current_for_topic(self, topic_id: int) -> StudyNote | None:
        """Return the active (`is_current=True`) StudyNote for a topic."""
        stmt = select(StudyNote).where(
            StudyNote.topic_id == topic_id,
            StudyNote.is_current.is_(True),
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_current_for_date(self, target_date: date) -> dict[int, StudyNote]:
        """Return `{topic_id: current StudyNote}` for all topics on an IST date."""
        stmt = (
            select(StudyNote)
            .join(Topic, StudyNote.topic_id == Topic.id)
            .where(
                Topic.target_date == target_date,
                StudyNote.is_current.is_(True),
            )
        )
        result = await self._session.execute(stmt)
        return {note.topic_id: note for note in result.scalars().all()}

    async def save_new_version(
        self,
        *,
        topic_id: int,
        content_json: dict[str, Any],
        validation_status: str,
        validation_report: dict[str, Any],
        prompt_version: str,
        model_used: str,
        source_hash: str,
    ) -> StudyNote:
        """Insert a new current StudyNote version, preserving prior versions."""
        max_ver_stmt = select(func.coalesce(func.max(StudyNote.version), 0)).where(
            StudyNote.topic_id == topic_id
        )
        max_ver = int((await self._session.execute(max_ver_stmt)).scalar_one())

        await self._session.execute(
            update(StudyNote)
            .where(StudyNote.topic_id == topic_id, StudyNote.is_current.is_(True))
            .values(is_current=False)
        )
        await self._session.flush()

        note = StudyNote(
            topic_id=topic_id,
            version=max_ver + 1,
            is_current=True,
            content_json=content_json,
            validation_status=validation_status,
            validation_report=validation_report,
            prompt_version=prompt_version,
            model_used=model_used,
            source_hash=source_hash,
        )
        self.add(note)
        await self._session.flush()
        return note


class DailyDigestRepository(BaseRepository[DailyDigest]):
    """Persistence operations for `daily_digests` HTML/PDF metadata."""

    model = DailyDigest

    async def get_by_date(self, target_date: date) -> DailyDigest | None:
        """Fetch a daily digest record by target IST date."""
        stmt = select(DailyDigest).where(DailyDigest.target_date == target_date)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def upsert_html_ready(
        self,
        *,
        target_date: date,
        html_path: str,
        article_count: int,
        topic_count: int,
        topic_index_json: list[dict[str, Any]],
        version: int,
    ) -> DailyDigest:
        """Create or update a digest record after HTML has been written to disk."""
        existing = await self.get_by_date(target_date)
        now = datetime.now(UTC)
        if existing is None:
            digest = DailyDigest(
                target_date=target_date,
                status="html_ready",
                html_path=html_path,
                article_count=article_count,
                topic_count=topic_count,
                topic_index_json=topic_index_json,
                version=version,
                error_message=None,
                generated_at=now,
            )
            self.add(digest)
            await self._session.flush()
            return digest

        existing.status = "html_ready"
        existing.html_path = html_path
        existing.pdf_path = None
        existing.pdf_sha256 = None
        existing.article_count = article_count
        existing.topic_count = topic_count
        existing.topic_index_json = topic_index_json
        existing.version = version
        existing.error_message = None
        existing.generated_at = now
        await self._session.flush()
        return existing

    async def mark_pdf_ready(
        self, digest: DailyDigest, *, pdf_path: str, pdf_sha256: str
    ) -> DailyDigest:
        """Record successful PDF rendering."""
        digest.status = "pdf_ready"
        digest.pdf_path = pdf_path
        digest.pdf_sha256 = pdf_sha256
        digest.error_message = None
        digest.generated_at = datetime.now(UTC)
        await self._session.flush()
        return digest

    async def mark_pdf_failed(self, digest: DailyDigest, *, error_message: str) -> DailyDigest:
        """Record PDF failure while keeping HTML accessible (`html_ready`)."""
        digest.status = "html_ready" if digest.html_path else "failed"
        digest.error_message = error_message[:1000]
        await self._session.flush()
        return digest
