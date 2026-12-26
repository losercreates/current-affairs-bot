"""Pure scoring utilities and DB-backed quiz session engine (shared by CLI & Telegram)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models.quiz import Question, QuizAttempt, QuizResponse
from app.database.repositories.quiz_repo import QuizAttemptRepository, QuizRepository

OPTION_LABELS = ("A", "B", "C", "D")


def evaluate_response(question: Question, selected_option_index: int) -> bool:
    """Return True if the selected option index matches the verified answer key."""
    if not (0 <= selected_option_index <= 3):
        raise ValueError(f"selected_option_index must be 0..3, got {selected_option_index}")
    return selected_option_index == question.correct_option_index


def compute_score(correct_count: int, total_questions: int) -> tuple[Decimal, float]:
    """Compute `+1 / 0` raw score (Decimal) and accuracy percentage."""
    raw_score = Decimal(correct_count).quantize(Decimal("0.01"))
    percentage = round((correct_count / total_questions) * 100.0, 1) if total_questions > 0 else 0.0
    return raw_score, percentage


def format_question_prompt(question: Question, *, number: int, total: int) -> str:
    """Render a question and its 4 choices as plain text without revealing the answer key."""
    lines: list[str] = [
        f"Question {number}/{total}  [{question.question_type} | {question.difficulty}]",
        question.question_text,
    ]
    stmts = question.statements_json
    if isinstance(stmts, list) and stmts:
        lines.append("")
        lines.extend(str(item) for item in stmts)
    elif isinstance(stmts, dict):
        left = stmts.get("left") or []
        right = stmts.get("right") or []
        if left or right:
            lines.append("")
            lines.append("List I:")
            lines.extend(f"  {item}" for item in left)
            lines.append("List II:")
            lines.extend(f"  {item}" for item in right)

    lines.append("")
    for idx, opt in enumerate(question.options_json):
        label = OPTION_LABELS[idx] if idx < len(OPTION_LABELS) else str(idx + 1)
        lines.append(f"  {label}) {opt}")
    return "\n".join(lines)


@dataclass(frozen=True)
class SubmitAnswerResult:
    """Feedback returned immediately after recording an answer."""

    response: QuizResponse
    was_duplicate: bool
    is_correct: bool
    correct_option_index: int
    correct_option_text: str
    explanation: str
    distractor_explanation: str | None
    attempt_completed: bool
    score: Decimal
    percentage: float
    correct_count: int
    total_questions: int


class QuizSessionService:
    """Database-backed quiz attempt & response manager (zero LLM calls)."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._quiz_repo = QuizRepository(session)
        self._attempt_repo = QuizAttemptRepository(session)

    async def start_or_resume_attempt(
        self,
        *,
        target_date: date,
        user_id: int,
        force_new: bool = False,
    ) -> tuple[QuizAttempt, bool]:
        """Resume an active attempt or start a new one for `target_date`.

        Returns `(attempt, was_resumed)`. Never invokes any LLM.
        """
        quiz = await self._quiz_repo.get_by_date(target_date)
        if quiz is None:
            raise ValueError(f"No quiz found for {target_date.isoformat()}")
        if quiz.status not in ("ready", "verified"):
            raise ValueError(
                f"Quiz for {target_date.isoformat()} is not ready to take (status={quiz.status!r})"
            )

        questions = await self._quiz_repo.list_questions_for_quiz(quiz.id, verified_only=True)
        if not questions:
            raise ValueError(f"Quiz for {target_date.isoformat()} has no verified questions")

        if not force_new:
            in_progress = await self._attempt_repo.get_in_progress(quiz.id, user_id)
            if in_progress is not None:
                return in_progress, True

        attempt = await self._attempt_repo.create_attempt(
            quiz_id=quiz.id,
            user_id=user_id,
            total_questions=len(questions),
        )
        await self._session.commit()
        return attempt, False

    async def get_next_question(self, attempt: QuizAttempt) -> tuple[Question | None, int, int]:
        """Return `(next_unanswered_question, position_1_indexed, total_questions)`."""
        questions = await self._quiz_repo.list_questions_for_quiz(
            attempt.quiz_id, verified_only=True
        )
        responses = await self._attempt_repo.list_responses_for_attempt(attempt.id)
        answered_ids = {r.question_id for r in responses}
        for pos, question in enumerate(questions, start=1):
            if question.id not in answered_ids:
                return question, pos, len(questions)
        return None, len(questions), len(questions)

    async def submit_answer(
        self,
        *,
        attempt_id: int,
        question_id: int,
        selected_option_index: int,
        telegram_message_id: int | None = None,
    ) -> SubmitAnswerResult:
        """Persist an answer idempotently and recalculate attempt score & completion."""
        if not (0 <= selected_option_index <= 3):
            raise ValueError(f"selected_option_index must be 0..3, got {selected_option_index}")

        attempt = await self._attempt_repo.get_by_id(attempt_id)
        if attempt is None:
            raise ValueError(f"Quiz attempt {attempt_id} not found")

        question = await self._quiz_repo.get_question_by_id(question_id)
        if question is None or question.quiz_id != attempt.quiz_id:
            raise ValueError(f"Question {question_id} does not belong to attempt {attempt_id}")
        if question.verification_status != "verified":
            raise ValueError(f"Question {question_id} is not verified")

        existing = await self._attempt_repo.get_response(attempt.id, question.id)
        if existing is None and attempt.status != "in_progress":
            raise ValueError(f"Attempt {attempt_id} is no longer in progress ({attempt.status})")

        is_correct = evaluate_response(question, selected_option_index)
        response, created = await self._attempt_repo.record_response(
            attempt=attempt,
            question=question,
            selected_option_index=selected_option_index,
            is_correct=is_correct,
            telegram_message_id=telegram_message_id,
        )

        ordered_questions = await self._quiz_repo.list_questions_for_quiz(
            attempt.quiz_id, verified_only=True
        )
        all_responses = await self._attempt_repo.list_responses_for_attempt(attempt.id)
        correct_count = sum(1 for r in all_responses if r.is_correct)
        answered_ids = {r.question_id for r in all_responses}
        score, pct = compute_score(correct_count, len(ordered_questions))

        await self._attempt_repo.recalculate_attempt_state(
            attempt,
            ordered_questions=ordered_questions,
            score=score,
            correct_count=correct_count,
            answered_ids=answered_ids,
        )
        await self._session.commit()

        chosen_idx = response.selected_option_index
        distractor_note = (
            None
            if response.is_correct
            else (question.distractor_explanations_json or {}).get(str(chosen_idx))
        )
        return SubmitAnswerResult(
            response=response,
            was_duplicate=not created,
            is_correct=response.is_correct,
            correct_option_index=question.correct_option_index,
            correct_option_text=question.options_json[question.correct_option_index],
            explanation=question.explanation,
            distractor_explanation=distractor_note,
            attempt_completed=(attempt.status == "completed"),
            score=score,
            percentage=pct,
            correct_count=correct_count,
            total_questions=len(ordered_questions),
        )

    async def abandon_attempt(self, attempt_id: int) -> QuizAttempt:
        """Mark an in-progress attempt as abandoned so a fresh attempt can start."""
        attempt = await self._attempt_repo.get_by_id(attempt_id)
        if attempt is None:
            raise ValueError(f"Quiz attempt {attempt_id} not found")
        if attempt.status == "in_progress":
            attempt.status = "abandoned"
            await self._session.commit()
        return attempt
