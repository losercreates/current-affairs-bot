"""Idempotent Telegram delivery service shared by CLI and Phase 6 APScheduler."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from telegram.constants import ParseMode
from telegram.error import RetryAfter, TelegramError

from app.database.models.operations import JobStage, JobStatus
from app.database.repositories.delivery_repo import DeliveryRepository
from app.database.repositories.documents_repo import DailyDigestRepository
from app.database.repositories.processing_repo import TopicRepository
from app.database.repositories.quiz_repo import (
    QuizAttemptRepository,
    QuizRepository,
    TelegramUserRepository,
)
from app.database.repositories.system_repo import ProcessingJobRepository
from app.documents.storage import DocumentStorage
from app.logging import get_logger, redact_string
from app.quizzes.evaluator import QuizSessionService
from app.telegram.formatting import (
    _esc,
    format_evening_quiz_intro,
    format_morning_caption,
    format_question_html,
    format_topic_index_and_sources,
)
from app.telegram.keyboards import (
    build_answer_keyboard,
    build_resume_or_restart_keyboard,
)
from telegram import Bot, LinkPreviewOptions

logger = get_logger(__name__)

_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


@dataclass(frozen=True)
class DeliveryOutcome:
    """Structured result of a scheduled Telegram delivery attempt."""

    delivery_type: str
    target_date: date
    status: str  # sent | skipped_duplicate | skipped_already_completed | skipped_no_user | ...
    telegram_message_id: int | None = None
    error_message: str | None = None


async def _send_with_retry[T](action: Callable[[], Awaitable[T]], *, max_retries: int = 2) -> T:
    for attempt in range(max_retries + 1):
        try:
            return await action()
        except RetryAfter as exc:
            if attempt >= max_retries:
                raise
            delay = min(float(exc.retry_after), 10.0)
            logger.warning("telegram_rate_limited", retry_after_s=delay, attempt=attempt + 1)
            await asyncio.sleep(delay)
    raise RuntimeError("Unreachable retry state")


class TelegramDeliveryService:
    """Delivers morning digests, evening quizzes, and failure alerts idempotently."""

    def __init__(
        self,
        *,
        bot: Bot | Any,
        session_factory: async_sessionmaker[AsyncSession],
        storage: DocumentStorage,
    ) -> None:
        self._bot = bot
        self._session_factory = session_factory
        self._storage = storage

    async def _resolve_chat_id(
        self,
        session: AsyncSession,
        explicit_chat_id: int | None,
    ) -> int | None:
        if explicit_chat_id is not None:
            return explicit_chat_id
        user = await TelegramUserRepository(session).get_active_user()
        return user.telegram_chat_id if user is not None else None

    async def _mark_job(
        self,
        session: AsyncSession,
        target_date: date,
        stage: JobStage,
        status: JobStatus,
        *,
        error_message: str | None = None,
    ) -> None:
        job_repo = ProcessingJobRepository(session)
        job, _ = await job_repo.get_or_create_stage(target_date, stage)
        await job_repo.mark_status(job, status, error_message=error_message)

    async def send_morning_digest(
        self,
        *,
        target_date: date,
        chat_id: int | None = None,
        force: bool = False,
    ) -> DeliveryOutcome:
        """Send the morning PDF briefing + topic index once per `(date, chat_id)`."""
        async with self._session_factory() as session:
            resolved_chat_id = await self._resolve_chat_id(session, chat_id)
            if resolved_chat_id is None:
                return DeliveryOutcome(
                    delivery_type="morning_digest",
                    target_date=target_date,
                    status="skipped_no_user",
                    error_message="No active registered Telegram user found.",
                )

            delivery_repo = DeliveryRepository(session)
            delivery, _ = await delivery_repo.get_or_create_scheduled(
                "morning_digest", target_date, resolved_chat_id
            )
            if delivery.status == "sent" and not force:
                return DeliveryOutcome(
                    delivery_type="morning_digest",
                    target_date=target_date,
                    status="skipped_duplicate",
                    telegram_message_id=delivery.telegram_message_id,
                )

            digest = await DailyDigestRepository(session).get_by_date(target_date)
            if digest is None:
                msg = f"No digest found for {target_date.isoformat()}."
                await delivery_repo.mark_failed(delivery, error_message=msg)
                await session.commit()
                return DeliveryOutcome(
                    delivery_type="morning_digest",
                    target_date=target_date,
                    status="skipped_missing_artifact",
                    error_message=msg,
                )

            topics = await TopicRepository(session).list_by_date(target_date)
            caption = format_morning_caption(digest)
            index_messages = format_topic_index_and_sources(digest, topics)

            await self._mark_job(session, target_date, JobStage.DELIVER_MORNING, JobStatus.RUNNING)
            try:
                pdf_sent = False
                if digest.pdf_path:
                    pdf_abs = self._storage.resolve_relative(digest.pdf_path)
                    if pdf_abs.is_file():
                        pdf_bytes = pdf_abs.read_bytes()
                        sent_msg = await _send_with_retry(
                            lambda: self._bot.send_document(
                                chat_id=resolved_chat_id,
                                document=pdf_bytes,
                                filename=pdf_abs.name,
                                caption=caption,
                                parse_mode=ParseMode.HTML,
                            )
                        )
                        pdf_sent = True

                if not pdf_sent:
                    sent_msg = await _send_with_retry(
                        lambda: self._bot.send_message(
                            chat_id=resolved_chat_id,
                            text=caption,
                            parse_mode=ParseMode.HTML,
                            link_preview_options=_NO_PREVIEW,
                        )
                    )

                for chunk in index_messages:
                    await _send_with_retry(
                        lambda c=chunk: self._bot.send_message(
                            chat_id=resolved_chat_id,
                            text=c,
                            parse_mode=ParseMode.HTML,
                            link_preview_options=_NO_PREVIEW,
                        )
                    )

                msg_id = getattr(sent_msg, "message_id", None)
                await delivery_repo.mark_sent(delivery, telegram_message_id=msg_id)
                await self._mark_job(
                    session, target_date, JobStage.DELIVER_MORNING, JobStatus.COMPLETED
                )
                await session.commit()
                return DeliveryOutcome(
                    delivery_type="morning_digest",
                    target_date=target_date,
                    status="sent",
                    telegram_message_id=msg_id,
                )
            except (TelegramError, ValueError, OSError) as exc:
                safe_err = redact_string(str(exc))[:500]
                logger.error(
                    "morning_digest_delivery_failed",
                    target_date=target_date.isoformat(),
                    error=safe_err,
                )
                await delivery_repo.mark_failed(delivery, error_message=safe_err)
                await self._mark_job(
                    session,
                    target_date,
                    JobStage.DELIVER_MORNING,
                    JobStatus.FAILED,
                    error_message=safe_err,
                )
                await session.commit()
                return DeliveryOutcome(
                    delivery_type="morning_digest",
                    target_date=target_date,
                    status="failed",
                    error_message=safe_err,
                )

    async def send_evening_quiz(
        self,
        *,
        target_date: date,
        chat_id: int | None = None,
        force: bool = False,
    ) -> DeliveryOutcome:
        """Send the pre-generated evening quiz (Question 1 or Resume prompt) idempotently."""
        async with self._session_factory() as session:
            resolved_chat_id = await self._resolve_chat_id(session, chat_id)
            if resolved_chat_id is None:
                return DeliveryOutcome(
                    delivery_type="evening_quiz",
                    target_date=target_date,
                    status="skipped_no_user",
                    error_message="No active registered Telegram user found.",
                )

            user_repo = TelegramUserRepository(session)
            user = await user_repo.get_active_by_chat_id(resolved_chat_id)
            if user is None:
                return DeliveryOutcome(
                    delivery_type="evening_quiz",
                    target_date=target_date,
                    status="skipped_no_user",
                    error_message="No active Telegram user matches target chat.",
                )

            delivery_repo = DeliveryRepository(session)
            delivery, _ = await delivery_repo.get_or_create_scheduled(
                "evening_quiz", target_date, resolved_chat_id
            )
            if delivery.status == "sent" and not force:
                return DeliveryOutcome(
                    delivery_type="evening_quiz",
                    target_date=target_date,
                    status="skipped_duplicate",
                    telegram_message_id=delivery.telegram_message_id,
                )

            quiz = await QuizRepository(session).get_by_date(target_date)
            if quiz is None or quiz.status not in ("ready", "verified"):
                msg = f"No verified quiz ready for {target_date.isoformat()}."
                await delivery_repo.mark_failed(delivery, error_message=msg)
                await session.commit()
                return DeliveryOutcome(
                    delivery_type="evening_quiz",
                    target_date=target_date,
                    status="skipped_missing_artifact",
                    error_message=msg,
                )

            if not force:
                attempt_repo = QuizAttemptRepository(session)
                in_progress = await attempt_repo.get_in_progress(quiz.id, user.id)
                completed = await attempt_repo.get_latest_for_user(
                    user.id, target_date=target_date, completed_only=True
                )
                if in_progress is None and completed is not None:
                    logger.info(
                        "evening_quiz_skipped_already_completed",
                        target_date=target_date.isoformat(),
                    )
                    await self._mark_job(
                        session, target_date, JobStage.DELIVER_EVENING, JobStatus.SKIPPED
                    )
                    await session.commit()
                    return DeliveryOutcome(
                        delivery_type="evening_quiz",
                        target_date=target_date,
                        status="skipped_already_completed",
                    )

            svc = QuizSessionService(session)
            await self._mark_job(session, target_date, JobStage.DELIVER_EVENING, JobStatus.RUNNING)
            try:
                attempt, was_resumed = await svc.start_or_resume_attempt(
                    target_date=target_date,
                    user_id=user.id,
                    force_new=False,
                )
                question, pos, total = await svc.get_next_question(attempt)
                if question is None:
                    # Edge case: unfinished attempt already had all questions answered
                    attempt, _ = await svc.start_or_resume_attempt(
                        target_date=target_date, user_id=user.id, force_new=True
                    )
                    question, pos, total = await svc.get_next_question(attempt)
                    was_resumed = False

                if question is None:
                    raise ValueError(
                        f"Quiz for {target_date.isoformat()} has no verified questions"
                    )

                if was_resumed:
                    intro_text = format_evening_quiz_intro(
                        target_date, total, resumed=True, next_q=pos
                    )
                    sent_msg = await _send_with_retry(
                        lambda: self._bot.send_message(
                            chat_id=resolved_chat_id,
                            text=intro_text,
                            parse_mode=ParseMode.HTML,
                            reply_markup=build_resume_or_restart_keyboard(
                                target_date, next_q=pos, total_q=total
                            ),
                        )
                    )
                else:
                    intro_text = format_evening_quiz_intro(target_date, total)
                    await _send_with_retry(
                        lambda: self._bot.send_message(
                            chat_id=resolved_chat_id,
                            text=intro_text,
                            parse_mode=ParseMode.HTML,
                        )
                    )
                    q_html = format_question_html(question, number=pos, total=total)
                    sent_msg = await _send_with_retry(
                        lambda: self._bot.send_message(
                            chat_id=resolved_chat_id,
                            text=q_html,
                            parse_mode=ParseMode.HTML,
                            reply_markup=build_answer_keyboard(attempt.id, question.id),
                        )
                    )

                msg_id = getattr(sent_msg, "message_id", None)
                await delivery_repo.mark_sent(delivery, telegram_message_id=msg_id)
                await self._mark_job(
                    session, target_date, JobStage.DELIVER_EVENING, JobStatus.COMPLETED
                )
                await session.commit()
                return DeliveryOutcome(
                    delivery_type="evening_quiz",
                    target_date=target_date,
                    status="sent",
                    telegram_message_id=msg_id,
                )
            except (TelegramError, ValueError) as exc:
                safe_err = redact_string(str(exc))[:500]
                logger.error(
                    "evening_quiz_delivery_failed",
                    target_date=target_date.isoformat(),
                    error=safe_err,
                )
                await delivery_repo.mark_failed(delivery, error_message=safe_err)
                await self._mark_job(
                    session,
                    target_date,
                    JobStage.DELIVER_EVENING,
                    JobStatus.FAILED,
                    error_message=safe_err,
                )
                await session.commit()
                return DeliveryOutcome(
                    delivery_type="evening_quiz",
                    target_date=target_date,
                    status="failed",
                    error_message=safe_err,
                )

    async def send_failure_alert(
        self,
        *,
        target_date: date,
        stage: str,
        error_summary: str,
        chat_id: int | None = None,
    ) -> DeliveryOutcome:
        """Send an escaped operational failure alert (reused by Phase 6 scheduler)."""
        async with self._session_factory() as session:
            resolved_chat_id = await self._resolve_chat_id(session, chat_id)
            if resolved_chat_id is None:
                return DeliveryOutcome(
                    delivery_type="failure_alert",
                    target_date=target_date,
                    status="skipped_no_user",
                )

            delivery_repo = DeliveryRepository(session)
            delivery = await delivery_repo.create_failure_alert(target_date, resolved_chat_id)
            safe_error = redact_string(error_summary)[:400]
            text = (
                f"⚠️ <b>Pipeline Alert — {_esc(target_date.isoformat())}</b>\n"
                f"Stage: <code>{_esc(stage)}</code>\n"
                f"Error: {_esc(safe_error)}"
            )
            try:
                sent_msg = await _send_with_retry(
                    lambda: self._bot.send_message(
                        chat_id=resolved_chat_id,
                        text=text,
                        parse_mode=ParseMode.HTML,
                    )
                )
                msg_id = getattr(sent_msg, "message_id", None)
                await delivery_repo.mark_sent(delivery, telegram_message_id=msg_id)
                await session.commit()
                return DeliveryOutcome(
                    delivery_type="failure_alert",
                    target_date=target_date,
                    status="sent",
                    telegram_message_id=msg_id,
                )
            except TelegramError as exc:
                safe_err = redact_string(str(exc))[:500]
                await delivery_repo.mark_failed(delivery, error_message=safe_err)
                await session.commit()
                return DeliveryOutcome(
                    delivery_type="failure_alert",
                    target_date=target_date,
                    status="failed",
                    error_message=safe_err,
                )
