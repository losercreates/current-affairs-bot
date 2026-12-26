"""Unit tests for deterministic daily quiz planning."""

from __future__ import annotations

from collections import Counter
from datetime import date
from types import SimpleNamespace

from app.quizzes.planner import MAX_QUESTIONS_PER_TOPIC, plan_daily_quiz


def _make_topic(
    topic_id: int,
    *,
    category: str = "INDIA_GOVERNANCE",
    article_chars: int = 1200,
    article_count: int = 1,
    order: int = 0,
) -> object:
    links = [
        SimpleNamespace(article=SimpleNamespace(extracted_content="x" * article_chars))
        for _ in range(article_count)
    ]
    return SimpleNamespace(
        id=topic_id,
        target_date=date(2026, 12, 21),
        category=category,
        display_order=order or topic_id,
        article_links=links,
    )


def test_plan_8_topics_18_questions_covers_all_types_and_is_deterministic() -> None:
    topics = [
        _make_topic(1, category="WORLD_GEOPOLITICS", article_count=2, article_chars=3000),
        _make_topic(2, category="INDIA_GOVERNANCE", article_count=2, article_chars=2800),
        _make_topic(3, category="INDIA_GOVERNANCE", article_chars=1500),
        _make_topic(4, category="INDIA_GOVERNANCE", article_chars=1400),
        _make_topic(5, category="SCIENCE_TECH", article_chars=1800),
        _make_topic(6, category="SCIENCE_TECH", article_chars=1600),
        _make_topic(7, category="ENVIRONMENT_ENERGY", article_chars=1200),
        _make_topic(8, category="ECONOMY_MARKETS", article_chars=1100),
    ]
    p1 = plan_daily_quiz(topics, target_count=18)  # type: ignore[arg-type]
    p2 = plan_daily_quiz(topics, target_count=18)  # type: ignore[arg-type]

    slots_1 = [s for tp in p1 for s in tp.slots]
    slots_2 = [s for tp in p2 for s in tp.slots]
    assert slots_1 == slots_2
    assert len(slots_1) == 18
    assert all(len(tp.slots) >= 1 for tp in p1)

    types = Counter(s.question_type for s in slots_1)
    assert types == {
        "single_correct": 4,
        "multiple_statement": 4,
        "correct_incorrect": 3,
        "conceptual": 3,
        "match_following": 2,
        "assertion_reasoning": 2,
    }
    diffs = Counter(s.difficulty for s in slots_1)
    assert diffs == {"medium": 9, "easy": 5, "hard": 4}
    # Match-following assigned to content-richest topics
    match_topic_ids = {s.topic_id for s in slots_1 if s.question_type == "match_following"}
    assert match_topic_ids == {1, 2}


def test_plan_small_and_large_topic_counts() -> None:
    single = [_make_topic(1)]
    p_single = plan_daily_quiz(single, target_count=18)  # type: ignore[arg-type]
    assert len(p_single[0].slots) == MAX_QUESTIONS_PER_TOPIC

    many = [
        _make_topic(
            i,
            category=["INDIA_GOVERNANCE", "WORLD_GEOPOLITICS", "SCIENCE_TECH"][i % 3],
        )
        for i in range(1, 26)
    ]
    p_many = plan_daily_quiz(many, target_count=18)  # type: ignore[arg-type]
    assert len(p_many) == 18
    assert sum(len(tp.slots) for tp in p_many) == 18
    selected_cats = {tp.topic.category for tp in p_many}
    assert selected_cats == {"INDIA_GOVERNANCE", "WORLD_GEOPOLITICS", "SCIENCE_TECH"}


def test_plan_empty_returns_empty() -> None:
    assert plan_daily_quiz([], target_count=18) == []
