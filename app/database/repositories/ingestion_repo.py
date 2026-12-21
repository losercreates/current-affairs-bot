"""Repository for Article persistence and deduplication lookups."""

from __future__ import annotations

from datetime import date

from sqlalchemy import or_, select

from app.database.models.ingestion import Article, ExtractionStatus
from app.database.repositories.base import BaseRepository


class ArticleRepository(BaseRepository[Article]):
    """Persistence operations for discovered and extracted articles."""

    model = Article

    async def get_by_canonical_url(self, canonical_url: str) -> Article | None:
        """Fetch an article by exact canonical URL."""
        stmt = select(Article).where(Article.canonical_url == canonical_url)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def has_articles_for_parent_url(self, source_id: int, parent_canonical_url: str) -> bool:
        """Return True if extracted/duplicate articles already exist for a page URL."""
        fragment_prefix = f"{parent_canonical_url}#"
        stmt = (
            select(Article.id)
            .where(
                Article.source_id == source_id,
                or_(
                    Article.canonical_url == parent_canonical_url,
                    Article.canonical_url.startswith(fragment_prefix),
                ),
                Article.extraction_status.in_(
                    [ExtractionStatus.EXTRACTED.value, ExtractionStatus.DUPLICATE.value]
                ),
            )
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def find_by_content_hash(
        self, content_hash: str, *, exclude_article_id: int | None = None
    ) -> Article | None:
        """Find an active extracted article with the same exact content SHA-256."""
        stmt = select(Article).where(
            Article.content_hash == content_hash,
            Article.extraction_status == ExtractionStatus.EXTRACTED.value,
        )
        if exclude_article_id is not None:
            stmt = stmt.where(Article.id != exclude_article_id)
        stmt = stmt.limit(1)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def find_by_normalized_hash(
        self, normalized_hash: str, *, exclude_article_id: int | None = None
    ) -> Article | None:
        """Find an active extracted article with the same normalized text SHA-256."""
        stmt = select(Article).where(
            Article.normalized_hash == normalized_hash,
            Article.extraction_status == ExtractionStatus.EXTRACTED.value,
        )
        if exclude_article_id is not None:
            stmt = stmt.where(Article.id != exclude_article_id)
        stmt = stmt.limit(1)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_date(
        self, target_date: date, *, source_id: int | None = None
    ) -> list[Article]:
        """List articles for a given IST publication date."""
        stmt = select(Article).where(Article.published_date_ist == target_date)
        if source_id is not None:
            stmt = stmt.where(Article.source_id == source_id)
        stmt = stmt.order_by(Article.id)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def list_extracted_by_date(self, target_date: date) -> list[Article]:
        """List active extracted (non-duplicate, non-failed) articles for an IST date."""
        stmt = (
            select(Article)
            .where(
                Article.published_date_ist == target_date,
                Article.extraction_status == ExtractionStatus.EXTRACTED.value,
            )
            .order_by(Article.id)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())
