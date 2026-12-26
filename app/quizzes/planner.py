"""Deterministic daily quiz planner: topic quotas, question-type mix, and difficulty."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from app.database.models.content import Topic
from app.llm.schemas.quiz import Difficulty, QuestionType

MAX_QUESTIONS_PER_TOPIC = 6

# Base target distribution for an 18-question daily quiz across all 6 supported types.
_TYPE_WEIGHTS: list[tuple[QuestionType, int]] = [
    ("single_correct", 4),
    ("multiple_statement", 4),
    ("correct_incorrect", 3),
    ("conceptual", 3),
    ("match_following", 2),
    ("assertion_reasoning", 2),
]

_DIFFICULTY_WEIGHTS: list[tuple[Difficulty, int]] = [
    ("medium", 9),
    ("easy", 5),
    ("hard", 4),
]


@dataclass(frozen=True)
class QuestionSlot:
    """Planned slot assigning one question type and difficulty to a topic."""

    slot_id: str
    topic_id: int
    question_type: QuestionType
    difficulty: Difficulty


@dataclass(frozen=True)
class TopicQuizPlan:
    """All planned question slots belonging to a single consolidated topic."""

    topic: Topic
    slots: list[QuestionSlot]


def _largest_remainder_allocate[KeyT](
    weights: list[tuple[KeyT, int]],
    total: int,
) -> list[KeyT]:
    """Allocate `total` discrete slots matching `weights` via largest-remainder rounding."""
    if total <= 0:
        return []
    weight_sum = sum(w for _, w in weights)
    quotas: list[tuple[KeyT, int, float]] = []
    assigned = 0
    for key, w in weights:
        exact = (w / weight_sum) * total
        base = int(exact)
        quotas.append((key, base, exact - base))
        assigned += base

    remainder = total - assigned
    ranked = sorted(enumerate(quotas), key=lambda item: (-item[1][2], item[0]))
    counts: dict[int, int] = {idx: q[1] for idx, q in enumerate(quotas)}
    for pos in range(remainder):
        idx = ranked[pos][0]
        counts[idx] += 1

    # Interleave keys so types/difficulties spread evenly rather than clustering
    expanded: list[KeyT] = []
    max_bucket = max(counts.values(), default=0)
    for step in range(max_bucket):
        for idx, (key, _, _) in enumerate(quotas):
            if step < counts[idx]:
                expanded.append(key)
    return expanded


def _topic_content_chars(topic: Topic) -> int:
    return sum(len(link.article.extracted_content or "") for link in topic.article_links)


def _select_topics(topics: list[Topic], max_topics: int) -> list[Topic]:
    """Select up to `max_topics` topics, balancing article coverage and category diversity."""
    if len(topics) <= max_topics:
        return sorted(topics, key=lambda t: (t.display_order, t.id))

    by_category: dict[str, list[Topic]] = defaultdict(list)
    for topic in topics:
        by_category[topic.category].append(topic)

    for cat_topics in by_category.values():
        cat_topics.sort(key=lambda t: (-len(t.article_links), t.display_order, t.id))

    ordered_cats = sorted(
        by_category.keys(),
        key=lambda cat: (
            -len(by_category[cat][0].article_links),
            by_category[cat][0].display_order,
        ),
    )

    selected: list[Topic] = []
    while len(selected) < max_topics:
        progressed = False
        for cat in ordered_cats:
            bucket = by_category[cat]
            if bucket and len(selected) < max_topics:
                selected.append(bucket.pop(0))
                progressed = True
        if not progressed:
            break

    selected.sort(key=lambda t: (t.display_order, t.id))
    return selected


def plan_daily_quiz(
    topics: list[Topic],
    *,
    target_count: int = 18,
) -> list[TopicQuizPlan]:
    """Build a deterministic per-topic quiz plan covering all 6 question types."""
    if not topics or target_count <= 0:
        return []

    selected = _select_topics(topics, target_count)
    effective_total = min(target_count, len(selected) * MAX_QUESTIONS_PER_TOPIC)

    # Guarantee 1 slot per selected topic, then distribute remainder by article count & order
    slot_counts: dict[int, int] = {topic.id: 1 for topic in selected}
    remaining = effective_total - len(selected)
    priority_order = sorted(
        selected,
        key=lambda t: (-len(t.article_links), -_topic_content_chars(t), t.display_order, t.id),
    )
    while remaining > 0:
        progressed = False
        for topic in priority_order:
            if remaining <= 0:
                break
            if slot_counts[topic.id] < MAX_QUESTIONS_PER_TOPIC:
                slot_counts[topic.id] += 1
                remaining -= 1
                progressed = True
        if not progressed:
            break

    qtypes = _largest_remainder_allocate(_TYPE_WEIGHTS, effective_total)
    difficulties = _largest_remainder_allocate(_DIFFICULTY_WEIGHTS, effective_total)

    # Put `match_following` slots on content-rich topics first for stronger entity pairs
    richness_order = sorted(
        selected,
        key=lambda t: (-_topic_content_chars(t), -len(t.article_links), t.display_order, t.id),
    )
    assigned_types: dict[int, list[QuestionType]] = {t.id: [] for t in selected}

    match_types = [qt for qt in qtypes if qt == "match_following"]
    other_types = [qt for qt in qtypes if qt != "match_following"]

    for qt in match_types:
        placed = False
        for topic in richness_order:
            if (
                len(assigned_types[topic.id]) < slot_counts[topic.id]
                and qt not in assigned_types[topic.id]
            ):
                assigned_types[topic.id].append(qt)
                placed = True
                break
        if not placed:
            other_types.append(qt)

    # Round-robin remaining types across topics so each topic gets varied formats
    idx = 0
    while other_types:
        topic = selected[idx % len(selected)]
        if len(assigned_types[topic.id]) < slot_counts[topic.id]:
            assigned_types[topic.id].append(other_types.pop(0))
        idx += 1

    diff_idx = 0
    plans: list[TopicQuizPlan] = []
    for topic in selected:
        slots: list[QuestionSlot] = []
        for s_num, qt in enumerate(assigned_types[topic.id], start=1):
            slots.append(
                QuestionSlot(
                    slot_id=f"t{topic.id}_s{s_num}",
                    topic_id=topic.id,
                    question_type=qt,
                    difficulty=difficulties[diff_idx],
                )
            )
            diff_idx += 1
        plans.append(TopicQuizPlan(topic=topic, slots=slots))

    return plans
