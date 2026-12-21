"""Deterministic similarity heuristics to assist topic consolidation."""

from __future__ import annotations

import re

from pydantic import BaseModel

from app.processing.classification import ClassifiedArticle

_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "as",
        "at",
        "by",
        "for",
        "from",
        "in",
        "india",
        "indian",
        "into",
        "of",
        "on",
        "or",
        "the",
        "to",
        "under",
        "with",
    }
)
_WORD_RE = re.compile(r"[a-z0-9]+")


class ClusterHint(BaseModel):
    """Candidate overlap pair suggested to the topic consolidator."""

    article_ids: tuple[int, int]
    similarity_score: float
    shared_codes: list[str]
    shared_entities: list[str]


def _tokenize(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(text.lower()) if len(w) > 2 and w not in _STOPWORDS}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def build_clustering_hints(
    articles: list[ClassifiedArticle],
    *,
    min_score: float = 0.35,
) -> list[ClusterHint]:
    """Identify candidate overlapping articles based on entities, syllabus codes, and titles."""
    hints: list[ClusterHint] = []
    for i in range(len(articles)):
        left = articles[i]
        left_codes = set(left.classification.syllabus_codes)
        left_entities = {e.lower().strip() for e in left.classification.key_entities if e.strip()}
        left_tokens = _tokenize(left.title)

        for j in range(i + 1, len(articles)):
            right = articles[j]
            right_codes = set(right.classification.syllabus_codes)
            right_entities = {
                e.lower().strip() for e in right.classification.key_entities if e.strip()
            }
            right_tokens = _tokenize(right.title)

            code_sim = _jaccard(left_codes, right_codes)
            entity_sim = _jaccard(left_entities, right_entities)
            title_sim = _jaccard(left_tokens, right_tokens)
            combined = round((0.25 * code_sim) + (0.45 * entity_sim) + (0.30 * title_sim), 3)

            if combined >= min_score or len(left_entities & right_entities) >= 2:
                hints.append(
                    ClusterHint(
                        article_ids=(left.article_id, right.article_id),
                        similarity_score=combined,
                        shared_codes=sorted(left_codes & right_codes),
                        shared_entities=sorted(left_entities & right_entities),
                    )
                )

    hints.sort(key=lambda h: -h.similarity_score)
    return hints
