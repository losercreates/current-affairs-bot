"""Tests for Phase 2 classification, clustering, consolidation, and DB persistence."""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from app.config import Settings
from app.database.models.content import GSPaper
from app.database.models.ingestion import Article, ExtractionStatus, Source
from app.database.repositories.processing_repo import (
    LLMUsageRepository,
    TopicLinkSpec,
    TopicRepository,
    TopicWriteSpec,
)
from app.database.session import create_engine_from_settings, create_session_factory
from app.llm.client import OpenRouterClient
from app.llm.model_router import ModelRouter
from app.llm.schemas.common import LLMUsageMetrics
from app.processing.classification import ArticleClassifier
from app.processing.consolidation import TopicConsolidator, TopicPipeline
from app.processing.syllabus_mapping import SyllabusRegistry
from pydantic import SecretStr


def _make_article(aid: int, title: str, content: str, subject_hint: str, gs_badge: str) -> Article:
    return Article(
        id=aid,
        source_id=1,
        title=title,
        url=f"https://www.insightsonindia.com/2026/12/18/post/#a{aid}",
        canonical_url=f"https://www.insightsonindia.com/2026/12/18/post/#a{aid}",
        published_date_ist=date(2026, 12, 18),
        fetched_at=datetime.now(UTC),
        extracted_content=content,
        content_hash=f"hash-{aid}",
        normalized_hash=f"nhash-{aid}",
        extraction_status=ExtractionStatus.EXTRACTED.value,
        metadata_json={"subject_hint": subject_hint, "gs_badge": gs_badge},
    )


async def test_topic_pipeline_classifies_consolidates_and_skips_cached() -> None:
    articles = [
        _make_article(
            1,
            "India–EU free trade agreement",
            "Bilateral trade negotiations concluded after two decades.",
            "International Relations",
            "GS 1",  # deliberate badge mismatch from source
        ),
        _make_article(
            2,
            "India's Climate Finance Taxonomy",
            "Framework for green capital mobilization and emission transition.",
            "Environment",
            "Prelims",
        ),
    ]

    llm_calls = {"classify": 0, "consolidate": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        schema_name = body["response_format"]["json_schema"]["name"]
        user_msg = body["messages"][1]["content"]

        if schema_name == "ArticleClassificationOutput":
            llm_calls["classify"] += 1
            if "India–EU" in user_msg:
                payload = {
                    "primary_gs_paper": "GS_II",
                    "secondary_gs_papers": ["GS_III"],
                    "syllabus_codes": ["GS2_IR_BILATERAL_REGIONAL", "GS3_ECON_INFRA_TRADE"],
                    "topic_title": "India–EU Free Trade Agreement",
                    "key_entities": ["India", "European Union", "FTA"],
                    "is_prelims_relevant": True,
                    "is_mains_relevant": True,
                    "relevance_score": 0.95,
                    "summary": (
                        "India and EU concluded a comprehensive FTA covering trade and MSMEs."
                    ),
                    "rationale": "Bilateral trade & diplomacy under GS-II International Relations.",
                }
            else:
                payload = {
                    "primary_gs_paper": "GS_III",
                    "secondary_gs_papers": [],
                    "syllabus_codes": ["GS3_ENVIRONMENT_CLIMATE"],
                    "topic_title": "India's Climate Finance Taxonomy",
                    "key_entities": ["Climate Finance Taxonomy", "Green Finance"],
                    "is_prelims_relevant": True,
                    "is_mains_relevant": True,
                    "relevance_score": 0.88,
                    "summary": (
                        "Taxonomy classifies climate-aligned investments for net-zero transition."
                    ),
                    "rationale": "Environment & climate policy under GS-III.",
                }
        else:
            llm_calls["consolidate"] += 1
            payload = {
                "topics": [
                    {
                        "title": "India's Climate Finance Taxonomy",
                        "slug": "climate-finance-taxonomy",
                        "gs_paper": "GS_III",
                        "syllabus_codes": ["GS3_ENVIRONMENT_CLIMATE"],
                        "summary": "Taxonomy guiding sustainable and transition finance.",
                        "article_ids": [2],
                        "primary_article_id": 2,
                    },
                    {
                        "title": "India–EU Free Trade Agreement",
                        "slug": "india-eu-fta",
                        "gs_paper": "GS_II",
                        "syllabus_codes": ["GS2_IR_BILATERAL_REGIONAL"],
                        "summary": "Strategic and economic impact of the India-EU FTA.",
                        "article_ids": [1],
                        "primary_article_id": 1,
                    },
                ]
            }

        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(payload)}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 120},
            },
        )

    settings = Settings(
        _env_file=None,
        openrouter_api_key=SecretStr("sk-or-test-key"),
        models_config_path=Path("config/models.yaml"),
        syllabus_config_path=Path("config/syllabus.yaml"),
    )
    router = ModelRouter.from_settings(settings)
    syllabus = SyllabusRegistry.from_yaml(settings.syllabus_config_path)
    llm_client = OpenRouterClient(
        settings=settings,
        router=router,
        transport=httpx.MockTransport(handler),
    )

    fake_session = AsyncMock()
    pipeline = TopicPipeline(
        session=fake_session,
        classifier=ArticleClassifier(llm_client=llm_client, syllabus=syllabus),
        consolidator=TopicConsolidator(llm_client=llm_client, syllabus=syllabus),
    )

    stored_specs: list[TopicWriteSpec] = []

    pipeline._article_repo.list_extracted_by_date = AsyncMock(return_value=articles)  # type: ignore[method-assign]
    pipeline._topic_repo.has_study_notes_for_date = AsyncMock(return_value=False)  # type: ignore[method-assign]
    pipeline._job_repo.get_or_create_stage = AsyncMock(  # type: ignore[method-assign]
        return_value=(AsyncMock(status="pending", retry_count=0, started_at=None), True)
    )
    pipeline._job_repo.mark_status = AsyncMock()  # type: ignore[method-assign]

    async def fake_list_topics(_date: date) -> list[object]:
        out = []
        for spec in stored_specs:
            links = [
                AsyncMock(article_id=lnk.article_id, classification_meta=lnk.classification_meta)
                for lnk in spec.links
            ]
            out.append(AsyncMock(article_links=links))
        return out

    async def fake_cached_hashes(_date: date) -> dict[int, dict[str, object]]:
        return {
            lnk.article_id: lnk.classification_meta for spec in stored_specs for lnk in spec.links
        }

    async def fake_replace(_date: date, specs: list[TopicWriteSpec]) -> list[object]:
        stored_specs.clear()
        stored_specs.extend(specs)
        return []

    pipeline._topic_repo.list_by_date = fake_list_topics  # type: ignore[method-assign]
    pipeline._topic_repo.get_cached_classifications_for_date = fake_cached_hashes  # type: ignore[method-assign]
    pipeline._topic_repo.replace_topics_for_date = fake_replace  # type: ignore[method-assign]

    run1 = await pipeline.run(target_date=date(2026, 12, 18))
    assert run1.articles_found == 2
    assert run1.articles_classified_llm == 2
    assert run1.topics_created == 2
    assert run1.skipped_unchanged is False
    assert llm_calls == {"classify": 2, "consolidate": 1}

    # GS_II must be ordered before GS_III!
    assert [s.gs_paper for s in stored_specs] == [GSPaper.GS_II.value, GSPaper.GS_III.value]
    assert stored_specs[0].display_order == 1
    assert stored_specs[1].display_order == 2

    # Second run skips LLM completely because content hashes & prompt versions match
    run2 = await pipeline.run(target_date=date(2026, 12, 18))
    assert run2.skipped_unchanged is True
    assert run2.articles_reused_cache == 2
    assert llm_calls == {"classify": 2, "consolidate": 1}


@pytest.mark.integration
async def test_live_postgresql_topic_and_usage_repositories() -> None:
    db_url = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not db_url:
        pytest.skip("DATABASE_URL / TEST_DATABASE_URL not set for integration test")

    settings = Settings(_env_file=None, database_url=SecretStr(db_url))
    engine = create_engine_from_settings(settings)
    try:
        session_factory = create_session_factory(engine)
        async with session_factory() as session:
            src = Source(
                slug="phase2_test_src",
                name="Phase 2 Test Source",
                base_url="https://example.com",
                adapter_name="insights_ias",
            )
            session.add(src)
            await session.flush()

            art = Article(
                source_id=src.id,
                title="Test Article",
                url="https://example.com/test-phase2",
                canonical_url="https://example.com/test-phase2",
                published_date_ist=date(2099, 1, 1),
                fetched_at=datetime.now(UTC),
                extracted_content="Sample content",
                content_hash="abc",
                normalized_hash="def",
                extraction_status=ExtractionStatus.EXTRACTED.value,
            )
            session.add(art)
            await session.flush()

            topic_repo = TopicRepository(session)
            await topic_repo.replace_topics_for_date(
                date(2099, 1, 1),
                [
                    TopicWriteSpec(
                        target_date=date(2099, 1, 1),
                        slug="gs-ii-test-topic",
                        title="Test Topic",
                        gs_paper=GSPaper.GS_II.value,
                        syllabus_tags=["GS2_IR_BILATERAL_REGIONAL"],
                        summary="Test summary",
                        consolidation_status="consolidated",
                        display_order=1,
                        links=[
                            TopicLinkSpec(
                                article_id=art.id,
                                relevance_score=Decimal("0.9500"),
                                is_primary=True,
                                classification_meta={"content_hash": "abc"},
                            )
                        ],
                    )
                ],
            )
            loaded = await topic_repo.list_by_date(date(2099, 1, 1))
            assert len(loaded) == 1
            assert loaded[0].article_links[0].article.id == art.id

            usage_repo = LLMUsageRepository(session)
            await usage_repo.record_usage(
                LLMUsageMetrics(
                    model_name="google/gemini-2.5-flash-lite",
                    task_type="classification",
                    prompt_version="classification_v1",
                    input_tokens=100,
                    output_tokens=20,
                    estimated_cost_usd=Decimal("0.000018"),
                    latency_ms=120,
                    success=True,
                ),
                target_date=date(2099, 1, 1),
            )
            summary = await usage_repo.summarize_usage(target_date=date(2099, 1, 1))
            assert len(summary) == 1
            assert summary[0].input_tokens == 100

            await session.rollback()
    finally:
        await engine.dispose()
