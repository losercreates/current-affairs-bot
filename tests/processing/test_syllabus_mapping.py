"""Tests for UPSC syllabus YAML loading and deterministic candidate pre-matching."""

from __future__ import annotations

from pathlib import Path

from app.database.models.content import GSPaper
from app.processing.syllabus_mapping import SyllabusRegistry


def test_syllabus_loads_all_papers_and_suggests_ir_for_india_eu_fta() -> None:
    registry = SyllabusRegistry.from_yaml(Path("config/syllabus.yaml"))
    papers = {t.gs_paper for t in registry.topics}
    assert papers == {
        GSPaper.GS_I,
        GSPaper.GS_II,
        GSPaper.GS_III,
        GSPaper.GS_IV,
        GSPaper.ESSAY,
        GSPaper.OTHER,
    }

    # Insights IAS mislabeled India-EU FTA as "GS 1" despite International Relations hint
    candidates = registry.suggest_candidates(
        title="India–EU free trade agreement",
        subject_hint="International Relations",
        content="The bilateral trade agreement expands export competitiveness.",
        top_k=3,
    )
    assert candidates
    top_topic, _score = candidates[0]
    assert top_topic.code == "GS2_IR_BILATERAL_REGIONAL"
    assert top_topic.gs_paper == GSPaper.GS_II
