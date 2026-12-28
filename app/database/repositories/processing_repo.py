"""Repositories for current-affairs topics, article-topic links, and LLM usage logs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import case, delete, func, select
from sqlalchemy.orm import selectinload

from app.database.models.content import ArticleTopic, StudyNote, Topic
from app.database.models.operations import LLMUsageLog
from app.database.repositories.base import BaseRepository
from app.llm.schemas.common import LLMUsageMetrics


@dataclass(frozen=True)
class TopicLinkSpec:
    """Data required to link an article to a newly persisted Topic."""

    article_id: int
    relevance_score: Decimal
    is_primary: bool
    classification_meta: dict[str, Any]


@dataclass(frozen=True)
class TopicWriteSpec:
    """Consolidated topic and its article links ready for transactional persistence."""

    target_date: date
    slug: str
    title: str
    category: str
    topic_tags: list[str]
    summary: str
    consolidation_status: str
    display_order: int
    links: list[TopicLinkSpec]


@dataclass(frozen=True)
class LLMUsageSummaryRow:
    """Aggregated token and cost telemetry grouped by task, model, and prompt version."""

    task_type: str
    model_name: str
    prompt_version: str
    total_calls: int
    successful_calls: int
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: Decimal


class TopicRepository(BaseRepository[Topic]):
    """Persistence operations for consolidated topics and article mappings."""

    model = Topic

    async def list_by_date(self, target_date: date) -> list[Topic]:
        """List consolidated topics for an IST date with linked articles eager-loaded."""
        stmt = (
            select(Topic)
            .where(Topic.target_date == target_date)
            .options(selectinload(Topic.article_links).selectinload(ArticleTopic.article))
            .order_by(Topic.display_order, Topic.id)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def has_study_notes_for_date(self, target_date: date) -> bool:
        """Return True if any topics for `target_date` already have generated study notes."""
        stmt = (
            select(StudyNote.id)
            .join(Topic, StudyNote.topic_id == Topic.id)
            .where(Topic.target_date == target_date)
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def get_cached_classifications_for_date(
        self, target_date: date
    ) -> dict[int, dict[str, Any]]:
        """Return cached classification metadata per article_id from existing Topic links."""
        stmt = (
            select(ArticleTopic.article_id, ArticleTopic.classification_meta)
            .join(Topic, ArticleTopic.topic_id == Topic.id)
            .where(Topic.target_date == target_date)
        )
        result = await self._session.execute(stmt)
        cached: dict[int, dict[str, Any]] = {}
        for article_id, meta in result.all():
            if isinstance(meta, dict) and article_id not in cached:
                cached[article_id] = meta
        return cached

    async def replace_topics_for_date(
        self, target_date: date, specs: list[TopicWriteSpec]
    ) -> list[Topic]:
        """Replace all topics and article_topic links for `target_date` transactionally."""
        await self._session.execute(delete(Topic).where(Topic.target_date == target_date))
        await self._session.flush()

        created: list[Topic] = []
        for spec in specs:
            topic = Topic(
                target_date=spec.target_date,
                slug=spec.slug,
                title=spec.title,
                category=spec.category,
                topic_tags=spec.topic_tags,
                summary=spec.summary,
                consolidation_status=spec.consolidation_status,
                display_order=spec.display_order,
            )
            self.add(topic)
            await self.flush()

            for link in spec.links:
                self._session.add(
                    ArticleTopic(
                        article_id=link.article_id,
                        topic_id=topic.id,
                        relevance_score=link.relevance_score,
                        is_primary=link.is_primary,
                        classification_meta=link.classification_meta,
                    )
                )
            created.append(topic)

        await self._session.flush()
        return created


class LLMUsageRepository(BaseRepository[LLMUsageLog]):
    """Persistence and reporting for OpenRouter LLM usage and cost telemetry."""

    model = LLMUsageLog

    async def record_usage(
        self, metrics: LLMUsageMetrics, target_date: date | None = None
    ) -> LLMUsageLog:
        """Persist a single LLM attempt log."""
        row = LLMUsageLog(
            target_date=target_date,
            task_type=metrics.task_type,
            model_name=metrics.model_name,
            prompt_version=metrics.prompt_version,
            input_tokens=metrics.input_tokens,
            output_tokens=metrics.output_tokens,
            estimated_cost_usd=metrics.estimated_cost_usd,
            latency_ms=metrics.latency_ms,
            success=metrics.success,
            error_message=metrics.error_message,
        )
        self.add(row)
        await self.flush()
        return row

    async def summarize_usage(
        self,
        target_date: date | None = None,
        *,
        since_date: date | None = None,
        until_date: date | None = None,
    ) -> list[LLMUsageSummaryRow]:
        """Aggregate LLM token counts and costs grouped by task, model, and prompt."""
        stmt = select(
            LLMUsageLog.task_type,
            LLMUsageLog.model_name,
            LLMUsageLog.prompt_version,
            func.count(LLMUsageLog.id).label("total_calls"),
            func.coalesce(func.sum(case((LLMUsageLog.success.is_(True), 1), else_=0)), 0).label(
                "successful_calls"
            ),
            func.coalesce(func.sum(LLMUsageLog.input_tokens), 0).label("input_tokens"),
            func.coalesce(func.sum(LLMUsageLog.output_tokens), 0).label("output_tokens"),
            func.coalesce(func.sum(LLMUsageLog.estimated_cost_usd), 0).label("estimated_cost_usd"),
        )
        if target_date is not None:
            stmt = stmt.where(LLMUsageLog.target_date == target_date)
        if since_date is not None:
            stmt = stmt.where(LLMUsageLog.target_date >= since_date)
        if until_date is not None:
            stmt = stmt.where(LLMUsageLog.target_date <= until_date)

        stmt = stmt.group_by(
            LLMUsageLog.task_type,
            LLMUsageLog.model_name,
            LLMUsageLog.prompt_version,
        ).order_by(LLMUsageLog.task_type, LLMUsageLog.model_name)

        result = await self._session.execute(stmt)
        return [
            LLMUsageSummaryRow(
                task_type=row.task_type,
                model_name=row.model_name,
                prompt_version=row.prompt_version,
                total_calls=int(row.total_calls),
                successful_calls=int(row.successful_calls),
                input_tokens=int(row.input_tokens),
                output_tokens=int(row.output_tokens),
                estimated_cost_usd=Decimal(str(row.estimated_cost_usd)),
            )
            for row in result.all()
        ]
