"""Multi-level deterministic article deduplication."""

from __future__ import annotations

import hashlib
import re
import unicodedata

from app.database.repositories.ingestion_repo import ArticleRepository
from app.ingestion.schemas import DeduplicationDecision, ExtractedArticle

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_NON_ALNUM_RE = re.compile(r"[^\w\s]", re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+")


def compute_content_hash(content: str) -> str:
    """Compute SHA-256 hash of exact extracted content (with normalized line endings)."""
    normalized_lines = content.replace("\r\n", "\n").replace("\r", "\n").strip()
    return hashlib.sha256(normalized_lines.encode("utf-8")).hexdigest()


def normalize_text_for_hash(content: str) -> str:
    """Normalize text for Level-3 near-exact deduplication."""
    text = unicodedata.normalize("NFKC", content)
    text = _MD_LINK_RE.sub(r"\1", text)
    text = text.lower()
    text = _NON_ALNUM_RE.sub(" ", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text


def compute_normalized_hash(content: str) -> str:
    """Compute SHA-256 hash of normalized text."""
    return hashlib.sha256(normalize_text_for_hash(content).encode("utf-8")).hexdigest()


class ArticleDeduplicator:
    """Checks Level 1 (canonical URL), Level 2 (content hash), and Level 3 (normalized hash)."""

    def __init__(self, article_repo: ArticleRepository) -> None:
        self._article_repo = article_repo

    async def check(
        self,
        article: ExtractedArticle,
        *,
        allow_same_canonical_update: bool = False,
    ) -> DeduplicationDecision:
        """Evaluate whether an extracted article duplicates an existing stored article."""
        content_hash = compute_content_hash(article.content_markdown)
        normalized_hash = compute_normalized_hash(article.content_markdown)

        existing_url = await self._article_repo.get_by_canonical_url(article.canonical_url)
        if existing_url is not None and not allow_same_canonical_update:
            return DeduplicationDecision(
                is_duplicate=True,
                reason="canonical_url",
                duplicate_of_article_id=existing_url.id,
                content_hash=content_hash,
                normalized_hash=normalized_hash,
            )

        exclude_id = existing_url.id if existing_url is not None else None

        exact_match = await self._article_repo.find_by_content_hash(
            content_hash, exclude_article_id=exclude_id
        )
        if exact_match is not None:
            return DeduplicationDecision(
                is_duplicate=True,
                reason="content_hash",
                duplicate_of_article_id=exact_match.id,
                content_hash=content_hash,
                normalized_hash=normalized_hash,
            )

        norm_match = await self._article_repo.find_by_normalized_hash(
            normalized_hash, exclude_article_id=exclude_id
        )
        if norm_match is not None:
            return DeduplicationDecision(
                is_duplicate=True,
                reason="normalized_hash",
                duplicate_of_article_id=norm_match.id,
                content_hash=content_hash,
                normalized_hash=normalized_hash,
            )

        return DeduplicationDecision(
            is_duplicate=False,
            content_hash=content_hash,
            normalized_hash=normalized_hash,
        )
