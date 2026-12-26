"""End-to-end Phase 4 pipeline: quiz planning, generation, verification, and persistence."""

from __future__ import annotations

from collections import Counter
from datetime import date

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models.operations import JobStage, JobStatus
from app.database.repositories.documents_repo import StudyNoteRepository
from app.database.repositories.processing_repo import TopicRepository
from app.database.repositories.quiz_repo import QuestionWriteSpec, QuizRepository
from app.database.repositories.system_repo import ProcessingJobRepository
from app.logging import get_logger
from app.quizzes.generator import QuizGenerator, ValidatedQuestionBundle
from app.quizzes.planner import plan_daily_quiz

logger = get_logger(__name__)


class QuizOverwriteBlockedError(RuntimeError):
    """Raised when `--force` targets a quiz that already has recorded user attempts."""


class QuizRunResult(BaseModel):
    """Summary metrics for a Phase 4 quiz generation & verification run."""

    target_date: date
    topics_found: int = 0
    planned_count: int = 0
    generated_count: int = 0
    verified_count: int = 0
    pending_count: int = 0
    rejected_count: int = 0
    retried_count: int = 0
    quiz_status: str = "pending"
    quiz_id: int | None = None
    reused_cache: bool = False
    type_breakdown: dict[str, int] = Field(default_factory=dict)
    difficulty_breakdown: dict[str, int] = Field(default_factory=dict)
    error_message: str | None = None


def _summarize_questions(
    questions: list[ValidatedQuestionBundle],
) -> tuple[dict[str, int], dict[str, int]]:
    types = dict(sorted(Counter(q.question_type for q in questions).items()))
    diffs = dict(sorted(Counter(q.difficulty for q in questions).items()))
    return types, diffs


class QuizPipeline:
    """Orchestrates `generate_quiz` and `verify_quiz` pipeline stages."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        generator: QuizGenerator,
        default_target_count: int = 18,
        min_questions: int = 12,
    ) -> None:
        self._session = session
        self._generator = generator
        self._default_target_count = default_target_count
        self._min_questions = min_questions
        self._topic_repo = TopicRepository(session)
        self._note_repo = StudyNoteRepository(session)
        self._quiz_repo = QuizRepository(session)
        self._job_repo = ProcessingJobRepository(session)

    async def _mark_stage(
        self,
        target_date: date,
        stage: JobStage,
        status: JobStatus,
        *,
        error_message: str | None = None,
        metadata: dict[str, object] | None = None,
    ) -> None:
        job, _ = await self._job_repo.get_or_create_stage(target_date, stage)
        if metadata is not None:
            job.metadata_json = metadata
        await self._job_repo.mark_status(job, status, error_message=error_message)

    async def run(
        self,
        *,
        target_date: date,
        target_count: int | None = None,
        force: bool = False,
        discard_attempts: bool = False,
    ) -> QuizRunResult:
        """Plan, generate, verify, and persist the daily quiz for `target_date`."""
        existing = await self._quiz_repo.get_by_date(target_date, include_questions=True)
        if (
            existing is not None
            and not force
            and existing.status in ("ready", "verified")
            and existing.question_count > 0
        ):
            types = dict(sorted(Counter(q.question_type for q in existing.questions).items()))
            diffs = dict(sorted(Counter(q.difficulty for q in existing.questions).items()))
            verified_n = sum(1 for q in existing.questions if q.verification_status == "verified")
            pending_n = sum(1 for q in existing.questions if q.verification_status == "pending")
            return QuizRunResult(
                target_date=target_date,
                planned_count=existing.question_count,
                verified_count=verified_n,
                pending_count=pending_n,
                quiz_status=existing.status,
                quiz_id=existing.id,
                reused_cache=True,
                type_breakdown=types,
                difficulty_breakdown=diffs,
                error_message=existing.error_message,
            )

        if (
            existing is not None
            and force
            and not discard_attempts
            and await self._quiz_repo.has_attempts(existing.id)
        ):
            raise QuizOverwriteBlockedError(
                f"Quiz for {target_date.isoformat()} already has recorded attempts. "
                "Re-run with --discard-attempts if you intentionally want to replace it."
            )

        topics = await self._topic_repo.list_by_date(target_date)
        result = QuizRunResult(target_date=target_date, topics_found=len(topics))
        if not topics:
            result.error_message = f"No consolidated topics found for {target_date.isoformat()}"
            return result

        effective_count = target_count if target_count is not None else self._default_target_count
        plans = plan_daily_quiz(topics, target_count=effective_count)
        result.planned_count = sum(len(p.slots) for p in plans)
        notes_by_topic = await self._note_repo.list_current_for_date(target_date)

        await self._mark_stage(target_date, JobStage.GENERATE_QUIZ, JobStatus.RUNNING)
        if self._generator.verify_enabled:
            await self._mark_stage(target_date, JobStage.VERIFY_QUIZ, JobStatus.RUNNING)

        accepted_all: list[ValidatedQuestionBundle] = []
        rejected_all: list[dict[str, str]] = []
        global_question_texts: list[str] = []

        try:
            for plan in plans:
                topic_res = await self._generator.generate_for_topic_plan(
                    plan,
                    study_note=notes_by_topic.get(plan.topic.id),
                    target_date=target_date,
                    global_question_texts=global_question_texts,
                )
                accepted_all.extend(topic_res.accepted)
                rejected_all.extend(topic_res.rejected_reasons)
                result.generated_count += topic_res.generated_count
                result.retried_count += topic_res.retried_count
        except Exception as exc:
            err = str(exc)[:500]
            await self._mark_stage(
                target_date, JobStage.GENERATE_QUIZ, JobStatus.FAILED, error_message=err
            )
            if self._generator.verify_enabled:
                await self._mark_stage(
                    target_date, JobStage.VERIFY_QUIZ, JobStatus.FAILED, error_message=err
                )
            await self._session.commit()
            raise

        result.rejected_count = len(rejected_all)
        result.verified_count = sum(1 for q in accepted_all if q.verification_status == "verified")
        result.pending_count = sum(1 for q in accepted_all if q.verification_status == "pending")
        result.type_breakdown, result.difficulty_breakdown = _summarize_questions(accepted_all)

        if not accepted_all:
            status = "failed"
            error_msg: str | None = "No valid quiz questions survived verification"
        elif not self._generator.verify_enabled:
            status = "generated"
            error_msg = None
        elif result.verified_count < self._min_questions:
            status = "verified"
            error_msg = (
                f"Only {result.verified_count} verified questions "
                f"(below min threshold {self._min_questions})"
            )
        else:
            status = "ready"
            error_msg = None

        specs = [
            QuestionWriteSpec(
                topic_id=q.topic_id,
                question_order=idx,
                question_type=q.question_type,
                difficulty=q.difficulty,
                question_text=q.question_text,
                statements_json=q.statements_json,
                options_json=q.options_json,
                correct_option_index=q.correct_option_index,
                explanation=q.explanation,
                distractor_explanations_json=q.distractor_explanations_json,
                source_evidence_json=q.source_evidence_json,
                verification_status=q.verification_status,
                verification_notes=q.verification_notes,
            )
            for idx, q in enumerate(accepted_all, start=1)
        ]

        quiz = await self._quiz_repo.replace_quiz_for_date(
            target_date=target_date,
            title=f"Current Affairs Quiz — {target_date.strftime('%d %B %Y')}",
            status=status,
            prompt_version=self._generator.prompt_version,
            error_message=error_msg,
            question_specs=specs,
            discard_attempts=discard_attempts,
        )

        await self._mark_stage(
            target_date,
            JobStage.GENERATE_QUIZ,
            JobStatus.COMPLETED if accepted_all else JobStatus.FAILED,
            error_message=error_msg if not accepted_all else None,
            metadata={
                "planned_count": result.planned_count,
                "generated_count": result.generated_count,
                "retried_count": result.retried_count,
                "saved_count": len(specs),
            },
        )
        if self._generator.verify_enabled:
            await self._mark_stage(
                target_date,
                JobStage.VERIFY_QUIZ,
                JobStatus.COMPLETED if result.verified_count > 0 else JobStatus.FAILED,
                error_message=error_msg,
                metadata={
                    "verified_count": result.verified_count,
                    "rejected_count": result.rejected_count,
                    "rejections": rejected_all[:25],
                },
            )
        else:
            await self._mark_stage(
                target_date,
                JobStage.VERIFY_QUIZ,
                JobStatus.SKIPPED,
                metadata={"reason": "verify_disabled"},
            )

        await self._session.commit()

        result.quiz_id = quiz.id
        result.quiz_status = quiz.status
        result.error_message = error_msg
        logger.info("quiz_pipeline_finished", **result.model_dump(mode="json"))
        return result
