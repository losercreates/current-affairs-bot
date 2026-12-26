"""Per-topic MCQ generator with Tier-1 validation, blind-solve audit, and targeted retry."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from app.database.models.content import StudyNote, Topic
from app.database.models.ingestion import Article
from app.llm.client import OpenRouterClient
from app.llm.prompts.loader import load_prompt
from app.llm.schemas.quiz import TopicQuizBatchOutput
from app.logging import get_logger
from app.quizzes.planner import QuestionSlot, TopicQuizPlan
from app.quizzes.validator import (
    PreparedQuestion,
    QuestionValidationError,
    QuizAnswerVerifier,
    validate_question_deterministic,
)

logger = get_logger(__name__)

_MAX_ARTICLE_CHARS = 6000


@dataclass(frozen=True)
class ValidatedQuestionBundle:
    """Question ready to be persisted into `questions`."""

    topic_id: int
    question_type: str
    difficulty: str
    question_text: str
    statements_json: list[str] | dict[str, Any] | None
    options_json: list[str]
    correct_option_index: int
    explanation: str
    distractor_explanations_json: dict[str, str]
    source_evidence_json: list[dict[str, Any]]
    verification_status: str
    verification_notes: str | None


@dataclass
class TopicQuizGenerationResult:
    """Outcome of generating and verifying MCQs for one topic."""

    accepted: list[ValidatedQuestionBundle] = field(default_factory=list)
    rejected_reasons: list[dict[str, str]] = field(default_factory=list)
    generated_count: int = 0
    retried_count: int = 0


def _format_source_articles(articles: list[Article]) -> str:
    blocks: list[str] = []
    for art in articles:
        content = (art.extracted_content or "").strip()
        if len(content) > _MAX_ARTICLE_CHARS:
            content = content[:_MAX_ARTICLE_CHARS] + "\n...[truncated]"
        pub = art.published_date_ist.isoformat() if art.published_date_ist else "unknown"
        blocks.append(
            f"[ARTICLE id={art.id} | date={pub}]\nTitle: {art.title}\nContent:\n{content}"
        )
    return "\n\n---\n\n".join(blocks)


def _format_study_note_background(study_note: StudyNote | None) -> str:
    if study_note is None:
        return "None available — rely strictly on <source_articles>."
    content = study_note.content_json or {}
    parts: list[str] = []
    bg_items = content.get("background_and_context") or []
    if isinstance(bg_items, list) and bg_items:
        parts.append("Background & Context:\n" + "\n".join(f"- {item}" for item in bg_items[:8]))
    facts = content.get("key_facts") or []
    if isinstance(facts, list) and facts:
        fact_lines = [
            f"- {f.get('label')}: {f.get('detail')}"
            for f in facts[:10]
            if isinstance(f, dict) and f.get("label") and f.get("detail")
        ]
        if fact_lines:
            parts.append("Key Facts & Terms:\n" + "\n".join(fact_lines))
    return "\n\n".join(parts) if parts else "None available — rely strictly on <source_articles>."


def _format_slots(slots: list[QuestionSlot]) -> str:
    payload = [
        {
            "slot_id": s.slot_id,
            "question_type": s.question_type,
            "difficulty": s.difficulty,
        }
        for s in slots
    ]
    return json.dumps(payload, indent=2)


class QuizGenerator:
    """Generates and validates MCQs topic-by-topic with 1 targeted retry on rejections."""

    def __init__(
        self,
        *,
        llm_client: OpenRouterClient,
        verifier: QuizAnswerVerifier,
        prompt_name: str = "mcq_generation_v1",
        max_retry_passes: int = 1,
    ) -> None:
        self._llm = llm_client
        self._verifier = verifier
        self._prompt = load_prompt(prompt_name)
        self._max_retry_passes = max_retry_passes

    @property
    def prompt_version(self) -> str:
        return self._prompt.version

    @property
    def verify_enabled(self) -> bool:
        return self._verifier.enabled

    async def _call_generator(
        self,
        *,
        topic: Topic,
        slots: list[QuestionSlot],
        allowed_ids: list[int],
        source_text: str,
        bg_text: str,
        target_date: date,
        feedback: str,
    ) -> TopicQuizBatchOutput:
        user_prompt = self._prompt.render_user(
            target_date=target_date.isoformat(),
            category=topic.category,
            topic_title=topic.title,
            assigned_slots=_format_slots(slots),
            allowed_article_ids=", ".join(str(i) for i in allowed_ids),
            source_articles=source_text,
            study_note_background=bg_text,
            rejection_feedback=feedback or "None (initial generation).",
        )
        result = await self._llm.generate_structured(
            task_type=self._prompt.task_type,
            prompt_version=self._prompt.version,
            system_prompt=self._prompt.system_prompt,
            user_prompt=user_prompt,
            response_model=TopicQuizBatchOutput,
            target_date=target_date,
        )
        return result.output

    async def generate_for_topic_plan(
        self,
        plan: TopicQuizPlan,
        *,
        study_note: StudyNote | None,
        target_date: date,
        global_question_texts: list[str],
    ) -> TopicQuizGenerationResult:
        """Generate, validate, verify, and (if needed) retry rejected slots for one topic."""
        topic = plan.topic
        articles = [link.article for link in topic.article_links]
        articles_by_id = {art.id: art for art in articles}
        allowed_ids = sorted(articles_by_id.keys())
        source_text = _format_source_articles(articles)
        bg_text = _format_study_note_background(study_note)

        outcome = TopicQuizGenerationResult()
        pending_slots = list(plan.slots)
        feedback_lines: list[str] = []

        for pass_idx in range(self._max_retry_passes + 1):
            if not pending_slots:
                break
            if pass_idx > 0:
                outcome.retried_count += len(pending_slots)

            batch = await self._call_generator(
                topic=topic,
                slots=pending_slots,
                allowed_ids=allowed_ids,
                source_text=source_text,
                bg_text=bg_text,
                target_date=target_date,
                feedback="\n".join(feedback_lines),
            )
            outcome.generated_count += len(batch.questions)

            drafts_by_slot: dict[str, Any] = {}
            for draft in batch.questions:
                if draft.slot_id not in drafts_by_slot:
                    drafts_by_slot[draft.slot_id] = draft

            prepared_items: list[tuple[QuestionSlot, PreparedQuestion]] = []
            next_retry_slots: list[QuestionSlot] = []
            next_feedback: list[str] = []
            local_texts = list(global_question_texts)

            for slot in pending_slots:
                draft = drafts_by_slot.get(slot.slot_id)
                if draft is None:
                    reason = f"Missing draft for slot {slot.slot_id} ({slot.question_type})"
                    next_retry_slots.append(slot)
                    next_feedback.append(f"- {slot.slot_id}: {reason}")
                    if pass_idx == self._max_retry_passes:
                        outcome.rejected_reasons.append(
                            {
                                "topic_id": str(topic.id),
                                "slot_id": slot.slot_id,
                                "stage": "tier1_missing",
                                "reason": reason,
                            }
                        )
                    continue

                # Force slot metadata consistency so type/difficulty quotas stay exact
                normalized_draft = draft.model_copy(
                    update={"question_type": slot.question_type, "difficulty": slot.difficulty}
                )
                try:
                    prepared = validate_question_deterministic(
                        normalized_draft,
                        temp_id=f"{slot.slot_id}_p{pass_idx}",
                        topic_id=topic.id,
                        articles_by_id=articles_by_id,
                        background_text=bg_text,
                        existing_question_texts=local_texts,
                    )
                    prepared_items.append((slot, prepared))
                    local_texts.append(prepared.question_text)
                except QuestionValidationError as exc:
                    reason = str(exc)
                    logger.warning(
                        "quiz_question_tier1_rejected",
                        topic_id=topic.id,
                        slot_id=slot.slot_id,
                        pass_idx=pass_idx,
                        reason=reason,
                    )
                    next_retry_slots.append(slot)
                    next_feedback.append(
                        f"- {slot.slot_id} ({slot.question_type}): failed validation ({reason}). "
                        f"Avoid reusing: {draft.question_text[:120]!r}"
                    )
                    if pass_idx == self._max_retry_passes:
                        outcome.rejected_reasons.append(
                            {
                                "topic_id": str(topic.id),
                                "slot_id": slot.slot_id,
                                "stage": "tier1",
                                "reason": reason,
                            }
                        )

            verdicts = await self._verifier.verify_batch(
                [prep for _, prep in prepared_items],
                source_articles_text=source_text,
                study_note_background=bg_text,
                target_date=target_date,
            )

            for slot, prep in prepared_items:
                verdict = verdicts[prep.temp_id]
                if verdict.status in ("verified", "pending"):
                    outcome.accepted.append(
                        ValidatedQuestionBundle(
                            topic_id=prep.topic_id,
                            question_type=prep.question_type,
                            difficulty=prep.difficulty,
                            question_text=prep.question_text,
                            statements_json=prep.statements_json,
                            options_json=prep.options_json,
                            correct_option_index=prep.correct_option_index,
                            explanation=prep.explanation,
                            distractor_explanations_json=prep.distractor_explanations_json,
                            source_evidence_json=prep.source_evidence_json,
                            verification_status=verdict.status,
                            verification_notes=verdict.notes,
                        )
                    )
                    global_question_texts.append(prep.question_text)
                else:
                    logger.warning(
                        "quiz_question_tier2_rejected",
                        topic_id=topic.id,
                        slot_id=slot.slot_id,
                        pass_idx=pass_idx,
                        notes=verdict.notes,
                    )
                    next_retry_slots.append(slot)
                    next_feedback.append(
                        f"- {slot.slot_id} ({slot.question_type}): failed blind-solve audit "
                        f"({verdict.notes}). Replace completely; "
                        f"avoid: {prep.question_text[:120]!r}"
                    )
                    if pass_idx == self._max_retry_passes:
                        outcome.rejected_reasons.append(
                            {
                                "topic_id": str(topic.id),
                                "slot_id": slot.slot_id,
                                "stage": "tier2",
                                "reason": verdict.notes,
                            }
                        )

            pending_slots = next_retry_slots
            feedback_lines = next_feedback

        return outcome
