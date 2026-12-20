"""Tests for 3-level article deduplication."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from app.ingestion.deduplication import (
    ArticleDeduplicator,
    compute_content_hash,
    compute_normalized_hash,
)
from app.ingestion.schemas import ExtractedArticle


class _FakeArticleRepo:
    def __init__(self, articles: list[SimpleNamespace]) -> None:
        self._articles = articles

    async def get_by_canonical_url(self, canonical_url: str) -> SimpleNamespace | None:
        for art in self._articles:
            if art.canonical_url == canonical_url:
                return art
        return None

    async def find_by_content_hash(
        self, content_hash: str, *, exclude_article_id: int | None = None
    ) -> SimpleNamespace | None:
        for art in self._articles:
            if art.content_hash == content_hash and art.id != exclude_article_id:
                return art
        return None

    async def find_by_normalized_hash(
        self, normalized_hash: str, *, exclude_article_id: int | None = None
    ) -> SimpleNamespace | None:
        for art in self._articles:
            if art.normalized_hash == normalized_hash and art.id != exclude_article_id:
                return art
        return None


def _sample_article(url: str, content: str) -> ExtractedArticle:
    return ExtractedArticle(
        external_id="2026-12-18:gs2-ca1",
        title="Migration in a Changing World",
        url=url,
        canonical_url=url,
        published_date_ist=date(2026, 12, 18),
        content_markdown=content,
    )


async def test_deduplicator_detects_canonical_exact_and_normalized_duplicates() -> None:
    original_content = (
        "India received $150.71 billion in [remittances](https://example.com) in 2025."
    )
    stored = SimpleNamespace(
        id=42,
        canonical_url="https://www.insightsonindia.com/2026/12/18/post/#gs2-ca1",
        content_hash=compute_content_hash(original_content),
        normalized_hash=compute_normalized_hash(original_content),
    )
    dedup = ArticleDeduplicator(_FakeArticleRepo([stored]))  # type: ignore[arg-type]

    # Level 1: canonical URL match
    d1 = await dedup.check(_sample_article(stored.canonical_url, "Different text"))
    assert d1.is_duplicate is True
    assert d1.reason == "canonical_url"
    assert d1.duplicate_of_article_id == 42

    # Level 2: exact content hash match on different URL
    d2 = await dedup.check(
        _sample_article(
            "https://www.insightsonindia.com/2026/12/19/post/#gs2-ca1", original_content
        )
    )
    assert d2.is_duplicate is True
    assert d2.reason == "content_hash"
    assert d2.duplicate_of_article_id == 42

    # Level 3: normalized text hash match (different casing, punctuation, URL stripped)
    near_dup = "  INDIA received $150.71 billion in remittances in 2025!  "
    d3 = await dedup.check(
        _sample_article("https://www.insightsonindia.com/2026/12/19/post/#gs2-ca2", near_dup)
    )
    assert d3.is_duplicate is True
    assert d3.reason == "normalized_hash"
    assert d3.duplicate_of_article_id == 42

    # Unique content passes
    d4 = await dedup.check(
        _sample_article(
            "https://www.insightsonindia.com/2026/12/19/post/#gs3-ca1",
            "Quantum Risk Assessment Framework is a new initiative.",
        )
    )
    assert d4.is_duplicate is False
    assert d4.reason is None
