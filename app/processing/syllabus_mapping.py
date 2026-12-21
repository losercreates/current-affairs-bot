"""UPSC syllabus taxonomy loader and deterministic candidate pre-matcher."""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from app.database.models.content import GSPaper


class SyllabusTopic(BaseModel):
    """Single canonical syllabus node from `config/syllabus.yaml`."""

    code: str
    gs_paper: GSPaper
    title: str
    description: str
    keywords: list[str] = Field(default_factory=list)


class SyllabusFileConfig(BaseModel):
    """Root structure of `config/syllabus.yaml`."""

    syllabus: list[SyllabusTopic] = Field(min_length=1)


class SyllabusRegistry:
    """In-memory index over the UPSC CSE syllabus taxonomy."""

    def __init__(self, topics: list[SyllabusTopic]) -> None:
        self._topics = topics
        self._by_code = {t.code: t for t in topics}

    @classmethod
    def from_yaml(cls, path: Path) -> SyllabusRegistry:
        """Load and validate syllabus definitions from YAML."""
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        parsed = SyllabusFileConfig.model_validate(raw)
        return cls(parsed.syllabus)

    @property
    def topics(self) -> list[SyllabusTopic]:
        """Return all syllabus topics in definition order."""
        return list(self._topics)

    def has_code(self, code: str) -> bool:
        """Return True if `code` is defined in the taxonomy."""
        return code in self._by_code

    def get_topic(self, code: str) -> SyllabusTopic:
        """Return a SyllabusTopic by code or raise KeyError."""
        return self._by_code[code]

    def render_prompt_taxonomy(self) -> str:
        """Format taxonomy cleanly for inclusion in LLM prompts."""
        lines = [
            f"- code={t.code} | paper={t.gs_paper.value} | {t.title} — {t.description}"
            for t in self._topics
        ]
        return "\n".join(lines)

    def suggest_candidates(
        self,
        *,
        title: str,
        subject_hint: str | None = None,
        content: str = "",
        top_k: int = 5,
    ) -> list[tuple[SyllabusTopic, int]]:
        """Score syllabus nodes deterministically using title, subject_hint, and content."""
        norm_title = title.lower()
        norm_subject = (subject_hint or "").lower()
        norm_body = content[:2500].lower()

        scored: list[tuple[int, SyllabusTopic]] = []
        for topic in self._topics:
            score = 0
            for kw in topic.keywords:
                kw_lower = kw.lower().strip()
                if not kw_lower:
                    continue
                pattern = re.compile(rf"\b{re.escape(kw_lower)}\b") if len(kw_lower) <= 4 else None

                def _matches(
                    text: str,
                    pat: re.Pattern[str] | None = pattern,
                    sub: str = kw_lower,
                ) -> bool:
                    return bool(pat.search(text)) if pat is not None else sub in text

                if _matches(norm_subject):
                    score += 5
                if _matches(norm_title):
                    score += 4
                if _matches(norm_body):
                    score += 1

            if score > 0:
                scored.append((score, topic))

        scored.sort(key=lambda item: (-item[0], item[1].code))
        return [(topic, score) for score, topic in scored[:top_k]]
