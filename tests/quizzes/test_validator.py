"""Unit tests for Tier-1 deterministic MCQ checks and Tier-2 blind-solve verifier."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
from app.config import Settings
from app.database.models.ingestion import Article, ExtractionStatus
from app.llm.client import OpenRouterClient
from app.llm.model_router import ModelRouter
from app.llm.schemas.quiz import GeneratedQuestionDraft
from app.quizzes.validator import (
    QuestionValidationError,
    QuizAnswerVerifier,
    is_near_duplicate,
    shuffle_options_safely,
    validate_question_deterministic,
)
from pydantic import SecretStr


def _article(
    article_id: int = 10,
    *,
    url: str = "https://www.insightsonindia.com/2026/12/21/post/#a1",
    content: str = (
        "Ethiopia approved constitutional amendments abolishing the office of Prime Minister "
        "and establishing an Executive Presidency taking effect in April 2027."
    ),
) -> Article:
    return Article(
        id=article_id,
        source_id=1,
        title="Ethiopia Constitutional Reform",
        url=url,
        canonical_url=url,
        published_date_ist=date(2026, 12, 21),
        fetched_at=datetime.now(UTC),
        extracted_content=content,
        content_hash="h1",
        normalized_hash="n1",
        extraction_status=ExtractionStatus.EXTRACTED.value,
    )


def _draft(**overrides: object) -> GeneratedQuestionDraft:
    base: dict[str, object] = {
        "slot_id": "t1_s1",
        "question_type": "single_correct",
        "difficulty": "medium",
        "question_text": (
            "Which change did Ethiopia approve in its constitutional amendments taking effect "
            "in April 2027?"
        ),
        "statements": [],
        "match_left": [],
        "match_right": [],
        "options": [
            "Established an Executive Presidency",
            "Dissolved its federal regions",
            "Adopted a parliamentary monarchy",
            "Replaced its judiciary with a council",
        ],
        "correct_option_index": 0,
        "explanation": (
            "The amendment abolishes the Prime Minister post and establishes an Executive "
            "Presidency effective April 2027."
        ),
        "distractor_explanations": [
            {"option_index": 1, "reason": "Federal regions were not dissolved."},
            {"option_index": 2, "reason": "No monarchy was introduced."},
            {"option_index": 3, "reason": "The judiciary was not replaced."},
        ],
        "source_evidence": [
            {
                "article_id": 10,
                "text_span": (
                    "abolishing the office of Prime Minister and establishing an "
                    "Executive Presidency"
                ),
            }
        ],
    }
    base.update(overrides)
    return GeneratedQuestionDraft.model_validate(base)


def test_deterministic_validator_enriches_evidence_and_strips_unsafe_urls() -> None:
    art = _article(url="javascript:alert(1)")
    prepared = validate_question_deterministic(
        _draft(),
        temp_id="q1",
        topic_id=1,
        articles_by_id={10: art},
    )
    assert prepared.source_evidence_json[0]["title"] == "Ethiopia Constitutional Reform"
    assert prepared.source_evidence_json[0]["url"] is None
    assert prepared.options_json[prepared.correct_option_index] == (
        "Established an Executive Presidency"
    )
    # Correct option must never be listed as a distractor
    assert str(prepared.correct_option_index) not in prepared.distractor_explanations_json


def test_deterministic_validator_rejects_bad_inputs() -> None:
    art = _article()
    with pytest.raises(QuestionValidationError, match="duplicates"):
        validate_question_deterministic(
            _draft(options=["Same", "same", "C", "D"]),
            temp_id="q1",
            topic_id=1,
            articles_by_id={10: art},
        )
    with pytest.raises(QuestionValidationError, match="unknown article_id"):
        validate_question_deterministic(
            _draft(source_evidence=[{"article_id": 999, "text_span": "some unlinked snippet"}]),
            temp_id="q1",
            topic_id=1,
            articles_by_id={10: art},
        )
    with pytest.raises(QuestionValidationError, match="not grounded"):
        validate_question_deterministic(
            _draft(
                source_evidence=[
                    {
                        "article_id": 10,
                        "text_span": "completely fabricated claim about lunar mining colonies",
                    }
                ]
            ),
            temp_id="q1",
            topic_id=1,
            articles_by_id={10: art},
        )
    with pytest.raises(QuestionValidationError, match="exactly 2 statements"):
        validate_question_deterministic(
            _draft(question_type="assertion_reasoning", statements=["Only one statement"]),
            temp_id="q1",
            topic_id=1,
            articles_by_id={10: art},
        )
    with pytest.raises(QuestionValidationError, match="match_left/match_right"):
        validate_question_deterministic(
            _draft(
                question_type="match_following",
                match_left=["A. One", "B. Two", "C. Three"],
                match_right=["1. X", "2. Y"],
            ),
            temp_id="q1",
            topic_id=1,
            articles_by_id={10: art},
        )


def test_safe_shuffle_preserves_positional_options_and_remaps_safe_ones() -> None:
    opts_pos = ["1 only", "1 and 2 only", "2 and 3 only", "All of the above"]
    out_opts, out_idx, _ = shuffle_options_safely(
        question_type="single_correct",
        question_text="Test",
        options=opts_pos,
        correct_option_index=1,
        distractor_explanations={"0": "wrong"},
    )
    assert out_opts == opts_pos
    assert out_idx == 1

    opts_safe = ["Alpha", "Beta", "Gamma", "Delta"]
    s_opts, s_idx, s_dist = shuffle_options_safely(
        question_type="single_correct",
        question_text="Deterministic seed question text?",
        options=opts_safe,
        correct_option_index=0,
        distractor_explanations={"1": "not Beta", "2": "not Gamma", "3": "not Delta"},
    )
    assert s_opts[s_idx] == "Alpha"
    assert str(s_idx) not in s_dist
    assert len(s_dist) == 3


def test_near_duplicate_detection() -> None:
    existing = ["Which change did Ethiopia approve in its constitutional amendments in April 2027?"]
    assert is_near_duplicate(
        "Which change did Ethiopia approve in its constitutional amendment for April 2027?",
        existing,
    )
    assert not is_near_duplicate(
        "How does the Semicon 2.0 initiative support domestic chip design startups?",
        existing,
    )


async def test_blind_solve_verifier_hides_answer_key_and_rejects_mismatches() -> None:
    art = _article()
    q_ok = validate_question_deterministic(
        _draft(), temp_id="q_ok", topic_id=1, articles_by_id={10: art}
    )
    q_mismatch = validate_question_deterministic(
        _draft(question_text="Second distinct question about Ethiopia executive reforms?"),
        temp_id="q_bad",
        topic_id=1,
        articles_by_id={10: art},
    )
    captured_requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        captured_requests.append(user_msg)
        payload = {
            "results": [
                {
                    "temp_id": "q_ok",
                    "solved_option_index": q_ok.correct_option_index,
                    "verdict": "verified",
                    "evidence_supported": True,
                    "confidence": "high",
                    "issues": [],
                    "reasoning": "Matches the amendment excerpt directly.",
                },
                {
                    "temp_id": "q_bad",
                    "solved_option_index": (q_mismatch.correct_option_index + 1) % 4,
                    "verdict": "verified",
                    "evidence_supported": True,
                    "confidence": "high",
                    "issues": [],
                    "reasoning": "Solved to a different option.",
                },
            ]
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(payload)}}],
                "usage": {"prompt_tokens": 400, "completion_tokens": 180},
            },
        )

    settings = Settings(
        _env_file=None,
        openrouter_api_key=SecretStr("sk-or-test"),
        models_config_path=Path("config/models.yaml"),
    )
    client = OpenRouterClient(
        settings=settings,
        router=ModelRouter.from_settings(settings),
        transport=httpx.MockTransport(handler),
    )
    verifier = QuizAnswerVerifier(llm_client=client, verify_enabled=True)
    outcomes = await verifier.verify_batch(
        [q_ok, q_mismatch],
        source_articles_text=art.extracted_content or "",
        study_note_background="",
        target_date=date(2026, 12, 21),
    )

    assert len(captured_requests) == 1
    assert "correct_option_index" not in captured_requests[0]
    assert '"explanation"' not in captured_requests[0]
    assert outcomes["q_ok"].status == "verified"
    assert outcomes["q_bad"].status == "rejected"
    assert "key_mismatch" in outcomes["q_bad"].notes
