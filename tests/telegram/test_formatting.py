"""Unit tests for Telegram HTML escaping, link safety, chunking, and spoilers."""

from __future__ import annotations

from datetime import date

from app.database.models.content import DailyDigest, Topic
from app.database.models.ingestion import Article
from app.database.models.quiz import Question
from app.telegram.formatting import (
    chunk_html_messages,
    format_morning_caption,
    format_question_html,
    format_topic_index_and_sources,
)


def test_format_question_html_escapes_xss_and_hides_answer_key() -> None:
    q = Question(
        id=1,
        quiz_id=1,
        question_order=1,
        question_type="match_following",
        difficulty="medium",
        question_text="Match <script>alert(1)</script> & items:",
        statements_json={
            "left": ["A. <b>One</b>", "B. Two"],
            "right": ["1. X & Y", "2. Z"],
        },
        options_json=["A-1, B-2", "A-2, B-1", "None", "Other"],
        correct_option_index=1,
        explanation="SECRET_EXPLANATION",
        distractor_explanations_json={},
        source_evidence_json=[],
        verification_status="verified",
    )
    rendered = format_question_html(q, number=1, total=15)
    assert "<script>" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "<b>One</b>" not in rendered
    assert "&lt;b&gt;One&lt;/b&gt;" in rendered
    assert "SECRET_EXPLANATION" not in rendered
    assert "correct_option_index" not in rendered


def test_format_morning_caption_and_topic_index_strip_unsafe_links() -> None:
    digest = DailyDigest(
        id=1,
        target_date=date(2026, 12, 21),
        status="html_ready",
        article_count=10,
        topic_count=1,
        version=1,
        topic_index_json=[{"category": "WORLD_GEOPOLITICS", "title": "A < B & C"}],
    )
    caption = format_morning_caption(digest)
    assert len(caption) <= 1024
    assert "A &lt; B" not in caption  # caption has summary only
    assert "PDF unavailable" in caption

    from app.database.models.content import ArticleTopic

    topic = Topic(
        id=1,
        target_date=date(2026, 12, 21),
        slug="t1",
        title="A < B & C",
        category="WORLD_GEOPOLITICS",
        topic_tags=[],
        consolidation_status="notes_generated",
        display_order=1,
    )
    safe_art = Article(
        id=1,
        source_id=1,
        title="Safe & <Escaped>",
        url="https://example.com/post",
        canonical_url="https://example.com/post",
        content_hash="h1",
        normalized_hash="n1",
    )
    bad_art = Article(
        id=2,
        source_id=1,
        title="Bad Scheme",
        url="javascript:alert(1)",
        canonical_url="javascript:alert(1)",
        content_hash="h2",
        normalized_hash="n2",
    )
    topic.article_links = [ArticleTopic(article=safe_art), ArticleTopic(article=bad_art)]

    chunks = format_topic_index_and_sources(digest, [topic])
    combined = "\n".join(chunks)
    assert "A &lt; B &amp; C" in combined
    assert '<a href="https://example.com/post">Safe &amp; &lt;Escaped&gt;</a>' in combined
    assert "javascript:" not in combined
    assert "Bad Scheme" in combined


def test_chunk_html_messages_splits_under_limit() -> None:
    text = "\n".join(f"Line {i}: " + ("word " * 20) for i in range(80))
    chunks = chunk_html_messages(text, max_len=500)
    assert len(chunks) > 1
    assert all(len(c) <= 500 for c in chunks)
