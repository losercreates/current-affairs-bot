"""Two-tier validation for daily MCQs: deterministic checks and blind-solve LLM audit."""

from __future__ import annotations

import hashlib
import json
import random
import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from app.database.models.ingestion import Article
from app.ingestion.url_utils import is_safe_http_hyperlink
from app.llm.client import OpenRouterClient
from app.llm.prompts.loader import load_prompt
from app.llm.schemas.quiz import (
    GeneratedQuestionDraft,
    QuestionVerificationItem,
    QuizVerificationBatchOutput,
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_POSITION_SENSITIVE_RE = re.compile(
    r"\b(?:both|all of the above|none of the above|neither|above statements|option\s*[a-d])\b",
    re.IGNORECASE,
)
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "over",
        "under",
        "are",
        "was",
        "were",
        "has",
        "have",
        "had",
        "been",
        "will",
        "which",
        "following",
        "statements",
        "statement",
        "about",
        "not",
        "only",
        "can",
        "may",
        "its",
        "their",
        "they",
        "more",
        "than",
        "also",
    }
)
_SHUFFLE_SAFE_TYPES = frozenset(
    {
        "single_correct",
        "multiple_statement",
        "correct_incorrect",
        "conceptual",
        "match_following",
    }
)


class QuestionValidationError(ValueError):
    """Raised when a generated question fails Tier-1 deterministic validation."""


@dataclass(frozen=True)
class PreparedQuestion:
    """Tier-1 validated question ready for blind-solve verification or persistence."""

    temp_id: str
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
    raw_evidence_for_verifier: list[dict[str, Any]]


@dataclass(frozen=True)
class VerificationOutcome:
    """Final Tier-2 audit outcome for a prepared question."""

    status: str  # "verified" | "rejected"
    notes: str


def _normalize_text(text: str) -> str:
    return " ".join(_TOKEN_RE.findall(text.lower()))


def _content_tokens(text: str) -> set[str]:
    return {
        tok for tok in _TOKEN_RE.findall(text.lower()) if len(tok) > 2 and tok not in _STOPWORDS
    }


def is_near_duplicate(
    candidate_text: str,
    existing_texts: list[str],
    *,
    threshold: float = 0.75,
) -> bool:
    """Return True if candidate question text strongly overlaps an existing question."""
    cand_tokens = _content_tokens(candidate_text)
    if not cand_tokens:
        return False
    for existing in existing_texts:
        ext_tokens = _content_tokens(existing)
        if not ext_tokens:
            continue
        union = cand_tokens | ext_tokens
        jaccard = len(cand_tokens & ext_tokens) / len(union)
        if jaccard >= threshold:
            return True
    return False


def _evidence_matches_text(span: str, source_text: str, *, min_overlap: float) -> bool:
    norm_span = _normalize_text(span)
    norm_source = _normalize_text(source_text)
    if not norm_span or not norm_source:
        return False
    if norm_span in norm_source:
        return True
    span_tokens = _content_tokens(span)
    if not span_tokens:
        return False
    source_tokens = _content_tokens(source_text)
    overlap = len(span_tokens & source_tokens) / len(span_tokens)
    return overlap >= min_overlap


def shuffle_options_safely(
    *,
    question_type: str,
    question_text: str,
    options: list[str],
    correct_option_index: int,
    distractor_explanations: dict[str, str],
) -> tuple[list[str], int, dict[str, str]]:
    """Deterministically shuffle options for eligible types to curb LLM position bias."""
    if question_type not in _SHUFFLE_SAFE_TYPES:
        return options, correct_option_index, distractor_explanations
    if any(_POSITION_SENSITIVE_RE.search(opt) for opt in options):
        return options, correct_option_index, distractor_explanations

    seed = int(hashlib.sha256(question_text.encode("utf-8")).hexdigest()[:16], 16)
    rng = random.Random(seed)  # noqa: S311 - non-cryptographic deterministic display shuffle
    perm = list(range(len(options)))
    rng.shuffle(perm)

    new_options = [options[old_idx] for old_idx in perm]
    old_to_new = {old_idx: new_idx for new_idx, old_idx in enumerate(perm)}
    new_correct = old_to_new[correct_option_index]
    new_distractors = {
        str(old_to_new[int(old_idx_str)]): reason
        for old_idx_str, reason in distractor_explanations.items()
        if int(old_idx_str) != correct_option_index and int(old_idx_str) in old_to_new
    }
    return new_options, new_correct, new_distractors


def validate_question_deterministic(
    draft: GeneratedQuestionDraft,
    *,
    temp_id: str,
    topic_id: int,
    articles_by_id: dict[int, Article],
    background_text: str = "",
    existing_question_texts: list[str] | None = None,
) -> PreparedQuestion:
    """Validate structure, options, source citations, grounding, and deduplication."""
    if not articles_by_id:
        raise QuestionValidationError("Topic has no linked source articles")

    cleaned_options = [opt.strip() for opt in draft.options]
    if len(cleaned_options) != 4 or any(not opt for opt in cleaned_options):
        raise QuestionValidationError("Question must have exactly 4 non-empty options")

    norm_opts = {_normalize_text(opt) for opt in cleaned_options}
    if len(norm_opts) != 4:
        raise QuestionValidationError("Question options contain duplicates")

    if not (0 <= draft.correct_option_index <= 3):
        raise QuestionValidationError(
            f"Invalid correct_option_index={draft.correct_option_index}; expected 0..3"
        )

    statements_json: list[str] | dict[str, Any] | None = None
    qtype = draft.question_type
    if qtype in ("multiple_statement", "correct_incorrect"):
        stmts = [s.strip() for s in draft.statements if s.strip()]
        if not (2 <= len(stmts) <= 5):
            raise QuestionValidationError(f"{qtype} requires 2..5 statements, got {len(stmts)}")
        statements_json = stmts
    elif qtype == "assertion_reasoning":
        stmts = [s.strip() for s in draft.statements if s.strip()]
        if len(stmts) != 2:
            raise QuestionValidationError(
                f"assertion_reasoning requires exactly 2 statements (A and R), got {len(stmts)}"
            )
        statements_json = stmts
    elif qtype == "match_following":
        left = [item.strip() for item in draft.match_left if item.strip()]
        right = [item.strip() for item in draft.match_right if item.strip()]
        if len(left) != len(right) or not (3 <= len(left) <= 5):
            raise QuestionValidationError(
                f"match_following requires equal match_left/match_right (3..5 items), "
                f"got {len(left)} vs {len(right)}"
            )
        statements_json = {"left": left, "right": right}

    if existing_question_texts and is_near_duplicate(draft.question_text, existing_question_texts):
        raise QuestionValidationError("Near-duplicate of an already accepted question")

    enriched_evidence: list[dict[str, Any]] = []
    verifier_evidence: list[dict[str, Any]] = []
    min_overlap = 0.45 if qtype == "conceptual" else 0.55

    for ev in draft.source_evidence:
        art = articles_by_id.get(ev.article_id)
        if art is None:
            raise QuestionValidationError(
                f"Cited unknown article_id={ev.article_id}; allowed={sorted(articles_by_id.keys())}"
            )
        haystack = art.extracted_content or ""
        if qtype == "conceptual" and background_text:
            haystack = f"{haystack}\n{background_text}"
        if not _evidence_matches_text(ev.text_span, haystack, min_overlap=min_overlap):
            raise QuestionValidationError(
                f"source_evidence text_span not grounded in article #{ev.article_id}"
            )
        safe_url = art.canonical_url if is_safe_http_hyperlink(art.canonical_url) else None
        enriched_evidence.append(
            {
                "article_id": art.id,
                "text_span": ev.text_span.strip(),
                "title": art.title,
                "url": safe_url,
            }
        )
        verifier_evidence.append(
            {
                "article_id": art.id,
                "text_span": ev.text_span.strip(),
            }
        )

    distractors: dict[str, str] = {}
    for item in draft.distractor_explanations:
        if item.option_index != draft.correct_option_index:
            distractors[str(item.option_index)] = item.reason.strip()

    options_final, correct_final, distractors_final = shuffle_options_safely(
        question_type=qtype,
        question_text=draft.question_text.strip(),
        options=cleaned_options,
        correct_option_index=draft.correct_option_index,
        distractor_explanations=distractors,
    )

    return PreparedQuestion(
        temp_id=temp_id,
        topic_id=topic_id,
        question_type=qtype,
        difficulty=draft.difficulty,
        question_text=draft.question_text.strip(),
        statements_json=statements_json,
        options_json=options_final,
        correct_option_index=correct_final,
        explanation=draft.explanation.strip(),
        distractor_explanations_json=distractors_final,
        source_evidence_json=enriched_evidence,
        raw_evidence_for_verifier=verifier_evidence,
    )


def _build_blind_question_payload(questions: list[PreparedQuestion]) -> list[dict[str, Any]]:
    """Strip `correct_option_index` and `explanation` so the verifier solves blind."""
    payload: list[dict[str, Any]] = []
    for q in questions:
        entry: dict[str, Any] = {
            "temp_id": q.temp_id,
            "question_type": q.question_type,
            "question_text": q.question_text,
            "options": q.options_json,
            "source_evidence": q.raw_evidence_for_verifier,
        }
        if q.statements_json is not None:
            entry["statements"] = q.statements_json
        payload.append(entry)
    return payload


def _reconcile_verdict(
    prepared: PreparedQuestion,
    item: QuestionVerificationItem | None,
) -> VerificationOutcome:
    if item is None:
        return VerificationOutcome(
            status="rejected",
            notes="Verifier omitted this question from its response",
        )
    if item.verdict != "verified":
        detail = "; ".join(item.issues) if item.issues else item.reasoning
        return VerificationOutcome(
            status="rejected",
            notes=f"verdict={item.verdict}: {detail[:300]}",
        )
    if not item.evidence_supported:
        return VerificationOutcome(
            status="rejected",
            notes=f"evidence_unsupported: {item.reasoning[:300]}",
        )
    if item.solved_option_index != prepared.correct_option_index:
        return VerificationOutcome(
            status="rejected",
            notes=(
                f"key_mismatch: generator={prepared.correct_option_index}, "
                f"verifier={item.solved_option_index}. {item.reasoning[:250]}"
            ),
        )
    return VerificationOutcome(
        status="verified",
        notes=f"blind_solve_match (confidence={item.confidence}): {item.reasoning[:250]}",
    )


class QuizAnswerVerifier:
    """Runs Tier-2 independent blind-solve verification on prepared MCQs."""

    def __init__(
        self,
        *,
        llm_client: OpenRouterClient | None = None,
        verify_enabled: bool = True,
        prompt_name: str = "answer_verification_v1",
    ) -> None:
        self._llm = llm_client
        self._verify_enabled = verify_enabled
        self._prompt = load_prompt(prompt_name)

    @property
    def enabled(self) -> bool:
        return self._verify_enabled and self._llm is not None

    async def verify_batch(
        self,
        questions: list[PreparedQuestion],
        *,
        source_articles_text: str,
        study_note_background: str,
        target_date: date,
    ) -> dict[str, VerificationOutcome]:
        """Audit a batch of prepared questions blind and return outcomes by `temp_id`."""
        if not questions:
            return {}
        if not self.enabled or self._llm is None:
            return {
                q.temp_id: VerificationOutcome(status="pending", notes="Tier-2 skipped")
                for q in questions
            }

        blind_payload = _build_blind_question_payload(questions)
        user_prompt = self._prompt.render_user(
            source_articles=source_articles_text,
            study_note_background=study_note_background,
            questions=json.dumps(blind_payload, ensure_ascii=False, indent=2),
        )
        result = await self._llm.generate_structured(
            task_type=self._prompt.task_type,
            prompt_version=self._prompt.version,
            system_prompt=self._prompt.system_prompt,
            user_prompt=user_prompt,
            response_model=QuizVerificationBatchOutput,
            target_date=target_date,
        )
        by_id = {item.temp_id: item for item in result.output.results}
        return {q.temp_id: _reconcile_verdict(q, by_id.get(q.temp_id)) for q in questions}
