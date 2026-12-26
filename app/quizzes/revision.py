"""Read-only quiz score summaries, incorrect-answer review, and attempt history."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models.quiz import QuizAttempt
from app.database.repositories.quiz_repo import QuizAttemptRepository
from app.quizzes.evaluator import OPTION_LABELS, compute_score


@dataclass(frozen=True)
class AttemptSummary:
    """Detailed summary of a single quiz attempt."""

    attempt_id: int
    target_date: date
    attempt_number: int
    status: str
    correct_count: int
    answered_count: int
    total_questions: int
    score: Decimal
    percentage: float
    started_at: datetime
    completed_at: datetime | None
    accuracy_by_type: dict[str, str]
    accuracy_by_difficulty: dict[str, str]


@dataclass(frozen=True)
class IncorrectReviewItem:
    """Structured review payload for an incorrectly answered question."""

    target_date: date
    attempt_number: int
    question_order: int
    question_type: str
    difficulty: str
    question_text: str
    statements_json: list[str] | dict[str, Any] | None
    options_json: list[str]
    selected_option_index: int
    selected_option_label: str
    correct_option_index: int
    correct_option_label: str
    explanation: str
    distractor_explanation: str | None
    source_evidence: list[dict[str, Any]]


def _format_accuracy_map(buckets: dict[str, list[bool]]) -> dict[str, str]:
    summary: dict[str, str] = {}
    for key in sorted(buckets.keys()):
        hits = sum(1 for ok in buckets[key] if ok)
        total = len(buckets[key])
        summary[key] = f"{hits}/{total}"
    return summary


class RevisionService:
    """Queries persisted quiz performance and explanations without LLM calls."""

    def __init__(self, session: AsyncSession) -> None:
        self._attempt_repo = QuizAttemptRepository(session)

    async def get_attempt_summary(
        self,
        *,
        user_id: int,
        attempt_id: int | None = None,
        target_date: date | None = None,
        completed_only: bool = False,
    ) -> AttemptSummary | None:
        """Return a breakdown summary for the requested or latest attempt."""
        if attempt_id is not None:
            attempt = await self._attempt_repo.get_by_id(attempt_id, include_details=True)
            if attempt is not None and attempt.telegram_user_id != user_id:
                return None
        else:
            attempt = await self._attempt_repo.get_latest_for_user(
                user_id,
                target_date=target_date,
                completed_only=completed_only,
            )

        if attempt is None:
            return None

        by_type: dict[str, list[bool]] = defaultdict(list)
        by_diff: dict[str, list[bool]] = defaultdict(list)
        for resp in attempt.responses:
            by_type[resp.question.question_type].append(resp.is_correct)
            by_diff[resp.question.difficulty].append(resp.is_correct)

        score, pct = compute_score(attempt.correct_count, attempt.total_questions)
        return AttemptSummary(
            attempt_id=attempt.id,
            target_date=attempt.quiz.target_date,
            attempt_number=attempt.attempt_number,
            status=attempt.status,
            correct_count=attempt.correct_count,
            answered_count=len(attempt.responses),
            total_questions=attempt.total_questions,
            score=score,
            percentage=pct,
            started_at=attempt.started_at,
            completed_at=attempt.completed_at,
            accuracy_by_type=_format_accuracy_map(by_type),
            accuracy_by_difficulty=_format_accuracy_map(by_diff),
        )

    async def get_incorrect_review(
        self,
        *,
        user_id: int,
        attempt_id: int | None = None,
        target_date: date | None = None,
        limit: int = 30,
    ) -> list[IncorrectReviewItem]:
        """Return review items for incorrect responses."""
        rows = await self._attempt_repo.list_incorrect_responses(
            user_id,
            attempt_id=attempt_id,
            target_date=target_date,
            limit=limit,
        )
        items: list[IncorrectReviewItem] = []
        for resp in rows:
            q = resp.question
            sel_label = OPTION_LABELS[resp.selected_option_index]
            cor_label = OPTION_LABELS[q.correct_option_index]
            items.append(
                IncorrectReviewItem(
                    target_date=resp.attempt.quiz.target_date,
                    attempt_number=resp.attempt.attempt_number,
                    question_order=q.question_order,
                    question_type=q.question_type,
                    difficulty=q.difficulty,
                    question_text=q.question_text,
                    statements_json=q.statements_json,
                    options_json=q.options_json,
                    selected_option_index=resp.selected_option_index,
                    selected_option_label=sel_label,
                    correct_option_index=q.correct_option_index,
                    correct_option_label=cor_label,
                    explanation=q.explanation,
                    distractor_explanation=(q.distractor_explanations_json or {}).get(
                        str(resp.selected_option_index)
                    ),
                    source_evidence=list(q.source_evidence_json or []),
                )
            )
        return items

    async def list_history(self, *, user_id: int, limit: int = 20) -> list[QuizAttempt]:
        """Return recent quiz attempts across dates."""
        return await self._attempt_repo.list_history_for_user(user_id, limit=limit)
