"""Tests for LLM domain validators (syllabus alignment and article coverage)."""

from __future__ import annotations

from pathlib import Path

import pytest
from app.database.models.content import GSPaper
from app.llm.schemas.classification import (
    ArticleClassificationOutput,
    ConsolidatedTopicDraft,
    TopicConsolidationOutput,
)
from app.llm.validators import (
    LLMValidationError,
    validate_classification_against_syllabus,
    validate_consolidation_coverage,
)
from app.processing.syllabus_mapping import SyllabusRegistry


def _syllabus() -> SyllabusRegistry:
    return SyllabusRegistry.from_yaml(Path("config/syllabus.yaml"))


def test_validate_classification_reconciles_mismatched_gs_paper() -> None:
    syllabus = _syllabus()
    raw = ArticleClassificationOutput(
        primary_gs_paper=GSPaper.GS_I,  # deliberately wrong for IR
        secondary_gs_papers=[GSPaper.GS_III],
        syllabus_codes=["GS2_IR_BILATERAL_REGIONAL"],
        topic_title="India-EU Free Trade Agreement",
        key_entities=["India", "European Union"],
        is_prelims_relevant=True,
        is_mains_relevant=True,
        relevance_score=0.92,
        summary="India and EU concluded trade negotiations.",
        rationale="Bilateral trade and strategic partnership under GS-II IR.",
    )
    validated = validate_classification_against_syllabus(raw, syllabus)
    assert validated.primary_gs_paper == GSPaper.GS_II


def test_validate_classification_rejects_unknown_syllabus_code() -> None:
    syllabus = _syllabus()
    raw = ArticleClassificationOutput(
        primary_gs_paper=GSPaper.GS_II,
        syllabus_codes=["GS99_INVENTED_CODE"],
        topic_title="Test",
        is_prelims_relevant=True,
        is_mains_relevant=False,
        relevance_score=0.5,
        summary="Summary text long enough for validation.",
        rationale="Rationale text.",
    )
    with pytest.raises(LLMValidationError, match="Unknown syllabus codes"):
        validate_classification_against_syllabus(raw, syllabus)


def test_validate_consolidation_rejects_missing_or_invented_article_ids() -> None:
    syllabus = _syllabus()

    missing_out = TopicConsolidationOutput(
        topics=[
            ConsolidatedTopicDraft(
                title="PAC",
                slug="pac",
                gs_paper=GSPaper.GS_II,
                syllabus_codes=["GS2_POLITY_PARLIAMENT_EXEC"],
                summary="Public Accounts Committee overview.",
                article_ids=[1],
                primary_article_id=1,
            )
        ]
    )
    with pytest.raises(LLMValidationError, match="dropped expected article_ids"):
        validate_consolidation_coverage(missing_out, expected_article_ids={1, 2}, syllabus=syllabus)

    invented_out = TopicConsolidationOutput(
        topics=[
            ConsolidatedTopicDraft(
                title="PAC",
                slug="pac",
                gs_paper=GSPaper.GS_II,
                syllabus_codes=["GS2_POLITY_PARLIAMENT_EXEC"],
                summary="Public Accounts Committee overview.",
                article_ids=[1, 999],
                primary_article_id=1,
            )
        ]
    )
    with pytest.raises(LLMValidationError, match="invented unknown article_ids"):
        validate_consolidation_coverage(invented_out, expected_article_ids={1}, syllabus=syllabus)
