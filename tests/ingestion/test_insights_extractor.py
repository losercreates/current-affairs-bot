"""Regression tests for Insights IAS HTML extraction."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from app.ingestion.extractors.insights_ias import extract_insights_ias_articles

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "insights_ias"


def test_extracts_all_topic_blocks_with_tables_lists_and_safe_links() -> None:
    html = (FIXTURES_DIR / "daily_2026_12_18.html").read_text(encoding="utf-8")
    page_url = "https://www.insightsonindia.com/2026/12/18/upsc-current-affairs-18-december-2026/"

    articles = extract_insights_ias_articles(html, page_url)
    assert len(articles) == 2

    first = articles[0]
    assert first.external_id == "2026-12-18:gs2-ca1"
    assert first.title == "Migration in a Changing World"
    assert first.canonical_url == f"{page_url}#gs2-ca1"
    assert first.author == "Insights Editor"
    assert first.published_date_ist == date(2026, 12, 18)
    assert first.tables_count == 1
    assert first.metadata["section_group"] == "GS Paper 2"
    assert first.metadata["gs_badge"] == "GS 2"
    assert "Population and associated issues" in first.metadata["subject_hint"]

    # Preserves nested lists, Markdown table, and safe links while stripping javascript: URLs
    assert "- **India's migration profile:**" in first.content_markdown
    assert "  - Remittances reached $150.71 billion in 2025." in first.content_markdown
    assert "| **Initiative** | **Objective** |" in first.content_markdown
    expected_link = "[Emigration Act, 1983](https://www.mea.gov.in/images/pdf/emig-act.pdf)"
    assert expected_link in first.content_markdown
    assert "javascript:" not in first.content_markdown
    assert "Unsafe Script Link" in first.content_markdown

    # Second block (Prelims in Focus)
    second = articles[1]
    assert second.external_id == "2026-12-18:ffp-ca4"
    assert second.metadata["section_group"] == "Prelims in Focus"
    assert "#### Composition" in second.content_markdown


def test_broken_dom_falls_back_to_generic_extractor() -> None:
    html = (FIXTURES_DIR / "daily_broken_dom.html").read_text(encoding="utf-8")
    page_url = "https://www.insightsonindia.com/2026/12/19/upsc-current-affairs-19-december-2026/"

    articles = extract_insights_ias_articles(html, page_url)
    assert len(articles) == 1
    assert articles[0].metadata["extractor"] == "generic_trafilatura"
    assert "Redesigned page layout" in articles[0].content_markdown
