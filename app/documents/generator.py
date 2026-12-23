"""Briefing note generation (OpenRouter) and Jinja2 HTML digest builder."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from app.database.models.content import StudyNote, Topic, TopicCategory
from app.database.models.ingestion import Article
from app.documents.validator import NotesValidator
from app.ingestion.url_utils import is_safe_http_hyperlink
from app.llm.client import OpenRouterClient
from app.llm.prompts.loader import load_prompt
from app.llm.schemas.notes import StudyNoteContentOutput
from app.logging import get_logger

logger = get_logger(__name__)

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
_MAX_ARTICLE_CHARS = 9000

CATEGORY_LABELS: dict[str, str] = {
    TopicCategory.WORLD_GEOPOLITICS.value: "World & Geopolitics",
    TopicCategory.INDIA_GOVERNANCE.value: "India & Governance",
    TopicCategory.ECONOMY_MARKETS.value: "Economy & Markets",
    TopicCategory.SCIENCE_TECH.value: "Science & Technology",
    TopicCategory.ENVIRONMENT_ENERGY.value: "Environment & Energy",
    TopicCategory.SOCIETY_CULTURE.value: "Society & Culture",
    TopicCategory.GENERAL.value: "General & Context",
}

_CATEGORY_ORDER = [
    TopicCategory.WORLD_GEOPOLITICS.value,
    TopicCategory.INDIA_GOVERNANCE.value,
    TopicCategory.ECONOMY_MARKETS.value,
    TopicCategory.SCIENCE_TECH.value,
    TopicCategory.ENVIRONMENT_ENERGY.value,
    TopicCategory.SOCIETY_CULTURE.value,
    TopicCategory.GENERAL.value,
]


def compute_topic_source_hash(articles: list[Article], prompt_version: str) -> str:
    """Compute a deterministic hash over linked article IDs, content hashes, and prompt version."""
    pairs = sorted((art.id, art.content_hash or "") for art in articles)
    payload = json.dumps(
        {"prompt_version": prompt_version, "sources": pairs}, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _format_source_articles(articles: list[Article]) -> str:
    blocks: list[str] = []
    for art in articles:
        pub = art.published_date_ist.isoformat() if art.published_date_ist else "unknown"
        body = (art.extracted_content or "").strip()[:_MAX_ARTICLE_CHARS]
        blocks.append(
            f"### Article ID: {art.id}\n"
            f"Title: {art.title}\n"
            f"Published Date (IST): {pub}\n"
            f"URL: {art.canonical_url}\n\n"
            f"{body}"
        )
    return "\n\n---\n\n".join(blocks)


def _format_verification_feedback(report: dict[str, Any]) -> str:
    lines: list[str] = []
    summary = report.get("summary")
    if summary:
        lines.append(f"Verifier summary: {summary}")
    for claim in report.get("unsupported_claims") or []:
        lines.append(
            f"- [{claim.get('severity', 'major')}] {claim.get('section')}: "
            f"{claim.get('claim')} — {claim.get('reason')}"
        )
    for mismatch in report.get("numeric_or_date_mismatches") or []:
        lines.append(f"- Numeric/date mismatch: {mismatch}")
    return "\n".join(lines) or "None."


@dataclass(frozen=True)
class GeneratedNoteBundle:
    """Generated & validated note ready for persistence."""

    content: StudyNoteContentOutput
    validation_status: str
    validation_report: dict[str, Any]
    prompt_version: str
    model_used: str
    source_hash: str


class StudyNotesGenerator:
    """Generates and validates detailed Current Affairs Brief notes for a topic."""

    def __init__(
        self,
        *,
        llm_client: OpenRouterClient,
        validator: NotesValidator,
        prompt_name: str = "study_notes_v1",
    ) -> None:
        self._llm = llm_client
        self._validator = validator
        self._prompt = load_prompt(prompt_name)

    @property
    def prompt_version(self) -> str:
        """Return active note-generation prompt version."""
        return self._prompt.version

    async def generate_for_topic(
        self,
        topic: Topic,
        *,
        articles: list[Article],
        target_date: date,
    ) -> GeneratedNoteBundle:
        """Generate, deterministically check, and fact-verify briefing notes (with 1 retry)."""
        if not articles:
            raise ValueError(f"Topic {topic.id} ({topic.title!r}) has no linked source articles")

        source_text = _format_source_articles(articles)
        allowed_ids = {art.id for art in articles}
        source_hash = compute_topic_source_hash(articles, self._prompt.version)
        feedback_text = "None — initial generation pass."

        last_note: StudyNoteContentOutput | None = None
        last_report: dict[str, Any] = {}
        last_model = ""
        last_status = "flagged"

        for attempt in range(1, 3):
            user_prompt = self._prompt.render_user(
                target_date=target_date.isoformat(),
                category=CATEGORY_LABELS.get(topic.category, topic.category),
                topic_title=topic.title,
                topic_summary=topic.summary or "",
                topic_tags=", ".join(topic.topic_tags or []),
                allowed_article_ids=", ".join(str(i) for i in sorted(allowed_ids)),
                source_articles=source_text,
                verification_feedback=feedback_text,
            )
            result = await self._llm.generate_structured(
                task_type=self._prompt.task_type,
                prompt_version=self._prompt.version,
                system_prompt=self._prompt.system_prompt,
                user_prompt=user_prompt,
                response_model=StudyNoteContentOutput,
                target_date=target_date,
            )
            last_model = result.usage.model_name

            checked, status, report = await self._validator.verify(
                result.output,
                source_articles_text=source_text,
                allowed_article_ids=allowed_ids,
                target_date=target_date,
            )
            last_note = checked
            last_report = report
            last_status = status

            if status != "failed":
                return GeneratedNoteBundle(
                    content=checked,
                    validation_status=status,
                    validation_report=report,
                    prompt_version=self._prompt.version,
                    model_used=last_model,
                    source_hash=source_hash,
                )

            logger.warning(
                "study_note_verification_failed",
                topic_id=topic.id,
                attempt=attempt,
                summary=report.get("summary", ""),
            )
            feedback_text = _format_verification_feedback(report)

        # After 1 regeneration retry, persist as 'flagged' rather than aborting the daily digest
        assert last_note is not None
        final_report = dict(last_report)
        final_report["original_verdict"] = last_status
        final_report["retried"] = True
        return GeneratedNoteBundle(
            content=last_note,
            validation_status="flagged",
            validation_report=final_report,
            prompt_version=self._prompt.version,
            model_used=last_model,
            source_hash=source_hash,
        )


class DailyDigestBuilder:
    """Renders self-contained, autoescaped HTML digests via Jinja2."""

    def __init__(self, *, brand_name: str = "Current Affairs Brief") -> None:
        self._brand_name = brand_name
        self._env = Environment(
            loader=FileSystemLoader(str(_TEMPLATES_DIR)),
            autoescape=True,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self._template = self._env.get_template("daily_digest.html.j2")

    def render_html(
        self,
        *,
        target_date: date,
        version: int,
        topics: list[Topic],
        notes_by_topic_id: dict[int, StudyNote],
    ) -> tuple[str, list[dict[str, Any]], int]:
        """Render full digest HTML and return `(html, topic_index_json, unique_article_count)`."""
        grouped: dict[str, list[dict[str, Any]]] = {cat: [] for cat in _CATEGORY_ORDER}
        seen_article_ids: set[int] = set()
        topic_index: list[dict[str, Any]] = []

        for topic in topics:
            note_row = notes_by_topic_id.get(topic.id)
            if note_row is None:
                continue
            note_obj = StudyNoteContentOutput.model_validate(note_row.content_json)

            # Build source attribution strictly from PostgreSQL Article rows
            sources: list[dict[str, str | None]] = []
            for link in topic.article_links:
                art = link.article
                seen_article_ids.add(art.id)
                safe_url = art.canonical_url if is_safe_http_hyperlink(art.canonical_url) else None
                sources.append(
                    {
                        "title": art.title,
                        "url": safe_url,
                        "published_date": (
                            art.published_date_ist.isoformat() if art.published_date_ist else None
                        ),
                    }
                )

            item = {
                "slug": topic.slug,
                "display_order": topic.display_order,
                "title": topic.title,
                "category": topic.category,
                "topic_tags": topic.topic_tags or [],
                "validation_status": note_row.validation_status,
                "note": note_obj,
                "sources": sources,
            }
            grouped.setdefault(topic.category, []).append(item)
            topic_index.append(
                {
                    "topic_id": topic.id,
                    "slug": topic.slug,
                    "title": topic.title,
                    "category": topic.category,
                    "validation_status": note_row.validation_status,
                    "note_version": note_row.version,
                }
            )

        category_groups = [
            {
                "category": cat,
                "label": CATEGORY_LABELS.get(cat, cat),
                "topics": items,
            }
            for cat in _CATEGORY_ORDER
            if (items := grouped.get(cat))
        ]

        target_date_label = target_date.strftime("%d %B %Y")
        html = self._template.render(
            brand_name=self._brand_name,
            target_date_label=target_date_label,
            version=version,
            topic_count=len(topic_index),
            article_count=len(seen_article_ids),
            category_groups=category_groups,
        )
        return html, topic_index, len(seen_article_ids)
