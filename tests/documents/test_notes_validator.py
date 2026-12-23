"""Tests for Tier-1 deterministic grounding and Tier-2 LLM claim verification."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest
from app.config import Settings
from app.documents.validator import (
    NoteGroundingError,
    NotesValidator,
    validate_note_deterministic,
)
from app.llm.client import OpenRouterClient
from app.llm.model_router import ModelRouter
from app.llm.schemas.notes import ComparisonTable, KeyFactItem, StudyNoteContentOutput
from pydantic import SecretStr


def _sample_note(source_ids: list[int] | None = None) -> StudyNoteContentOutput:
    return StudyNoteContentOutput(
        why_in_news="The government launched the Semicon 2.0 design pillar with major funding.",
        background_and_context=[
            "Semiconductors underpin modern computing, defence, and telecom systems."
        ],
        current_developments=["Outlay of ₹1,27,500 crore announced for chip design."],
        tables=[
            ComparisonTable(
                title="Pillar Snapshot",
                headers=["Pillar", "Focus"],
                rows=[["Design", "Domestic chip IP"]],
            )
        ],
        significance_and_implications=["Reduces import dependence and boosts high-tech jobs."],
        challenges=["Capital intensity and skilled talent shortages."],
        way_forward=["Expand university partnerships and fab ecosystem incentives."],
        key_facts=[
            KeyFactItem(label="Outlay", detail="₹1,27,500 crore"),
            KeyFactItem(label="Program", detail="Semicon 2.0"),
        ],
        source_article_ids=source_ids if source_ids is not None else [8],
    )


def test_deterministic_validator_rejects_invented_article_ids_and_bad_tables() -> None:
    note = _sample_note(source_ids=[8, 8])
    checked = validate_note_deterministic(note, allowed_article_ids={8})
    assert checked.source_article_ids == [8]

    with pytest.raises(NoteGroundingError, match="unknown source_article_ids"):
        validate_note_deterministic(_sample_note(source_ids=[999]), allowed_article_ids={8})

    bad_table_note = _sample_note().model_copy(
        update={
            "tables": [
                ComparisonTable(
                    title="Broken",
                    headers=["A", "B"],
                    rows=[["Only one column"]],
                )
            ]
        }
    )
    with pytest.raises(NoteGroundingError, match="columns, expected 2"):
        validate_note_deterministic(bad_table_note, allowed_article_ids={8})


async def test_notes_validator_tier2_returns_verdict_and_report() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        payload = {
            "verdict": "verified",
            "unsupported_claims": [],
            "numeric_or_date_mismatches": [],
            "background_distinguished": True,
            "summary": "All current figures and claims match the source article.",
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(payload)}}],
                "usage": {"prompt_tokens": 600, "completion_tokens": 90},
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
    validator = NotesValidator(llm_client=client, verify_enabled=True)
    _, status, report = await validator.verify(
        _sample_note(),
        source_articles_text="Semicon 2.0 launched with ₹1,27,500 crore outlay.",
        allowed_article_ids={8},
        target_date=date(2026, 12, 21),
    )
    assert status == "verified"
    assert report["tier1_passed"] is True
    assert report["verifier_prompt_version"] == "notes_verification_v1"
