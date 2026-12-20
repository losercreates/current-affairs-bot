"""Base `SourceAdapter` abstraction and adapter registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date

from app.ingestion.fetchers.http_fetcher import Fetcher
from app.ingestion.schemas import (
    DiscoveredArticle,
    ExtractedArticle,
    FetchedDocument,
    SourceConfig,
)


class SourceAdapter(ABC):
    """Common interface implemented by every current-affairs website adapter."""

    def __init__(self, source: SourceConfig, fetcher: Fetcher) -> None:
        self.source = source
        self.fetcher = fetcher

    @abstractmethod
    async def discover_articles(self, *, use_sitemap: bool = False) -> list[DiscoveredArticle]:
        """Discover candidate article/page URLs from the source."""

    @abstractmethod
    async def fetch_article(self, url: str) -> FetchedDocument:
        """Fetch raw HTML for a discovered URL."""

    @abstractmethod
    async def extract_content(
        self,
        html: str,
        page_url: str,
        *,
        fallback_date_ist: date | None = None,
    ) -> list[ExtractedArticle]:
        """Extract normalized article(s) from raw HTML."""


_ADAPTER_REGISTRY: dict[str, type[SourceAdapter]] = {}


def register_adapter(name: str, adapter_cls: type[SourceAdapter]) -> None:
    """Register a concrete SourceAdapter implementation by name."""
    _ADAPTER_REGISTRY[name] = adapter_cls


def get_adapter(adapter_name: str, source: SourceConfig, fetcher: Fetcher) -> SourceAdapter:
    """Instantiate a registered SourceAdapter."""
    cls = _ADAPTER_REGISTRY.get(adapter_name)
    if cls is None:
        raise ValueError(f"Unknown source adapter: {adapter_name!r}")
    return cls(source=source, fetcher=fetcher)
