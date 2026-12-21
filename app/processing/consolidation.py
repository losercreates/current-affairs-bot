"""Topic consolidation and end-to-end Phase 2 classification pipeline."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models.content import TopicCategory
from app.database.models.operations import JobStage, JobStatus
from app.database.repositories.ingestion_repo import ArticleRepository
from app.database.repositories.processing_repo import (
    TopicLinkSpec,
    TopicRepository,
    TopicWriteSpec,
)
from app.database.repositories.system_repo import ProcessingJobRepository
from app.llm.client import OpenRouterClient
from app.llm.prompts.loader import load_prompt
from app.llm.schemas.classification import TopicConsolidationOutput
from app.llm.validators import validate_consolidation_coverage
from app.logging import get_logger
from app.processing.classification import ArticleClassifier, ClassifiedArticle
from app.processing.taxonomy import TopicTaxonomyRegistry
from app.processing.topic_clustering import build_clustering_hints

logger = get_logger(__name__)

_CATEGORY_ORDER = {
    TopicCategory.WORLD_GEOPOLITICS.value: 1,
    TopicCategory.INDIA_GOVERNANCE.value: 2,
    TopicCategory.ECONOMY_MARKETS.value: 3,
    TopicCategory.SCIENCE_TECH.value: 4,
    TopicCategory.ENVIRONMENT_ENERGY.value: 5,
    TopicCategory.SOCIETY_CULTURE.value: 6,
    TopicCategory.GENERAL.value: 7,
}


class ClassificationRunResult(BaseModel):
    """Summary metrics returned by a Phase 2 classification & consolidation run."""

    target_date: date
    articles_found: int = 0
    articles_classified_llm: int = 0
    articles_reused_cache: int = 0
    topics_created: int = 0
    skipped_unchanged: bool = False
    dry_run: bool = False


class TopicConsolidator:
    """Consolidates classified articles into ordered current-affairs topics."""

    def __init__(
        self,
        *,
        llm_client: OpenRouterClient,
        taxonomy: TopicTaxonomyRegistry,
        prompt_name: str = "consolidation_v2",
    ) -> None:
        self._llm = llm_client
        self._taxonomy = taxonomy
        self._prompt = load_prompt(prompt_name)
        self._taxonomy_text = taxonomy.render_prompt_taxonomy()

    @property
    def prompt_version(self) -> str:
        """Return active consolidation prompt version."""
        return self._prompt.version

    async def consolidate(
        self,
        classified: list[ClassifiedArticle],
        *,
        target_date: date,
    ) -> TopicConsolidationOutput:
        """Group classified articles into ordered consolidated topics."""
        if not classified:
            raise ValueError("Cannot consolidate an empty list of classified articles")

        hints = build_clustering_hints(classified)
        hints_text = (
            json.dumps([h.model_dump() for h in hints], indent=2)
            if hints
            else "No high-overlap pairs detected; keep distinct items separate."
        )

        compact_articles = [
            {
                "article_id": item.article_id,
                "title": item.title,
                "primary_category": item.classification.primary_category.value,
                "topic_codes": item.classification.topic_codes,
                "key_entities": item.classification.key_entities,
                "summary": item.classification.summary,
            }
            for item in classified
        ]

        user_prompt = self._prompt.render_user(
            target_date=target_date.isoformat(),
            category_taxonomy=self._taxonomy_text,
            clustering_hints=hints_text,
            classified_articles=json.dumps(compact_articles, ensure_ascii=False, indent=2),
        )

        result = await self._llm.generate_structured(
            task_type=self._prompt.task_type,
            prompt_version=self._prompt.version,
            system_prompt=self._prompt.system_prompt,
            user_prompt=user_prompt,
            response_model=TopicConsolidationOutput,
            target_date=target_date,
        )

        expected_ids = {item.article_id for item in classified}
        validated = validate_consolidation_coverage(
            result.output,
            expected_article_ids=expected_ids,
            taxonomy=self._taxonomy,
        )

        ordered_topics = sorted(
            validated.topics,
            key=lambda t: (_CATEGORY_ORDER.get(t.category.value, 99), t.slug),
        )
        return TopicConsolidationOutput(topics=ordered_topics)


class TopicPipeline:
    """Orchestrates classification, topic mapping, consolidation, and DB persistence."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        classifier: ArticleClassifier,
        consolidator: TopicConsolidator,
    ) -> None:
        self._session = session
        self._classifier = classifier
        self._consolidator = consolidator
        self._article_repo = ArticleRepository(session)
        self._topic_repo = TopicRepository(session)
        self._job_repo = ProcessingJobRepository(session)

    async def _mark_stage(
        self,
        target_date: date,
        stage: JobStage,
        status: JobStatus,
        *,
        dry_run: bool,
        error_message: str | None = None,
    ) -> None:
        if dry_run:
            return
        job, _ = await self._job_repo.get_or_create_stage(target_date, stage)
        await self._job_repo.mark_status(job, status, error_message=error_message)

    async def run(
        self,
        *,
        target_date: date,
        force: bool = False,
        dry_run: bool = False,
    ) -> ClassificationRunResult:
        """Classify extracted articles and persist consolidated topics for `target_date`."""
        articles = await self._article_repo.list_extracted_by_date(target_date)
        result = ClassificationRunResult(
            target_date=target_date,
            articles_found=len(articles),
            dry_run=dry_run,
        )
        if not articles:
            return result

        existing_topics = await self._topic_repo.list_by_date(target_date)
        cached_meta_by_article = await self._topic_repo.get_cached_classifications_for_date(
            target_date
        )

        if not force and existing_topics:
            covered_ids = {
                link.article_id for topic in existing_topics for link in topic.article_links
            }
            expected_ids = {art.id for art in articles}
            hashes_match = all(
                cached_meta_by_article.get(art.id, {}).get("content_hash") == art.content_hash
                and cached_meta_by_article.get(art.id, {}).get("classification_prompt_version")
                == self._classifier.prompt_version
                and cached_meta_by_article.get(art.id, {}).get("consolidation_prompt_version")
                == self._consolidator.prompt_version
                for art in articles
            )
            if covered_ids == expected_ids and hashes_match:
                result.articles_reused_cache = len(articles)
                result.topics_created = len(existing_topics)
                result.skipped_unchanged = True
                return result

        if not dry_run and await self._topic_repo.has_study_notes_for_date(target_date):
            raise RuntimeError(
                f"Cannot replace topics for {target_date.isoformat()} "
                "because study notes already exist"
            )

        await self._mark_stage(target_date, JobStage.CLASSIFY, JobStatus.RUNNING, dry_run=dry_run)
        try:
            classified = await self._classifier.classify_batch(
                articles,
                target_date=target_date,
                cached_by_article_id=cached_meta_by_article,
                force=force,
            )
        except Exception as exc:
            await self._mark_stage(
                target_date,
                JobStage.CLASSIFY,
                JobStatus.FAILED,
                dry_run=dry_run,
                error_message=str(exc)[:500],
            )
            if not dry_run:
                await self._session.commit()
            raise

        result.articles_reused_cache = sum(1 for item in classified if item.from_cache)
        result.articles_classified_llm = len(classified) - result.articles_reused_cache
        await self._mark_stage(target_date, JobStage.CLASSIFY, JobStatus.COMPLETED, dry_run=dry_run)

        await self._mark_stage(
            target_date, JobStage.CONSOLIDATE, JobStatus.RUNNING, dry_run=dry_run
        )
        try:
            consolidated = await self._consolidator.consolidate(classified, target_date=target_date)
        except Exception as exc:
            await self._mark_stage(
                target_date,
                JobStage.CONSOLIDATE,
                JobStatus.FAILED,
                dry_run=dry_run,
                error_message=str(exc)[:500],
            )
            if not dry_run:
                await self._session.commit()
            raise

        classified_by_id = {c.article_id: c for c in classified}
        write_specs: list[TopicWriteSpec] = []
        for idx, draft in enumerate(consolidated.topics, start=1):
            links: list[TopicLinkSpec] = []
            for aid in draft.article_ids:
                c = classified_by_id[aid]
                links.append(
                    TopicLinkSpec(
                        article_id=aid,
                        relevance_score=Decimal(f"{c.classification.relevance_score:.4f}"),
                        is_primary=(aid == draft.primary_article_id),
                        classification_meta={
                            "content_hash": c.content_hash,
                            "classification_prompt_version": c.prompt_version,
                            "consolidation_prompt_version": self._consolidator.prompt_version,
                            "classification_model": c.model_used,
                            "classification": c.classification.model_dump(mode="json"),
                        },
                    )
                )
            write_specs.append(
                TopicWriteSpec(
                    target_date=target_date,
                    slug=draft.slug,
                    title=draft.title,
                    category=draft.category.value,
                    topic_tags=draft.topic_codes,
                    summary=draft.summary,
                    consolidation_status="consolidated",
                    display_order=idx,
                    links=links,
                )
            )

        result.topics_created = len(write_specs)
        if not dry_run:
            await self._topic_repo.replace_topics_for_date(target_date, write_specs)
            await self._mark_stage(
                target_date, JobStage.CONSOLIDATE, JobStatus.COMPLETED, dry_run=False
            )
            await self._session.commit()

        logger.info("topic_pipeline_finished", **result.model_dump(mode="json"))
        return result
