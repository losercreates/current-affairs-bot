"""Operational ORM models: TelegramUser, Delivery, ProcessingJob, and LLMUsageLog."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin


class JobStage(StrEnum):
    """Pipeline execution stages."""

    DISCOVER = "discover"
    FETCH = "fetch"
    EXTRACT = "extract"
    DEDUPLICATE = "deduplicate"
    CLASSIFY = "classify"
    CONSOLIDATE = "consolidate"
    GENERATE_NOTES = "generate_notes"
    GENERATE_PDF = "generate_pdf"
    GENERATE_QUIZ = "generate_quiz"
    VERIFY_QUIZ = "verify_quiz"
    DELIVER_MORNING = "deliver_morning"
    DELIVER_EVENING = "deliver_evening"


class JobStatus(StrEnum):
    """Stage execution statuses."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


class TelegramUser(Base):
    """Single registered Telegram user authorized to interact with the bot."""

    __tablename__ = "telegram_users"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    telegram_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    first_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    quiz_attempts: Mapped[list[QuizAttempt]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )


class Delivery(TimestampMixin, Base):
    """Idempotent Telegram delivery record."""

    __tablename__ = "deliveries"
    __table_args__ = (
        CheckConstraint(
            "delivery_type IN ('morning_digest', 'evening_quiz', 'failure_alert')",
            name="delivery_type_valid",
        ),
        CheckConstraint(
            "status IN ('pending', 'sent', 'failed')",
            name="delivery_status_valid",
        ),
        Index(
            "uq_deliveries_scheduled_idempotent",
            "delivery_type",
            "target_date",
            "telegram_chat_id",
            unique=True,
            postgresql_where=text("delivery_type IN ('morning_digest', 'evening_quiz')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    delivery_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_date: Mapped[date] = mapped_column(Date, nullable=False)
    telegram_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'pending'")
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class ProcessingJob(TimestampMixin, Base):
    """Stage-level daily pipeline state for resumability and retry tracking."""

    __tablename__ = "processing_jobs"
    __table_args__ = (
        UniqueConstraint("target_date", "stage", name="uq_processing_jobs_date_stage"),
        CheckConstraint(
            "stage IN ('discover', 'fetch', 'extract', 'deduplicate', 'classify', "
            "'consolidate', 'generate_notes', 'generate_pdf', 'generate_quiz', "
            "'verify_quiz', 'deliver_morning', 'deliver_evening')",
            name="job_stage_valid",
        ),
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'skipped')",
            name="job_status_valid",
        ),
        Index("ix_processing_jobs_date_status", "target_date", "status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    target_date: Mapped[date] = mapped_column(Date, nullable=False)
    stage: Mapped[str] = mapped_column(String(48), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'pending'")
    )
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )


class LLMUsageLog(Base):
    """LLM token, cost, latency, and prompt-version telemetry."""

    __tablename__ = "llm_usage_logs"
    __table_args__ = (
        Index("ix_llm_usage_logs_created_at", "created_at"),
        Index("ix_llm_usage_logs_date_task", "target_date", "task_type"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    target_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    task_type: Mapped[str] = mapped_column(String(48), nullable=False)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    estimated_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6), nullable=False, server_default=text("0")
    )
    estimated_cost_inr: Mapped[Decimal | None] = mapped_column(Numeric(10, 4), nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    success: Mapped[bool] = mapped_column(Boolean, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


from app.database.models.quiz import QuizAttempt  # noqa: E402, F401
