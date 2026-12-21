"""Domain validators for structured LLM outputs beyond JSON schema checks."""

from __future__ import annotations

import re

from app.database.models.content import GSPaper
from app.llm.schemas.classification import (
    ArticleClassificationOutput,
    TopicConsolidationOutput,
)
from app.processing.syllabus_mapping import SyllabusRegistry

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9-]+")
_CODE_ANNOTATION_RE = re.compile(r"\s*\([^)]*\)\s*$")


def _normalize_syllabus_code(code: str) -> str:
    return _CODE_ANNOTATION_RE.sub("", code.strip())


class LLMValidationError(ValueError):
    """Raised when an LLM output violates domain constraints or invents IDs/tags."""


def validate_classification_against_syllabus(
    output: ArticleClassificationOutput,
    syllabus: SyllabusRegistry,
) -> ArticleClassificationOutput:
    """Validate that syllabus_codes exist in `syllabus.yaml` and align primary GS paper."""
    normalized_codes = [_normalize_syllabus_code(code) for code in output.syllabus_codes]
    unknown = [code for code in normalized_codes if not syllabus.has_code(code)]
    if unknown:
        raise LLMValidationError(f"Unknown syllabus codes returned by LLM: {unknown}")

    primary_topic = syllabus.get_topic(normalized_codes[0])
    updates: dict[str, object] = {}
    if normalized_codes != output.syllabus_codes:
        updates["syllabus_codes"] = normalized_codes
    if (
        output.primary_gs_paper != GSPaper.ESSAY
        and primary_topic.gs_paper != output.primary_gs_paper
    ):
        updates["primary_gs_paper"] = primary_topic.gs_paper

    return output.model_copy(update=updates) if updates else output


def validate_consolidation_coverage(
    output: TopicConsolidationOutput,
    *,
    expected_article_ids: set[int],
    syllabus: SyllabusRegistry,
) -> TopicConsolidationOutput:
    """Verify 100% article coverage, valid IDs, valid syllabus codes, and unique slugs."""
    if not expected_article_ids:
        raise LLMValidationError("Cannot consolidate an empty article set")

    assigned_ids: set[int] = set()
    used_slugs: set[str] = set()
    validated_topics = []

    for topic in output.topics:
        normalized_codes = [_normalize_syllabus_code(c) for c in topic.syllabus_codes]
        unknown_codes = [c for c in normalized_codes if not syllabus.has_code(c)]
        if unknown_codes:
            raise LLMValidationError(
                f"Unknown syllabus codes in topic {topic.title!r}: {unknown_codes}"
            )

        topic_ids = set(topic.article_ids)
        invented = topic_ids - expected_article_ids
        if invented:
            raise LLMValidationError(
                f"LLM invented unknown article_ids {sorted(invented)} in topic {topic.title!r}"
            )

        if topic.primary_article_id not in topic_ids:
            raise LLMValidationError(
                f"primary_article_id={topic.primary_article_id} not in "
                f"topic article_ids={topic.article_ids}"
            )

        assigned_ids.update(topic_ids)

        base_slug = _SLUG_CLEAN_RE.sub("-", topic.slug.lower().strip()).strip("-") or "topic"
        candidate_slug = f"{topic.gs_paper.value.lower().replace('_', '-')}-{base_slug}"[:240]
        final_slug = candidate_slug
        suffix = 2
        while final_slug in used_slugs:
            final_slug = f"{candidate_slug[:230]}-{suffix}"
            suffix += 1
        used_slugs.add(final_slug)

        validated_topics.append(
            topic.model_copy(update={"slug": final_slug, "syllabus_codes": normalized_codes})
        )

    missing = expected_article_ids - assigned_ids
    if missing:
        raise LLMValidationError(f"Consolidation dropped expected article_ids: {sorted(missing)}")

    return TopicConsolidationOutput(topics=validated_topics)
