"""Structured Pydantic schemas for detailed briefing notes and factual verification."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class KeyFactItem(BaseModel):
    """Single scannable key fact, term, date, institution, or definition."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=2, max_length=120)
    detail: str = Field(min_length=3, max_length=500)


class ComparisonTable(BaseModel):
    """Structured table for timelines, comparisons, or key data points."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=2, max_length=200)
    headers: list[str] = Field(min_length=2, max_length=6)
    rows: list[list[str]] = Field(min_length=1, max_length=20)


class StudyNoteContentOutput(BaseModel):
    """9-section Current Affairs Brief structured output (excluding DB-rendered Sources)."""

    model_config = ConfigDict(extra="forbid")

    why_in_news: str = Field(min_length=20, max_length=2000)
    background_and_context: list[str] = Field(min_length=1, max_length=10)
    current_developments: list[str] = Field(min_length=1, max_length=12)
    tables: list[ComparisonTable] = Field(default_factory=list, max_length=3)
    significance_and_implications: list[str] = Field(min_length=1, max_length=10)
    challenges: list[str] = Field(min_length=1, max_length=8)
    way_forward: list[str] = Field(min_length=1, max_length=8)
    key_facts: list[KeyFactItem] = Field(min_length=2, max_length=15)
    source_article_ids: list[int] = Field(min_length=1)


class UnsupportedClaim(BaseModel):
    """Claim flagged during independent factual verification."""

    model_config = ConfigDict(extra="forbid")

    section: str = Field(min_length=2, max_length=80)
    claim: str = Field(min_length=5, max_length=500)
    severity: Literal["minor", "major"]
    reason: str = Field(min_length=5, max_length=500)


class NoteVerificationOutput(BaseModel):
    """Structured verdict from independent factual/source verification."""

    model_config = ConfigDict(extra="forbid")

    verdict: Literal["verified", "flagged", "failed"]
    unsupported_claims: list[UnsupportedClaim] = Field(default_factory=list, max_length=20)
    numeric_or_date_mismatches: list[str] = Field(default_factory=list, max_length=20)
    background_distinguished: bool
    summary: str = Field(min_length=10, max_length=1200)
