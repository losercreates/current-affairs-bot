"""End-to-end ingestion orchestration for a single configured source."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.database.models.ingestion import Article, ExtractionStatus
from app.database.models.operations import JobStage, JobStatus
from app.database.repositories.ingestion_repo import ArticleRepository
from app.database.repositories.system_repo import ProcessingJobRepository, SourceRepository
from app.ingestion.adapters.base import SourceAdapter
from app.ingestion.deduplication import ArticleDeduplicator
from app.ingestion.fetchers.http_fetcher import BlockedSourceError, FetchError
from app.ingestion.schemas import (
    DiscoveredArticle,
    ExtractedArticle,
    IngestionRunResult,
    SourceConfig,
)
from app.ingestion.storage import IngestionStorage
from app.logging import get_logger

logger = get_logger(__name__)


class IngestionPipeline:
    """Coordinates discovery, fetching, extraction, deduplication, and persistence."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        settings: Settings,
        source_config: SourceConfig,
        adapter: SourceAdapter,
        storage: IngestionStorage,
    ) -> None:
        self._session = session
        self._settings = settings
        self._source_config = source_config
        self._adapter = adapter
        self._storage = storage
        self._source_repo = SourceRepository(session)
        self._article_repo = ArticleRepository(session)
        self._job_repo = ProcessingJobRepository(session)
        self._deduplicator = ArticleDeduplicator(self._article_repo)

    def _filter_by_date(
        self,
        items: list[DiscoveredArticle],
        *,
        target_date: date | None,
        lookback_days: int,
        today_ist: date,
    ) -> list[DiscoveredArticle]:
        if target_date is not None:
            return [item for item in items if item.published_date_ist == target_date]

        cutoff = today_ist - timedelta(days=lookback_days)
        return [
            item
            for item in items
            if item.published_date_ist is None or item.published_date_ist >= cutoff
        ]

    async def _mark_stage(
        self,
        job_date: date,
        stage: JobStage,
        status: JobStatus,
        *,
        dry_run: bool,
        error_message: str | None = None,
    ) -> None:
        if dry_run:
            return
        job, _ = await self._job_repo.get_or_create_stage(job_date, stage)
        await self._job_repo.mark_status(job, status, error_message=error_message)

    async def _persist_extracted_article(
        self,
        *,
        source_id: int,
        extracted: ExtractedArticle,
        raw_html_path: str,
        fetched_at: datetime,
        page_date: date,
        force: bool,
    ) -> tuple[bool, bool]:
        """Persist one extracted article after deduplication. Returns `(stored, is_duplicate)`."""
        decision = await self._deduplicator.check(
            extracted,
            allow_same_canonical_update=force,
        )

        status_value = (
            ExtractionStatus.DUPLICATE.value
            if decision.is_duplicate
            else ExtractionStatus.EXTRACTED.value
        )
        metadata = dict(extracted.metadata)
        metadata["headings"] = extracted.headings
        metadata["tables_count"] = extracted.tables_count
        metadata["links"] = [lnk.model_dump() for lnk in extracted.links]
        if decision.is_duplicate and decision.duplicate_of_article_id is not None:
            metadata["duplicate_of_article_id"] = decision.duplicate_of_article_id
            metadata["duplicate_reason"] = decision.reason

        article_key = extracted.external_id or extracted.title
        normalized_path = self._storage.save_normalized_article(
            self._source_config.slug,
            extracted.published_date_ist or page_date,
            article_key,
            {
                "external_id": extracted.external_id,
                "title": extracted.title,
                "url": extracted.url,
                "canonical_url": extracted.canonical_url,
                "author": extracted.author,
                "published_at": (
                    extracted.published_at.isoformat() if extracted.published_at else None
                ),
                "published_date_ist": (
                    extracted.published_date_ist.isoformat()
                    if extracted.published_date_ist
                    else None
                ),
                "content_hash": decision.content_hash,
                "normalized_hash": decision.normalized_hash,
                "extraction_status": status_value,
                "content_markdown": extracted.content_markdown,
                "metadata": metadata,
            },
        )

        existing = await self._article_repo.get_by_canonical_url(extracted.canonical_url)
        if existing is not None:
            if not force:
                return False, True
            existing.title = extracted.title
            existing.url = extracted.url
            existing.author = extracted.author
            existing.published_at = extracted.published_at
            existing.published_date_ist = extracted.published_date_ist or page_date
            existing.fetched_at = fetched_at
            existing.raw_html_path = raw_html_path
            existing.normalized_json_path = normalized_path
            existing.extracted_content = extracted.content_markdown
            existing.content_hash = decision.content_hash
            existing.normalized_hash = decision.normalized_hash
            existing.extraction_status = status_value
            existing.extraction_error = None
            existing.metadata_json = metadata
            await self._article_repo.flush()
            return True, decision.is_duplicate

        article = Article(
            source_id=source_id,
            external_id=extracted.external_id,
            title=extracted.title,
            url=extracted.url,
            canonical_url=extracted.canonical_url,
            author=extracted.author,
            published_at=extracted.published_at,
            published_date_ist=extracted.published_date_ist or page_date,
            fetched_at=fetched_at,
            raw_html_path=raw_html_path,
            normalized_json_path=normalized_path,
            extracted_content=extracted.content_markdown,
            content_hash=decision.content_hash,
            normalized_hash=decision.normalized_hash,
            extraction_status=status_value,
            metadata_json=metadata,
        )
        self._article_repo.add(article)
        await self._article_repo.flush()
        return True, decision.is_duplicate

    async def run(
        self,
        *,
        target_date: date | None = None,
        lookback_days: int | None = None,
        use_sitemap: bool = False,
        dry_run: bool = False,
        force: bool = False,
    ) -> IngestionRunResult:
        """Execute discovery, fetching, extraction, deduplication, and persistence."""
        today_ist = datetime.now(self._settings.zoneinfo).date()
        job_date = target_date or today_ist
        effective_lookback = lookback_days or self._settings.ingest_default_lookback_days

        result = IngestionRunResult(source_slug=self._source_config.slug, dry_run=dry_run)

        source_id: int | None = None
        if not dry_run:
            source_row = await self._source_repo.upsert_from_config(
                slug=self._source_config.slug,
                name=self._source_config.name,
                base_url=self._source_config.base_url,
                adapter_name=self._source_config.adapter_name,
                is_active=self._source_config.is_active,
                config_json=self._source_config.model_dump(mode="json"),
            )
            source_id = source_row.id

        await self._mark_stage(job_date, JobStage.DISCOVER, JobStatus.RUNNING, dry_run=dry_run)
        discovered_all = await self._adapter.discover_articles(use_sitemap=use_sitemap)
        candidates = self._filter_by_date(
            discovered_all,
            target_date=target_date,
            lookback_days=effective_lookback,
            today_ist=today_ist,
        )
        result.discovered_pages = len(candidates)
        await self._mark_stage(job_date, JobStage.DISCOVER, JobStatus.COMPLETED, dry_run=dry_run)

        for candidate in candidates:
            if (
                not force
                and not dry_run
                and source_id is not None
                and await self._article_repo.has_articles_for_parent_url(
                    source_id, candidate.canonical_url
                )
            ):
                result.skipped_existing_pages += 1
                continue

            try:
                doc = await self._adapter.fetch_article(candidate.url)
                result.fetched_pages += 1
            except (BlockedSourceError, FetchError) as exc:
                result.failed_pages += 1
                logger.error(
                    "ingestion_page_fetch_failed",
                    source=self._source_config.slug,
                    url=candidate.url,
                    error=str(exc),
                )
                continue

            page_date = candidate.published_date_ist or today_ist
            page_slug = candidate.canonical_url.rstrip("/").rsplit("/", 1)[-1] or "page"
            raw_html_path = (
                "dry-run"
                if dry_run
                else self._storage.save_raw_html(
                    self._source_config.slug,
                    page_date,
                    page_slug,
                    doc.html,
                )
            )

            extracted_list = await self._adapter.extract_content(
                doc.html,
                doc.final_url,
                fallback_date_ist=page_date,
            )
            result.extracted_articles += len(extracted_list)

            if dry_run or source_id is None:
                continue

            for extracted in extracted_list:
                stored, is_dup = await self._persist_extracted_article(
                    source_id=source_id,
                    extracted=extracted,
                    raw_html_path=raw_html_path,
                    fetched_at=doc.fetched_at or datetime.now(UTC),
                    page_date=page_date,
                    force=force,
                )
                if stored:
                    result.stored_articles += 1
                if is_dup:
                    result.duplicate_articles += 1

        if not dry_run:
            stage_status = JobStatus.COMPLETED if result.failed_pages == 0 else JobStatus.FAILED
            err_msg = (
                f"{result.failed_pages} page(s) failed during fetch"
                if result.failed_pages > 0
                else None
            )
            await self._mark_stage(
                job_date, JobStage.FETCH, stage_status, dry_run=False, error_message=err_msg
            )
            await self._mark_stage(job_date, JobStage.EXTRACT, JobStatus.COMPLETED, dry_run=False)
            await self._mark_stage(
                job_date, JobStage.DEDUPLICATE, JobStatus.COMPLETED, dry_run=False
            )
            await self._session.commit()

        logger.info(
            "ingestion_run_finished",
            **result.model_dump(),
        )
        return result
