"""Article-level current-affairs classification and topic mapping service."""

from __future__ import annotations

from datetime import date
from typing import Any

from pydantic import BaseModel, ValidationError

from app.database.models.ingestion import Article
from app.llm.client import OpenRouterClient
from app.llm.prompts.loader import load_prompt
from app.llm.schemas.classification import ArticleClassificationOutput
from app.llm.validators import validate_classification_against_taxonomy
from app.logging import get_logger
from app.processing.taxonomy import TopicTaxonomyRegistry

logger = get_logger(__name__)

_MAX_CONTENT_CHARS = 6000


class ClassifiedArticle(BaseModel):
    """Article paired with validated category classification metadata."""

    article_id: int
    title: str
    content_hash: str
    classification: ArticleClassificationOutput
    prompt_version: str
    model_used: str
    from_cache: bool = False


class ArticleClassifier:
    """Classifies extracted articles against `config/categories.yaml` via OpenRouter."""

    def __init__(
        self,
        *,
        llm_client: OpenRouterClient,
        taxonomy: TopicTaxonomyRegistry,
        prompt_name: str = "classification_v2",
    ) -> None:
        self._llm = llm_client
        self._taxonomy = taxonomy
        self._prompt = load_prompt(prompt_name)
        self._taxonomy_text = taxonomy.render_prompt_taxonomy()

    @property
    def prompt_version(self) -> str:
        """Return active prompt template version."""
        return self._prompt.version

    def _try_from_cache(
        self,
        article: Article,
        cached_meta: dict[str, Any] | None,
    ) -> ClassifiedArticle | None:
        if not cached_meta:
            return None
        if cached_meta.get("content_hash") != article.content_hash:
            return None
        if cached_meta.get("classification_prompt_version") != self._prompt.version:
            return None
        raw_cls = cached_meta.get("classification")
        if not isinstance(raw_cls, dict):
            return None
        try:
            parsed = ArticleClassificationOutput.model_validate(raw_cls)
            validated = validate_classification_against_taxonomy(parsed, self._taxonomy)
        except (ValidationError, ValueError):
            return None

        return ClassifiedArticle(
            article_id=article.id,
            title=article.title,
            content_hash=article.content_hash or "",
            classification=validated,
            prompt_version=self._prompt.version,
            model_used=str(cached_meta.get("classification_model") or "cached"),
            from_cache=True,
        )

    async def classify_article(
        self,
        article: Article,
        *,
        target_date: date,
        cached_meta: dict[str, Any] | None = None,
        force: bool = False,
    ) -> ClassifiedArticle:
        """Classify a single article, reusing cached metadata if unchanged."""
        if not force:
            cached = self._try_from_cache(article, cached_meta)
            if cached is not None:
                return cached

        meta = article.metadata_json or {}
        subject_hint = str(meta.get("subject_hint") or "")
        source_badge = str(meta.get("gs_badge") or "none")
        section_group = str(meta.get("section_group") or "none")
        content_text = (article.extracted_content or "")[:_MAX_CONTENT_CHARS]

        candidates = self._taxonomy.suggest_candidates(
            title=article.title,
            subject_hint=subject_hint,
            content=content_text,
            top_k=5,
        )
        hints_text = (
            "\n".join(
                f"- code={t.code} | category={t.category.value} | score={score}"
                for t, score in candidates
            )
            if candidates
            else "No strong keyword pre-matches."
        )

        user_prompt = self._prompt.render_user(
            category_taxonomy=self._taxonomy_text,
            candidate_hints=hints_text,
            source_badge=source_badge,
            section_group=section_group,
            subject_hint=subject_hint or "none",
            title=article.title,
            content=content_text,
        )

        result = await self._llm.generate_structured(
            task_type=self._prompt.task_type,
            prompt_version=self._prompt.version,
            system_prompt=self._prompt.system_prompt,
            user_prompt=user_prompt,
            response_model=ArticleClassificationOutput,
            target_date=target_date,
        )
        validated = validate_classification_against_taxonomy(result.output, self._taxonomy)
        return ClassifiedArticle(
            article_id=article.id,
            title=article.title,
            content_hash=article.content_hash or "",
            classification=validated,
            prompt_version=self._prompt.version,
            model_used=result.usage.model_name,
            from_cache=False,
        )

    async def classify_batch(
        self,
        articles: list[Article],
        *,
        target_date: date,
        cached_by_article_id: dict[int, dict[str, Any]] | None = None,
        force: bool = False,
    ) -> list[ClassifiedArticle]:
        """Classify a batch of articles for a digest date."""
        cache = cached_by_article_id or {}
        classified: list[ClassifiedArticle] = []
        for article in articles:
            item = await self.classify_article(
                article,
                target_date=target_date,
                cached_meta=cache.get(article.id),
                force=force,
            )
            classified.append(item)
        return classified
