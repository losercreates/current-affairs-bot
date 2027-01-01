"""Tests for mocked Telegram delivery/handlers and live PostgreSQL delivery repositories."""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from app.config import Settings
from app.database.models.content import DailyDigest, Topic, TopicCategory
from app.database.models.ingestion import Source
from app.database.models.operations import Delivery, TelegramUser
from app.database.models.quiz import Quiz
from app.database.repositories.delivery_repo import DeliveryRepository
from app.database.repositories.quiz_repo import (
    QuestionWriteSpec,
    QuizRepository,
    TelegramUserRepository,
)
from app.database.session import create_engine_from_settings, create_session_factory
from app.documents.storage import DocumentStorage
from app.telegram.delivery import TelegramDeliveryService
from app.telegram.handlers import BotContext, build_handlers
from pydantic import SecretStr
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from telegram.error import TelegramError


class _FakeSessionContext:
    def __init__(self, session: AsyncMock) -> None:
        self._session = session

    async def __aenter__(self) -> AsyncMock:
        return self._session

    async def __aexit__(self, *_args: object) -> None:
        return None


def _fake_factory(session: AsyncMock) -> object:
    return lambda: _FakeSessionContext(session)


async def test_delivery_service_morning_pdf_fallback_and_duplicate_skip(tmp_path: Path) -> None:
    storage = DocumentStorage(tmp_path / "storage")
    _rel, pdf_abs = storage.pdf_target_path(date(2026, 12, 21), 1)
    pdf_abs.write_bytes(b"%PDF-1.7 fake")

    fake_bot = AsyncMock()
    fake_bot.send_document.return_value = SimpleNamespace(message_id=101)
    fake_bot.send_message.return_value = SimpleNamespace(message_id=102)
    session = AsyncMock()
    svc = TelegramDeliveryService(
        bot=fake_bot,
        session_factory=_fake_factory(session),  # type: ignore[arg-type]
        storage=storage,
    )

    delivery = Delivery(
        id=1,
        delivery_type="morning_digest",
        target_date=date(2026, 12, 21),
        telegram_chat_id=777,
        status="pending",
        attempts=0,
    )
    digest = DailyDigest(
        id=1,
        target_date=date(2026, 12, 21),
        status="pdf_ready",
        pdf_path="2026-12-21/current-affairs-brief-2026-12-21-v1.pdf",
        article_count=10,
        topic_count=1,
        version=1,
        topic_index_json=[{"category": "SCIENCE_TECH", "title": "Semicon 2.0"}],
    )
    user = TelegramUser(id=5, telegram_user_id=777, telegram_chat_id=777, is_active=True)

    with (
        patch("app.telegram.delivery.TelegramUserRepository") as mock_urepo,
        patch("app.telegram.delivery.DeliveryRepository") as mock_drepo,
        patch("app.telegram.delivery.DailyDigestRepository") as mock_digrepo,
        patch("app.telegram.delivery.TopicRepository") as mock_trepo,
        patch("app.telegram.delivery.ProcessingJobRepository") as mock_jrepo,
    ):
        mock_urepo.return_value.get_active_user = AsyncMock(return_value=user)
        mock_drepo.return_value.get_or_create_scheduled = AsyncMock(return_value=(delivery, True))
        mock_drepo.return_value.mark_sent = AsyncMock()
        mock_drepo.return_value.mark_failed = AsyncMock()
        mock_digrepo.return_value.get_by_date = AsyncMock(return_value=digest)
        mock_trepo.return_value.list_by_date = AsyncMock(return_value=[])
        mock_jrepo.return_value.get_or_create_stage = AsyncMock(
            return_value=(SimpleNamespace(), True)
        )
        mock_jrepo.return_value.mark_status = AsyncMock()

        res = await svc.send_morning_digest(target_date=date(2026, 12, 21))
        assert res.status == "sent" and res.telegram_message_id == 101
        fake_bot.send_document.assert_awaited_once()
        fake_bot.send_message.assert_awaited_once()

        # Duplicate skip when already marked sent
        delivery.status = "sent"
        delivery.telegram_message_id = 101
        res_dup = await svc.send_morning_digest(target_date=date(2026, 12, 21))
        assert res_dup.status == "skipped_duplicate"
        fake_bot.send_document.assert_awaited_once()

        # HTML-only fallback when PDF missing on disk
        delivery.status = "pending"
        digest.pdf_path = "2026-12-21/missing.pdf"
        digest.status = "html_ready"
        fake_bot.reset_mock()
        fake_bot.send_message.return_value = SimpleNamespace(message_id=202)
        res_fb = await svc.send_morning_digest(target_date=date(2026, 12, 21))
        assert res_fb.status == "sent" and res_fb.telegram_message_id == 202
        fake_bot.send_document.assert_not_awaited()
        assert fake_bot.send_message.await_count == 2

        # TelegramError recorded cleanly without throwing
        fake_bot.send_message.side_effect = TelegramError("network down")
        res_err = await svc.send_morning_digest(target_date=date(2026, 12, 21))
        assert res_err.status == "failed"
        mock_drepo.return_value.mark_failed.assert_awaited()


async def test_today_strict_missing_and_unauthorized_blocked(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        storage_dir=tmp_path / "storage",
        telegram_allowed_chat_id=1001,
    )
    session = AsyncMock()
    ctx = BotContext(
        settings=settings,
        session_factory=_fake_factory(session),  # type: ignore[arg-type]
        storage=DocumentStorage(settings.storage_dir),
    )
    handlers = build_handlers(ctx)

    # Unauthorized chat blocked
    bad_msg = AsyncMock()
    bad_update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=9999, type="private"),
        effective_user=SimpleNamespace(id=9999, is_bot=False, username="stranger", first_name="X"),
        effective_message=bad_msg,
    )
    with patch("app.telegram.handlers.TelegramUserRepository") as mock_urepo:
        mock_urepo.return_value.get_active_user = AsyncMock(return_value=None)
        await handlers["today"](bad_update, SimpleNamespace(args=["2026-12-21"]))  # type: ignore[operator]
    assert "restricted" in bad_msg.reply_text.await_args.args[0].lower()

    # Authorized owner gets strict "No digest found" message
    owner = TelegramUser(id=1, telegram_user_id=1001, telegram_chat_id=1001, is_active=True)
    ok_msg = AsyncMock()
    ok_update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=1001, type="private"),
        effective_user=SimpleNamespace(id=1001, is_bot=False, username="me", first_name="Me"),
        effective_message=ok_msg,
    )
    with (
        patch("app.telegram.handlers.TelegramUserRepository") as mock_urepo,
        patch("app.telegram.handlers.DailyDigestRepository") as mock_digrepo,
    ):
        mock_urepo.return_value.get_active_user = AsyncMock(return_value=owner)
        mock_urepo.return_value.get_active_by_chat_id = AsyncMock(return_value=owner)
        mock_digrepo.return_value.get_by_date = AsyncMock(return_value=None)
        await handlers["today"](ok_update, SimpleNamespace(args=["2026-12-21"]))  # type: ignore[operator]
    assert ok_msg.reply_text.await_args.args[0] == "No digest found for 2026-12-21."


async def test_evening_quiz_skips_silently_when_already_completed(tmp_path: Path) -> None:
    fake_bot = AsyncMock()
    session = AsyncMock()
    svc = TelegramDeliveryService(
        bot=fake_bot,
        session_factory=_fake_factory(session),  # type: ignore[arg-type]
        storage=DocumentStorage(tmp_path / "storage"),
    )
    user = TelegramUser(id=5, telegram_user_id=777, telegram_chat_id=777, is_active=True)
    delivery = Delivery(
        id=2,
        delivery_type="evening_quiz",
        target_date=date(2026, 12, 21),
        telegram_chat_id=777,
        status="pending",
        attempts=0,
    )
    quiz = Quiz(
        id=9,
        target_date=date(2026, 12, 21),
        title="Quiz",
        status="ready",
        question_count=1,
    )
    completed_attempt = SimpleNamespace(id=1, status="completed")

    with (
        patch("app.telegram.delivery.TelegramUserRepository") as mock_urepo,
        patch("app.telegram.delivery.DeliveryRepository") as mock_drepo,
        patch("app.telegram.delivery.QuizRepository") as mock_qrepo,
        patch("app.telegram.delivery.QuizAttemptRepository") as mock_arepo,
        patch("app.telegram.delivery.ProcessingJobRepository") as mock_jrepo,
    ):
        mock_urepo.return_value.get_active_user = AsyncMock(return_value=user)
        mock_urepo.return_value.get_active_by_chat_id = AsyncMock(return_value=user)
        mock_drepo.return_value.get_or_create_scheduled = AsyncMock(return_value=(delivery, True))
        mock_qrepo.return_value.get_by_date = AsyncMock(return_value=quiz)
        mock_arepo.return_value.get_in_progress = AsyncMock(return_value=None)
        mock_arepo.return_value.get_latest_for_user = AsyncMock(return_value=completed_attempt)
        mock_jrepo.return_value.get_or_create_stage = AsyncMock(
            return_value=(SimpleNamespace(), True)
        )
        mock_jrepo.return_value.mark_status = AsyncMock()

        res = await svc.send_evening_quiz(target_date=date(2026, 12, 21))

    assert res.status == "skipped_already_completed"
    fake_bot.send_message.assert_not_awaited()
    mock_jrepo.return_value.mark_status.assert_awaited_once()


@pytest.mark.integration
async def test_live_postgresql_telegram_bot_end_to_end_flow() -> None:
    db_url = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not db_url:
        pytest.skip("DATABASE_URL / TEST_DATABASE_URL not set for integration test")

    test_date = date(2099, 1, 5)
    test_tg_id = 999999005
    settings = Settings(
        _env_file=None,
        database_url=SecretStr(db_url),
        telegram_allowed_chat_id=test_tg_id,
    )
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            # Ensure clean slate for synthetic test rows
            await session.execute(
                delete(Delivery).where(
                    Delivery.target_date == test_date,
                    Delivery.telegram_chat_id == test_tg_id,
                )
            )
            await session.execute(delete(Quiz).where(Quiz.target_date == test_date))
            await session.execute(
                delete(TelegramUser).where(TelegramUser.telegram_user_id == test_tg_id)
            )
            await session.execute(delete(Topic).where(Topic.target_date == test_date))
            await session.execute(delete(Source).where(Source.slug == "phase5_test_src"))
            await session.commit()

            # Register real user and confirm local_cli sentinel stays separate
            u_repo = TelegramUserRepository(session)
            await u_repo.get_or_create_local_cli_user()
            real_user, created = await u_repo.register_or_update_user(
                telegram_user_id=test_tg_id,
                telegram_chat_id=test_tg_id,
                username="p5_owner",
                first_name="Owner",
            )
            assert created is True
            assert (await u_repo.get_active_by_chat_id(test_tg_id)).id == real_user.id  # type: ignore[union-attr]

            # Seed quiz with 2 verified questions
            src = Source(
                slug="phase5_test_src",
                name="Phase 5 Test Source",
                base_url="https://example.com",
                adapter_name="insights_ias",
            )
            topic = Topic(
                target_date=test_date,
                slug="p5-topic",
                title="Phase 5 Topic",
                category=TopicCategory.SCIENCE_TECH.value,
                topic_tags=[],
                consolidation_status="notes_generated",
                display_order=1,
            )
            session.add_all([src, topic])
            await session.flush()

            await QuizRepository(session).replace_quiz_for_date(
                target_date=test_date,
                title="Phase 5 Quiz",
                status="ready",
                prompt_version="mcq_generation_v1",
                error_message=None,
                question_specs=[
                    QuestionWriteSpec(
                        topic_id=topic.id,
                        question_order=1,
                        question_type="single_correct",
                        difficulty="easy",
                        question_text="P5 Q1?",
                        statements_json=None,
                        options_json=["A", "B", "C", "D"],
                        correct_option_index=1,
                        explanation="B is right.",
                        distractor_explanations_json={"0": "A is wrong."},
                        source_evidence_json=[],
                        verification_status="verified",
                    ),
                    QuestionWriteSpec(
                        topic_id=topic.id,
                        question_order=2,
                        question_type="single_correct",
                        difficulty="medium",
                        question_text="P5 Q2?",
                        statements_json=None,
                        options_json=["W", "X", "Y", "Z"],
                        correct_option_index=2,
                        explanation="Y is right.",
                        distractor_explanations_json={},
                        source_evidence_json=[],
                        verification_status="verified",
                    ),
                ],
            )
            # Test idempotent scheduled delivery unique constraint
            d_repo = DeliveryRepository(session)
            d1, d_created = await d_repo.get_or_create_scheduled(
                "evening_quiz", test_date, test_tg_id
            )
            assert d_created is True
            await d_repo.mark_sent(d1, telegram_message_id=501)
            await session.commit()

            # Raw duplicate insert raises IntegrityError
            session.add(
                Delivery(
                    delivery_type="evening_quiz",
                    target_date=test_date,
                    telegram_chat_id=test_tg_id,
                    status="pending",
                )
            )
            with pytest.raises(IntegrityError):
                await session.flush()
            await session.rollback()

            # Exercise full handler callback flow: /quiz -> wrong tap -> dup tap -> Next -> Q2 ->
            # /score -> /review -> /history
            ctx = BotContext(
                settings=settings,
                session_factory=session_factory,
                storage=DocumentStorage(settings.storage_dir),
            )
            handlers = build_handlers(ctx)
            tg_user = SimpleNamespace(
                id=test_tg_id, is_bot=False, username="p5_owner", first_name="Owner"
            )
            tg_chat = SimpleNamespace(id=test_tg_id, type="private")

            quiz_msg = AsyncMock()
            await handlers["quiz"](
                SimpleNamespace(
                    effective_chat=tg_chat, effective_user=tg_user, effective_message=quiz_msg
                ),
                SimpleNamespace(args=[test_date.isoformat()]),
            )  # type: ignore[operator]
            assert quiz_msg.reply_text.await_count == 2  # intro + Q1
            q1_kb = quiz_msg.reply_text.await_args_list[1].kwargs["reply_markup"]
            cb_wrong_q1 = q1_kb.inline_keyboard[0][0].callback_data  # option A (wrong)

            bot_mock = AsyncMock()
            q1_cb_msg = AsyncMock(text_html="<b>Q1/2</b>", message_id=900)
            cb_update = SimpleNamespace(
                effective_chat=tg_chat,
                effective_user=tg_user,
                callback_query=SimpleNamespace(
                    data=cb_wrong_q1,
                    message=q1_cb_msg,
                    answer=AsyncMock(),
                ),
            )
            await handlers["callback"](cb_update, SimpleNamespace(bot=bot_mock))  # type: ignore[operator]
            assert "Incorrect" in bot_mock.send_message.await_args.kwargs["text"]
            next_kb = bot_mock.send_message.await_args.kwargs["reply_markup"]
            cb_next = next_kb.inline_keyboard[0][0].callback_data

            # Duplicate tap must NOT double-score or send another feedback message
            bot_mock.reset_mock()
            await handlers["callback"](cb_update, SimpleNamespace(bot=bot_mock))  # type: ignore[operator]
            bot_mock.send_message.assert_not_awaited()

            # Tap Next -> sends Q2
            await handlers["callback"](
                SimpleNamespace(
                    effective_chat=tg_chat,
                    effective_user=tg_user,
                    callback_query=SimpleNamespace(
                        data=cb_next,
                        message=AsyncMock(),
                        answer=AsyncMock(),
                    ),
                ),
                SimpleNamespace(bot=bot_mock),
            )  # type: ignore[operator]
            q2_kb = bot_mock.send_message.await_args.kwargs["reply_markup"]
            cb_correct_q2 = q2_kb.inline_keyboard[0][2].callback_data  # option C (correct)

            # Answer Q2 -> completes attempt at 1/2 (50.0%)
            await handlers["callback"](
                SimpleNamespace(
                    effective_chat=tg_chat,
                    effective_user=tg_user,
                    callback_query=SimpleNamespace(
                        data=cb_correct_q2,
                        message=AsyncMock(text_html="<b>Q2/2</b>", message_id=901),
                        answer=AsyncMock(),
                    ),
                ),
                SimpleNamespace(bot=bot_mock),
            )  # type: ignore[operator]
            assert "50.0%" in bot_mock.send_message.await_args.kwargs["text"]

            # Verify /score, /review, /history
            score_msg = AsyncMock()
            await handlers["score"](
                SimpleNamespace(
                    effective_chat=tg_chat, effective_user=tg_user, effective_message=score_msg
                ),
                SimpleNamespace(args=[test_date.isoformat()]),
            )  # type: ignore[operator]
            assert "1/2 (50.0%)" in score_msg.reply_text.await_args.args[0]

            review_msg = AsyncMock()
            await handlers["review"](
                SimpleNamespace(
                    effective_chat=tg_chat, effective_user=tg_user, effective_message=review_msg
                ),
                SimpleNamespace(args=[test_date.isoformat()]),
            )  # type: ignore[operator]
            assert "P5 Q1?" in review_msg.reply_text.await_args.args[0]

            hist_msg = AsyncMock()
            await handlers["history"](
                SimpleNamespace(
                    effective_chat=tg_chat, effective_user=tg_user, effective_message=hist_msg
                ),
                SimpleNamespace(args=[]),
            )  # type: ignore[operator]
            assert test_date.isoformat() in hist_msg.reply_text.await_args.args[0]

            # Cleanup committed synthetic test rows
            async with session_factory() as cleanup:
                await cleanup.execute(
                    delete(Delivery).where(
                        Delivery.target_date == test_date,
                        Delivery.telegram_chat_id == test_tg_id,
                    )
                )
                await cleanup.execute(delete(Quiz).where(Quiz.target_date == test_date))
                await cleanup.execute(
                    delete(TelegramUser).where(TelegramUser.telegram_user_id == test_tg_id)
                )
                await cleanup.execute(delete(Topic).where(Topic.target_date == test_date))
                await cleanup.execute(delete(Source).where(Source.slug == "phase5_test_src"))
                await cleanup.commit()
    finally:
        await engine.dispose()
