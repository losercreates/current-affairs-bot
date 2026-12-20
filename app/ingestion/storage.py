"""Path-traversal-safe local artifact storage for raw HTML and normalized JSON."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from app.ingestion.url_utils import safe_storage_slug


class IngestionStorage:
    """Manages local storage under `storage/raw/` and `storage/normalized/`."""

    def __init__(self, storage_dir: Path) -> None:
        self._storage_dir = storage_dir.expanduser().resolve()
        self._raw_root = (self._storage_dir / "raw").resolve()
        self._normalized_root = (self._storage_dir / "normalized").resolve()

    def ensure_roots(self) -> None:
        """Ensure raw and normalized storage roots exist."""
        self._raw_root.mkdir(parents=True, exist_ok=True)
        self._normalized_root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _resolve_within(root: Path, *parts: str) -> Path:
        target = root.joinpath(*parts).resolve()
        if not target.is_relative_to(root):
            raise ValueError(f"Path {target} escapes storage root {root}")
        return target

    def save_raw_html(self, source_slug: str, date_ist: date, page_slug: str, html: str) -> str:
        """Persist raw HTML and return its path relative to `storage/raw/`."""
        self.ensure_roots()
        safe_source = safe_storage_slug(source_slug, max_len=40)
        safe_name = safe_storage_slug(page_slug, max_len=90)
        date_dir = date_ist.isoformat()
        target = self._resolve_within(self._raw_root, safe_source, date_dir, f"{safe_name}.html")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html, encoding="utf-8")
        return target.relative_to(self._raw_root).as_posix()

    def read_raw_html(self, relative_path: str) -> str:
        """Read raw HTML safely using a stored relative path."""
        target = self._resolve_within(self._raw_root, relative_path)
        return target.read_text(encoding="utf-8")

    def save_normalized_article(
        self,
        source_slug: str,
        date_ist: date,
        article_key: str,
        payload: dict[str, Any],
    ) -> str:
        """Persist normalized article JSON and return its path relative to `storage/normalized/`."""
        self.ensure_roots()
        safe_source = safe_storage_slug(source_slug, max_len=40)
        safe_key = safe_storage_slug(article_key, max_len=90)
        date_dir = date_ist.isoformat()
        target = self._resolve_within(
            self._normalized_root, safe_source, date_dir, f"{safe_key}.json"
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        return target.relative_to(self._normalized_root).as_posix()
