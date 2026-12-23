"""Two-tier validation for generated briefing notes (deterministic + LLM claim audit)."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from app.llm.client import OpenRouterClient
from app.llm.prompts.loader import load_prompt
from app.llm.schemas.notes import NoteVerificationOutput, StudyNoteContentOutput


class NoteGroundingError(ValueError):
    """Raised when a generated note fails deterministic grounding checks."""


def validate_note_deterministic(
    note: StudyNoteContentOutput,
    *,
    allowed_article_ids: set[int],
) -> StudyNoteContentOutput:
    """Validate structure, table column consistency, and cited article IDs."""
    if not allowed_article_ids:
        raise NoteGroundingError("Topic has no linked source articles")

    cited_ids = set(note.source_article_ids)
    invented = cited_ids - allowed_article_ids
    if invented:
        raise NoteGroundingError(
            f"Note cited unknown source_article_ids {sorted(invented)}; "
            f"allowed={sorted(allowed_article_ids)}"
        )

    for table in note.tables:
        expected_cols = len(table.headers)
        for row_idx, row in enumerate(table.rows, start=1):
            if len(row) != expected_cols:
                raise NoteGroundingError(
                    f"Table {table.title!r} row {row_idx} has {len(row)} columns, "
                    f"expected {expected_cols}"
                )

    deduped_ids = list(dict.fromkeys(note.source_article_ids))
    if deduped_ids != note.source_article_ids:
        note = note.model_copy(update={"source_article_ids": deduped_ids})

    return note


class NotesValidator:
    """Runs Tier-1 deterministic checks and Tier-2 independent LLM factual verification."""

    def __init__(
        self,
        *,
        llm_client: OpenRouterClient | None = None,
        verify_enabled: bool = True,
        prompt_name: str = "notes_verification_v1",
    ) -> None:
        self._llm = llm_client
        self._verify_enabled = verify_enabled
        self._prompt = load_prompt(prompt_name)

    async def verify(
        self,
        note: StudyNoteContentOutput,
        *,
        source_articles_text: str,
        allowed_article_ids: set[int],
        target_date: date,
    ) -> tuple[StudyNoteContentOutput, str, dict[str, Any]]:
        """Validate a note and return `(note, validation_status, validation_report)`."""
        checked = validate_note_deterministic(note, allowed_article_ids=allowed_article_ids)

        if not self._verify_enabled or self._llm is None:
            return (
                checked,
                "pending",
                {"tier1_passed": True, "tier2_skipped": True},
            )

        user_prompt = self._prompt.render_user(
            source_articles=source_articles_text,
            generated_note=json.dumps(
                checked.model_dump(mode="json"), ensure_ascii=False, indent=2
            ),
        )
        result = await self._llm.generate_structured(
            task_type=self._prompt.task_type,
            prompt_version=self._prompt.version,
            system_prompt=self._prompt.system_prompt,
            user_prompt=user_prompt,
            response_model=NoteVerificationOutput,
            target_date=target_date,
        )
        report = result.output.model_dump(mode="json")
        report["tier1_passed"] = True
        report["verifier_model"] = result.usage.model_name
        report["verifier_prompt_version"] = self._prompt.version
        return checked, result.output.verdict, report
