"""Tests for Insights IAS discovery, XML security, and HttpFetcher resilience."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import defusedxml
import httpx
import pytest
from app.ingestion.adapters.insights_ias import InsightsIASAdapter
from app.ingestion.discovery.insights_ias import parse_hub_listing, parse_sitemap_xml
from app.ingestion.fetchers.http_fetcher import (
    BlockedSourceError,
    HttpFetcher,
    ResponseTooLargeError,
)
from app.ingestion.schemas import SourceConfig
from app.ingestion.url_utils import UnsafeURLError

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "insights_ias"


def _source_cfg() -> SourceConfig:
    return SourceConfig(
        slug="insights_ias",
        name="Insights IAS",
        adapter_name="insights_ias",
        base_url="https://www.insightsonindia.com",
        listing_url="https://www.insightsonindia.com/current-affairs-upsc/",
        sitemap_url="https://www.insightsonindia.com/post-sitemap.xml",
        allowed_hosts=["www.insightsonindia.com", "insightsonindia.com"],
        include_url_patterns=["/upsc-current-affairs-"],
        exclude_url_patterns=["magazine", "quiz", "editorial", "synopsis", "secure"],
        request_delay_seconds=0.0,
    )


def test_hub_listing_excludes_magazines_quizzes_and_editorials() -> None:
    html = (FIXTURES_DIR / "listing_hub.html").read_text(encoding="utf-8")
    discovered = parse_hub_listing(html, _source_cfg())

    urls = [d.canonical_url for d in discovered]
    assert urls == [
        "https://www.insightsonindia.com/2026/12/18/upsc-current-affairs-18-december-2026/",
        "https://www.insightsonindia.com/2026/12/17/upsc-current-affairs-17-december-2026/",
    ]
    assert discovered[0].published_date_ist == date(2026, 12, 18)
    assert discovered[1].published_date_ist == date(2026, 12, 17)


def test_sitemap_xml_filters_hosts_and_blocks_xxe() -> None:
    xml_bytes = (FIXTURES_DIR / "sitemap_sample.xml").read_bytes()
    discovered = parse_sitemap_xml(xml_bytes, _source_cfg())
    assert [d.canonical_url for d in discovered] == [
        "https://www.insightsonindia.com/2026/12/18/upsc-current-affairs-18-december-2026/"
    ]

    xxe_payload = b"""<?xml version="1.0"?>
    <!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://www.insightsonindia.com/&xxe;</loc></url>
    </urlset>"""
    with pytest.raises(defusedxml.EntitiesForbidden):
        parse_sitemap_xml(xxe_payload, _source_cfg())


async def test_http_fetcher_retries_503_and_blocks_403_and_oversized() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/retry-ok"):
            attempts["count"] += 1
            if attempts["count"] == 1:
                return httpx.Response(503, text="busy")
            return httpx.Response(200, text="<html>ok</html>")
        if request.url.path.endswith("/blocked"):
            return httpx.Response(403, text="Forbidden")
        if request.url.path.endswith("/redirect-evil"):
            return httpx.Response(302, headers={"Location": "https://169.254.169.254/latest"})
        if request.url.path.endswith("/huge"):
            return httpx.Response(200, content=b"x" * 2048)
        return httpx.Response(200, text=(FIXTURES_DIR / "listing_hub.html").read_text())

    transport = httpx.MockTransport(handler)
    fetcher = HttpFetcher(
        allowed_hosts={"www.insightsonindia.com"},
        request_delay_seconds=0.0,
        max_response_bytes=1024,
        transport=transport,
    )

    doc = await fetcher.fetch("https://www.insightsonindia.com/retry-ok")
    assert doc.status_code == 200
    assert attempts["count"] == 2

    with pytest.raises(BlockedSourceError):
        await fetcher.fetch("https://www.insightsonindia.com/blocked")

    with pytest.raises(UnsafeURLError):
        await fetcher.fetch("https://www.insightsonindia.com/redirect-evil")

    with pytest.raises(ResponseTooLargeError):
        await fetcher.fetch("https://www.insightsonindia.com/huge")


async def test_insights_adapter_discovers_via_mock_transport() -> None:
    listing_html = (FIXTURES_DIR / "listing_hub.html").read_text(encoding="utf-8")
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, text=listing_html))
    cfg = _source_cfg()
    fetcher = HttpFetcher(
        allowed_hosts=set(cfg.allowed_hosts),
        request_delay_seconds=0.0,
        transport=transport,
    )
    adapter = InsightsIASAdapter(cfg, fetcher)
    items = await adapter.discover_articles()
    assert len(items) == 2
