"""Tests for LLM domain validators (taxonomy alignment and article coverage)."""

from __future__ import annotations

from pathlib import Path

import pytest
from app.database.models.content import TopicCategory
from app.llm.schemas.classification import (
    ArticleClassificationOutput,
    ConsolidatedTopicDraft,
    TopicConsolidationOutput,
)
from app.llm.validators import (
    LLMValidationError,
    validate_classification_against_taxonomy,
    validate_consolidation_coverage,
)
from app.processing.taxonomy import TopicTaxonomyRegistry


def _taxonomy() -> TopicTaxonomyRegistry:
    return TopicTaxonomyRegistry.from_yaml(Path("config/categories.yaml"))


def test_validate_classification_reconciles_mismatched_category() -> None:
    taxonomy = _taxonomy()
    raw = ArticleClassificationOutput(
        primary_category=TopicCategory.SOCIETY_CULTURE,  # deliberately mismatched for trade deal
        secondary_categories=[TopicCategory.ECONOMY_MARKETS],
        topic_codes=["WORLD_BILATERAL_TRADE"],
        topic_title="India-EU Free Trade Agreement",
        key_entities=["India", "European Union"],
        relevance_score=0.92,
        summary="India and EU concluded trade negotiations.",
        rationale="Bilateral trade and strategic partnership under world geopolitics.",
    )
    validated = validate_classification_against_taxonomy(raw, taxonomy)
    assert validated.primary_category == TopicCategory.WORLD_GEOPOLITICS


def test_validate_classification_rejects_unknown_topic_code() -> None:
    taxonomy = _taxonomy()
    raw = ArticleClassificationOutput(
        primary_category=TopicCategory.INDIA_GOVERNANCE,
        topic_codes=["UNKNOWN_INVENTED_CODE"],
        topic_title="Test",
        relevance_score=0.5,
        summary="Summary text long enough for validation.",
        rationale="Rationale text.",
    )
    with pytest.raises(LLMValidationError, match="Unknown topic codes"):
        validate_classification_against_taxonomy(raw, taxonomy)


def test_validate_classification_strips_parenthetical_category_suffix() -> None:
    taxonomy = _taxonomy()
    raw = ArticleClassificationOutput(
        primary_category=TopicCategory.WORLD_GEOPOLITICS,
        topic_codes=["WORLD_BILATERAL_TRADE (WORLD_GEOPOLITICS)"],
        topic_title="India-EU FTA",
        relevance_score=0.9,
        summary="India and EU signed a bilateral trade agreement.",
        rationale="Trade diplomacy.",
    )
    validated = validate_classification_against_taxonomy(raw, taxonomy)
    assert validated.topic_codes == ["WORLD_BILATERAL_TRADE"]


def test_validate_consolidation_rejects_missing_or_invented_article_ids() -> None:
    taxonomy = _taxonomy()

    missing_out = TopicConsolidationOutput(
        topics=[
            ConsolidatedTopicDraft(
                title="PAC",
                slug="pac",
                category=TopicCategory.INDIA_GOVERNANCE,
                topic_codes=["GOV_PARLIAMENT_POLICY"],
                summary="Public Accounts Committee overview.",
                article_ids=[1],
                primary_article_id=1,
            )
        ]
    )
    with pytest.raises(LLMValidationError, match="dropped expected article_ids"):
        validate_consolidation_coverage(missing_out, expected_article_ids={1, 2}, taxonomy=taxonomy)

    invented_out = TopicConsolidationOutput(
        topics=[
            ConsolidatedTopicDraft(
                title="PAC",
                slug="pac",
                category=TopicCategory.INDIA_GOVERNANCE,
                topic_codes=["GOV_PARLIAMENT_POLICY"],
                summary="Public Accounts Committee overview.",
                article_ids=[1, 999],
                primary_article_id=1,
            )
        ]
    )
    with pytest.raises(LLMValidationError, match="invented unknown article_ids"):
        validate_consolidation_coverage(invented_out, expected_article_ids={1}, taxonomy=taxonomy)
