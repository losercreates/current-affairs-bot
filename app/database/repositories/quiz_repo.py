"""Repositories for Telegram users, quizzes, questions, attempts, and responses."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import selectinload

from app.database.models.operations import TelegramUser
from app.database.models.quiz import Question, Quiz, QuizAttempt, QuizResponse
from app.database.repositories.base import BaseRepository

LOCAL_CLI_TELEGRAM_USER_ID = 0
LOCAL_CLI_TELEGRAM_CHAT_ID = 0


@dataclass(frozen=True)
class QuestionWriteSpec:
    """Finalized question row ready for transactional persistence."""

    topic_id: int | None
    question_order: int
    question_type: str
    difficulty: str
    question_text: str
    statements_json: list[str] | dict[str, Any] | None
    options_json: list[str]
    correct_option_index: int
    explanation: str
    distractor_explanations_json: dict[str, str]
    source_evidence_json: list[dict[str, Any]]
    verification_status: str
    verification_notes: str | None = None


class TelegramUserRepository(BaseRepository[TelegramUser]):
    """Persistence operations for authorized Telegram users and local CLI profile."""

    model = TelegramUser

    async def get_by_telegram_user_id(self, telegram_user_id: int) -> TelegramUser | None:
        """Fetch a user by external Telegram user ID."""
        stmt = select(TelegramUser).where(TelegramUser.telegram_user_id == telegram_user_id)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_or_create_local_cli_user(self) -> TelegramUser:
        """Return the inactive sentinel user for local Phase 4 CLI quiz attempts.

        Keeping `is_active=False` ensures scheduled Telegram jobs never target `chat_id=0`
        while satisfying the `quiz_attempts.telegram_user_id` FK without a schema migration.
        """
        existing = await self.get_by_telegram_user_id(LOCAL_CLI_TELEGRAM_USER_ID)
        if existing is not None:
            return existing

        user = TelegramUser(
            telegram_user_id=LOCAL_CLI_TELEGRAM_USER_ID,
            telegram_chat_id=LOCAL_CLI_TELEGRAM_CHAT_ID,
            username="local_cli",
            first_name="Local CLI",
            is_active=False,
        )
        self.add(user)
        await self.flush()
        return user

    async def get_active_user(self) -> TelegramUser | None:
        """Return the active real Telegram user, excluding the inactive local CLI sentinel."""
        stmt = (
            select(TelegramUser)
            .where(
                TelegramUser.is_active.is_(True),
                TelegramUser.telegram_user_id > 0,
            )
            .order_by(TelegramUser.registered_at.asc(), TelegramUser.id.asc())
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_active_by_chat_id(self, chat_id: int) -> TelegramUser | None:
        """Return the active real Telegram user matching `chat_id`."""
        stmt = select(TelegramUser).where(
            TelegramUser.telegram_chat_id == chat_id,
            TelegramUser.is_active.is_(True),
            TelegramUser.telegram_user_id > 0,
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def register_or_update_user(
        self,
        *,
        telegram_user_id: int,
        telegram_chat_id: int,
        username: str | None,
        first_name: str | None,
    ) -> tuple[TelegramUser, bool]:
        """Register a real private Telegram user or refresh profile fields."""
        if telegram_user_id <= 0 or telegram_chat_id <= 0:
            raise ValueError("Real Telegram user and chat IDs must be positive integers")

        existing = await self.get_by_telegram_user_id(telegram_user_id)
        if existing is not None:
            existing.telegram_chat_id = telegram_chat_id
            existing.username = username
            existing.first_name = first_name
            existing.is_active = True
            await self.flush()
            return existing, False

        user = TelegramUser(
            telegram_user_id=telegram_user_id,
            telegram_chat_id=telegram_chat_id,
            username=username,
            first_name=first_name,
            is_active=True,
        )
        self.add(user)
        await self.flush()
        return user, True


class QuizRepository(BaseRepository[Quiz]):
    """Persistence operations for daily `quizzes` and `questions` rows."""

    model = Quiz

    async def get_by_date(
        self, target_date: date, *, include_questions: bool = False
    ) -> Quiz | None:
        """Fetch a daily quiz by IST date."""
        stmt = select(Quiz).where(Quiz.target_date == target_date)
        if include_questions:
            stmt = stmt.options(selectinload(Quiz.questions)).execution_options(
                populate_existing=True
            )
        result = await self._session.execute(stmt)
        quiz = result.scalar_one_or_none()
        if quiz is not None and include_questions:
            quiz.questions.sort(key=lambda q: q.question_order)
        return quiz

    async def get_question_by_id(self, question_id: int) -> Question | None:
        """Fetch a single question by primary key."""
        stmt = select(Question).where(Question.id == question_id)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_questions_for_quiz(
        self, quiz_id: int, *, verified_only: bool = True
    ) -> list[Question]:
        """List questions belonging to a quiz ordered by `question_order`."""
        stmt = select(Question).where(Question.quiz_id == quiz_id)
        if verified_only:
            stmt = stmt.where(Question.verification_status == "verified")
        stmt = stmt.order_by(Question.question_order, Question.id)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def has_attempts(self, quiz_id: int) -> bool:
        """Return True if any user attempts exist for the given quiz."""
        stmt = select(QuizAttempt.id).where(QuizAttempt.quiz_id == quiz_id).limit(1)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def replace_quiz_for_date(
        self,
        *,
        target_date: date,
        title: str,
        status: str,
        prompt_version: str | None,
        error_message: str | None,
        question_specs: list[QuestionWriteSpec],
        discard_attempts: bool = False,
    ) -> Quiz:
        """Create or replace a daily quiz and its questions transactionally."""
        existing = await self.get_by_date(target_date)
        now = datetime.now(UTC)
        if existing is None:
            quiz = Quiz(
                target_date=target_date,
                title=title,
                status=status,
                question_count=len(question_specs),
                prompt_version=prompt_version,
                error_message=error_message[:1000] if error_message else None,
                generated_at=now,
            )
            self.add(quiz)
            await self.flush()
        else:
            if discard_attempts:
                await self._session.execute(
                    delete(QuizAttempt).where(QuizAttempt.quiz_id == existing.id)
                )
            elif await self.has_attempts(existing.id):
                raise ValueError(
                    f"Quiz for {target_date.isoformat()} already has recorded attempts; "
                    "pass discard_attempts=True to overwrite."
                )
            await self._session.execute(delete(Question).where(Question.quiz_id == existing.id))
            await self.flush()
            existing.title = title
            existing.status = status
            existing.question_count = len(question_specs)
            existing.prompt_version = prompt_version
            existing.error_message = error_message[:1000] if error_message else None
            existing.generated_at = now
            quiz = existing

        for spec in question_specs:
            question = Question(
                quiz_id=quiz.id,
                topic_id=spec.topic_id,
                question_order=spec.question_order,
                question_type=spec.question_type,
                difficulty=spec.difficulty,
                question_text=spec.question_text,
                statements_json=spec.statements_json,
                options_json=spec.options_json,
                correct_option_index=spec.correct_option_index,
                explanation=spec.explanation,
                distractor_explanations_json=spec.distractor_explanations_json,
                source_evidence_json=spec.source_evidence_json,
                verification_status=spec.verification_status,
                verification_notes=spec.verification_notes,
            )
            self._session.add(question)

        await self.flush()
        return quiz


class QuizAttemptRepository(BaseRepository[QuizAttempt]):
    """Persistence operations for `quiz_attempts` and `quiz_responses`."""

    model = QuizAttempt

    async def get_by_id(
        self, attempt_id: int, *, include_details: bool = False
    ) -> QuizAttempt | None:
        """Fetch an attempt by primary key, optionally eager-loading quiz and responses."""
        stmt = select(QuizAttempt).where(QuizAttempt.id == attempt_id)
        if include_details:
            stmt = stmt.options(
                selectinload(QuizAttempt.quiz),
                selectinload(QuizAttempt.responses).selectinload(QuizResponse.question),
            ).execution_options(populate_existing=True)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_in_progress(self, quiz_id: int, user_id: int) -> QuizAttempt | None:
        """Fetch the active in-progress attempt for a user and quiz, if any."""
        stmt = (
            select(QuizAttempt)
            .where(
                QuizAttempt.quiz_id == quiz_id,
                QuizAttempt.telegram_user_id == user_id,
                QuizAttempt.status == "in_progress",
            )
            .options(selectinload(QuizAttempt.responses))
            .execution_options(populate_existing=True)
            .order_by(QuizAttempt.attempt_number.desc())
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_latest_for_user(
        self, user_id: int, *, target_date: date | None = None, completed_only: bool = False
    ) -> QuizAttempt | None:
        """Fetch the latest quiz attempt for a user, optionally filtered by date/status."""
        stmt = (
            select(QuizAttempt)
            .join(Quiz, QuizAttempt.quiz_id == Quiz.id)
            .where(QuizAttempt.telegram_user_id == user_id)
            .options(
                selectinload(QuizAttempt.quiz),
                selectinload(QuizAttempt.responses).selectinload(QuizResponse.question),
            )
            .execution_options(populate_existing=True)
        )
        if target_date is not None:
            stmt = stmt.where(Quiz.target_date == target_date)
        if completed_only:
            stmt = stmt.where(QuizAttempt.status == "completed")
        stmt = stmt.order_by(
            Quiz.target_date.desc(),
            QuizAttempt.attempt_number.desc(),
            QuizAttempt.id.desc(),
        ).limit(1)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_history_for_user(self, user_id: int, *, limit: int = 20) -> list[QuizAttempt]:
        """List recent attempts for a user ordered newest first."""
        stmt = (
            select(QuizAttempt)
            .join(Quiz, QuizAttempt.quiz_id == Quiz.id)
            .where(QuizAttempt.telegram_user_id == user_id)
            .options(selectinload(QuizAttempt.quiz))
            .order_by(
                QuizAttempt.started_at.desc(),
                QuizAttempt.id.desc(),
            )
            .limit(limit)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def create_attempt(
        self, *, quiz_id: int, user_id: int, total_questions: int
    ) -> QuizAttempt:
        """Create a new in-progress attempt with incremented `attempt_number`."""
        max_num_stmt = select(func.coalesce(func.max(QuizAttempt.attempt_number), 0)).where(
            QuizAttempt.quiz_id == quiz_id,
            QuizAttempt.telegram_user_id == user_id,
        )
        max_num = int((await self._session.execute(max_num_stmt)).scalar_one())
        attempt = QuizAttempt(
            quiz_id=quiz_id,
            telegram_user_id=user_id,
            attempt_number=max_num + 1,
            status="in_progress",
            current_question_order=1,
            total_questions=total_questions,
            correct_count=0,
            score=Decimal("0.00"),
        )
        self.add(attempt)
        await self.flush()
        return attempt

    async def get_response(self, attempt_id: int, question_id: int) -> QuizResponse | None:
        """Return an existing response for `(attempt_id, question_id)` if already submitted."""
        stmt = select(QuizResponse).where(
            QuizResponse.attempt_id == attempt_id,
            QuizResponse.question_id == question_id,
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_responses_for_attempt(self, attempt_id: int) -> list[QuizResponse]:
        """List all persisted responses for an attempt with linked questions."""
        stmt = (
            select(QuizResponse)
            .where(QuizResponse.attempt_id == attempt_id)
            .options(selectinload(QuizResponse.question))
            .order_by(QuizResponse.answered_at, QuizResponse.id)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def record_response(
        self,
        *,
        attempt: QuizAttempt,
        question: Question,
        selected_option_index: int,
        is_correct: bool,
        telegram_message_id: int | None = None,
    ) -> tuple[QuizResponse, bool]:
        """Insert a response idempotently and return `(response, was_created)`."""
        existing = await self.get_response(attempt.id, question.id)
        if existing is not None:
            return existing, False

        response = QuizResponse(
            attempt_id=attempt.id,
            question_id=question.id,
            selected_option_index=selected_option_index,
            is_correct=is_correct,
            telegram_message_id=telegram_message_id,
        )
        self._session.add(response)
        await self.flush()
        return response, True

    async def recalculate_attempt_state(
        self,
        attempt: QuizAttempt,
        *,
        ordered_questions: list[Question],
        score: Decimal,
        correct_count: int,
        answered_ids: set[int],
    ) -> QuizAttempt:
        """Persist deterministically recomputed attempt counters and completion state."""
        attempt.correct_count = correct_count
        attempt.score = score
        next_unanswered = next(
            (q.question_order for q in ordered_questions if q.id not in answered_ids),
            None,
        )
        if next_unanswered is None and len(ordered_questions) > 0:
            attempt.status = "completed"
            attempt.completed_at = datetime.now(UTC)
            attempt.current_question_order = ordered_questions[-1].question_order
        elif next_unanswered is not None:
            attempt.current_question_order = next_unanswered
        await self.flush()
        return attempt

    async def list_incorrect_responses(
        self,
        user_id: int,
        *,
        attempt_id: int | None = None,
        target_date: date | None = None,
        limit: int = 30,
    ) -> list[QuizResponse]:
        """List incorrect quiz responses for revision across an attempt or history."""
        stmt = (
            select(QuizResponse)
            .join(QuizAttempt, QuizResponse.attempt_id == QuizAttempt.id)
            .join(Quiz, QuizAttempt.quiz_id == Quiz.id)
            .where(
                QuizAttempt.telegram_user_id == user_id,
                QuizResponse.is_correct.is_(False),
            )
            .options(
                selectinload(QuizResponse.question),
                selectinload(QuizResponse.attempt).selectinload(QuizAttempt.quiz),
            )
        )
        if attempt_id is not None:
            stmt = stmt.where(QuizAttempt.id == attempt_id)
        if target_date is not None:
            stmt = stmt.where(Quiz.target_date == target_date)
        stmt = stmt.order_by(QuizResponse.answered_at.desc(), QuizResponse.id.desc()).limit(limit)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())
