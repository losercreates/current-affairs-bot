"""End-to-end Phase 3 pipeline: note generation, validation, HTML rendering, and PDF build."""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models.content import StudyNote
from app.database.models.operations import JobStage, JobStatus
from app.database.repositories.documents_repo import DailyDigestRepository, StudyNoteRepository
from app.database.repositories.processing_repo import TopicRepository
from app.database.repositories.system_repo import ProcessingJobRepository
from app.documents.generator import (
    DailyDigestBuilder,
    StudyNotesGenerator,
    compute_topic_source_hash,
)
from app.documents.pdf import PDFGenerationError, render_html_to_pdf
from app.documents.storage import DocumentStorage, compute_file_sha256
from app.logging import get_logger

logger = get_logger(__name__)


class NotesRunResult(BaseModel):
    """Summary metrics for a Phase 3 notes + document generation run."""

    target_date: date
    topics_found: int = 0
    notes_generated_llm: int = 0
    notes_reused_cache: int = 0
    verified_count: int = 0
    flagged_count: int = 0
    digest_status: str = "pending"
    digest_version: int = 0
    html_path: str | None = None
    pdf_path: str | None = None
    pdf_sha256: str | None = None
    pdf_reused_cache: bool = False
    error_message: str | None = None


class NotesPipeline:
    """Orchestrates `generate_notes` and `generate_pdf` stages cleanly."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        generator: StudyNotesGenerator,
        digest_builder: DailyDigestBuilder,
        storage: DocumentStorage,
    ) -> None:
        self._session = session
        self._generator = generator
        self._digest_builder = digest_builder
        self._storage = storage
        self._topic_repo = TopicRepository(session)
        self._note_repo = StudyNoteRepository(session)
        self._digest_repo = DailyDigestRepository(session)
        self._job_repo = ProcessingJobRepository(session)

    async def _mark_stage(
        self,
        target_date: date,
        stage: JobStage,
        status: JobStatus,
        *,
        error_message: str | None = None,
    ) -> None:
        job, _ = await self._job_repo.get_or_create_stage(target_date, stage)
        await self._job_repo.mark_status(job, status, error_message=error_message)

    async def run(
        self,
        *,
        target_date: date,
        force: bool = False,
        render_pdf: bool = True,
    ) -> NotesRunResult:
        """Generate notes for all topics on `target_date`, persist HTML, and render PDF."""
        topics = await self._topic_repo.list_by_date(target_date)
        result = NotesRunResult(target_date=target_date, topics_found=len(topics))
        if not topics:
            return result

        existing_notes = await self._note_repo.list_current_for_date(target_date)
        notes_by_topic_id: dict[int, StudyNote] = {}

        await self._mark_stage(target_date, JobStage.GENERATE_NOTES, JobStatus.RUNNING)
        try:
            for topic in topics:
                linked_articles = [link.article for link in topic.article_links]
                source_hash = compute_topic_source_hash(
                    linked_articles, self._generator.prompt_version
                )
                cached = existing_notes.get(topic.id)

                if (
                    not force
                    and cached is not None
                    and cached.source_hash == source_hash
                    and cached.prompt_version == self._generator.prompt_version
                ):
                    notes_by_topic_id[topic.id] = cached
                    result.notes_reused_cache += 1
                    continue

                bundle = await self._generator.generate_for_topic(
                    topic,
                    articles=linked_articles,
                    target_date=target_date,
                )
                saved = await self._note_repo.save_new_version(
                    topic_id=topic.id,
                    content_json=bundle.content.model_dump(mode="json"),
                    validation_status=bundle.validation_status,
                    validation_report=bundle.validation_report,
                    prompt_version=bundle.prompt_version,
                    model_used=bundle.model_used,
                    source_hash=bundle.source_hash,
                )
                topic.consolidation_status = "notes_generated"
                notes_by_topic_id[topic.id] = saved
                result.notes_generated_llm += 1
        except Exception as exc:
            await self._mark_stage(
                target_date,
                JobStage.GENERATE_NOTES,
                JobStatus.FAILED,
                error_message=str(exc)[:500],
            )
            await self._session.commit()
            raise

        for note in notes_by_topic_id.values():
            if note.validation_status == "verified":
                result.verified_count += 1
            elif note.validation_status in ("flagged", "failed"):
                result.flagged_count += 1

        await self._mark_stage(target_date, JobStage.GENERATE_NOTES, JobStatus.COMPLETED)

        existing_digest = await self._digest_repo.get_by_date(target_date)
        if (
            not force
            and result.notes_generated_llm == 0
            and existing_digest is not None
            and existing_digest.status == "pdf_ready"
            and existing_digest.html_path
            and existing_digest.pdf_path
            and self._storage.resolve_relative(existing_digest.html_path).is_file()
            and self._storage.resolve_relative(existing_digest.pdf_path).is_file()
        ):
            result.digest_version = existing_digest.version
            result.digest_status = existing_digest.status
            result.html_path = existing_digest.html_path
            result.pdf_path = existing_digest.pdf_path
            result.pdf_sha256 = existing_digest.pdf_sha256
            result.pdf_reused_cache = True
            logger.info("notes_pipeline_cache_hit", **result.model_dump(mode="json"))
            return result

        next_version = (
            (existing_digest.version + 1)
            if (existing_digest is not None and (result.notes_generated_llm > 0 or force))
            else (existing_digest.version if existing_digest is not None else 1)
        )
        result.digest_version = next_version

        # Persist HTML first so it remains accessible even if PDF rendering fails
        html, topic_index, article_count = self._digest_builder.render_html(
            target_date=target_date,
            version=next_version,
            topics=topics,
            notes_by_topic_id=notes_by_topic_id,
        )
        html_rel, _html_abs = self._storage.save_html(target_date, next_version, html)
        digest = await self._digest_repo.upsert_html_ready(
            target_date=target_date,
            html_path=html_rel,
            article_count=article_count,
            topic_count=len(topic_index),
            topic_index_json=topic_index,
            version=next_version,
        )
        result.html_path = html_rel
        result.digest_status = digest.status
        await self._session.commit()

        if render_pdf:
            await self._render_pdf_stage(digest, target_date, html, next_version, result)

        logger.info("notes_pipeline_finished", **result.model_dump(mode="json"))
        return result

    async def _render_pdf_stage(
        self,
        digest: object,
        target_date: date,
        html: str,
        version: int,
        result: NotesRunResult,
    ) -> None:
        await self._mark_stage(target_date, JobStage.GENERATE_PDF, JobStatus.RUNNING)
        pdf_rel, pdf_abs = self._storage.pdf_target_path(target_date, version)
        try:
            render_html_to_pdf(html, pdf_abs)
            sha = compute_file_sha256(pdf_abs)
            await self._digest_repo.mark_pdf_ready(digest, pdf_path=pdf_rel, pdf_sha256=sha)  # type: ignore[arg-type]
            await self._mark_stage(target_date, JobStage.GENERATE_PDF, JobStatus.COMPLETED)
            result.pdf_path = pdf_rel
            result.pdf_sha256 = sha
            result.digest_status = "pdf_ready"
        except PDFGenerationError as exc:
            logger.error(
                "pdf_generation_failed", target_date=target_date.isoformat(), error=str(exc)
            )
            await self._digest_repo.mark_pdf_failed(digest, error_message=str(exc))  # type: ignore[arg-type]
            await self._mark_stage(
                target_date,
                JobStage.GENERATE_PDF,
                JobStatus.FAILED,
                error_message=str(exc)[:500],
            )
            result.digest_status = "html_ready"
            result.error_message = str(exc)
        await self._session.commit()

    async def render_pdf_from_stored_html(self, *, target_date: date) -> NotesRunResult:
        """Render PDF from the already-persisted HTML digest without any LLM calls."""
        digest = await self._digest_repo.get_by_date(target_date)
        if digest is None or not digest.html_path:
            raise ValueError(f"No stored HTML digest found for {target_date.isoformat()}")

        html = self._storage.read_html(digest.html_path)
        result = NotesRunResult(
            target_date=target_date,
            topics_found=digest.topic_count,
            digest_version=digest.version,
            html_path=digest.html_path,
            digest_status=digest.status,
        )
        await self._render_pdf_stage(digest, target_date, html, digest.version, result)
        return result
