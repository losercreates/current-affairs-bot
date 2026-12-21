"""Structured Pydantic schemas for classification, syllabus mapping, and consolidation."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from app.database.models.content import GSPaper


class ArticleClassificationOutput(BaseModel):
    """Structured LLM output for classifying a single current-affairs article."""

    model_config = ConfigDict(extra="forbid")

    primary_gs_paper: GSPaper
    secondary_gs_papers: list[GSPaper] = Field(default_factory=list, max_length=3)
    syllabus_codes: list[str] = Field(min_length=1, max_length=5)
    topic_title: str = Field(min_length=3, max_length=250)
    key_entities: list[str] = Field(default_factory=list, max_length=15)
    is_prelims_relevant: bool
    is_mains_relevant: bool
    relevance_score: float = Field(ge=0.0, le=1.0)
    summary: str = Field(min_length=10, max_length=2500)
    rationale: str = Field(min_length=5, max_length=2000)


class ConsolidatedTopicDraft(BaseModel):
    """Single consolidated UPSC study topic produced from 1+ articles."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=3, max_length=250)
    slug: str = Field(min_length=2, max_length=120)
    gs_paper: GSPaper
    syllabus_codes: list[str] = Field(min_length=1, max_length=6)
    summary: str = Field(min_length=10, max_length=3000)
    article_ids: list[int] = Field(min_length=1)
    primary_article_id: int


class TopicConsolidationOutput(BaseModel):
    """Structured LLM output grouping a day's classified articles into topics."""

    model_config = ConfigDict(extra="forbid")

    topics: list[ConsolidatedTopicDraft] = Field(min_length=1)
