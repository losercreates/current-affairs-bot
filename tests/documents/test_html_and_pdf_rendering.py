"""Tests for Jinja2 XSS escaping, link sanitization, DocumentStorage, and WeasyPrint PDF."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.database.models.content import StudyNote, TopicCategory
from app.documents.generator import DailyDigestBuilder
from app.documents.pdf import blocked_url_fetcher, render_html_to_pdf
from app.documents.storage import DocumentStorage
from app.llm.schemas.notes import KeyFactItem, StudyNoteContentOutput


def _sample_topic_and_note() -> tuple[SimpleNamespace, StudyNote]:
    art_safe = SimpleNamespace(
        id=1,
        title="Clean Source <script>alert(1)</script>",
        canonical_url="https://www.insightsonindia.com/2026/12/21/post/#t1",
        published_date_ist=date(2026, 12, 21),
    )
    art_unsafe = SimpleNamespace(
        id=2,
        title="Unsafe Source",
        canonical_url="javascript:alert(2)",
        published_date_ist=date(2026, 12, 21),
    )
    topic = SimpleNamespace(
        id=10,
        slug="world-geopolitics-ethiopia",
        display_order=1,
        title="Ethiopia's Constitutional Shift",
        category=TopicCategory.WORLD_GEOPOLITICS.value,
        topic_tags=["WORLD_CONFLICTS_MAPPING"],
        article_links=[SimpleNamespace(article=art_safe), SimpleNamespace(article=art_unsafe)],
    )
    content = StudyNoteContentOutput(
        why_in_news="Ethiopia approved amendments moving to an executive presidency <b>test</b>.",
        background_and_context=["Ethiopia has operated a parliamentary system since 1995."],
        current_developments=["Transition is planned for April 2027."],
        tables=[],
        significance_and_implications=["Shifts regional political dynamics in the Horn of Africa."],
        challenges=["Balancing federal diversity with centralized executive authority."],
        way_forward=["Build consensus across regional states during implementation."],
        key_facts=[
            KeyFactItem(label="Planned Transition", detail="April 2027"),
            KeyFactItem(label="System Change", detail="Parliamentary to Executive Presidency"),
        ],
        source_article_ids=[1],
    )
    note = StudyNote(
        id=100,
        topic_id=10,
        version=1,
        is_current=True,
        content_json=content.model_dump(mode="json"),
        validation_status="flagged",
        validation_report={},
        prompt_version="study_notes_v1",
        model_used="openai/gpt-4.1-mini",
        source_hash="abc123",
    )
    return topic, note


def test_html_builder_autoescapes_xss_and_strips_unsafe_links() -> None:
    topic, note = _sample_topic_and_note()
    builder = DailyDigestBuilder(brand_name="Current Affairs Brief")
    html, index, article_count = builder.render_html(
        target_date=date(2026, 12, 21),
        version=1,
        topics=[topic],  # type: ignore[list-item]
        notes_by_topic_id={10: note},
    )

    assert article_count == 2
    assert len(index) == 1
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "javascript:" not in html
    assert 'href="https://www.insightsonindia.com/2026/12/21/post/#t1"' in html
    assert "Minor fact-check review flagged" in html


def test_document_storage_blocks_path_traversal(tmp_path: Path) -> None:
    storage = DocumentStorage(tmp_path)
    rel, abs_path = storage.save_html(date(2026, 12, 21), 1, "<html><body>ok</body></html>")
    assert rel == "2026-12-21/current-affairs-brief-2026-12-21-v1.html"
    assert abs_path.is_file()
    assert storage.read_html(rel) == "<html><body>ok</body></html>"

    with pytest.raises(ValueError, match="escapes documents root"):
        storage.resolve_relative("../../pyproject.toml")


def test_blocked_url_fetcher_denies_local_and_external_urls() -> None:
    with pytest.raises(ValueError, match="blocked"):
        blocked_url_fetcher("file:///etc/passwd")
    with pytest.raises(ValueError, match="blocked"):
        blocked_url_fetcher("https://evil.example.com/pixel.png")


def test_weasyprint_renders_valid_pdf(tmp_path: Path) -> None:
    topic, note = _sample_topic_and_note()
    builder = DailyDigestBuilder(brand_name="Current Affairs Brief")
    html, _, _ = builder.render_html(
        target_date=date(2026, 12, 21),
        version=1,
        topics=[topic],  # type: ignore[list-item]
        notes_by_topic_id={10: note},
    )
    pdf_path = tmp_path / "digest.pdf"
    render_html_to_pdf(html, pdf_path)

    assert pdf_path.is_file()
    data = pdf_path.read_bytes()
    assert data.startswith(b"%PDF-")
    assert len(data) > 5000
