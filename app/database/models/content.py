"""Content ORM models: Topic, ArticleTopic, StudyNote, and DailyDigest."""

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
    ForeignKey,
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


class TopicCategory(StrEnum):
    """Current-affairs and background knowledge category buckets."""

    INDIA_GOVERNANCE = "INDIA_GOVERNANCE"
    ECONOMY_MARKETS = "ECONOMY_MARKETS"
    WORLD_GEOPOLITICS = "WORLD_GEOPOLITICS"
    SCIENCE_TECH = "SCIENCE_TECH"
    ENVIRONMENT_ENERGY = "ENVIRONMENT_ENERGY"
    SOCIETY_CULTURE = "SOCIETY_CULTURE"
    GENERAL = "GENERAL"


class Topic(TimestampMixin, Base):
    """Consolidated current-affairs topic for a study date."""

    __tablename__ = "topics"
    __table_args__ = (
        UniqueConstraint("target_date", "slug", name="uq_topics_date_slug"),
        CheckConstraint(
            "category IN ('INDIA_GOVERNANCE', 'ECONOMY_MARKETS', 'WORLD_GEOPOLITICS', "
            "'SCIENCE_TECH', 'ENVIRONMENT_ENERGY', 'SOCIETY_CULTURE', 'GENERAL')",
            name="category_valid",
        ),
        CheckConstraint(
            "consolidation_status IN ('pending', 'consolidated', 'notes_generated', 'failed')",
            name="consolidation_status_valid",
        ),
        Index("ix_topics_date_category_order", "target_date", "category", "display_order"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    target_date: Mapped[date] = mapped_column(Date, nullable=False)
    slug: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    topic_tags: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    consolidation_status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'pending'")
    )
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))

    article_links: Mapped[list[ArticleTopic]] = relationship(
        back_populates="topic",
        cascade="all, delete-orphan",
    )
    study_notes: Mapped[list[StudyNote]] = relationship(
        back_populates="topic",
        cascade="all, delete-orphan",
    )


class ArticleTopic(Base):
    """Many-to-many provenance mapping between articles and topics."""

    __tablename__ = "article_topics"
    __table_args__ = (
        UniqueConstraint("article_id", "topic_id", name="uq_article_topics_pair"),
        CheckConstraint(
            "relevance_score IS NULL OR (relevance_score >= 0 AND relevance_score <= 1)",
            name="relevance_score_range",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    article_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("articles.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    topic_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("topics.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    relevance_score: Mapped[Decimal | None] = mapped_column(Numeric(5, 4), nullable=True)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    classification_meta: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    article: Mapped[Article] = relationship(back_populates="topic_links")
    topic: Mapped[Topic] = relationship(back_populates="article_links")


class StudyNote(Base):
    """Versioned structured study notes generated for a consolidated topic."""

    __tablename__ = "study_notes"
    __table_args__ = (
        UniqueConstraint("topic_id", "version", name="uq_study_notes_topic_version"),
        CheckConstraint(
            "validation_status IN ('pending', 'verified', 'flagged', 'failed')",
            name="validation_status_valid",
        ),
        Index(
            "uq_study_notes_current_topic",
            "topic_id",
            unique=True,
            postgresql_where=text("is_current IS TRUE"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    topic_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("topics.id", ondelete="CASCADE"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    content_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    validation_status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'pending'")
    )
    validation_report: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    model_used: Mapped[str] = mapped_column(String(128), nullable=False)
    source_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    topic: Mapped[Topic] = relationship(back_populates="study_notes")


class DailyDigest(TimestampMixin, Base):
    """Daily generated HTML and PDF study document metadata."""

    __tablename__ = "daily_digests"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'html_ready', 'pdf_ready', 'failed')",
            name="digest_status_valid",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    target_date: Mapped[date] = mapped_column(Date, nullable=False, unique=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'pending'")
    )
    html_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    pdf_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    article_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    topic_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    topic_index_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    pdf_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


from app.database.models.ingestion import Article  # noqa: E402, F401
