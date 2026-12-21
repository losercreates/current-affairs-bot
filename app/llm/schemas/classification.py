"""Structured Pydantic schemas for classification, topic mapping, and consolidation."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from app.database.models.content import TopicCategory


class ArticleClassificationOutput(BaseModel):
    """Structured LLM output for classifying a single current-affairs article."""

    model_config = ConfigDict(extra="forbid")

    primary_category: TopicCategory
    secondary_categories: list[TopicCategory] = Field(default_factory=list, max_length=3)
    topic_codes: list[str] = Field(min_length=1, max_length=5)
    topic_title: str = Field(min_length=3, max_length=250)
    key_entities: list[str] = Field(default_factory=list, max_length=15)
    relevance_score: float = Field(ge=0.0, le=1.0)
    summary: str = Field(min_length=10, max_length=2500)
    rationale: str = Field(min_length=5, max_length=2000)


class ConsolidatedTopicDraft(BaseModel):
    """Single consolidated current-affairs topic produced from 1+ articles."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=3, max_length=250)
    slug: str = Field(min_length=2, max_length=120)
    category: TopicCategory
    topic_codes: list[str] = Field(min_length=1, max_length=6)
    summary: str = Field(min_length=10, max_length=3000)
    article_ids: list[int] = Field(min_length=1)
    primary_article_id: int


class TopicConsolidationOutput(BaseModel):
    """Structured LLM output grouping a day's classified articles into topics."""

    model_config = ConfigDict(extra="forbid")

    topics: list[ConsolidatedTopicDraft] = Field(min_length=1)
