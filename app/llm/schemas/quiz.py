"""Structured Pydantic schemas for daily MCQ generation and blind-solve verification."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

QuestionType = Literal[
    "single_correct",
    "multiple_statement",
    "correct_incorrect",
    "match_following",
    "assertion_reasoning",
    "conceptual",
]

Difficulty = Literal["easy", "medium", "hard"]

VerificationVerdict = Literal[
    "verified",
    "ambiguous",
    "multiple_correct",
    "unsupported",
    "wrong_key",
]


class SourceEvidenceDraft(BaseModel):
    """Exact source article reference and supporting snippet for a generated question."""

    model_config = ConfigDict(extra="forbid")

    article_id: int = Field(ge=1)
    text_span: str = Field(min_length=8, max_length=800)


class DistractorExplanation(BaseModel):
    """Reason why a specific non-correct option is wrong."""

    model_config = ConfigDict(extra="forbid")

    option_index: int = Field(ge=0, le=3)
    reason: str = Field(min_length=5, max_length=600)


class GeneratedQuestionDraft(BaseModel):
    """Strict-schema-safe MCQ draft returned by the generator LLM.

    Uses flat lists instead of `dict` or union types so OpenRouter strict `json_schema`
    mode works consistently across OpenAI, Gemini, and DeepSeek models.
    """

    model_config = ConfigDict(extra="forbid")

    slot_id: str = Field(min_length=1, max_length=64)
    question_type: QuestionType
    difficulty: Difficulty
    question_text: str = Field(min_length=15, max_length=1000)
    statements: list[str] = Field(default_factory=list, max_length=5)
    match_left: list[str] = Field(default_factory=list, max_length=5)
    match_right: list[str] = Field(default_factory=list, max_length=5)
    options: list[str] = Field(min_length=4, max_length=4)
    correct_option_index: int = Field(ge=0, le=3)
    explanation: str = Field(min_length=20, max_length=2000)
    distractor_explanations: list[DistractorExplanation] = Field(default_factory=list, max_length=4)
    source_evidence: list[SourceEvidenceDraft] = Field(min_length=1, max_length=4)


class TopicQuizBatchOutput(BaseModel):
    """Batch of MCQs generated for a single topic."""

    model_config = ConfigDict(extra="forbid")

    questions: list[GeneratedQuestionDraft] = Field(min_length=1, max_length=6)


class QuestionVerificationItem(BaseModel):
    """Independent blind-solve audit verdict for one question."""

    model_config = ConfigDict(extra="forbid")

    temp_id: str = Field(min_length=1, max_length=64)
    solved_option_index: int | None = Field(default=None, ge=0, le=3)
    verdict: VerificationVerdict
    evidence_supported: bool
    confidence: Literal["high", "medium", "low"]
    issues: list[str] = Field(default_factory=list, max_length=10)
    reasoning: str = Field(min_length=10, max_length=1200)


class QuizVerificationBatchOutput(BaseModel):
    """Batch of blind-solve verification results returned by the verifier LLM."""

    model_config = ConfigDict(extra="forbid")

    results: list[QuestionVerificationItem] = Field(min_length=1, max_length=10)
