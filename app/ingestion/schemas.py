"""Pydantic schemas and configuration loader for content ingestion."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field


class SourceConfig(BaseModel):
    """Declarative configuration for a current-affairs website source."""

    slug: str
    name: str
    adapter_name: str
    is_active: bool = True
    base_url: str
    listing_url: str
    sitemap_url: str | None = None
    allowed_hosts: list[str] = Field(default_factory=list)
    include_url_patterns: list[str] = Field(default_factory=list)
    exclude_url_patterns: list[str] = Field(default_factory=list)
    request_delay_seconds: float = Field(default=1.5, ge=0.0, le=60.0)


class SourcesFileConfig(BaseModel):
    """Root structure of `config/sources.yaml`."""

    sources: dict[str, SourceConfig]


def load_sources_config(path: Path) -> dict[str, SourceConfig]:
    """Safely load and validate source configurations from YAML."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        return {}
    parsed = SourcesFileConfig.model_validate(raw)
    return parsed.sources


class DiscoveredArticle(BaseModel):
    """Article or composite daily page discovered from a listing or sitemap."""

    url: str
    canonical_url: str
    title: str
    published_date_ist: date | None = None
    discovery_method: str = "listing"
    metadata: dict[str, Any] = Field(default_factory=dict)


class FetchedDocument(BaseModel):
    """Raw HTTP response returned by a fetcher."""

    url: str
    final_url: str
    status_code: int
    content_type: str | None = None
    html: str
    fetched_at: datetime


class ExtractedLink(BaseModel):
    """Validated hyperlink preserved from article content."""

    text: str
    url: str


class ExtractedArticle(BaseModel):
    """Normalized article extracted from a fetched HTML page."""

    external_id: str | None = None
    title: str
    url: str
    canonical_url: str
    author: str | None = None
    published_at: datetime | None = None
    published_date_ist: date | None = None
    content_markdown: str
    headings: list[str] = Field(default_factory=list)
    links: list[ExtractedLink] = Field(default_factory=list)
    tables_count: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)


class DeduplicationDecision(BaseModel):
    """Result of 3-level deduplication check."""

    is_duplicate: bool
    reason: str | None = None
    duplicate_of_article_id: int | None = None
    content_hash: str
    normalized_hash: str


class IngestionRunResult(BaseModel):
    """Summary metrics for an ingestion run."""

    source_slug: str
    discovered_pages: int = 0
    skipped_existing_pages: int = 0
    fetched_pages: int = 0
    failed_pages: int = 0
    extracted_articles: int = 0
    stored_articles: int = 0
    duplicate_articles: int = 0
    dry_run: bool = False
