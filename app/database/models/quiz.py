"""Quiz ORM models: Quiz, Question, QuizAttempt, and QuizResponse."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin


class Quiz(TimestampMixin, Base):
    """Daily quiz generated in the morning and delivered in the evening."""

    __tablename__ = "quizzes"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'generated', 'verified', 'ready', 'failed')",
            name="quiz_status_valid",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    target_date: Mapped[date] = mapped_column(Date, nullable=False, unique=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'pending'")
    )
    question_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    prompt_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    questions: Mapped[list[Question]] = relationship(
        back_populates="quiz",
        cascade="all, delete-orphan",
    )
    attempts: Mapped[list[QuizAttempt]] = relationship(
        back_populates="quiz",
        cascade="all, delete-orphan",
    )


class Question(Base):
    """Verified MCQ with source evidence."""

    __tablename__ = "questions"
    __table_args__ = (
        UniqueConstraint("quiz_id", "question_order", name="uq_questions_quiz_order"),
        CheckConstraint(
            "question_type IN ('single_correct', 'multiple_statement', 'correct_incorrect', "
            "'match_following', 'assertion_reasoning', 'conceptual')",
            name="question_type_valid",
        ),
        CheckConstraint(
            "difficulty IN ('easy', 'medium', 'hard')",
            name="difficulty_valid",
        ),
        CheckConstraint(
            "correct_option_index >= 0 AND correct_option_index <= 3",
            name="correct_option_range",
        ),
        CheckConstraint(
            "verification_status IN ('pending', 'verified', 'rejected')",
            name="verification_status_valid",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    quiz_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("quizzes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    topic_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("topics.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    question_order: Mapped[int] = mapped_column(Integer, nullable=False)
    question_type: Mapped[str] = mapped_column(String(40), nullable=False)
    difficulty: Mapped[str] = mapped_column(String(16), nullable=False)
    question_text: Mapped[str] = mapped_column(Text, nullable=False)
    statements_json: Mapped[list[str] | dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    options_json: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    correct_option_index: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    explanation: Mapped[str] = mapped_column(Text, nullable=False)
    distractor_explanations_json: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    source_evidence_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    verification_status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'pending'")
    )
    verification_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    quiz: Mapped[Quiz] = relationship(back_populates="questions")
    responses: Mapped[list[QuizResponse]] = relationship(
        back_populates="question",
        cascade="all, delete-orphan",
    )


class QuizAttempt(Base):
    """Persistent quiz attempt state surviving bot restarts."""

    __tablename__ = "quiz_attempts"
    __table_args__ = (
        UniqueConstraint(
            "quiz_id", "telegram_user_id", "attempt_number", name="uq_quiz_attempts_user_quiz_num"
        ),
        CheckConstraint(
            "status IN ('in_progress', 'completed', 'abandoned')",
            name="attempt_status_valid",
        ),
        Index("ix_quiz_attempts_user_status", "telegram_user_id", "status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    quiz_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("quizzes.id", ondelete="CASCADE"),
        nullable=False,
    )
    telegram_user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("telegram_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'in_progress'")
    )
    current_question_order: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )
    total_questions: Mapped[int] = mapped_column(Integer, nullable=False)
    correct_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    score: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False, server_default=text("0"))
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    quiz: Mapped[Quiz] = relationship(back_populates="attempts")
    user: Mapped[TelegramUser] = relationship(back_populates="quiz_attempts")
    responses: Mapped[list[QuizResponse]] = relationship(
        back_populates="attempt",
        cascade="all, delete-orphan",
    )


class QuizResponse(Base):
    """Submitted answer for a single question in a quiz attempt."""

    __tablename__ = "quiz_responses"
    __table_args__ = (
        UniqueConstraint("attempt_id", "question_id", name="uq_quiz_responses_attempt_question"),
        CheckConstraint(
            "selected_option_index >= 0 AND selected_option_index <= 3",
            name="selected_option_range",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    attempt_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("quiz_attempts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    question_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("questions.id", ondelete="CASCADE"),
        nullable=False,
    )
    selected_option_index: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    is_correct: Mapped[bool] = mapped_column(Boolean, nullable=False)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    answered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    attempt: Mapped[QuizAttempt] = relationship(back_populates="responses")
    question: Mapped[Question] = relationship(back_populates="responses")


from app.database.models.operations import TelegramUser  # noqa: E402, F401
