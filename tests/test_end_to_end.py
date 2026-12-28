"""Full local end-to-end integration test across ingestion, LLM, PDF, quiz, and Telegram."""

from __future__ import annotations

import json
import os
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from app.config import Settings
from app.database.models.content import DailyDigest, Topic
from app.database.models.ingestion import Article, Source
from app.database.models.operations import Delivery, LLMUsageLog, ProcessingJob, TelegramUser
from app.database.models.quiz import Quiz
from app.database.repositories.ingestion_repo import ArticleRepository
from app.database.repositories.processing_repo import LLMUsageRepository
from app.database.repositories.quiz_repo import TelegramUserRepository
from app.database.session import create_engine_from_settings, create_session_factory
from app.documents.generator import DailyDigestBuilder, StudyNotesGenerator
from app.documents.pipeline import NotesPipeline
from app.documents.storage import DocumentStorage
from app.documents.validator import NotesValidator
from app.ingestion.adapters.insights_ias import InsightsIASAdapter
from app.ingestion.fetchers.http_fetcher import HttpFetcher
from app.ingestion.pipeline import IngestionPipeline
from app.ingestion.schemas import SourceConfig
from app.ingestion.storage import IngestionStorage
from app.llm.client import OpenRouterClient
from app.llm.model_router import ModelRouter
from app.processing.classification import ArticleClassifier
from app.processing.consolidation import TopicConsolidator, TopicPipeline
from app.processing.taxonomy import TopicTaxonomyRegistry
from app.quizzes.evaluator import QuizSessionService
from app.quizzes.generator import QuizGenerator
from app.quizzes.pipeline import QuizPipeline
from app.quizzes.revision import RevisionService
from app.quizzes.validator import QuizAnswerVerifier
from app.telegram.delivery import TelegramDeliveryService
from pydantic import SecretStr
from sqlalchemy import delete

_E2E_DATE = date(2099, 1, 7)
_E2E_SOURCE_SLUG = "e2e_test_src"
_E2E_CHAT_ID = 999999007
_E2E_DAILY_URL = "https://www.insightsonindia.com/2099/01/07/daily-current-affairs-07-jan-2099/"
_E2E_HUB_HTML = (
    '<html><body><div id="current-affairs">'
    f'<a class="article-card-link" href="{_E2E_DAILY_URL}">'
    "<h4>Daily Current Affairs: 07 January 2099</h4></a>"
    "</div></body></html>"
)
_E2E_DAILY_HTML = """
<html><body>
  <div id="insights-ca-article-v2">
    <article class="ca-topic-block" id="e2e-solar-grid">
      <div class="ca-topic-header">
        <span class="ca-badge">GS 3</span>
        <h2>National Solar Grid Storage Push</h2>
      </div>
      <div class="ca-topic-body">
        <p>India approved a new grid-scale battery storage programme targeting 20 GWh by 2030
        to stabilize renewable power supply across western and southern corridors.</p>
      </div>
    </article>
  </div>
</body></html>
"""


def _build_mock_openrouter(article_id_holder: list[int]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        schema_name = body["response_format"]["json_schema"]["name"]
        user_text = body["messages"][1]["content"]
        aid = article_id_holder[0]

        if schema_name == "ArticleClassificationOutput":
            payload: dict[str, object] = {
                "primary_category": "ENVIRONMENT_ENERGY",
                "secondary_categories": [],
                "topic_codes": ["ENV_CLIMATE_FINANCE"],
                "topic_title": "National Solar Grid Storage Push",
                "key_entities": ["India", "20 GWh"],
                "relevance_score": 0.9,
                "summary": "India approved a 20 GWh grid-scale battery storage programme.",
                "rationale": "Energy storage policy directly fits Environment & Energy.",
            }
        elif schema_name == "TopicConsolidationOutput":
            payload = {
                "topics": [
                    {
                        "title": "National Solar Grid Storage Push",
                        "slug": "national-solar-grid-storage-push",
                        "category": "ENVIRONMENT_ENERGY",
                        "topic_codes": ["ENV_CLIMATE_FINANCE"],
                        "summary": "India approved a 20 GWh battery storage programme by 2030.",
                        "article_ids": [aid],
                        "primary_article_id": aid,
                    }
                ]
            }
        elif schema_name == "StudyNoteContentOutput":
            payload = {
                "why_in_news": (
                    "India approved a new grid-scale battery storage programme targeting "
                    "20 GWh of capacity by 2030."
                ),
                "background_and_context": [
                    "Grid-scale battery storage helps balance variable solar and wind generation."
                ],
                "current_developments": [
                    "The programme targets 20 GWh across western and southern corridors by 2030."
                ],
                "tables": [],
                "significance_and_implications": [
                    "Improves renewable reliability during peak demand hours."
                ],
                "challenges": ["Upfront capital cost and battery supply-chain concentration."],
                "way_forward": ["Pair storage tenders with domestic recycling standards."],
                "key_facts": [
                    {"label": "Target Capacity", "detail": "20 GWh by 2030"},
                    {"label": "Focus Regions", "detail": "Western and southern grid corridors"},
                ],
                "source_article_ids": [aid],
            }
        elif schema_name == "NoteVerificationOutput":
            payload = {
                "verdict": "verified",
                "unsupported_claims": [],
                "numeric_or_date_mismatches": [],
                "background_distinguished": True,
                "summary": "All current claims and figures match the source excerpt.",
            }
        elif schema_name == "TopicQuizBatchOutput":
            slot_match = re.search(r'"slot_id":\s*"([^"]+)"', user_text)
            slot_id = slot_match.group(1) if slot_match else "t1_s1"
            payload = {
                "questions": [
                    {
                        "slot_id": slot_id,
                        "question_type": "single_correct",
                        "difficulty": "easy",
                        "question_text": (
                            "What capacity target does India's new grid-scale battery storage "
                            "programme set for 2030?"
                        ),
                        "statements": [],
                        "match_left": [],
                        "match_right": [],
                        "options": ["20 GWh", "5 GWh", "100 GWh", "2 GWh"],
                        "correct_option_index": 0,
                        "explanation": "The source states the programme targets 20 GWh by 2030.",
                        "distractor_explanations": [
                            {"option_index": 1, "reason": "5 GWh is lower than the stated target."},
                            {"option_index": 2, "reason": "100 GWh is above the stated target."},
                            {"option_index": 3, "reason": "2 GWh is lower than the stated target."},
                        ],
                        "source_evidence": [
                            {
                                "article_id": aid,
                                "text_span": (
                                    "grid-scale battery storage programme targeting 20 GWh by 2030"
                                ),
                            }
                        ],
                    }
                ]
            }
        else:
            # Blind-solve QuizVerificationBatchOutput
            blind_qs = json.loads(user_text.split("<questions>\n")[1].split("\n</questions>")[0])
            results = []
            for q in blind_qs:
                right_idx = next(i for i, opt in enumerate(q["options"]) if opt == "20 GWh")
                results.append(
                    {
                        "temp_id": q["temp_id"],
                        "solved_option_index": right_idx,
                        "verdict": "verified",
                        "evidence_supported": True,
                        "confidence": "high",
                        "issues": [],
                        "reasoning": "Matches the 20 GWh by 2030 target directly.",
                    }
                )
            payload = {"results": results}

        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(payload)}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 120},
            },
        )

    return httpx.MockTransport(handler)


@pytest.mark.integration
async def test_full_end_to_end_pipeline_with_real_pdf_and_postgresql(tmp_path: Path) -> None:
    db_url = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not db_url:
        pytest.skip("DATABASE_URL / TEST_DATABASE_URL not set for integration test")

    settings = Settings(
        _env_file=None,
        database_url=SecretStr(db_url),
        openrouter_api_key=SecretStr("sk-or-e2e-test"),
        storage_dir=tmp_path / "storage",
        models_config_path=Path("config/models.yaml"),
        taxonomy_config_path=Path("config/categories.yaml"),
        telegram_allowed_chat_id=_E2E_CHAT_ID,
    )
    settings.ensure_storage_dirs()
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    article_id_holder = [0]

    async def _cleanup() -> None:
        async with session_factory() as s:
            await s.execute(delete(Delivery).where(Delivery.target_date == _E2E_DATE))
            await s.execute(delete(ProcessingJob).where(ProcessingJob.target_date == _E2E_DATE))
            await s.execute(delete(Quiz).where(Quiz.target_date == _E2E_DATE))
            await s.execute(delete(DailyDigest).where(DailyDigest.target_date == _E2E_DATE))
            await s.execute(delete(Topic).where(Topic.target_date == _E2E_DATE))
            await s.execute(delete(Article).where(Article.published_date_ist == _E2E_DATE))
            await s.execute(delete(LLMUsageLog).where(LLMUsageLog.target_date == _E2E_DATE))
            await s.execute(delete(Source).where(Source.slug == _E2E_SOURCE_SLUG))
            await s.execute(
                delete(TelegramUser).where(TelegramUser.telegram_user_id == _E2E_CHAT_ID)
            )
            await s.commit()

    await _cleanup()
    try:
        # 1. Ingestion from mock Insights IAS transport
        def web_handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == _E2E_DAILY_URL:
                return httpx.Response(200, text=_E2E_DAILY_HTML)
            return httpx.Response(200, text=_E2E_HUB_HTML)

        src_cfg = SourceConfig(
            slug=_E2E_SOURCE_SLUG,
            name="E2E Insights Fixture",
            base_url="https://www.insightsonindia.com/current-affairs-upsc/",
            listing_url="https://www.insightsonindia.com/current-affairs-upsc/",
            adapter_name="insights_ias",
            allowed_hosts=["www.insightsonindia.com"],
            include_url_patterns=["/daily-current-affairs-"],
            exclude_url_patterns=[],
            request_delay_seconds=0.0,
        )
        fetcher = HttpFetcher(
            allowed_hosts={"www.insightsonindia.com"},
            request_delay_seconds=0.0,
            transport=httpx.MockTransport(web_handler),
        )
        adapter = InsightsIASAdapter(src_cfg, fetcher)

        async with session_factory() as session:
            ing_res = await IngestionPipeline(
                session=session,
                settings=settings,
                source_config=src_cfg,
                adapter=adapter,
                storage=IngestionStorage(settings.storage_dir),
            ).run(target_date=_E2E_DATE)
            assert ing_res.stored_articles == 1
            articles = await ArticleRepository(session).list_extracted_by_date(_E2E_DATE)
            assert len(articles) == 1
            article_id_holder[0] = articles[0].id

            # Register real Telegram owner
            user, _ = await TelegramUserRepository(session).register_or_update_user(
                telegram_user_id=_E2E_CHAT_ID,
                telegram_chat_id=_E2E_CHAT_ID,
                username="e2e_owner",
                first_name="E2E",
            )
            await session.commit()

            # 2. Classification & consolidation
            router = ModelRouter.from_settings(settings)
            taxonomy = TopicTaxonomyRegistry.from_yaml(settings.taxonomy_config_path)
            llm = OpenRouterClient(
                settings=settings,
                router=router,
                usage_recorder=LLMUsageRepository(session).record_usage,
                transport=_build_mock_openrouter(article_id_holder),
            )
            cls_res = await TopicPipeline(
                session=session,
                classifier=ArticleClassifier(llm_client=llm, taxonomy=taxonomy),
                consolidator=TopicConsolidator(llm_client=llm, taxonomy=taxonomy),
            ).run(target_date=_E2E_DATE)
            assert cls_res.topics_created == 1

            # 3. Notes + Tier-2 verify + real WeasyPrint PDF + cache-skip re-run
            doc_storage = DocumentStorage(settings.storage_dir)
            notes_pipe = NotesPipeline(
                session=session,
                generator=StudyNotesGenerator(
                    llm_client=llm,
                    validator=NotesValidator(llm_client=llm, verify_enabled=True),
                ),
                digest_builder=DailyDigestBuilder(brand_name="Current Affairs Brief"),
                storage=doc_storage,
            )
            notes_res = await notes_pipe.run(target_date=_E2E_DATE, render_pdf=True)
            assert notes_res.digest_status == "pdf_ready"
            assert notes_res.pdf_path is not None
            pdf_bytes = doc_storage.resolve_relative(notes_res.pdf_path).read_bytes()
            assert pdf_bytes.startswith(b"%PDF-")

            notes_cached = await notes_pipe.run(target_date=_E2E_DATE, render_pdf=True)
            assert notes_cached.pdf_reused_cache is True

            # 4. Quiz generation + blind-solve verification (1 question)
            quiz_res = await QuizPipeline(
                session=session,
                generator=QuizGenerator(
                    llm_client=llm,
                    verifier=QuizAnswerVerifier(llm_client=llm, verify_enabled=True),
                ),
                default_target_count=1,
                min_questions=1,
            ).run(target_date=_E2E_DATE, target_count=1)
            assert quiz_res.quiz_status == "ready"
            assert quiz_res.verified_count == 1

        # 5. Telegram morning PDF & evening quiz delivery + attempt scoring/review
        fake_bot = AsyncMock()
        fake_bot.send_document.return_value = SimpleNamespace(message_id=11)
        fake_bot.send_message.return_value = SimpleNamespace(message_id=12)
        del_svc = TelegramDeliveryService(
            bot=fake_bot,
            session_factory=session_factory,
            storage=DocumentStorage(settings.storage_dir),
        )
        m_out = await del_svc.send_morning_digest(target_date=_E2E_DATE, chat_id=_E2E_CHAT_ID)
        assert m_out.status == "sent"
        assert fake_bot.send_document.await_args.kwargs["document"].startswith(b"%PDF-")
        assert (
            await del_svc.send_morning_digest(target_date=_E2E_DATE, chat_id=_E2E_CHAT_ID)
        ).status == "skipped_duplicate"

        e_out = await del_svc.send_evening_quiz(target_date=_E2E_DATE, chat_id=_E2E_CHAT_ID)
        assert e_out.status == "sent"

        async with session_factory() as session:
            q_svc = QuizSessionService(session)
            att, resumed = await q_svc.start_or_resume_attempt(
                target_date=_E2E_DATE, user_id=user.id
            )
            assert resumed is True
            q1, pos, total = await q_svc.get_next_question(att)
            assert q1 is not None and pos == 1 and total == 1
            right_idx = q1.correct_option_index
            ans = await q_svc.submit_answer(
                attempt_id=att.id, question_id=q1.id, selected_option_index=right_idx
            )
            assert ans.is_correct is True and ans.attempt_completed is True
            summary = await RevisionService(session).get_attempt_summary(
                user_id=user.id, target_date=_E2E_DATE
            )
            assert summary is not None and summary.percentage == 100.0
    finally:
        await _cleanup()
        await engine.dispose()
