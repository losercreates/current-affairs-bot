"""Unit tests for pure scoring helpers and question prompt formatting."""

from __future__ import annotations

from decimal import Decimal

import pytest
from app.database.models.quiz import Question
from app.quizzes.evaluator import compute_score, evaluate_response, format_question_prompt


def test_evaluate_response_and_compute_score() -> None:
    q = Question(
        id=1,
        quiz_id=1,
        question_order=1,
        question_type="single_correct",
        difficulty="easy",
        question_text="Sample question?",
        statements_json=None,
        options_json=["A", "B", "C", "D"],
        correct_option_index=2,
        explanation="C is right.",
        distractor_explanations_json={},
        source_evidence_json=[],
        verification_status="verified",
    )
    assert evaluate_response(q, 2) is True
    assert evaluate_response(q, 1) is False
    with pytest.raises(ValueError, match="0..3"):
        evaluate_response(q, 4)

    score, pct = compute_score(14, 18)
    assert score == Decimal("14.00")
    assert pct == 77.8
    assert compute_score(0, 0) == (Decimal("0.00"), 0.0)


def test_format_question_prompt_renders_types_without_leaking_answer() -> None:
    q_match = Question(
        id=2,
        quiz_id=1,
        question_order=2,
        question_type="match_following",
        difficulty="medium",
        question_text="Match the following pairs:",
        statements_json={
            "left": ["A. Item One", "B. Item Two", "C. Item Three"],
            "right": ["1. Desc X", "2. Desc Y", "3. Desc Z"],
        },
        options_json=["A-1, B-2, C-3", "A-2, B-3, C-1", "A-3, B-1, C-2", "A-1, B-3, C-2"],
        correct_option_index=1,
        explanation="SECRET_EXPLANATION_MUST_NOT_APPEAR",
        distractor_explanations_json={},
        source_evidence_json=[],
        verification_status="verified",
    )
    rendered = format_question_prompt(q_match, number=2, total=18)
    assert "Question 2/18" in rendered
    assert "List I:" in rendered
    assert "List II:" in rendered
    assert "B) A-2, B-3, C-1" in rendered
    assert "SECRET_EXPLANATION_MUST_NOT_APPEAR" not in rendered
    assert "correct_option_index" not in rendered
