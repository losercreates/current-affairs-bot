"""Insights IAS source adapter."""

from __future__ import annotations

from datetime import date

from app.ingestion.adapters.base import SourceAdapter, register_adapter
from app.ingestion.discovery.insights_ias import parse_hub_listing, parse_sitemap_xml
from app.ingestion.extractors.insights_ias import extract_insights_ias_articles
from app.ingestion.schemas import DiscoveredArticle, ExtractedArticle, FetchedDocument


class InsightsIASAdapter(SourceAdapter):
    """Adapter for https://www.insightsonindia.com/current-affairs-upsc/."""

    async def discover_articles(self, *, use_sitemap: bool = False) -> list[DiscoveredArticle]:
        """Discover daily current-affairs pages from the hub listing or XML sitemap."""
        if use_sitemap and self.source.sitemap_url:
            doc = await self.fetcher.fetch(self.source.sitemap_url)
            return parse_sitemap_xml(doc.html.encode("utf-8"), self.source)

        doc = await self.fetcher.fetch(self.source.listing_url)
        return parse_hub_listing(doc.html, self.source)

    async def fetch_article(self, url: str) -> FetchedDocument:
        """Fetch raw HTML for an Insights IAS page."""
        return await self.fetcher.fetch(url)

    async def extract_content(
        self,
        html: str,
        page_url: str,
        *,
        fallback_date_ist: date | None = None,
    ) -> list[ExtractedArticle]:
        """Extract topic blocks from an Insights IAS daily compilation page."""
        return extract_insights_ias_articles(
            html,
            page_url,
            fallback_date_ist=fallback_date_ist,
        )


register_adapter("insights_ias", InsightsIASAdapter)
