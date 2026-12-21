"""Loader for version-controlled Markdown prompt templates."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml

_PROMPTS_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True)
class PromptTemplate:
    """Versioned system + user prompt pair."""

    version: str
    task_type: str
    system_prompt: str
    user_template: str

    def render_user(self, **variables: object) -> str:
        """Substitute `{{var}}` placeholders safely without breaking on JSON/braces."""
        rendered = self.user_template
        for key, value in variables.items():
            rendered = rendered.replace(f"{{{{{key}}}}}", str(value))
        return rendered


@lru_cache(maxsize=32)
def load_prompt(prompt_name: str) -> PromptTemplate:
    """Load a versioned Markdown prompt file from `app/llm/prompts/`."""
    safe_name = prompt_name.strip().removesuffix(".md")
    path = (_PROMPTS_DIR / f"{safe_name}.md").resolve()
    if not path.is_relative_to(_PROMPTS_DIR) or not path.is_file():
        raise FileNotFoundError(f"Prompt template not found: {prompt_name!r}")

    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        raise ValueError(f"Prompt {path.name} missing YAML frontmatter")

    _, fm_raw, body = text.split("---\n", 2)
    meta = yaml.safe_load(fm_raw) or {}
    version = str(meta["version"])
    task_type = str(meta["task_type"])

    if "## SYSTEM" not in body or "## USER" not in body:
        raise ValueError(f"Prompt {path.name} must define '## SYSTEM' and '## USER' sections")

    _, rest = body.split("## SYSTEM", 1)
    system_part, user_part = rest.split("## USER", 1)

    return PromptTemplate(
        version=version,
        task_type=task_type,
        system_prompt=system_part.strip(),
        user_template=user_part.strip(),
    )
