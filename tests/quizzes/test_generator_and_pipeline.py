"""Tests for QuizGenerator targeted retries, QuizPipeline caching/guards, and live DB flow."""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from app.config import Settings
from app.database.models.content import ArticleTopic, Topic, TopicCategory
from app.database.models.ingestion import Article, ExtractionStatus, Source
from app.database.models.operations import TelegramUser
from app.database.models.quiz import Question, Quiz
from app.database.repositories.quiz_repo import QuestionWriteSpec, QuizRepository
from app.database.session import create_engine_from_settings, create_session_factory
from app.llm.client import OpenRouterClient
from app.llm.model_router import ModelRouter
from app.quizzes.evaluator import QuizSessionService
from app.quizzes.generator import QuizGenerator
from app.quizzes.pipeline import QuizOverwriteBlockedError, QuizPipeline
from app.quizzes.planner import QuestionSlot, TopicQuizPlan
from app.quizzes.revision import RevisionService
from app.quizzes.validator import QuizAnswerVerifier
from pydantic import SecretStr
from sqlalchemy import delete


def _sample_article(article_id: int = 1) -> Article:
    return Article(
        id=article_id,
        source_id=1,
        title="Semicon 2.0 Launch",
        url="https://www.insightsonindia.com/2026/12/21/post/#semicon",
        canonical_url="https://www.insightsonindia.com/2026/12/21/post/#semicon",
        published_date_ist=date(2026, 12, 21),
        fetched_at=datetime.now(UTC),
        extracted_content=(
            "Semicon 2.0 focuses on domestic chip design startups and expanding semiconductor "
            "talent pipelines across Indian universities over the next five years."
        ),
        content_hash="h1",
        normalized_hash="n1",
        extraction_status=ExtractionStatus.EXTRACTED.value,
    )


def _sample_topic(article: Article) -> Topic:
    topic = Topic(
        id=10,
        target_date=date(2026, 12, 21),
        slug="semicon-2",
        title="Semicon 2.0 Initiative",
        category=TopicCategory.SCIENCE_TECH.value,
        topic_tags=["TECH_SEMICONDUCTORS"],
        summary="Chip design initiative",
        consolidation_status="notes_generated",
        display_order=1,
    )
    topic.article_links = [ArticleTopic(article=article)]
    return topic


def _question_draft_json(slot_id: str, text: str, correct_idx: int = 0) -> dict[str, object]:
    return {
        "slot_id": slot_id,
        "question_type": "single_correct",
        "difficulty": "medium",
        "question_text": text,
        "statements": [],
        "match_left": [],
        "match_right": [],
        "options": [
            "Domestic chip design startups",
            "Deep-sea oil exploration",
            "Coal gasification plants",
            "Commercial aviation leasing",
        ],
        "correct_option_index": correct_idx,
        "explanation": "Semicon 2.0 focuses on domestic chip design startups and talent pipelines.",
        "distractor_explanations": [
            {"option_index": 1, "reason": "Not related to deep-sea oil."},
            {"option_index": 2, "reason": "Not related to coal."},
            {"option_index": 3, "reason": "Not related to aviation leasing."},
        ],
        "source_evidence": [
            {
                "article_id": 1,
                "text_span": "Semicon 2.0 focuses on domestic chip design startups",
            }
        ],
    }


async def test_generator_retries_only_rejected_slot() -> None:
    art = _sample_article(1)
    topic = _sample_topic(art)
    plan = TopicQuizPlan(
        topic=topic,
        slots=[
            QuestionSlot(
                slot_id="t10_s1",
                topic_id=10,
                question_type="single_correct",
                difficulty="medium",
            ),
            QuestionSlot(
                slot_id="t10_s2",
                topic_id=10,
                question_type="single_correct",
                difficulty="easy",
            ),
        ],
    )
    gen_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal gen_calls
        body = json.loads(request.content.decode("utf-8"))
        schema_name = body["response_format"]["json_schema"]["name"]
        if schema_name == "TopicQuizBatchOutput":
            gen_calls += 1
            if gen_calls == 1:
                payload = {
                    "questions": [
                        _question_draft_json(
                            "t10_s1", "What is the primary focus of the Semicon 2.0 initiative?"
                        ),
                        _question_draft_json(
                            "t10_s2",
                            "Which sector does Semicon 2.0 aim to expand talent for?",
                        ),
                    ]
                }
            else:
                # Retry pass should only request t10_s2
                assert "t10_s2" in body["messages"][1]["content"]
                assert (
                    "t10_s1" not in body["messages"][1]["content"].split("<rejection_feedback>")[0]
                )
                payload = {
                    "questions": [
                        _question_draft_json(
                            "t10_s2",
                            "Over what horizon does Semicon 2.0 expand semiconductor talent?",
                        )
                    ]
                }
        else:
            blind_qs = json.loads(
                body["messages"][1]["content"].split("<questions>\n")[1].split("\n</questions>")[0]
            )
            results = []
            for q in blind_qs:
                tid = q["temp_id"]
                correct_opt = next(
                    i
                    for i, opt in enumerate(q["options"])
                    if opt == "Domestic chip design startups"
                )
                if tid == "t10_s2_p0":
                    results.append(
                        {
                            "temp_id": tid,
                            "solved_option_index": correct_opt,
                            "verdict": "ambiguous",
                            "evidence_supported": True,
                            "confidence": "low",
                            "issues": ["Slightly ambiguous phrasing"],
                            "reasoning": "Needs clearer wording.",
                        }
                    )
                else:
                    results.append(
                        {
                            "temp_id": tid,
                            "solved_option_index": correct_opt,
                            "verdict": "verified",
                            "evidence_supported": True,
                            "confidence": "high",
                            "issues": [],
                            "reasoning": "Supported directly by excerpt.",
                        }
                    )
            payload = {"results": results}

        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(payload)}}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 150},
            },
        )

    settings = Settings(
        _env_file=None,
        openrouter_api_key=SecretStr("sk-or-test"),
        models_config_path=Path("config/models.yaml"),
    )
    client = OpenRouterClient(
        settings=settings,
        router=ModelRouter.from_settings(settings),
        transport=httpx.MockTransport(handler),
    )
    generator = QuizGenerator(
        llm_client=client,
        verifier=QuizAnswerVerifier(llm_client=client, verify_enabled=True),
    )
    res = await generator.generate_for_topic_plan(
        plan,
        study_note=None,
        target_date=date(2026, 12, 21),
        global_question_texts=[],
    )
    assert gen_calls == 2
    assert res.retried_count == 1
    assert len(res.accepted) == 2
    assert all(q.verification_status == "verified" for q in res.accepted)


async def test_pipeline_blocks_force_when_attempts_exist_and_reuses_cache() -> None:
    session = AsyncMock()
    dummy_gen = AsyncMock()
    dummy_gen.prompt_version = "mcq_generation_v1"
    dummy_gen.verify_enabled = True
    pipeline = QuizPipeline(session=session, generator=dummy_gen)

    cached_quiz = Quiz(
        id=9,
        target_date=date(2026, 12, 21),
        title="Quiz",
        status="ready",
        question_count=1,
    )
    cached_quiz.questions = [
        Question(
            question_order=1,
            question_type="single_correct",
            difficulty="medium",
            question_text="Cached question?",
            options_json=["A", "B", "C", "D"],
            correct_option_index=0,
            explanation="Because.",
            distractor_explanations_json={},
            source_evidence_json=[],
            verification_status="verified",
        )
    ]
    pipeline._quiz_repo.get_by_date = AsyncMock(return_value=cached_quiz)  # type: ignore[method-assign]
    pipeline._quiz_repo.has_attempts = AsyncMock(return_value=True)  # type: ignore[method-assign]

    res = await pipeline.run(target_date=date(2026, 12, 21))
    assert res.reused_cache is True
    assert res.verified_count == 1
    dummy_gen.generate_for_topic_plan.assert_not_awaited()

    with pytest.raises(QuizOverwriteBlockedError):
        await pipeline.run(target_date=date(2026, 12, 21), force=True, discard_attempts=False)


@pytest.mark.integration
async def test_live_postgresql_quiz_attempt_resume_idempotency_and_revision() -> None:
    db_url = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not db_url:
        pytest.skip("DATABASE_URL / TEST_DATABASE_URL not set for integration test")

    test_date = date(2099, 1, 4)
    test_tg_user_id = 999999004

    settings = Settings(_env_file=None, database_url=SecretStr(db_url))
    engine = create_engine_from_settings(settings)
    try:
        session_factory = create_session_factory(engine)
        async with session_factory() as session:
            # Clean any leftover rows from an interrupted prior run
            await session.execute(delete(Quiz).where(Quiz.target_date == test_date))
            await session.execute(
                delete(TelegramUser).where(TelegramUser.telegram_user_id == test_tg_user_id)
            )
            await session.execute(delete(Topic).where(Topic.target_date == test_date))
            await session.execute(delete(Source).where(Source.slug == "phase4_test_src"))
            await session.commit()

            src = Source(
                slug="phase4_test_src",
                name="Phase 4 Test Source",
                base_url="https://example.com",
                adapter_name="insights_ias",
            )
            session.add(src)
            topic = Topic(
                target_date=test_date,
                slug="phase4-test-topic",
                title="Phase 4 Test Topic",
                category=TopicCategory.SCIENCE_TECH.value,
                topic_tags=["TECH_SEMICONDUCTORS"],
                summary="Summary",
                consolidation_status="notes_generated",
                display_order=1,
            )
            user = TelegramUser(
                telegram_user_id=test_tg_user_id,
                telegram_chat_id=test_tg_user_id,
                username="phase4_tester",
                first_name="Tester",
                is_active=False,
            )
            session.add_all([src, topic, user])
            await session.flush()

            quiz_repo = QuizRepository(session)
            await quiz_repo.replace_quiz_for_date(
                target_date=test_date,
                title="Phase 4 Integration Quiz",
                status="ready",
                prompt_version="mcq_generation_v1",
                error_message=None,
                question_specs=[
                    QuestionWriteSpec(
                        topic_id=topic.id,
                        question_order=1,
                        question_type="single_correct",
                        difficulty="easy",
                        question_text="Q1?",
                        statements_json=None,
                        options_json=["A1", "B1", "C1", "D1"],
                        correct_option_index=1,
                        explanation="B1 is correct.",
                        distractor_explanations_json={"0": "A1 is wrong."},
                        source_evidence_json=[
                            {"article_id": 1, "text_span": "Support 1", "title": "Art 1"}
                        ],
                        verification_status="verified",
                    ),
                    QuestionWriteSpec(
                        topic_id=topic.id,
                        question_order=2,
                        question_type="match_following",
                        difficulty="hard",
                        question_text="Q2 match?",
                        statements_json={
                            "left": ["A. 1", "B. 2", "C. 3"],
                            "right": ["1. X", "2. Y", "3. Z"],
                        },
                        options_json=["A-1", "A-2", "A-3", "None"],
                        correct_option_index=0,
                        explanation="A-1 is correct.",
                        distractor_explanations_json={"2": "A-3 is wrong."},
                        source_evidence_json=[
                            {"article_id": 1, "text_span": "Support 2", "title": "Art 1"}
                        ],
                        verification_status="verified",
                    ),
                ],
            )
            await session.commit()

            svc = QuizSessionService(session)
            att, resumed = await svc.start_or_resume_attempt(target_date=test_date, user_id=user.id)
            assert resumed is False
            assert att.total_questions == 2

            q1, pos, total = await svc.get_next_question(att)
            assert q1 is not None and pos == 1 and total == 2
            r1 = await svc.submit_answer(
                attempt_id=att.id, question_id=q1.id, selected_option_index=1
            )
            assert r1.is_correct is True and r1.attempt_completed is False

            # Duplicate submission is idempotent
            r1_dup = await svc.submit_answer(
                attempt_id=att.id, question_id=q1.id, selected_option_index=0
            )
            assert r1_dup.was_duplicate is True
            assert r1_dup.correct_count == 1

            # Resume returns same attempt at Q2
            att_resumed, was_resumed = await svc.start_or_resume_attempt(
                target_date=test_date, user_id=user.id
            )
            assert was_resumed is True and att_resumed.id == att.id
            q2, pos2, _ = await svc.get_next_question(att_resumed)
            assert q2 is not None and pos2 == 2

            r2 = await svc.submit_answer(
                attempt_id=att.id, question_id=q2.id, selected_option_index=2
            )
            assert r2.is_correct is False
            assert r2.attempt_completed is True
            assert r2.correct_count == 1
            assert r2.percentage == 50.0
            assert r2.distractor_explanation == "A-3 is wrong."

            rev = RevisionService(session)
            summary = await rev.get_attempt_summary(user_id=user.id, target_date=test_date)
            assert summary is not None and summary.status == "completed"
            assert summary.accuracy_by_type == {"match_following": "0/1", "single_correct": "1/1"}
            incorrect = await rev.get_incorrect_review(user_id=user.id, target_date=test_date)
            assert len(incorrect) == 1 and incorrect[0].question_order == 2

            # Retake starts attempt #2 without LLM calls
            att2, resumed2 = await svc.start_or_resume_attempt(
                target_date=test_date, user_id=user.id
            )
            assert resumed2 is False and att2.attempt_number == 2
            history = await rev.list_history(user_id=user.id)
            assert len(history) == 2

            # Cleanup committed test rows
            await session.execute(delete(Quiz).where(Quiz.target_date == test_date))
            await session.execute(
                delete(TelegramUser).where(TelegramUser.telegram_user_id == test_tg_user_id)
            )
            await session.execute(delete(Topic).where(Topic.target_date == test_date))
            await session.execute(delete(Source).where(Source.slug == "phase4_test_src"))
            await session.commit()
    finally:
        await engine.dispose()
