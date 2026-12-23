"""Pipeline tests for Phase 3 note versioning, caching, PDF resilience, and DB persistence."""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.config import Settings
from app.database.models.content import DailyDigest, StudyNote, Topic, TopicCategory
from app.database.models.ingestion import Article, ExtractionStatus, Source
from app.database.repositories.documents_repo import DailyDigestRepository, StudyNoteRepository
from app.database.session import create_engine_from_settings, create_session_factory
from app.documents.generator import DailyDigestBuilder, StudyNotesGenerator
from app.documents.pdf import PDFGenerationError
from app.documents.pipeline import NotesPipeline
from app.documents.storage import DocumentStorage
from app.documents.validator import NotesValidator
from app.llm.client import OpenRouterClient
from app.llm.model_router import ModelRouter
from pydantic import SecretStr


def _valid_note_payload(article_id: int) -> dict[str, object]:
    return {
        "why_in_news": "A significant policy announcement was made today.",
        "background_and_context": ["Historical policy context explaining institutional roots."],
        "current_developments": ["New outlay and timeline announced in the source report."],
        "tables": [],
        "significance_and_implications": ["Broad economic and strategic implications."],
        "challenges": ["Funding, coordination, and execution bottlenecks."],
        "way_forward": ["Phased rollout with clear accountability milestones."],
        "key_facts": [
            {"label": "Timeline", "detail": "2026–2027"},
            {"label": "Scope", "detail": "National initiative"},
        ],
        "source_article_ids": [article_id],
    }


async def test_notes_pipeline_retries_failed_verification_and_survives_pdf_error(
    tmp_path: Path,
) -> None:
    calls = {"notes": 0, "verify": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        schema_name = body["response_format"]["json_schema"]["name"]
        if schema_name == "StudyNoteContentOutput":
            calls["notes"] += 1
            payload = _valid_note_payload(1)
        else:
            calls["verify"] += 1
            if calls["verify"] == 1:
                payload = {
                    "verdict": "failed",
                    "unsupported_claims": [
                        {
                            "section": "current_developments",
                            "claim": "Invented stat",
                            "severity": "major",
                            "reason": "Not in source",
                        }
                    ],
                    "numeric_or_date_mismatches": [],
                    "background_distinguished": True,
                    "summary": "Major unsupported claim detected.",
                }
            else:
                payload = {
                    "verdict": "verified",
                    "unsupported_claims": [],
                    "numeric_or_date_mismatches": [],
                    "background_distinguished": True,
                    "summary": "Revised note matches source material.",
                }
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(payload)}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 200},
            },
        )

    settings = Settings(
        _env_file=None,
        openrouter_api_key=SecretStr("sk-or-test"),
        models_config_path=Path("config/models.yaml"),
        storage_dir=tmp_path / "storage",
    )
    client = OpenRouterClient(
        settings=settings,
        router=ModelRouter.from_settings(settings),
        transport=httpx.MockTransport(handler),
    )
    generator = StudyNotesGenerator(
        llm_client=client,
        validator=NotesValidator(llm_client=client, verify_enabled=True),
    )
    storage = DocumentStorage(settings.storage_dir)
    fake_session = AsyncMock()
    pipeline = NotesPipeline(
        session=fake_session,
        generator=generator,
        digest_builder=DailyDigestBuilder(),
        storage=storage,
    )

    art = Article(
        id=1,
        source_id=1,
        title="Policy Launch",
        url="https://www.insightsonindia.com/2026/12/21/post/#a1",
        canonical_url="https://www.insightsonindia.com/2026/12/21/post/#a1",
        published_date_ist=date(2026, 12, 21),
        fetched_at=datetime.now(UTC),
        extracted_content="Policy launch details.",
        content_hash="h1",
        normalized_hash="n1",
        extraction_status=ExtractionStatus.EXTRACTED.value,
    )
    topic = Topic(
        id=10,
        target_date=date(2026, 12, 21),
        slug="india-governance-policy",
        title="Policy Launch",
        category=TopicCategory.INDIA_GOVERNANCE.value,
        topic_tags=["GOV_PARLIAMENT_POLICY"],
        summary="Launch overview",
        consolidation_status="consolidated",
        display_order=1,
    )
    link = AsyncMock(article=art)
    topic.article_links = [link]  # type: ignore[assignment]

    saved_notes: dict[int, StudyNote] = {}
    saved_digest = DailyDigest(
        id=1,
        target_date=date(2026, 12, 21),
        status="html_ready",
        version=1,
        article_count=1,
        topic_count=1,
        topic_index_json=[],
    )

    async def fake_save_note(**kwargs: object) -> StudyNote:
        note = StudyNote(id=1, version=1, is_current=True, **kwargs)  # type: ignore[arg-type]
        saved_notes[int(kwargs["topic_id"])] = note  # type: ignore[arg-type]
        return note

    async def fake_upsert_html(**kwargs: object) -> DailyDigest:
        saved_digest.html_path = str(kwargs["html_path"])
        saved_digest.status = "html_ready"
        return saved_digest

    async def fake_pdf_failed(_digest: DailyDigest, *, error_message: str) -> DailyDigest:
        saved_digest.error_message = error_message
        saved_digest.status = "html_ready"
        return saved_digest

    pipeline._topic_repo.list_by_date = AsyncMock(return_value=[topic])  # type: ignore[method-assign]
    pipeline._note_repo.list_current_for_date = AsyncMock(side_effect=lambda _d: dict(saved_notes))  # type: ignore[method-assign]
    pipeline._note_repo.save_new_version = fake_save_note  # type: ignore[method-assign]
    pipeline._digest_repo.get_by_date = AsyncMock(return_value=None)  # type: ignore[method-assign]
    pipeline._digest_repo.upsert_html_ready = fake_upsert_html  # type: ignore[method-assign]
    pipeline._digest_repo.mark_pdf_failed = fake_pdf_failed  # type: ignore[method-assign]
    pipeline._job_repo.get_or_create_stage = AsyncMock(  # type: ignore[method-assign]
        return_value=(AsyncMock(status="pending", retry_count=0, started_at=None), True)
    )
    pipeline._job_repo.mark_status = AsyncMock()  # type: ignore[method-assign]

    with patch("app.documents.pipeline.render_html_to_pdf", side_effect=PDFGenerationError("boom")):
        res = await pipeline.run(target_date=date(2026, 12, 21))

    assert calls == {"notes": 2, "verify": 2}
    assert res.notes_generated_llm == 1
    assert res.verified_count == 1
    assert res.digest_status == "html_ready"
    assert res.error_message == "boom"
    assert res.html_path is not None
    assert storage.resolve_relative(res.html_path).is_file()

    # Second run reuses cached note with 0 extra LLM calls
    res2 = await pipeline.run(target_date=date(2026, 12, 21), render_pdf=False)
    assert res2.notes_generated_llm == 0
    assert res2.notes_reused_cache == 1
    assert calls == {"notes": 2, "verify": 2}


@pytest.mark.integration
async def test_live_postgresql_study_note_versioning_and_daily_digest() -> None:
    db_url = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not db_url:
        pytest.skip("DATABASE_URL / TEST_DATABASE_URL not set for integration test")

    settings = Settings(_env_file=None, database_url=SecretStr(db_url))
    engine = create_engine_from_settings(settings)
    try:
        session_factory = create_session_factory(engine)
        async with session_factory() as session:
            src = Source(
                slug="phase3_test_src",
                name="Phase 3 Test Source",
                base_url="https://example.com",
                adapter_name="insights_ias",
            )
            session.add(src)
            await session.flush()

            topic = Topic(
                target_date=date(2099, 1, 2),
                slug="world-geopolitics-p3",
                title="Phase 3 Test Topic",
                category=TopicCategory.WORLD_GEOPOLITICS.value,
                topic_tags=["WORLD_BILATERAL_TRADE"],
                summary="Summary",
                consolidation_status="consolidated",
                display_order=1,
            )
            session.add(topic)
            await session.flush()

            note_repo = StudyNoteRepository(session)
            v1 = await note_repo.save_new_version(
                topic_id=topic.id,
                content_json=_valid_note_payload(1),
                validation_status="verified",
                validation_report={"tier1_passed": True},
                prompt_version="study_notes_v1",
                model_used="openai/gpt-4.1-mini",
                source_hash="hash-v1",
            )
            assert v1.version == 1
            assert v1.is_current is True

            v2 = await note_repo.save_new_version(
                topic_id=topic.id,
                content_json=_valid_note_payload(1),
                validation_status="flagged",
                validation_report={"tier1_passed": True},
                prompt_version="study_notes_v1",
                model_used="openai/gpt-4.1-mini",
                source_hash="hash-v2",
            )
            assert v2.version == 2
            assert v2.is_current is True
            current = await note_repo.get_current_for_topic(topic.id)
            assert current is not None and current.id == v2.id

            digest_repo = DailyDigestRepository(session)
            digest = await digest_repo.upsert_html_ready(
                target_date=date(2099, 1, 2),
                html_path="2099-01-02/test-v1.html",
                article_count=1,
                topic_count=1,
                topic_index_json=[],
                version=1,
            )
            await digest_repo.mark_pdf_ready(
                digest,
                pdf_path="2099-01-02/test-v1.pdf",
                pdf_sha256="0" * 64,
            )
            fetched = await digest_repo.get_by_date(date(2099, 1, 2))
            assert fetched is not None and fetched.status == "pdf_ready"

            await session.rollback()
    finally:
        await engine.dispose()
