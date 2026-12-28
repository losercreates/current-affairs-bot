"""Unit tests for storage maintenance, PDF cache-skip optimization, and quiet loggers."""

from __future__ import annotations

import logging
import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.database.models.content import DailyDigest, StudyNote, Topic, TopicCategory
from app.documents.generator import DailyDigestBuilder, compute_topic_source_hash
from app.documents.pipeline import NotesPipeline
from app.documents.storage import DocumentStorage
from app.logging import configure_logging
from app.services.maintenance import (
    cleanup_old_raw_html,
    compute_storage_stats,
    format_bytes,
)


def _touch_with_age(path: Path, *, content: bytes, age_days: int, now: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    ts = (now - timedelta(days=age_days)).timestamp()
    os.utime(path, (ts, ts))


def test_cleanup_old_raw_html_dry_run_and_apply(tmp_path: Path) -> None:
    now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    storage = tmp_path / "storage"
    old_raw = storage / "raw" / "insights_ias" / "2026-11-01" / "old.html"
    fresh_raw = storage / "raw" / "insights_ias" / "2026-12-25" / "new.html"
    keep_gitkeep = storage / "raw" / ".gitkeep"
    keep_doc = storage / "documents" / "2026-11-01" / "brief.pdf"
    keep_norm = storage / "normalized" / "insights_ias" / "2026-11-01" / "art.json"

    _touch_with_age(old_raw, content=b"<html>old</html>", age_days=45, now=now)
    _touch_with_age(fresh_raw, content=b"<html>new</html>", age_days=2, now=now)
    _touch_with_age(keep_gitkeep, content=b"", age_days=90, now=now)
    _touch_with_age(keep_doc, content=b"%PDF-1.7", age_days=90, now=now)
    _touch_with_age(keep_norm, content=b"{}", age_days=90, now=now)

    stats = {s.name: s for s in compute_storage_stats(storage)}
    assert stats["raw"].file_count == 2  # excludes .gitkeep
    assert stats["documents"].file_count == 1
    assert format_bytes(0) == "0 B"
    assert format_bytes(2048) == "2.0 KB"

    # Dry-run must not delete anything
    dry = cleanup_old_raw_html(storage, retention_days=30, apply=False, now=now)
    assert dry.dry_run is True
    assert dry.candidates == [old_raw.resolve()]
    assert dry.deleted_count == 0
    assert old_raw.exists()

    # Apply deletes only old_raw and removes empty date dir, preserving everything else
    applied = cleanup_old_raw_html(storage, retention_days=30, apply=True, now=now)
    assert applied.deleted_count == 1
    assert not old_raw.exists()
    assert not old_raw.parent.exists()
    assert fresh_raw.exists()
    assert keep_gitkeep.exists()
    assert keep_doc.exists()
    assert keep_norm.exists()


def test_configure_logging_quiets_fonttools_and_weasyprint() -> None:
    configure_logging(log_level="INFO", log_format="console")
    for name in (
        "uvicorn.access",
        "fontTools",
        "fontTools.subset",
        "fontTools.varLib",
        "weasyprint",
        "weasyprint.progress",
    ):
        assert logging.getLogger(name).level == logging.WARNING


async def test_notes_pipeline_skips_pdf_rerender_when_cached(tmp_path: Path) -> None:
    storage = DocumentStorage(tmp_path / "storage")
    html_rel, _ = storage.save_html(date(2026, 12, 21), 1, "<html>ok</html>")
    pdf_rel, pdf_abs = storage.pdf_target_path(date(2026, 12, 21), 1)
    pdf_abs.write_bytes(b"%PDF-1.7 cached")

    topic = Topic(
        id=1,
        target_date=date(2026, 12, 21),
        slug="t1",
        title="Topic 1",
        category=TopicCategory.SCIENCE_TECH.value,
        topic_tags=[],
        consolidation_status="notes_generated",
        display_order=1,
    )
    src_hash = compute_topic_source_hash([], "study_notes_v1")
    cached_note = StudyNote(
        id=1,
        topic_id=1,
        version=1,
        is_current=True,
        content_json={},
        validation_status="verified",
        validation_report={},
        prompt_version="study_notes_v1",
        model_used="openai/gpt-4.1-mini",
        source_hash=src_hash,
    )
    existing_digest = DailyDigest(
        id=1,
        target_date=date(2026, 12, 21),
        status="pdf_ready",
        version=1,
        html_path=html_rel,
        pdf_path=pdf_rel,
        pdf_sha256="abc123",
        article_count=1,
        topic_count=1,
        topic_index_json=[],
    )

    gen = AsyncMock()
    gen.prompt_version = "study_notes_v1"
    pipeline = NotesPipeline(
        session=AsyncMock(),
        generator=gen,
        digest_builder=DailyDigestBuilder(),
        storage=storage,
    )
    pipeline._topic_repo.list_by_date = AsyncMock(return_value=[topic])  # type: ignore[method-assign]
    pipeline._note_repo.list_current_for_date = AsyncMock(return_value={1: cached_note})  # type: ignore[method-assign]
    pipeline._digest_repo.get_by_date = AsyncMock(return_value=existing_digest)  # type: ignore[method-assign]
    pipeline._job_repo.get_or_create_stage = AsyncMock(  # type: ignore[method-assign]
        return_value=(AsyncMock(), True)
    )
    pipeline._job_repo.mark_status = AsyncMock()  # type: ignore[method-assign]

    with patch("app.documents.pipeline.render_html_to_pdf") as mock_pdf:
        res = await pipeline.run(target_date=date(2026, 12, 21), force=False, render_pdf=True)

    mock_pdf.assert_not_called()
    assert res.notes_reused_cache == 1
    assert res.notes_generated_llm == 0
    assert res.pdf_reused_cache is True
    assert res.digest_status == "pdf_ready"
    assert res.pdf_sha256 == "abc123"
