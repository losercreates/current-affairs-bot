"""Tests for current-affairs category YAML loading and candidate pre-matching."""

from __future__ import annotations

from pathlib import Path

from app.database.models.content import TopicCategory
from app.processing.taxonomy import TopicTaxonomyRegistry


def test_taxonomy_loads_all_categories_and_suggests_world_trade_for_india_eu_fta() -> None:
    registry = TopicTaxonomyRegistry.from_yaml(Path("config/categories.yaml"))
    categories = {t.category for t in registry.topics}
    assert categories == {
        TopicCategory.INDIA_GOVERNANCE,
        TopicCategory.ECONOMY_MARKETS,
        TopicCategory.WORLD_GEOPOLITICS,
        TopicCategory.SCIENCE_TECH,
        TopicCategory.ENVIRONMENT_ENERGY,
        TopicCategory.SOCIETY_CULTURE,
        TopicCategory.GENERAL,
    }

    # Source site may mislabel the badge, but subject_hint and title identify world trade
    candidates = registry.suggest_candidates(
        title="India–EU free trade agreement",
        subject_hint="International Relations",
        content="The bilateral trade agreement expands export competitiveness.",
        top_k=3,
    )
    assert candidates
    top_topic, _score = candidates[0]
    assert top_topic.code == "WORLD_BILATERAL_TRADE"
    assert top_topic.category == TopicCategory.WORLD_GEOPOLITICS
