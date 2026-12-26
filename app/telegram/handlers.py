"""Telegram command and inline-keyboard callback handlers."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from app.config import Settings
from app.database.repositories.documents_repo import DailyDigestRepository
from app.database.repositories.processing_repo import TopicRepository
from app.database.repositories.quiz_repo import (
    QuizAttemptRepository,
    QuizRepository,
    TelegramUserRepository,
)
from app.documents.storage import DocumentStorage
from app.logging import get_logger, redact_string
from app.quizzes.evaluator import OPTION_LABELS, QuizSessionService
from app.quizzes.revision import RevisionService
from app.telegram.auth import authorize_request, authorize_start
from app.telegram.formatting import (
    _esc,
    format_answer_feedback_html,
    format_evening_quiz_intro,
    format_help_message,
    format_history_html,
    format_morning_caption,
    format_question_html,
    format_review_messages_html,
    format_score_summary_html,
    format_topic_index_and_sources,
)
from app.telegram.keyboards import (
    build_answer_keyboard,
    build_completed_quiz_keyboard,
    build_next_question_keyboard,
    build_resume_or_restart_keyboard,
    build_retake_keyboard,
    parse_callback,
)
from telegram import LinkPreviewOptions, Update

logger = get_logger(__name__)

_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


@dataclass(frozen=True)
class BotContext:
    """Shared dependencies injected into Telegram handlers."""

    settings: Settings
    session_factory: async_sessionmaker[AsyncSession]
    storage: DocumentStorage


def _today_ist(settings: Settings) -> date:
    return datetime.now(settings.zoneinfo).date()


def _parse_optional_date(
    args: list[str] | None, settings: Settings
) -> tuple[date | None, str | None]:
    if not args:
        return _today_ist(settings), None
    try:
        return date.fromisoformat(args[0].strip()), None
    except ValueError:
        return None, "Invalid date format. Use <code>YYYY-MM-DD</code> (e.g., 2026-12-21)."


async def _clear_keyboard_safely(message: object, *, append_html: str | None = None) -> None:
    if message is None:
        return
    try:
        if append_html and hasattr(message, "text_html") and getattr(message, "text_html", None):
            new_text = f"{message.text_html}\n\n{append_html}"  # type: ignore[attr-defined]
            await message.edit_text(  # type: ignore[attr-defined]
                text=new_text,
                parse_mode=ParseMode.HTML,
                reply_markup=None,
                link_preview_options=_NO_PREVIEW,
            )
        else:
            await message.edit_reply_markup(reply_markup=None)  # type: ignore[attr-defined]
    except BadRequest:
        # Ignore "Message is not modified" or expired/deleted message edits
        pass


async def _send_next_question(
    *,
    session: AsyncSession,
    chat_id: int,
    bot: object,
    attempt_id: int,
) -> None:
    attempt_repo = QuizAttemptRepository(session)
    attempt = await attempt_repo.get_by_id(attempt_id)
    if attempt is None:
        await bot.send_message(chat_id=chat_id, text="Quiz attempt not found.")  # type: ignore[attr-defined]
        return
    svc = QuizSessionService(session)
    question, pos, total = await svc.get_next_question(attempt)
    if question is None:
        await bot.send_message(  # type: ignore[attr-defined]
            chat_id=chat_id,
            text="All questions in this attempt have already been answered. Use /score or /review.",
        )
        return
    await bot.send_message(  # type: ignore[attr-defined]
        chat_id=chat_id,
        text=format_question_html(question, number=pos, total=total),
        parse_mode=ParseMode.HTML,
        reply_markup=build_answer_keyboard(attempt.id, question.id),
    )


def build_handlers(ctx: BotContext) -> dict[str, object]:
    """Create bound async handlers for commands, callbacks, and errors."""

    async def start_handler(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg is None:
            return
        async with ctx.session_factory() as session:
            user_repo = TelegramUserRepository(session)
            auth = await authorize_start(update, settings=ctx.settings, user_repo=user_repo)
            if not auth.authorized or auth.user is None:
                logger.warning("telegram_start_rejected", reason=auth.reason)
                await msg.reply_text(auth.reason)
                return
            await session.commit()

        pin_hint = ""
        if ctx.settings.telegram_allowed_chat_id is None:
            pin_hint = (
                "\n\n<i>Tip: Pin this chat ID in your .env to lock access explicitly:</i>\n"
                f"<code>TELEGRAM_ALLOWED_CHAT_ID={auth.user.telegram_chat_id}</code>"
            )
        greeting = (
            "Registered successfully!"
            if auth.was_registered
            else "Welcome back — your registration is active."
        )
        await msg.reply_text(
            f"<b>Current Affairs Brief</b>\n{greeting}{pin_hint}\n\n{format_help_message()}",
            parse_mode=ParseMode.HTML,
        )

    async def help_handler(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg is None:
            return
        async with ctx.session_factory() as session:
            auth = await authorize_request(
                update, settings=ctx.settings, user_repo=TelegramUserRepository(session)
            )
            if not auth.authorized:
                await msg.reply_text(auth.reason)
                return
        await msg.reply_text(format_help_message(), parse_mode=ParseMode.HTML)

    async def today_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg is None:
            return
        target_date, err = _parse_optional_date(context.args, ctx.settings)
        if err or target_date is None:
            await msg.reply_text(err or "Invalid date.", parse_mode=ParseMode.HTML)
            return

        async with ctx.session_factory() as session:
            auth = await authorize_request(
                update, settings=ctx.settings, user_repo=TelegramUserRepository(session)
            )
            if not auth.authorized:
                await msg.reply_text(auth.reason)
                return
            digest = await DailyDigestRepository(session).get_by_date(target_date)
            if digest is None:
                # Strict behavior: never silently fall back to an older date
                await msg.reply_text(f"No digest found for {target_date.isoformat()}.")
                return
            topics = await TopicRepository(session).list_by_date(target_date)

        caption = format_morning_caption(digest)
        index_chunks = format_topic_index_and_sources(digest, topics)

        pdf_sent = False
        if digest.pdf_path:
            pdf_abs = ctx.storage.resolve_relative(digest.pdf_path)
            if pdf_abs.is_file():
                await msg.reply_document(
                    document=pdf_abs.read_bytes(),
                    filename=pdf_abs.name,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                )
                pdf_sent = True

        if not pdf_sent:
            await msg.reply_text(
                caption,
                parse_mode=ParseMode.HTML,
                link_preview_options=_NO_PREVIEW,
            )

        for chunk in index_chunks:
            await msg.reply_text(
                chunk,
                parse_mode=ParseMode.HTML,
                link_preview_options=_NO_PREVIEW,
            )

    async def quiz_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg is None:
            return
        target_date, err = _parse_optional_date(context.args, ctx.settings)
        if err or target_date is None:
            await msg.reply_text(err or "Invalid date.", parse_mode=ParseMode.HTML)
            return

        async with ctx.session_factory() as session:
            auth = await authorize_request(
                update, settings=ctx.settings, user_repo=TelegramUserRepository(session)
            )
            if not auth.authorized or auth.user is None:
                await msg.reply_text(auth.reason)
                return

            quiz = await QuizRepository(session).get_by_date(target_date)
            if quiz is None or quiz.status not in ("ready", "verified"):
                await msg.reply_text(f"No verified quiz found for {target_date.isoformat()}.")
                return

            attempt_repo = QuizAttemptRepository(session)
            svc = QuizSessionService(session)
            in_prog = await attempt_repo.get_in_progress(quiz.id, auth.user.id)
            if in_prog is not None:
                question, pos, total = await svc.get_next_question(in_prog)
                if question is not None:
                    await msg.reply_text(
                        format_evening_quiz_intro(target_date, total, resumed=True, next_q=pos),
                        parse_mode=ParseMode.HTML,
                        reply_markup=build_resume_or_restart_keyboard(
                            target_date, next_q=pos, total_q=total
                        ),
                    )
                    return

            latest_done = await attempt_repo.get_latest_for_user(
                auth.user.id, target_date=target_date, completed_only=True
            )
            if latest_done is not None:
                summary = await RevisionService(session).get_attempt_summary(
                    user_id=auth.user.id, attempt_id=latest_done.id
                )
                text = (
                    format_score_summary_html(summary)
                    if summary is not None
                    else f"You already completed the quiz for {target_date.isoformat()}."
                )
                await msg.reply_text(
                    text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=build_retake_keyboard(target_date),
                )
                return

            attempt, _ = await svc.start_or_resume_attempt(
                target_date=target_date, user_id=auth.user.id, force_new=False
            )
            question, pos, total = await svc.get_next_question(attempt)
            if question is None:
                await msg.reply_text(f"No verified questions found for {target_date.isoformat()}.")
                return
            await msg.reply_text(
                format_evening_quiz_intro(target_date, total),
                parse_mode=ParseMode.HTML,
            )
            await msg.reply_text(
                format_question_html(question, number=pos, total=total),
                parse_mode=ParseMode.HTML,
                reply_markup=build_answer_keyboard(attempt.id, question.id),
            )

    async def score_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg is None:
            return
        date_filter: date | None = None
        if context.args:
            date_filter, err = _parse_optional_date(context.args, ctx.settings)
            if err:
                await msg.reply_text(err, parse_mode=ParseMode.HTML)
                return

        async with ctx.session_factory() as session:
            auth = await authorize_request(
                update, settings=ctx.settings, user_repo=TelegramUserRepository(session)
            )
            if not auth.authorized or auth.user is None:
                await msg.reply_text(auth.reason)
                return
            summary = await RevisionService(session).get_attempt_summary(
                user_id=auth.user.id, target_date=date_filter
            )

        if summary is None:
            await msg.reply_text("No quiz attempts found yet. Send /quiz to begin.")
            return
        await msg.reply_text(format_score_summary_html(summary), parse_mode=ParseMode.HTML)

    async def review_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg is None:
            return
        date_filter: date | None = None
        if context.args:
            date_filter, err = _parse_optional_date(context.args, ctx.settings)
            if err:
                await msg.reply_text(err, parse_mode=ParseMode.HTML)
                return

        async with ctx.session_factory() as session:
            auth = await authorize_request(
                update, settings=ctx.settings, user_repo=TelegramUserRepository(session)
            )
            if not auth.authorized or auth.user is None:
                await msg.reply_text(auth.reason)
                return
            items = await RevisionService(session).get_incorrect_review(
                user_id=auth.user.id, target_date=date_filter
            )

        for chunk in format_review_messages_html(items):
            await msg.reply_text(
                chunk,
                parse_mode=ParseMode.HTML,
                link_preview_options=_NO_PREVIEW,
            )

    async def history_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg is None:
            return
        limit = 10
        if context.args:
            try:
                limit = min(max(int(context.args[0]), 1), 30)
            except ValueError:
                await msg.reply_text(
                    "Usage: <code>/history [1-30]</code>", parse_mode=ParseMode.HTML
                )
                return

        async with ctx.session_factory() as session:
            auth = await authorize_request(
                update, settings=ctx.settings, user_repo=TelegramUserRepository(session)
            )
            if not auth.authorized or auth.user is None:
                await msg.reply_text(auth.reason)
                return
            attempts = await RevisionService(session).list_history(
                user_id=auth.user.id, limit=limit
            )

        await msg.reply_text(format_history_html(attempts), parse_mode=ParseMode.HTML)

    async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        parsed = parse_callback(query.data)
        if parsed is None:
            await query.answer("Invalid or expired button.", show_alert=True)
            return

        async with ctx.session_factory() as session:
            auth = await authorize_request(
                update, settings=ctx.settings, user_repo=TelegramUserRepository(session)
            )
            if not auth.authorized or auth.user is None:
                await query.answer(auth.reason, show_alert=True)
                return

            chat_id = (
                update.effective_chat.id if update.effective_chat else auth.user.telegram_chat_id
            )
            attempt_repo = QuizAttemptRepository(session)

            if parsed.action == "answer":
                assert (
                    parsed.attempt_id is not None
                    and parsed.question_id is not None
                    and parsed.option_index is not None
                )
                attempt = await attempt_repo.get_by_id(parsed.attempt_id, include_details=True)
                if attempt is None or attempt.telegram_user_id != auth.user.id:
                    await query.answer("Quiz attempt not found.", show_alert=True)
                    return

                svc = QuizSessionService(session)
                try:
                    res = await svc.submit_answer(
                        attempt_id=attempt.id,
                        question_id=parsed.question_id,
                        selected_option_index=parsed.option_index,
                        telegram_message_id=getattr(query.message, "message_id", None),
                    )
                except ValueError as exc:
                    await query.answer(str(exc)[:180], show_alert=True)
                    return

                if res.was_duplicate:
                    await query.answer("You already answered this question.")
                    await _clear_keyboard_safely(query.message)
                    return

                question = await QuizRepository(session).get_question_by_id(parsed.question_id)
                if question is None:
                    await query.answer("Question unavailable.", show_alert=True)
                    return

                chosen_label = OPTION_LABELS[parsed.option_index]
                status_tag = "Correct" if res.is_correct else "Incorrect"
                await query.answer(f"{status_tag}!")
                await _clear_keyboard_safely(
                    query.message,
                    append_html=f"<i>Your answer: {chosen_label} ({_esc(status_tag)})</i>",
                )
                feedback_html = format_answer_feedback_html(res, question)
                if res.attempt_completed:
                    has_incorrect = res.correct_count < res.total_questions
                    markup = build_completed_quiz_keyboard(
                        attempt.id,
                        attempt.quiz.target_date,
                        has_incorrect=has_incorrect,
                    )
                else:
                    markup = build_next_question_keyboard(attempt.id)

                await context.bot.send_message(
                    chat_id=chat_id,
                    text=feedback_html,
                    parse_mode=ParseMode.HTML,
                    link_preview_options=_NO_PREVIEW,
                    reply_markup=markup,
                )
                return

            if parsed.action == "next":
                assert parsed.attempt_id is not None
                attempt = await attempt_repo.get_by_id(parsed.attempt_id)
                if attempt is None or attempt.telegram_user_id != auth.user.id:
                    await query.answer("Quiz attempt not found.", show_alert=True)
                    return
                await query.answer()
                await _clear_keyboard_safely(query.message)
                await _send_next_question(
                    session=session,
                    chat_id=chat_id,
                    bot=context.bot,
                    attempt_id=attempt.id,
                )
                return

            if parsed.action == "review":
                assert parsed.attempt_id is not None
                attempt = await attempt_repo.get_by_id(parsed.attempt_id)
                if attempt is None or attempt.telegram_user_id != auth.user.id:
                    await query.answer("Quiz attempt not found.", show_alert=True)
                    return
                await query.answer()
                items = await RevisionService(session).get_incorrect_review(
                    user_id=auth.user.id, attempt_id=attempt.id
                )
                for chunk in format_review_messages_html(items):
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=chunk,
                        parse_mode=ParseMode.HTML,
                        link_preview_options=_NO_PREVIEW,
                    )
                return

            if parsed.action in ("start_resume", "start_new"):
                assert parsed.target_date is not None
                svc = QuizSessionService(session)
                try:
                    attempt, _ = await svc.start_or_resume_attempt(
                        target_date=parsed.target_date,
                        user_id=auth.user.id,
                        force_new=(parsed.action == "start_new"),
                    )
                except ValueError as exc:
                    await query.answer(str(exc)[:180], show_alert=True)
                    return
                await query.answer()
                await _clear_keyboard_safely(query.message)
                await _send_next_question(
                    session=session,
                    chat_id=chat_id,
                    bot=context.bot,
                    attempt_id=attempt.id,
                )

    async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        err = redact_string(str(context.error)) if context.error else "Unknown error"
        logger.error("telegram_handler_error", error=err)
        if isinstance(update, Update) and update.effective_message is not None:
            with contextlib.suppress(Exception):
                await update.effective_message.reply_text(
                    "Something went wrong while processing that request. Please try again."
                )

    return {
        "start": start_handler,
        "help": help_handler,
        "today": today_handler,
        "quiz": quiz_handler,
        "score": score_handler,
        "review": review_handler,
        "history": history_handler,
        "callback": callback_handler,
        "error": error_handler,
    }
